"""What everybody is told when checks don't run as they should: what it means
for their monitors, in everyday words, and only while they have one running.

A failure is never left out or called something milder than it is: while
nothing is checked, that is what is said. What is behind it is the
administrator's (``ui.control``).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from config.timezone import fmt_datetime, fmt_time, parse_iso
from monitor.engine import EngineStatus
from monitor.models import Monitor

#: The newest answer may be this old before it is called late (``monitor.engine.headline``).
LATE = timedelta(minutes=30)
LOOK = "If it is urgent, look on BookMyShow yourself."


def _when(moment: datetime | None, at: datetime) -> str:
    return "" if moment is None else fmt_time(moment) if at - moment < timedelta(hours=12) else fmt_datetime(moment)


def service(status: EngineStatus | None, at: datetime) -> tuple[str, str, str] | None:
    """(tone, title, text) when checks as a whole are not running well."""
    if status is None:
        return "bad", "Monitoring hasn't started yet", f"Your monitors are saved, but nothing is being checked so far. {LOOK}"
    if status.mode == "stopped":
        return "bad", "Monitoring is switched off", f"Nothing is being checked until the administrator switches it on again. Your monitors are saved. {LOOK}"
    if not status.online(at) or status.mode == "offline":
        last = _when(status.last_ok_check, at)
        return "bad", "Monitoring is temporarily delayed", (f"No checks are running right now{f'; the last one was at {last}' if last else ''}. They go on by themselves. {LOOK}")
    if status.mode == "quota":
        return "bad", "Monitoring is paused for now", f"Today's checks are nearly used up. They go on by themselves as soon as there is room again. {LOOK}"
    source, state = status.source, str(status.source.get("state") or "")
    if state == "refused":
        return "bad", "BookMyShow isn't letting us check", "New tickets can't be noticed at the moment. That doesn't mean there are none: please look on BookMyShow yourself."
    if state in ("not_authorised", "unverified"):
        return "warn", "Monitoring hasn't started yet", f"It waits for the administrator. Nothing is being checked so far. {LOOK}"
    if state == "rate_limited":
        until = parse_iso(source.get("until")) if isinstance(source.get("until"), str) else None
        return "warn", "Monitoring is temporarily delayed", f"BookMyShow asked us to wait. Checks go on by themselves{f' after {fmt_time(until)}' if until else ' later'}."
    if state == "unavailable":
        return "warn", "BookMyShow isn't answering right now", "We're trying again automatically. That doesn't mean that there are no tickets."
    if status.last_ok_check is not None and at - status.last_ok_check > LATE:
        return "warn", "Monitoring is temporarily delayed", f"The last successful check was at {_when(status.last_ok_check, at)}. We're trying again automatically."
    return None


def cinemas(status: EngineStatus, mine: list[Monitor]) -> tuple[str, str, str] | None:
    """A cinema of this person's that does not answer while others do."""
    watched = {t.venue_code: t.venue_name for m in mine for t in m.targets}
    silent = sorted({watched[str(g.get("venue"))] for g in status.groups.values()
                     if str(g.get("venue")) in watched and g.get("state") in ("unavailable", "unreadable", "refused", "rate_limited")})
    if not silent:
        return None
    one = len(silent) == 1
    return "warn", f"{' and '.join(silent)} {'isn’t' if one else 'aren’t'} responding right now", "We're trying again automatically. Your other cinemas are checked as usual." \
        if len(silent) < len(set(watched.values())) else "We're trying again automatically. Until then it isn't known whether tickets are available."


def emails(mine: list[Monitor], states: dict[str, Any]) -> tuple[str, str, str] | None:
    """An alert whose email did not go out, or may not have."""
    for m in mine:
        state = states.get(m.id)
        mail = (state.engine.get("mail") if state is not None and isinstance(state.engine.get("mail"), dict) else None) or {}
        if mail.get("status") in ("failed", "uncertain"):
            return "warn", f"An email about {m.movie.title} {'could not be sent' if mail['status'] == 'failed' else 'may not have arrived'}", \
                "What was found is on this page and under My Monitors. New tickets are mailed as usual."
    return None


def for_person(status: EngineStatus | None, monitors: list[Monitor], states: dict[str, Any], at: datetime) -> tuple[str, str, str] | None:
    """The one notice worth showing, or None. Nothing without a running monitor."""
    mine = [m for m in monitors if m.on_engine and m.is_running(at)]
    if not mine:
        return None
    return service(status, at) or cinemas(status, mine) or emails(mine, states)


__all__ = ["cinemas", "emails", "for_person", "service"]
