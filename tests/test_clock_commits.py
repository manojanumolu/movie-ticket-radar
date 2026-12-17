"""Clock telemetry, discovery recovery, and Git state across worker segments."""

from __future__ import annotations

import inspect
import json
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest
import yaml

from config import firestore as fs, store
from monitor import discovery, worker
from platforms.base import PlatformError
from tests.test_expedited_dolby_discovery import (  # noqa: F401 - fixtures are used by name
    DOLBY,
    BookMyShow,
    _catalogue_sync_at,
    _doc,
    _resolve_from_known_events,
    _seed,
    bound_watch,
    firestore,
    tick,
    watch,
    worker_view,
)
from tests.test_scheduling import Clock

ROOT = Path(__file__).resolve().parents[1]


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "safe.bareRepository=all", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout


@pytest.fixture
def repo(tmp_path, isolated_data, monkeypatch):
    """The suite's throwaway data/ directory as a committed git repository."""
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.email", "t@example.com")
    git(tmp_path, "config", "user.name", "t")
    (isolated_data / "discovery.json").write_text("{}\n", encoding="utf-8")
    (isolated_data / "catalogue.json").write_text("{}\n", encoding="utf-8")
    git(tmp_path, "add", "data")
    git(tmp_path, "commit", "-q", "-m", "baseline")
    monkeypatch.setattr(worker, "REPO_ROOT", tmp_path)
    return tmp_path


@pytest.fixture
def commits(monkeypatch):
    made: list[str] = []
    monkeypatch.setattr(worker, "git_configure", lambda: None)
    monkeypatch.setattr(worker, "git_pull", lambda: True)
    monkeypatch.setattr(worker, "git_commit_and_push", lambda message: (made.append(message), (True, True))[1])
    return made


def segment(at, minutes, *, notifier=None):
    clock = Clock(at)
    return worker.run_loop(max_minutes=minutes, poll_seconds=30, use_git=True, chain=False, clock=clock,
                           sleeper=clock.sleep, notifier=notifier or (lambda m, c: None))


# ── the decision ───────────────────────────────────────────────────────────
def test_a_clock_only_change_is_not_worth_a_commit(repo, isolated_data):
    (isolated_data / "discovery.json").write_text('{"bookmyshow:hyderabad": {"at": "x", "ok": true}}\n')
    assert worker.data_changes() == {"data/discovery.json"}
    assert worker.worth_committing() is False


@pytest.mark.parametrize("name", ["state.json", "monitors.json", "history.json", "something-new.json"])
def test_any_other_data_change_is_still_committed(repo, isolated_data, name):
    (isolated_data / "discovery.json").write_text('{"changed": true}\n')
    (isolated_data / name).write_text('{"x": 1}\n')
    assert worker.worth_committing() is True


def test_when_git_cannot_say_the_tick_commits_as_before(monkeypatch):
    monkeypatch.setattr(worker, "data_changes", lambda: None)
    assert worker.worth_committing() is True


def test_nothing_changed_means_nothing_to_commit(repo):
    assert worker.data_changes() == set() and worker.worth_committing() is False


# ── a whole segment of expedited discovery ─────────────────────────────────
def test_a_segment_relists_every_five_minutes_and_makes_no_commit(repo, firestore, commits, monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    _seed(firestore, allu)
    loop = segment(at, 50)
    listings, _ = bms.tick_counts()
    assert loop.ticks > 0 and listings == 10                        # one listing per five-minute check
    assert commits == []                                             # none for the clock
    assert worker.data_changes() == {"data/discovery.json"}         # left on disk for the end-of-job step


def test_a_new_dolby_event_is_found_after_a_handover_even_if_the_clock_was_never_committed(
        repo, firestore, commits, monkeypatch, at, isolated_data):
    """Segment 1 lists every five minutes; its clock is left uncommitted and,
    worst case, lost (the job killed before its end-of-job commit). The
    successor starts from the committed clock, lists on its first check and
    finds the Dolby event published meanwhile — alerted in that check."""
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    _seed(firestore, allu)
    segment(at, 50)
    bms.publish_dolby()
    git(repo, "checkout", "--", "data/discovery.json")              # the uncommitted clock is gone
    bms.tick_counts()
    sent: list = []
    segment(at + timedelta(minutes=50, seconds=10), 6, notifier=lambda m, c: sent.append(c))
    listings, requests = bms.tick_counts()
    assert listings >= 1 and DOLBY in requests and len(sent) == 1
    assert commits == []


def test_a_failed_listing_is_recorded_on_disk_and_retried_without_commits(repo, firestore, commits, monkeypatch,
                                                                       at, isolated_data):
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    _seed(firestore, allu)
    bms.listing_error = PlatformError("HTTP 429")
    segment(at, 4)
    clock = json.loads((isolated_data / "discovery.json").read_text())
    assert clock["bookmyshow:hyderabad"]["ok"] is False             # the failure is recorded
    bms.listing_error = None
    bms.tick_counts()
    segment(at + timedelta(minutes=5), 6)                             # retried after DISCOVERY_RETRY
    listings, _ = bms.tick_counts()
    assert listings >= 1
    assert json.loads((isolated_data / "discovery.json").read_text())["bookmyshow:hyderabad"]["ok"] is True
    assert commits == []


# ── the workflow still carries the clock, and bot commits start nothing ────
def load(name):
    doc = yaml.safe_load((ROOT / ".github/workflows" / name).read_text(encoding="utf-8"))
    doc["on"] = doc.pop(True, doc.get("on"))
    return doc


def test_the_end_of_job_step_publishes_through_the_worker_git_code():
    [step] = [s for s in load("bookmyshow-monitor.yml")["jobs"]["check"]["steps"] if s.get("name") == "Commit state"]
    assert step["if"] == "${{ !cancelled() }}"
    assert "from monitor.worker import publish_final_state" in step["run"]
    assert "sys.exit(0 if publish_final_state() else 1)" in step["run"]
    assert "[skip ci]" in inspect.getsource(worker.publish_final_state)


def test_no_workflow_is_started_by_the_clock_or_its_commit():
    """Worker pushes use GITHUB_TOKEN (GitHub starts no workflow from them)
    and carry [skip ci]; the monitor's own push trigger is data/monitors.json
    only, never the clock."""
    monitor = load("bookmyshow-monitor.yml")["on"]["push"]
    assert monitor["paths"] == ["data/monitors.json"]
    assert "[skip ci]" in inspect.getsource(worker.run_loop)
    for name in ("catalogue-sync.yml", "tests.yml"):
        on = load(name)["on"]
        assert "workflow_run" not in on                              # nothing chains off the worker


def test_the_per_tick_pull_still_works_with_the_clock_left_uncommitted(tmp_path, monkeypatch):
    """Before each tick the worker pulls (catalogue commits land meanwhile).
    A rebase refuses a dirty work tree; --autostash keeps the clock."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    a, b = tmp_path / "a", tmp_path / "b"
    for clone in (a, b):
        subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True, capture_output=True)
        git(clone, "config", "user.email", "t@example.com")
        git(clone, "config", "user.name", "t")
    (a / "data").mkdir()
    (a / "data" / "discovery.json").write_text("{}\n")
    (a / "data" / "catalogue.json").write_text("{}\n")
    git(a, "add", "data")
    git(a, "commit", "-q", "-m", "baseline")
    git(a, "push", "-q", "origin", "HEAD:main")
    git(b, "pull", "-q", "origin", "main")
    (b / "data" / "catalogue.json").write_text('{"synced": true}\n')      # a catalogue sync elsewhere
    git(b, "commit", "-qam", "catalogue")
    git(b, "push", "-q", "origin", "HEAD:main")
    (a / "data" / "discovery.json").write_text('{"at": "later"}\n')       # the worker's uncommitted clock
    monkeypatch.setattr(worker, "REPO_ROOT", a)
    monkeypatch.setenv("GITHUB_REF_NAME", "main")
    assert worker.git_pull() is True
    assert json.loads((a / "data" / "catalogue.json").read_text()) == {"synced": True}   # pulled
    assert json.loads((a / "data" / "discovery.json").read_text()) == {"at": "later"}    # kept


def test_publish_relist_changes_even_without_check_work(repo, isolated_data):
    path = isolated_data / "discovery.json"
    path.write_text('{"bookmyshow:hyderabad": {"at": "later", "relist": true}}')
    assert worker.worth_committing(did_work=False)
    git(repo, "commit", "-qam", "relist required")
    path.write_text('{"bookmyshow:hyderabad": {"at": "latest", "relist": true}}')
    assert not worker.worth_committing()
    path.write_text('{"bookmyshow:hyderabad": {"at": "latest", "relist": false}}')
    assert worker.worth_committing(did_work=False)


@pytest.mark.parametrize("late_failure", [False, True])
def test_successor_recovers_relist_after_both_writes_fail_and_worker_crashes(
        repo, firestore, monkeypatch, at, isolated_data, late_failure):
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    _seed(firestore, allu)
    tick(at)
    git(repo, "commit", "-qam", "previous clock")
    bms.publish_dolby()
    firestore.fail_conditional = 503

    def fail_pending(_pending):
        raise fs.FirestoreError("unavailable", 503, "UNAVAILABLE")

    origin = repo / "origin.git"
    git(repo, "init", "-q", "--bare", str(origin))
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "-q", "origin", "HEAD:main")
    monkeypatch.setenv("GITHUB_REF_NAME", "main")
    run_once = worker.run_once

    def fail_after_discovery(**kwargs):
        run_once(**kwargs)
        raise fs.FirestoreError("monitor state could not be saved", 503, "UNAVAILABLE")

    with monkeypatch.context() as failed:
        failed.setattr(discovery, "_save_pending", fail_pending)
        if late_failure:
            failed.setattr(worker, "run_once", fail_after_discovery)
        segment(at + timedelta(minutes=5), 1)

    published = json.loads(git(origin, "show", "main:data/discovery.json"))
    assert published["bookmyshow:hyderabad"]["relist"] is True
    _resolve_from_known_events(allu, at + timedelta(minutes=5))
    _catalogue_sync_at(monkeypatch, at + timedelta(minutes=6))
    firestore.fail_conditional = 0

    # A fresh worker has only the remote clock and persisted monitor state.
    (isolated_data / "discovery.json").write_text(json.dumps(published), encoding="utf-8")
    discovery._RELIST.clear()
    report = tick(at + timedelta(minutes=10))
    assert report.discovery.listed == ["hyderabad"]
    assert DOLBY in [code for code, _ in _doc(firestore, allu)["movie"]["variants"]]
    assert "relist" not in store.load_discovery()["bookmyshow:hyderabad"]


def test_failed_recovery_push_retries_without_staging_routine_telemetry(
        repo, isolated_data, monkeypatch, at):
    calls = []
    monkeypatch.setattr(worker, "git_configure", lambda: None)

    # Mark the simulated commit as published locally before the next tick.
    def commit(_):
        git(repo, "commit", "-qam", "recovery")
        calls.append("commit")
        return True, False

    def retry(attempts):
        calls.append("retry")
        return True

    def next_tick(**kwargs):
        (isolated_data / "discovery.json").write_text(
            '{"city": {"relist": true, "at": "later"}}' if calls else '{"city": {"relist": true}}')
        return worker.RunReport(started_at=kwargs['at'])

    monkeypatch.setattr(worker, "git_commit_and_push", commit)
    monkeypatch.setattr(worker, "_push_state", retry)
    monkeypatch.setattr(worker, "run_once", next_tick)
    monkeypatch.setattr(worker, "seconds_until_next_due", lambda *a, **kw: 30)
    segment(at, 1)
    assert calls == ["commit", "retry"]


# ── the handover: a successor starts one commit short of the clock ─────────
CITY = "bookmyshow:hyderabad"


def clock_text(at, *, relist=False, ok=True):
    record = {"at": at.isoformat() if hasattr(at, "isoformat") else at, "ok": ok, "message": "", "movies": 40}
    if relist:
        record["relist"] = True
    return json.dumps({CITY: record}, indent=2) + "\n"


@pytest.fixture
def remote(repo, monkeypatch):
    """``repo`` (the worker's checkout) with a bare origin and a second clone,
    ``pred``, standing in for the previous segment's final step."""
    origin = repo / "origin.git"
    git(repo, "init", "-q", "--bare", "-b", "main", str(origin))
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "-q", "origin", "HEAD:main")
    git(repo, "fetch", "-q", "origin")
    pred = repo / "pred"
    git(repo, "clone", "-q", "-b", "main", str(origin), str(pred))
    git(pred, "config", "user.name", "pred")
    git(pred, "config", "user.email", "pred@example.com")
    monkeypatch.setenv("GITHUB_REF_NAME", "main")
    monkeypatch.setattr(worker, "git_configure", lambda: None)
    return origin, pred


def predecessor_pushes(pred, text, message="predecessor final clock"):
    (pred / "data" / "discovery.json").write_text(text, encoding="utf-8")
    git(pred, "commit", "-qam", message)
    git(pred, "push", "-q", "origin", "HEAD:main")


def unmerged(repo):
    return git(repo, "ls-files", "--unmerged")


def test_review_reproduction_successor_pulls_the_predecessor_clock_before_listing(
        repo, remote, firestore, monkeypatch, at, isolated_data):
    """The production order: segment N dispatches N+1 (whose checkout is
    pinned to that moment's commit), then N's final step pushes its clock.
    N+1's first tick must see that clock: it pulls before any work, so the
    city listed a minute ago is not listed again, and no conflict can arise.
    Before the fix the first tick listed on the stale checkout clock and the
    second tick's pull left data/discovery.json unmerged for the segment."""
    origin, pred = remote
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    _seed(firestore, allu)
    (isolated_data / "discovery.json").write_text(clock_text(at - timedelta(minutes=50)), encoding="utf-8")
    git(repo, "commit", "-qam", "clock at dispatch time")
    git(repo, "push", "-q", "origin", "HEAD:main")
    git(pred, "pull", "-q", "origin", "main")
    predecessor_pushes(pred, clock_text(at - timedelta(minutes=1)))   # lands after the successor's checkout

    loop = segment(at, 6)
    listings, _ = bms.tick_counts()
    assert listings == 1                                        # at +5 min, not on the first tick
    assert unmerged(repo) == "" and loop.commits == 0           # routine clock: still deferred
    assert worker.publish_final_state() is True                 # the workflow's final step
    published = json.loads(git(origin, "show", "main:data/discovery.json"))
    assert published[CITY]["at"] > (at - timedelta(minutes=1)).isoformat()
    assert git(repo, "stash", "list") == ""
    assert worker.publish_final_state() is True                 # nothing left: still a success


def test_a_tick_that_listed_before_its_pull_is_merged_not_conflicted(repo, remote, isolated_data):
    """The safety net under the first-tick pull (it can fail on the network):
    an uncommitted clock meets the predecessor's committed one. The newest
    listing time wins per city and the predecessor's re-list mark is kept."""
    origin, pred = remote
    predecessor_pushes(pred, clock_text("2026-12-06T22:44:00+05:30", relist=True))
    (isolated_data / "discovery.json").write_text(clock_text("2026-12-06T22:49:00+05:30"), encoding="utf-8")
    assert worker.git_pull() is True
    clock = json.loads((isolated_data / "discovery.json").read_text())
    assert clock[CITY]["at"] == "2026-12-06T22:49:00+05:30" and clock[CITY]["relist"] is True
    assert unmerged(repo) == "" and git(repo, "stash", "list") == ""
    assert worker.data_changes() == {"data/discovery.json"}     # still an uncommitted clock


def test_a_local_relist_mark_survives_a_newer_predecessor_clock(repo, remote, isolated_data):
    origin, pred = remote
    predecessor_pushes(pred, clock_text("2026-12-06T22:55:00+05:30"))
    (isolated_data / "discovery.json").write_text(clock_text("2026-12-06T22:49:00+05:30", relist=True),
                                                  encoding="utf-8")
    assert worker.git_pull() is True
    clock = json.loads((isolated_data / "discovery.json").read_text())
    assert clock[CITY] == {**json.loads(clock_text("2026-12-06T22:55:00+05:30"))[CITY], "relist": True}
    # The mark was committed before the pull touched the work tree, then
    # rebased over the predecessor's clock: it is a local commit to push.
    assert json.loads(git(repo, "show", "HEAD:data/discovery.json"))[CITY]["relist"] is True
    assert worker._ahead() is True and worker._push_state(attempts=1) is True
    assert json.loads(git(origin, "show", "main:data/discovery.json"))[CITY]["relist"] is True


def test_an_unpushed_relist_commit_is_rebased_over_a_clock_conflict(repo, remote, isolated_data):
    """A tick committed a re-list mark and its push failed (retried next
    tick). Meanwhile the clock moved upstream: the rebase merges the clock
    instead of aborting forever."""
    origin, pred = remote
    (isolated_data / "discovery.json").write_text(clock_text("2026-12-06T22:49:00+05:30", relist=True),
                                                  encoding="utf-8")
    git(repo, "commit", "-qam", "relist (push failed)")
    predecessor_pushes(pred, clock_text("2026-12-06T22:54:00+05:30"))
    assert worker._push_state(attempts=1) is True
    published = json.loads(git(origin, "show", "main:data/discovery.json"))
    assert published[CITY]["at"] == "2026-12-06T22:54:00+05:30" and published[CITY]["relist"] is True
    assert unmerged(repo) == "" and not worker._rebase_in_progress()


def test_an_index_left_conflicted_by_an_earlier_autostash_is_recovered(repo, remote, isolated_data):
    """The state the review reproduced (left by the previous code): an
    unmerged clock and an autostash entry. The next pull merges it and the
    worker carries on instead of failing every later tick."""
    origin, pred = remote
    predecessor_pushes(pred, clock_text("2026-12-06T22:44:00+05:30"))
    (isolated_data / "discovery.json").write_text(clock_text("2026-12-06T22:49:00+05:30", relist=True),
                                                  encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "pull", "-q", "--rebase", "--autostash", "origin", "main"],
                   capture_output=True, text=True)
    assert "data/discovery.json" in unmerged(repo)
    assert worker.git_pull() is True
    clock = json.loads((isolated_data / "discovery.json").read_text())
    assert clock[CITY]["at"] == "2026-12-06T22:49:00+05:30" and clock[CITY]["relist"] is True
    assert unmerged(repo) == ""
    assert worker._ahead() is True                               # the merged mark, committed
    assert worker.publish_final_state() is True
    assert json.loads(git(origin, "show", "main:data/discovery.json"))[CITY]["relist"] is True


def test_a_conflict_outside_the_clock_is_aborted_and_never_staged(repo, remote, isolated_data):
    origin, pred = remote
    (isolated_data / "catalogue.json").write_text('{"local": 1}\n')
    git(repo, "commit", "-qam", "local catalogue")
    (pred / "data" / "catalogue.json").write_text('{"remote": 1}\n')
    git(pred, "commit", "-qam", "remote catalogue")
    git(pred, "push", "-q", "origin", "HEAD:main")
    (isolated_data / "discovery.json").write_text(clock_text("2026-12-06T22:49:00+05:30", relist=True),
                                                  encoding="utf-8")
    assert worker.git_pull() is False
    assert unmerged(repo) == "" and not worker._rebase_in_progress()
    assert json.loads((isolated_data / "discovery.json").read_text())[CITY]["relist"] is True  # kept
    assert "<<<<<<<" not in (isolated_data / "catalogue.json").read_text()
    assert worker.publish_final_state() is False               # reported, not claimed


def test_an_unreadable_local_clock_keeps_the_pulled_one(repo, remote, isolated_data):
    origin, pred = remote
    predecessor_pushes(pred, clock_text("2026-12-06T22:44:00+05:30", relist=True))
    (isolated_data / "discovery.json").write_text("{ not json", encoding="utf-8")
    assert worker.git_pull() is True
    assert json.loads((isolated_data / "discovery.json").read_text())[CITY]["relist"] is True


@pytest.mark.parametrize("local, upstream, expected", [
    ({"c": {"at": "2026-12-06T22:50:00+05:30", "ok": True}},
     {"c": {"at": "2026-12-06T22:45:00+05:30", "ok": False, "relist": True}},
     {"c": {"at": "2026-12-06T22:50:00+05:30", "ok": True, "relist": True}}),
    ({"c": {"at": "2026-12-06T22:40:00+05:30", "ok": True}},
     {"c": {"at": "2026-12-06T22:45:00+05:30", "ok": True}},
     {"c": {"at": "2026-12-06T22:45:00+05:30", "ok": True}}),
    ({"c": {"at": "same", "ok": True, "movies": 1}}, {"c": {"at": "same", "ok": True, "movies": 2}},
     {"c": {"at": "same", "ok": True, "movies": 1}}),
    ({"a": {"at": "2026-12-06T22:40:00+05:30"}}, {"b": {"at": "2026-12-06T22:41:00+05:30", "relist": True}},
     {"a": {"at": "2026-12-06T22:40:00+05:30"}, "b": {"at": "2026-12-06T22:41:00+05:30", "relist": True}}),
])
def test_merge_clocks_is_deterministic_and_never_drops_a_relist_mark(local, upstream, expected):
    assert worker.merge_clocks(local, upstream) == expected


# ── a process killed mid-pull; publication that is verified, not assumed ──
KILL_AT_PULL = """
import os, sys
from pathlib import Path
from monitor import worker
worker.REPO_ROOT = Path(sys.argv[1])
real = worker._git
def git(*args, **kw):
    if args and args[0] in ("pull", "fetch", "rebase"):
        os._exit(9)          # the runner kills the process mid-tick
    return real(*args, **kw)
worker._git = git
worker.git_pull()
raise SystemExit("not killed")
"""


def kill_during_pull(repo):
    import os
    import sys

    result = subprocess.run([sys.executable, "-c", KILL_AT_PULL, str(repo)], cwd=ROOT, capture_output=True,
                            text=True, env={**os.environ, "PYTHONPATH": str(ROOT), "GITHUB_REF_NAME": "main"})
    assert result.returncode == 9, result.stderr[-2000:]


def test_a_relist_mark_survives_a_process_killed_between_the_hold_and_the_pull(repo, remote, isolated_data):
    """Codex's reproduction: an unpublished ``relist: true`` in the work tree,
    the process killed after the clock was set aside and before the pull.
    A fresh process (the workflow's final step) still publishes the mark."""
    origin, pred = remote
    (isolated_data / "discovery.json").write_text(clock_text("2026-12-06T22:49:00+05:30", relist=True),
                                                  encoding="utf-8")
    kill_during_pull(repo)
    # Secured before the work tree was touched: a local commit holds the mark.
    assert json.loads(git(repo, "show", "HEAD:data/discovery.json"))[CITY]["relist"] is True
    assert worker.publish_final_state() is True                 # a fresh process
    assert json.loads(git(origin, "show", "main:data/discovery.json"))[CITY]["relist"] is True


def test_a_routine_clock_held_by_a_killed_pull_is_restored_from_disk(repo, remote, isolated_data):
    origin, pred = remote
    (isolated_data / "discovery.json").write_text(clock_text("2026-12-06T22:49:00+05:30"), encoding="utf-8")
    kill_during_pull(repo)
    side = worker._held_path()
    assert side.exists()                                        # on disk, not in the dead process
    predecessor_pushes(pred, clock_text("2026-12-06T22:44:00+05:30"))
    assert worker.git_pull() is True and not side.exists()
    assert json.loads((isolated_data / "discovery.json").read_text())[CITY]["at"] == "2026-12-06T22:49:00+05:30"
    assert worker.publish_final_state() is True
    assert json.loads(git(origin, "show", "main:data/discovery.json"))[CITY]["at"] == "2026-12-06T22:49:00+05:30"


def test_a_failed_push_is_reported_kept_and_retried_idempotently(repo, remote, isolated_data):
    origin, pred = remote
    (isolated_data / "discovery.json").write_text(clock_text("2026-12-06T22:49:00+05:30", relist=True),
                                                  encoding="utf-8")
    hidden = origin.with_name("origin-offline.git")
    origin.rename(hidden)                                       # the remote is unreachable
    assert worker.publish_final_state(attempts=1) is False
    assert json.loads(git(repo, "show", "HEAD:data/discovery.json"))[CITY]["relist"] is True
    hidden.rename(origin)
    assert worker.publish_final_state(attempts=1) is True
    published = git(origin, "rev-parse", "main")
    assert worker.publish_final_state(attempts=1) is True       # idempotent: nothing new
    assert git(origin, "rev-parse", "main") == published
    assert json.loads(git(origin, "show", "main:data/discovery.json"))[CITY]["relist"] is True


def test_a_push_that_claims_success_without_reaching_the_remote_is_not_believed(repo, remote, isolated_data,
                                                                                 monkeypatch):
    origin, pred = remote
    (isolated_data / "discovery.json").write_text(clock_text("2026-12-06T22:49:00+05:30", relist=True),
                                                  encoding="utf-8")
    real = worker._git
    monkeypatch.setattr(worker, "_git", lambda *a, **k: subprocess.CompletedProcess(a, 0, "", "")
                        if a and a[0] == "push" else real(*a, **k))
    assert worker.publish_final_state(attempts=1) is False
    assert "relist" not in json.loads(git(origin, "show", "main:data/discovery.json")).get(CITY, {})


def test_a_failed_pull_keeps_the_mark_and_a_later_publish_delivers_it(repo, remote, isolated_data):
    origin, pred = remote
    (isolated_data / "discovery.json").write_text(clock_text("2026-12-06T22:49:00+05:30", relist=True),
                                                  encoding="utf-8")
    hidden = origin.with_name("origin-offline.git")
    origin.rename(hidden)
    assert worker.git_pull() is False
    assert not worker._held_path().exists()
    assert json.loads(git(repo, "show", "HEAD:data/discovery.json"))[CITY]["relist"] is True
    hidden.rename(origin)
    assert worker.publish_final_state(attempts=1) is True
    assert json.loads(git(origin, "show", "main:data/discovery.json"))[CITY]["relist"] is True


# ── merge robustness (Codex's two reproductions) ───────────────────────────
def test_a_null_local_record_never_drops_the_upstream_relist_mark():
    upstream = {CITY: {"at": "2026-12-06T22:45:00+05:30", "ok": False, "relist": True}}
    assert worker.merge_clocks({CITY: None}, upstream) == upstream
    assert worker.merge_clocks(upstream, {CITY: None}) == upstream
    assert worker.merge_clocks({CITY: "garbage"}, upstream)[CITY]["relist"] is True


@pytest.mark.parametrize("local_at, upstream_at, winner", [
    ("2026-12-06T22:50:00", "2026-12-06T17:15:00+00:00", "local"),      # naive = IST 22:50 > 22:45 IST
    ("2026-12-06T22:40:00", "2026-12-06T17:15:00+00:00", "upstream"),   # naive = IST 22:40 < 22:45 IST
    ("2026-12-06T17:20:00+00:00", "2026-12-06T22:45:00", "local"),
])
def test_naive_and_aware_times_compare_in_ist_without_raising(local_at, upstream_at, winner):
    local, upstream = {CITY: {"at": local_at, "movies": 1}}, {CITY: {"at": upstream_at, "movies": 2}}
    merged = worker.merge_clocks(local, upstream)
    assert merged[CITY]["movies"] == (1 if winner == "local" else 2)


@pytest.mark.parametrize("bad", [["2026"], 1733500000, None, "not a time", {"x": 1}])
def test_a_malformed_time_never_breaks_the_merge(bad):
    local = {CITY: {"at": bad, "movies": 1}}
    upstream = {CITY: {"at": "2026-12-06T22:45:00+05:30", "movies": 2, "relist": True}}
    merged = worker.merge_clocks(local, upstream)
    assert merged[CITY]["movies"] == 2 and merged[CITY]["relist"] is True


# ── adversarial review: interrupted rebase, concurrent remote, rewound remote ──

def test_a_rebase_left_by_a_killed_pull_is_settled_before_the_held_clock_returns(repo, remote, isolated_data):
    """A pull killed mid-rebase (no conflict) leaves a rebase directory and a
    held clock. Previously the index read as clean, the held clock was merged
    into the stopped rebase's tree and deleted, and the abort that followed
    reset it away. The rebase is now settled first."""
    origin, pred = remote
    # a local unpushed commit (e.g. a relist commit) and an upstream commit
    (isolated_data / "catalogue.json").write_text('{"local": 1}\n')
    git(repo, "commit", "-qam", "local work")
    (pred / "data" / "showtimes.json").write_text('{"x": 1}\n')
    git(pred, "add", "data"); git(pred, "commit", "-qm", "upstream"); git(pred, "push", "-q", "origin", "HEAD:main")
    git(repo, "fetch", "-q", "origin")
    # the worker had held a newer routine clock, then the pull was killed mid-rebase
    worker._held_path().write_text(clock_text("2026-12-06T23:59:00+05:30"))
    subprocess.run(["git", "-C", str(repo), "-c", "core.editor=true", "rebase", "--exec", "false", "origin/main"],
                   capture_output=True)
    assert worker._rebase_in_progress()
    assert worker.git_pull() is True
    clock = json.loads((isolated_data / "discovery.json").read_text())
    assert clock.get(CITY, {}).get("at") == "2026-12-06T23:59:00+05:30"


def test_final_publication_survives_the_remote_advancing_during_the_push(repo, remote, isolated_data, monkeypatch):
    origin, pred = remote
    (isolated_data / "discovery.json").write_text(clock_text("2026-12-06T22:49:00+05:30", relist=True))
    real = worker._git
    raced = []

    def racing(*args, **kw):
        if args and args[0] == "push" and not raced:
            raced.append(1)
            (pred / "data" / "showtimes.json").write_text('{"race": 1}\n')
            git(pred, "add", "data"); git(pred, "commit", "-qm", "race"); git(pred, "push", "-q", "origin", "HEAD:main")
        return real(*args, **kw)

    monkeypatch.setattr(worker, "_git", racing)
    assert worker.publish_final_state(attempts=2) is True
    assert json.loads(git(origin, "show", "main:data/discovery.json"))[CITY]["relist"] is True
    assert json.loads(git(origin, "show", "main:data/showtimes.json")) == {"race": 1}


def test_final_publication_with_a_conflicting_data_file_reports_failure_and_leaves_no_rebase(repo, remote, isolated_data):
    origin, pred = remote
    (isolated_data / "catalogue.json").write_text('{"local": 1}\n')
    (pred / "data" / "catalogue.json").write_text('{"remote": 1}\n')
    git(pred, "commit", "-qam", "remote"); git(pred, "push", "-q", "origin", "HEAD:main")
    assert worker.publish_final_state(attempts=1) is False
    assert not worker._rebase_in_progress() and git(repo, "ls-files", "--unmerged") == ""


def test_a_recovery_commit_rewound_off_the_remote_is_replayed_not_dropped(repo, remote, isolated_data):
    """The remote is rewound after a recovery commit was pushed. ``git pull
    --rebase`` would compute a fork point from the tracking reflog and drop
    the commit, and verification against the then-local state would pass.
    The worker rebases onto the fetched head and verifies what it set out to
    publish, so the mark is replayed and delivered."""
    origin, pred = remote
    (isolated_data / "discovery.json").write_text(clock_text("2026-12-06T22:49:00+05:30", relist=True))
    git(repo, "commit", "-qam", "relist"); git(repo, "push", "-q", "origin", "HEAD:main")
    git(repo, "fetch", "-q", "origin")
    base = git(repo, "rev-parse", "HEAD~1").strip()
    git(repo, "push", "-q", "-f", "origin", f"{base}:main")       # someone rewinds main
    assert worker.publish_final_state(attempts=1) is True
    assert json.loads(git(origin, "show", "main:data/discovery.json"))[CITY]["relist"] is True


def test_a_mark_lost_during_the_rebase_is_never_reported_published(repo, remote, isolated_data, monkeypatch):
    """Whatever drops the local commit (a Git behaviour change, a hook), the
    final step verifies the marks it set out to publish — read before any Git
    operation — not the local copy as it is afterwards."""
    origin, pred = remote
    (isolated_data / "discovery.json").write_text(clock_text("2026-12-06T22:49:00+05:30", relist=True))
    git(repo, "commit", "-qam", "relist (not yet pushed)")
    real = worker._git

    def dropping(*args, **kw):
        if args and args[0] == "rebase" and "--abort" not in args:
            return real("reset", "--hard", "--quiet", "FETCH_HEAD")   # the commit vanishes
        return real(*args, **kw)

    monkeypatch.setattr(worker, "_git", dropping)
    assert worker.publish_final_state(attempts=1) is False


# ── a kill at every Git step of a pull ─────────────────────────────────────
KILL_AT_STEP = """
import os, sys
from pathlib import Path
from monitor import worker
worker.REPO_ROOT = Path(sys.argv[1])
limit, calls = int(sys.argv[2]), []
real = worker._git
def git(*args, **kw):
    calls.append(args)
    if len(calls) == limit:
        os._exit(9)
    return real(*args, **kw)
worker._git = git
worker.git_pull()
print(len(calls))
"""


def pull_killed_at(repo, step):
    import os
    import sys

    return subprocess.run([sys.executable, "-c", KILL_AT_STEP, str(repo), str(step)], cwd=ROOT,
                          capture_output=True, text=True,
                          env={**os.environ, "PYTHONPATH": str(ROOT), "GITHUB_REF_NAME": "main"})


@pytest.mark.parametrize("relist", [True, False])
def test_a_kill_at_any_git_step_of_a_pull_loses_neither_the_mark_nor_the_clock(repo, remote, isolated_data,
                                                                               relist):
    """Kills a real worker process at each Git call of a pull in turn (the
    predecessor's clock is upstream, so the pull rebases), then publishes
    from a fresh process: the newest listing time and any re-list mark reach
    the remote every time."""
    origin, pred = remote
    newest = "2026-12-06T22:49:00+05:30"
    predecessor_pushes(pred, clock_text("2026-12-06T22:44:00+05:30"))
    (isolated_data / "discovery.json").write_text(clock_text(newest, relist=relist), encoding="utf-8")
    total = int(pull_killed_at(repo, 10_000).stdout.strip().splitlines()[-1])     # a full pull, unkilled
    assert total >= 8
    for step in range(1, total + 1):
        git(repo, "reset", "--hard", "--quiet", "HEAD")                            # fresh run each step
        git(repo, "push", "-q", "-f", "origin", f"{git(pred, 'rev-parse', 'HEAD').strip()}:main")
        git(repo, "reset", "--hard", "--quiet", git(pred, "rev-parse", "HEAD~1").strip())
        side = worker._held_path()
        side.unlink(missing_ok=True)
        (isolated_data / "discovery.json").write_text(clock_text(newest, relist=relist), encoding="utf-8")
        assert pull_killed_at(repo, step).returncode == 9, step
        assert worker.publish_final_state(attempts=1) is True, step
        published = json.loads(git(origin, "show", "main:data/discovery.json"))[CITY]
        assert published["at"] == newest and published.get("relist", False) is relist, step


# ── Codex blockers: patch-equivalent drop, timeout mid-rebase, older remote ──
def test_blocker1_a_patch_equivalent_recovery_commit_is_reapplied_not_lost(repo, remote, isolated_data):
    """Upstream independently applies the same change as the local recovery
    commit and then reverts it: rebase drops the local commit as
    patch-equivalent. Publication must re-apply the saved mark against the
    fetched remote, and no attempt may report success without it."""
    origin, pred = remote
    marked = clock_text("2026-12-06T22:49:00+05:30", relist=True)
    (isolated_data / "discovery.json").write_text(marked, encoding="utf-8")
    git(repo, "commit", "-qam", "recovery (local, unpushed)")
    (pred / "data" / "discovery.json").write_text(marked, encoding="utf-8")
    git(pred, "commit", "-qam", "same patch upstream")
    git(pred, "revert", "--no-edit", "HEAD")
    git(pred, "push", "-q", "origin", "HEAD:main")
    for attempt in (1, 2):
        ok = worker.publish_final_state(attempts=1)
        remote_clock = json.loads(git(origin, "show", "main:data/discovery.json"))
        has_mark = (remote_clock.get(CITY) or {}).get("relist") is True
        assert not ok or has_mark, f"attempt {attempt} reported success without the mark"
    assert ok and has_mark


TIMEOUT_AT_CONTINUE = """
import subprocess, sys
from pathlib import Path
from monitor import worker
worker.REPO_ROOT = Path(sys.argv[1])
real = worker._git
def git(*args, **kw):
    if "--continue" in args:
        raise subprocess.TimeoutExpired(["git", *args], 1)
    return real(*args, **kw)
worker._git = git
print(worker.git_pull())
"""


def test_blocker2_a_timeout_during_rebase_continue_never_loses_the_held_clock(repo, remote, isolated_data):
    import os
    import sys

    origin, pred = remote
    (isolated_data / "discovery.json").write_text(clock_text("2026-12-06T22:45:00+05:30", relist=True))
    git(repo, "commit", "-qam", "local recovery commit (unpushed)")
    newest = "2026-12-06T22:49:00+05:30"
    (isolated_data / "discovery.json").write_text(clock_text(newest, relist=True))   # routine, held
    predecessor_pushes(pred, clock_text("2026-12-06T22:44:00+05:30"))                  # conflicts with it
    result = subprocess.run([sys.executable, "-c", TIMEOUT_AT_CONTINUE, str(repo)], cwd=ROOT, capture_output=True,
                            text=True, env={**os.environ, "PYTHONPATH": str(ROOT), "GITHUB_REF_NAME": "main"})
    assert result.stdout.strip().splitlines()[-1] == "False", result.stderr[-1500:]
    # A fresh process recovers and publishes the newest timestamp.
    assert worker.publish_final_state(attempts=1) is True
    published = json.loads(git(origin, "show", "main:data/discovery.json"))[CITY]
    assert published["at"] == newest and published["relist"] is True


def test_blocker3_a_remote_clock_moved_backwards_is_not_accepted_and_retry_restores_it(repo, remote,
                                                                                       isolated_data):
    origin, pred = remote
    newest = "2026-12-06T22:49:00+05:30"
    (isolated_data / "discovery.json").write_text(clock_text(newest, relist=True))
    assert worker.publish_final_state(attempts=1) is True
    git(pred, "pull", "-q", "origin", "main")
    predecessor_pushes(pred, clock_text("2026-12-06T22:44:00+05:30", relist=True), "older clock, descendant")
    assert worker._remote_has_everything() is False                   # the remote went backwards
    assert worker.publish_final_state(attempts=1) is True              # retry restores the newest
    assert json.loads(git(origin, "show", "main:data/discovery.json"))[CITY]["at"] == newest
    assert worker._remote_has_everything() is True


def test_the_intended_clock_is_kept_until_the_remote_is_verified(repo, remote, isolated_data):
    origin, pred = remote
    (isolated_data / "discovery.json").write_text(clock_text("2026-12-06T22:49:00+05:30", relist=True))
    intended = worker._git_dir_file(worker.INTENDED_CLOCK)
    hidden = origin.with_name("origin-offline.git")
    origin.rename(hidden)
    assert worker.publish_final_state(attempts=1) is False
    assert json.loads(intended.read_text())[CITY]["relist"] is True        # kept for the retry
    hidden.rename(origin)
    assert worker.publish_final_state(attempts=1) is True
    assert not intended.exists()                                            # removed only once verified


# ── final review: a newer time learned during publication is what is verified ──
def test_a_timestamp_learned_during_publication_is_verified_and_kept_until_published(repo, remote, isolated_data,
                                                                                     monkeypatch):
    """The worker intends 22:49; reconciling with upstream during publication
    teaches it 22:55; before final verification another clone pushes a
    descendant restoring 22:49 with the same mark. Verification must be
    against 22:55: publication fails, the intended clock keeps 22:55, and a
    later publication delivers it."""
    origin, pred = remote
    (isolated_data / "discovery.json").write_text(clock_text("2026-12-06T22:49:00+05:30", relist=True))
    predecessor_pushes(pred, clock_text("2026-12-06T22:55:00+05:30", relist=True), "upstream knows 22:55")
    real_verify, raced = worker._remote_has_everything, []

    def verify_after_a_rollback(*args, **kwargs):
        if not raced:
            raced.append(1)
            git(pred, "pull", "-q", "origin", "main")
            predecessor_pushes(pred, clock_text("2026-12-06T22:49:00+05:30", relist=True), "descendant at 22:49")
        return real_verify(*args, **kwargs)

    monkeypatch.setattr(worker, "_remote_has_everything", verify_after_a_rollback)
    assert worker.publish_final_state(attempts=1) is False
    kept = json.loads(worker._git_dir_file(worker.INTENDED_CLOCK).read_text())[CITY]
    assert kept["at"] == "2026-12-06T22:55:00+05:30" and kept["relist"] is True
    monkeypatch.setattr(worker, "_remote_has_everything", real_verify)
    assert worker.publish_final_state(attempts=1) is True
    published = json.loads(git(origin, "show", "main:data/discovery.json"))[CITY]
    assert published["at"] == "2026-12-06T22:55:00+05:30" and published["relist"] is True
    assert not worker._git_dir_file(worker.INTENDED_CLOCK).exists()


# ── a failed intended-clock journal refresh never counts as reconciled ──────
def test_a_failed_journal_refresh_fails_publication_and_keeps_the_journal(repo, remote, isolated_data,
                                                                         monkeypatch):
    """The worker intends 22:49 and learns 22:55 from upstream during a
    settled pull; persisting 22:55 to the intended-clock journal fails with
    ENOSPC, and meanwhile another clone pushes a descendant restoring 22:49.
    The pull must not count as reconciled: publication fails, the journal
    stays on disk (never replaced by an older snapshot), and a retry with
    space again publishes 22:55. On the previous code the warning was
    swallowed and publication verified 22:49 and deleted the journal."""
    import errno

    origin, pred = remote
    (isolated_data / "discovery.json").write_text(clock_text("2026-12-06T22:49:00+05:30", relist=True))
    predecessor_pushes(pred, clock_text("2026-12-06T22:55:00+05:30", relist=True), "upstream knows 22:55")
    journal = worker._git_dir_file(worker.INTENDED_CLOCK)
    real_write, raced = worker._atomic_write, []

    def disk_full(path, text):
        if Path(path) == journal and "22:55" in text:
            if not raced:
                raced.append(1)
                git(pred, "pull", "-q", "origin", "main")
                predecessor_pushes(pred, clock_text("2026-12-06T22:49:00+05:30", relist=True),
                                   "descendant at 22:49")
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_write(path, text)

    monkeypatch.setattr(worker, "_atomic_write", disk_full)
    assert worker.publish_final_state(attempts=1) is False
    assert raced and journal.exists()                                      # retained
    assert json.loads(journal.read_text())[CITY]["relist"] is True
    assert json.loads(git(origin, "show", "main:data/discovery.json"))[CITY]["at"] == "2026-12-06T22:49:00+05:30"
    monkeypatch.setattr(worker, "_atomic_write", real_write)               # space again
    assert worker.publish_final_state(attempts=1) is True
    published = json.loads(git(origin, "show", "main:data/discovery.json"))[CITY]
    assert published["at"] == "2026-12-06T22:55:00+05:30" and published["relist"] is True
    assert not journal.exists()


def test_a_failed_journal_refresh_makes_the_pull_fail(repo, remote, isolated_data, monkeypatch):
    import errno

    origin, pred = remote
    (isolated_data / "discovery.json").write_text(clock_text("2026-12-06T22:49:00+05:30", relist=True))
    worker._record_intended()
    predecessor_pushes(pred, clock_text("2026-12-06T22:55:00+05:30", relist=True))
    journal = worker._git_dir_file(worker.INTENDED_CLOCK)
    real_write = worker._atomic_write

    def disk_full(path, text):
        if Path(path) == journal and "22:55" in text:                   # only the refresh after the pull
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_write(path, text)

    monkeypatch.setattr(worker, "_atomic_write", disk_full)
    assert worker.git_pull() is False
    assert json.loads(journal.read_text())[CITY]["at"] == "2026-12-06T22:49:00+05:30"   # not replaced
    assert not list(journal.parent.glob("ticketradar-*.tmp"))                         # no debris


def test_a_failed_atomic_write_keeps_the_old_journal_and_leaves_no_temporary(repo, isolated_data, monkeypatch):
    import errno
    import os

    (isolated_data / "discovery.json").write_text(clock_text("2026-12-06T22:49:00+05:30", relist=True))
    worker._record_intended()
    journal = worker._git_dir_file(worker.INTENDED_CLOCK)
    before = journal.read_text()

    def full(_fd):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "fsync", full)
    with pytest.raises(OSError):
        worker._atomic_write(journal, clock_text("2026-12-06T22:55:00+05:30", relist=True))
    assert journal.read_text() == before
    assert not list(journal.parent.glob("ticketradar-*.tmp"))
