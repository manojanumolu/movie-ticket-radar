"""The catalogue's incremental refresh: one BookMyShow request at a time.

One BookMyShow request answers for one *event* (a film's own event, or one
premium-format sibling such as "4DX 3D") on one *date*, at every theatre of
the city. That pair is the unit everything here is keyed by — a *part*:

* **planned** one part at a time (:func:`due`), so a film with seven events
  and three dates never has to fit in one run, and never takes a run whole;
* **stored** as it is answered (:func:`merge`): it replaces that event's shows
  on that date and nothing else, so an interruption loses nothing and a read
  of tomorrow never touches what is known about today;
* **aged** on its own (``parts[…]["read_at"]``): reading one date never makes
  another date fresh.

The record lives in ``data/showtimes.json`` beside the shows it describes
(``explorer.snapshot`` is its reader), per film::

    "parts":  {"ET1|20261224": {"read_at": …, "since": …, "failed_at": …, "fails": 1, "blank": …, "idle": [venue…]}},
    "events": {"ET1": {"at": …, "dates": […], "closed": […], "gone_at": …, "not_found": …}}

and each row of ``shows`` carries its event code as a ninth value. A tenth is
the moment it was seen, on a show no answer for its own date vouches for: one
another date's answer named, or an older record's. Its age is its own, and no
other answer renews it. Older code
reads the first eight values and the film's ``read_at`` — the *oldest* part's,
so it never takes old data for new — and older files are taken in by
:func:`adopt`. ``data/catalogue.json`` keeps its shape: its rows are derived
from this record (:func:`catalogue_entry`).

Nothing here sends a request; ``monitor.catalogue.sync_region`` does.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Iterable

from config.timezone import parse_iso, to_iso
from monitor.models import (
    Availability,
    MovieRef,
    Showtime,
    Snapshot,
    Venue,
    dedupe,
    merge_categories,
)

#: A part this old is no longer offered or counted as fresh (the Explorer's
#: own ``MAX_AGE``).
EXPIRES = timedelta(hours=30)
#: How many of a film's dates on sale the catalogue covers.
WINDOW_DATES = 3

#: The catalogue's goal, as in September 2026: everything it covers is read
#: again about every six hours. :data:`EXPIRES` is something else: until then a
#: read that could not be renewed is still shown, with its age.
TARGET = timedelta(hours=6)
#: (may be read again after, wanted by) — the age of a stored part. The film's
#: nearest date when it is today or tomorrow; every other date; an event that
#: had no dates on sale when last read. A sync comes every hour or two, so a
#: part is due some time before its six hours are over.
NEAR = (timedelta(hours=4), TARGET)
LATER = (timedelta(hours=4, minutes=30), TARGET)
IDLE = (timedelta(hours=5), TARGET)

#: The queue (:func:`due`, :func:`choose`): a film nothing is known about; then
#: nearest dates that are missing or too old to show; then the date that becomes
#: a film's nearest at midnight, if it would be missing or too old by then;
#: then nearest dates due a refresh and further dates never read; then the rest. Inside a tier the
#: earliest deadline goes first, and a deadline never moves while its part
#: waits. A further date becomes its film's nearest in a day or two; until
#: then every :data:`FURTHER_EVERY`-th request goes to whichever further date
#: has waited longest, so no tier can keep another out for ever.
NEW_FILM, NEEDED, NEXT, DUE, REST = range(5)
FURTHER_EVERY = 5

#: How long after it is first wanted a part never read is due.
UNREAD_FILM = timedelta(0)
UNREAD_NEAR = timedelta(hours=2)
UNREAD_LATER = timedelta(hours=3)      # before anything is read a second time (NEAR)

#: A part whose own read failed waits this long, doubled per failure in a row.
RETRY_BASE = timedelta(hours=2)
RETRY_MAX = timedelta(hours=24)

#: BookMyShow's listing must leave out an event (or a film) for this long
#: before what is stored for it is removed: one odd listing removes nothing.
GONE_AFTER = timedelta(hours=6)
FILM_GONE_AFTER = timedelta(hours=24)

SEP = "|"
#: Joins the events an older record's row may have come from (:func:`adopt`).
EITHER = "+"


@dataclass(frozen=True)
class Part:
    """One request the catalogue wants: ``date`` "" is the platform's default
    date, asked when the event's own dates are not known yet."""

    movie_id: str
    event: str
    date: str
    deadline: datetime
    tier: int

    @property
    def key(self) -> str:
        return f"{self.event}{SEP}{self.date}"


def events_of(movie: MovieRef) -> list[tuple[str, str]]:
    """``(event code, its format label)``: the film's own event ("") first."""
    labels = dict(movie.variants)
    return [(movie.event_code, ""), *((code, labels.get(code, "")) for code in movie.variant_codes)]


def request_for(movie: MovieRef, event: str) -> MovieRef:
    """The film as the adapter is asked for one event of it alone."""
    return replace(movie, event_code=event, variants=())


def blank(movie: MovieRef) -> dict[str, Any]:
    return {"region": movie.region_slug, "read_at": None, "venues": {}, "shows": [], "parts": {}, "events": {}}


def _day(at: datetime) -> str:
    return at.strftime("%Y%m%d")


def _rows(rec: dict[str, Any]) -> list[list]:
    return [r for r in rec.get("shows") or [] if isinstance(r, list) and len(r) >= 9]


def _identity(row: list) -> tuple:
    return tuple(row[:3]) + (row[6] or row[3],)


def _codes(raw: Any) -> list[str]:
    return [str(d) for d in raw if isinstance(d, (str, int))] if isinstance(raw, (list, tuple)) else []


def _sound(rec: dict[str, Any]) -> dict[str, Any]:
    """The record with only values of the shapes this module writes. What
    is damaged counts as not read, so it is simply read again."""
    def stamps(raw: dict, names: tuple[str, ...]) -> dict[str, Any]:
        return {n: raw[n] for n in names if isinstance(raw.get(n), str) and parse_iso(raw[n])}

    parts, events, venues = {}, {}, rec.get("venues")
    for key, info in rec["parts"].items():
        if isinstance(info, dict) and SEP in key:
            idle, fails = _codes(info.get("idle")), info.get("fails")
            parts[key] = {**stamps(info, ("read_at", "since", "failed_at", "blank")), **({"idle": idle} if idle else {}),
                          **({"fails": fails} if type(fails) is int else {})}
    for code, info in rec["events"].items():
        if isinstance(info, dict):
            events[code] = {**stamps(info, ("at", "gone_at", "not_found")),
                            "dates": [d for d in _codes(info.get("dates")) if d.isdigit()],
                            "closed": [d for d in _codes(info.get("closed")) if d.isdigit()]}
    return {**rec, "parts": parts, "events": events,
            "venues": {str(k): [str(v[0]), str(v[1])] for k, v in (venues if isinstance(venues, dict) else {}).items()
                       if isinstance(v, list) and len(v) >= 2},
            "shows": [r if len(r) == 9 or isinstance(r[9], str) and parse_iso(r[9]) else r[:9]
                      for r in (rec.get("shows") if isinstance(rec.get("shows"), list) else [])
                      if isinstance(r, list) and len(r) >= 9 and all(isinstance(x, (str, int)) for x in r[:9])
                      and str(r[1]).isdigit()]}


# ── reading an older record ────────────────────────────────────────────────
def adopt(rec: Any, movie: MovieRef, entry: dict[str, Any] | None, at: datetime) -> dict[str, Any]:
    """This film's record, ready to plan from. One that already has parts is
    returned as it is. One written before them (whole-film reads) keeps every
    show and its own read time: a row is matched to its event by the format
    label the event had; when two events share a label the row is kept until
    both have been read again. A date the old read missed stays missing, and
    so does one past the few it asked for: a late show can carry it into the
    next day, which it did not read."""
    if isinstance(rec, dict) and isinstance(rec.get("parts"), dict) and isinstance(rec.get("events"), dict):
        return {**blank(movie), **_sound(rec), "region": movie.region_slug}
    out = blank(movie)
    read_at = parse_iso(rec.get("read_at")) if isinstance(rec, dict) else None
    if read_at is None:
        if entry and entry.get("resolved_at"):
            # The catalogue knows theatres for this film but its shows are
            # not here: they are kept in the catalogue until read again.
            out["inherit"] = True
        return out
    from platforms.bookmyshow import clean_format

    events = events_of(movie)
    by_label: dict[str, list[str]] = {}
    for code, label in events:
        by_label.setdefault(clean_format(label), []).append(code)
    anyone = EITHER.join(code for code, _ in events)
    venues = rec.get("venues")
    seen: set[tuple] = set()
    out["venues"] = {str(k): [str(v[0]), str(v[1])] for k, v in (venues if isinstance(venues, dict) else {}).items()
                     if isinstance(v, list) and len(v) >= 2}
    dates: set[str] = set()
    for row in rec.get("shows") or []:
        if (not isinstance(row, list) or len(row) < 8 or not str(row[1]).isdigit()
                or not all(isinstance(x, (str, int)) for x in row[:8])):
            continue
        once = (*_identity(row), str(row[5]))
        if once in seen:
            continue                      # a whole-film read could list one show twice
        seen.add(once)
        owners = by_label.get(clean_format(str(row[5] or "")))
        out["shows"].append([*row[:8], EITHER.join(owners) if owners else anyone])
        dates.add(str(row[1]))
    missed = rec.get("missing_dates")
    missed = {str(d) for d in missed} if isinstance(missed, list) else set()
    stamp = to_iso(read_at)
    listed = [str(d) for d in (entry or {}).get("bookable_dates") or [] if str(d).isdigit()]
    strip = sorted(set(listed) | (dates - missed))
    asked = [d for d in sorted(set(listed)) if d >= _day(read_at)][:WINDOW_DATES]
    covered = [d for d in sorted(dates - missed) if not asked or d <= asked[-1]]
    for code, label in events:
        if "" in missed:
            continue                      # which event or date was missed is not known: read them again
        if (entry or {}).get("detail_stale") and label and not any(
                clean_format(str(r[5] or "")) == clean_format(label) for r in out["shows"]):
            continue                      # the listing changed since: this event may be the new one
        out["events"][code] = {"at": stamp, "dates": strip, "closed": []}
        for date in covered:
            out["parts"][f"{code}{SEP}{date}"] = {"read_at": stamp}
        if not strip:
            out["parts"][f"{code}{SEP}"] = {"read_at": stamp}
    for row in out["shows"]:
        if any(f"{owner}{SEP}{row[1]}" not in out["parts"] for owner in str(row[8]).split(EITHER)):
            row.append(stamp)             # its own date is not covered: it was seen then
    idle = sorted(set(out["venues"]) - {str(r[0]) for r in out["shows"]})
    first = next(iter(out["parts"].values()), None)
    if idle and first is not None:
        first["idle"] = idle              # theatres named with no show on the dates read
    out["read_at"] = stamp
    return out


def tidy(rec: dict[str, Any], movie: MovieRef, at: datetime) -> list[str]:
    """Drop what is over: dates past, and events the listing has left out for
    :data:`GONE_AFTER`. Returns the events removed, for the log."""
    today = _day(at)
    known = {code for code, _ in events_of(movie)}
    removed = []
    for code in list(rec["events"]):
        info = rec["events"][code]
        if code in known:
            info.pop("gone_at", None)
            continue
        gone = parse_iso(info.get("gone_at"))
        if gone is None:
            info["gone_at"] = to_iso(at)
        elif at - gone >= GONE_AFTER:
            removed.append(code)
            del rec["events"][code]
            _disown(rec, code, None)
    for info in rec["events"].values():
        info["dates"] = [d for d in info.get("dates") or [] if d >= today]
        info["closed"] = [d for d in info.get("closed") or [] if d >= today]
    rec["shows"] = [r for r in _rows(rec) if str(r[1]) >= today]
    rec["parts"] = {k: v for k, v in rec["parts"].items()
                    if isinstance(v, dict) and k.partition(SEP)[0] in known | set(rec["events"])
                    and (not k.partition(SEP)[2] or k.partition(SEP)[2] >= today)}
    _settle(rec)
    return removed


def _disown(rec: dict[str, Any], event: str, date: str | None) -> None:
    """Remove an event's rows (on one date, or all). A row an older record
    could not place goes only once no other event may own it."""
    kept = []
    for row in _rows(rec):
        owners = str(row[8]).split(EITHER)
        if event in owners and (date is None or row[1] == date):
            owners.remove(event)
            if not owners:
                continue
            row = [*row[:8], EITHER.join(owners), *row[9:]]
        kept.append(row)
    rec["shows"] = kept


def _settle(rec: dict[str, Any]) -> None:
    """The film-level fields older readers use, and only the venues in use."""
    rec["shows"].sort(key=lambda r: (str(r[1]), str(r[0]), str(r[2]), str(r[8]), str(r[6])))
    used = {r[0] for r in rec["shows"]} | {v for p in rec["parts"].values() for v in p.get("idle") or ()}
    rec["venues"] = {code: rec["venues"][code] for code in sorted(used) if code in rec["venues"]}
    times = [t for t in (parse_iso(p.get("read_at")) for p in rec["parts"].values()) if t]
    rec["read_at"] = to_iso(min(times)) if times else None


# ── what is wanted ─────────────────────────────────────────────────────────
def window(rec: dict[str, Any], movie: MovieRef, at: datetime) -> list[str]:
    """The film's first :data:`WINDOW_DATES` dates on sale, any event's."""
    today = _day(at)
    known = {code for code, _ in events_of(movie)}
    return sorted({d for code, info in rec["events"].items() if code in known
                   for d in info.get("dates") or () if d >= today})[:WINDOW_DATES]


def parts_of(rec: dict[str, Any], movie: MovieRef, at: datetime) -> list[tuple[str, str]]:
    """Every (event, date) the catalogue covers for this film: each event on
    the window's dates it sells — or its own first date when it opens after
    the window. ``date`` "": the event's dates are not known, or it has none."""
    today, dates = _day(at), window(rec, movie, at)
    stored: dict[str, set[str]] = {}
    for row in _rows(rec):
        for owner in str(row[8]).split(EITHER):
            stored.setdefault(owner, set()).add(str(row[1]))
    out = []
    for code, _ in events_of(movie):
        own = [d for d in (rec["events"].get(code) or {}).get("dates") or () if d >= today]
        # A date with stored shows that the event's own list stopped naming
        # (or a list that is now empty) is asked for once more, and the
        # answer settles it.
        unnamed = {d for d in stored.get(code, ()) if code in rec["events"] and d >= today and d not in own}
        out += [(code, d) for d in sorted({*(d for d in own if d in dates), *unnamed}) or own[:1] or [""]]
    return out


def _over_for_today(rec: dict[str, Any], event: str, at: datetime) -> bool:
    """Has every show stored for this event today already started?"""
    today, now = _day(at), at.strftime("%H%M")
    times = [str(r[2]) for r in _rows(rec) if r[1] == today and event in str(r[8]).split(EITHER)]
    return bool(times) and all(t.isdigit() and len(t) == 4 and t < now for t in times)


def _done_for_today(rec: dict[str, Any], event: str, date: str, at: datetime, within: timedelta) -> bool:
    """Is there nothing left to learn from today's date? Its shows are over,
    and the event's own list of dates is not older than ``within``: that list
    comes with every answer, and may name a date nobody has read yet."""
    listed = parse_iso((rec["events"].get(event) or {}).get("at"))
    return (date == _day(at) and _over_for_today(rec, event, at)
            and listed is not None and at - listed <= within)


def _wait(info: dict[str, Any]) -> timedelta:
    """How long a part whose own read failed waits before it is asked again."""
    return min(RETRY_MAX, RETRY_BASE * 2 ** max(0, min(int(info.get("fails") or 1), 6) - 1))


def due(rec: dict[str, Any], movie: MovieRef, at: datetime) -> list[Part]:
    """The parts of this film worth a request now, the most urgent first.
    Notes when each unread part was first wanted (``since``)."""
    dates = window(rec, movie, at) or [""]
    near = dates[0]
    upcoming = dates[1] if near == _day(at) and len(dates) > 1 else None
    midnight = (at + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    tomorrow = _day(at + timedelta(days=1))
    never = not rec["events"]
    out = []
    for index, (event, date) in enumerate(parts_of(rec, movie, at)):
        key = f"{event}{SEP}{date}"
        info = rec["parts"].get(key) or {}
        read_at = parse_iso(info.get("read_at"))
        if read_at is not None:
            idle = not date
            if _done_for_today(rec, event, date, at, TARGET):
                continue
            again, by = (IDLE if idle and event != movie.event_code else
                         NEAR if idle or (date == near and date <= tomorrow) else LATER)
            if at - read_at < again:
                continue
            deadline = read_at + by
            tier = (REST if date not in ("", near) or idle and event != movie.event_code
                    else NEEDED if at - read_at > EXPIRES else DUE)
        else:
            since = parse_iso(info.get("since"))
            if since is None:
                since = at
                rec["parts"][key] = {**info, "since": to_iso(at)}
            own_event_first = never and index == 0
            deadline = since + (UNREAD_FILM if own_event_first else
                                UNREAD_NEAR if date in ("", near) else UNREAD_LATER)
            tier = NEW_FILM if own_event_first else NEEDED if date in ("", near) else DUE
        failed = parse_iso(info.get("failed_at"))
        if failed is not None:
            wait = _wait(info)
            if at < failed + wait:
                continue
            deadline = max(deadline, failed + wait)
        if date == upcoming and (read_at is None or midnight - read_at > EXPIRES):
            tier = NEXT
        out.append(Part(movie.id, event, date, deadline, tier))
    for event, _ in events_of(movie):
        out = _ask_the_event(rec, movie, event, out, at)
    return sorted(out, key=lambda p: (p.tier, p.deadline))


def _ask_the_event(rec: dict[str, Any], movie: MovieRef, event: str, parts: list[Part], at: datetime) -> list[Part]:
    """After a 404 for one of an event's dates (:func:`not_found`), its own
    page is asked for before any other of its dates: only that can say whether
    the event is gone. While that request waits after a failure, the dates go
    on as usual."""
    asked = parse_iso((rec["events"].get(event) or {}).get("not_found"))
    mine = [p for p in parts if p.event == event]
    if asked is None or any(not p.date for p in mine):
        return parts
    info = rec["parts"].get(f"{event}{SEP}") or {}
    failed_at = parse_iso(info.get("failed_at"))
    if failed_at is not None and at < failed_at + _wait(info):
        return parts
    probe = Part(movie.id, event, "", min([asked, *(p.deadline for p in mine)]), min([DUE, *(p.tier for p in mine)]))
    return [p for p in parts if p.event != event] + [probe]


def choose(waiting: list[Part], nth: int) -> Part:
    """The run's ``nth`` request (from 1), of ``waiting`` in queue order."""
    if nth % FURTHER_EVERY == 0:
        further = [p for p in waiting if p.tier in (NEXT, DUE, REST)]
        if further and waiting[0].tier != NEW_FILM:
            return min(further, key=lambda p: p.deadline)
    return waiting[0]


# ── storing an answer ──────────────────────────────────────────────────────
def named(snapshot: Snapshot, label: str) -> Snapshot:
    """A sibling event's answer, named as a whole-film read names it: the
    event's label is each show's event format, and its format too when the
    platform gave the show none. The theatres' formats and price groups are
    rebuilt from the shows so named (a "3D" event's prices are 3D prices)."""
    from platforms.bookmyshow import BookMyShowProvider, clean_format

    if not label:
        return snapshot
    label = clean_format(label)
    shows = [replace(s, event_format=s.event_format or label, format_label=s.format_label or label)
             for s in snapshot.showtimes]
    venues = BookMyShowProvider(session=object())._merge_venue_formats(snapshot.venues, shows)
    return replace(snapshot, showtimes=shows, venues=venues if shows else snapshot.venues)


def row_of(show: Showtime, event: str) -> list:
    return [show.venue_code, show.date_code, show.time_code, show.time_label, show.format_label,
            show.event_format, show.session_id, 1 if show.availability is Availability.SOLD_OUT else 0, event]


#: What an answer says about the date it was asked for (:func:`verdict`).
SHOWS, EMPTY, NOT_ON_SALE, OTHER_DAY, NOTHING = "shows", "empty", "not on sale", "another day", "nothing"


def verdict(snapshot: Snapshot, date: str) -> str:
    """What this answer says about ``date``, from its own shows and dates:

    * SHOWS: it holds shows on that date.
    * NOT_ON_SALE: its list of dates leaves the date out, or names it closed.
    * EMPTY: the date is on its list and it holds no show at all.
    * OTHER_DAY: it holds other days' shows only. The platform fell back to
      another day, which says nothing about this one.
    * NOTHING: no show and no list of dates: not evidence of anything,
      however often it is repeated.

    A list of closed dates alone is a list too: none is on sale yet.
    """
    if any(s.date_code == date for s in snapshot.showtimes):
        return SHOWS
    listed = bool(snapshot.bookable_dates or snapshot.closed_dates)
    if listed and date not in snapshot.bookable_dates:
        return NOT_ON_SALE
    if any(s.date_code for s in snapshot.showtimes):
        return OTHER_DAY
    return EMPTY if listed else NOTHING


def merge(rec: dict[str, Any], event: str, date: str, snapshot: Snapshot,
          at: datetime) -> str | None:
    """Take in one answered request (:func:`named`). Replaces this event's shows on the date
    that was answered; everything else stays. Returns that date ("": nothing
    is on sale), or None when the answer does not settle what was asked
    (:func:`verdict`).

    * Asked for the default date, the answer is for the first date it holds.
    * Asked for a date still on sale and answered with others only, the date
      is not read: what is stored for it stays, as old as it is, and it is
      asked for again later. So is every answer that holds nothing at all.
    * An answer without a list of dates says nothing about other dates: the
      last list stands, as old as it is.
    * Another day's shows are kept, each with the moment it was seen, but
      their day is not marked read — the answer may not be all of it.
    * A date inside the event's own list of dates that the list no longer
      names is off sale: its shows go. One past the list's end is asked for
      once more (:func:`parts_of`): the list may only have been cut short.
    """
    today = _day(at)
    stamp = to_iso(snapshot.fetched_at or at)
    shows = [s for s in snapshot.showtimes if s.date_code and s.date_code >= today]
    strip = sorted({d for d in snapshot.bookable_dates if d >= today})
    days = sorted({s.date_code for s in shows})
    # From all its shows: an answer for yesterday, stored just after midnight,
    # says nothing complete about today.
    first = min((s.date_code for s in snapshot.showtimes if s.date_code), default="")
    answered = date or first or (strip[0] if strip else "")
    has_list = bool(snapshot.bookable_dates or snapshot.closed_dates)
    before = rec["events"].get(event) or {}
    # Theatres named without a show or a date are a first word on a film whose
    # dates are not known. It says nothing about any date.
    first_word = bool(snapshot.venues) and not before.get("dates")
    said = verdict(snapshot, date) if date else SHOWS if has_list or days or first_word else NOTHING
    settled = said not in (OTHER_DAY, NOTHING)
    if has_list:
        dates, closed, listed = strip or days, snapshot.closed_dates, stamp
    else:
        dates = sorted({*days, *(d for d in before.get("dates") or () if d >= today)})
        closed, listed = before.get("closed") or (), before.get("at")
    if not date and not dates:
        answered = ""                                      # nothing from today on: known, not unread
    if settled or dates or before:
        rec["events"][event] = {**({"at": listed} if listed else {}), "dates": dates,
                                "closed": sorted({d for d in closed if d >= today and d not in dates})}
    if date or settled or dates:
        rec["parts"].pop(f"{event}{SEP}", None)
    for old in [k.partition(SEP)[2] for k in rec["parts"] if k.startswith(event + SEP)]:
        if strip and old != answered and strip[0] <= old <= strip[-1] and old not in strip:
            del rec["parts"][f"{event}{SEP}{old}"]
            _disown(rec, event, old)
    if not settled:
        if date or not dates:
            failed(rec, Part("", event, date, at, DUE), at)
            rec["parts"][f"{event}{SEP}{date}"].pop("blank", None)
    elif said == NOT_ON_SALE:
        rec["parts"].pop(f"{event}{SEP}{date}", None)      # not on sale: no part, no shows
        _disown(rec, event, date)
    else:
        carried = {s.venue_code for s in shows if s.date_code == answered}
        idle = sorted({v.code for v in snapshot.venues} - carried - {s.venue_code for s in shows})
        rec["parts"][f"{event}{SEP}{answered}"] = {"read_at": stamp, **({"idle": idle} if idle else {})}
        _disown(rec, event, answered)
    mine: list[list] = []
    seen: set[tuple] = set()
    for show in shows:
        other = not settled or show.date_code != answered
        if other and (rec["parts"].get(f"{event}{SEP}{show.date_code}") or {}).get("read_at"):
            continue                                       # that day has its own answer
        row = row_of(show, event) + ([stamp] if other else [])
        if _identity(row) not in seen:
            seen.add(_identity(row))
            mine.append(row)
    fresh = {_identity(r) for r in mine}
    # Seen again (its time is now this answer's), or an older record's row,
    # not yet placed, that this answer has now placed.
    rec["shows"] = [r for r in _rows(rec) if not (
        _identity(r) in fresh and (EITHER in str(r[8]) or str(r[8]) == event))] + mine
    for v in snapshot.venues:
        rec["venues"][v.code] = [v.name, v.area]
    for s in shows:
        rec["venues"].setdefault(s.venue_code, [s.venue_name, ""])
    _settle(rec)
    return answered if settled else None


def not_found(rec: dict[str, Any], part: Part, at: datetime) -> bool:
    """BookMyShow answered 404 for a sibling event. For one date, however
    often, that is only a failed read of that date: every stored show stays,
    as old as it is, and the event's own page is asked for next
    (:func:`_ask_the_event`). A 404 for that page means the event is gone: at
    once when it holds no shows, else the second time, hours apart, with no
    answer in between. Returns whether it is."""
    info = rec["events"].get(part.event)
    holds = any(part.event in str(r[8]).split(EITHER) for r in _rows(rec))
    if not part.date and (not holds or (rec["parts"].get(part.key) or {}).get("blank")):
        merge_gone(rec, part.event, at)
        return True
    if info is None:
        info = rec["events"][part.event] = {"dates": [], "closed": []}
    info["not_found"] = to_iso(at)
    failed(rec, part, at)
    if not part.date:
        rec["parts"][part.key]["blank"] = to_iso(at)
    return False


def merge_gone(rec: dict[str, Any], event: str, at: datetime) -> None:
    """The sibling event is gone: it holds no shows."""
    _disown(rec, event, None)
    for key in [k for k in rec["parts"] if k.startswith(event + SEP)]:
        del rec["parts"][key]
    rec["events"][event] = {"at": to_iso(at), "dates": [], "closed": []}
    rec["parts"][f"{event}{SEP}"] = {"read_at": to_iso(at)}
    _settle(rec)


def failed(rec: dict[str, Any], part: Part, at: datetime) -> None:
    """Record that this part's own read failed. What is stored stays."""
    info = rec["parts"].setdefault(part.key, {"since": to_iso(at)})
    info["failed_at"], info["fails"] = to_iso(at), int(info.get("fails") or 0) + 1


# ── what the record says ───────────────────────────────────────────────────
def coverage(rec: dict[str, Any], movie: MovieRef, at: datetime) -> dict[str, int | bool]:
    """How much of what the catalogue covers for this film is known and
    fresh, computed from the parts' own times at ``at``. ``recent``: read
    within :data:`TARGET`, the goal; ``expired``: too old to be shown."""
    parts = parts_of(rec, movie, at)
    near = (window(rec, movie, at) or [""])[0]
    unread = expired = near_bad = recent = 0
    for event, date in parts:
        read_at = parse_iso((rec["parts"].get(f"{event}{SEP}{date}") or {}).get("read_at"))
        done = _done_for_today(rec, event, date, at, EXPIRES)
        bad = read_at is None or at - read_at > EXPIRES and not done
        recent += read_at is not None and at - read_at <= TARGET
        unread += read_at is None
        expired += read_at is not None and bad
        near_bad += bad and date in ("", near)
    return {"parts": len(parts), "unread": unread, "expired": expired, "recent": recent,
            "never": not rec["events"], "overdue": bool(near_bad)}


def catalogue_entry(entry: dict[str, Any], rec: dict[str, Any], movie: MovieRef, at: datetime,
                    fresh: Iterable[Venue] = ()) -> dict[str, Any]:
    """The film's row of ``data/catalogue.json``, from its record. ``fresh``:
    the theatres of the answers just read, whose prices replace the stored
    ones; a theatre's other seat categories stay while it lists the film."""
    out = dict(entry)
    failures = [t for t in (parse_iso(p.get("failed_at")) for p in rec["parts"].values()) if t]
    out.pop("detail_failed_at", None)
    parts = parts_of(rec, movie, at)
    holes = {date for event, date in parts
             if not (rec["parts"].get(f"{event}{SEP}{date}") or {}).get("read_at")}
    # For the previous release, which knows only a film's missing dates.
    rec.pop("missing_dates", None)
    if holes:
        rec["missing_dates"] = sorted(holes)
    if failures:
        out["detail_failed_at"] = to_iso(max(failures))
    if not rec["events"]:
        return out
    before = {v.get("code"): v for v in entry.get("venues") or [] if isinstance(v, dict)}
    new: dict[str, Venue] = {}
    for v in fresh:
        seen = new.get(v.code)
        new[v.code] = v if seen is None else replace(
            seen, categories=merge_categories(seen.categories, v.categories),
            screen_categories=_screens(seen.screen_categories, v.screen_categories))
    formats: dict[str, list[str]] = {code: [] for code in rec["venues"]}
    listings: dict[str, dict[str, list[str]]] = {}
    for row in _rows(rec):
        names = dedupe(f for f in (row[4], row[5]) if f)
        formats.setdefault(row[0], []).extend(names)
        day = listings.setdefault(str(row[1]), {}).setdefault(row[0], [])
        day.extend(f for f in names if f not in day)
    near = (window(rec, movie, at) or [""])[0]
    if not holes:
        rec.pop("inherit", None)
    if rec.get("inherit"):
        # Dates read before this record existed, until every part has been
        # read again.
        for day, theatres in (entry.get("listings") or {}).items():
            if day >= _day(at) and isinstance(theatres, dict):
                for code, names in theatres.items():
                    known = listings.setdefault(day, {}).setdefault(code, [])
                    known.extend(n for n in names if n not in known)
    if rec.get("inherit") or holes & {"", near}:
        # The theatres last known to show the film stay listed until its
        # nearest date has been read in full: a wait is not a removal.
        for code, v in before.items():
            formats.setdefault(code, []).extend(v.get("formats") or [])
    venues = []
    for code, names in formats.items():
        name, area = (rec["venues"].get(code) or
                      [(before.get(code) or {}).get("name", code), (before.get(code) or {}).get("area", "")])[:2]
        venues.append({"code": code, "name": name, "area": area, "formats": sorted(dedupe(names)),
                       **_categories(before.get(code), new.get(code))})
    out["venues"] = sorted(venues, key=lambda v: str(v["name"]).lower())
    out["listings"] = {d: listings[d] for d in sorted(listings)}
    known = [rec["events"][c] for c, _ in events_of(movie) if c in rec["events"]]
    out["bookable_dates"] = sorted({d for info in known for d in info.get("dates") or ()})
    out["closed_dates"] = sorted({d for info in known for d in info.get("closed") or ()}
                                 - set(out["bookable_dates"]))
    out["showtime_count"] = len(rec["shows"])
    out["resolved_at"] = rec["read_at"] or entry.get("resolved_at")
    out.pop("detail_stale", None)
    # Incomplete: an event nothing is known about, the nearest date, or a date
    # shown with some of its events unread. A further date not read at all is only pending.
    shown = set(out["listings"])
    partly = bool(holes & {"", near, *shown})
    for name, value in (("detail_incomplete", partly), ("pending_dates", sorted(holes - {""} - shown))):
        if value:
            out[name] = value
        else:
            out.pop(name, None)
    return out


def _screens(*groups) -> tuple:
    out: dict[str, list] = {}
    for group in groups:
        for key, cats in group:
            out.setdefault(key, []).append(cats)
    return tuple((k, merge_categories(*v)) for k, v in sorted(out.items()))


def _categories(before: dict[str, Any] | None, new: Venue | None) -> dict[str, Any]:
    """A theatre's seat categories: this read's first (its price stands), then
    the stored ones it did not name."""
    old = before or {}
    stored = [c for c in old.get("categories") or [] if isinstance(c, (dict, str))]
    screens = old.get("screen_categories") if isinstance(old.get("screen_categories"), dict) else {}
    if new is None:
        return {"categories": stored, "screen_categories": dict(screens)}

    def join(fresh: list[dict], kept: Any) -> list:
        ids = {_category_id(c) for c in fresh}
        return fresh + [c for c in kept if isinstance(c, dict) and _category_id(c) not in ids]

    named = {k: [c.to_dict() for c in cats] for k, cats in new.screen_categories}
    return {
        "categories": join([c.to_dict() for c in new.categories], stored),
        "screen_categories": {k: join(named.get(k, []), screens.get(k) or [])
                              for k in sorted({*screens, *named})},
    }


def _category_id(c: dict[str, Any]) -> tuple[str, str]:
    return str(c.get("area_code") or c.get("code") or ""), str(c.get("name") or "")


__all__ = [
    "EXPIRES", "FILM_GONE_AFTER", "GONE_AFTER", "Part", "WINDOW_DATES", "adopt", "blank", "catalogue_entry", "choose",
    "coverage", "due", "events_of", "failed", "merge", "merge_gone", "named", "parts_of", "request_for", "row_of",
    "tidy", "window",
]
