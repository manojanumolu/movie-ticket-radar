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

from dataclasses import replace
from datetime import datetime, timedelta
from typing import Callable, Iterable, Mapping, Sequence

from monitor.allowance import CAP, HORIZON, KEPT_FOR_SYNC, LIMITS
from monitor.discovery import DISCOVERY_TTL, EXPEDITED_TTL, RELIST_AT_LATEST, is_fast, needs_discovery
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
#: An event is read again this long before its last read stops counting. All
#: of a film's events are read at once in the beginning; without this they ran
#: out at once too, and the checks were incomplete until each had its turn.
#: Shorter while there is room: then the catalogue makes better use of it.
AHEAD_OF_TIME, AHEAD_UNDER_LOAD = timedelta(minutes=25), timedelta(minutes=30)
#: Requests of every 30 minutes the catalogue is to have even then.
CATALOGUE_SHARE = 2
#: Why an event this check left out counts as unread (``ReadFailure.message``).
UNREAD = "not read yet"

Resolve = Callable[[MovieRef], MovieRef]
#: (event, date) -> answered already
Have = Callable[[str, str], bool]


def film_key(group: SharedFetch) -> str:
    """The film and dates a group reads, whichever of its events it asks."""
    key = (group.whole or group).key
    return f"{key.region_slug}:{key.event_code}:{','.join(key.date_codes)}"


def _labels(movie: MovieRef) -> dict[str, str]:
    """Every event of the film with BookMyShow's name for it; its own has none."""
    names = dict(movie.variants)
    return {movie.event_code: "", **{code: names.get(code, "") for code in movie.variant_codes}}


def _dates(group: SharedFetch) -> int:
    return max(1, len(group.key.date_codes))


def _targets(group: SharedFetch) -> list[TheatreTarget]:
    return [t for m in group.monitors for t in m.targets]


def _held(record: Mapping, targets: Iterable[TheatreTarget]) -> set[str]:
    """The events that listed a watched screen at its theatre."""
    wanted = list(targets)
    return {code for code, shows in record.get("held", {}).items()
            if any((venue == t.venue_code or name.strip().lower() == t.venue_name.strip().lower())
                   and t.matches_format(label) for venue, name, label in shows for t in wanted)}


def home(group: SharedFetch, record: Mapping) -> list[str]:
    """The events every check of this group reads."""
    labels = _labels(group.movie)
    alive = [c for c in labels if c not in record.get("gone", ())]
    held = _held(record, _targets(group))
    named = {c for c in alive for t in _targets(group)
             if labels[c] and t.fmt.strip() and t.fmt != ANY_FORMAT and t.matches_format(labels[c])}
    return [c for c in alive if c in held or c in named] or alive[:1] or list(labels)[:1]


def _read_since(record: Mapping, at: datetime, age: timedelta) -> set[str]:
    return {c for c, when in record.get("read", {}).items() if at - datetime.fromisoformat(when) < age}


def _unread(group: SharedFetch, record: Mapping, at: datetime, relied: timedelta) -> list[str]:
    known = _read_since(record, at, relied)
    return [c for c in _labels(group.movie) if c not in known and c not in record.get("gone", ())]


def choose(group: SharedFetch, seen: Mapping[str, Mapping] | None, at: datetime, *,
           extra: Callable[[int], int] = lambda _kept: CAP, refresh: timedelta = REFRESH,
           waiting: Sequence[tuple[str, int]] = (), everything: bool = False, have: Have = lambda _e, _d: False,
           relied: timedelta = RELIED_ON) -> SharedFetch:
    """The group with the events this check reads. ``extra(kept)``: requests
    that may be sent now beyond the :func:`home` events, leaving ``kept`` to
    the catalogue; events not read at all come before that. ``refresh``:
    :func:`refresh_every`. ``waiting``: other films' events (:func:`others_waiting`);
    those unread for longer keep their room. ``everything``: a check somebody
    asked for reads the whole film, as far as it fits. ``have``: is this event
    on this date answered already in this tick, for another watch? Then it
    costs nothing, and is always taken."""
    if group.movie.platform != "bookmyshow" or group.whole is not None or (seen is None and everything):
        return group
    record = (seen or {}).get(film_key(group), {})
    labels, always = _labels(group.movie), home(group, record)
    read = record.get("read", {})
    def oldest(codes: Iterable[str], *but: Iterable[str]) -> list[str]:
        out = {*always, *record.get("gone", ())}.union(*but)
        return sorted((c for c in codes if c not in out), key=lambda c: read.get(c, ""))
    unread = oldest(_unread(group, record, at, relied))
    ahead_of = AHEAD_UNDER_LOAD if relied > RELIED_ON else AHEAD_OF_TIME
    soon = oldest(_unread(group, record, at, relied - ahead_of), unread)
    recent = set() if everything else _read_since(record, at, refresh)
    stale = oldest(labels, unread, soon, recent)
    price = {c: sum(not have(c, d) for d in group.key.date_codes or ("",)) for c in labels}
    free = [c for c in labels if not price[c] and c not in record.get("gone", ())]
    most = CAP - sum(price[c] for c in always)

    def fitting(codes: list[str], room: int, taken: int) -> list[str]:
        out: list[str] = []
        for code in codes:
            if not price[code]:
                continue
            before = sum(n for when, n in waiting if when < read.get(code, "") and n <= room)
            taken += price[code]
            if taken > most or before + taken > room:
                break
            out.append(code)
        return out

    first = fitting(unread, extra(0), 0) if unread else []
    # Those that can wait leave the sync its turn (``allowance.extra``).
    next_ = fitting(soon, extra(1), sum(price[c] for c in first)) if soon else []
    more = fitting(stale, extra(KEPT_FOR_SYNC), sum(price[c] for c in (*first, *next_))) if stale else []
    codes = {*always, *free, *first, *next_, *more}
    if len(codes) == len(labels):
        return group
    lead, *others = [c for c in labels if c in codes]
    small = replace(group.movie, event_code=lead, variants=tuple((c, labels[c]) for c in others))
    return replace(group, movie=small, key=fetch_identity(small, group.date_codes), narrowed=True, whole=group)


def others_waiting(group: SharedFetch, running: Iterable[Monitor], seen: Mapping[str, Mapping] | None, at: datetime, *,
                   refresh: timedelta = REFRESH, resolve: Resolve | None = None) -> list[tuple[str, int]]:
    """``(last read, requests)`` of every other running film's events that
    are not in :func:`home` and are to be read again."""
    out = []
    for other in group_for_fetch([m for m in running if m.movie.platform == "bookmyshow"], resolve=resolve):
        if film_key(other) == film_key(group):
            continue
        record = (seen or {}).get(film_key(other), {})
        done = {*home(other, record), *_read_since(record, at, refresh), *record.get("gone", ())}
        out += [(record.get("read", {}).get(c, ""), _dates(other)) for c in _labels(other.movie) if c not in done]
    return out


def least(group: SharedFetch, seen: Mapping[str, Mapping] | None, have: Have | None = None) -> int:
    """The requests a check of this group cannot do without; with ``have``
    (:func:`choose`), those still to be sent for it."""
    if group.movie.platform != "bookmyshow":
        return group.key.request_count
    return sum(have is None or not have(*part) for part in _home_parts(group, seen))


def _home_parts(group: SharedFetch, seen: Mapping[str, Mapping] | None) -> list[tuple[str, str]]:
    return [(code, date) for code in home(group, (seen or {}).get(film_key(group), {}))
            for date in group.key.date_codes or ("",)]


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
    seen = seen or {}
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
    watched, known = home(whole, record), _read_since(record, at, relied)

    from platforms.bookmyshow import clean_format

    answered = asked - {f.event_code for f in snapshot.failures}
    listed: dict[str, set] = {c: set() for c in answered}
    names = {c: clean_format(labels.get(c, "")) for c in answered}
    for s in snapshot.showtimes:
        if not whole.date_codes or s.date_code in whole.date_codes:
            for code in answered:
                if names[code] == s.event_format:
                    listed[code].update((s.venue_code, s.venue_name, label) for label in s.format_labels or ("",))
    before = record.get("held", {})
    held = {**{c: v for c, v in before.items() if c not in answered},
            **{c: sorted(map(list, v)) for c, v in listed.items() if v}}
    read = dict(record.get("read", {}))
    targets = _targets(whole)
    lost = any(_held({"held": before}, [t]) and not _held({"held": held}, [t]) for t in targets)
    if answered == asked and lost:
        read = {}
    read.update(dict.fromkeys(answered, at.isoformat()))
    record = {"read": read, "held": held, "gone": record.get("gone", []),
              "missing": sorted(set(record.get("missing", ())) - answered),
              "venues": sorted({*record.get("venues", ()), *(v.code for v in snapshot.venues)})}
    # An event that was only looked at again, and did not answer, is still
    # known from its last read. (A 429 or a refusal stays: it stops everything.)
    kept = [f for f in snapshot.failures if f.blocked or "HTTP 429" in f.message or f.event_code in watched
            or f.event_code not in known]
    if len(kept) < len(snapshot.failures):
        snapshot = replace(snapshot, failures=kept)
    failures = [ReadFailure(c, d, UNREAD, label=labels[c]) for c in _unread(whole, record, at, relied) if c not in asked
                for d in whole.date_codes or [""]]
    return (replace(snapshot, failures=[*snapshot.failures, *failures]) if failures else snapshot), record


# ── what the running monitors need ────────────────────────────────────────
def ahead(monitors: Sequence[Monitor], state: Mapping, at: datetime, seen: Mapping[str, Mapping] | None = None, *,
          resolve: Resolve | None = None, begun: Iterable[str] = ()) -> list[tuple[datetime, int]]:
    """``(when, requests)`` of the monitors' checks from ``at`` on, over
    ``allowance.HORIZON``. Monitors of one listing due at the same moment
    share a read. ``begun``: monitors whose check at ``at`` is being made.
    The city listings that go with the checks are in it (:func:`_listings`)."""
    out, looks = _checks(monitors, state, at, seen, resolve, set(begun))
    every = list_every(monitors, at, resolve=resolve) if looks else DISCOVERY_TTL
    for city in looks.values():
        out += _listings(city, at if begun else None, every)
    return sorted(out)


def _checks(monitors: Sequence[Monitor], state: Mapping, at: datetime, seen: Mapping[str, Mapping] | None,
            resolve: Resolve | None, begun: set[str]) -> tuple[list[tuple[datetime, int]], dict]:
    out: list[tuple[datetime, int]] = []
    looks: dict[str, dict[datetime, bool]] = {}         # city -> {when: for a fast watch}
    asked: dict[datetime, set] = {}                     # watches of one film share the dates they have in common
    for group in group_for_fetch([m for m in monitors if m.movie.platform == "bookmyshow"], resolve=resolve):
        need = least(group, seen)
        if need > CAP:
            continue                            # never begun: nothing is kept for it
        due = set()
        for m in group.monitors:
            step = timedelta(minutes=max(1, m.interval_minutes))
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


def list_every(monitors: Iterable[Monitor], at: datetime, *, resolve: Resolve | None = None) -> timedelta:
    """How often a city may be listed again for new events. With few films at
    every five-minute check. A listing is a request, though, so with more films
    it comes less often: first the checks, then every event of every film once
    an hour, then the catalogue sync's share. (Listed at every check, five
    films had never been read whole.) The same for every film."""
    monitors = [m for m in monitors if m.movie.platform == "bookmyshow"]
    running = [replace(m, monitor_until=at + 2 * HORIZON) for m in monitors]
    checks, _ = _checks(running, {}, at, None, resolve, set())
    hourly = sum(g.key.request_count - least(g, None) for g in group_for_fetch(running, resolve=resolve)
                 if least(g, None) <= CAP) * (HORIZON / RELIED_ON)
    room = dict(LIMITS)[HORIZON] - sum(n for _, n in checks) - hourly
    cities = len({m.movie.region_slug for m in monitors})
    for every, listings, kept in ((EXPEDITED_TTL, 6, KEPT_FOR_SYNC), (DISCOVERY_TTL, 2, 0), (HORIZON, 1, 0)):
        if cities * listings + kept <= room:
            return every
    return RELIST_AT_LATEST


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


def _load(running: Iterable[Monitor], at: datetime, resolve: Resolve | None) -> tuple[float, timedelta, timedelta]:
    """Of monitors running together: how many times over the limits their
    checks go (1 or less: they fit), how often what is left lets the other
    events of all their films be read, and how long such a read is relied on."""
    running = [replace(m, monitor_until=at + 2 * HORIZON) for m in running if m.movie.platform == "bookmyshow"]
    checks = ahead(running, {}, at, resolve=resolve)
    over = max(sum(n for t, n in checks if t < at + window) / limit for window, limit in LIMITS)
    groups = group_for_fetch(running, resolve=resolve)
    every = {(g.key.region_slug, c, d) for g in groups for c in _labels(g.movie) for d in g.key.date_codes or ("",)}
    rest = len(every - {(g.key.region_slug, *part) for g in groups for part in _home_parts(g, None)})
    free = dict(LIMITS)[HORIZON] - sum(n for _, n in checks)

    def round_trip(kept: int) -> timedelta:
        return HORIZON * rest / (free - kept) if free > kept else RELIED_ON_AT_MOST
    relied = min(RELIED_ON_AT_MOST, max(RELIED_ON, round_trip(CATALOGUE_SHARE))) if rest else RELIED_ON
    return over, min(relied, max(REFRESH, round_trip(KEPT_FOR_SYNC))), relied


def pace(running: Iterable[Monitor], at: datetime, *, resolve: Resolve | None = None) -> tuple[timedelta, timedelta]:
    """(:func:`refresh_every`, how long such a read is relied on: an hour, or
    as long as reading every event of these films once really takes)."""
    return _load(running, at, resolve)[1:]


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
    over, *_ = _load(_beside(monitor, others, at), at, resolve)
    return None if over <= 1 else max(monitor.interval_minutes + 1, round(monitor.interval_minutes * over))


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


__all__ = ["Have", "REFRESH", "RELIED_ON", "RELIED_ON_AT_MOST", "UNREAD", "ahead", "choose", "expected_minutes", "film_key", "home", "learn",
           "least", "list_every", "others_waiting", "pace", "refresh_every", "refresh_minutes", "too_large"]
