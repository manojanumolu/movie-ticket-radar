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


def _smaller(group: SharedFetch) -> SharedFetch:
    movie = _without_exclusive(group.movie)
    return replace(group, movie=movie, key=fetch_identity(movie, group.date_codes), narrowed=True)


def _on_sale(monitor: Monitor, state: Mapping) -> bool:
    ms = state.get(monitor.id)
    return ms is not None and any(s.availability is Availability.AVAILABLE for s in ms.targets.values())


def split(group: SharedFetch, room: int = CAP, state: Mapping | None = None) -> list[SharedFetch]:
    """The group as it can be read with ``room`` requests. When the whole
    family does not fit but the smaller read does, the watches it can answer
    get that read, and the others, if any, keep the whole one: a watch that
    cannot be read now never holds back one that can. Else the group itself.

    ``state``: also leave a watch that has seen tickets with the whole read.
    Needed only where the next runner may read it whole again: the smaller
    read could miss them, and the next whole one would report them anew."""
    if group.movie.platform != "bookmyshow" or group.narrowed or group.key.request_count <= room:
        return [group]
    able = [m for m in group.monitors if _could_narrow(replace(group, monitors=[m]))
            and not (state is not None and _on_sale(m, state))]
    if not able or (small := _smaller(replace(group, monitors=able))).key.request_count > room:
        return [group]
    rest = [m for m in group.monitors if m not in able]
    return [small, *([replace(group, monitors=rest)] if rest else [])]


def plan(groups: Iterable[SharedFetch]) -> list[SharedFetch]:
    """The reads as any runner could make them (:func:`split`): for every
    check, a forced or targeted one too."""
    return [part for group in groups for part in split(group)]


def too_large(monitor: Monitor, *, resolve: Callable[[MovieRef], MovieRef] | None = None) -> int:
    """The requests one check of this monitor takes when that is more than a
    runner may ever send, so that it can never be checked; else 0."""
    if monitor.movie.platform != "bookmyshow":
        return 0
    group = group_for_fetch([monitor], resolve=resolve)[0]
    cost = group.key.request_count
    return cost if cost > CAP and not split(group)[0].narrowed else 0


def narrowed(group: SharedFetch, state: Mapping, at: datetime) -> SharedFetch:
    """The group with the events that cannot carry what it waits for left
    out, or the group itself when this check must read the whole family."""
    if group.key.request_count > CAP:
        return split(group)[0] if _could_narrow(group) else group
    if group.narrowed or not _could_narrow(group) or not all(_settled(m, state.get(m.id)) for m in group.monitors):
        return group
    if any(_hour(state[m.id].last_check_at.astimezone(at.tzinfo)) != _hour(at) for m in group.monitors):
        return group
    return _smaller(group)


def _due_times(monitor: Monitor, last: datetime | None, at: datetime, end: datetime) -> Iterable[datetime]:
    step = timedelta(minutes=max(1, monitor.interval_minutes))
    moment = at if last is None else max(at, last + step)
    end = min(end, monitor.monitor_until)
    while moment < end:
        yield moment
        moment += step


def segment_reads(monitors: Sequence[Monitor], state: Mapping, at: datetime, end: datetime, *,
                  resolve: Callable[[MovieRef], MovieRef] | None = None) -> list[tuple[int, ...]]:
    """The showtime reads ``monitors`` will ask for from ``at`` until
    ``end``: for each, the requests it is expected to take, then any other
    size it may turn out to have.

    Never fewer than they send while nothing changes: checks run a little
    after they fall due, never before, and only monitors due at the very same
    moment are counted as sharing a read."""
    out = []
    for group in plan(group_for_fetch(monitors, resolve=resolve)):
        full = group.key.request_count
        if group.movie.platform == "bookmyshow" and full > CAP:
            continue                            # never begun: nothing is kept for it
        last = {m.id: getattr(state.get(m.id), "last_check_at", None) for m in group.monitors}
        due: dict[datetime, list[str]] = {}
        for m in group.monitors:
            for moment in _due_times(m, last[m.id], at, end):
                due.setdefault(moment, []).append(m.id)
        alone = {m.id: replace(group, monitors=[m]) for m in group.monitors}
        could = {i for i, g in alone.items() if not group.narrowed and _could_narrow(g)}
        may = {i for i in could if _settled(alone[i].monitors[0], state.get(i))}
        small = _smaller(group).key.request_count if could else full
        for moment in sorted(due):
            # As ``narrowed`` decides it: by each monitor due then.
            whole = any(i not in may or last[i] is None or _hour(last[i].astimezone(moment.tzinfo)) != _hour(moment)
                        for i in due[moment])
            sizes = (full, small) if whole else (small, full)
            out.append(sizes if could.intersection(due[moment]) else (full,))
            last.update(dict.fromkeys(due[moment], moment))
    return out


def segment_need(monitors: Sequence[Monitor], state: Mapping, at: datetime, end: datetime, *,
                 resolve: Callable[[MovieRef], MovieRef] | None = None) -> int:
    """Showtime requests ``monitors`` will ask for from ``at`` until ``end``."""
    return sum(sizes[0] for sizes in segment_reads(monitors, state, at, end, resolve=resolve))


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


__all__ = ["EXCLUSIVE", "expected_minutes", "narrowed", "plan", "segment_need", "segment_reads", "split", "too_large"]
