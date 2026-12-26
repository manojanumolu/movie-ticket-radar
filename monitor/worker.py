"""The long-running worker segment.

Why this exists
---------------
GitHub does not run a ``*/5`` cron every five minutes. Measured on this
repository (Sept 2026): scheduled runs landed at 03:57, 05:51, 10:42 and
16:14 — one to five *hours* apart. A monitor created at 02:55 was first
checked at 03:57. No amount of tuning the cron string changes that; it is
GitHub's scheduler, not ours.

So the schedule is demoted to a safety net and two things carry the real
cadence:

1. **Dispatch on start.** The UI dispatches this workflow the moment a monitor
   is saved, so the first check happens within about a minute of clicking
   START MONITORING rather than at the next time GitHub feels like it.
2. **A segment loop.** One run stays alive for up to ~50 minutes, ticking
   :func:`monitor.checker.run_once` every ``poll_seconds``. ``run_once``
   already skips monitors that aren't due, so a 10-minute monitor is checked
   about every 10 minutes and a 30-minute one about every 30 — the intervals
   the user picked actually mean something. Before every tick (the first
   one included) the segment pulls ``main`` so a monitor created or stopped
   in the UI mid-segment is picked up on the next tick. It commits a tick's
   changes under ``data/`` at once, except the routine discovery listing
   time, which the workflow's final step publishes once per segment
   (:func:`publish_final_state`). The clock is merged, never conflicted, when
   a pull brings in another copy of it (:func:`merge_clocks`).

When the segment's time is up and something is still being watched, it
dispatches the next segment before exiting. The workflow's concurrency group
guarantees segments never overlap, so a monitor can never be checked twice at
once. When nothing is running the segment exits at once and dispatches
nothing — an idle repository costs nothing and stays quiet.

Everything git-related is best effort and never raises: a failed push leaves
the commit in place and is retried on the next tick, and the workflow's final
"commit state" step is a second net under that.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from config.store import MONITOR_WORKFLOW, REPO_ROOT, dispatch_workflow, running_in_actions
from config.timezone import fmt_datetime, now_ist, parse_iso
from monitor import allowance
from monitor import metrics
from monitor.checker import ActiveSnapshot, RunReport, run_once
from monitor.models import Monitor
from monitor.state import (
    DUE_TOLERANCE_SECONDS,
    MonitorState,
    backend_report,
    count_monitors,
    fetch_monitor,
    load_monitors,
    load_monitors_for_checking,
    load_state,
    worker_store,
)
from platforms import access

DEFAULT_MAX_MINUTES = 50
DEFAULT_POLL_SECONDS = 30
GIT_TIMEOUT = 90

#: A tick that fails for a reason no retry will fix — the store refusing the
#: worker's credential, a request it calls invalid — fails the same way next
#: time. After this many in a row the segment stops and does *not* dispatch
#: a successor: a chain of segments that can only fail would otherwise
#: re-dispatch itself for ever. The schedule remains as the way back in once
#: the cause is fixed. Failures that pass (a timeout, a 429, a 5xx) never
#: count towards it: those are waited out, and the segment hands over as usual.
MAX_PERMANENT_FAILURES = 3
#: After a failed tick the next one waits the poll interval times this, per
#: consecutive failure, up to the cap — a store that is down is not asked
#: every thirty seconds.
FAILURE_BACKOFF_CAP = 4
#: The handover is one API call, and the only thing that starts the next
#: segment promptly. It is tried this many times before the schedule is left
#: to do it.
HANDOVER_ATTEMPTS = 3
HANDOVER_BACKOFF = 5.0   # seconds, doubled per attempt
#: The catalogue sync's twelve two-hour slots (every odd UTC hour; 06:30,
#: 08:30, … IST). A segment ending in one of them also starts the catalogue
#: workflow, after its own handover (:func:`start_catalogue_sync`).
CATALOGUE_WORKFLOW = "catalogue-sync.yml"
CATALOGUE_HOURS = frozenset(range(1, 24, 2))   # tools/catalogue_due.py SLOT_HOURS
#: The most a segment waits for the catalogue dispatch's answer. The next
#: segment is already dispatched but queued behind this run (one concurrency
#: slot), so every second spent here delays it: PyGithub's own timeout and
#: retries could otherwise hold the run for minutes when GitHub is slow.
CATALOGUE_DISPATCH_SECONDS = 20.0

#: Replaced by the tests so a retried handover costs no wall-clock time.
_sleep: Callable[[float], None] = time.sleep

#: Set to "1" to let a run inside GitHub Actions use the legacy JSON store on
#: purpose. Without it, Actions refuses to monitor production against JSON —
#: see :func:`preflight`. This exists so the legacy worker is still reachable
#: if it is ever needed, not as a routine setting.
ALLOW_JSON_WORKER = "TICKETRADAR_ALLOW_JSON_WORKER"


class WorkerConfigError(RuntimeError):
    """The worker is running in production but cannot reach the store that
    production's monitors actually live in."""


def _yn(value: bool) -> str:
    return "true" if value else "false"


def require_worker_backend(*, in_actions: bool, report=None) -> str:
    """State which store this run will use and, inside Actions, refuse
    anything but Firestore (see :func:`preflight`). Reads no documents, so a
    single-pass run can afford it every time. Returns the backend name."""
    report = report if report is not None else backend_report()
    print(f"[worker] backend={report.name}")
    print(f"[worker] firebase_project_configured={_yn(report.project_configured)}")
    print(f"[worker] service_account_configured={_yn(report.service_account_configured)}")

    if report.name != "firestore" and in_actions and os.environ.get(ALLOW_JSON_WORKER) != "1":
        if report.problem:
            print(f"[worker] reason: {report.problem}")
        print("[worker] FATAL: Firestore worker credentials are not configured "
              "correctly; refusing to fall back to JSON.")
        raise WorkerConfigError(
            f"the worker selected the {report.name} store inside GitHub Actions"
            + (f": {report.problem}" if report.problem else "")
        )
    return report.name


def preflight(*, in_actions: bool, monitor_id: str = "",
              at: datetime | None = None) -> tuple[str, list]:
    """Say which store this segment will use, and what it can see in it.

    Once the monitors moved to Firestore, a worker whose credentials do not
    work fell back to the legacy ``data/*.json`` files, found every monitor
    there long since stopped, reported "nothing running" and exited — in
    about half a minute, green, having checked nothing. That is the worst
    kind of failure: it looks exactly like an idle repository. So the
    selection is stated out loud before any work happens, and inside Actions
    a fallback to JSON is fatal rather than quiet.

    Nothing printed here is secret. The project id and the service account's
    contents never appear — only whether each one was usable.

    Returns ``(backend_name, monitors)`` so the caller need not read twice.
    """
    report = backend_report()
    require_worker_backend(in_actions=in_actions, report=report)

    # One read, so the segment's first decision is visible rather than
    # inferred from the fact that it exited. Deliberately not cached: the
    # worker has no Streamlit session and must see every tick's writes.
    # On Firestore only the ACTIVE monitors are read; the finished ones are
    # counted (one billed read), not fetched — they are kept for ever, and
    # reading them all at every start was most of an idle day's quota.
    total = None
    requested = None
    try:
        if report.name == "firestore":
            monitors = load_monitors_for_checking()
            total = count_monitors()
            if monitor_id:
                requested = next((m for m in monitors if m.id == monitor_id), None) or fetch_monitor(monitor_id)
        else:
            monitors = load_monitors()
            total = len(monitors)
            requested = next((m for m in monitors if m.id == monitor_id), None) if monitor_id else None
    except Exception as exc:  # noqa: BLE001 - a report, not a gate
        # This read only feeds the lines below. The store being unreachable
        # for a moment is the first tick's to deal with (it retries, and the
        # segment carries on) — not a reason to end the segment before it
        # has started, with nobody dispatched to take over.
        print(f"::warning::the store could not be read at start-up ({describe_failure(exc)}); "
              "the first tick will try again", flush=True)
        return report.name, []
    at = at or now_ist()
    running = [m for m in monitors if m.is_running(at)]
    print(f"[worker] monitor_count={total}")
    print(f"[worker] running_monitor_count={len(running)}")
    # Not which one, not even the beginning of it: this log is public, and the
    # mask set for the whole ID does not cover a part.
    print(f"[worker] requested_monitor={_yn(bool(monitor_id))}")
    print(f"[worker] requested_monitor_found={_yn(requested is not None)}")
    print(f"[worker] requested_monitor_status="
          f"{requested.status.value if requested is not None else 'N/A'}")
    if monitor_id and requested is None:
        # Distinguishable from "nothing running": the UI asked for a specific
        # monitor and this store does not have it.
        print(f"::warning::the dispatched monitor was not found in the "
              f"{report.name} store — it may belong to a different project")
    return report.name, monitors


@dataclass
class LoopReport:
    """What one segment did, tick by tick."""

    started_at: datetime
    ticks: int = 0
    reports: list[RunReport] = field(default_factory=list)
    commits: int = 0
    push_failures: int = 0
    handed_over: bool = False
    stopped_reason: str = ""
    #: Ticks that raised instead of finishing. The segment carried on.
    failed_ticks: int = 0
    #: Which store this segment actually used. In the summary so that a run
    #: which checked nothing can be told apart from one that was looking in
    #: the wrong place.
    backend: str = ""

    @property
    def emails_sent(self) -> int:
        return sum(r.emails_sent for r in self.reports)

    @property
    def would_send(self) -> list:
        """A dry run's alerts that a real run would have sent."""
        return [c for r in self.reports for c in r.would_send]

    @property
    def checks(self) -> int:
        return sum(len(r.checked) + len(r.failed) for r in self.reports)

    def summary(self) -> str:
        return (
            f"backend={self.backend or 'unknown'} "
            f"ticks={self.ticks} checks={self.checks} emails={self.emails_sent} "
            f"commits={self.commits} push_failures={self.push_failures} "
            f"failed_ticks={self.failed_ticks} "
            f"handed_over={self.handed_over} stopped={self.stopped_reason or 'time'}"
        )


def report_did_work(report: RunReport) -> bool:
    """Did this tick change anything on disk?"""
    return bool(report.checked or report.failed or report.expired)


def seconds_until_next_due(at: datetime, poll_seconds: int, *,
                           monitors: list[Monitor] | None = None,
                           state: dict[str, MonitorState] | None = None,
                           alignment_wait: tuple[str, datetime] | None = None,
                           paused_until: datetime | None = None) -> float | None:
    """How long to sleep: until the earliest due monitor, capped at the poll.

    ``paused_until``: BookMyShow is paused after HTTP 429 until then
    (``monitor.ratelimit``). Monitors due meanwhile cannot be checked, so the
    worker does not wake early for them: it keeps the ordinary poll and
    wakes on the pause's end, never in a tight loop.

    Returns None when nothing is running — the caller stops. Polling is
    capped so a monitor created in the UI is noticed within ``poll_seconds``
    even while every existing monitor is minutes away from being due.

    ``monitors`` and ``state`` are what the tick that just ran read (and, if
    it changed them, wrote back), so this need not read the same two
    collections again seconds later. They are this tick's and nobody
    else's: the next tick starts from a fresh read, so a monitor stopped or
    created meanwhile is seen exactly as soon as it was before.
    """
    if monitors is None:
        monitors = load_monitors_for_checking()
    monitors = [m for m in monitors if m.is_running(at)]
    if not monitors:
        return None
    if state is None:
        state = load_state()
    soonest = None
    for m in monitors:
        ms = state.get(m.id)
        nxt = ms.next_check_at(m.interval_minutes) if ms is not None else None
        if alignment_wait and m.id == alignment_wait[0]:
            nxt = alignment_wait[1]
        due_in = 0.0 if nxt is None else (nxt - at).total_seconds()
        soonest = due_in if soonest is None else min(soonest, due_in)
    soonest = soonest if soonest is not None else 0.0
    if paused_until is not None and paused_until > at:
        soonest = max(soonest, (paused_until - at).total_seconds())
    if alignment_wait:
        # Re-read active monitors on the normal poll even during a hold.
        # An overdue wake needs no extra sleep.
        return max(0.0, min(soonest, float(poll_seconds)))
    # Wake exactly on the interval when it is close. is_due()'s tolerance
    # exists for scheduler jitter; a segment has none, so it must not land a
    # poll inside the tolerance window and run 30s early every time.
    if soonest <= poll_seconds + DUE_TOLERANCE_SECONDS:
        return max(1.0, soonest)
    return float(poll_seconds)


# ──────────────────────────────────────────────────────────────────────────
# git plumbing — only used inside Actions
# ──────────────────────────────────────────────────────────────────────────
def _git(*args: str, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(REPO_ROOT), *args],
        capture_output=True, text=True, timeout=GIT_TIMEOUT, check=check,
    )


def _branch() -> str:
    return os.environ.get("GITHUB_REF_NAME", "") or "main"


def git_configure() -> None:
    _git("config", "user.name", "github-actions[bot]")
    _git("config", "user.email", "github-actions[bot]@users.noreply.github.com")


DISCOVERY_PATH = "data/discovery.json"


def _parse_clock(raw: str | None) -> dict | None:
    if raw is None:
        return None
    try:
        clock = json.loads(raw)
    except ValueError:
        return None
    return clock if isinstance(clock, dict) else None


def _clock_time(record: dict) -> datetime | None:
    """A city record's listing time, read as the rest of the project reads
    times (``config.timezone.parse_iso``: a naive time is IST), or None when
    it is missing or malformed — never an exception."""
    value = record.get("at")
    if not isinstance(value, str):
        return None
    try:
        return parse_iso(value)
    except (TypeError, ValueError, OverflowError):
        return None


def merge_clocks(local: dict, upstream: dict) -> dict:
    """One discovery clock from two versions of it, deterministically.

    Per city the record with the newer ``at`` wins (the local one on a tie or
    when a time cannot be read: it is this process's own, newest knowledge).
    A ``relist`` mark on *either* side is kept: it means a listing's events
    were never stored, and only a listing that stores them clears it — so a
    merge never forgets one. At worst it costs one extra listing.
    """
    merged: dict = {}
    for key in sorted(set(local) | set(upstream)):
        mine, theirs = local.get(key), upstream.get(key)
        if not isinstance(mine, dict) or not isinstance(theirs, dict):
            # A malformed (null, non-object) copy carries nothing; the valid
            # copy — and any re-list mark in it — is kept whole.
            if isinstance(mine, dict):
                merged[key] = dict(mine)
            elif isinstance(theirs, dict):
                merged[key] = dict(theirs)
            else:
                merged[key] = mine if key in local else theirs
            continue
        mine_at, theirs_at = _clock_time(mine), _clock_time(theirs)
        newer = theirs if (mine_at is None and theirs_at is not None) or (
            mine_at is not None and theirs_at is not None and theirs_at > mine_at) else mine
        record = dict(newer)
        if mine.get("relist") is True or theirs.get("relist") is True:
            record["relist"] = True
        merged[key] = record
    return merged


def _atomic_write(path: Path, text: str) -> None:
    """Write-then-rename, flushed to disk: a process killed mid-write leaves
    either the old file or the new one, never a truncated one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # The temporary file lives in the Git directory (same file system, never
    # staged by ``git add data/`` if a kill leaves it behind).
    tmp = _held_path().with_name(f"ticketradar-{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        # The old file is untouched; leave no partial temporary behind.
        tmp.unlink(missing_ok=True)
        raise


def _write_clock(clock: dict) -> None:
    # The format config.store.write_json uses, so a merge adds no noise.
    _atomic_write(REPO_ROOT / DISCOVERY_PATH, json.dumps(clock, indent=2, ensure_ascii=False) + "\n")


def _unmerged_paths() -> set[str] | None:
    result = _git("ls-files", "--unmerged")
    if result.returncode:
        return None
    return {line.split("\t", 1)[1] for line in result.stdout.splitlines() if "\t" in line}


def _rebase_in_progress() -> bool:
    for name in ("rebase-merge", "rebase-apply"):
        result = _git("rev-parse", "--git-path", name)
        if result.returncode == 0 and result.stdout.strip():
            path = Path(result.stdout.strip())
            if (path if path.is_absolute() else REPO_ROOT / path).exists():
                return True
    return False


def _merge_conflicted_clock() -> bool:
    """Resolve an unmerged ``data/discovery.json`` from its two sides (index
    stages 2 and 3) with :func:`merge_clocks`. Only the clock: any other
    unmerged path is left alone and reported as unresolved."""
    if _unmerged_paths() != {DISCOVERY_PATH}:
        return False
    sides = [_parse_clock(r.stdout) if r.returncode == 0 else None
             for r in (_git("show", f":2:{DISCOVERY_PATH}"), _git("show", f":3:{DISCOVERY_PATH}"))]
    if sides[0] is None and sides[1] is None:
        return False
    two, three = (side if side is not None else {} for side in sides)
    # Stage 3 is the side being applied (this worker's own commit or its
    # stashed clock); stage 2 is what it is applied onto.
    _write_clock(merge_clocks(three, two))
    print("::warning::[worker] data/discovery.json conflicted; merged deterministically "
          "(newest listing time per city, every re-list mark kept)")
    return True


def _finish_rebase() -> bool:
    """Carry a rebase that stopped on a clock conflict through to the end."""
    for _ in range(50):                       # one round per replayed commit
        if not _rebase_in_progress():
            return _unmerged_paths() == set()
        if not _merge_conflicted_clock():
            return False
        if _git("add", "--", DISCOVERY_PATH).returncode:
            return False
        step = _git("-c", "core.editor=true", "rebase", "--continue")
        if step.returncode and _unmerged_paths() == set() and _rebase_in_progress():
            # The merged clock equals what the commit is replayed onto: the
            # commit has nothing left to add.
            step = _git("rebase", "--skip")
        if step.returncode and _unmerged_paths() != {DISCOVERY_PATH}:
            return False
    return False


def _recover_index() -> bool:
    """Leave no unresolved state behind from an earlier pull. A rebase left
    by a killed pull is finished when it stopped only on the clock, otherwise
    aborted (back to the branch as it was, autostash re-applied); a conflicted
    clock is merged; anything else is reported and blocks staging."""
    if _rebase_in_progress():
        if not (_unmerged_paths() == {DISCOVERY_PATH} and _finish_rebase()):
            _git("rebase", "--abort")
        if _rebase_in_progress():
            print("::error::worker Git rebase could not be finished or aborted; state will not be staged")
            return False
    unmerged = _unmerged_paths()
    if unmerged == set():
        return True
    if unmerged == {DISCOVERY_PATH} and _merge_conflicted_clock():
        # A conflicted stash application: the merged clock stays a work-tree
        # change, like any other uncommitted clock.
        return _git("reset", "--quiet", "--", DISCOVERY_PATH).returncode == 0 and _unmerged_paths() == set()
    print("::error::worker Git index could not be verified as resolved; state will not be staged")
    return False


def _index_is_resolved() -> bool:
    if _unmerged_paths() == set():
        return True
    print("::error::worker Git index could not be verified as resolved; state will not be staged")
    return False


#: Where an uncommitted clock is kept while a pull runs: inside the Git
#: directory, so it survives this process (a killed pull) and is merged back
#: by the next pull or by the workflow's final step on the same runner.
HELD_CLOCK = "ticketradar-held-discovery.json"


#: The clock this worker means to publish: per city its newest listing time
#: and its re-list mark, recorded at every point where the worker commits a
#: clock change (and at the start of the final step). It lives beside the
#: held clock and is removed only once a fetched remote is verified to hold
#: all of it, so a local commit that a rebase drops (patch-equivalent
#: upstream, a rewound remote) or a remote that later moves backwards is
#: re-applied rather than forgotten.
INTENDED_CLOCK = "ticketradar-intended-discovery.json"


def _git_dir_file(name: str) -> Path:
    result = _git("rev-parse", "--git-path", name)
    if result.returncode or not result.stdout.strip():
        raise subprocess.SubprocessError("no git directory")
    path = Path(result.stdout.strip())
    return path if path.is_absolute() else REPO_ROOT / path


def _held_path() -> Path:
    return _git_dir_file(HELD_CLOCK)


def _load_intended() -> dict | None:
    path = _git_dir_file(INTENDED_CLOCK)
    try:
        return _parse_clock(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def _working_clock() -> dict | None:
    try:
        return _parse_clock((REPO_ROOT / DISCOVERY_PATH).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except OSError:
        return None


def _record_intended() -> None:
    """The work tree's clock is now what this worker means to publish."""
    clock = _working_clock()
    if clock is not None:
        _atomic_write(_git_dir_file(INTENDED_CLOCK), json.dumps(clock, indent=2, ensure_ascii=False) + "\n")


def _learn_into_intended() -> None:
    """After a settled pull: the pending intended clock takes every newer
    valid listing time (and mark) the pull taught the work tree, written
    atomically, so verification asks the remote for the newest known state.
    Only while a publication is pending (the file exists)."""
    intended = _load_intended()
    if intended is None:
        return
    current = _working_clock()
    if current is None:
        return
    learned = merge_clocks(intended, current)
    if learned != intended:
        _atomic_write(_git_dir_file(INTENDED_CLOCK), json.dumps(learned, indent=2, ensure_ascii=False) + "\n")


def _reapply_intended() -> None:
    """Bring the work tree's clock up to the intended one: newest listing
    time per city, every intended re-list mark (``merge_clocks``)."""
    intended = _load_intended()
    if not intended:
        return
    current = _working_clock()
    merged = merge_clocks(current, intended) if current is not None else intended
    if merged != current:
        _write_clock(merged)
        print("[worker] re-applied the intended discovery clock over the pulled one")


def _unpublished_relist() -> bool | None:
    """Does the work tree's clock carry re-list marks that HEAD does not
    (or lack ones it has)? None when it cannot be read."""
    try:
        previous = _git("show", f"HEAD:{DISCOVERY_PATH}")
        current = (REPO_ROOT / DISCOVERY_PATH).read_text(encoding="utf-8")
        return _relist_regions(previous.stdout if previous.returncode == 0 else "{}") != _relist_regions(current)
    except FileNotFoundError:
        return False
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _secure_recovery_state() -> bool:
    """Commit a re-list change before a pull may touch the work tree, so it
    is never only in the work tree (or in this process) when the pull runs.
    The commit is pushed straight after the pull. False: it could not be
    secured, and the pull must not run."""
    changed = data_changes()
    if changed is None:
        return False
    if DISCOVERY_PATH not in changed:
        return True
    unpublished = _unpublished_relist()
    if unpublished is False:
        return True                      # routine telemetry: held, not committed
    if unpublished is None:
        # Unreadable: discovery reads it as empty and rewrites it. Nothing in
        # it can be recovered, but it is not discarded either: it is held.
        return True
    _record_intended()
    commit = _git("commit", "--quiet", "-m", "chore: discovery recovery state [skip ci]", "--", DISCOVERY_PATH)
    if commit.returncode:
        print(f"::warning::[worker] re-list change could not be committed; not pulling this tick "
              f"({(commit.stderr or commit.stdout).strip()[:200]})")
        return False
    return True


def _hold_clock() -> bool:
    """Take an uncommitted clock out of the work tree before a pull, so the
    pull can never conflict on it. The copy is written to disk (``HELD_CLOCK``)
    *before* the work tree is touched. Returns whether a clock is held."""
    changed = data_changes()
    if not changed or DISCOVERY_PATH not in changed:
        return False
    path = REPO_ROOT / DISCOVERY_PATH
    try:
        held = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False
    _atomic_write(_held_path(), held)
    if _git("cat-file", "-e", f"HEAD:{DISCOVERY_PATH}").returncode == 0:
        if _git("checkout", "HEAD", "--", DISCOVERY_PATH).returncode:
            raise subprocess.SubprocessError("could not set the clock aside")
    else:
        path.unlink(missing_ok=True)
    return True


def _restore_held() -> None:
    """Merge a held clock back into the work tree (after a pull, or after a
    process that held one was killed) and only then remove the held copy.
    Idempotent: merging the same copy twice changes nothing."""
    side = _held_path()
    if not side.exists():
        return
    if _rebase_in_progress() or _unmerged_paths() != set():
        # The work tree belongs to an unfinished rebase: merging into it and
        # deleting the copy would let a later abort reset the clock away.
        # Kept until the rebase is finished or aborted (the next pull or the
        # final step settles it first).
        return
    held = side.read_text(encoding="utf-8")
    mine = _parse_clock(held)
    path = REPO_ROOT / DISCOVERY_PATH
    try:
        current = _parse_clock(path.read_text(encoding="utf-8"))
    except OSError:
        current = None
    if mine is None:
        # Unreadable before the pull: discovery would have read it as empty
        # and rewritten it. Nothing in it can be recovered; keep the pulled one.
        print("::warning::[worker] uncommitted data/discovery.json was unreadable; kept the pulled clock")
        if current is None:
            _atomic_write(path, held)
    else:
        _write_clock(merge_clocks(mine, current) if current is not None else mine)
    side.unlink()


def _ahead() -> bool:
    result = _git("rev-list", "--count", f"origin/{_branch()}..HEAD")
    return result.returncode == 0 and result.stdout.strip() not in ("", "0")


def git_pull() -> bool:
    """Bring in what landed on main since the last tick. Never raises.

    The discovery clock is usually uncommitted (routine listing times are
    published once per segment). A re-list change in it is committed first
    (:func:`_secure_recovery_state`); the routine rest is copied to disk,
    set aside, and merged back after the pull (:func:`merge_clocks`), so a
    clock committed meanwhile — the previous segment's final commit, which
    lands after it starts this one — can never leave a conflict, and a
    process killed mid-pull loses nothing. The pull is a fetch and a rebase
    onto exactly what was fetched (never ``git pull``'s fork-point guess). A
    rebase of a local commit that conflicts on the clock is merged the same
    way; any other conflict is aborted. Returns False when nothing was pulled.
    """
    pulled = False
    try:
        # A previous pull was killed: settle its rebase first (an abort resets
        # the work tree), then merge back the clock it held.
        if _recover_index():
            _restore_held()
            if _secure_recovery_state():
                _hold_clock()
                # Fetch, then rebase onto exactly what was fetched. Not ``git
                # pull --rebase``: it computes a fork point from the
                # remote-tracking reflog and silently drops a local commit that
                # was once pushed and then rewound off the remote. An explicit
                # upstream replays every local commit whose change is not
                # already upstream.
                result = _git("fetch", "--quiet", "origin", _branch())
                if result.returncode == 0:
                    result = _git("rebase", "--autostash", "--quiet", "FETCH_HEAD")
                if result.returncode != 0 and not (_rebase_in_progress() and _finish_rebase()):
                    print(f"[worker] git pull failed: {(result.stderr or result.stdout).strip()[:300]}")
                    if _rebase_in_progress():
                        _git("rebase", "--abort")
                else:
                    pulled = _recover_index()
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"[worker] git pull failed: {exc}")
        pulled = False
    # Settling the pull is part of the pull: the held clock goes back, the
    # intended clock is re-applied, and every newer time it taught is written
    # to the pending journal. If any of that cannot be written (a full disk),
    # the pull is not reconciled: it fails, so no caller (the final step
    # above all) verifies against a journal older than what it learned. The
    # journal on disk is left as it was, never replaced by an older copy.
    try:
        _restore_held()
        if not _rebase_in_progress() and _unmerged_paths() == set():
            _reapply_intended()
            _learn_into_intended()
    except (OSError, subprocess.SubprocessError) as exc:
        global _UNRECONCILED
        _UNRECONCILED = True
        print(f"::warning::[worker] pull not reconciled: discovery state could not be written ({exc}); "
              "the held and intended clocks stay on disk for the next attempt")
        return False
    return pulled


#: Set when a pull could not write what it learned (the held clock back, the
#: re-applied clock, the refreshed intended journal). Within one final
#: publication it is sticky: a later pull can overwrite the work tree (a
#: fast-forward to an older descendant) and leave nothing newer to refresh,
#: so nothing after an unreconciled pull may verify or succeed.
_UNRECONCILED = False


def data_changes() -> set[str] | None:
    """Paths under data/ that differ from HEAD (staged or not, new files
    included). None when git cannot say — the caller then commits as before."""
    try:
        result = _git("status", "--porcelain", "--untracked-files=all", "--", "data/")
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return {line[3:].strip().strip('"') for line in result.stdout.splitlines() if len(line) > 3}


def _relist_regions(raw: str) -> set[str]:
    clock = json.loads(raw)
    if not isinstance(clock, dict):
        raise ValueError("invalid discovery clock")
    return {region for region, entry in clock.items()
            if isinstance(entry, dict) and entry.get("relist") is True}


def worth_committing(*, did_work: bool = True) -> bool:
    """Publish changes to the durable re-list flag as soon as they happen."""
    changed = data_changes()
    if changed is None:
        return did_work
    if did_work and changed - {DISCOVERY_PATH}:
        return True
    if DISCOVERY_PATH not in changed:
        return False
    # Unreadable (None): discovery replaces unreadable JSON on a later tick.
    return _unpublished_relist() is True


def _push_state(attempts: int = 3) -> bool:
    try:
        for attempt in range(1, attempts + 1):
            if git_pull() and _git("push", "--quiet", "origin", f"HEAD:{_branch()}").returncode == 0:
                return True
            if attempt < attempts:
                time.sleep(attempt * 3)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"[worker] git push failed: {exc}")
    print("[worker] could not push state; the commit stays local and is retried next tick")
    return False


def git_commit_and_push(message: str, attempts: int = 3) -> tuple[bool, bool]:
    """Commit data/ and push. Returns (committed, pushed). Never raises."""
    try:
        if not _index_is_resolved() or _git("add", "data/").returncode:
            return False, False
        diff = _git("diff", "--cached", "--quiet").returncode
        if diff == 0:
            return False, True
        if diff != 1:
            return False, False
        if DISCOVERY_PATH in (data_changes() or set()) or _git(
                "diff", "--cached", "--quiet", "--", DISCOVERY_PATH).returncode == 1:
            _record_intended()
        commit = _git("commit", "--quiet", "-m", message)
        if commit.returncode != 0:
            print(f"[worker] git commit failed: {(commit.stderr or commit.stdout).strip()[:300]}")
            return False, False
        return True, _push_state(attempts)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"[worker] git failed: {exc}")
        return False, False


def _local_relist() -> set[str] | None:
    try:
        return _relist_regions((REPO_ROOT / DISCOVERY_PATH).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return set()
    except (OSError, ValueError):
        return None


def _remote_has_everything(intended: dict | None = None) -> bool:
    """Verified, not assumed: fetch the branch, then require that HEAD is
    contained in it, that nothing under data/ is left uncommitted, and that
    every re-list mark in the local clock — and every one this publication
    set out to deliver (``intended``, read before any Git operation could
    change the local copy) — is in the remote clock."""
    if _git("fetch", "--quiet", "origin", _branch()).returncode:
        print("::error::[worker] could not fetch the branch to verify the publication")
        return False
    if _git("merge-base", "--is-ancestor", "HEAD", "FETCH_HEAD").returncode:
        print("::error::[worker] local monitoring state is not on the remote")
        return False
    if data_changes() != set():
        print("::error::[worker] uncommitted monitoring state remains under data/")
        return False
    local = _local_relist()
    if local is None:
        print("::error::[worker] the local discovery clock is unreadable; publication not verified")
        return False
    remote = _git("show", f"FETCH_HEAD:{DISCOVERY_PATH}")
    try:
        published = _relist_regions(remote.stdout) if remote.returncode == 0 else set()
    except ValueError:
        published = set()
    if intended is None:
        intended = _working_clock() or {}
    wanted = {city for city, record in (intended or {}).items()
              if isinstance(record, dict) and record.get("relist") is True}
    if not (local | wanted) <= published:
        print("::error::[worker] a re-list mark is missing from the remote clock")
        return False
    remote_clock = _parse_clock(remote.stdout) if remote.returncode == 0 else None
    for city, record in (intended or {}).items():
        when = _clock_time(record) if isinstance(record, dict) else None
        if when is None:
            continue
        theirs = (remote_clock or {}).get(city)
        remote_when = _clock_time(theirs) if isinstance(theirs, dict) else None
        if remote_when is None or remote_when < when:
            # Counted, not named: the city key is harmless but stays terse.
            print("::error::[worker] the remote clock is missing or older than a listing time to publish")
            return False
    return True


def publish_final_state(attempts: int = 3) -> bool:
    """The workflow's final step: commit what is left under data/ (the
    deferred discovery clock, and a clock held by a pull that was killed) and
    push it along with any commit an earlier tick could not push. Returns
    True only after :func:`_remote_has_everything` has verified, against a
    fresh fetch, that the remote holds the intended clock: every re-list mark
    and each city's newest listing time (or a newer one). The intended clock
    is kept on disk until then, so a retry re-applies whatever a rebase
    dropped or the remote lost. Idempotent: a verified state commits and
    pushes nothing more. Never raises."""
    global _UNRECONCILED
    _UNRECONCILED = False
    try:
        git_configure()
        if not _recover_index():
            return False
        _restore_held()
        _reapply_intended()
        _record_intended()
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
        # A pull can re-apply the intended clock over what it fetched; that
        # re-application is committed and pushed in the next round.
        rounds = max(2, attempts)
        for round_ in range(1, rounds + 1):
            # Commit what is local (nothing, when nothing changed), then always
            # pull and push: the pull is what re-applies the intended clock
            # over a remote that lost part of it.
            committed, pushed = git_commit_and_push(f"chore: monitoring state {stamp} [skip ci]", 1)
            if _UNRECONCILED:
                break
            # Verified against the intended clock as it is now — including
            # newer times learned while reconciling — never an earlier copy.
            if (committed or pushed) and _push_state(1) and not _UNRECONCILED and data_changes() == set() \
                    and _remote_has_everything(_load_intended() or {}):
                _git_dir_file(INTENDED_CLOCK).unlink(missing_ok=True)
                print("[worker] monitoring state verified on the remote")
                return True
            if _UNRECONCILED:
                break
            if round_ < rounds:
                time.sleep(round_ * 3)
        if _UNRECONCILED:
            print("::error::[worker] a pull could not record what it learned; publication not verified — "
                  "the intended clock stays on disk for the retry")
        return False
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"[worker] final publish failed: {exc}")
        return False


def hand_over(attempts: int = HANDOVER_ATTEMPTS) -> bool:
    """Dispatch the next segment. Only meaningful inside Actions. Never raises.

    Tried a few times, because a segment that ends without a successor
    leaves every monitor waiting on GitHub's schedule — hours, as measured.
    A dispatch that did reach GitHub but whose answer was lost may be sent
    twice; the workflow's concurrency group keeps one run and at most one
    waiting, so two segments still never run at once.
    """
    message = ""
    for attempt in range(1, max(1, attempts) + 1):
        try:
            ok, message = dispatch_workflow(
                MONITOR_WORKFLOW, {"force": "false", "dry_run": "false", "monitor_id": ""})
        except Exception as exc:  # noqa: BLE001 - dispatch_workflow never raises; nor may this
            ok, message = False, f"unexpected {type(exc).__name__}"
        if ok:
            print("[worker] next segment: dispatched"
                  + (f" (attempt {attempt})" if attempt > 1 else ""))
            return True
        if attempt < attempts:
            print(f"[worker] next segment: dispatch attempt {attempt} failed — {message}; retrying")
            _sleep(HANDOVER_BACKOFF * (2 ** (attempt - 1)))
    print(f"::warning::next segment NOT dispatched after {max(1, attempts)} attempt(s) — {message}. "
          "Monitoring resumes on the schedule, or when a monitor is next saved.")
    return False


def start_catalogue_sync(at: datetime, *, budget: float = CATALOGUE_DISPATCH_SECONDS) -> bool:
    """Start the catalogue sync when this segment ends in one of its slots.
    Best effort: one attempt, never raises, never retried, and called only
    after :func:`hand_over`, so it can neither delay nor prevent the next
    segment.

    Why the worker: GitHub creates few of this repository's scheduled runs,
    and a ``workflow_run`` trigger on this workflow never fires, because the
    segments are dispatched with the run's ``GITHUB_TOKEN`` and GitHub
    starts no workflow from that token's events — except a
    ``workflow_dispatch``, the same call the handover makes.

    ``scheduled=true`` tells the catalogue workflow this is not a person
    pressing the button: it syncs only when the last recorded sync is
    older than the current slot (``tools/catalogue_due.py``), so two segments
    ending in the same hour, or a late cron run, never sync a slot twice.
    Only from ``main``: a segment of another branch starts nothing here.

    The call runs on a daemon thread and is waited for at most ``budget``
    seconds: the run ends then whatever GitHub is doing, so the queued next
    segment is never held longer than that."""
    if at.astimezone(timezone.utc).hour not in CATALOGUE_HOURS:
        return False
    if (os.environ.get("GITHUB_REF_NAME") or "main") != "main":
        return False
    answer: dict[str, tuple[bool, str]] = {}

    def attempt() -> None:
        try:
            answer["result"] = dispatch_workflow(CATALOGUE_WORKFLOW, {"scheduled": "true"}, ref="main")
        except Exception as exc:  # noqa: BLE001 - dispatch_workflow never raises; nor may this
            answer["result"] = (False, f"unexpected {type(exc).__name__}")

    try:
        caller = threading.Thread(target=attempt, name="catalogue-dispatch", daemon=True)
        caller.start()
        caller.join(max(0.0, budget))
    except Exception as exc:  # noqa: BLE001 - a thread that cannot start is just a failed attempt
        answer.setdefault("result", (False, f"unexpected {type(exc).__name__}"))
    ok, message = answer.get("result", (False, f"no answer from GitHub within {budget:g}s (not waited for; "
                                            "the request may still go through)"))
    print("[worker] catalogue sync: dispatched" if ok
          else f"::warning::catalogue sync not dispatched — {message}. The catalogue's own "
               "schedule remains, and the next segment in a catalogue hour tries again.", flush=True)
    return bool(ok)


def describe_failure(exc: BaseException) -> str:
    """A failure for a public log: what kind it was, and an HTTP status when
    it has one. Never the exception's own text — a store's error message can
    name a document, and a credential error can quote one."""
    status = getattr(exc, "status", 0)
    return f"{type(exc).__name__}{f' HTTP {status}' if status else ''}"


def is_permanent(exc: BaseException) -> bool:
    """Will the same tick fail the same way if simply run again?

    Only a store error that says so about itself (``FirestoreError`` with a
    non-retryable status: a refused credential, an invalid request) and a
    configuration error count. Anything else — including an exception this
    module has never seen — is treated as passing, because stopping a
    segment is the more expensive mistake.
    """
    if isinstance(exc, WorkerConfigError):
        return True
    transient = getattr(exc, "transient", None)
    return transient is False


# ──────────────────────────────────────────────────────────────────────────
# The segment
# ──────────────────────────────────────────────────────────────────────────
def run_loop(
    *,
    max_minutes: int = DEFAULT_MAX_MINUTES,
    poll_seconds: int = DEFAULT_POLL_SECONDS,
    force: bool = False,
    monitor_id: str = "",
    notifier=None,
    use_git: bool | None = None,
    chain: bool | None = None,
    clock: Callable[[], datetime] = now_ist,
    sleeper: Callable[[float], None] = time.sleep,
    dry_run: bool = False,
) -> LoopReport:
    """Tick until the segment's time is up or nothing is left to watch.

    ``force`` and ``monitor_id`` apply to the *first* tick only: they are how
    a dispatch from the UI gets a brand-new monitor checked immediately. Every
    later tick serves all monitors at their own intervals — a segment must
    never spend fifty minutes watching one alert because it was started for
    it.

    ``dry_run`` makes the segment a single read-only pass
    (``run_once(dry_run=True)``: nothing sent, nothing written, no git), and
    it never hands over. It is one pass because a segment holds the
    workflow's only slot: a dry run that ticked for fifty minutes would be
    fifty minutes in which no real alert could go out. It never hands over
    because the handover starts a *real* segment on the ref this run is on
    (``GITHUB_REF_NAME``): from a dry run dispatched on a feature branch that
    was a real worker run of the branch's own code, with the production
    secrets, chaining itself on that branch. A dry run starts nothing, on any
    branch; the real chain on ``main`` continues on its own handovers and the
    schedule.
    """
    in_actions = running_in_actions()
    # A dry run writes nothing, so there is never anything to commit — and it
    # does not pull or push either.
    use_git = False if dry_run else (in_actions if use_git is None else use_git)
    chain = in_actions if chain is None else chain

    started = clock()
    deadline = started + timedelta(minutes=max_minutes)
    # Keep a normal poll's margin for work and handover after an aligned tick.
    align_before = None if dry_run else deadline - timedelta(seconds=poll_seconds)
    loop = LoopReport(started_at=started)
    print(f"[worker] segment start {fmt_datetime(started)} IST · up to {max_minutes} min · "
          f"poll {poll_seconds}s · git={'on' if use_git else 'off'} · chain={'on' if chain else 'off'}")

    if access.nothing_to_ask():
        # No successor and no catalogue sync: the schedule looks in again.
        loop.stopped_reason = "BookMyShow access is not approved"
        print(f"::notice::{access.PAUSED}. Nothing was requested; monitors and history are unchanged.", flush=True)
        return loop

    # Before any work: which store, and what is in it. Raises inside Actions
    # rather than monitoring production against the legacy JSON files.
    loop.backend = preflight(in_actions=in_actions, monitor_id=monitor_id, at=started)[0]

    if not dry_run:
        allowance.resume(worker_store(), started)
    if use_git:
        git_configure()

    first = True
    known_state: dict[str, MonitorState] | None = None
    known_active: ActiveSnapshot | None = None
    #: State records a tick changed but could not save (``run_once``): held
    #: here, in this process, and handed to the next tick so that nobody is
    #: emailed or checked twice while the store is failing.
    carry: dict[str, MonitorState] = {}
    failures_in_a_row = 0
    permanent_in_a_row = 0
    retry_push = False
    at = started

    def publish_tick_state(at: datetime, *, did_work: bool) -> None:
        nonlocal retry_push
        if use_git and worth_committing(did_work=did_work):
            committed, pushed = git_commit_and_push(
                f"chore: monitoring state {at.strftime('%Y-%m-%dT%H:%M')} IST [skip ci]"
            )
            if committed:
                retry_push = not pushed
            loop.commits += int(committed)
            loop.push_failures += int(committed and not pushed)

    # Whatever goes wrong inside the loop, the segment's last act is to decide
    # about its successor. Before this, an exception in any tick left the
    # function by the nearest exit and the handover below was never reached.
    try:
        while True:
            try:
                # Every tick pulls first, the first one included: the next
                # segment is started before this one's final commit lands,
                # so its checkout is one commit short of the clock.
                if use_git:
                    if retry_push:
                        retry_push = not _push_state(attempts=1)
                    elif git_pull() and _ahead():
                        # Recovery state the pull committed first: publish it now.
                        retry_push = _git("push", "--quiet", "origin", f"HEAD:{_branch()}").returncode != 0

                at = clock()
                report = run_once(
                    at=at,
                    force=force if first else False,
                    monitor_id=monitor_id if first else "",
                    mirror=False,
                    notifier=notifier,
                    # This segment's own last-written state: lets a tick where
                    # nothing is due skip the state read. Never carried across
                    # segments.
                    known_state=known_state,
                    known_active=known_active,
                    carry=carry,
                    dry_run=dry_run,
                    align_before=align_before,
                )
            except Exception as exc:  # noqa: BLE001 - a tick is a unit of failure
                # The tick did not finish: the store was unreachable, or
                # something nobody foresaw. This tick is lost; the segment is
                # not. What it had learned and could not save is in ``carry``.
                loop.ticks += 1
                loop.failed_ticks += 1
                failures_in_a_row += 1
                permanent_in_a_row = permanent_in_a_row + 1 if is_permanent(exc) else 0
                first = False
                # The in-memory copy can no longer be assumed to be what the
                # store holds: the next tick reads state afresh.
                known_state = None
                known_active = None
                print(f"::warning::worker tick {loop.ticks} failed ({describe_failure(exc)}); "
                      f"{len(carry)} unsaved state record(s) kept in memory — the segment continues",
                      flush=True)
                # Discovery can have saved a re-list flag before a later
                # failed monitor-state write prevented a report from returning.
                publish_tick_state(at, did_work=False)
                if dry_run:
                    loop.stopped_reason = "dry run: one pass"
                    break
                if permanent_in_a_row >= MAX_PERMANENT_FAILURES:
                    loop.stopped_reason = "store refused the worker"
                    print(f"::error::{permanent_in_a_row} ticks in a row failed for a reason a retry "
                          f"cannot fix ({describe_failure(exc)}). Stopping this segment without a "
                          "successor; fix the cause and the schedule starts monitoring again.",
                          flush=True)
                    break
                wait = (15 * 60 if getattr(exc, "reason", "") == "RESOURCE_EXHAUSTED" else
                        float(poll_seconds) * min(2 ** (failures_in_a_row - 1), FAILURE_BACKOFF_CAP))
                if clock() + timedelta(seconds=wait) >= deadline:
                    break
                sleeper(wait)
                continue

            failures_in_a_row = permanent_in_a_row = 0
            known_state = report.state
            known_active = report.active
            loop.ticks += 1
            loop.reports.append(report)
            first = False

            publish_tick_state(at, did_work=report_did_work(report))

            wait = seconds_until_next_due(clock(), poll_seconds,
                                          monitors=report.monitors, state=report.state,
                                          alignment_wait=report.alignment_wait,
                                          paused_until=report.rate_limited_until)
            if wait is None and report.deferred:
                # Monitors whose owners could not be looked up this tick are not
                # refused, only postponed: keep polling at the ordinary pace (never
                # faster — a failing lookup is not retried in a tight loop).
                wait = float(poll_seconds)
            if wait is None:
                loop.stopped_reason = "nothing running"
                break
            if dry_run:
                loop.stopped_reason = "dry run: one pass"
                break
            if clock() + timedelta(seconds=wait) >= deadline:
                break
            sleeper(wait)
    except Exception as exc:  # noqa: BLE001 - outside a tick: the clock, the sleeper, git
        loop.stopped_reason = "segment error"
        print(f"::error::worker segment stopped early ({describe_failure(exc)}); "
              "handing over to a new segment", flush=True)

    # Reached on every way out of the loop that is a *failure or a finish*:
    # the deadline, nothing left to watch, a tick that raised, an error
    # outside a tick. Only the two endings that mean "there is nothing for a
    # successor to do" skip the dispatch: nothing is running, or the store is
    # refusing the worker outright. A cancelled job (KeyboardInterrupt /
    # SystemExit — not ``Exception``) deliberately passes all of this by: a
    # run somebody stopped must not start its own replacement.
    if not dry_run:
        allowance.hand_on(worker_store(), clock())
    if dry_run:
        # Never a successor from a dry run: the successor would be a real
        # segment, on whatever ref this dry run was dispatched on.
        print("[worker] dry run: no next segment is dispatched", flush=True)
    elif chain and loop.stopped_reason not in ("nothing running", "store refused the worker"):
        loop.handed_over = hand_over()
        # After the handover, whatever its result: the catalogue's own slot.
        start_catalogue_sync(clock())
    if carry:
        print(f"::warning::{len(carry)} state record(s) were never saved this segment; "
              "an alert already sent for them may be sent again", flush=True)
    print(f"[worker] segment end · {loop.summary()}")
    print(f"[worker] requests on this runner: {metrics.summary()}")
    return loop


__all__ = [
    "DEFAULT_MAX_MINUTES",
    "DEFAULT_POLL_SECONDS",
    "MAX_PERMANENT_FAILURES",
    "LoopReport",
    "describe_failure",
    "git_commit_and_push",
    "git_pull",
    "hand_over",
    "is_permanent",
    "report_did_work",
    "worth_committing",
    "merge_clocks",
    "publish_final_state",
    "run_loop",
    "seconds_until_next_due",
    "start_catalogue_sync",
]
