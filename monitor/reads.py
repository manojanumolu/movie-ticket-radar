"""Which showtime requests the running monitors need, and how many.

One request is one event on one date, and one runner may send only
``allowance.CAP`` of them. Two things decide what the monitors take:

* **How many a segment needs** (:func:`segment_need`). Monitors on the same
  listing that fall due together share one read, a monitor stops at its end
  time, and one checked four minutes ago is not due now. Counting each
  monitor on its own, from the start of the segment, kept requests from the
  catalogue that no monitor would ever send.
* **Which events a check reads** (:func:`narrowed`). BookMyShow sells some
  premium screens as events of their own: an event named 4DX, EPIQ or HDR By
  Barco lists that screen's shows and no other's (so did all 136 revisions
  of ``data/showtimes.json`` up to 24 Dec 2026). A check that waits only for
  Dolby Cinema leaves those out — except on the first check of each clock
  hour, which always reads the whole family. Every other event is read every
  time: the film's own, 3D, Infinity Vision, Dolby, and any name not known
  here. Nothing is left out for a monitor never checked, or one whose seats
  are on sale.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from typing import Callable, Iterable, Mapping, Sequence

from monitor.allowance import CAP
from monitor.models import Availability, Monitor, MovieRef, normalise_format
from monitor.sharing import SharedFetch, fetch_identity, group_for_fetch

#: Event names that sell one screen type only, squashed (``normalise_format``).
EXCLUSIVE = ("4dx", "epiq", "hdrbybarco")
#: The screen a watch must be for, for those events to be left out.
WANTED = "dolbycinema"


def _exclusive(label: str) -> bool:
    name = normalise_format(label)
    return any(x in name for x in EXCLUSIVE) and "dolby" not in name


def _exact(monitor: Monitor) -> bool:
    """Is every theatre watched for Dolby Cinema, and by that name alone?"""
    from config.theatre_capabilities import format_aliases

    return bool(monitor.targets) and all(
        normalise_format(t.fmt).startswith(WANTED) and not format_aliases(t.venue_code, t.fmt)
        for t in monitor.targets)


def _hour(moment: datetime) -> datetime:
    return moment.replace(minute=0, second=0, microsecond=0)


def _settled(monitor: Monitor, state) -> bool:
    """Has this monitor an answer for every theatre, none of them "on sale"?"""
    if state is None or state.last_check_at is None or state.last_success_at != state.last_check_at:
        return False
    seen = [state.targets.get(t.key) for t in monitor.targets]
    return all(s is not None and s.availability.is_answer and s.availability is not Availability.AVAILABLE
               for s in seen)


def _without_exclusive(movie: MovieRef) -> MovieRef:
    return replace(movie, variants=tuple(v for v in movie.variants if not _exclusive(v[1])))


def _could_narrow(group: SharedFetch) -> bool:
    return (group.movie.platform == "bookmyshow" and any(_exclusive(v[1]) for v in group.movie.variants)
            and all(_exact(m) for m in group.monitors))


def _may_narrow(group: SharedFetch, state: Mapping) -> bool:
    return _could_narrow(group) and all(_settled(m, state.get(m.id)) for m in group.monitors)


def _never_whole(group: SharedFetch) -> bool:
    """More than any runner may send, but not without those events: then the
    smaller read is the only one there can be."""
    return (group.key.request_count > CAP and _could_narrow(group)
            and fetch_identity(_without_exclusive(group.movie), group.date_codes).request_count <= CAP)


def too_large(monitor: Monitor, *, resolve: Callable[[MovieRef], MovieRef] | None = None) -> int:
    """The requests one check of this monitor takes when that is more than a
    runner may ever send, so that it can never be checked; else 0."""
    if monitor.movie.platform != "bookmyshow":
        return 0
    group = group_for_fetch([monitor], resolve=resolve)[0]
    cost = group.key.request_count
    return cost if cost > CAP and not _never_whole(group) else 0


def narrowed(group: SharedFetch, state: Mapping, at: datetime) -> SharedFetch:
    """The group with the events that cannot carry what it waits for left
    out, or the group itself when this check must read the whole family."""
    never_whole = _never_whole(group)
    if not never_whole and not _may_narrow(group, state):
        return group
    if not never_whole and any(_hour(state[m.id].last_check_at.astimezone(at.tzinfo)) != _hour(at) for m in group.monitors):
        return group
    movie = _without_exclusive(group.movie)
    return replace(group, movie=movie, key=fetch_identity(movie, group.date_codes), narrowed=True)


def _due_times(monitor: Monitor, last: datetime | None, at: datetime, end: datetime) -> Iterable[datetime]:
    step = timedelta(minutes=max(1, monitor.interval_minutes))
    moment = at if last is None else max(at, last + step)
    end = min(end, monitor.monitor_until)
    while moment < end:
        yield moment
        moment += step


def segment_need(monitors: Sequence[Monitor], state: Mapping, at: datetime, end: datetime, *,
                 resolve: Callable[[MovieRef], MovieRef] | None = None) -> int:
    """Showtime requests ``monitors`` will ask for from ``at`` until ``end``.

    Never fewer than they send while nothing changes: checks run a little
    after they fall due, never before, and only monitors due at the very same
    moment are counted as sharing a read."""
    total = 0
    for group in group_for_fetch(monitors, resolve=resolve):
        last = {m.id: getattr(state.get(m.id), "last_check_at", None) for m in group.monitors}
        due: dict[datetime, list[str]] = {}
        for m in group.monitors:
            for moment in _due_times(m, last[m.id], at, end):
                due.setdefault(moment, []).append(m.id)
        full = group.key.request_count
        if _never_whole(group):
            full = fetch_identity(_without_exclusive(group.movie), group.date_codes).request_count
        elif full > CAP:
            continue                            # never begun: nothing is kept for it
        small = (fetch_identity(_without_exclusive(group.movie), group.date_codes).request_count
                 if _may_narrow(group, state) else full)
        for moment in sorted(due):
            # As ``narrowed`` decides it: by each monitor due then.
            whole = any(last[i] is None or _hour(last[i].astimezone(moment.tzinfo)) != _hour(moment)
                        for i in due[moment])
            total += full if whole else small
            last.update(dict.fromkeys(due[moment], moment))
    return total


def expected_minutes(monitor: Monitor, others: Iterable[Monitor], at: datetime, *,
                     resolve: Callable[[MovieRef], MovieRef] | None = None) -> int | None:
    """About how often ``monitor`` can really be checked beside ``others``,
    when that is noticeably less often than its interval; None when it fits.

    One runner sends at most ``allowance.CAP`` showtime requests in
    ``allowance.WINDOW``, and monitors that ask for more are spread over it
    (``allowance.pace``). An estimate from what the caller can see: another
    account's monitors would make it longer, a narrowed check shorter."""
    from monitor import allowance

    if monitor.movie.platform != "bookmyshow":
        return None
    running = [m for m in others if m.id != monitor.id and m.movie.platform == "bookmyshow" and m.is_running(at)]
    end = at + allowance.WINDOW
    steady = [replace(m, monitor_until=max(m.monitor_until, end)) for m in (monitor, *running)]
    need = segment_need(steady, {}, at, end, resolve=resolve)
    if need <= allowance.CAP:
        return None
    return round(monitor.interval_minutes * need / allowance.CAP)


__all__ = ["EXCLUSIVE", "expected_minutes", "narrowed", "segment_need", "too_large"]
