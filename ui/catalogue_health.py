"""How much of the catalogue is known and recent *now*, for the pages.

The sync record says how the last run went. It cannot say how old the
catalogue is when somebody looks at it: a count stored at the last sync
stays the same while films go on ageing. So the pages count from each
event's and date's own read time, when they are drawn. Reads two files the
app already has; asks nobody anything.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from config.timezone import now_ist, parse_iso
from explorer import snapshot as snap_store
from monitor import catalogue, refresh

#: The sentence an earlier sync stored with the count it had then.
_STORED_COUNT = re.compile(r"\s*\d+ movie\(s\) have details older than [^.]*\.", re.I)


@dataclass(frozen=True)
class Health:
    films: int = 0
    never: int = 0          # no theatre or show known yet
    overdue: int = 0        # read once, but its nearest date is unread or too old now
    parts: int = 0          # event-and-date pages the catalogue covers
    unread: int = 0
    expired: int = 0
    recent: int = 0         # read within the six hours that are the goal
    newest: datetime | None = None      # the latest read of anything

    fresh_films: int = 0
    partial_films: int = 0
    stale_films: int = 0

    @property
    def current(self) -> int:
        return self.films - self.never - self.overdue


def measure(entries: list[dict[str, Any]], data: dict[str, Any], at: datetime) -> Health:
    films = never = overdue = parts = unread = expired = recent = 0
    fresh = partial = stale = 0
    records = data.get("movies") or {}
    for entry in entries:
        films += 1
        movie = catalogue.movie_from_entry(entry)
        try:
            known = refresh.coverage(refresh.adopt(records.get(movie.id), movie, entry, at), movie, at)
        except (AttributeError, KeyError, TypeError, ValueError):       # a damaged row is unknown, not a crash
            known = {"parts": 1, "unread": 1, "expired": 0, "recent": 0, "never": True, "overdue": True}
        fresh += bool(known["parts"] and known["recent"] == known["parts"])
        partial += 0 < known["recent"] < known["parts"]
        stale += known["parts"] > known["recent"] + known["unread"]
        parts += known["parts"]
        unread += known["unread"]
        expired += known["expired"]
        recent += known["recent"]
        if known["never"] and not entry.get("resolved_at"):
            never += 1
        elif known["overdue"]:
            overdue += 1
    ids = {catalogue.movie_from_entry(e).id for e in entries}
    reads = [parse_iso(p.get("read_at")) for i, r in records.items() if i in ids and isinstance(r, dict)
             for p in (r.get("parts") if isinstance(r.get("parts"), dict) else {}).values() if isinstance(p, dict)]
    return Health(films, never, overdue, parts, unread, expired, recent, max((t for t in reads if t and t <= at), default=None),
                  fresh, partial, stale)


_held: tuple[Any, Any, Health] | None = None


def health(view, at: datetime | None = None) -> Health:
    """:func:`measure` for a city's view, worked out at most once a minute
    per version of the files."""
    global _held
    at = at or now_ist()
    key = (snap_store.signature(), at.replace(second=0, microsecond=0))
    held = _held
    if held is None or held[0] is not view or held[1] != key:
        try:
            data = snap_store.shared()
        except (OSError, ValueError):
            data = {}
        held = _held = (view, key, measure(view.entries, data, at))
    return held[2]


#: What a full refresh is meant to take, in hours.
GOAL = int(refresh.TARGET.total_seconds() // 3600)
#: The share of the listings that has to be that recent to call it met.
MET = .9


def listings_age(view, at: datetime | None = None) -> tuple[str, str]:
    """(css, text) for the platform card: when the city was last read in full,
    or, before any full sync, when anything of it was last read. A run that
    failed makes nothing younger. Green only while the listings behind it meet
    the goal too."""
    at = at or now_ist()
    read = view.sync.get("completed_at") or health(view, at).newest
    if read is None:
        return "neutral", "Not read yet"
    hours = (at - read).total_seconds() / 3600
    if hours < 48:
        when = "Updated just now" if hours < 1 else f"Updated {int(hours)}h ago"
    else:
        when = f"Listings from {read.day} {read.strftime('%b')}"
    now = health(view, at)
    return ("ok" if hours <= GOAL and now.recent >= MET * now.parts > 0 else "neutral"), when


def goal_line(now: Health) -> tuple[str, str]:
    """(kind, text): how much of the catalogue meets the six-hour goal now."""
    if not now.parts:
        return "info", "No theatre or showtime listing has been read yet."
    return ("ok" if now.recent >= MET * now.parts else "info",
            f"{now.recent} of {now.parts} listings were read in the last {GOAL} hours, the goal for a full refresh.")


def _films(n: int) -> str:
    return f"{n} film{'s' if n != 1 else ''}"


def banner(state: dict[str, Any], now: Health) -> tuple[str, str]:
    """(status, message) for ``components.catalogue_banner``: how the last
    sync went, with how old the details are counted now."""
    status = state["status"].value
    if status not in ("OK", "PARTIAL"):
        return status, state["message"]
    parts = [_STORED_COUNT.sub("", state["message"] or "").strip()]
    if "completed_at" in state and state["completed_at"] is None:
        parts.append("No full sync is recorded yet.")
    if now.overdue:
        parts.append(f"{_films(now.overdue)} last read more than 30 hours ago or only in part.")
    if now.never:
        parts.append(f"{_films(now.never)} not read yet.")
    if now.overdue or now.never:
        parts.append(f"{_films(now.current)} up to date. The next sync reads them again.")
    message = " ".join(p for p in parts if p)
    return ("PARTIAL" if message else "OK"), message


def _n(record: dict[str, Any], name: str) -> str:
    value = record.get(name)
    return str(value) if isinstance(value, int) and not isinstance(value, bool) else "not recorded"


def diagnostics(record: dict[str, Any], now: Health) -> list[tuple[str, str]]:
    """(label, value) rows for the administrator: what the last sync did, and
    separately what the catalogue covers now. A finished run and a full
    catalogue are different things, so they are never one number."""
    def of(name: str, whole: str) -> str:
        return f"{_n(record, name)} of {_n(record, whole)}" if isinstance(record.get(whole), int) else "not recorded"

    return [
        ("Last sync run", {"complete": "Complete", "incomplete": "Not complete", "running": "Begun, not ended"}
         .get(str(record.get("outcome")) if "stopped" in record or record.get("outcome") == "running" else "",
              "Not recorded")),
        ("Films fully synced", of("synced", "eligible")),
        ("Films in part / failed / not reached", " / ".join(_n(record, k) for k in ("partial", "failed", "not_attempted"))),
        ("Date pages read in that sync", of("read", "required")),
        ("Stopped because", str(record.get("stopped") or ("it did not stop early" if "stopped" in record else "not recorded"))[:160]),
        ("Last full sync that was complete", str(record.get("completed_at") or "none recorded")[:16].replace("T", " ")),
        ("Films up to date now", f"{now.current} of {now.films}"),
        ("Films out of date / never read", f"{now.overdue} / {now.never}"),
        (f"Date pages read in the last {GOAL} hours", f"{now.recent} of {now.parts}"),
        ("Date pages not too old to show", f"{now.parts - now.unread - now.expired} of {now.parts}"),
        ("Date pages too old / not read", f"{now.expired} / {now.unread}"),
    ]


__all__ = ["GOAL", "Health", "banner", "diagnostics", "goal_line", "health", "listings_age", "measure"]


def monitor_line(monitor, state, at):
    """Only persisted successes establish a check time. Attempts still determine the next due time."""
    from config.timezone import fmt_datetime

    success = state.last_success_at
    last = fmt_datetime(success) if success and success <= at else "unconfirmed"
    due = state.next_check_at(monitor.interval_minutes)
    reason = ("provider blocked" if state.last_error_kind == "BLOCKED" else
              "check failed" if state.consecutive_errors else
              "no confirmed check" if last == "unconfirmed" else
              "check overdue" if due and due < at else "waiting for next check")
    expected = fmt_datetime(due) if due and due < monitor.monitor_until else (
        "due now" if not due else "after monitor ends")
    gap = f"{state.success_gap_minutes:g} min" if state.success_gap_minutes else "unmeasured"
    mail = "delivery error" if state.last_email_error else "no delivery error recorded"
    return (f"{monitor.movie.title} | {reason} | last success {last} | next due {expected} | "
            f"requested {monitor.interval_minutes} min | last success gap {gap} | email {mail}")


def collection_panel(view, monitors, states, at):
    import streamlit as st
    from config.timezone import fmt_datetime
    from monitor.state import MonitorState

    known = health(view, at)
    record = view.sync
    active = [m for m in monitors if m.is_running(at)]
    def stamp(key):
        value = record.get(key)
        return fmt_datetime(value) if value and value <= at else "unconfirmed"

    st.caption(f"IST | Last complete catalogue {stamp('completed_at')} | Last recorded attempt {stamp('at')}")
    st.caption(f"All dates fresh {known.fresh_films}/{known.films} | Partly fresh {known.partial_films} | "
               f"With stale data {known.stale_films} | Unread event dates {known.unread}")
    if record.get("status") == catalogue.SyncStatus.BLOCKED:
        st.warning("Last catalogue attempt blocked. A provider refusal requires owner review. "
                   "Cached listings cannot confirm current availability.")
    elif record.get("status") != catalogue.SyncStatus.OK or not known.films or known.fresh_films < known.films:
        st.caption("Catalogue freshness incomplete. Missing listings cannot confirm sold-out shows.")
    st.caption(f"Active monitors {len(active)} | Live provider and workflow status unknown")
    for monitor in active:
        st.text(monitor_line(monitor, states.get(monitor.id) or MonitorState(), at))
