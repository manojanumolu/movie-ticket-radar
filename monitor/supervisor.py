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
   raced), never into a crash loop (:data:`CRASH_LOOP` worker runs that ended
   within an hour stop it), and never while the workflow is disabled: only
   the owner enables it, nothing in this repository does;
4. if no check arrives in time, raises an outage alert: one public GitHub
   issue (GitHub notifies the owner through its own email and app) and one
   email to the operator and the release watch's own address — not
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

A BookMyShow pause is not an outage. While the shared cooldown
(``worker_runtime/bookmyshow_cooldown``) holds every request after an HTTP
429 — up to a year — no check can succeed. When monitors look overdue
and a worker run is in progress, the supervisor reads that one document
(:func:`monitor.watchdog.provider_hold`); if a valid pause explains every
overdue monitor (:func:`monitor.watchdog.hold_explains`), it reports
``paused`` at once, announces the pause once per 429 through its own
bot-owned issue and email, and stops. It never reports a pause without a
running worker (recovery dispatch works as before), nor on a missing,
corrupt, unreadable or expired pause, nor for a monitor that was already
stale when the 429 arrived. Healthy snapshots do not read the document.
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
from platforms import request_gate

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
#: This many worker runs that ended within :data:`CRASH_LOOP_WINDOW`, with
#: no check to show for it, means the
#: workflow itself is broken: alert, stop dispatching into it.
CRASH_LOOP = 3
CRASH_LOOP_WINDOW = timedelta(hours=1)
#: A worker run shorter than this checked nothing worth the name.
AT_ONCE = timedelta(minutes=10)

OUTAGE_TITLE = "TicketRadar alert: monitoring has stopped — no BookMyShow checks are running"
PAUSE_TITLE = "TicketRadar notice: BookMyShow checks are on hold"
#: Identifies the 429 or the refusal a pause notice announces: one notice each.
PAUSE_MARKER = "<!-- ticketradar-bookmyshow-pause:{} -->"
#: While monitors are overdue without an explaining pause, the shared pause
#: is read again at most this often (a 429 may arrive mid-supervision).
HOLD_REREAD = timedelta(minutes=5)
#: Only an issue this workflow's token opened counts. The repository is
#: public: anyone may open an issue with the same title, and one that counted
#: would make the supervisor believe an alert was already sent and stay quiet.
ISSUE_BOT = "github-actions[bot]"
DISPATCH_INPUTS = {"force": "false", "dry_run": "false", "monitor_id": ""}

Api = Callable[..., Any]
Snapshot = tuple[list, dict, set]


@dataclass
class Outcome:
    verdict: str                     # idle | healthy | recovered | paused | outage | degraded | unknown
    recoveries: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.verdict in {"idle", "healthy", "recovered", "paused"}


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
    """Asked only while a check is missing. Then a run that "succeeded" at
    once did not do its job either: a segment lasts 50 minutes. A cancelled
    one never began (GitHub keeps only one waiting)."""
    def useless(run: dict) -> bool:
        if run.get("conclusion") == "success":
            began, ended = _ts(run.get("created_at")), _ts(run.get("updated_at"))
            return began is not None and ended is not None and ended - began < AT_ONCE
        return run.get("conclusion") in FAILED

    recent = [r for r in runs if (_ts(r.get("created_at")) or at) >= at - CRASH_LOOP_WINDOW]
    return sum(map(useless, recent)) >= CRASH_LOOP


def _workflow_state(api: Api, say: Callable[[str], None]) -> str:
    """"active", or why GitHub starts no run of the monitor workflow; "" when
    it cannot say now."""
    try:
        state = api(f"/actions/workflows/{WORKER_WORKFLOW}").get("state")
    except Exception as exc:  # noqa: BLE001 - asked again at the next look
        say(f"::warning::[supervisor] could not read the monitor workflow's state ({_detail(exc)})")
        return ""
    return state if isinstance(state, str) else ""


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
    """Those that are to be checked: not one that waits for room, which the
    worker says every ten minutes (``monitor.reservations``)."""
    from monitor.state import waits_for_room

    monitors, states, unknown = snapshot
    return [m for m in monitors if m.id not in unknown and m.is_running(at) and not waits_for_room(states.get(m.id), at)]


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
def _open_issues(api: Api, *, strict: bool = False) -> dict[str, dict]:
    """The open bot-owned outage and pause issues, by title (one scan).
    ``strict``: an unexpected answer or more open issues than the scan
    covers raises instead of reading as "none open" — the pause notice is
    the only record that its email was sent, so "not found" must be
    certain before a new one (and a new email) goes out."""
    found: dict[str, dict] = {}
    for page in range(1, 6):
        issues = api(f"/issues?state=open&per_page=100&page={page}")
        if not isinstance(issues, list):
            if strict:
                raise ValueError("unexpected answer listing open issues")
            return found
        for issue in issues:
            if (isinstance(issue, dict) and issue.get("title") in (OUTAGE_TITLE, PAUSE_TITLE)
                    and (issue.get("user") or {}).get("login") == ISSUE_BOT
                    and "pull_request" not in issue):
                found.setdefault(issue["title"], issue)
        if len(issues) < 100:
            return found
    if strict:
        raise ValueError("more open issues than the scan covers")
    return found


def _open_issue(api: Api, title: str = OUTAGE_TITLE) -> dict | None:
    return _open_issues(api).get(title)


def _recipients(snapshot: Snapshot | None, at: datetime, operator: Callable[[], str]) -> list[str]:
    """The operator, and the ALLU Dolby release watch's own alert address."""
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


def _pause_announced(body: Any) -> datetime | None:
    """The 429 time a pause notice's marker names, or None."""
    if not isinstance(body, str):
        return None
    prefix, _, suffix = PAUSE_MARKER.partition("{}")
    start = body.rfind(prefix)
    end = body.find(suffix, start + len(prefix)) if start >= 0 else -1
    return _ts(body[start + len(prefix):end]) if end >= 0 else None


def _close_pause_notice(api: Api, notice: dict, checked: datetime | None, idle: bool, say) -> None:
    """Close the pause notice only with evidence: a successful check after
    the 429 it announces (checks resumed), or no running monitor left (said
    as that, never as "resumed"). Otherwise it stays open."""
    announced = _pause_announced(notice.get("body"))
    if checked is not None and announced is not None and checked > announced:
        text = (f"A check was recorded at {fmt_datetime(checked)} IST, after the pause: checks are running "
                "again. This pause notice is closed.")
    elif idle:
        text = ("No monitor is running any more (stopped or expired), so there is nothing left for this "
                "pause to hold. This notice is closed; it does not mean checks resumed.")
    else:
        say(f"[supervisor] pause notice #{notice.get('number')} kept open: no check recorded after its 429 yet")
        return
    try:
        api(f"/issues/{notice['number']}/comments", method="POST", data={"body": text})
        api(f"/issues/{notice['number']}", method="PATCH", data={"state": "closed"})
        say(f"[supervisor] closed pause notice #{notice['number']}")
    except Exception as exc:  # noqa: BLE001
        say(f"::warning::[supervisor] could not close pause notice ({_detail(exc)})")


def _resolve(api: Api, notify, recipients: list[str], checked: datetime | None, say, *,
             idle: bool = False) -> None:
    try:
        issues = _open_issues(api)
    except Exception as exc:  # noqa: BLE001
        say(f"::warning::[supervisor] could not look for an open outage issue ({_detail(exc)})")
        return
    notice = issues.get(PAUSE_TITLE)
    if notice is not None:
        # No email either way: the pause email said checks resume on their own.
        _close_pause_notice(api, notice, checked, idle, say)
    existing = issues.get(OUTAGE_TITLE)
    if existing is None:
        return
    if checked is None:
        if not idle:
            say(f"[supervisor] outage issue #{existing.get('number')} kept open: no check recorded yet")
            return
        # No monitor is running (stopped, expired or past its end): nothing
        # resumed, so nothing may say so. Closed with that fact, no email.
        text = ("No monitor is running any more (stopped or expired), so this outage notice is closed. "
                "It does not mean checks resumed.")
        try:
            api(f"/issues/{existing['number']}/comments", method="POST", data={"body": text})
            api(f"/issues/{existing['number']}", method="PATCH", data={"state": "closed"})
            say(f"[supervisor] closed outage issue #{existing['number']}: no monitor running")
        except Exception as exc:  # noqa: BLE001
            say(f"::warning::[supervisor] could not close outage issue ({_detail(exc)})")
        return
    text = f"Monitoring is checking BookMyShow again: a check was recorded at {fmt_datetime(checked)} IST."
    try:
        api(f"/issues/{existing['number']}/comments", method="POST", data={"body": text})
        api(f"/issues/{existing['number']}", method="PATCH", data={"state": "closed"})
        say(f"[supervisor] closed outage issue #{existing['number']}")
    except Exception as exc:  # noqa: BLE001
        say(f"::warning::[supervisor] could not close outage issue ({_detail(exc)})")
    _email(notify, recipients, "TicketRadar monitoring is checking again", text, say)


def _outage_body(*, baseline: datetime, after_run: dict | None, runs: list[dict] | None,
                 recoveries: int, crash_loop: bool, store_known: bool, state: str = "active") -> str:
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
        lines.append(f"- {CRASH_LOOP}+ worker runs ended within an hour without a check: not dispatching into a "
                     "broken workflow")
    if state not in ("", "active"):
        lines.append(f"- The BookMyShow monitor workflow is switched off in GitHub ({state}): nothing is "
                     "started, and nothing here switches it on")
    if not store_known:
        lines.append("- Monitor progress could not be read from Firestore")
    lines += ["", "Start a check from the app (or run the BookMyShow monitor workflow) and look at BookMyShow "
              "yourself meanwhile. This issue closes itself when checks resume."]
    return "\n".join(lines)


def _announce_pause(api: Api, notify, recipients: list[str], hold, say) -> None:
    """One notice per pause (per recorded 429): a bot-owned issue whose body
    names the 429, and one email. A notice already naming this 429 sends
    nothing. If GitHub cannot record the notice, or the open issues cannot be
    listed with certainty, no email is sent either: without the record a
    later run could not tell it was sent.

    At most once, not exactly once: the record is written before the email,
    so an email SMTP refuses or loses is not retried (the run logs it). The
    supervisor workflow's single concurrency group keeps two runs from
    racing to create the notice. Closing the notice by hand during a pause
    lets the next run open a new one with one more email."""
    started = hold.hold_started_at or hold.last_429_at
    # Keyed on the continuous hold's start: a 429 that renews the same pause
    # (the recovery probe met it again) is the same pause, not a new one. A
    # refusal is always news: a pause before it was to end by itself.
    refused = request_gate.was_refused(hold)
    marker = PAUSE_MARKER.format((hold.refused_at if refused else started).isoformat())
    until = f"{fmt_datetime(hold.until)} IST"
    renewed = (f" BookMyShow has held requests since {fmt_datetime(started)} IST; it renewed the pause at "
               f"{fmt_datetime(hold.last_429_at)} IST." if started < hold.last_429_at else "")
    text = "\n".join([
        (f"BookMyShow refused TicketRadar's requests at {fmt_datetime(hold.last_429_at)} IST ({hold.reason}). "
         f"TicketRadar has stopped asking.{renewed}") if request_gate.known_refusal(hold) else
        (f"TicketRadar stopped asking BookMyShow at {fmt_datetime(hold.last_429_at)} IST ({hold.reason}). "
         f"BookMyShow may have refused, so TicketRadar treats it as a refusal.{renewed}") if refused else
        (f"BookMyShow answered HTTP 429 (rate limited) at {fmt_datetime(hold.last_429_at)} IST and asked "
         f"TicketRadar to wait until {until}.{renewed}") if hold.reason.startswith("HTTP 429") else
        (f"TicketRadar has paused its BookMyShow requests at {fmt_datetime(hold.last_429_at)} IST until {until}: "
         f"{hold.reason}.{renewed}"),
        "",
        ("No monitor is checked, and nothing starts again by itself. If BookMyShow allows this use, the owner "
         "can allow requests again (RESUME_REFUSALS_UNTIL in platforms/access.py)." if refused else
         "The monitoring worker is running and respects that pause, so no monitor is checked until it ends. "
         "Checks resume automatically afterwards."),
        "",
        "Ticket availability is UNKNOWN during the pause: this is not a 'no tickets' result. Look at "
        "BookMyShow yourself meanwhile if a release matters to you.",
        "",
        ("" if refused else "If checks have not resumed within the usual grace period after the pause ends, "
         "the normal outage alert follows. ") + "This notice closes itself when checks resume.",
    ])
    try:
        existing = _open_issues(api, strict=True).get(PAUSE_TITLE)
        if existing is not None and marker in (existing.get("body") or ""):
            if text not in (existing.get("body") or ""):
                # The same pause, renewed: keep the notice's end time true,
                # without another email.
                api(f"/issues/{existing['number']}", method="PATCH", data={"body": f"{text}\n\n{marker}"})
                say(f"[supervisor] pause notice #{existing.get('number')} updated: the same pause was renewed; "
                    "no repeat email")
            else:
                say(f"[supervisor] pause notice #{existing.get('number')} already announces this pause; "
                    "no repeat email")
            return
        if existing is not None:
            api(f"/issues/{existing['number']}", method="PATCH", data={"body": f"{text}\n\n{marker}"})
            say(f"[supervisor] updated pause notice #{existing['number']} for a new pause")
        else:
            created = api("/issues", method="POST", data={"title": PAUSE_TITLE, "body": f"{text}\n\n{marker}"})
            say(f"[supervisor] opened pause notice #{(created or {}).get('number')}")
    except Exception as exc:  # noqa: BLE001 - no record, no email: it could not be deduplicated
        say(f"::warning::[supervisor] could not record the pause notice ({_detail(exc)}); no email sent")
        return
    _email(notify, recipients, "TicketRadar: BookMyShow refused a request, checks have stopped" if request_gate.known_refusal(hold) else
           "TicketRadar: BookMyShow checks have stopped until you allow them again" if refused else
           f"TicketRadar: BookMyShow has paused checks until {until}", text, say)


def _paused(snapshot: Snapshot | None, unknown: set[str], health: Health | None, successors: list,
            hold, at: datetime) -> bool:
    """Every running monitor that is due and unproven is explained by the
    shared BookMyShow pause, with a successor worker in progress."""
    from monitor.watchdog import hold_explains

    if snapshot is None or unknown or health is None or health.settled or not successors or hold is None:
        return False
    _, states, _ = snapshot
    for monitor in health.pending + health.overdue:
        state = states.get(monitor.id)
        since = (state.last_success_at if state else None) or monitor.created_at
        if not hold_explains(hold, since, monitor.interval_minutes, at):
            return False
    return True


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
              say: Callable[[str], None] = print, cooldown: Callable[[], Any] | None = None) -> Outcome:
    """``cooldown`` reads the shared BookMyShow pause document (raw); None
    never reads it (no pause is ever reported)."""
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
            _resolve(api, notify, recipients, None, say, idle=True)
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
    state = ""
    snapshot = None
    health: Health | None = None
    hold_read_at: datetime | None = None
    hold = None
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
            if not active and not only_unknown and at - last_kick >= GRACE and state in ("", "active"):
                state = _workflow_state(api, say)
            if not active and at - last_kick >= GRACE and not only_unknown:
                if looping:
                    if not any("crash loop" in n for n in outcome.notes):
                        outcome.notes.append("crash loop")
                        say(f"::error::[supervisor] {CRASH_LOOP}+ worker runs ended within an hour without a check "
                            f"({_describe(runs)}); not dispatching again")
                elif state not in ("", "active"):
                    break                           # nothing can start: say so now, try nothing
                elif state and outcome.recoveries < MAX_RECOVERIES:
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
                if (cooldown is not None and successors and snapshot is not None and not unknown
                        and health is not None and not health.settled
                        and (hold_read_at is None or at - hold_read_at >= HOLD_REREAD)):
                    from monitor.watchdog import provider_hold

                    hold, hold_read_at = provider_hold(cooldown, at, say, "supervisor"), at
                    if _paused(snapshot, unknown, health, successors, hold, at):
                        outcome.verdict = "paused"
                        due = len(health.pending) + len(health.overdue)
                        if hold.until > at:
                            end = (request_gate.NO_END if hold.refused_at is not None else
                                   f"until {fmt_datetime(hold.until)} IST")
                            say(f"::notice::[supervisor] paused by BookMyShow: {hold.reason[:80]}, at "
                                f"{fmt_datetime(hold.last_429_at)} IST, requests held {end}; worker {_describe(successors, 1)} is running "
                                f"and respects it ({due} monitor(s) due). Not an outage.")
                            _announce_pause(api, notify, _recipients(snapshot, at, operator), hold, say)
                        else:
                            say(f"::notice::[supervisor] the BookMyShow pause ended at {fmt_datetime(hold.until)}"
                                f" IST; worker {_describe(successors, 1)} is running and {due} monitor(s) "
                                "are within their grace for a first check. The watchdog and the next "
                                "scheduled supervisor alert if none arrives.")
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
                        crash_loop=looping, store_known=snapshot is not None, state=state)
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
    from config import publiclog
    from platforms import access

    publiclog.protect()

    if access.nothing_to_ask():
        print(f"::notice::[supervisor] {access.PAUSED}; there are no checks to watch over")
        return 0
    from monitor.watchdog import _read_cooldown, _read_store

    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        print("::error::[supervisor] GitHub credentials or repository not configured")
        return 1
    raw = (os.environ.get("AFTER_RUN_ID") or "").strip()
    after = int(raw) if raw.isdigit() else None
    outcome = supervise(after_run_id=after, api=github(token, repo), read=lambda: _read_store(now_ist()),
                        notify=_notify, operator=_operator, cooldown=_read_cooldown)
    print(f"[supervisor] verdict={outcome.verdict} recoveries={outcome.recoveries}")
    return 0 if outcome.ok else 1


if __name__ == "__main__":
    sys.exit(main())
