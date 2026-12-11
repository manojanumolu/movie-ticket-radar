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
2. watches Firestore until a running monitor records a successful check *after* that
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
from functools import partial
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

OUTAGE_TITLE = "TicketRadar alert: BookMyShow monitoring progress is overdue"
_LEGACY_OUTAGE_TITLE = "TicketRadar alert: monitoring has stopped — no BookMyShow checks are running"
DISPATCH_INPUTS = {"force": "false", "dry_run": "false", "monitor_id": ""}

Api = Callable[..., Any]
Snapshot = tuple[list, dict, set]


@dataclass
class Outcome:
    verdict: str                     # idle | healthy | recovered | outage | unknown
    recoveries: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.verdict in {"idle", "healthy", "recovered"}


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


def _checked_after(snapshot: Snapshot, running: list, moment: datetime,
                   predecessor: int | None = None, *, predecessor_ended: bool = True) -> datetime | None:
    """The newest successful check of a running monitor recorded after ``moment``."""
    _, states, _ = snapshot
    seen = []
    for monitor in running:
        state = states.get(monitor.id)
        if state is None or state.last_success_at is None:
            continue
        run_id = getattr(state, "last_success_run_id", "")
        if predecessor is not None and (run_id == str(predecessor) or (not run_id and not predecessor_ended)):
            continue
        seen.append(state.last_success_at)
    newest = max(seen, default=None)
    return newest if newest is not None and newest > moment else None


def _next_due(snapshot: Snapshot, running: list) -> datetime | None:
    """When the soonest running monitor is next due a check. Before that a
    healthy worker has nothing to record, so a quiet store proves nothing."""
    _, states, _ = snapshot
    dues = []
    for monitor in running:
        state = states.get(monitor.id)
        since = (state.last_success_at if state else None) or monitor.created_at
        if since is None:
            return None                     # never checked: due now
        dues.append(since + timedelta(minutes=max(1, int(monitor.interval_minutes or 0))))
    return min(dues, default=None)


def _stale(snapshot: Snapshot, running: list, at: datetime) -> list:
    from monitor.watchdog import stale_after

    _, states, _ = snapshot
    out = []
    for monitor in running:
        state = states.get(monitor.id)
        since = (state.last_success_at if state else None) or monitor.created_at
        if since is None or at - since > stale_after(monitor.interval_minutes):
            out.append(monitor)
    return out


# ──────────────────────────────────────────────────────────────────────────
# Alerting
# ──────────────────────────────────────────────────────────────────────────
def _open_issue(api: Api) -> dict | None:
    for page in range(1, 6):
        issues = api(f"/issues?state=open&per_page=100&page={page}")
        if not isinstance(issues, list):
            return None
        for issue in issues:
            if (isinstance(issue, dict) and issue.get("title") in (OUTAGE_TITLE, _LEGACY_OUTAGE_TITLE)
                    and (issue.get("user") or {}).get("login") == "github-actions[bot]"
                    and "pull_request" not in issue):
                return issue
        if len(issues) < 100:
            return None
    return None


def _recipients(snapshot: Snapshot | None, at: datetime, operator: Callable[[], str],
                verified_recipient: Callable[[Any], str]) -> list[str]:
    """The operator, and the expedited ALLU watch's own alert address."""
    from monitor.failure_alerts import watched

    found: list[str] = []
    try:
        found.append(operator())
    except Exception:  # noqa: BLE001 - no sender configured: the issue still stands
        pass
    if snapshot is not None:
        for monitor in _running(snapshot, at):
            if watched(monitor):
                try:
                    found.append(verified_recipient(monitor))
                except Exception:  # noqa: BLE001 - keep the operator and issue available
                    pass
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
    _email(notify, recipients, "TicketRadar monitoring is interrupted — ticket availability is unknown", body, say)


def _resolve(api: Api, notify, recipients: list[str], checked: datetime | None, say,
             *, ended: bool = True) -> None:
    try:
        existing = _open_issue(api)
    except Exception as exc:  # noqa: BLE001
        say(f"::warning::[supervisor] could not look for an open outage issue ({_detail(exc)})")
        return
    if existing is None or (checked is None and not ended):
        return
    opened = _ts(existing.get("created_at"))
    if checked is not None and opened is not None and checked <= opened:
        return
    text = ("The affected monitoring ended without verified recovery." if checked is None else
            f"Monitoring is checking BookMyShow again: a successful check was recorded at "
            f"{fmt_datetime(checked)} IST.")
    try:
        api(f"/issues/{existing['number']}", method="PATCH", data={
            "state": "closed",
            "body": (existing.get("body") or "") + "\n\n" + text,
        })
        say(f"[supervisor] closed outage issue #{existing['number']}")
    except Exception as exc:  # noqa: BLE001
        say(f"::warning::[supervisor] could not close outage issue ({_detail(exc)})")
        return
    if checked is not None:
        _email(notify, recipients, "TicketRadar monitoring is checking again", text, say)


def _outage_body(*, baseline: datetime, after_run: dict | None, runs: list[dict] | None,
                 recoveries: int, crash_loop: bool, store_known: bool) -> str:
    lines = [
        f"One or more monitors lack verified BookMyShow progress since {fmt_datetime(baseline)} IST.",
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


def supervise(*, after_run_id: int | None, api: Api, read: Callable[[], Snapshot],
              notify: Callable[[str, str, str], None], operator: Callable[[], str],
              verified_recipient: Callable[[Any], str] = lambda _monitor: "",
              now: Callable[[], datetime] = now_ist, sleep: Callable[[float], None] = time.sleep,
              say: Callable[[str], None] = print) -> Outcome:
    started = now()
    recipients_of = partial(_recipients, operator=operator, verified_recipient=verified_recipient)
    after_run: dict | None = None
    ended: datetime | None = None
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
            say("::warning::[supervisor] scheduled check: progress unreadable; watchdog handles store outages")
            return Outcome("unknown")
        running = _running(snapshot, started)
        recipients = recipients_of(snapshot, started)
        if not running and not snapshot[2]:
            say("[supervisor] no running monitor: nothing to supervise")
            _resolve(api, notify, recipients, None, say)
            return Outcome("idle")
        stale = _stale(snapshot, running, started)
        if not stale and not snapshot[2]:
            say(f"[supervisor] {len(running)} running monitor(s), all checked recently")
            _resolve(api, notify, recipients, _checked_after(snapshot, running, started - WINDOW), say,
                     ended=False)
            return Outcome("healthy")
        baseline = started - WINDOW            # already overdue: recover now, alert on the first miss
        say(f"[supervisor] {len(stale)} running monitor(s) without a check for longer than their limit")

    outcome = Outcome("unknown")
    deadline = max(baseline + WINDOW, started + RECOVERY_WAIT)
    last_kick = baseline
    runs: list[dict] | None = None
    looping = False
    snapshot = None
    due: datetime | None = None
    predecessor_ended = not after_run_id or ended is not None
    while True:
        at = now()
        snapshot = _read(read, say)
        if snapshot is not None:
            running = _running(snapshot, at)
            if not running and not snapshot[2]:
                say("[supervisor] no running monitor (stopped or expired): nothing to supervise")
                _resolve(api, notify, recipients_of(snapshot, at), None, say)
                outcome.verdict = "idle"
                return outcome
            checked = _checked_after(snapshot, running, baseline, after_run_id,
                                     predecessor_ended=predecessor_ended)
            if checked is not None and not _stale(snapshot, running, at) and not snapshot[2]:
                outcome.verdict = "recovered" if outcome.recoveries else "healthy"
                say(f"[supervisor] {outcome.verdict}: a monitor was checked at {fmt_datetime(checked)} IST")
                _resolve(api, notify, recipients_of(snapshot, at), checked, say)
                return outcome
            due = _next_due(snapshot, running)
            if due is not None and due > baseline:
                # Nothing is due yet, so no check can be expected before ``due``:
                # the outage clock starts then, not when the run ended.
                deadline = max(deadline, due + WINDOW)
        runs = _runs(api, say)
        if runs is not None:
            # The supervised run counts too: one still running holds the
            # workflow's queue, so dispatching beside it would only wait.
            active = [r for r in runs if r.get("status") in ACTIVE]
            looping = _crash_loop(runs, at)
            if not active and at - last_kick >= GRACE and (snapshot is None or running):
                if looping:
                    if not any("crash loop" in n for n in outcome.notes):
                        outcome.notes.append("crash loop")
                        say(f"::error::[supervisor] {CRASH_LOOP}+ worker runs failed within an hour "
                            f"({_describe(runs)}); not dispatching again")
                elif outcome.recoveries < MAX_RECOVERIES:
                    outcome.recoveries += 1
                    last_kick = at
                    say(f"::warning::[supervisor] no worker run queued or running and no check since "
                        f"{fmt_datetime(baseline)} IST (recent: {_describe(runs)}); recovery dispatch "
                        f"{outcome.recoveries} of {MAX_RECOVERIES}")
                    if _dispatch(api, say):
                        deadline = max(deadline, at + RECOVERY_WAIT)
            elif active:
                say(f"[supervisor] waiting: {_describe(active, 2)}")
        if at >= min(deadline, started + MAX_SUPERVISE):
            break
        sleep(POLL.total_seconds())

    outcome.verdict = "outage"
    body = _outage_body(baseline=baseline, after_run=after_run, runs=runs, recoveries=outcome.recoveries,
                        crash_loop=looping, store_known=snapshot is not None)
    _alert(api, notify, recipients_of(snapshot, now()), body, say)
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


def _verified_recipient(monitor) -> str:
    from monitor import policy

    resolve = policy.worker_resolver("firestore")
    if not callable(resolve) or not monitor.owner_uid:
        return ""
    identity = resolve([monitor.owner_uid]).get(monitor.owner_uid)
    if identity is not None and identity.usable:
        return policy.normalise_recipient(identity.email)
    return ""


def main() -> int:
    from monitor.watchdog import _read_store

    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        print("::error::[supervisor] GitHub credentials or repository not configured")
        return 1
    raw = (os.environ.get("AFTER_RUN_ID") or "").strip()
    after = int(raw) if raw.isdigit() else None
    outcome = supervise(after_run_id=after, api=github(token, repo), read=lambda: _read_store(now_ist()),
                        notify=_notify, operator=_operator, verified_recipient=_verified_recipient)
    print(f"[supervisor] verdict={outcome.verdict} recoveries={outcome.recoveries}")
    return 0 if outcome.ok else 1


if __name__ == "__main__":
    sys.exit(main())
