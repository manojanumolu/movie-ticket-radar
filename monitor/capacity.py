"""What a set of watches can get out of the request limits. An estimate.

Worked out from the plan the worker itself follows (``monitor.reads``: what a
check asks, who shares it, how often the city is listed, who gives way), not
from a rule of thumb. It assumes that BookMyShow answers and that GitHub
starts the worker on time, so it is what to expect at best, never a promise.
``tests/test_capacity.py`` holds it against the simulated worker.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Iterable

from monitor import reads
from monitor.allowance import HORIZON, LIMITS, TURN_FLOOR
from monitor.models import Monitor
from monitor.sharing import group_for_fetch

#: Requests an hour the limits allow, for everybody together.
PER_HOUR = round(dict(LIMITS)[HORIZON] * (timedelta(hours=1) / HORIZON))
#: How long a read of the catalogue counts as fresh (``refresh.EXPIRES``), and
#: the most of it that is fresh at any time: dates go on sale all day long.
FRESH_HOURS, FRESH_AT_BEST = 30, 85
#: The most a sync sends in an hour, and how much of what is free beside
#: watches it gets to use (measured: it runs for 20 minutes of every 50).
SYNC_PER_HOUR, SYNC_REACHES = 12.0, 0.6
#: From this load on something always comes late. Measured with five films:
#: about one check in ten was then not a whole one.
TIGHT, TIGHT_UNREAD = 0.9, 0.03


@dataclass(frozen=True)
class WatchPace:
    id: str
    asked: int                  # minutes, as set
    minutes: float              # between checks, on average
    longest: float              # ...and at worst, while nothing breaks
    partial_percent: int        # checks that cannot say "not available"

    @property
    def kept(self) -> bool:
        return self.minutes <= self.asked + 0.5

    @property
    def complete_per_hour(self) -> float:
        return round(60 / self.minutes * (1 - self.partial_percent / 100), 1)


@dataclass(frozen=True)
class Estimate:
    checks_per_hour: float      # requests for the checks themselves
    others_per_hour: float      # ...for the films' other versions and the city's list
    elsewhere_per_hour: float   # ...for watches the caller cannot see
    fresh_percent: int | None   # of the catalogue; None: its size is not known
    watches: dict[str, WatchPace] = field(default_factory=dict)

    @property
    def wanted_per_hour(self) -> float:
        return round(self.checks_per_hour + self.others_per_hour + self.elsewhere_per_hour, 1)

    @property
    def load_percent(self) -> int:
        return round(100 * self.wanted_per_hour / PER_HOUR)

    @property
    def sustainable(self) -> bool:
        """Every interval as set, and nearly every check a whole one."""
        return self.wanted_per_hour <= TIGHT * PER_HOUR and all(
            w.kept and w.partial_percent <= 5 for w in self.watches.values())


def estimate(monitors: Iterable[Monitor], at: datetime, *, resolve: reads.Resolve | None = None,
             catalogue_parts: int | None = None, elsewhere_per_hour: float = 0.0) -> Estimate:
    """For ``monitors`` running together. ``elsewhere_per_hour``: what other
    accounts' watches take (:func:`elsewhere`)."""
    running = [m for m in monitors if m.movie.platform == "bookmyshow" and m.is_running(at)]
    hour = timedelta(hours=1) / HORIZON
    limit = dict(LIMITS)[HORIZON] - elsewhere_per_hour / hour
    slower = reads.spacing(running, at, resolve=resolve)
    level = [replace(m, monitor_until=at + 2 * HORIZON) for m in running]
    checks = sum(n for _, n in reads._checks(level, {}, at, None, resolve, set(), slower)[0])
    listed = sum(n for _, n in reads.ahead(level, {}, at, resolve=resolve, slower=slower)) - checks
    groups = group_for_fetch(running, resolve=resolve)
    rest = reads._rest(groups)
    over = max(1.0, (checks + listed) / limit if limit > 0 else 99.0)
    free = max(0.0, limit - checks - listed)
    # Each other version once in the time its read counts for.
    relied = reads.RELIED_ON_AT_MOST
    needed = rest * (HORIZON / (relied - reads.MARGIN))
    cycle = HORIZON * (rest / free) if free > 0 else timedelta.max
    load = (checks + listed + needed) / limit if limit > 0 else 99.0
    unread = 0.0 if not rest else 1.0 if free <= 0 else max(TIGHT_UNREAD if load >= TIGHT else 0.0, 1 - relied / cycle)

    paces = {}
    for group in groups:
        others = group.key.request_count - reads.least(group, None)
        partial = round(100 * (1 - (1 - unread) ** others)) if others else 0
        for m in group.monitors:
            given = max(float(m.interval_minutes), slower / timedelta(minutes=1)) * over
            paces[m.id] = WatchPace(m.id, m.interval_minutes, round(given, 1),
                                    round(given * 2 if load >= TIGHT else given + 1), partial)
    fresh = None
    if catalogue_parts:
        left = min(SYNC_PER_HOUR, max(TURN_FLOOR * 0.75, (free - needed) * hour * (min(SYNC_REACHES, 2.4 * max(0.0, 1 - load)) if running else 1)))
        fresh = min(FRESH_AT_BEST, round(100 * left * FRESH_HOURS / catalogue_parts))
    return Estimate(round(checks * hour, 1), round((listed + min(needed, free or needed)) * hour, 1),
                    round(elsewhere_per_hour, 1), fresh, paces)


def elsewhere(everybody_per_hour: float | None, own: Iterable[Monitor], at: datetime, *,
              resolve: reads.Resolve | None = None) -> float:
    """What the worker last said all watches take, less this account's own."""
    if not isinstance(everybody_per_hour, (int, float)) or everybody_per_hour <= 0:
        return 0.0
    mine = estimate(own, at, resolve=resolve)
    return max(0.0, round(everybody_per_hour - mine.checks_per_hour, 1))


def affected(before: Estimate, after: Estimate) -> list[tuple[WatchPace, WatchPace]]:
    """The watches running already that would get less than they do now."""
    return [(old, after.watches[i]) for i, old in before.watches.items() if i in after.watches and (
        after.watches[i].minutes > old.minutes + 0.4 or after.watches[i].partial_percent > old.partial_percent + 5)]


__all__ = ["Estimate", "PER_HOUR", "WatchPace", "affected", "elsewhere", "estimate"]
