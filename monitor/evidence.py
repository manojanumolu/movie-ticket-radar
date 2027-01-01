"""What is known about one watched screen, how, and since when.

A stored answer is only as good as the reads behind it. ``answer`` names what
it is worth now, and its age, for the cards, the details and the tests: one
place decides, and it never says more than was read.

* ``LIVE``: BookMyShow's own answer at the last check. Tickets are, or a show
  is listed (sold out, not open yet).
* ``EMPTY``: every version of the film was read at that check, none lists the
  screen, and BookMyShow's list of versions is recent (:data:`LISTED_FOR`).
  The only confirmed "not on sale".
* ``CACHED``: the version that should hold it was read at that check, some of
  the film's others earlier (``read_at``: the oldest). "Not seen", as of then.
* ``PARTIAL``: the last check read part of what it takes. What is shown is
  older.
* ``FAILED``: the last check got no answer. What is shown is older.
* ``STALE``: nothing recent stands behind it at all.
* ``UNKNOWN``: never answered.

"Not available" is said for LIVE and EMPTY only. An AVAILABLE is on sale now
only when LIVE.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum

from monitor.models import Availability, Monitor
from monitor.state import MonitorState, TargetState, check_every

#: An event read this shortly before the check belongs to it.
SAME_CHECK = timedelta(minutes=2)
#: BookMyShow's list of a film's versions is good for "in none of them" for
#: this long: it may have opened one since.
LISTED_FOR = timedelta(minutes=20)
#: Clocks differ a little; a time further ahead than this is no real time.
AHEAD = timedelta(minutes=1)


class Answer(str, Enum):
    LIVE = "live"
    EMPTY = "empty"
    CACHED = "cached"
    PARTIAL = "partial"
    FAILED = "failed"
    STALE = "stale"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Evidence:
    kind: Answer
    #: When the answer shown was given, and the oldest read it rests on.
    seen_at: datetime | None = None
    read_at: datetime | None = None
    #: When the list of the film's versions was made, if that is too long ago
    #: (or not known) for "in none of them".
    listed_at: datetime | None = None
    old_list: bool = False

    def age(self, at: datetime) -> timedelta | None:
        """How old the oldest part of it is. None: there is no answer."""
        return None if self.read_at is None else max(timedelta(0), at - self.read_at)

    @property
    def on_sale_now(self) -> bool:
        return self.kind is Answer.LIVE


def seen_at(state: MonitorState, target: TargetState | None) -> datetime | None:
    """When this screen's answer was last given. Records from before that was
    kept have the monitor's last whole check instead."""
    if target is None or not target.availability.is_answer:
        return None
    return target.seen_at or state.last_success_at or (None if state.consecutive_errors else state.last_check_at)


def answer(monitor: Monitor, state: MonitorState, key: str, at: datetime) -> Evidence:
    from monitor.watchdog import stale_after

    target = state.targets.get(key)
    seen = seen_at(state, target)
    if seen is None or seen - at > AHEAD:
        kind = Answer.UNKNOWN
        if state.consecutive_errors:
            kind = Answer.PARTIAL if state.is_partial else Answer.FAILED
        return Evidence(kind)
    seen = min(seen, at)
    read = min(seen, target.rests_on) if target.rests_on is not None else seen
    old_list = (monitor.movie.platform == "bookmyshow" and target.availability in (
        Availability.SHOW_NOT_AVAILABLE, Availability.THEATRE_NOT_AVAILABLE)
                and (state.listed_at is None or seen - state.listed_at > LISTED_FOR))
    if at - seen > stale_after(check_every(monitor, state)):
        kind = Answer.STALE
    elif state.consecutive_errors:
        kind = Answer.PARTIAL if state.is_partial else Answer.FAILED
    elif state.last_success_at is not None and seen < state.last_success_at:
        kind = Answer.PARTIAL                       # later checks answered for other screens only
    elif target.availability is Availability.AVAILABLE:
        kind = Answer.LIVE
    elif seen - read > SAME_CHECK or old_list:
        kind = Answer.CACHED
    elif target.availability in (Availability.SHOW_NOT_AVAILABLE, Availability.THEATRE_NOT_AVAILABLE):
        kind = Answer.EMPTY
    else:
        kind = Answer.LIVE
    return Evidence(kind, seen, read, state.listed_at, old_list)


__all__ = ["Answer", "Evidence", "SAME_CHECK", "answer", "seen_at"]
