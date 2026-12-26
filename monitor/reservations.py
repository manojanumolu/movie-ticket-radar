"""Room for everybody's monitors together, given out once.

An account sees its own monitors only, and so does the decision before one is
saved (``monitor.admission``). Two accounts could each be told that there is
room, and both take the same. The worker sees all monitors, is one at a time
and writes where no account can: here it decides a second time, for all of
them, before a monitor is checked at all.

* A monitor that runs has a **reservation**, in one worker-only document
  (:data:`DOC`), written in a transaction. What is reserved is not given to
  anybody else.
* A new one, one started again, or one that asks for more than is reserved
  for it, is played through beside all that is reserved. It gets a reservation
  unless it, or another account's monitor that is served as declared, would
  not be. Its own account was asked about less for its own monitors; the
  others were not.
* Without one it **waits**: nothing is requested for it, its owner is told so,
  and it is looked at again when anything changes, and every ten minutes. One
  that only wants a shorter interval goes on at the one it has.
* A reservation ends with the monitor: stopped, expired or deleted, whatever
  the way. Nothing has to be given back, so nothing can be left behind by a
  worker that died.
* When the document cannot be read or written, or there is no estimate, nobody
  new is let in. Those that have a reservation go on.

The owner is told that there is no room for now, never whose monitors take it
or what they watch. Nothing here sends a request.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable, Mapping

from config.timezone import parse_iso, to_iso
from monitor import admission, capacity, reads
from monitor.capacity import Estimate, WatchPace
from monitor.models import Monitor

DOC = "monitor_reservations"
#: Looked at again after this, though nothing changed.
AGAIN = timedelta(minutes=10)
#: New ones worked out in one tick; the others wait for the next. An estimate
#: takes a second or two, and the checks that are due come first.
AT_ONCE = 5
#: A reservation this young of a monitor this worker does not know: another
#: worker, that read the monitors later, has just given it. It is kept, and
#: nobody new is let in beside what cannot be estimated.
YOUNG = timedelta(minutes=2)
#: Another worker wrote in between: decided again on what it wrote, so often.
ATTEMPTS = 3

NO_ROOM = "Other monitors use the requests there are. This one starts by itself as soon as there is room."
UNVERIFIED = "It could not be made sure that there is room for it. This is tried again."
SLOWER = "Checked at its former interval for now: other monitors use the requests there are."
#: Not worked out yet; not told to anybody.
NEXT = ""


@dataclass(frozen=True)
class Given:
    """What came of it for one tick."""

    #: Not to be checked now: id -> why, for its owner.
    waits: Mapping[str, str] = field(default_factory=dict)
    #: Checked at this interval, not the shorter one wanted: id -> minutes.
    at_most: Mapping[str, int] = field(default_factory=dict)
    #: Decided in this very tick, not remembered: worth writing down.
    fresh: bool = False
    #: Who has a reservation.
    let_in: frozenset[str] = frozenset()
    #: Everybody that asked was looked at.
    whole: bool = True


class _Changed(Exception):
    """The document is no longer the one that was decided on."""


#: The last decision of this process: (what it was made for, when, what).
_last: tuple[str, datetime, Given] | None = None


#: Whether one fits beside the others, by all that the answer rests on: asked
#: again every ten minutes, mostly about the very same.
_answers: dict[str, bool] = {}


def reset() -> None:
    global _last
    _last = None
    _answers.clear()


def _bears(m: Monitor) -> str:
    return admission._digest([x for x in admission._bears(m) if x != m.interval_minutes])


def _of(running: Iterable[Monitor]) -> str:
    return admission._digest(sorted([m.id, m.interval_minutes, _bears(m), len(m.movie.variants)] for m in running))


def remembered(running: Iterable[Monitor], at: datetime) -> Given | None:
    """The last decision, while it still stands for just these monitors."""
    if _last is None or _last[0] != _of(m for m in running if m.movie.platform == "bookmyshow"):
        return None
    when, given = _last[1], _last[2]
    return replace(given, fresh=False) if timedelta(0) <= at - when < AGAIN else None


def _parse(raw: Any) -> tuple[dict[str, dict], dict[str, str]]:
    """``(reservations, since when who waits)``; raises when damaged."""
    if raw is None:
        return {}, {}
    held, waiting = raw["held"], raw["waiting"]
    for entry in held.values():
        if type(entry["minutes"]) is not int or not isinstance(entry["bears"], str) or parse_iso(entry["at"]) is None:
            raise ValueError("a reservation is damaged")
    if any(parse_iso(since) is None for since in waiting.values()):
        raise ValueError("a waiting time is damaged")
    return {str(k): dict(v) for k, v in held.items()}, {str(k): str(v) for k, v in waiting.items()}


def _served(p: WatchPace) -> bool:
    """Within what is declared, by the estimate's plain numbers."""
    t = admission.TARGETS
    return (p.minutes <= t.slower * p.asked + 0.3 and p.partial_percent <= t.partial
            and p.whole_every <= max(t.whole, 2 * p.asked))


def _fits(before: Estimate, after: Estimate, new: Monitor, owners: Mapping[str, str]) -> bool:
    if admission.judge(after)[0] is admission.Verdict.UNSUPPORTED:
        return False
    return not any(owners.get(i) != new.owner_uid and _served(p) and i in after.watches and not _served(after.watches[i])
                   for i, p in before.watches.items() if i != new.id)


def _adds_nothing(reserved: list[Monitor], new: Monitor, resolve: reads.Resolve | None) -> bool:
    """Is all it reads read as often already, for the others?"""
    def parts(monitors):
        return reads._parts_of(reads.group_for_fetch(monitors, resolve=resolve), None)
    have, want = parts(reserved), parts([new])
    whole = {(m.movie.region_slug, m.movie.event_code) for m in reserved}
    return (new.movie.region_slug, new.movie.event_code) in whole and all(
        key in have and have[key] <= minutes for key, minutes in want.items())


def decide(running: Iterable[Monitor], checked: Callable[[Monitor], bool], at: datetime, store, *,
           ran: Callable[[Monitor], bool] | None = None, present: Iterable[str] = (), resolve: reads.Resolve | None = None, fails: float = 0.0,
           shut: capacity.Shut = lambda _code, _day: False, write: bool = True) -> Given:
    """For all the monitors that run. ``checked``: was it checked of late?
    Asked only by a new process that cannot read the document. ``ran``: was
    it ever checked and not told to wait? Asked only where there is no
    document yet: what ran before reservations were kept goes on, also after
    a long pause. ``present``: the IDs of all that are stored as running,
    also those not checked this tick for another reason; theirs are kept."""
    global _last
    running = [m for m in running if m.movie.platform == "bookmyshow" and m.is_running(at)]
    known = remembered(running, at)
    if known is not None:
        return known
    given = None
    for _ in range(ATTEMPTS):
        try:
            given = _decide(running, ran or checked, at, store, {*present, *(m.id for m in running)}, resolve, fails, shut, write)
            break
        except _Changed:
            continue
        except Exception as exc:  # noqa: BLE001 - whatever it is, nobody new is let in on it
            print(f"::warning::room for new monitors could not be decided ({type(exc).__name__}); none starts now", flush=True)
            break
    if given is None:
        # Who is known to have been let in goes on, and nobody else.
        before = _last[2] if _last is not None else None
        go_on = frozenset(m.id for m in running if (m.id in before.let_in if before is not None else checked(m)))
        return Given({m.id: UNVERIFIED for m in running if m.id not in go_on},
                     {i: n for i, n in before.at_most.items() if i in go_on} if before is not None else {}, True, go_on)
    if not write:
        return given                        # a dry run: nothing is stored, so nothing is remembered as if it were
    # One that was not looked at is, in the next tick.
    _last = (_of(running) if given.whole else "", at, given)
    return given


def _decide(running: list[Monitor], ran, at: datetime, store, present: set[str], resolve, fails: float, shut,
            write: bool) -> Given:
    raw = store.load_worker_doc_strict(DOC)
    held, waiting = _parse(raw)
    if raw is None:
        held = {m.id: {"minutes": m.interval_minutes, "bears": _bears(m), "at": to_iso(at)} for m in running if ran(m)}
    held = {i: r for i, r in held.items() if i in present or abs(at - parse_iso(r["at"])) <= YOUNG}
    unknown = any(i not in present for i in held)
    waiting = {i: since for i, since in waiting.items() if i in present}
    by_id = {m.id: m for m in running}
    asks: list[Monitor] = []
    for m in running:
        r = held.get(m.id)
        if r is not None and r["bears"] != _bears(m):
            del held[m.id]                                  # another watch under the same ID
            r = None
        if r is None or m.interval_minutes < r["minutes"]:
            asks.append(m)
        elif m.interval_minutes > r["minutes"]:
            r["minutes"] = m.interval_minutes               # it asks for less: the rest is free
    # Whoever waits longest first; those that come at once, by when they were made.
    asks.sort(key=lambda m: (waiting.get(m.id, to_iso(at)), m.created_at, m.id))
    owners = {m.id: m.owner_uid for m in running}
    parts = capacity.catalogue_parts() if asks else None

    def reserved() -> list[Monitor]:
        return [replace(by_id[i], interval_minutes=r["minutes"]) for i, r in held.items() if i in by_id]

    def estimate(monitors: list[Monitor]) -> Estimate:
        return capacity.estimate(monitors, at, resolve=resolve, catalogue_parts=parts, fails=fails, shut=shut)

    worked = 0

    def fits(others: list[Monitor], m: Monitor) -> bool:
        nonlocal worked
        films = {o.id: resolve(o.movie) if resolve is not None else o.movie for o in (*others, m)}
        key = admission._digest([
            sorted([o.id, o.owner_uid, o.interval_minutes, _bears(o)] for o in others), m.id, m.interval_minutes, _bears(m),
            sorted([i, *f.variant_codes] for i, f in films.items()), parts, round(fails, 1),
            sorted([c, d] for o in (*others, m) for c in (films[o.id].event_code, *films[o.id].variant_codes)
                   for d in o.date_codes if shut(c, d))])
        if key not in _answers:
            worked += 1
            while len(_answers) >= 256:
                _answers.pop(next(iter(_answers)))
            _answers[key] = _fits(estimate(others), estimate([*(o for o in others if o.id != m.id), m]), m, owners)
        return _answers[key]
    waits, at_most, whole = {}, {}, True
    for m in asks:
        why = ""
        if reads.too_large(m, resolve=resolve):
            held.pop(m.id, None)                            # never read, and told so (``reads.too_large``): it takes no room
            waiting.pop(m.id, None)
            continue
        if not _adds_nothing([o for o in reserved() if o.id != m.id], m, resolve):
            if worked >= AT_ONCE or unknown:
                whole = False                               # in the next tick; one that has room goes on as it is
                waiting.setdefault(m.id, to_iso(at))
                if m.id in held:
                    at_most[m.id] = held[m.id]["minutes"]
                else:
                    waits[m.id] = NEXT
                continue
            else:
                why = "" if fits(reserved(), m) else NO_ROOM
        if not why:
            held[m.id] = {"minutes": m.interval_minutes, "bears": _bears(m), "at": to_iso(at)}
            waiting.pop(m.id, None)
        elif m.id in held:
            at_most[m.id] = held[m.id]["minutes"]
            waiting.setdefault(m.id, to_iso(at))
        else:
            waits[m.id] = why
            waiting.setdefault(m.id, to_iso(at))
    new = {"held": held, "waiting": {i: s for i, s in waiting.items() if i in waits or i in at_most or i not in by_id}}
    if write and new != raw:
        def change(current):
            if current != raw:
                raise _Changed()
            return new
        store.update_worker_doc(DOC, change)
    return Given(waits, at_most, True, frozenset(i for i in held if i in by_id), whole)


__all__ = ["AGAIN", "DOC", "Given", "decide", "remembered", "reset"]
