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
#: Why an event this check left out counts as unread (``ReadFailure.message``).
UNREAD = "not read yet"

Resolve = Callable[[MovieRef], MovieRef]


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


def _unread(group: SharedFetch, record: Mapping, at: datetime) -> list[str]:
    known = _read_since(record, at, RELIED_ON)
    return [c for c in _labels(group.movie) if c not in known and c not in record.get("gone", ())]


def choose(group: SharedFetch, seen: Mapping[str, Mapping] | None, at: datetime, *,
           extra: Callable[[int], int] = lambda _kept: CAP, refresh: timedelta = REFRESH,
           waiting: Sequence[tuple[str, int]] = (), everything: bool = False) -> SharedFetch:
    """The group with the events this check reads. ``extra(kept)``: requests
    that may be sent now beyond the :func:`home` events, leaving ``kept`` to
    the catalogue; events not read at all come before that. ``refresh``:
    :func:`refresh_every`. ``waiting``: other films' events (:func:`others_waiting`);
    those unread for longer keep their room. ``everything``: a check somebody
    asked for reads the whole film, as far as it fits."""
    if group.movie.platform != "bookmyshow" or group.whole is not None or (seen is None and everything):
        return group
    record = (seen or {}).get(film_key(group), {})
    labels, always, dates = _labels(group.movie), home(group, record), _dates(group)
    read = record.get("read", {})
    unread = sorted((c for c in _unread(group, record, at) if c not in always), key=lambda c: read.get(c, ""))
    recent = set() if everything else _read_since(record, at, refresh)
    stale = sorted((c for c in labels if c not in {*always, *unread, *recent, *record.get("gone", ())}),
                   key=lambda c: read[c])
    most = CAP // dates - len(always)

    def fitting(codes: list[str], room: int, taken: int) -> list[str]:
        out: list[str] = []
        for code in codes:
            before = sum(n for when, n in waiting if when < read.get(code, "") and n <= room)
            if taken + len(out) >= most or before + (taken + len(out) + 1) * dates > room:
                break
            out.append(code)
        return out

    first = fitting(unread, extra(0), 0) if unread else []
    more = fitting(stale, extra(KEPT_FOR_SYNC), len(first)) if stale else []
    codes = {*always, *first, *more}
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


def least(group: SharedFetch, seen: Mapping[str, Mapping] | None) -> int:
    """The requests a check of this group cannot do without."""
    if group.movie.platform != "bookmyshow":
        return group.key.request_count
    return len(home(group, (seen or {}).get(film_key(group), {}))) * _dates(group)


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
          gone: bool = False) -> tuple[Snapshot | None, dict | None]:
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
    watched, known = home(whole, record), _read_since(record, at, RELIED_ON)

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
    failures = [ReadFailure(c, d, UNREAD, label=labels[c]) for c in _unread(whole, record, at) if c not in asked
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
        out += [(moment, need) for moment in due]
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


def _load(running: Iterable[Monitor], at: datetime, resolve: Resolve | None) -> tuple[float, timedelta]:
    """Of monitors running together: how many times over the limits their
    checks go (1 or less: they fit), and how often what is left lets the
    other events of all their films be read."""
    running = [replace(m, monitor_until=at + 2 * HORIZON) for m in running if m.movie.platform == "bookmyshow"]
    checks = ahead(running, {}, at, resolve=resolve)
    over = max(sum(n for t, n in checks if t < at + window) / limit for window, limit in LIMITS)
    rest = sum(g.key.request_count - least(g, None) for g in group_for_fetch(running, resolve=resolve))
    free = dict(LIMITS)[HORIZON] - KEPT_FOR_SYNC - sum(n for _, n in checks)
    return over, min(RELIED_ON, max(REFRESH, HORIZON * rest / free if free > 0 else RELIED_ON))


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
    over, _ = _load(_beside(monitor, others, at), at, resolve)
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


__all__ = ["REFRESH", "RELIED_ON", "UNREAD", "ahead", "choose", "expected_minutes", "film_key", "home", "learn",
           "least", "list_every", "others_waiting", "refresh_every", "refresh_minutes", "too_large"]
