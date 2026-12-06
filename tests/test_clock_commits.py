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
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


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


def test_the_end_of_job_step_still_commits_data_once_per_segment():
    [step] = [s for s in load("bookmyshow-monitor.yml")["jobs"]["check"]["steps"] if s.get("name") == "Commit state"]
    assert step["if"] == "${{ !cancelled() }}"
    assert "git add data/" in step["run"] and "[skip ci]" in step["run"]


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


def test_same_clock_path_autostash_conflict_is_preserved_and_cannot_be_staged(
        repo, isolated_data, monkeypatch):
    origin = repo / "origin.git"
    git(repo, "init", "-q", "--bare", str(origin))
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "-q", "origin", "HEAD:main")
    other = repo / "other"
    git(repo, "clone", "-q", "-b", "main", str(origin), str(other))
    git(other, "config", "user.name", "Review")
    git(other, "config", "user.email", "review@example.com")
    (other / "data" / "discovery.json").write_text('{"city": {"at": "remote"}}')
    git(other, "commit", "-qam", "remote clock")
    git(other, "push", "-q")
    (isolated_data / "discovery.json").write_text('{"city": {"relist": true}}')

    monkeypatch.setenv("GITHUB_REF_NAME", "main")
    assert worker.git_pull() is False
    original_conflict = git(repo, "ls-files", "--unmerged")
    assert "data/discovery.json" in original_conflict
    assert json.loads(git(repo, "show", "stash@{0}:data/discovery.json"))["city"]["relist"]
    assert worker.git_commit_and_push("do not commit a conflict") == (False, False)
    assert git(repo, "ls-files", "--unmerged") == original_conflict
    assert git(repo, "rev-parse", "HEAD") == git(other, "rev-parse", "HEAD")
