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
from datetime import datetime, timedelta
from typing import Any

from config.timezone import fmt_datetime, fmt_time, now_ist, parse_iso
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
    ids = {catalogue.movie_from_entry(e).id for e in entries}
    reads = [parse_iso(p.get("read_at")) for i, r in records.items() if i in ids and isinstance(r, dict)
             for p in (r.get("parts") if isinstance(r.get("parts"), dict) else {}).values() if isinstance(p, dict)]
    return Health(films, never, overdue, parts, unread, expired, recent, max((t for t in reads if t), default=None))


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


def held(state: dict[str, Any]) -> str:
    """"BLOCKED" when BookMyShow refused (only the owner ends that), "PAUSED"
    when it asked us to wait, "" when the last sync was free to ask."""
    if state.get("hold") == catalogue.REFUSED or state["status"] is catalogue.SyncStatus.BLOCKED:
        return "BLOCKED"
    return "PAUSED" if state.get("hold") == catalogue.PAUSED else ""


def banner(state: dict[str, Any], now: Health) -> tuple[str, str]:
    """(status, message) for ``components.catalogue_banner``: how the last
    sync went, with how old the details are counted now."""
    status = state["status"].value
    if stopped := held(state):
        # Whatever the run before it did, this is why nothing is new.
        saved = f"The newest listing here was read on {fmt_datetime(now.newest)}." if now.newest else ""
        until = state.get("hold_until")
        if stopped == "PAUSED":
            when = "" if until is None else (f"Requests may start again after {fmt_datetime(until)}." if until > now_ist() else
                                             f"The pause ended at {fmt_datetime(until)}; no sync has run since.")
            return stopped, " ".join(p for p in (when, saved) if p)
        return stopped, " ".join(p for p in (state["message"] if status == "BLOCKED" else "", saved) if p)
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


# ── The engine's catalogue (monitor/engine.py, engine/src/42_catalogue.js) ──
#: When its rounds begin, hours IST, and how long one may take to begin.
ROUNDS = (0, 6, 12, 18)
LATE = timedelta(minutes=45)


@dataclass(frozen=True)
class EngineCatalogue:
    """``state``: complete, partial, failed, running, delayed, unavailable,
    refused, waiting, off or never. ``title`` and ``lines`` say only what the
    engine recorded."""
    state: str
    tone: str                       # ok · warn · bad · info
    title: str
    lines: tuple[str, ...] = ()
    complete_at: datetime | None = None
    read: int = 0
    wanted: int = 0
    next_at: datetime | None = None
    cinemas: int = 0


def next_round(at: datetime) -> datetime:
    day = at.replace(minute=0, second=0, microsecond=0)
    return next(t for t in ((day.replace(hour=0) + timedelta(days=d, hours=h)) for d in (0, 1) for h in ROUNDS) if t > at)


def _round_begun(at: datetime) -> datetime:
    return max(t for t in ((at.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(hours=h)) for h in ROUNDS) if t <= at)


def said(moment: datetime, at: datetime) -> str:
    """"10:43 PM", with the day when it was not today."""
    return fmt_time(moment) if moment.date() == at.date() else f"{fmt_time(moment)} on {moment.day} {moment.strftime('%b')}"


def engine_catalogue(status: Any, cinemas: int, at: datetime | None = None) -> EngineCatalogue:
    """How the catalogue of the engine's theatres stands. Pure: everything is
    from the engine's own status (``monitor.engine.EngineStatus``)."""
    at = at or now_ist()
    one = f"{cinemas} cinema{'s' if cinemas != 1 else ''} currently configured"
    if status is None or not status.raw:
        return EngineCatalogue("unavailable", "warn", "Supported cinemas: not available", ("The engine has not reported yet.", one), cinemas=cinemas)
    c = status.catalogue
    done = parse_iso(c.get("complete_at")) if isinstance(c.get("complete_at"), str) else None
    read, wanted = (v if isinstance(v := c.get(k), int) and not isinstance(v, bool) else 0 for k in ("read", "wanted"))
    updated = f"Supported cinemas updated at {said(done, at)}" if done else "Supported cinemas: not read in full yet"
    state, source = str(c.get("state") or "never"), str(status.source.get("state") or "")
    online, upcoming = status.online(at), next_round(at)
    pairs = f"{read} of {wanted} cinema-date combinations"

    def made(name: str, tone: str, *lines: str, expect: bool = True) -> EngineCatalogue:
        return EngineCatalogue(name, tone, updated, tuple(x for x in (*lines, one) if x), done, read, wanted, upcoming if expect else None, cinemas)

    if status.mode == "stopped":
        return made("off", "info", "The engine is stopped, so nothing new is read.", expect=False)
    if not online:
        return made("unavailable", "bad", "The engine is offline, so nothing new is read. What was read before is kept.", expect=False)
    if source == "refused":
        return made("refused", "bad", "BookMyShow refuses the engine's requests. What was read before is kept.", expect=False)
    if source in ("not_authorised", "unverified"):
        return made("waiting", "warn", "The engine waits for the owner's permission.", expect=False)
    if state == "off":
        return made("off", "info", "Automatic updates are switched off.", expect=False)
    if source == "rate_limited":
        return made("waiting", "warn", "BookMyShow asked the engine to wait. It goes on by itself.")
    if state == "running":
        return made("running", "info", f"Being refreshed now: {pairs} read")
    slot, begun = str(c.get("slot") or ""), _round_begun(at)
    if slot != begun.strftime("%Y%m%d%H") and at - begun > LATE:
        return made("delayed", "warn", f"The round of {fmt_time(begun)} has not begun yet.")
    if state == "complete":
        return made("complete", "ok", f"{pairs} refreshed")
    if state == "partial":
        return made("partial", "warn", f"{pairs} refreshed. The others keep what was read before.")
    if state == "failed":
        return made("failed", "bad", "The last round read nothing. What was read before is kept.")
    return made("never", "info", "No round has run yet.")


def older_catalogue(view, now: Health) -> str:
    """What is said of the city-wide catalogue beside the engine's: that it is
    there, from when it is, and that it is history."""
    read = now.newest or max((t for e in view.entries if (t := parse_iso(e.get("resolved_at")))), default=None)
    when = f", last read on {read.day} {read.strftime('%b %Y')}" if read else ""
    films = sum(1 for m in view.movies if m.shelf == "saved") if any(m.shelf for m in view.movies) else len(view.movies)
    return f"Historical Hyderabad catalogue available: {_films(films)}{when}. It is not being updated and says nothing about today."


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


__all__ = ["EngineCatalogue", "GOAL", "Health", "ROUNDS", "banner", "diagnostics", "engine_catalogue", "goal_line", "health", "held", "listings_age",
           "measure", "next_round", "older_catalogue", "said"]
