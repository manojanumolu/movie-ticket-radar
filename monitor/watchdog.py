"""The monitoring watchdog: is the worker still checking the running monitors?

Run by ``.github/workflows/monitor-watchdog.yml`` on its own schedule, in its
own concurrency group — never by the worker chain it watches. It reads, with
the worker's service account:

* the monitors whose stored status is ``ACTIVE`` (one indexed query), and
* the ``monitor_state`` document of each that is actually running,

plus the latest runs of the worker workflow from the GitHub API (read-only).
It never reads BookMyShow, never writes Firestore and never dispatches.

A running monitor is **stale** when its last check (``last_check_at``) is
older than :func:`stale_after` (three intervals, at least 20 minutes): the
worker is not checking it at all — no successor, a dead or queued chain,
Firestore or credentials failing inside the worker, a crash before the check.
That is an outage. Everything else is not:

* checks that run but fail (BookMyShow refused) — the worker's own failure
  email covers them (``monitor.failure_alerts``); noted here, not alerted;
* a healthy check that found no tickets — not even noted;
* no running monitor (stopped, expired) — nothing to watch.

If the watchdog itself cannot read Firestore that is an outage too (the
worker reads the same store), named as credentials refused or unavailable.

One email per outage, one on recovery. Where "an alert is out" is kept: in
the previous watchdog run's own job — its step ``Outage alert active`` ran
(success) or was skipped — read from the GitHub API. No document is written,
so the deduplication still works when Firestore is the thing that is down.
A watchdog that crashes fails its job (GitHub's own failure notification)
without touching that marker.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable

from config.timezone import fmt_datetime, now_ist

WORKER_WORKFLOW = "bookmyshow-monitor.yml"
WATCHDOG_WORKFLOW = "monitor-watchdog.yml"
#: The marker step of this workflow: it runs only while an outage alert is out.
MARKER_STEP = "Outage alert active"
MIN_STALE = timedelta(minutes=20)


def stale_after(interval_minutes: int) -> timedelta:
    """How old a running monitor's last check may be before it is an outage:
    three of its intervals (a missed handover, a slow successor and a
    30-second poll fit inside), and never less than 20 minutes."""
    return max(MIN_STALE, timedelta(minutes=3 * max(1, int(interval_minutes or 0))))


@dataclass
class Finding:
    outage: bool
    summary: str                      # one line, safe to log and email
    details: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)   # not outages (BookMyShow failures, idle)


def _label(monitor) -> str:
    targets = ", ".join(f"{t.venue_name} · {t.fmt}" for t in monitor.targets) or "—"
    return f"{monitor.movie.title} ({targets}), every {monitor.interval_minutes} min"


def worker_status(runs: list[dict] | None) -> str:
    """One phrase about the worker chain, from its latest runs (newest first)."""
    if runs is None:
        return "the worker's runs could not be read from GitHub"
    active = [r for r in runs if r.get("status") in ("in_progress", "queued", "waiting", "pending", "requested")]
    if active:
        return f"a worker run is {active[0]['status'].replace('_', ' ')} (started {active[0].get('created_at', '?')})"
    if runs:
        last = runs[0]
        return (f"no worker run is running or queued — the last one ended {last.get('updated_at', '?')} "
                f"({last.get('conclusion') or last.get('status')}); the chain has no successor")
    return "no worker run was found"


def assess(monitors: list, states: dict, at: datetime, runs: list[dict] | None) -> Finding:
    """The verdict from what was read. ``monitors``: those stored ACTIVE."""
    running = [m for m in monitors if m.is_running(at)]
    if not running:
        return Finding(False, "no monitor is running: nothing to watch",
                       notes=[f"{len(monitors)} stored ACTIVE, none running (ended or not started)"])
    stale, notes = [], []
    for monitor in running:
        ms = states.get(monitor.id)
        last = getattr(ms, "last_check_at", None) if ms is not None else None
        limit = stale_after(monitor.interval_minutes)
        since = last or getattr(monitor, "created_at", None)
        if since is None or at - since > limit:
            age = "never checked" if last is None else f"last checked {fmt_datetime(last)} IST"
            stale.append(f"{_label(monitor)}: {age} — limit {int(limit.total_seconds() // 60)} min")
        elif ms is not None and ms.consecutive_errors:
            notes.append(f"{_label(monitor)}: checked on time but {ms.consecutive_errors} check(s) failed "
                         f"({(ms.last_error or '?')[:120]}) — BookMyShow, reported by the worker's own email")
    if stale:
        return Finding(True, f"{len(stale)} running monitor(s) are not being checked; {worker_status(runs)}",
                       details=stale, notes=notes)
    return Finding(False, f"{len(running)} running monitor(s) checked on time", notes=notes)


def store_failure(exc: BaseException) -> Finding:
    status = getattr(exc, "status", 0)
    kind = ("the worker's Firestore credentials were refused" if status in (401, 403)
            else "Firestore could not be read")
    return Finding(True, f"{kind} ({type(exc).__name__}{f' HTTP {status}' if status else ''}); "
                         "the worker reads the same store, so monitors are very likely not being checked")


# ── GitHub (read-only) ─────────────────────────────────────────────────────
Api = Callable[[str], Any]


def github(token: str, repo: str) -> Api:
    def get(path: str) -> Any:
        req = urllib.request.Request(f"https://api.github.com/repos/{repo}{path}", headers={
            "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read() or b"null")
    return get


def worker_runs(api: Api) -> list[dict] | None:
    try:
        return list((api(f"/actions/workflows/{WORKER_WORKFLOW}/runs?per_page=5") or {}).get("workflow_runs", []))
    except (urllib.error.URLError, OSError, ValueError, TypeError):
        return None


def alert_is_out(api: Api, current_run_id: str) -> bool | None:
    """Did the previous completed watchdog run leave an outage alert out?
    None when it cannot be told."""
    try:
        runs = (api(f"/actions/workflows/{WATCHDOG_WORKFLOW}/runs?status=completed&per_page=5") or {}).get(
            "workflow_runs", [])
        # A cancelled or skipped run decided nothing: look past it.
        previous = [r for r in runs if str(r.get("id")) != str(current_run_id)
                    and r.get("conclusion") in ("success", "failure")]
        if not previous:
            return False
        jobs = (api(f"/actions/runs/{previous[0]['id']}/jobs") or {}).get("jobs", [])
        for job in jobs:
            for step in job.get("steps", []):
                if step.get("name") == MARKER_STEP:
                    return step.get("conclusion") == "success"
        return False
    except (urllib.error.URLError, OSError, ValueError, TypeError, KeyError):
        return None


# ── email ──────────────────────────────────────────────────────────────────
def _send(subject: str, text: str) -> None:
    from html import escape

    from notifications.email import credentials, send_email

    address, _ = credentials()
    html = "".join(f"<p>{escape(line)}</p>" if line else "" for line in text.splitlines())
    send_email(address, subject, f"<div style=\"font-family:sans-serif\">{html}</div>", text)


def outage_email(finding: Finding, at: datetime) -> tuple[str, str]:
    lines = [
        "TicketRadar's watchdog found that monitoring is not progressing.",
        "",
        finding.summary,
        *[f"- {d}" for d in finding.details],
        "",
        "While this lasts, ticket availability for these monitors is UNKNOWN — this is not a 'no tickets' "
        "result. You get one more email when checks are seen again.",
        f"Seen at {fmt_datetime(at)} IST.",
    ]
    return "TicketRadar monitoring has stopped checking", "\n".join(lines)


def recovery_email(finding: Finding, at: datetime) -> tuple[str, str]:
    return ("TicketRadar monitoring is checking again",
            f"TicketRadar's watchdog sees monitoring progressing again: {finding.summary}.\n"
            f"Seen at {fmt_datetime(at)} IST.")


# ── one run ────────────────────────────────────────────────────────────────
def decide(finding: Finding, alerted: bool | None) -> str:
    """'outage' (send), 'recovery' (send), or '' (nothing to send)."""
    if finding.outage and alerted is not True:
        return "outage"                 # unknown → send: a duplicate is better than silence
    if not finding.outage and alerted is True:
        return "recovery"
    return ""


def run(*, read: Callable[[], tuple[list, dict]], api: Api | None, run_id: str,
        send: Callable[[str, str], None] = None, at: datetime | None = None,
        say: Callable[[str], None] = print) -> bool:
    """One watchdog pass. Returns whether an outage alert is out afterwards
    (the marker step runs). Never raises."""
    send = send or _send
    at = at or now_ist()
    runs = worker_runs(api) if api is not None else None
    try:
        monitors, states = read()
        finding = assess(monitors, states, at, runs)
    except Exception as exc:  # noqa: BLE001 - the store failing is itself the finding
        finding = store_failure(exc)
    say(f"[watchdog] {'OUTAGE' if finding.outage else 'ok'}: {finding.summary}")
    for line in finding.details:
        say(f"[watchdog]   {line}")
    for line in finding.notes:
        say(f"[watchdog]   note: {line}")
    alerted = alert_is_out(api, run_id) if api is not None else None
    action = decide(finding, alerted)
    if not action:
        return finding.outage and alerted is True
    subject, text = outage_email(finding, at) if action == "outage" else recovery_email(finding, at)
    try:
        send(subject, text)
    except Exception as exc:  # noqa: BLE001 - delivery uncertain or failed: decided below
        from notifications.email import DeliveryUncertain

        if isinstance(exc, DeliveryUncertain):
            say(f"[watchdog] {action} email: delivery uncertain; not resent")
            return action == "outage"
        say(f"::error::[watchdog] {action} email failed ({type(exc).__name__}); the next run retries")
        return action == "recovery"     # keep the previous marker, so the same email is retried
    say(f"[watchdog] {action} email sent")
    return action == "outage"


def _read_store() -> tuple[list, dict]:
    from monitor import state
    from monitor.worker import require_worker_backend

    require_worker_backend(in_actions=True)
    store = state._backend()
    monitors = store.load_monitors_for_checking()
    at = now_ist()
    states = {}
    for monitor in monitors:
        if monitor.is_running(at):
            raw = store.client.get(state.STATES, monitor.id)
            if raw is not None:
                states[monitor.id] = state.MonitorState.from_dict(raw)
    return monitors, states


def main() -> int:
    token, repo = os.environ.get("GITHUB_TOKEN", ""), os.environ.get("GITHUB_REPOSITORY", "")
    api = github(token, repo) if token and repo else None
    out = run(read=_read_store, api=api, run_id=os.environ.get("GITHUB_RUN_ID", ""))
    target = os.environ.get("GITHUB_OUTPUT")
    if target:
        with open(target, "a", encoding="utf-8") as fh:
            fh.write(f"alert={'active' if out else 'clear'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())


__all__ = ["Finding", "MARKER_STEP", "alert_is_out", "assess", "decide", "run", "stale_after",
           "store_failure", "worker_status"]
