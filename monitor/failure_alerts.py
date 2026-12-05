"""Failure and recovery emails for the ALLU Dolby watch.

Why: a failed check (BookMyShow refused, timed out, or answered in part) is
safe — it never records "no tickets", keeps the last real observation and
the next check runs on time — but until now it was silent: the counters
moved and nobody was told. On 5 Dec 2026 BookMyShow refused six checks in a
row (HTTP 429, 25 minutes) and no email went out. For the one watch the
project exists for, the owner must know when the monitor cannot see.

What: for a monitor holding the expedited watch (Avengers: Doomsday,
Hyderabad, ALLU Cinemas, Dolby Cinema, every five minutes —
:func:`monitor.discovery.is_expedited_watch`), after
:data:`FAILURE_ALERT_AFTER` consecutive failed checks, one email to the
monitor's own alert address saying BookMyShow could not be checked and that
availability is **unknown**; and after the first successful check that
follows a failure email, one recovery email. One of each per failure
episode (a run of consecutive failures). Every other monitor is untouched:
no email, and no new fields on its state.

How duplicates are prevented: the email is marked as sent in the monitor's
state document *before* SMTP is contacted (the same reserve-then-send order
as ticket alerts), so a worker that stops mid-send, a restart or the next
50-minute segment never sends it again. A definite SMTP failure takes the
mark back and the next failing check retries, at most :data:`MAX_TRIES`
times per email; an uncertain delivery is never resent. If the mark cannot
be written, nothing is sent. Nothing here can stop or delay a check: every
error is caught and logged without addresses or IDs.
"""

from __future__ import annotations

from datetime import datetime
from html import escape
from typing import Callable

from config.timezone import fmt_datetime
from monitor.models import Monitor
from monitor.state import MonitorState

#: Consecutive failed checks before the failure email (five-minute watch:
#: about ten minutes without a successful look at BookMyShow).
FAILURE_ALERT_AFTER = 2

#: SMTP attempts per email (failure or recovery) before giving up on it.
MAX_TRIES = 3


def _send(to: str, subject: str, html: str, text: str) -> None:
    from notifications.email import send_email

    send_email(to, subject, html, text)


def watched(monitor: Monitor) -> bool:
    from monitor.discovery import is_expedited_watch

    try:
        return is_expedited_watch(monitor)
    except Exception:  # noqa: BLE001 - never stops a check
        return False


def track(ms: MonitorState, ok: bool, checked_at: datetime) -> None:
    """Record the failure episode after :func:`monitor.changes.apply_outcome`."""
    if ok:
        return
    if ms.consecutive_errors <= 1 or ms.failing_since is None:
        ms.failing_since = checked_at
    ms.episode_failures = ms.consecutive_errors


def owed(ms: MonitorState) -> str:
    """'failure', 'recovery' or '' — which email this state calls for."""
    if (ms.consecutive_errors >= FAILURE_ALERT_AFTER and not ms.failure_alert
            and ms.failure_alert_tries < MAX_TRIES):
        return "failure"
    if ms.consecutive_errors == 0 and ms.failure_alert:
        return "recovery"
    return ""


def _close(ms: MonitorState) -> None:
    ms.failing_since = None
    ms.episode_failures = 0
    ms.failure_alert = ""
    ms.failure_alert_tries = 0


def _targets(monitor: Monitor) -> str:
    return ", ".join(f"{t.venue_name} · {t.fmt}" for t in monitor.targets) or "—"


def render(kind: str, monitor: Monitor, ms: MonitorState) -> tuple[str, str, str]:
    title, where = monitor.movie.title, _targets(monitor)
    if kind == "failure":
        subject = f"TicketRadar couldn't check BookMyShow — {title} ({where})"
        lines = [
            f"TicketRadar could not check BookMyShow for {title} — {where}.",
            "",
            "Ticket availability is UNKNOWN right now. This is not a 'no tickets' result: the last real "
            "observation is kept, nothing has been marked unavailable, and a ticket alert will still be "
            "sent the moment a check sees tickets.",
            "",
            f"Failed checks in a row: {ms.episode_failures}",
            f"First failure: {fmt_datetime(ms.failing_since)} IST",
            f"Latest failure: {fmt_datetime(ms.last_check_at)} IST",
            f"Reason: {(ms.last_error or 'unknown')[:300]}",
            "",
            f"The monitor keeps checking every {monitor.interval_minutes} minutes. You will get one more "
            "email when checks succeed again. Meanwhile you may want to look at BookMyShow yourself.",
        ]
    else:
        subject = f"TicketRadar is checking BookMyShow again — {title} ({where})"
        lines = [
            f"TicketRadar can check BookMyShow again for {title} — {where}.",
            "",
            f"Checks failed from {fmt_datetime(ms.failing_since)} IST "
            f"({ms.episode_failures} in a row); the first successful check was at "
            f"{fmt_datetime(ms.last_success_at)} IST.",
            "",
            "Monitoring continues as before. If tickets are found you will get the usual ticket alert.",
        ]
    text = "\n".join(lines)
    html = "".join(f"<p>{escape(line)}</p>" if line else "" for line in lines)
    return subject, f"<div style=\"font-family:sans-serif\">{html}</div>", text


def handle(monitor: Monitor, ms: MonitorState, *, persist: Callable[[], str],
           send: Callable[[str, str, str, str], None] | None = None) -> str:
    """Send the email this state owes, if any. Never raises. Returns what
    happened, for the log ('' when nothing was owed)."""
    try:
        return _handle(monitor, ms, persist=persist, send=send or _send)
    except Exception as exc:  # noqa: BLE001 - an alert must never stop a check
        return f"skipped ({type(exc).__name__})"


def _handle(monitor: Monitor, ms: MonitorState, *, persist: Callable[[], str],
            send: Callable[[str, str, str, str], None]) -> str:
    from notifications.email import DeliveryUncertain

    kind = owed(ms)
    if not kind:
        if ms.consecutive_errors == 0 and (ms.failing_since or ms.episode_failures or ms.failure_alert_tries):
            _close(ms)       # an episode ended with no failure email delivered: nothing to recover from
        return ""
    before = (ms.failing_since, ms.episode_failures, ms.failure_alert, ms.failure_alert_tries)
    subject, html, text = render(kind, monitor, ms)
    tries = ms.failure_alert_tries + 1
    if kind == "failure":
        ms.failure_alert, ms.failure_alert_tries = "sent", tries
    else:
        _close(ms)
    # Marked before SMTP: never sent twice, whatever happens after this write.
    if persist() != "stored":
        ms.failing_since, ms.episode_failures, ms.failure_alert, ms.failure_alert_tries = before
        return f"{kind} email not sent: its mark could not be stored; next check retries"
    try:
        send(monitor.notify_email, subject, html, text)
    except DeliveryUncertain:
        return f"{kind} email delivery uncertain; not resent"
    except Exception as exc:  # noqa: BLE001 - bounded retry on later checks
        ms.failing_since, ms.episode_failures, ms.failure_alert, ms.failure_alert_tries = before
        ms.failure_alert_tries = tries
        gave_up = tries >= MAX_TRIES
        if gave_up and kind == "recovery":
            _close(ms)
        persist()
        return (f"{kind} email failed ({type(exc).__name__})"
                + ("; giving up on it" if gave_up else "; will retry on the next check"))
    if kind == "failure":
        ms.failure_alert_tries = 0       # the recovery email gets its own tries
    return f"{kind} email sent"


__all__ = ["FAILURE_ALERT_AFTER", "MAX_TRIES", "handle", "owed", "render", "track", "watched"]
