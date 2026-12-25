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
* **Which events, when one is named for the screen** (:func:`aimed`). Where
  the film has an event BookMyShow itself labels "Dolby Cinema …", a check
  that waits only for Dolby Cinema reads *that* event, and every other event
  of the film once per runner. The label is only where to look first. What
  the reads showed decides the rest (:func:`learn`): an event found to hold
  Dolby Cinema shows is read every time too, one not read yet on this runner
  is read next, and until every event has been read a check may report
  tickets but never "not available". No event code or film is named here.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from typing import Callable, Iterable, Mapping, Sequence

from monitor.allowance import CAP
from monitor.models import Availability, Monitor, MovieRef, ReadFailure, Snapshot, normalise_format
from monitor.sharing import SharedFetch, fetch_identity, group_for_fetch

#: Event names that sell one screen type only, squashed (``normalise_format``).
EXCLUSIVE = ("4dx", "epiq", "hdrbybarco")
#: The screen a watch must be for, for those events to be left out.
WANTED = "dolbycinema"
#: How long "this event was read and held no such show" is relied on. A
#: runner's segment is 50 minutes, and the next one starts with no record.
RELIED_ON = timedelta(hours=1)
#: Why an event this check left out counts as unread (``ReadFailure.message``).
UNREAD = "not read yet on this run"


def _exclusive(label: str) -> bool:
    name = normalise_format(label)
    return any(x in name for x in EXCLUSIVE) and "dolby" not in name


def exact(monitor: Monitor) -> bool:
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
            and all(exact(m) for m in group.monitors))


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


def film_key(group: SharedFetch) -> str:
    """The film and dates a group reads, whichever of its events it asks."""
    key = (group.whole or group).key
    return f"{key.region_slug}:{key.event_code}:{','.join(key.date_codes)}"


def _labels(movie: MovieRef) -> dict[str, str]:
    """Every event of the film with BookMyShow's name for it; its own has none."""
    names = dict(movie.variants)
    return {movie.event_code: "", **{code: names.get(code, "") for code in movie.variant_codes}}


def _named(labels: Mapping[str, str]) -> list[str]:
    return [code for code, label in labels.items() if WANTED in normalise_format(label)]


def _relied_on(record: Mapping, at: datetime) -> set[str]:
    return {code for code, when in record.get("read", {}).items()
            if at - datetime.fromisoformat(when) < RELIED_ON}


def aimed(group: SharedFetch, seen: Mapping[str, Mapping] | None, at: datetime,
          room: int = CAP) -> SharedFetch | None:
    """The read of the events that hold Dolby Cinema shows, plus those this
    runner has not read yet, as far as ``room`` goes. ``seen``: what it has
    read (``allowance.events``). None when that cannot be decided here: no
    record is kept, someone waits for another screen, no event of the film is
    named for Dolby Cinema, or not even those events fit."""
    if seen is None or group.movie.platform != "bookmyshow" or not all(exact(m) for m in group.monitors):
        return None
    movie, record = group.movie, seen.get(film_key(group), {})
    labels, gone = _labels(movie), set(record.get("gone", ()))
    named = _named(labels)
    home = [c for c in labels if c not in gone and (c in named or c in record.get("home", ()))]
    dates = max(1, len(group.key.date_codes))
    if not named or not home or group.key.request_count > CAP or len(home) * dates > room:
        return None
    read = _relied_on(record, at)
    rest = [c for c in labels if c not in home and c not in read and c not in gone]
    rest.sort(key=lambda c: _exclusive(labels[c]))              # the likelier ones first
    codes = {*home, *rest[:room // dates - len(home)]}
    if movie.event_code not in codes and not all(labels[c] for c in codes):
        return None                                             # a nameless event: whose show is whose?
    if len(codes) == len(labels):
        return group
    first, *others = [c for c in labels if c in codes]
    small = replace(movie, event_code=first, variants=tuple((c, labels[c]) for c in others))
    return replace(group, movie=small, key=fetch_identity(small, group.date_codes), narrowed=True, whole=group)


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

    An event of the film that this runner has not read is added to the
    answer as unread, so that no "not available" is concluded from it. That
    includes every other event when the shows a theatre had are no longer
    where they were: they may have moved, and the next check reads them all.
    ``gone``: BookMyShow answered that the event asked does not exist. Said
    twice, every other event is read again."""
    film = (group.whole or group).movie
    labels = _labels(film)
    if seen is None or film.platform != "bookmyshow" or not _named(labels):
        return snapshot, None
    record, asked = seen.get(film_key(group), {}), set(_labels(group.movie))
    if snapshot is None:
        if not gone or group.whole is None:
            return None, None
        code = group.movie.event_code
        if code not in record.get("missing", ()):               # one 404 may be a slip: ask it once more
            return None, {**record, "missing": sorted({*record.get("missing", ()), code})}
        return None, {**record, "read": {}, "gone": sorted({*record.get("gone", ()), code})}
    if group.whole is not None:
        snapshot = _own_labels(group, snapshot)

    from platforms.bookmyshow import clean_format

    answered = asked - {f.event_code for f in snapshot.failures}
    held = [s for s in snapshot.showtimes if any(WANTED in normalise_format(x) for x in s.format_labels)]
    events = {s.event_format for s in held}
    home = {c for c in asked if clean_format(labels.get(c, "")) in events}
    #: Requests of this read that are not made again at every check.
    once = (len([c for c in asked if c not in home and c not in _named(labels)]) * max(1, len(group.date_codes))
            if all(exact(m) for m in group.monitors) else 0)
    had = set(record.get("had", ()))
    has = {s.venue_code for s in held if not group.date_codes or s.date_code in group.date_codes}
    read = {c: when for c, when in record.get("read", {}).items() if c in _relied_on(record, at)}
    if answered == asked and had - has:
        read = {}
    read.update(dict.fromkeys(answered, at.isoformat()))
    record = {"read": read, "gone": record.get("gone", []),
              "missing": sorted(set(record.get("missing", ())) - answered),
              "home": sorted((set(record.get("home", ())) - answered) | home),
              "had": sorted(has if answered == asked else had | has),
              "once": record.get("once", 0) + once,
              "venues": sorted({*record.get("venues", ()), *(v.code for v in snapshot.venues)})}
    unread = [c for c in labels if c not in read and c not in asked and c not in record["gone"]]
    failures = [ReadFailure(c, d, UNREAD, label=labels[c]) for c in unread for d in group.date_codes or [""]]
    return (replace(snapshot, failures=[*snapshot.failures, *failures]) if failures else snapshot), record


def _due_times(monitor: Monitor, last: datetime | None, at: datetime, end: datetime) -> Iterable[datetime]:
    step = timedelta(minutes=max(1, monitor.interval_minutes))
    moment = at if last is None else max(at, last + step)
    end = min(end, monitor.monitor_until)
    while moment < end:
        yield moment
        moment += step


class _Aimed(tuple):
    """The sizes of an :func:`aimed` read: expected, least, whole."""

    @property
    def once(self) -> int:
        return self[0] - min(self)


def segment_reads(monitors: Sequence[Monitor], state: Mapping, at: datetime, end: datetime, *,
                  resolve: Callable[[MovieRef], MovieRef] | None = None,
                  seen: Mapping[str, Mapping] | None = None) -> list[tuple[int, ...]]:
    """The showtime reads ``monitors`` will ask for from ``at`` until
    ``end``: for each, the requests it is expected to take, then any other
    size it may turn out to have.

    Never fewer than they send while nothing changes: checks run a little
    after they fall due, never before, and only monitors due at the very same
    moment are counted as sharing a read. ``seen``: as for :func:`aimed`."""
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
        known = None if seen is None else {film_key(group): dict(seen.get(film_key(group), {}))}
        for moment in sorted(due):
            aim = aimed(replace(group, monitors=[alone[i].monitors[0] for i in due[moment]]), known, moment)
            if known is not None:
                done = dict.fromkeys(_labels((aim or group).movie), moment.isoformat())
                record = known[film_key(group)]
                record["read"] = {**record.get("read", {}), **done}
            if aim is not None:
                least = aimed(replace(group, monitors=aim.monitors), known, moment)
                out.append(_Aimed(dict.fromkeys((aim.key.request_count, least.key.request_count, full))))
                last.update(dict.fromkeys(due[moment], moment))
                continue
            # As ``narrowed`` decides it: by each monitor due then.
            whole = any(i not in may or last[i] is None or _hour(last[i].astimezone(moment.tzinfo)) != _hour(moment)
                        for i in due[moment])
            sizes = (full, small) if whole else (small, full)
            out.append(sizes if could.intersection(due[moment]) else (full,))
            last.update(dict.fromkeys(due[moment], moment))
    return out


def segment_need(monitors: Sequence[Monitor], state: Mapping, at: datetime, end: datetime, *,
                 resolve: Callable[[MovieRef], MovieRef] | None = None,
                 seen: Mapping[str, Mapping] | None = None) -> int:
    """Showtime requests ``monitors`` will ask for from ``at`` until ``end``."""
    return sum(sizes[0] for sizes in segment_reads(monitors, state, at, end, resolve=resolve, seen=seen))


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
    sizes = segment_reads(steady, {}, at, end, resolve=resolve, seen={})
    need = sum(size[0] for size in sizes)
    if need <= allowance.CAP:
        return None
    first = segment_need(steady, {}, at, at + timedelta(minutes=1), resolve=resolve, seen={})
    if first >= allowance.CAP:                  # one check of each takes more than one runner
        return round(allowance.WINDOW.total_seconds() / 60 * first / allowance.CAP)
    # As ``allowance.pace`` spreads them: what is read once per runner first.
    once = sum(size.once for size in sizes if isinstance(size, _Aimed))
    return round(monitor.interval_minutes * (need - once) / (allowance.CAP - once))


__all__ = ["EXCLUSIVE", "UNREAD", "aimed", "exact", "expected_minutes", "film_key", "learn", "narrowed", "plan", "segment_need", "segment_reads", "split", "too_large"]
