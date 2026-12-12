"""Handover supervisor: proves the next worker segment really checks.

The incident (7–8 Dec 2026). Segment #1182 ended normally and handed over:
GitHub accepted the ``workflow_dispatch`` and created run #1183, then ended
that run as ``startup_failure`` with no jobs three minutes later. The handover
(:func:`monitor.worker.hand_over`) only knows the dispatch was *accepted*.
Neither the worker's ``*/5`` cron nor the watchdog's cron was run by GitHub
for the next 9 h 32 min, so no monitor was checked from 00:41 to 10:13 IST —
and because no check ran, no check failed: the failure email
(:mod:`monitor.failure_alerts`) counts failed checks and had nothing to count.

What this does. After every monitor run on ``main`` ends — normally, failed,
timed out or cancelled — that run's final step (plain ``gh api``, no Python,
so a broken setup cannot stop it) dispatches ``monitor-supervisor.yml`` with
the run's ID. The supervisor runs in its own job and concurrency group, so it
outlives the run it supervises, and:

1. waits for that run to finish (its "Commit state" step);
2. watches Firestore until a running monitor records a check *after* that
   moment — evidence that a successor actually started and scanned, not just
   that GitHub accepted a request;
3. while no worker run is queued or running and none has checked, dispatches
   the monitor workflow itself — at most :data:`MAX_RECOVERIES` times, never
   while a run is queued or in progress (a delayed runner is waited for, not
   raced), and never into a crash loop (:data:`CRASH_LOOP` failed worker runs
   within an hour stop it);
4. if no check arrives in time, raises an outage alert: one public GitHub
   issue (GitHub notifies the owner through its own email and app) and one
   email to the operator and the expedited watch's own address — not
   repeated while that issue stays open — and an ``::error::`` in the run;
5. when checks resume, closes that issue and sends one "checking again" email.

Why no overlap or duplicate alert is possible. The monitor workflow's
concurrency group runs one segment at a time and holds at most one waiting;
the supervisor only dispatches when it sees none queued or running, and if
GitHub's listing lags, a second dispatch only waits in that same queue.
Ticket alerts are reserved in Firestore before SMTP, so a segment never
repeats one another segment sent.

What it reads and writes. Firestore read-only (the watchdog's reader).
GitHub: the monitor workflow's run list, one dispatch per recovery, and the
outage issue. The issue is public, so it carries times, run numbers and
counts only — never a monitor ID, owner or address.

A scheduled run (no ``after_run_id``) is the backstop for a worker that died
without reaching its final step (a lost runner): it does the same when a
running monitor has gone :func:`monitor.watchdog.stale_after` without a
check, and exits at once otherwise.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from config.timezone import fmt_datetime, now_ist

WORKER_WORKFLOW = "bookmyshow-monitor.yml"
#: A run in one of these states may still check: never dispatch beside it.
ACTIVE = frozenset({"queued", "in_progress", "waiting", "pending", "requested"})
#: Conclusions of a worker run that did not do its job.
FAILED = frozenset({"failure", "startup_failure", "timed_out"})

POLL = timedelta(seconds=30)
#: How long to wait for the supervised run to finish its last steps.
PREDECESSOR_WAIT = timedelta(minutes=10)
#: No worker run queued or running this long after the supervised run ended
#: (or after our own dispatch) means the successor is missing or dead.
GRACE = timedelta(minutes=2)
#: No check this long after the supervised run ended is an outage. A healthy
#: successor checks within about two minutes (runner start, setup, first tick).
WINDOW = timedelta(minutes=15)
#: Each recovery dispatch is given this long to produce a check.
RECOVERY_WAIT = timedelta(minutes=8)
MAX_RECOVERIES = 2
#: The supervisor never runs longer than this (the job's timeout is above it).
MAX_SUPERVISE = timedelta(minutes=45)
#: This many failed worker runs within :data:`CRASH_LOOP_WINDOW` means the
#: workflow itself is broken: alert, stop dispatching into it.
CRASH_LOOP = 3
CRASH_LOOP_WINDOW = timedelta(hours=1)

OUTAGE_TITLE = "TicketRadar alert: monitoring has stopped — no BookMyShow checks are running"
#: Only an issue this workflow's token opened counts. The repository is
#: public: anyone may open an issue with the same title, and one that counted
#: would make the supervisor believe an alert was already sent and stay quiet.
ISSUE_BOT = "github-actions[bot]"
DISPATCH_INPUTS = {"force": "false", "dry_run": "false", "monitor_id": ""}

Api = Callable[..., Any]
Snapshot = tuple[list, dict, set]


@dataclass
class Outcome:
    verdict: str                     # idle | healthy | recovered | outage | degraded | unknown
    recoveries: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.verdict in {"idle", "healthy", "recovered"}


def _successor_vouches(snapshot, unknown: set[str], health, successors: list, at: datetime) -> bool:
    """The running-successor shortcut: a successor in progress counts as
    healthy only while nothing is due yet — and never while any ACTIVE record
    is unreadable or the store could not be read at all: what cannot be read
    cannot be vouched for by a worker merely running."""
    if snapshot is None or unknown:
        return False
    return bool(health is not None and health.settled and not health.proven and health.waiting
                and health.next_due is not None and health.next_due > at + POLL and successors)


def _unreadable(snapshot: Snapshot) -> set[str]:
    """ACTIVE monitor records that could not be read. Their checks cannot be
    verified, so they never count as healthy, idle or absent."""
    return set(snapshot[2]) if snapshot is not None else set()


# ──────────────────────────────────────────────────────────────────────────
# GitHub
# ──────────────────────────────────────────────────────────────────────────
def github(token: str, repo: str) -> Api:
    """REST call against this repository. A 204 (a dispatch) answers None."""
    def request(path: str, *, method: str = "GET", data: dict | None = None) -> Any:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{repo}{path}",
            data=json.dumps(data).encode() if data is not None else None,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                     "Content-Type": "application/json", "Cache-Control": "no-cache",
                     "X-GitHub-Api-Version": "2022-11-28"},
            method=method,
        )
        with urllib.request.urlopen(req, timeout=15) as response:
            body = response.read()
        return json.loads(body) if body else None

    return request


def _ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _detail(exc: BaseException) -> str:
    status = exc.code if isinstance(exc, urllib.error.HTTPError) else getattr(exc, "status", "")
    return f"{type(exc).__name__}{f' HTTP {status}' if status else ''}"


def _runs(api: Api, say: Callable[[str], None]) -> list[dict] | None:
    """The worker's recent runs, newest first; None when GitHub cannot say."""
    try:
        data = api(f"/actions/workflows/{WORKER_WORKFLOW}/runs?per_page=30")
    except Exception as exc:  # noqa: BLE001 - unknown, never "none running"
        say(f"::warning::[supervisor] could not list worker runs ({_detail(exc)})")
        return None
    runs = data.get("workflow_runs") if isinstance(data, dict) else None
    if not isinstance(runs, list) or not all(isinstance(r, dict) for r in runs):
        say("::warning::[supervisor] unexpected answer listing worker runs")
        return None
    return runs


def _describe(runs: list[dict], limit: int = 4) -> str:
    return ", ".join(f"#{r.get('run_number')} {r.get('status')}/{r.get('conclusion') or '-'}"
                     for r in runs[:limit]) or "none"


def _crash_loop(runs: list[dict], at: datetime) -> bool:
    recent = [r for r in runs if (_ts(r.get("created_at")) or at) >= at - CRASH_LOOP_WINDOW]
    return sum(r.get("conclusion") in FAILED for r in recent) >= CRASH_LOOP


def _dispatch(api: Api, say: Callable[[str], None]) -> bool:
    try:
        api(f"/actions/workflows/{WORKER_WORKFLOW}/dispatches", method="POST",
            data={"ref": "main", "inputs": dict(DISPATCH_INPUTS)})
    except Exception as exc:  # noqa: BLE001 - counted as an attempt; reported
        say(f"::error::[supervisor] recovery dispatch failed ({_detail(exc)})")
        return False
    return True


# ──────────────────────────────────────────────────────────────────────────
# Firestore progress
# ──────────────────────────────────────────────────────────────────────────
def _read(read: Callable[[], Snapshot], say: Callable[[str], None]) -> Snapshot | None:
    try:
        return read()
    except Exception as exc:  # noqa: BLE001 - progress unknown; GitHub evidence still counts
        say(f"::warning::[supervisor] could not read monitor progress ({_detail(exc)})")
        return None


def _running(snapshot: Snapshot, at: datetime) -> list:
    monitors, _, unknown = snapshot
    return [m for m in monitors if m.id not in unknown and m.is_running(at)]


@dataclass
class Health:
    """Each running monitor judged on its own *successful* checks.

    A check that failed (BookMyShow refused, timed out or answered in part)
    still moves ``last_check_at`` but never ``last_success_at`` — so a worker
    that keeps trying and failing is not progress, and one healthy monitor
    cannot hide another that has not been checked successfully.
    """

    proven: list = field(default_factory=list)      # checked successfully after the baseline
    waiting: list = field(default_factory=list)     # not due a check yet
    pending: list = field(default_factory=list)     # due, still within WINDOW of becoming due
    overdue: list = field(default_factory=list)     # due for longer than WINDOW, no success
    newest_success: datetime | None = None          # the latest proven success
    next_overdue: datetime | None = None            # when the first pending one turns overdue
    next_due: datetime | None = None                # when the first waiting one becomes due

    @property
    def settled(self) -> bool:
        """Nothing due is unproven."""
        return not self.pending and not self.overdue


def _assess(snapshot: Snapshot, running: list, baseline: datetime, at: datetime) -> Health:
    _, states, _ = snapshot
    health = Health()
    for monitor in running:
        state = states.get(monitor.id)
        success = state.last_success_at if state else None
        if success is not None and success > baseline:
            health.proven.append(monitor)
            health.newest_success = max(filter(None, (health.newest_success, success)))
            continue
        interval = timedelta(minutes=max(1, int(monitor.interval_minutes or 0)))
        due = (success or monitor.created_at or baseline) + interval
        if due > at:
            health.waiting.append(monitor)
            health.next_due = min(filter(None, (health.next_due, due)))
            continue
        # Due. The handover's own delay is not the monitor's fault: lateness
        # counts from the later of when it fell due and the handover.
        late_from = max(due, baseline)
        if at - late_from >= WINDOW:
            health.overdue.append(monitor)
        else:
            health.pending.append(monitor)
            health.next_overdue = min(filter(None, (health.next_overdue, late_from + WINDOW)))
    return health


def _stale(snapshot: Snapshot, running: list, at: datetime) -> list:
    """Running monitors with no *successful* check for longer than the
    watchdog's limit (max(20 min, 3 × interval))."""
    from monitor.watchdog import stale_after

    _, states, _ = snapshot
    out = []
    for monitor in running:
        state = states.get(monitor.id)
        since = (state.last_success_at if state else None) or monitor.created_at
        if since is None or at - since > stale_after(monitor.interval_minutes):
            out.append(monitor)
    return out


def _newest_success(snapshot: Snapshot, running: list) -> datetime | None:
    _, states, _ = snapshot
    seen = [s.last_success_at for m in running if (s := states.get(m.id)) is not None and s.last_success_at]
    return max(seen, default=None)


# ──────────────────────────────────────────────────────────────────────────
# Alerting
# ──────────────────────────────────────────────────────────────────────────
def _open_issue(api: Api) -> dict | None:
    for page in range(1, 6):
        issues = api(f"/issues?state=open&per_page=100&page={page}")
        if not isinstance(issues, list):
            return None
        for issue in issues:
            if (isinstance(issue, dict) and issue.get("title") == OUTAGE_TITLE
                    and (issue.get("user") or {}).get("login") == ISSUE_BOT
                    and "pull_request" not in issue):
                return issue
        if len(issues) < 100:
            return None
    return None


def _recipients(snapshot: Snapshot | None, at: datetime, operator: Callable[[], str]) -> list[str]:
    """The operator, and the expedited ALLU watch's own alert address."""
    from monitor.failure_alerts import watched

    found: list[str] = []
    try:
        found.append(operator())
    except Exception:  # noqa: BLE001 - no sender configured: the issue still stands
        pass
    if snapshot is not None:
        for monitor in _running(snapshot, at):
            if watched(monitor) and monitor.notify_email:
                found.append(monitor.notify_email)
    return list(dict.fromkeys(a.strip().lower() for a in found if a and a.strip()))


def _email(notify: Callable[[str, str, str], None], recipients: list[str], subject: str, text: str,
           say: Callable[[str], None]) -> None:
    for address in recipients:
        try:
            notify(address, subject, text)
            say(f"[supervisor] email accepted by SMTP: {subject}")
        except Exception as exc:  # noqa: BLE001 - the issue and the ::error:: still stand
            say(f"::error::[supervisor] email failed ({type(exc).__name__}): {subject}")


def _alert(api: Api, notify, recipients: list[str], body: str, say) -> None:
    say("::error::[supervisor] MONITORING HAS STOPPED — no BookMyShow check is running. " + body.splitlines()[0])
    try:
        existing = _open_issue(api)
        if existing is not None:
            say(f"[supervisor] outage issue #{existing.get('number')} already open; no repeat email")
            return
        created = api("/issues", method="POST", data={"title": OUTAGE_TITLE, "body": body})
        say(f"[supervisor] opened outage issue #{(created or {}).get('number')}")
    except Exception as exc:  # noqa: BLE001 - email below is then the only channel
        say(f"::error::[supervisor] could not open the outage issue ({_detail(exc)})")
    _email(notify, recipients, "TicketRadar monitoring has STOPPED — ticket alerts are not being checked", body, say)


def _resolve(api: Api, notify, recipients: list[str], checked: datetime | None, say) -> None:
    try:
        existing = _open_issue(api)
    except Exception as exc:  # noqa: BLE001
        say(f"::warning::[supervisor] could not look for an open outage issue ({_detail(exc)})")
        return
    if existing is None:
        return
    when = f"{fmt_datetime(checked)} IST" if checked else "now"
    text = f"Monitoring is checking BookMyShow again: a check was recorded at {when}."
    try:
        api(f"/issues/{existing['number']}/comments", method="POST", data={"body": text})
        api(f"/issues/{existing['number']}", method="PATCH", data={"state": "closed"})
        say(f"[supervisor] closed outage issue #{existing['number']}")
    except Exception as exc:  # noqa: BLE001
        say(f"::warning::[supervisor] could not close outage issue ({_detail(exc)})")
    _email(notify, recipients, "TicketRadar monitoring is checking again", text, say)


def _outage_body(*, baseline: datetime, after_run: dict | None, runs: list[dict] | None,
                 recoveries: int, crash_loop: bool, store_known: bool) -> str:
    lines = [
        f"No running monitor has recorded a BookMyShow check since {fmt_datetime(baseline)} IST.",
        "",
        "Ticket availability is UNKNOWN until checks resume: this is not a 'no tickets' result.",
        "",
    ]
    if after_run:
        lines.append(f"- Supervised run: #{after_run.get('run_number')} ({after_run.get('conclusion') or '-'})")
    lines += [
        f"- Recent worker runs: {_describe(runs or [])}",
        f"- Recovery dispatches by this supervisor: {recoveries} of {MAX_RECOVERIES}",
    ]
    if crash_loop:
        lines.append(f"- {CRASH_LOOP}+ worker runs failed within an hour: not dispatching into a broken workflow")
    if not store_known:
        lines.append("- Monitor progress could not be read from Firestore")
    lines += ["", "Start a check from the app (or run the BookMyShow monitor workflow) and look at BookMyShow "
              "yourself meanwhile. This issue closes itself when checks resume."]
    return "\n".join(lines)


# ──────────────────────────────────────────────────────────────────────────
# The supervision loop
# ──────────────────────────────────────────────────────────────────────────
def _wait_for(api: Api, run_id: int, now, sleep, say) -> dict | None:
    deadline = now() + PREDECESSOR_WAIT
    while True:
        try:
            run = api(f"/actions/runs/{run_id}")
        except Exception as exc:  # noqa: BLE001
            say(f"::warning::[supervisor] could not read run {run_id} ({_detail(exc)})")
            run = None
        if isinstance(run, dict) and run.get("status") == "completed":
            return run
        if now() >= deadline:
            return run if isinstance(run, dict) else None
        sleep(POLL.total_seconds())


def _degraded(api: Api, notify, recipients: list[str], unknown: set[str], say) -> Outcome:
    """Unreadable ACTIVE records: monitoring them cannot be verified. Alerted
    through the same one outage issue (bot-owned, deduplicated); counted,
    never named — the issue is public."""
    body = "\n".join([
        f"{len(unknown)} running monitor record(s) could not be read from Firestore, so whether they are "
        "being checked cannot be verified (the worker cannot check a record it cannot read either).",
        "",
        "Ticket availability for them is UNKNOWN: this is not a 'no tickets' result.",
        "",
        "Open My Monitors to see which monitor is affected; stopping and re-creating it fixes a malformed "
        "record. This issue closes itself when every running monitor is checked successfully again.",
    ])
    say(f"::warning::[supervisor] {len(unknown)} ACTIVE monitor record(s) unreadable: degraded")
    _alert(api, notify, recipients, body, say)
    return Outcome("degraded")


def supervise(*, after_run_id: int | None, api: Api, read: Callable[[], Snapshot],
              notify: Callable[[str, str, str], None], operator: Callable[[], str],
              now: Callable[[], datetime] = now_ist, sleep: Callable[[float], None] = time.sleep,
              say: Callable[[str], None] = print) -> Outcome:
    started = now()
    after_run: dict | None = None
    if after_run_id:
        after_run = _wait_for(api, after_run_id, now, sleep, say)
        ended = _ts((after_run or {}).get("updated_at")) if (after_run or {}).get("status") == "completed" else None
        baseline = min(ended or started, started)
        say(f"[supervisor] supervising the handover after run #{(after_run or {}).get('run_number', after_run_id)}"
            f" ({(after_run or {}).get('conclusion') or 'still running'}); a check must follow "
            f"{fmt_datetime(baseline)} IST")
    else:
        snapshot = _read(read, say)
        if snapshot is None:
            say("::warning::[supervisor] scheduled check: progress unreadable; nothing decided")
            return Outcome("unknown")
        running = _running(snapshot, started)
        recipients = _recipients(snapshot, started, operator)
        unknown = _unreadable(snapshot)
        if not running and not unknown:
            say("[supervisor] no running monitor: nothing to supervise")
            _resolve(api, notify, recipients, None, say)
            return Outcome("idle")
        stale = _stale(snapshot, running, started)
        if unknown and not stale:
            return _degraded(api, notify, recipients, unknown, say)
        if not stale:
            say(f"[supervisor] {len(running)} running monitor(s), all checked successfully recently")
            _resolve(api, notify, recipients, _newest_success(snapshot, running), say)
            return Outcome("healthy")
        baseline = started - WINDOW            # already overdue: recover now, alert on the first miss
        say(f"[supervisor] {len(stale)} running monitor(s) without a successful check for longer than "
            "their limit")

    outcome = Outcome("unknown")
    last_kick = baseline
    kicked_until = baseline                    # no outage while a recovery dispatch is given its chance
    runs: list[dict] | None = None
    looping = False
    snapshot = None
    health: Health | None = None
    while True:
        at = now()
        snapshot = _read(read, say)
        health = None
        unknown: set[str] = set()
        if snapshot is not None:
            running = _running(snapshot, at)
            unknown = _unreadable(snapshot)
            if not running and not unknown:
                say("[supervisor] no running monitor (stopped or expired): nothing to supervise")
                outcome.verdict = "idle"
                return outcome
            health = _assess(snapshot, running, baseline, at)
            if unknown and health.settled:
                # Everything readable is fine; what cannot be read cannot be
                # vouched for. Not healthy, not idle: degraded, alerted once.
                degraded = _degraded(api, notify, _recipients(snapshot, at, operator), unknown, say)
                degraded.recoveries = outcome.recoveries
                return degraded
            if health.settled and health.proven:
                outcome.verdict = "recovered" if outcome.recoveries else "healthy"
                say(f"[supervisor] {outcome.verdict}: {len(health.proven)} monitor(s) checked successfully "
                    f"since the handover (latest {fmt_datetime(health.newest_success)} IST), "
                    f"{len(health.waiting)} not due yet")
                _resolve(api, notify, _recipients(snapshot, at, operator), health.newest_success, say)
                return outcome
        runs = _runs(api, say)
        if runs is not None:
            # The supervised run counts too: one still running holds the
            # workflow's queue, so dispatching beside it would only wait.
            active = [r for r in runs if r.get("status") in ACTIVE]
            looping = _crash_loop(runs, at)
            only_unknown = snapshot is not None and not _running(snapshot, at) and _unreadable(snapshot)
            if not active and at - last_kick >= GRACE and not only_unknown:
                if looping:
                    if not any("crash loop" in n for n in outcome.notes):
                        outcome.notes.append("crash loop")
                        say(f"::error::[supervisor] {CRASH_LOOP}+ worker runs failed within an hour "
                            f"({_describe(runs)}); not dispatching again")
                elif outcome.recoveries < MAX_RECOVERIES:
                    outcome.recoveries += 1
                    last_kick = at
                    say(f"::warning::[supervisor] no worker run queued or running and no successful check "
                        f"since {fmt_datetime(baseline)} IST (recent: {_describe(runs)}); recovery dispatch "
                        f"{outcome.recoveries} of {MAX_RECOVERIES}")
                    if _dispatch(api, say):
                        kicked_until = at + RECOVERY_WAIT
            elif active:
                # Only a successor is evidence, and only while nothing is due:
                # then no check can be expected yet. The supervised run may
                # still read in_progress (a slow last step, or GitHub's lag).
                successors = [r for r in active if r.get("status") == "in_progress"
                              and r.get("id") != after_run_id]
                if _successor_vouches(snapshot, unknown, health, successors, at):
                    outcome.verdict = "healthy"
                    say(f"[supervisor] healthy: worker {_describe(successors, 1)} is running and no monitor "
                        f"is due a check before {fmt_datetime(health.next_due)} IST")
                    return outcome
                say(f"[supervisor] waiting: {_describe(active, 2)}")
        if health is not None and health.overdue and at >= kicked_until:
            say(f"[supervisor] {len(health.overdue)} running monitor(s) overdue a successful check")
            break
        if at >= started + MAX_SUPERVISE:
            break
        sleep(POLL.total_seconds())

    outcome.verdict = "outage"
    body = _outage_body(baseline=baseline, after_run=after_run, runs=runs, recoveries=outcome.recoveries,
                        crash_loop=looping, store_known=snapshot is not None)
    _alert(api, notify, _recipients(snapshot, now(), operator), body, say)
    return outcome


# ──────────────────────────────────────────────────────────────────────────
# Entry point (monitor-supervisor.yml)
# ──────────────────────────────────────────────────────────────────────────
def _notify(to: str, subject: str, text: str) -> None:
    from html import escape

    from notifications.email import send_email

    html = "".join(f"<p>{escape(line)}</p>" for line in text.splitlines() if line)
    send_email(to, subject, html, text)


def _operator() -> str:
    from notifications.email import credentials

    return credentials()[0]


def main() -> int:
    from monitor.watchdog import _read_store

    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        print("::error::[supervisor] GitHub credentials or repository not configured")
        return 1
    raw = (os.environ.get("AFTER_RUN_ID") or "").strip()
    after = int(raw) if raw.isdigit() else None
    outcome = supervise(after_run_id=after, api=github(token, repo), read=lambda: _read_store(now_ist()),
                        notify=_notify, operator=_operator)
    print(f"[supervisor] verdict={outcome.verdict} recoveries={outcome.recoveries}")
    return 0 if outcome.ok else 1


if __name__ == "__main__":
    sys.exit(main())
