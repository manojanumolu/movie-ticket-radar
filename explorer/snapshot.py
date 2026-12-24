"""The showtimes the catalogue sync already read, kept for the Explorer.

The scheduled catalogue sync (``sync_catalogue.py`` on a GitHub runner) reads
every film's showtimes for its first few dates on sale — that is how it learns
which theatres list the film — and until now kept only the theatre list. This
module keeps the times too, in ``data/showtimes.json``, from those same
responses: **no extra BookMyShow request is made for it.**

It is the Explorer's fallback, never presented as live. Each film carries the
moment its listing was read, and the page labels anything from here "from
the catalogue sync at …". A runner is also far more likely than a Streamlit
host to get past BookMyShow's bot check, so on a host where live reads are
refused this is what keeps the Explorer useful at all.

Shape (compact on purpose — it is committed with every sync)::

    {"version": 1, "updated_at": "…",
     "movies": {"bookmyshow:ET…": {
         "region": "hyderabad", "read_at": "…",
         "venues": {"AMBH": ["AMB Cinemas", "Gachibowli"]},
         "shows": [[venue, date, time_code, time_label, format, event_format,
                    session_id, sold_out, event_code], …],
         "parts": {…}, "events": {…}}}}

``parts`` and ``events`` say when each event was read for each date; they are
``monitor.refresh``'s, which maintains the record. A record without them (an
unbudgeted whole-film read, or a file from before they existed) has one read
time for the whole film.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Iterable

from config import store
from config.timezone import now_ist, parse_iso, to_iso
from monitor.models import Availability, Snapshot

FILE_NAME = "showtimes.json"
VERSION = 1
#: A read older than this is not offered at all.
MAX_AGE = timedelta(hours=30)


def path():
    # Resolved per call: the test suite re-points ``store.DATA_DIR``.
    return store.DATA_DIR / FILE_NAME


def load() -> dict[str, Any]:
    data = store.read_json(path())
    if not isinstance(data, dict) or data.get("version") != VERSION or not isinstance(data.get("movies"), dict):
        return {"version": VERSION, "updated_at": None, "movies": {}}
    return data


def record_of(snapshot: Snapshot) -> dict[str, Any]:
    venues = {v.code: [v.name, v.area] for v in snapshot.venues}
    shows = []
    for s in snapshot.showtimes:
        if not s.date_code:
            continue
        shows.append([s.venue_code, s.date_code, s.time_code, s.time_label, s.format_label,
                      s.event_format, s.session_id, 1 if s.availability is Availability.SOLD_OUT else 0])
        venues.setdefault(s.venue_code, [s.venue_name, ""])
    return {
        "region": snapshot.movie.region_slug,
        "read_at": to_iso(snapshot.fetched_at or now_ist()),
        "venues": venues,
        "shows": shows,
        **({"missing_dates": sorted({failure.date_code for failure in snapshot.failures})}
           if not snapshot.complete else {}),
    }


def record(region_slug: str, snapshots: Iterable[Snapshot], *, listed_ids: set[str],
           mirror: bool = False, at: datetime | None = None) -> int:
    """Merge this sync's reads into the file. Films the city no longer lists
    are dropped, and so are dates already past; a film this sync did not
    re-read keeps its earlier record and that record's own read time."""
    at = at or now_ist()
    today = at.strftime("%Y%m%d")
    data = load()
    movies: dict[str, Any] = data["movies"]
    for snap in snapshots:
        if snap.movie.platform not in ("", "bookmyshow"):
            continue
        movies[snap.movie.id] = record_of(snap)
    kept: dict[str, Any] = {}
    for movie_id, rec in movies.items():
        if not isinstance(rec, dict):
            continue
        if rec.get("region") == region_slug and movie_id not in listed_ids:
            continue
        rec = dict(rec)
        rec["shows"] = [s for s in rec.get("shows", []) if isinstance(s, list) and len(s) >= 8
                        and str(s[1]) >= today]
        kept[movie_id] = rec
    payload = {"version": VERSION, "updated_at": to_iso(at), "movies": kept}
    store.write_json(path(), payload, mirror=mirror, message="chore: update showtimes snapshot")
    return len(kept)


def save(data: dict[str, Any], *, at: datetime, mirror: bool = False) -> None:
    """Write the file from records ``monitor.refresh`` maintains."""
    payload = {"version": VERSION, "updated_at": to_iso(at), "movies": data["movies"]}
    store.write_json(path(), payload, mirror=mirror, message="chore: update showtimes snapshot")


#: What the saved reads know about one film on one date (:func:`day_state`).
COMPLETE = "complete"          # every event selling that date was read, recently
PARTIAL = "partial"            # some of them; shows may be missing
EXPIRED = "expired"            # read, but longer ago than MAX_AGE
UNREAD = "unread"              # on sale (or not known to be), and not read yet
NOT_ON_SALE = "not_on_sale"    # every event's own list of dates leaves it out


@dataclass(frozen=True)
class DayState:
    state: str
    #: The oldest read behind what is offered; for EXPIRED, when it was read.
    read_at: datetime | None = None
    #: Events that may hold shows on the date and have no recent read.
    missing: int = 0


def _parted(rec: Any) -> bool:
    return isinstance(rec, dict) and isinstance(rec.get("parts"), dict) and isinstance(rec.get("events"), dict)


def day_state(rec: Any, date_code: str, *, at: datetime | None = None) -> DayState:
    """What is known about one film on one date, from its stored record —
    each event's read judged by its own age, never by another date's."""
    at = at or now_ist()
    if not _parted(rec):
        read_at = parse_iso(rec.get("read_at")) if isinstance(rec, dict) else None
        if read_at is None:
            return DayState(UNREAD)
        if at - read_at > MAX_AGE:
            return DayState(EXPIRED, read_at)
        missed = rec.get("missing_dates")
        missed = missed if isinstance(missed, list) else []
        if "" in missed or date_code in missed:
            return DayState(PARTIAL, read_at, 1)
        shows = rec.get("shows") if isinstance(rec.get("shows"), list) else []
        listed = any(isinstance(r, list) and len(r) >= 8 and r[1] == date_code for r in shows)
        return DayState(COMPLETE if listed else UNREAD, read_at if listed else None)
    fresh, old, missing = [], [], 0
    events = {k.partition("|")[0] for k in rec["parts"]} | set(rec["events"])
    for event in events:
        info = rec["events"].get(event)
        part = rec["parts"].get(f"{event}|{date_code}")
        read_at = parse_iso(part.get("read_at")) if isinstance(part, dict) else None
        if read_at is not None:
            (fresh if at - read_at <= MAX_AGE else old).append(read_at)
        elif not isinstance(info, dict):
            missing += 1                       # nothing is known about this event yet
        elif info.get("gone_at") is None:
            # Not among the dates it sells — if that list is recent. An old one
            # says nothing about what has gone on sale since.
            listed_at = parse_iso(info.get("at"))
            missing += (date_code in (info.get("dates") or ()) or listed_at is None or at - listed_at > MAX_AGE)
    if fresh:
        return DayState(PARTIAL if missing or old else COMPLETE, min(fresh), missing + len(old))
    if old:
        return DayState(EXPIRED, max(old), missing + len(old))
    return DayState(UNREAD if missing or not events else NOT_ON_SALE, None, missing)


def movie_record(movie_id: str, *, at: datetime | None = None,
                 data: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """A film's snapshot, or None when there is none fresh enough to offer.
    Where each event and date has its own read time, only the shows of reads
    young enough are in it, and ``missing_dates`` names the dates that lack
    some: one old date never hides the others, and is never shown for them."""
    rec = (data or load())["movies"].get(movie_id)
    if not isinstance(rec, dict):
        return None
    if _parted(rec):
        at = at or now_ist()
        ages = {}
        for key, part in rec["parts"].items():
            read_at = parse_iso(part.get("read_at")) if isinstance(part, dict) else None
            if read_at is not None and at - read_at <= MAX_AGE:
                ages[key] = read_at
        if not ages:
            return None

        def offered(row: Any) -> bool:
            if not isinstance(row, list) or len(row) < 9:
                return False
            owners = str(row[8]).split("+")
            if any(f"{o}|{row[1]}" in ages for o in owners):
                return True
            # A show another date's answer named, its own date not read yet:
            # as old as that event's last answer.
            for o in owners:
                part, info = rec["parts"].get(f"{o}|{row[1]}"), rec["events"].get(o)
                seen = parse_iso(info.get("at")) if isinstance(info, dict) else None
                if not (isinstance(part, dict) and part.get("read_at")) and seen and at - seen <= MAX_AGE:
                    return True
            return False

        shows = [r for r in rec.get("shows") or [] if offered(r)]
        dates = {str(r[1]) for r in shows} | {d for info in rec["events"].values() if isinstance(info, dict)
                                              for d in info.get("dates") or ()}
        short = sorted(d for d in dates if day_state(rec, d, at=at).state in (PARTIAL, EXPIRED, UNREAD))
        out = {**rec, "shows": shows, "read_at": to_iso(min(ages.values()))}
        out.pop("missing_dates", None)
        if short:
            out["missing_dates"] = short
        return out
    read_at = parse_iso(rec.get("read_at"))
    if read_at is None or (at or now_ist()) - read_at > MAX_AGE:
        return None
    return rec


_shared: tuple[tuple, dict[str, Any]] | None = None


def shared() -> dict[str, Any]:
    """The file parsed once per version, for readers. Public listings only,
    the same for everybody. Never change what it returns."""
    global _shared
    key = (str(path()), *signature())
    held = _shared
    if held is None or held[0] != key:
        held = _shared = (key, load())
    return held[1]


def signature() -> tuple[int, int]:
    """Changes whenever the file does; cheap enough to ask on every rerun."""
    try:
        st = path().stat()
    except OSError:
        return 0, 0
    return st.st_mtime_ns, st.st_size


__all__ = ["COMPLETE", "DayState", "EXPIRED", "FILE_NAME", "MAX_AGE", "NOT_ON_SALE", "PARTIAL", "UNREAD", "VERSION",
           "day_state", "load", "movie_record", "path", "record", "record_of", "save", "shared", "signature"]
