"""Which of a film's events a check reads.

BookMyShow sells one film as several events (its own, 3D, "Dolby Cinema 3D",
"HDR By Barco"…), and one request answers for one event on one date. Reading
all of them at every check is simple, and it is what this project did while
it worked best; with two or three films or dates it sends too much at once.

So a check reads the events that hold what the monitors wait for
(:func:`home`) every time: those that listed the watched screen at the
watched theatre, those BookMyShow names after the screen, or else the film's
own event. It adds the other events, the longest unread first, as often as
the request limits leave room for (:func:`refresh_every`, ``monitor.allowance``). This holds for any film, theatre and format; no
event code is named here.

An event nobody has read for :data:`RELIED_ON` counts as unread, and while
one is, a check may report tickets but never "not available"
(:func:`learn`).
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import lru_cache
from types import MappingProxyType
from typing import Callable, Iterable, Mapping, Sequence

from monitor.allowance import CAP, HORIZON, KEPT_FOR_SYNC, LIMITS
from monitor.discovery import DISCOVERY_TTL, EXPEDITED_TTL, is_fast, needs_discovery
from monitor.models import ANY_FORMAT, Monitor, MovieRef, ReadFailure, Snapshot, TheatreTarget
from monitor.sharing import SharedFetch, fetch_identity, group_for_fetch

#: Events that hold nothing watched are read again no sooner than this.
REFRESH = timedelta(minutes=10)
#: How long "this event was read and held no such show" is relied on.
RELIED_ON = timedelta(hours=1)
#: ...and at most, when the running watches need more than there is room for.
#: With five films an hour took every request: the catalogue went blank, or
#: checks could not be completed (:func:`pace`). The pages say how long it is.
RELIED_ON_AT_MOST = timedelta(minutes=90)
#: The reads of all films' other events are spread over the time they count
#: for, less this (:func:`due_again`). All are read at once in the beginning;
#: they would run out at once too, and each would wait for its turn.
MARGIN = timedelta(minutes=10)
#: Requests of every 30 minutes the catalogue is to have even then.
CATALOGUE_SHARE = 2
#: Under load a watch faster than this gives way, down to this and no further
#: (:func:`spacing`). Nobody's interval of five minutes or more ever does.
FAST = timedelta(minutes=5)
#: Why an event this check left out counts as unread (``ReadFailure.message``).
UNREAD = "not read yet"

Resolve = Callable[[MovieRef], MovieRef]
#: (event, date) -> answered already
Have = Callable[[str, str], bool]


def film_key(group: SharedFetch) -> str:
    """The film and dates a group reads, whichever of its events it asks."""
    key = (group.whole or group).key
    return f"{key.region_slug}:{key.event_code}:{','.join(key.date_codes)}"


@lru_cache(maxsize=1024)
def _labels(movie: MovieRef) -> Mapping[str, str]:
    """Every event of the film with BookMyShow's name for it; its own has none.
    Asked thousands of times for one estimate: kept, and never changed."""
    names = dict(movie.variants)
    return MappingProxyType({movie.event_code: "", **{code: names.get(code, "") for code in movie.variant_codes}})


def _targets(group: SharedFetch) -> list[TheatreTarget]:
    return [t for m in group.monitors for t in m.targets]


def _held(record: Mapping, targets: Iterable[TheatreTarget]) -> set[str]:
    """The events that listed a watched screen at its theatre."""
    wanted = list(targets)
    return {code for code, shows in record.get("held", {}).items()
            if any((venue == t.venue_code or name.strip().lower() == t.venue_name.strip().lower())
                   and t.matches_format(label) for venue, name, label in shows for t in wanted)}


def _by_event(shows: Mapping[str, list]) -> dict[str, list]:
    """``{"event|date": shows}`` by event alone."""
    out: dict[str, list] = {}
    for key, listed in shows.items():
        out.setdefault(key.partition("|")[0], []).extend(listed)
    return out


def home(group: SharedFetch, record: Mapping) -> list[str]:
    """The events every check of this group reads: those that listed a watched
    screen, and those named after one; else the film's own. When more is
    watched than there is room for (``tight``, from :func:`learn`), one that is
    only named is left to the others once the screen was listed elsewhere, and
    while tickets are on sale in one, so are those where the screen is sold out
    or not open yet. (Read every time they doubled what that watch cost for as
    long as it ran, and with five films no check of any was whole again.)"""
    labels = _labels(group.movie)
    alive = [c for c in labels if c not in record.get("gone", ())]
    wanted: set[str] = set()
    for t in _targets(group):
        held = _held(record, [t]).intersection(alive)
        named = {c for c in alive if labels[c] and t.fmt.strip() and t.fmt != ANY_FORMAT and t.matches_format(labels[c])}
        if record.get("tight") and held:
            wanted |= _held({"held": _by_event(record.get("open", {}))}, [t]).intersection(alive) or held
        else:
            wanted |= held | named
    return [c for c in alive if c in wanted] or alive[:1] or list(labels)[:1]


def _days(group: SharedFetch) -> tuple[str, ...]:
    return group.key.date_codes or ("",)


def _read_at(record: Mapping, code: str, day: str) -> str:
    """When this event was last read for this date ("": never). Records from
    before dates were kept apart have one time for them all."""
    return record["parts"].get(f"{code}|{day}", "") if "parts" in record else record.get("read", {}).get(code, "")


def _known(group: SharedFetch, record: Mapping, at: datetime, age: timedelta) -> set[tuple[str, str]]:
    """The ``(event, date)`` read less than ``age`` ago."""
    since = (at - age).isoformat()
    return {(c, d) for c in _labels(group.movie) for d in _days(group)
            if (when := _read_at(record, c, d)) and (when > since if when[-6:] == since[-6:] else
                                                     at - datetime.fromisoformat(when) < age)}


def _shut(group: SharedFetch, record: Mapping, code: str) -> list[str]:
    """The dates watched that this event's own list left out when last read."""
    shut = record.get("shut", ())
    return [d for d in _days(group) if f"{code}|{d}" in shut]


def _asks(group: SharedFetch, record: Mapping, code: str) -> list[str]:
    """The dates this event has to be asked for: those on sale, or that may
    be; when none is, one, for the list of dates that comes with it."""
    shut = _shut(group, record, code)
    return [d for d in _days(group) if d not in shut] or shut[:1]


def _others(group: SharedFetch, record: Mapping) -> list[tuple[str, str]]:
    """The ``(event, date)`` to ask that are not in :func:`home` and not gone."""
    out = {*home(group, record), *record.get("gone", ())}
    return [(c, d) for c in _labels(group.movie) if c not in out for d in _asks(group, record, c)]


def choose(group: SharedFetch, seen: Mapping[str, Mapping] | None, at: datetime, *,
           extra: Callable[[int], int] = lambda _kept: CAP, refresh: timedelta = REFRESH,
           waiting: Sequence[tuple[str, int]] = (), everything: bool = False, have: Have = lambda _e, _d: False,
           relied: timedelta = RELIED_ON, again: Iterable[tuple[str, str, str]] = (),
           free_now: Callable[[], int] = lambda: 0) -> SharedFetch:
    """The group with what this check reads: its :func:`home` events on all
    its dates, and of the others as many as there is room for, one event on
    one date at a time. ``extra(kept)``: requests that may be sent now beyond
    the home events, leaving ``kept`` to the catalogue; what was not read at
    all comes before that. ``refresh``: :func:`refresh_every`. ``waiting``:
    other films' (:func:`others_waiting`); those unread for longer keep their
    room. ``everything``: a check somebody asked for reads the whole film, as
    far as it fits. ``have``: is this event on this date answered already in
    this tick, for another watch? Then it costs nothing, and is always taken.
    ``again``: :func:`due_again`. ``free_now``: requests that may be sent at
    this moment beyond the home events, whatever comes later. One of them goes
    to a version nobody has read yet, or not for longer than a read counts:
    with no room to spare one that BookMyShow had just opened waited longest,
    and a known one could go unread for three hours."""
    if group.movie.platform != "bookmyshow" or group.whole is not None or (seen is None and everything):
        return group
    record = (seen or {}).get(film_key(group), {})
    labels, always = _labels(group.movie), home(group, record)
    others = sorted(_others(group, record), key=lambda part: _read_at(record, *part))
    free = {part for part in others if have(*part)}

    def of(parts: Iterable[tuple[str, str]], *but: Iterable) -> list[tuple[str, str]]:
        parts, out = set(parts), free.union(*but)
        return [part for part in others if part in parts and part not in out]
    # Whose turn it is comes no earlier than it must. While there is room it
    # may still let the sync go first; under load nothing would be left later.
    turn = {(code, day) for region, code, day in again if region == group.key.region_slug}
    loaded = relied > RELIED_ON
    unread = of(set(others) - _known(group, record, at, relied if loaded else relied - MARGIN / 2) | (turn if loaded else set()))
    soon = of(turn, unread)
    stale = of(others, unread, soon, set() if everything else _known(group, record, at, refresh))
    most = CAP - sum(not have(c, d) for c in always for d in _asks(group, record, c))

    def fitting(parts: list[tuple[str, str]], room: int, taken: int) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        for part in parts:
            before = sum(n for when, n in waiting if when < _read_at(record, *part))
            taken += 1
            if taken > most or before + taken > room:
                break
            out.append(part)
        return out

    chosen = fitting(unread, extra(0), 0) if unread else []
    # Never read, or overdue by a tenth: ``unread`` begins with the oldest.
    late = (at - 1.1 * relied).isoformat()
    if unread and not chosen and record.get("parts") and most > 0 and _read_at(record, *unread[0]) < late and free_now() > 0:
        chosen = unread[:1]
    # Those that can wait leave the sync its turn (``allowance.extra``).
    chosen += fitting(soon, extra(1), len(chosen)) if soon else []
    chosen += fitting(stale, extra(KEPT_FOR_SYNC), len(chosen)) if stale else []
    parts = {*((c, d) for c in always for d in _days(group)), *free, *chosen}
    asked = {c for c, _ in parts}
    last = frozenset((c, d) for c in asked for d in _shut(group, record, c))
    parts |= last                                      # they come with the others
    if len(parts) == group.key.request_count:
        film = replace(group.movie, variants=tuple(sorted(group.movie.variants, key=lambda v: v[0] not in always)))
        return group if not last and film == group.movie else replace(group, movie=film, last=last)
    lead, *rest = [c for c in labels if c in asked]
    rest.sort(key=lambda c: c not in always)           # what the watch needs before what it may
    small = replace(group.movie, event_code=lead, variants=tuple((c, labels[c]) for c in rest))
    return replace(group, movie=small, key=fetch_identity(small, group.date_codes), narrowed=True, whole=group,
                   skip=frozenset((c, d) for c in asked for d in _days(group) if (c, d) not in parts), last=last)


def due_again(running: Iterable[Monitor], seen: Mapping[str, Mapping] | None, at: datetime, relied: timedelta, *,
              resolve: Resolve | None = None) -> list[tuple[str, str, str]]:
    """``(region, event, date)`` of the other events, of all running films,
    whose turn to be read again it is: as many of the oldest as must be read
    now for none to run out later, when they are read one by one at an even
    pace. Reading them earlier only costs requests."""
    last: dict[tuple[str, str, str], datetime] = {}
    for group in group_for_fetch([m for m in running if m.movie.platform == "bookmyshow"], resolve=resolve):
        record = (seen or {}).get(film_key(group), {})
        for code, day in _others(group, record):
            if when := _read_at(record, code, day):
                part = (group.key.region_slug, code, day)
                last[part] = min(last.get(part, at), datetime.fromisoformat(when))
    queue = sorted(last, key=lambda part: (last[part], part))
    if not queue:
        return []
    each = (relied - MARGIN) / len(queue)
    late = max((each * (i + 1) - (last[part] + relied - MARGIN / 2 - at)) / each for i, part in enumerate(queue))
    return queue[:max(0, math.ceil(late))]


@dataclass(frozen=True)
class Slower:
    """How watches give way when more is watched than there is room for."""

    #: No two checks of a watch are closer than this…
    least: timedelta = timedelta(0)
    #: …and every interval is this many times as long, everybody's the same.
    times: float = 1.0

    def step(self, minutes: float) -> timedelta:
        return max(timedelta(minutes=max(1, minutes)) * self.times, self.least)

    def __bool__(self) -> bool:
        return self.least > timedelta(0) or self.times > 1


#: The most every interval is stretched (:func:`spacing`).
STRETCHED_AT_MOST = 4.0


def spacing(running: Iterable[Monitor], at: datetime, *, resolve: Resolve | None = None,
            seen: Mapping[str, Mapping] | None = None) -> Slower:
    """Who gives way, and how much. Nobody while everything fits.

    When it does not, first the watches faster than :data:`FAST`, down to that:
    one at two minutes takes 15 of every 36 requests. When their checks still
    leave no room to read the films' other versions while a read counts, all
    watches do, by the same factor. They waited for room in any case; but every
    request went to the versions known already, no answer was ever whole, and
    more than half of all tickets under another version were never seen.
    Intervals stay as set, and the pages say what each watch gets."""
    running = [replace(m, monitor_until=at + 2 * HORIZON) for m in running if m.movie.platform == "bookmyshow"]
    if not running:
        return Slower()
    groups = [g for g in group_for_fetch(running, resolve=resolve) if least(g, seen) <= CAP]
    fits = dict(LIMITS)[HORIZON] - _rest(groups, seen) * (HORIZON / (RELIED_ON_AT_MOST - MARGIN)) - 1
    room = fits - CATALOGUE_SHARE
    parts = _parts_of(groups, seen)

    def sent(slower: Slower) -> float:
        # Over two hours: a longer interval need not divide the half hour.
        return _per_horizon(parts, slower)
    fast = [m for m in running if timedelta(minutes=m.interval_minutes) < FAST]
    slower = Slower()
    if fast:
        step = min(timedelta(minutes=m.interval_minutes) for m in fast)
        while sent(slower) > room and slower.least < FAST:
            slower = Slower(min(FAST, max(slower.least, step) + timedelta(seconds=30)))
    # By a little, and for as long as some tickets are on sale: not worth it.
    if sent(slower) > 1.1 * fits:
        while sent(slower) > fits - CATALOGUE_SHARE / 2 and slower.times < STRETCHED_AT_MOST:
            slower = Slower(slower.least, round(slower.times + 0.05, 2))
    return slower


def turns(due: Sequence[Monitor], running: Sequence[Monitor], state: Mapping, at: datetime, slower: Slower, *,
          tolerance: timedelta = timedelta(seconds=30)) -> list[Monitor]:
    """Of the watches due by their own interval, those to check now.

    Under :func:`spacing` each waits its longer step, and when all are
    stretched the films take turns at an even pace: checked all at one moment
    they used up ten minutes' requests at once, with nothing left for their
    other versions, and then nothing was sent for minutes. The watches of one
    film stay together, for they share their answers."""
    def last(m: Monitor) -> datetime | None:
        when = getattr(state.get(m.id), "last_check_at", None)
        return when if when is not None and when <= at else None
    others = [m for m in due if m.movie.platform != "bookmyshow"]
    mine = [m for m in due if m.movie.platform == "bookmyshow"]
    if not slower or not mine:
        return list(due)
    ready = [m for m in mine if last(m) is None or at - last(m) >= slower.step(m.interval_minutes) - (
        tolerance if slower.step(m.interval_minutes) > timedelta(minutes=m.interval_minutes) else timedelta(0))]
    if slower.times > 1 and ready:
        def film(m: Monitor) -> tuple[str, str]:
            return m.movie.region_slug, m.movie.event_code
        watched = [m for m in running if m.movie.platform == "bookmyshow"]
        films = {film(m) for m in watched}
        first = min(ready, key=lambda m: (last(m) or at - 9 * HORIZON) + slower.step(m.interval_minutes))
        before = [last(m) for m in watched if film(m) != film(first) and last(m) is not None]
        gap = min(slower.step(m.interval_minutes) for m in watched) / len(films) * 0.9
        if last(first) is not None and before and at - max(before) < gap:
            ready = []
        ready = [m for m in ready if film(m) == film(first)]
    keep = {m.id for m in [*others, *ready]}
    return [m for m in due if m.id in keep]


def _parts_of(groups: Iterable[SharedFetch], seen: Mapping[str, Mapping] | None) -> dict[tuple[str, str, str], int]:
    """What the checks read, each with the shortest interval it is read at."""
    fastest: dict[tuple[str, str, str], int] = {}
    for g in groups:
        minutes = min(m.interval_minutes for m in g.monitors)
        for part in _home_parts(g, seen):
            key = (g.key.region_slug, *part)
            fastest[key] = min(minutes, fastest.get(key, minutes))
    return fastest


def _per_horizon(parts: Mapping[tuple[str, str, str], int], slower: Slower) -> float:
    """Requests the checks take in :data:`allowance.HORIZON`, evenly spread:
    of what several watches read, at the pace of the fastest."""
    return sum(n * (HORIZON / slower.step(minutes)) for minutes, n in Counter(parts.values()).items())


def beside(running: Iterable[Monitor], at: datetime, *, resolve: Resolve | None = None,
           seen: Mapping[str, Mapping] | None = None) -> dict[str, int]:
    """For each owner, about how many requests an hour the checks of everybody
    else's watches add to their own: a number, and nothing of whose or what.
    The app sees one account only; without this it would promise room that
    others take. Rounded up to the next six."""
    running = [replace(m, monitor_until=at + 2 * HORIZON) for m in running if m.movie.platform == "bookmyshow"]
    owners = {m.owner_uid for m in running}
    if len(owners) < 2:
        return dict.fromkeys(owners, 0)

    def takes(watches: list[Monitor]) -> float:
        groups = [g for g in group_for_fetch(watches, resolve=resolve) if least(g, seen) <= CAP]
        each_hour = timedelta(hours=1) / HORIZON
        return each_hour * (_per_horizon(_parts_of(groups, seen), Slower()) + _rest(groups, seen) * (HORIZON / RELIED_ON))
    everybody = takes(running)
    return {uid: 6 * math.ceil(max(0.0, everybody - takes([m for m in running if m.owner_uid == uid])) / 6)
            for uid in owners}


def _rest(groups: Iterable[SharedFetch], seen: Mapping[str, Mapping] | None = None) -> int:
    """How many requests reading all other events of these films once takes."""
    groups = list(groups)
    every = {(g.key.region_slug, *part) for g in groups for part in _others(g, (seen or {}).get(film_key(g), {}))}
    return len(every - {(g.key.region_slug, *part) for g in groups for part in _home_parts(g, seen)})


def others_waiting(group: SharedFetch, running: Iterable[Monitor], seen: Mapping[str, Mapping] | None, at: datetime, *,
                   refresh: timedelta = REFRESH, resolve: Resolve | None = None) -> list[tuple[str, int]]:
    """``(last read, requests)`` of every other running film's events, date by
    date, that are not in :func:`home` and are to be read again."""
    out = []
    for other in group_for_fetch([m for m in running if m.movie.platform == "bookmyshow"], resolve=resolve):
        if film_key(other) == film_key(group):
            continue
        record = (seen or {}).get(film_key(other), {})
        done = _known(other, record, at, refresh)
        out += [(_read_at(record, *part), 1) for part in _others(other, record) if part not in done]
    return out


def least(group: SharedFetch, seen: Mapping[str, Mapping] | None, have: Have | None = None) -> int:
    """The requests a check of this group cannot do without; with ``have``
    (:func:`choose`), those still to be sent for it."""
    if group.movie.platform != "bookmyshow":
        return group.key.request_count
    return sum(have is None or not have(*part) for part in _home_parts(group, seen))


def _home_parts(group: SharedFetch, seen: Mapping[str, Mapping] | None) -> list[tuple[str, str]]:
    return [(code, date) for code in home(group, (seen or {}).get(film_key(group), {}))
            for date in _asks(group, (seen or {}).get(film_key(group), {}), code)]


def _own_labels(group: SharedFetch, snapshot: Snapshot) -> Snapshot:
    """The answer as a read of the whole film gives it: the first event asked
    is otherwise taken for the film's own, and its shows carry no event name."""
    from platforms.bookmyshow import clean_format

    film = group.whole.movie
    name = clean_format(_labels(film)[group.movie.event_code])
    shows = [s if s.event_format or not name else replace(s, event_format=name, format_label=s.format_label or name)
             for s in snapshot.showtimes]
    return replace(snapshot, movie=film, showtimes=shows)


def learn(group: SharedFetch, snapshot: Snapshot | None, seen: Mapping[str, Mapping] | None, at: datetime, *,
          gone: bool = False, relied: timedelta = RELIED_ON) -> tuple[Snapshot | None, dict | None]:
    """The answer to judge the monitors by, and the film's new record (None:
    nothing to record).

    An event that is unread is added to the answer as such, so that no "not
    available" is concluded from it. That includes every other event when the
    shows a watched theatre had are no longer where they were: they may have
    moved, and the next checks look for them. ``gone``: BookMyShow answered
    that the event asked does not exist. Said twice, the others are read."""
    whole = group.whole or group
    if whole.movie.platform != "bookmyshow" or (seen is None and group.whole is None):
        return snapshot, None
    seen_before, seen = seen is not None, seen or {}
    labels, record = _labels(whole.movie), seen.get(film_key(group), {})
    asked = set(_labels(group.movie))
    if snapshot is None:
        if not gone or len(labels) == 1:
            return None, None
        code = group.movie.event_code
        if code not in record.get("missing", ()):               # one 404 may be a slip: ask it once more
            return None, {**record, "missing": sorted({*record.get("missing", ()), code})}
        return None, {**record, "read": {}, "gone": sorted({*record.get("gone", ()), code})}
    if group.whole is not None:
        snapshot = _own_labels(group, snapshot)
    watched, known = home(whole, record), _known(whole, record, at, relied)

    from platforms.bookmyshow import clean_format

    days = whole.key.date_codes or ("",)
    asked = {(c, d) for c in asked for d in days} - group.skip
    # Not found once: asked again, and until then not known. Twice: gone.
    slips = {c for c in snapshot.missing if c not in record.get("missing", ())} if seen_before else set()
    failed = {(f.event_code, f.date_code) for f in snapshot.failures}
    answered = {part for part in asked if part not in failed and part[0] not in slips}
    names = {c: clean_format(labels.get(c, "")) for c, _ in answered}
    shown: dict[tuple[str, str], set] = {part: set() for part in answered}
    on_sale: dict[tuple[str, str], set] = {part: set() for part in answered}
    for s in snapshot.showtimes:
        for part, shows in shown.items():
            if names[part[0]] == s.event_format and part[1] in ("", s.date_code):
                these = {(s.venue_code, s.venue_name, label) for label in s.format_labels or ("",)}
                shows |= these
                if s.availability.is_bookable:
                    on_sale[part] |= these
    # What each event showed, date by date; the shows an older record has for
    # it as a whole stand until one of its dates is read.
    before, shows_of = record.get("held", {}), dict(record.get("shows", {}))
    fresh = {c for c, _ in answered}
    shows_of = {k: v for k, v in shows_of.items() if tuple(k.split("|")) not in answered}
    shows_of.update({f"{c}|{d}": sorted(map(list, v)) for (c, d), v in shown.items() if v})
    opened = {k: v for k, v in record.get("open", {}).items() if tuple(k.split("|")) not in answered}
    opened.update({f"{c}|{d}": sorted(map(list, v)) for (c, d), v in on_sale.items() if v})
    held = {c: v for c, v in before.items() if c not in fresh}
    for key, v in shows_of.items():
        code = key.partition("|")[0]
        if code in fresh:
            held[code] = sorted(map(list, {tuple(x) for x in [*held.get(code, []), *v]}))
    parts = {f"{c}|{d}": when for c in labels for d in days if (when := _read_at(record, c, d))}
    lost = any(_held({"held": before}, [t]) and not _held({"held": held}, [t]) for t in _targets(whole))
    if answered == asked and lost:
        parts = {}
    parts.update({f"{c}|{d}": at.isoformat() for c, d in answered})
    read = {c: min(times) for c in labels if all(times := [parts.get(f"{c}|{d}", "") for d in days])}
    shut = {k for k in record.get("shut", ()) if tuple(k.split("|")) not in answered} | {
        f"{c}|{d}" for c, d in snapshot.not_on_sale if (c, d) in answered}
    record = {"read": read, "parts": parts, "shut": sorted(shut), "held": held, "shows": shows_of, "open": opened, "gone": record.get("gone", []),
              "missing": sorted((set(record.get("missing", ())) | slips) - fresh),
              **({"tight": True} if relied > RELIED_ON else {}),
              "venues": sorted({*record.get("venues", ()), *(v.code for v in snapshot.venues)})}
    # One that was only looked at again, and did not answer, is still known
    # from its last read. (A 429 or a refusal stays: it stops everything.)
    kept = [f for f in snapshot.failures if f.blocked or "HTTP 429" in f.message or f.event_code in watched
            or (f.event_code, f.date_code) not in known]
    if len(kept) < len(snapshot.failures):
        snapshot = replace(snapshot, failures=kept)
    now_known = _known(whole, record, at, relied)
    failures = [ReadFailure(c, d, UNREAD, label=labels[c]) for c in labels if c not in record["gone"] for d in days
                if (c, d) not in now_known and ((c, d) not in asked or c in slips)]
    return (replace(snapshot, failures=[*snapshot.failures, *failures]) if failures else snapshot), record


def _alive(group: SharedFetch, record: Mapping | None) -> list[tuple[str, str]]:
    whole = group.whole or group
    gone = set((record or {}).get("gone", ()))
    return [(c, d) for c in _labels(whole.movie) if c not in gone for d in _days(whole)]


def rests_on(group: SharedFetch, record: Mapping | None, at: datetime) -> datetime | None:
    """The oldest read that a "not available" of the check at ``at`` rests on,
    whether another version was left out or did not answer. None: all of them
    were answered at this check."""
    times = [datetime.fromisoformat(when) for part in _alive(group, record) if (when := _read_at(record or {}, *part))]
    oldest = min(times, default=at)
    return oldest if oldest < at else None


def coverage(group: SharedFetch, record: Mapping | None, snapshot: Snapshot | None,
             at: datetime) -> tuple[int, int, int]:
    """Of the film's versions on the dates watched: how many answered at the
    check at ``at``, how many are known from earlier, how many are not known."""
    every = set(_alive(group, record))
    unknown = {(f.event_code, f.date_code) for f in (snapshot.failures if snapshot is not None else ())} & every
    if record is None:
        return len(every - unknown), 0, len(unknown)
    now = {part for part in every - unknown if _read_at(record, *part) == at.isoformat()}
    return len(now), len(every - unknown - now), len(unknown)


def details(group: SharedFetch, record: Mapping | None) -> list[list]:
    """``[version, date, read at, not on sale]`` of all the film's versions on
    the dates watched, for the page; ``read at`` "": not read yet."""
    whole, record = group.whole or group, record or {}
    return [[label, day, _read_at(record, code, day), f"{code}|{day}" in record.get("shut", ())]
            for code, label in _labels(whole.movie).items() if code not in record.get("gone", ()) for day in _days(whole)]


# ── what the running monitors need ────────────────────────────────────────
def ahead(monitors: Sequence[Monitor], state: Mapping, at: datetime, seen: Mapping[str, Mapping] | None = None, *,
          resolve: Resolve | None = None, begun: Iterable[str] = (),
          slower: Slower = Slower()) -> list[tuple[datetime, int]]:
    """``(when, requests)`` of the monitors' checks from ``at`` on, over
    ``allowance.HORIZON``. Monitors of one listing due at the same moment
    share a read. ``begun``: monitors whose check at ``at`` is being made.
    The city listings that go with the checks are in it (:func:`_listings`).
    ``slower``: :func:`spacing`."""
    out, looks = _checks(monitors, state, at, seen, resolve, set(begun), slower)
    every = list_every(monitors, at, resolve=resolve, seen=seen) if looks else DISCOVERY_TTL
    for city in looks.values():
        out += _listings(city, at if begun else None, every)
    return sorted(out)


def _checks(monitors: Sequence[Monitor], state: Mapping, at: datetime, seen: Mapping[str, Mapping] | None,
            resolve: Resolve | None, begun: set[str], slower: Slower = Slower(),
            ) -> tuple[list[tuple[datetime, int]], dict]:
    out: list[tuple[datetime, int]] = []
    looks: dict[str, dict[datetime, bool]] = {}         # city -> {when: for a fast watch}
    asked: dict[datetime, set] = {}                     # watches of one film share the dates they have in common
    for group in group_for_fetch([m for m in monitors if m.movie.platform == "bookmyshow"], resolve=resolve):
        need = least(group, seen)
        if need > CAP:
            continue                            # never begun: nothing is kept for it
        due = set()
        for m in group.monitors:
            step = slower.step(m.interval_minutes)
            last = getattr(state.get(m.id), "last_check_at", None)
            moment = at + step if m.id in begun else at if last is None else max(at, last + step)
            unresolved = needs_discovery(m, state.get(m.id))
            while moment < min(at + HORIZON, m.monitor_until):
                due.add(moment)
                if unresolved:
                    city = looks.setdefault(m.movie.region_slug, {})
                    city[moment] = city.get(moment, False) or is_fast(m)
                moment += step
        parts = {(group.key.region_slug, *part) for part in _home_parts(group, seen)}
        for moment in sorted(due):
            told = asked.setdefault(moment, set())
            if parts - told:
                out.append((moment, len(parts - told)))
            told |= parts
    return out, looks


def list_every(monitors: Iterable[Monitor], at: datetime, *, resolve: Resolve | None = None,
               seen: Mapping[str, Mapping] | None = None) -> timedelta:
    """How often a city may be listed again for new events. With few films at
    every five-minute check. A listing is a request, though, so with more films
    it comes less often: first the checks, then every event of every film once
    an hour, then the catalogue sync's share. (Listed at every check, five
    films had never been read whole.) The same for every film."""
    monitors = [m for m in monitors if m.movie.platform == "bookmyshow"]
    running = [replace(m, monitor_until=at + 2 * HORIZON) for m in monitors]
    checks, _ = _checks(running, {}, at, seen, resolve, set())
    others = _rest([g for g in group_for_fetch(running, resolve=resolve) if least(g, seen) <= CAP], seen)
    room = dict(LIMITS)[HORIZON] - sum(n for _, n in checks) - others * (HORIZON / RELIED_ON)
    cities = len({m.movie.region_slug for m in monitors})
    for every, listings, kept in ((EXPEDITED_TTL, 6, KEPT_FOR_SYNC), (DISCOVERY_TTL, 2, CATALOGUE_SHARE)):
        if cities * listings + kept <= room:
            return every
    # This one request shows the new versions of every film: every half hour
    # however much is watched. Nothing else finds a version nobody knows of.
    return HORIZON


def _listings(looks: Mapping[datetime, bool], last: datetime | None, every: timedelta) -> list[tuple[datetime, int]]:
    """When the worker lists a city again to learn of new events
    (``discovery.discover_siblings``): one request each time."""
    out = []
    for moment in sorted(looks):
        if last is None or moment - last >= max(every, EXPEDITED_TTL if looks[moment] else DISCOVERY_TTL):
            out.append((moment, 1))
            last = moment
    return out


def too_large(monitor: Monitor, *, resolve: Resolve | None = None) -> int:
    """The requests the smallest check of this monitor takes when that is
    more than may ever be sent at once, so that it can never be made; else 0."""
    if monitor.movie.platform != "bookmyshow":
        return 0
    need = least(group_for_fetch([monitor], resolve=resolve)[0], None)
    return need if need > CAP else 0


def _load(running: Iterable[Monitor], at: datetime, resolve: Resolve | None,
          seen: Mapping[str, Mapping] | None = None) -> tuple[float, timedelta, timedelta]:
    """Of monitors running together: how many times over the limits their
    checks go (1 or less: they fit), how often what is left lets the other
    events of all their films be read, and how long such a read is relied on."""
    running = [replace(m, monitor_until=at + 2 * HORIZON) for m in running if m.movie.platform == "bookmyshow"]
    slower = spacing(running, at, resolve=resolve, seen=seen)
    # What the checks would take if there were room for all of :func:`home`;
    # by what they take without it there would seem to be room.
    seen = {key: {**record, "tight": False} for key, record in (seen or {}).items()}
    checks = ahead(running, {}, at, seen, resolve=resolve, slower=slower)
    over = max(sum(n for t, n in checks if t < at + window) / limit for window, limit in LIMITS)
    rest = _rest(group_for_fetch(running, resolve=resolve), seen)
    free = dict(LIMITS)[HORIZON] - sum(n for _, n in checks)

    def round_trip(kept: int) -> timedelta:
        return HORIZON * rest / (free - kept) if free > kept else RELIED_ON_AT_MOST
    relied = min(RELIED_ON_AT_MOST, max(RELIED_ON, round_trip(CATALOGUE_SHARE))) if rest else RELIED_ON
    if slower and rest:
        relied = RELIED_ON_AT_MOST                  # that is what the spacing makes room for
    return over, min(relied, max(REFRESH, round_trip(KEPT_FOR_SYNC))), relied


def pace(running: Iterable[Monitor], at: datetime, *, resolve: Resolve | None = None,
         seen: Mapping[str, Mapping] | None = None) -> tuple[timedelta, timedelta]:
    """(:func:`refresh_every`, how long such a read is relied on: an hour, or
    as long as reading every event of these films once really takes)."""
    return _load(running, at, resolve, seen)[1:]


def refresh_every(running: Iterable[Monitor], at: datetime, *, resolve: Resolve | None = None) -> timedelta:
    """How old an answer from an event that held nothing watched may get
    before it is read again: the same for every film, so that none takes the
    room of another."""
    return _load(running, at, resolve)[1]


def _beside(monitor: Monitor, others: Iterable[Monitor], at: datetime) -> list[Monitor]:
    return [monitor, *(m for m in others if m.id != monitor.id and m.is_running(at))]


def expected_minutes(monitor: Monitor, others: Iterable[Monitor], at: datetime, *,
                     resolve: Resolve | None = None) -> int | None:
    """About how often ``monitor`` can really be checked beside ``others``,
    when that is less often than its interval; None when it fits. An estimate
    from what the caller can see: another account's monitors make it longer."""
    if monitor.movie.platform != "bookmyshow":
        return None
    beside = _beside(monitor, others, at)
    over, *_ = _load(beside, at, resolve)
    slower = spacing(beside, at, resolve=resolve)
    given = slower.step(monitor.interval_minutes) / timedelta(minutes=1) * (max(1.0, over) if slower.times == 1 else 1)
    return max(monitor.interval_minutes + 1, round(given)) if given > monitor.interval_minutes * 1.02 else None


def refresh_minutes(monitor: Monitor, others: Iterable[Monitor], at: datetime, *,
                    resolve: Resolve | None = None) -> int:
    """About how long a show can go unseen when it is listed under an event
    of the film that held nothing watched so far; 0: the film has none."""
    if monitor.movie.platform != "bookmyshow":
        return 0
    group = group_for_fetch([monitor], resolve=resolve)[0]
    if group.key.request_count <= least(group, None):
        return 0
    return round(refresh_every(_beside(monitor, others, at), at, resolve=resolve).total_seconds() / 60)


__all__ = ["Have", "REFRESH", "RELIED_ON", "RELIED_ON_AT_MOST", "UNREAD", "ahead", "beside", "choose", "coverage", "details", "due_again", "expected_minutes", "film_key", "home", "learn",
           "least", "list_every", "others_waiting", "pace", "refresh_every", "refresh_minutes", "Slower", "rests_on", "spacing", "too_large", "turns"]
