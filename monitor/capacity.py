"""What a set of watches will get out of the request limits. An estimate.

Not a formula: the next hours are played through (:func:`play`) with the
functions the worker itself decides with, for who is due and goes first, what
a check reads, what is shared, when the city is listed, who gives way and what
the catalogue's sync may take (``monitor.reads``, ``monitor.allowance``). Only
BookMyShow's answers, the store and the mails are left out. ``tests/
test_scheduling_benchmark.py`` holds it against the whole simulated worker and
prints the difference.

It assumes that BookMyShow answers and that GitHub starts the worker on time.
What it cannot know it says (:attr:`Estimate.unsure`): a watch costs more once
tickets are found under a second version of its film, so everything is played
twice, and the pages are given both ends.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Callable, Iterable

from monitor import reads
from monitor.allowance import BESIDE_WATCHES, CAP, HORIZON, LIMITS, TURN_FLOOR, spare
from monitor.models import ANY_FORMAT, Monitor
from monitor.sharing import SharedFetch, select_for_fetch

#: Requests an hour the limits allow, for everybody together.
PER_HOUR = round(dict(LIMITS)[HORIZON] * (timedelta(hours=1) / HORIZON))
#: Played before anything is counted (all is read at once in the beginning),
#: and counted.
WARM_UP, COUNTED = timedelta(minutes=100), timedelta(minutes=200)
#: A worker run in minutes; until when in it a sync may begin, how long its turn
#: is, how long after its last one, and the most it sends (``tools/bms_requests.py``,
#: ``tools/catalogue_due.py``, ``monitor.catalogue``).
RUN, SYNC_BEGINS, TURN, SYNC_AGAIN, SYNC_BUDGET = 50, 25, 20, 25, CAP
#: Hours a read of the catalogue is of use, on average: some are of a date that is
#: over the same day. And hours until all of it is wanted once more.
OF_USE, WANTED_AGAIN = 30.0, 5.0
#: The most of the catalogue that is fresh at any time: dates go on sale all day.
FRESH_AT_BEST = 85
#: More than this between the two ends, and the pages say "between".
SPREAD = 10


@dataclass(frozen=True)
class WatchPace:
    id: str
    asked: int                  # minutes, as set
    minutes: float              # between checks, on average
    longest: float              # ...and at worst, while nothing breaks
    partial_percent: int        # checks that cannot say "not available"
    whole_every: float          # the longest wait for a check that can
    whole_minutes: float        # ...and how far apart those are, on average
    #: The same once tickets are found under another version of the film.
    partial_later: int = 0
    #: ``(minutes, longest wait for a whole answer)`` in the worst of the three
    #: plays: as things are, with tickets found, with new versions opening.
    worst: tuple[float, float] = (0.0, 0.0)

    @property
    def kept(self) -> bool:
        return self.minutes <= self.asked + 0.3

    @property
    def complete_per_hour(self) -> float:
        return round(60 / self.minutes * (1 - self.partial_percent / 100), 1)


@dataclass(frozen=True)
class Estimate:
    sent_per_hour: float        # what would really be sent, the sync included
    watches_per_hour: float     # ...of it for the watches
    sync_per_hour: float        # ...and for the catalogue
    sync_room_per_hour: float   # ...what the catalogue could have
    put_off_per_hour: float     # requests that find no room when they are due
    sync_room_later: float      # ...and once tickets are found
    catalogue_parts: int | None
    #: Listings of it that the checks read anyway (``catalogue.absorb``).
    fed: int = 0
    #: Minutes until a version BookMyShow opens is first read, on average and at
    #: worst; and until tickets under any known version are noticed.
    new_version: tuple[float, float] = (0.0, 0.0)
    noticed: tuple[float, float] = (0.0, 0.0)
    unsure: tuple[str, ...] = ()
    watches: dict[str, WatchPace] = field(default_factory=dict)

    @property
    def load_percent(self) -> int:
        return round(100 * (self.watches_per_hour) / PER_HOUR)

    @property
    def sustainable(self) -> bool:
        """Every interval as set, and nearly every check a whole one."""
        return all(w.kept and w.partial_percent <= 5 for w in self.watches.values())

    def fresh_percent(self, hours: float = 24.0, *, later: bool = False) -> int | None:
        """Of the catalogue, when this has gone on for ``hours``; ``later``:
        with tickets found."""
        if not self.catalogue_parts:
            return None
        reads_kept = (self.sync_room_later if later else self.sync_room_per_hour) * OF_USE * (1 - math.exp(-hours / OF_USE))
        return min(FRESH_AT_BEST, round(100 * (self.fed + reads_kept) / self.catalogue_parts))


def catalogue_parts() -> int | None:
    """How many listings the catalogue holds, a version on a date each; None
    when nothing is known of it."""
    from config.store import load_catalogue
    from explorer import snapshot

    parts = sum(len(r.get("parts") or {}) for r in snapshot.shared()["movies"].values() if isinstance(r, dict))
    # Nothing read yet: about two dates of every version there is.
    return parts or 2 * sum(1 + len(e.get("variants") or ()) for e in load_catalogue().get("movies", [])
                            if isinstance(e, dict)) or None


#: Is this version not on sale on this date? What the catalogue last saw.
Shut = Callable[[str, str], bool]


def not_on_sale(at: datetime) -> Shut:
    """Which versions the catalogue saw without a date on sale, not long ago."""
    from config.timezone import parse_iso
    from explorer import snapshot

    dates = {code: info.get("dates") or () for rec in snapshot.shared()["movies"].values() if isinstance(rec, dict)
             for code, info in (rec.get("events") or {}).items() if isinstance(info, dict)
             and (seen := parse_iso(info.get("at"))) is not None and at - seen < snapshot.MAX_AGE}
    return lambda code, day: code in dates and day not in dates[code]


def play(running: list[Monitor], at: datetime, *, resolve: reads.Resolve | None = None, found: bool = False,
         opens: bool = False, elsewhere_per_hour: float = 0.0, fails: float = 0.0,
         shut: Shut = lambda _code, _day: False) -> dict:
    """The worker's decisions over the next hours. ``found``: the watched
    screens are listed under more versions (:func:`_found`). ``opens``: BookMyShow
    opens a new version every fifty minutes, of one film after another."""
    end = at + WARM_UP + COUNTED
    # The film as the catalogue knows it, once: asked again on the way it would
    # not know the versions that open here, and none would ever be read.
    running = [replace(m, monitor_until=end + 2 * HORIZON, movie=resolve(m.movie) if resolve is not None else m.movie)
               for m in running]
    resolve = None
    sent: list[datetime] = []
    by_sync: list[datetime] = []
    state: dict[str, SimpleNamespace] = {}
    seen: dict[str, dict] = {}
    checks: dict[str, list[tuple[datetime, bool]]] = {m.id: [] for m in running}
    slower, refresh, relied, every = reads.Slower(), reads.REFRESH, reads.RELIED_ON, timedelta(0)
    listed, turn_sent, sync_left, synced, put_off, failing, others = None, 0, 0, 0, 0, 0.0, 0.0
    first, counted = at + WARM_UP, 0
    began, ended = None, -SYNC_AGAIN
    opened: dict[str, datetime] = {}                 # new versions, and when BookMyShow opened them
    unlisted: list[tuple[str, str]] = []             # ...(film, version) not in a listing yet
    read: dict[tuple[str, str, str], list[datetime]] = {}

    def send(now: datetime) -> bool:
        nonlocal failing, counted
        sent.append(now)
        counted += now >= first
        failing += fails
        if failing >= 1:
            failing -= 1
            return False
        return True

    for minute in range(int((WARM_UP + COUNTED) / timedelta(minutes=1))):
        now = at + timedelta(minutes=minute)
        del sent[:max(0, len(sent) - 4 * CAP)]                # older ones are in no window
        others += elsewhere_per_hour / 60
        while others >= 1 and spare(sent, [], now) > 0:
            others -= 1
            sent.append(now)                                 # somebody else's: only its place counts
        if opens and running and now >= first and minute % 50 == 7:
            film = running[(minute // 50) % len(running)].movie.event_code
            unlisted.append((film, f"NEW{minute}"))
            opened[f"NEW{minute}"] = now
        if began is None and minute % RUN <= SYNC_BEGINS and minute - ended >= SYNC_AGAIN:
            began, turn_sent, sync_left = minute, 0, SYNC_BUDGET
        elif began is not None and (minute - began >= TURN or sync_left < 1):
            # One that sent all it may goes on in the next run while more is due.
            began, ended = None, minute
        turning = began is not None
        due = [m for m in running if m.id not in state or now - state[m.id].last_check_at >= timedelta(
            minutes=m.interval_minutes)]
        if due and (minute < 10 or minute % 30 < 5):          # it changes when something is found or opened
            slower = reads.spacing(running, now, resolve=resolve, seen=seen)
            refresh, relied = reads.pace(running, now, resolve=resolve, seen=seen)
            every = reads.list_every(running, now, resolve=resolve, seen=seen)
        due = reads.turns(due, running, state, now, slower)
        if due and (listed is None or now - listed >= every) and (
                listed is not None and now - listed >= 1.5 * every or spare(sent, [], now) > sum(
                    reads.least(g, seen) for g in select_for_fetch(running, [m.id for m in due], resolve=resolve))) and (
                spare(sent, [], now) > 0):
            listed = now
            send(now)
            for film, code in unlisted:
                running = [m if m.movie.event_code != film else replace(m, movie=replace(
                    m.movie, variants=(*m.movie.variants, (code, "New")))) for m in running]
            unlisted = []
            due = [next(m for m in running if m.id == d.id) for d in due]
        groups = select_for_fetch(running, [m.id for m in due], resolve=resolve)
        groups.sort(key=lambda g: (min(state[m.id].last_check_at + slower.step(m.interval_minutes) if m.id in state
                                       else at - HORIZON for m in g.monitors),
                                   min(len(checks[m.id]) for m in g.monitors), -len(g.key.date_codes)))
        told: set[tuple[str, str, str]] = set()
        read_now: list[SharedFetch] = []
        blocked = False
        for group in groups:
            region = group.key.region_slug

            def have(code: str, day: str, region=region) -> bool:
                return (region, code, day) in told or shut(code, day) and any(t[:2] == (region, code) for t in told)
            need, room = reads.least(group, seen, have), spare(sent, [], now)
            if room < need or blocked:
                put_off += need * (now >= first)
                blocked = blocked or need <= CAP and any(
                    m.id not in state or now - state[m.id].last_check_at >= 2 * slower.step(m.interval_minutes)
                    for m in group.monitors)
                continue
            covered = any(before.key.event_code == group.key.event_code and set(before.key.date_codes) >= set(
                group.key.date_codes) for before in read_now)
            begun = [m.id for m in group.monitors]

            def extra(kept: int, covered=covered, begun=begun, need=need) -> int:
                if covered or turning and (kept or turn_sent < TURN_FLOOR):
                    return 0
                ahead = reads.ahead(running, state, now, seen, resolve=resolve, begun=begun, slower=slower)
                return spare(sent, [(now, need), *ahead], now, kept=kept)
            small = reads.choose(group, seen, now, extra=extra, refresh=refresh, relied=relied, have=have,
                                 free_now=lambda room=room, need=need: room - need,
                                 waiting=[] if slower.times > 1 else reads.others_waiting(
                                     group, running, seen, now, refresh=refresh, resolve=resolve),
                                 again=reads.due_again(running, seen, now, relied, resolve=resolve))
            read_now.append(group)
            before = set(told)
            whole = _record(group, small, seen, told, now, relied, send, found, shut)
            for part in told - before:
                read.setdefault(part, []).append(now)
            for m in group.monitors:
                state[m.id] = SimpleNamespace(last_check_at=now, targets={})
                checks[m.id].append((now, whole))
        if turning:
            ahead = reads.ahead(running, state, now, seen, resolve=resolve, slower=slower)
            while sync_left > 0 and spare(sent, ahead, now) > 0 and not (ahead and any(
                    sum(t > now - window for t in by_sync) >= most for window, most in BESIDE_WATCHES)):
                send(now)
                by_sync.append(now)
                turn_sent, sync_left = turn_sent + 1, sync_left - 1
                synced += now >= first
    hours = COUNTED / timedelta(hours=1)
    first_read = {code: min((times[0] for (_, c, _), times in read.items() if c == code), default=end) for code in opened}
    return {"parts": list(read), "checks": {i: [c for c in v if c[0] >= first] for i, v in checks.items()}, "sync": synced / hours,
            "sent": counted / hours, "put_off": put_off / hours, "slower": slower, "every": every,
            "new": [(first_read[c] - when) / timedelta(minutes=1) for c, when in opened.items() if end - when > timedelta(hours=1)],
            # Between two reads of each version on each date, once things have settled.
            "gaps": [_gaps([t for t in times if t >= first - timedelta(minutes=30)]) for part, times in read.items()]}


def _record(group: SharedFetch, small: SharedFetch, seen: dict, told: set, now: datetime, relied: timedelta,
            send, found: bool, shut: Shut) -> bool:
    """Send what ``small`` asks, note it as the worker does; a whole answer?"""
    key, days = reads.film_key(group), group.key.date_codes or ("",)
    record = seen.setdefault(key, {"parts": {}, "read": {}, "shut": []})
    record["tight"] = relied > reads.RELIED_ON
    main, missed = set(reads.home(group, record)), False
    for code in reads._labels(small.movie):
        for day in sorted((d for d in days if (code, d) not in small.skip), key=lambda d: shut(code, d)):
            part = (group.key.region_slug, code, day)
            # A date not on sale is in the list that any answer of its version carries.
            free = part in told or shut(code, day) and any(t[:2] == part[:2] for t in told)
            if free or send(now):
                told.add(part)
                record["parts"][f"{code}|{day}"] = now.isoformat()
                if shut(code, day) and f"{code}|{day}" not in record["shut"]:
                    record["shut"].append(f"{code}|{day}")
            else:
                missed = missed or code in main
    if found and "held" not in record:
        record["held"], record["open"] = _found(group)
    return not missed and len(reads._known(group, record, now, relied)) == group.key.request_count


def _found(group: SharedFetch) -> tuple[dict, dict]:
    """The watched screens once tickets are found: what each version holds, and
    what is on sale. A screen that versions are named after is under one more
    of them. One that none is named after ("2D", any format) may be under all,
    and all of them are then read at every check."""
    labels, first = reads._labels(group.movie), reads.home(group, {})
    held: dict[str, list] = {}
    opened: dict[str, list] = {}
    for t in (t for m in group.monitors for t in m.targets):
        show = [t.venue_code, t.venue_name, t.fmt]
        named = t.fmt != ANY_FORMAT and any(label and t.matches_format(label) for label in labels.values())
        more = [c for c in labels if c not in first][:1 if named else None]
        for code in (*first, *more):
            held.setdefault(code, []).append(show)
        for code in more:
            for day in group.key.date_codes or ("",):
                opened.setdefault(f"{code}|{day}", []).append(show)
    return held, opened


def estimate(monitors: Iterable[Monitor], at: datetime, *, resolve: reads.Resolve | None = None,
             catalogue_parts: int | None = None, elsewhere_per_hour: float = 0.0, fails: float = 0.0,
             shut: Shut = lambda _code, _day: False) -> Estimate:
    """For ``monitors`` running together. ``elsewhere_per_hour``: what other
    accounts' watches take, where that is known. ``fails``: the share of
    requests that got no answer of late (``monitor.metrics``). ``shut``: which
    versions are not on sale yet on which dates; unknown, all are counted."""
    running = [m for m in monitors if m.movie.platform == "bookmyshow" and m.is_running(at)]
    now, later, more = (play(running, at, resolve=resolve, elsewhere_per_hour=elsewhere_per_hour, fails=fails, shut=shut,
                             **how) for how in ({}, {"found": True}, {"opens": True}))
    paces, unsure = {}, []
    for m in running:
        times = now["checks"][m.id]
        given = now["slower"].step(m.interval_minutes) / timedelta(minutes=1)
        if len(times) < 2:
            paces[m.id] = WatchPace(m.id, m.interval_minutes, 999.0, 999.0, 100, 999.0, 999.0, 100, (999.0, 999.0))
            continue
        gaps = _gaps([t for t, _ in times])
        whole = [at + WARM_UP, *(t for t, ok in times if ok), at + WARM_UP + COUNTED]
        good = _gaps([t for t, ok in times if ok])
        partial, partial_later, partial_more = (_partial(p["checks"][m.id]) for p in (now, later, more))
        worst = [_worst(p["checks"][m.id], at) for p in (now, later, more)]
        paces[m.id] = WatchPace(m.id, m.interval_minutes, round(max(given, sum(gaps) / len(gaps)), 1), round(max(gaps), 1),
                                partial, round(max(_gaps(whole)), 1),
                                round(sum(good) / len(good), 1) if good else 999.0, max(partial, partial_later, partial_more),
                                tuple(round(max(values), 1) for values in zip(*worst)))
    if any(w.partial_later - w.partial_percent > SPREAD for w in paces.values()):
        unsure.append("more checks are partial once tickets are found under another version of a film")
    if elsewhere_per_hour > 0:
        unsure.append("how much other people watch may change")
    if now["put_off"] > PER_HOUR / 4:
        unsure.append("so much is put off that small changes matter a lot")
    if fails > 0.02:
        unsure.append("BookMyShow has not answered some requests of late")
    # The catalogue takes no more than it wants.
    sync = min(now["sync"], (catalogue_parts or PER_HOUR) / WANTED_AGAIN)
    gaps = [g for part in now["gaps"] for g in part]
    # Tickets come at any moment: a long gap is hit more often than a short one.
    mean = sum(sum(g * g for g in part) / (2 * sum(part)) for part in now["gaps"] if part) / max(
        1, sum(bool(part) for part in now["gaps"]))
    return Estimate(round(now["sent"] - now["sync"] + sync, 1), round(now["sent"] - now["sync"], 1), round(sync, 1),
                    round(now["sync"], 1), round(now["put_off"], 1), round(min(now["sync"], later["sync"]), 1), catalogue_parts,
                    # Asked for a date not on sale, a version answers for one that is.
                    len({(region, code, "" if shut(code, day) else day) for region, code, day in now["parts"]}),
                    (round(sum(more["new"]) / len(more["new"]), 1), round(max(more["new"]), 1)) if more["new"] else (0.0, 0.0),
                    (round(mean, 1), round(max(gaps, default=0.0), 1)), tuple(unsure), paces)


def _gaps(times: list[datetime]) -> list[float]:
    return [(b - a) / timedelta(minutes=1) for a, b in zip(times, times[1:])]


def _worst(checks: list[tuple[datetime, bool]], at: datetime) -> tuple[float, float]:
    """Minutes between checks on average, and the longest without a whole answer."""
    gaps = _gaps([t for t, _ in checks])
    whole = _gaps([at + WARM_UP, *(t for t, ok in checks if ok), at + WARM_UP + COUNTED])
    return (sum(gaps) / len(gaps) if gaps else 999.0), max(whole)


def _partial(checks: list[tuple[datetime, bool]]) -> int:
    return round(100 * sum(not ok for _, ok in checks) / len(checks)) if checks else 100


__all__ = ["Estimate", "PER_HOUR", "WatchPace", "catalogue_parts", "estimate", "not_on_sale", "play"]
