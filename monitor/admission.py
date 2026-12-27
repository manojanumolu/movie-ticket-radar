"""May this watch be saved beside the others? Decided before it is.

Every new watch, every one started again and every change of an interval is
played through together with the watches that run already, by the worker's own
planner (``monitor.capacity``), and the result is held against
:data:`TARGETS`:

* ``SUPPORTED``: every watch is expected to be within them, with room for the
  estimate's errors. Saved as before.
* ``DEGRADED``: it works, but something in the targets cannot be counted on,
  or a watch that runs already would get noticeably less. Saved only after the
  person has said yes to exactly this.
* ``UNSUPPORTED``: some watch would hardly be served. Not saved. What would
  fit is offered instead.

No count of watches decides, and nobody's watch is changed, stopped or
shortened. The two sides are not judged alike: for SUPPORTED the estimate has
to hold with :data:`ERROR` against it, for UNSUPPORTED it has to miss by its
plain numbers. What lies between is DEGRADED, so an error of the estimate asks
a question too many rather than promise too much.

A date that is not on sale yet costs next to nothing, and it will be on sale
when the tickets come. SUPPORTED therefore has to hold with all the dates on
sale too. In the measurements an estimate without that let through what became
too much within the day.

What is decided is bound to what it was decided for (:func:`fingerprint`).
The store compares that with the watches as they are at the moment of writing
(``state.save_admitted``): two watches made at the same time cannot both be
saved on the strength of a decision that knew of one.

Nothing here sends a request.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum
from typing import Callable, Iterable

from monitor import reads
from monitor.capacity import Estimate, WatchPace
from monitor.models import Monitor


class Verdict(str, Enum):
    SUPPORTED = "supported"
    DEGRADED = "degraded"
    UNSUPPORTED = "unsupported"


@dataclass(frozen=True)
class Targets:
    """What a watch can count on when it is called supported."""

    slower: float = 1.1             # the interval kept, as a multiple of the one set
    partial: float = 10             # checks in 100 answered only in part
    whole: float = 60               # minutes at the longest without a whole answer
    fresh: float = 60               # of the catalogue, in 100
    new_version: float = 45         # minutes until a version BookMyShow adds is first read


#: The service that is declared.
TARGETS = Targets()
#: Beyond any of these it is no service: checked less than half as often as set
#: (and not even every ten minutes), most checks partial, hours without a whole
#: answer, a catalogue that is as good as blank.
HARDLY = Targets(slower=2.0, partial=50, whole=180, fresh=15, new_version=180)
HARDLY_MINUTES = 10
#: How wrong the estimate has been against the simulated worker, taken against
#: the watch: points of 100, minutes, and for the longest wait a factor.
ERROR = Targets(slower=1.0, partial=5, whole=1.5, fresh=10, new_version=15)
#: The longest wait is never put lower than this: it is one bad moment in a day.
WAIT_AT_LEAST = 30.0
#: Nor a new version's: once tickets were found the list of versions is read
#: only every half hour (``reads.list_every``), and then a check has to come.
NEW_AT_LEAST = 35


@dataclass(frozen=True)
class Expected:
    """For one watch, on the careful side."""

    asked: int
    minutes: float
    whole_minutes: float            # between two whole answers, on average
    whole_longest: float
    partial: float


@dataclass(frozen=True)
class Harm:
    """What a watch that runs already gets now, and would get."""

    id: str
    now: Expected
    then: Expected


@dataclass(frozen=True)
class Assessment:
    verdict: Verdict
    why: tuple[str, ...] = ()
    mine: Expected | None = None
    #: The same once every date watched is on sale, when that is another thing.
    later: Expected | None = None
    fresh: int | None = None
    new_version: int = 0
    harmed: tuple[Harm, ...] = ()
    unsure: tuple[str, ...] = ()
    #: The watches it was made for, without the one that is proposed.
    beside: str = ""
    #: ...and the proposal itself.
    proposal: str = ""
    #: False: nothing could be estimated. Never called supported.
    known: bool = True

    @property
    def allowed(self) -> bool:
        return self.verdict is not Verdict.UNSUPPORTED

    @property
    def asks(self) -> bool:
        """Is a yes of the person needed before it is saved?"""
        return self.verdict is Verdict.DEGRADED

    @property
    def key(self) -> str:
        """What a yes is a yes to: another proposal, another set of watches or
        another outcome needs a new one."""
        return _digest([self.beside, self.proposal, self.verdict.value, self.why, [h.id for h in self.harmed]])


class NotAdmitted(Exception):
    """The watch was not saved. The text is for the person."""


class Changed(NotAdmitted):
    """The watches are no longer those the decision was made for."""

    def __init__(self) -> None:
        super().__init__("Your monitors changed while this was being decided, so nothing was saved. "
                         "The estimate below is for how they are now. Please look at it and save again.")


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()[:24]


def _bears(m: Monitor) -> list:
    """What of a watch bears on requests. Not the film's versions: the worker
    adds to those by itself, at any moment."""
    return [m.movie.platform, m.movie.region_slug, m.movie.event_code, m.interval_minutes, sorted(m.date_codes),
            sorted([t.venue_code, t.fmt] for t in m.targets)]


def fingerprint(running: Iterable[Monitor], at: datetime, *, but: str = "") -> str:
    """Of the watches that run at ``at``, without ``but``."""
    return _digest(sorted([m.id, *_bears(m)] for m in running if m.id != but and m.is_running(at)))


def expected(pace: WatchPace) -> Expected:
    minutes = max(pace.minutes, pace.worst[0])
    longest = max(WAIT_AT_LEAST, ERROR.whole * max(pace.whole_every, pace.worst[1]))
    partial = min(100.0, pace.partial_percent + ERROR.partial)
    return Expected(pace.asked, round(minutes, 1), round(max(pace.whole_minutes, minutes / max(0.01, 1 - partial / 100)), 1),
                    round(longest), partial)


def _until_read(estimate: Estimate) -> int:
    """Minutes until a version BookMyShow adds is read; 0: not known."""
    worst = estimate.new_version[1]
    return max(NEW_AT_LEAST, round(worst + ERROR.new_version)) if worst else 0


def _hardly(p: WatchPace) -> bool:
    return (p.minutes > max(HARDLY.slower * p.asked, HARDLY_MINUTES) or p.partial_percent > HARDLY.partial
            or p.whole_every > HARDLY.whole + p.asked)


def _short(e: Expected) -> bool:
    return (e.minutes > TARGETS.slower * e.asked + 0.3 or e.partial > TARGETS.partial
            or e.whole_longest > max(TARGETS.whole, 2 * e.asked))


def _freshness(estimate: Estimate) -> tuple[int | None, int | None]:
    """The plain number, and the careful one."""
    plain, later = estimate.fresh_percent(), estimate.fresh_percent(later=True)
    return plain, None if plain is None else max(0, min(plain, later) - round(ERROR.fresh))


def judge(estimate: Estimate, *, name: Callable[[str], str] = lambda _id: "a monitor",
          mine: str = "") -> tuple[Verdict, tuple[str, ...]]:
    """The set of watches as a whole, and why, in words."""
    plain, fresh = _freshness(estimate)
    new = _until_read(estimate)

    def who(ids: list[str]) -> str:
        names = list(dict.fromkeys("this monitor" if i == mine else name(i) for i in ids))
        return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    hardly = [i for i, p in estimate.watches.items() if _hardly(p)]
    why = []
    if hardly:
        why.append(f"there is not enough room to check {who(hardly)} in any useful way")
    if plain is not None and estimate.watches and plain < HARDLY.fresh:
        why.append("the lists of theatres and showtimes would hardly be read any more")
    if why:
        return Verdict.UNSUPPORTED, tuple(why)
    careful = {i: expected(p) for i, p in estimate.watches.items()}
    slow = [i for i, e in careful.items() if e.minutes > TARGETS.slower * e.asked + 0.3]
    part = [i for i, e in careful.items() if e.partial > TARGETS.partial]
    long = [i for i, e in careful.items() if e.whole_longest > max(TARGETS.whole, 2 * e.asked)]
    if slow:
        why.append(f"{who(slow)} would be checked less often than set")
    if part:
        why.append(f"more than {TARGETS.partial:g} in 100 checks of {who(part)} may be answered only in part")
    if long:
        why.append(f"{who(long)} may go more than {TARGETS.whole:g} minutes without a complete answer")
    if estimate.watches and fresh is None:
        why.append("it is not known how much there is to read for the lists of theatres and showtimes")
    elif estimate.watches and fresh < TARGETS.fresh:
        why.append(f"less than {TARGETS.fresh:g} in 100 of the lists of theatres and showtimes may be up to date")
    if new > TARGETS.new_version:
        why.append(f"a version of the film that BookMyShow adds may go unseen for more than {TARGETS.new_version:g} minutes")
    return (Verdict.DEGRADED if why else Verdict.SUPPORTED), tuple(why)


def standing(now: Estimate, opened: Estimate, *, name: Callable[[str], str] = lambda _id: "a monitor",
             mine: str = "") -> tuple[Verdict, tuple[str, ...]]:
    """:func:`judge`, and what comes to it once all the show dates are on sale
    (``opened``). The same for a monitor that is to be saved and for those
    that run: what was accepted with limits is shown with them afterwards."""
    verdict, why = judge(now, name=name, mine=mine)
    later, more = judge(opened, name=name, mine=mine)
    more = [w for w in more if w not in why]
    if verdict is Verdict.UNSUPPORTED or later is Verdict.SUPPORTED or not more:
        return verdict, why
    return Verdict.DEGRADED, (*why, "once all the show dates are on sale, " + " and ".join(more))


def harmed(before: Estimate, after: Estimate, *, but: str = "") -> tuple[Harm, ...]:
    """The watches running already that would get noticeably less: a tenth
    longer between checks, more than five more partial checks in 100, or a longest wait
    half as long again; or that would leave what is declared."""
    out = []
    for i, old in before.watches.items():
        new = after.watches.get(i)
        if new is None or i == but:
            continue
        a, b = expected(old), expected(new)
        if (b.minutes > 1.1 * a.minutes + 0.2 or b.partial > a.partial + 5 or b.whole_longest > 1.5 * a.whole_longest + 5
                or _short(b) and not _short(a)):
            out.append(Harm(i, a, b))
    return tuple(out)


def assess(running: Iterable[Monitor], proposed: Monitor, at: datetime, estimate: Callable[[list[Monitor]], Estimate], *,
           opened: Callable[[list[Monitor]], Estimate] | None = None,
           name: Callable[[str], str] = lambda _id: "a monitor", resolve: reads.Resolve | None = None) -> Assessment:
    """``proposed`` beside ``running``. A watch with its ID that runs already
    is what it replaces. ``estimate``: :func:`monitor.capacity.estimate`, with
    all the caller knows; ``opened``: the same with every date on sale. When it fails the answer is DEGRADED and says so: a
    watch is not refused for it, and not promised anything."""
    running = [m for m in running if m.is_running(at)]
    others = [m for m in running if m.id != proposed.id]
    beside, what = fingerprint(running, at, but=proposed.id), _digest(_bears(proposed))
    if proposed.movie.platform != "bookmyshow":
        return Assessment(Verdict.SUPPORTED, beside=beside, proposal=what)       # takes nothing of the limit
    less_than_now = any(_asks_less(m, proposed) for m in running)
    if too_much := reads.too_large(proposed, resolve=resolve):
        # It cannot be checked as it is either; asking for less is not refused.
        return Assessment(Verdict.DEGRADED if less_than_now else Verdict.UNSUPPORTED, (
            f"a single check of it needs {too_much} requests, more than may ever be sent at once",), beside=beside,
            proposal=what)
    try:
        before, after = estimate(running), estimate([*others, proposed])
        verdict, why = judge(after, name=name, mine=proposed.id)
        less = harmed(before, after, but=proposed.id)
        then = opened([*others, proposed]) if opened is not None and verdict is not Verdict.UNSUPPORTED else after
        verdict, why = standing(after, then, name=name, mine=proposed.id)
        fresh = min((f for f in (_freshness(after)[1], _freshness(then)[1]) if f is not None), default=None)
        new = max(_until_read(after), _until_read(then))
    except Exception as exc:  # noqa: BLE001 - whatever it is: nothing is known then
        print(f"[admission] no estimate: {type(exc).__name__}", flush=True)
        return Assessment(Verdict.DEGRADED, ("what it would take could not be estimated just now",), beside=beside,
                          proposal=what, known=False)
    if verdict is Verdict.UNSUPPORTED and less_than_now:
        # Too much runs already, and this makes it less: never refused.
        verdict = Verdict.DEGRADED
    if less and verdict is Verdict.SUPPORTED:
        verdict, why = Verdict.DEGRADED, ("monitors that run already would get less than they do now",)
    careful, once = (expected(e.watches[proposed.id]) if proposed.id in e.watches else None for e in (after, then))
    return Assessment(verdict, why, careful, once if once != careful else None, fresh,
                      new, less, after.unsure, beside, what)


def _asks_less(was: Monitor, now: Monitor) -> bool:
    """Is ``now`` the watch ``was``, no more often and for nothing more? Told by
    what is asked, not by the estimate, which is unsteady when far too much
    runs."""
    return (was.id == now.id and was.movie.event_code == now.movie.event_code and now.interval_minutes >= was.interval_minutes
            and (not was.date_codes or bool(now.date_codes) and set(now.date_codes) <= set(was.date_codes))
            and {t.key for t in now.targets} <= {t.key for t in was.targets})


@dataclass(frozen=True)
class Alternative:
    text: str
    verdict: Verdict
    change: str                     # "interval", "dates", "both", "theatres", "share"


def alternatives(running: Iterable[Monitor], proposed: Monitor, assessed: Callable[[Monitor], Assessment],
                 intervals: Iterable[int], *, name: Callable[[str], str] = lambda _id: "a monitor", at: datetime,
                 most: int = 3) -> list[Alternative]:
    """What would do better than ``proposed``, each one tried out. Only said:
    nothing is chosen or changed for anybody."""
    now = assessed(proposed)
    rank = {Verdict.SUPPORTED: 0, Verdict.DEGRADED: 1, Verdict.UNSUPPORTED: 2}
    out: list[Alternative] = []

    def better(than: Assessment, new: Assessment) -> bool:
        return rank[new.verdict] < rank[than.verdict] or new.verdict is than.verdict is Verdict.DEGRADED and bool(
            than.harmed) and not new.harmed

    def attempt(change: str, text: str, watch: Monitor) -> bool:
        got = assessed(watch)
        if got.known and better(now, got):
            out.append(Alternative(text, got.verdict, change))
            return got.verdict is Verdict.SUPPORTED
        return False
    # The longest first: when that is no better, nothing in between is.
    longer = sorted(i for i in intervals if i > proposed.interval_minutes)
    best = None
    for minutes in [*longer[-1:], *longer[:-1]]:
        got = assessed(replace(proposed, interval_minutes=minutes))
        if not (got.known and better(now, got)):
            if best is None:
                break
            continue
        if best is None or rank[got.verdict] <= rank[best[1].verdict]:
            best = (minutes, got)
            if len(longer) > 1 and minutes != longer[-1]:
                break
    if best is not None:
        out.append(Alternative(f"check every {best[0]} minutes instead of {proposed.interval_minutes}", best[1].verdict,
                               "interval"))
    days = proposed.date_codes
    for keep in dict.fromkeys((1, len(days) - 1)) if len(days) > 1 else ():
        if not attempt("dates", f"watch {keep} show date{'s' if keep > 1 else ''} instead of {len(days)}",
                       replace(proposed, date_codes=days[:keep])) and keep == 1:
            break
    tried = [a for a in out if a.change == "dates"]
    if len(tried) == 2:                             # more dates, if they do as well
        out.remove(tried[0] if rank[tried[1].verdict] <= rank[tried[0].verdict] else tried[1])
    places = list(dict.fromkeys(t.venue_code for t in proposed.targets))
    formats = {t.fmt for t in proposed.targets}
    if len(formats) > 1:
        first = proposed.targets[0].fmt
        attempt("theatres", f"watch {first} only, instead of {len(formats)} formats",
                replace(proposed, targets=[t for t in proposed.targets if t.fmt == first]))
    elif len(places) > 1:
        attempt("theatres", "watch one theatre at a time",
                replace(proposed, targets=[t for t in proposed.targets if t.venue_code == places[0]]))
    if not out and longer and len(days) > 1:
        attempt("both", f"watch 1 show date and check every {longer[-1]} minutes",
                replace(proposed, date_codes=days[:1], interval_minutes=longer[-1]))
    same = [m for m in running if m.id != proposed.id and m.is_running(at) and m.movie.event_code == proposed.movie.event_code
            and m.movie.region_slug == proposed.movie.region_slug]
    if same:
        # Said, not tried: whether one of them can go only the person knows.
        out.append(Alternative(f"you watch this film already ({name(same[0].id)}, every {same[0].interval_minutes} minutes): "
                               "the same dates and interval would share most requests, and if it covers what you need, "
                               "this one is not needed", now.verdict, "share"))
    return out[:most]


def admit(running: Iterable[Monitor], proposed: Monitor, decided: Assessment | None, yes: str, at: datetime) -> None:
    """The gate, at the moment of writing; raises :class:`NotAdmitted`.
    ``yes``: the :attr:`Assessment.key` the person agreed to, if any."""
    if decided is None:
        raise NotAdmitted("Not saved: it was not estimated what this monitor would take. Please try again.")
    if decided.proposal != _digest(_bears(proposed)) or decided.beside != fingerprint(running, at, but=proposed.id):
        raise Changed()
    if not decided.allowed:
        raise NotAdmitted(f"Not saved: {'; '.join(decided.why)}. Nothing was changed.")
    if decided.asks and yes != decided.key:
        raise NotAdmitted("Not saved: please confirm first that you accept what to expect from this monitor.")


__all__ = ["Alternative", "Assessment", "Changed", "ERROR", "Expected", "HARDLY", "Harm", "NotAdmitted", "TARGETS", "Targets",
           "Verdict", "admit", "alternatives", "assess", "expected", "fingerprint", "harmed", "judge", "standing"]
