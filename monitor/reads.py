"""What one check read of a film.

BookMyShow sells one film as several events (its own, 3D, "Dolby Cinema 3D",
"HDR By Barco"…), and one request answers for one event on one date. A check
reads **every event on every date it watches**, as the original worker did: no
event waits for a later check, and none is guessed from an earlier one.

What is left here says how much of that was answered, for the owner's page.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime

from monitor.models import ReadFailure, Snapshot
from monitor.sharing import SharedFetch

#: Why an event counts as unread although it was asked (``ReadFailure.message``).
UNREAD = "gone at one check only, asked again at the next"

#: ``{film and versions: (versions not found, versions and dates with shows)}``
#: at this process's last read of it.
_last: dict[tuple, tuple[frozenset[str], frozenset[tuple[str, str]]]] = {}


def film_key(group: SharedFetch) -> str:
    """The film and dates a group reads."""
    key = group.key
    return f"{key.region_slug}:{key.event_code}:{','.join(key.date_codes)}"


def doubt_one_slip(group: SharedFetch, snapshot: Snapshot) -> Snapshot:
    """One of a film's versions that had shows and answers without any, or with
    HTTP 404, may only have slipped once: that must not turn "on sale" into
    "not available" and back into a second alert. The first time it counts as
    not read, the second in a row as said."""
    from platforms.bookmyshow import clean_format

    labels, days = _labels(group), _days(group)
    key = (film_key(group), tuple(labels))
    formats = {(s.event_format, s.date_code) for s in snapshot.showtimes}
    shown = frozenset((code, day) for code, label in labels.items() for day in days if any(
        f == clean_format(label) and day in ("", d) for f, d in formats))
    missing, unanswered = frozenset(snapshot.missing), _unanswered(group, snapshot)
    missing_before, shown_before = _last.get(key, (frozenset(), frozenset()))
    slips = {(code, day) for code in missing - missing_before for day in days} | {
        part for part in shown_before - shown - unanswered if part[0] not in missing and len(labels) > 1}
    _last[key] = missing, shown | (shown_before & unanswered)
    if not slips:
        return snapshot
    return replace(snapshot, failures=[*snapshot.failures, *(
        ReadFailure(code, day, UNREAD, label=labels.get(code, "")) for code, day in sorted(slips - unanswered))])


def _labels(group: SharedFetch) -> dict[str, str]:
    names = dict(group.movie.variants)
    return {group.movie.event_code: "", **{code: names.get(code, "") for code in group.movie.variant_codes}}


def _days(group: SharedFetch) -> tuple[str, ...]:
    return group.key.date_codes or ("",)


def _unanswered(group: SharedFetch, snapshot: Snapshot | None) -> set[tuple[str, str]]:
    every = {(code, day) for code in _labels(group) for day in _days(group)}
    return {(f.event_code, f.date_code) for f in (snapshot.failures if snapshot is not None else ())} & every


def coverage(group: SharedFetch, snapshot: Snapshot | None) -> tuple[int, int, int]:
    """Of the film's versions on the dates watched: how many answered at this
    check, how many are taken from earlier ones (none), how many did not."""
    unknown = len(_unanswered(group, snapshot))
    return len(_labels(group)) * len(_days(group)) - unknown, 0, unknown


def details(group: SharedFetch, snapshot: Snapshot, at: datetime) -> list[list]:
    """``[version, date, read at, not on sale]`` of every version on every date
    watched, for the page; ``read at`` "": it did not answer."""
    unknown, shut, gone = _unanswered(group, snapshot), set(snapshot.not_on_sale), set(snapshot.missing)
    return [[label, day, "" if (code, day) in unknown else at.isoformat(), (code, day) in shut]
            for code, label in _labels(group).items() for day in _days(group)
            if code not in gone or (code, day) in unknown]


__all__ = ["UNREAD", "coverage", "details", "doubt_one_slip", "film_key"]
