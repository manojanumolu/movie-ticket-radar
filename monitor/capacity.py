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
from typing import Iterable

from monitor import reads
from monitor.allowance import CAP, HORIZON, LIMITS, TURN_FLOOR, spare
from monitor.discovery import RELIST_AT_LATEST
from monitor.models import Monitor
from monitor.sharing import SharedFetch, select_for_fetch

#: Requests an hour the limits allow, for everybody together.
PER_HOUR = round(dict(LIMITS)[HORIZON] * (timedelta(hours=1) / HORIZON))
#: Played before anything is counted (all is read at once in the beginning),
#: and counted.
WARM_UP, COUNTED = timedelta(minutes=100), timedelta(minutes=200)
#: A worker run in minutes; until when in it a sync may begin, how long its turn
#: is, how long after its last one, and the most it sends (``tools/bms_requests.py``,
#: ``tools/catalogue_due.py``, ``monitor.catalogue``).
RUN, SYNC_BEGINS, TURN, SYNC_AGAIN, SYNC_BUDGET, SLOT = 50, 25, 20, 25, 18, 120
#: Hours a read of the catalogue is of use, on average: some are of a date that is
#: over the same day. And hours until all of it is wanted once more.
OF_USE, WANTED_AGAIN = 30.0, 13.0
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
    #: The same once tickets are found under another version of the film.
    partial_later: int = 0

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
        return min(FRESH_AT_BEST, round(100 * reads_kept / self.catalogue_parts))


def play(running: list[Monitor], at: datetime, *, resolve: reads.Resolve | None = None, found: bool = False,
         elsewhere_per_hour: float = 0.0, fails: float = 0.0) -> dict:
    """The worker's decisions over the next hours. ``found``: each film's
    screens are listed under one more of its versions."""
    resolve = _remembered(resolve)
    end = at + WARM_UP + COUNTED
    running = [replace(m, monitor_until=end + 2 * HORIZON) for m in running]
    sent: list[datetime] = []
    state: dict[str, SimpleNamespace] = {}
    seen: dict[str, dict] = {}
    checks: dict[str, list[tuple[datetime, bool]]] = {m.id: [] for m in running}
    slower = reads.spacing(running, at, resolve=resolve)
    every = max(reads.list_every(running, at, resolve=resolve), timedelta(minutes=5)) if running else RELIST_AT_LATEST
    listed, turn_sent, sync_left, synced, put_off, failing, others = None, 0, 0, 0, 0, 0.0, 0.0
    first, counted = at + WARM_UP, 0
    began, ended = None, -SYNC_AGAIN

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
        if began is None and minute % RUN <= SYNC_BEGINS and minute - ended >= SYNC_AGAIN:
            began, turn_sent, sync_left = minute, 0, SYNC_BUDGET
        elif began is not None and (minute - began >= TURN or sync_left < 1):
            # One that sent all it may has done its two-hour slot.
            began, ended = None, minute if sync_left else (minute // SLOT + 1) * SLOT - SYNC_AGAIN
        turning = began is not None

        def step(m: Monitor) -> timedelta:
            return max(timedelta(minutes=m.interval_minutes),
                       slower if timedelta(minutes=m.interval_minutes) < reads.FAST else timedelta(0))
        due = [m for m in running if m.id not in state or now - state[m.id].last_check_at >= step(m)]
        if due and (listed is None or now - listed >= every) and spare(sent, [], now) > sum(
                reads.least(g, seen) for g in select_for_fetch(running, [m.id for m in due], resolve=resolve)):
            listed = now
            send(now)
        groups = select_for_fetch(running, [m.id for m in due], resolve=resolve)
        if groups and (minute < 10 or minute % 30 < 5):          # it changes when something is found
            refresh, relied = reads.pace(running, now, resolve=resolve, seen=seen)
        groups.sort(key=lambda g: (min(state[m.id].last_check_at + step(m) if m.id in state else at - HORIZON
                                       for m in g.monitors),
                                   min(len(checks[m.id]) for m in g.monitors), -len(g.key.date_codes)))
        told: set[tuple[str, str, str]] = set()
        read_now: list[SharedFetch] = []
        blocked = False
        for group in groups:
            region = group.key.region_slug

            def have(code: str, day: str, region=region) -> bool:
                return (region, code, day) in told
            need, room = reads.least(group, seen, have), spare(sent, [], now)
            if room < need or blocked:
                put_off += need * (now >= first)
                blocked = blocked or need <= CAP and any(
                    m.id not in state or now - state[m.id].last_check_at >= 2 * step(m) for m in group.monitors)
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
                                 waiting=reads.others_waiting(group, running, seen, now, refresh=refresh, resolve=resolve),
                                 again=reads.due_again(running, seen, now, relied, resolve=resolve))
            read_now.append(group)
            whole = _record(group, small, seen, told, now, relied, send, found)
            for m in group.monitors:
                state[m.id] = SimpleNamespace(last_check_at=now, targets={})
                checks[m.id].append((now, whole))
        if turning:
            ahead = reads.ahead(running, state, now, seen, resolve=resolve, slower=slower)
            while sync_left > 0 and spare(sent, ahead, now) > 0:
                send(now)
                turn_sent, sync_left = turn_sent + 1, sync_left - 1
                synced += now >= first
    hours = COUNTED / timedelta(hours=1)
    return {"checks": {i: [c for c in v if c[0] >= first] for i, v in checks.items()}, "sync": synced / hours,
            "sent": counted / hours, "put_off": put_off / hours, "slower": slower}


def _record(group: SharedFetch, small: SharedFetch, seen: dict, told: set, now: datetime, relied: timedelta,
            send, found: bool) -> bool:
    """Send what ``small`` asks, note it as the worker does; a whole answer?"""
    key, days = reads.film_key(group), group.key.date_codes or ("",)
    record = seen.setdefault(key, {"parts": {}, "read": {}})
    record["tight"] = relied > reads.RELIED_ON
    main, missed = set(reads.home(group, record)), False
    for code in reads._labels(small.movie):
        for day in days:
            if (code, day) in small.skip:
                continue
            part = (group.key.region_slug, code, day)
            if part in told or send(now):
                told.add(part)
                record["parts"][f"{code}|{day}"] = now.isoformat()
            else:
                missed = missed or code in main
    if found and "held" not in record:
        others = [c for c in reads._labels(group.movie) if c not in reads.home(group, {})]
        shows = [[t.venue_code, t.venue_name, t.fmt] for m in group.monitors for t in m.targets]
        record["held"] = {c: shows for c in [*reads.home(group, {}), *others[:1]]}
        record["open"] = {f"{c}|{day}": shows for c in others[:1] for day in days}
    return not missed and len(reads._known(group, record, now, relied)) == group.key.request_count


def _remembered(resolve: reads.Resolve | None) -> reads.Resolve | None:
    if resolve is None:
        return None
    known: dict = {}

    def remembered(movie):
        if movie not in known:
            known[movie] = resolve(movie)
        return known[movie]
    return remembered


def estimate(monitors: Iterable[Monitor], at: datetime, *, resolve: reads.Resolve | None = None,
             catalogue_parts: int | None = None, elsewhere_per_hour: float = 0.0, fails: float = 0.0) -> Estimate:
    """For ``monitors`` running together. ``elsewhere_per_hour``: what other
    accounts' watches take, where that is known. ``fails``: the share of
    requests that got no answer of late (``monitor.metrics``)."""
    running = [m for m in monitors if m.movie.platform == "bookmyshow" and m.is_running(at)]
    now, later = (play(running, at, resolve=resolve, found=found, elsewhere_per_hour=elsewhere_per_hour, fails=fails)
                  for found in (False, True))
    paces, unsure = {}, []
    for m in running:
        times = now["checks"][m.id]
        given = max(float(m.interval_minutes), now["slower"] / timedelta(minutes=1) if timedelta(
            minutes=m.interval_minutes) < reads.FAST else 0.0)
        if len(times) < 2:
            paces[m.id] = WatchPace(m.id, m.interval_minutes, 999.0, 999.0, 100, 999.0, 100)
            continue
        gaps = _gaps([t for t, _ in times])
        whole = [at + WARM_UP, *(t for t, ok in times if ok), at + WARM_UP + COUNTED]
        partial, partial_later = (_partial(p["checks"][m.id]) for p in (now, later))
        paces[m.id] = WatchPace(m.id, m.interval_minutes, round(max(given, sum(gaps) / len(gaps)), 1), round(max(gaps), 1),
                                partial, round(max(_gaps(whole)), 1), max(partial, partial_later))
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
    return Estimate(round(now["sent"] - now["sync"] + sync, 1), round(now["sent"] - now["sync"], 1), round(sync, 1),
                    round(now["sync"], 1), round(now["put_off"], 1), round(min(now["sync"], later["sync"]), 1), catalogue_parts, tuple(unsure), paces)


def _gaps(times: list[datetime]) -> list[float]:
    return [(b - a) / timedelta(minutes=1) for a, b in zip(times, times[1:])]


def _partial(checks: list[tuple[datetime, bool]]) -> int:
    return round(100 * sum(not ok for _, ok in checks) / len(checks)) if checks else 100


def affected(before: Estimate, after: Estimate) -> list[tuple[WatchPace, WatchPace]]:
    """The watches running already that would get less than they do now."""
    return [(old, after.watches[i]) for i, old in before.watches.items() if i in after.watches and (
        after.watches[i].minutes > old.minutes + 0.4 or after.watches[i].partial_percent > old.partial_percent + 5)]


__all__ = ["Estimate", "PER_HOUR", "WatchPace", "affected", "estimate", "play"]
