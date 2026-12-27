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

from config.timezone import now_ist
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

    @property
    def current(self) -> int:
        return self.films - self.never - self.overdue


def measure(entries: list[dict[str, Any]], data: dict[str, Any], at: datetime) -> Health:
    films = never = overdue = parts = unread = expired = recent = 0
    records = data.get("movies") or {}
    for entry in entries:
        films += 1
        movie = catalogue.movie_from_entry(entry)
        try:
            known = refresh.coverage(refresh.adopt(records.get(movie.id), movie, entry, at), movie, at)
        except (AttributeError, KeyError, TypeError, ValueError):       # a damaged row is unknown, not a crash
            known = {"parts": 1, "unread": 1, "expired": 0, "recent": 0, "never": True, "overdue": True}
        parts += known["parts"]
        unread += known["unread"]
        expired += known["expired"]
        recent += known["recent"]
        if known["never"] and not entry.get("resolved_at"):
            never += 1
        elif known["overdue"]:
            overdue += 1
    return Health(films, never, overdue, parts, unread, expired, recent)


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
    """(css, text) for the platform card: when the city was last read. Green
    only while the listings behind it meet the goal too: a sync that ended is
    not yet a catalogue that is up to date."""
    read, at = view.sync["at"], at or now_ist()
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
    if now.overdue:
        parts.append(f"{_films(now.overdue)} last read more than 30 hours ago or only in part.")
    if now.never:
        parts.append(f"{_films(now.never)} not read yet.")
    if now.overdue or now.never:
        parts.append(f"{_films(now.current)} up to date. A few are read at every sync, nearest dates first.")
    message = " ".join(p for p in parts if p)
    return ("PARTIAL" if message else "OK"), message


def _n(record: dict[str, Any], name: str) -> str:
    value = record.get(name)
    return str(value) if isinstance(value, int) and not isinstance(value, bool) else "not recorded"


def diagnostics(record: dict[str, Any], now: Health) -> list[tuple[str, str]]:
    """(label, value) rows for the administrator: what the last sync did, and
    separately what the catalogue covers now. A finished run and a full
    catalogue are different things, so they are never one number."""
    planned, sent, answered = (record.get(k) for k in ("requests_planned", "requests_sent", "requests_answered"))
    counted = all(isinstance(v, int) for v in (planned, sent, answered))
    return [
        ("Last batch", {"complete": "Finished what it planned", "incomplete": "Stopped before its plan was done"}
         .get(str(record.get("outcome")), "Not recorded")),
        ("Requests planned / sent / answered", f"{planned} / {sent} / {answered}" if counted else "not recorded"),
        ("Planned but not sent", str(max(0, planned - sent)) if counted else "not recorded"),
        ("Kept for or used by monitors", _n(record, "requests_reserved")),
        ("Next request budget", _n(record, "request_budget")),
        ("Last HTTP 429", str(record.get("rate_limited_at") or "none recorded")[:16].replace("T", " ")),
        ("Films up to date now", f"{now.current} of {now.films}"),
        ("Films out of date / never read", f"{now.overdue} / {now.never}"),
        (f"Date pages read in the last {GOAL} hours", f"{now.recent} of {now.parts}"),
        ("Date pages not too old to show", f"{now.parts - now.unread - now.expired} of {now.parts}"),
        ("Date pages too old / not read", f"{now.expired} / {now.unread}"),
    ]


__all__ = ["GOAL", "Health", "banner", "diagnostics", "goal_line", "health", "listings_age", "measure"]
