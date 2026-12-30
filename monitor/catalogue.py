"""The movie catalogue — what's showing in a city, and where.

Why this exists
---------------
The user picks a city and then a movie. Neither of those questions can be
answered without reading BookMyShow, and BookMyShow is exactly the thing that
is unreliable from a browser-facing host: its bot check refuses some networks
outright (Streamlit Cloud's among them, most likely).

So retrieval is separated from presentation. A scheduled GitHub Action syncs
the city's catalogue into ``data/catalogue.json`` and commits it; the UI reads
that file and is therefore instant and always available, even when the app
itself could never have reached BookMyShow. The UI may also refresh live when
its own network happens to work — but it never *depends* on that.

Nothing here invents data. A movie, theatre or format is in the catalogue only
because a provider returned it, and a failed sync leaves the previous
catalogue untouched rather than replacing it with an empty one.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, Callable, Iterable

from config.store import load_catalogue, save_catalogue
from config.timezone import now_ist, parse_iso, to_iso
from monitor import refresh
from monitor.models import (
    Availability,
    MovieRef,
    ReadFailure,
    SeatCategory,
    Snapshot,
    Venue,
    dedupe,
    merge_categories,
)
from platforms import access, get_provider, is_enabled
from platforms.base import PlatformBlocked, PlatformError, PlatformNotFound

#: Politeness gaps, in seconds: between two films, and between two requests for
#: the same film (its dates, its premium events). The original sync's own.
DETAIL_DELAY = 1.2
PART_DELAY = 1.0

#: Reads that did not answer are asked again after all the others, this many
#: times, each after a longer wait (seconds). A refusal is never retried.
RETRIES = 2
RETRY_DELAY = 30.0
#: After this many films in a row without any answer the round ends: BookMyShow
#: is not reachable, and the retry comes later.
SILENT_FILMS = 3
#: A pass that did not end is gone on with for this long; after that everything
#: is read anew. Longer than the six hours between two scheduled syncs.
RESUME_WITHIN = timedelta(hours=12)
#: More films than both of these left out of BookMyShow's list although it
#: still sells them: the list is cut short, and a sync by it is not complete.
UNLISTED_FEW, UNLISTED_SHARE = 2, .1
#: So is a list with fewer than this share of the films the city had, as last
#: counted by a sync whose list was not short, for this long.
SHORT_SHARE, EXPECTED_FOR = .5, timedelta(days=7)
#: Requests of one run while the city's list of films is not read
#: (``platforms.access``). The films known are then refreshed a few at a time,
#: the oldest first: runs of 20 and more close requests were refused in
#: December 2026, and a refusal would stop the monitors too.
KNOWN_FILMS_REQUESTS = 12
#: The most incomplete films named in the sync record.
MAX_NAMED = 80

#: A request the shared gate held back (nothing was sent: ``held_by_gate``)
#: whose hold ends within this long is waited for once, then retried: after a
#: prolonged pause the gate spaces the first reads ``RECOVERY_SPACING`` apart,
#: and a sync that stopped there would read nothing for six hours. A longer
#: hold stops the pass. Waiting is all it does — the gate still decides.
HELD_WAIT_MAX = timedelta(seconds=90)

#: A film whose detail is older than this — the Showtime Explorer's own
#: ``MAX_AGE`` — or that was never detailed, is *overdue*.
DETAIL_OVERDUE = timedelta(hours=30)

#: How long a movie's resolved theatre/format detail is trusted before a sync
#: re-reads it. Theatres are added as a release approaches and drop off as
#: the day's shows run out, so a list read once and kept forever is wrong in
#: both directions. Six hours, with four syncs a day, keeps it current.
DETAIL_TTL = timedelta(hours=6)

#: How many of a film's bookable dates the detail read covers, starting with
#: the platform's default date. Formats are per show, and a theatre that
#: lists a film on Friday in Infinity Vision may not list it on Thursday at
#: all — so the catalogue records what is listed *per date*, for the first
#: few dates on sale, and the wizard answers "this movie, this theatre,
#: this date" from that rather than from what the theatre runs in general.
DATE_SWEEP = 3


class SyncStatus(str, Enum):
    """Why the catalogue looks the way it does.

    The UI must be able to tell "this city genuinely has nothing listed" from
    "we could not ask" — showing an empty movie grid for a Cloudflare block is
    exactly the class of lie this whole application is built to avoid.
    """

    OK = "OK"                # synced, movies found
    PARTIAL = "PARTIAL"      # city listing answered, some attempted detail was incomplete
    EMPTY = "EMPTY"          # synced, the city really has nothing listed
    BLOCKED = "BLOCKED"      # bot check / WAF refused us
    ERROR = "ERROR"          # network or parse failure
    NEVER = "NEVER"          # no sync has ever run

    @property
    def is_failure(self) -> bool:
        return self in (SyncStatus.BLOCKED, SyncStatus.ERROR)


# ──────────────────────────────────────────────────────────────────────────
# Entry shape
# ──────────────────────────────────────────────────────────────────────────
def listings_from_showtimes(showtimes) -> dict[str, dict[str, list[str]]]:
    """``{date_code: {venue_code: [formats]}}`` — what the platform lists,
    per date, per theatre, from the shows themselves. A show without a
    format label still lists the theatre for that date (an empty list)."""
    out: dict[str, dict[str, list[str]]] = {}
    for show in showtimes:
        if not show.date_code:
            continue
        formats = out.setdefault(show.date_code, {}).setdefault(show.venue_code, [])
        formats.extend(f for f in show.format_labels if f not in formats)
    return {d: out[d] for d in sorted(out)}


def entry_from_snapshot(snapshot: Snapshot) -> dict[str, Any]:
    return {
        "movie": asdict(snapshot.movie),
        "venues": [
            {"code": v.code, "name": v.name, "area": v.area, "formats": list(v.formats),
             "categories": [c.to_dict() for c in v.categories],
             "screen_categories": {k: [c.to_dict() for c in cats] for k, cats in v.screen_categories}}
            for v in snapshot.venues
        ],
        "listings": listings_from_showtimes(snapshot.showtimes),
        "bookable_dates": list(snapshot.bookable_dates),
        "closed_dates": list(snapshot.closed_dates),
        "showtime_count": len(snapshot.showtimes),
        "resolved_at": to_iso(snapshot.fetched_at or now_ist()),
        **({"detail_incomplete": True} if not snapshot.complete else {}),
    }


def entry_from_movie(movie: MovieRef) -> dict[str, Any]:
    """A catalogue row for a movie we know exists but haven't detailed yet."""
    return {
        "movie": asdict(movie),
        "venues": [],
        "listings": {},
        "bookable_dates": [],
        "closed_dates": [],
        "showtime_count": 0,
        "resolved_at": None,
    }


def movie_from_entry(entry: dict[str, Any]) -> MovieRef:
    raw = dict(entry.get("movie", {}))
    known = MovieRef.__dataclass_fields__.keys()
    return MovieRef(**{k: v for k, v in raw.items() if k in known})


def venues_from_entry(entry: dict[str, Any]) -> list[Venue]:
    return [
        Venue(
            code=v.get("code", ""),
            name=v.get("name", v.get("code", "")),
            area=v.get("area", ""),
            formats=tuple(dedupe(v.get("formats", []))),
            categories=categories_from_entry(v.get("categories", []) or []),
            screen_categories=screen_categories_from_entry(v.get("screen_categories")),
        )
        for v in entry.get("venues", [])
        if isinstance(v, dict) and (v.get("code") or v.get("name"))
    ]


def screen_categories_from_entry(raw: Any) -> tuple[tuple[str, tuple[SeatCategory, ...]], ...]:
    """A venue's categories per ``screen|dimension``; an entry synced before
    they were kept has none (and the picker says the price is pending)."""
    if not isinstance(raw, dict):
        return ()
    return tuple((k, categories_from_entry(v)) for k, v in sorted(raw.items()) if isinstance(k, str) and "|" in k)


def merge_screen_categories(*groups) -> tuple[tuple[str, tuple[SeatCategory, ...]], ...]:
    out: dict[str, list[tuple[SeatCategory, ...]]] = {}
    for group in groups:
        for key, cats in group:
            out.setdefault(key, []).append(cats)
    return tuple((k, merge_categories(*v)) for k, v in sorted(out.items()))


def categories_from_entry(raw: Any) -> tuple[SeatCategory, ...]:
    """A venue's stored categories: dicts (with identity) or, from a sync
    before keys, plain names — one per key, first seen first."""
    out: dict[str, SeatCategory] = {}
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, dict):
            cat = SeatCategory.from_dict(item)
        elif isinstance(item, str) and item.strip():
            cat = SeatCategory(code="", name=item.strip(), availability=Availability.UNKNOWN)
        else:
            continue
        if cat.name:
            out.setdefault(cat.key, cat)
    return tuple(out.values())


def listings_from_entry(entry: dict[str, Any]) -> dict[str, dict[str, tuple[str, ...]]]:
    """A row's per-date listings. A row detailed before listings were kept
    has none: callers fall back to the venues' formats, undated."""
    raw = entry.get("listings")
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, tuple[str, ...]]] = {}
    for date_code, venues in raw.items():
        if not isinstance(venues, dict) or not str(date_code).isdigit():
            continue
        out[str(date_code)] = {
            str(code): tuple(dedupe(f for f in fmts if isinstance(f, str)))
            for code, fmts in venues.items() if isinstance(fmts, list)
        }
    return out


def read_detail(provider, movie: MovieRef, *, stop_on_rate_limit: bool = False,
                holds: list | None = None) -> Snapshot:
    """The platform's default date, then the next bookable dates it names,
    up to ``DATE_SWEEP`` in all — one snapshot, its shows dated. The extra
    dates are read only when the platform lists them, and only here, on the
    runner: the pages never fetch.

    ``stop_on_rate_limit`` (the scheduled sync): when the default read already
    carries a rate-limited failure (:func:`snapshot_rate_limited`), the extra
    dates are not requested.

    ``holds``: a gate hold on the extra-date read (``held_by_gate``: nothing
    was sent) is appended there, so the caller can tell it from a refusal by
    BookMyShow; the default date's answer is kept either way."""
    snapshot = provider.fetch(movie)
    if stop_on_rate_limit and snapshot_rate_limited(snapshot):
        return snapshot
    seen = {s.date_code for s in snapshot.showtimes if s.date_code}
    extra = [d for d in snapshot.bookable_dates if d not in seen][:max(0, DATE_SWEEP - max(1, len(seen)))]
    if not extra:
        return snapshot
    try:
        more = provider.fetch(snapshot.movie, extra)
    except Exception as exc:  # noqa: BLE001 - the extra dates are a bonus; the default date's read stands
        if holds is not None and held_by_gate(exc):
            holds.append(exc)
        print(f"[catalogue]   {snapshot.movie.title or snapshot.movie.event_code}: "
              f"further dates {extra} not read ({type(exc).__name__}); keeping the default date")
        # The error's own text, not just its type: it is how a rate-limited
        # extra-date read is recognised (``rate_limited``).
        failures = [ReadFailure(snapshot.movie.event_code, date, str(exc) or type(exc).__name__,
                                blocked=isinstance(exc, PlatformBlocked)) for date in extra]
        return replace(snapshot, failures=[*snapshot.failures, *failures])
    return merge_snapshots(snapshot, more)


def merge_snapshots(first: Snapshot, second: Snapshot) -> Snapshot:
    """One film's reads on different dates as one snapshot: theatres by
    code, their formats and categories unioned, every show kept."""
    venues: dict[str, Venue] = {v.code: v for v in first.venues}
    for v in second.venues:
        known = venues.get(v.code)
        if known is None:
            venues[v.code] = v
            continue
        venues[v.code] = Venue(
            code=known.code, name=known.name or v.name, area=known.area or v.area,
            formats=tuple(dedupe([*known.formats, *v.formats])),
            categories=merge_categories(known.categories, v.categories),
            screen_categories=merge_screen_categories(known.screen_categories, v.screen_categories),
        )
    return Snapshot(
        movie=first.movie,
        venues=sorted(venues.values(), key=lambda v: v.name.lower()),
        showtimes=[*first.showtimes, *second.showtimes],
        bookable_dates=dedupe([*first.bookable_dates, *second.bookable_dates]),
        closed_dates=[d for d in dedupe([*first.closed_dates, *second.closed_dates])
                      if d not in set(first.bookable_dates) | set(second.bookable_dates)],
        fetched_at=first.fetched_at,
        failures=[*first.failures, *second.failures],
    )


def is_detailed(entry: dict[str, Any]) -> bool:
    """Has a detail snapshot been stored for the movie? It can be incomplete."""
    return entry.get("resolved_at") is not None


def is_stale(entry: dict[str, Any], *, at: datetime | None = None) -> bool:
    """Is the detail older than ``DETAIL_TTL``, invalidated (``detail_stale``:
    the listing changed the film's premium siblings since it was read), or
    only provisional (``detail_incomplete``: the read behind it was partial)?
    Never-resolved counts as stale. A provisional read is shown, flagged, but
    never counts as fresh: the next sync retries it, whatever its age."""
    if entry.get("detail_stale") or entry.get("detail_incomplete"):
        return True
    resolved = parse_iso(entry.get("resolved_at"))
    if resolved is None:
        return True
    return (at or now_ist()) - resolved >= DETAIL_TTL


def siblings_changed(entry: dict[str, Any], listed: MovieRef) -> bool:
    """Does the listing now name premium-format events the detail never swept?

    A film's sibling events (3D, 4DX, IMAX…) each carry their own theatres,
    so detail resolved against a different set of siblings is a different —
    and shorter — theatre list. That detail is stale, not merely old.
    """
    return set(movie_from_entry(entry).variant_codes) != set(listed.variant_codes)


# ──────────────────────────────────────────────────────────────────────────
# Reading
# ──────────────────────────────────────────────────────────────────────────
def platform_of(movie_id: str) -> str:
    """The platform a movie id belongs to — ``"pvr_inox:35288-ENGLISH"`` is
    PVR INOX's; an id without a prefix is BookMyShow's, as it always was."""
    platform, sep, _ = (movie_id or "").partition(":")
    return platform if sep and platform else "bookmyshow"


def list_entries(region_slug: str = "", platform: str = "bookmyshow") -> list[dict[str, Any]]:
    entries = [
        e for e in load_catalogue(platform).get("movies", [])
        if isinstance(e, dict) and e.get("movie")
    ]
    if region_slug:
        entries = [e for e in entries if movie_from_entry(e).region_slug == region_slug]
    return entries


def find_entry(movie_id: str) -> dict[str, Any] | None:
    return next((e for e in list_entries(platform=platform_of(movie_id)) if movie_from_entry(e).id == movie_id),
                None)


def search_entries(query: str, region_slug: str = "", platform: str = "bookmyshow") -> list[dict[str, Any]]:
    entries = list_entries(region_slug, platform)
    q = (query or "").strip().lower()
    if not q:
        return entries
    out = []
    for entry in entries:
        movie = movie_from_entry(entry)
        if q in f"{movie.title} {movie.language} {movie.event_code}".lower():
            out.append(entry)
    return out


def sync_state(region_slug: str = "", platform: str = "bookmyshow") -> dict[str, Any]:
    """The last sync's outcome, for the UI to render honestly."""
    catalogue = load_catalogue(platform)
    states = catalogue.get("sync", {})
    raw = states.get(region_slug) if region_slug else None
    if not isinstance(raw, dict):
        raw = {}
    try:
        status = SyncStatus(raw.get("status", "NEVER"))
    except ValueError:
        status = SyncStatus.NEVER
    return {
        "status": status,
        "message": raw.get("message", ""),
        "at": parse_iso(raw.get("at")),
        "completed_at": parse_iso(raw.get("completed_at")),
        "movie_count": int(raw.get("movie_count", 0) or 0),
        "strategy": raw.get("strategy", ""),
        "hold": raw.get("hold") if raw.get("hold") in (REFUSED, PAUSED) else "",
        "hold_until": parse_iso(raw.get("hold_until")),
    }


#: ``hold`` in a sync record: why BookMyShow is not being asked. A refusal ends
#: only when the owner allows requests again; a pause has an end (``hold_until``).
#: It is always the last run's own, never carried over.
REFUSED, PAUSED = "refused", "paused"


def hold_now() -> dict[str, Any]:
    """What the shared gate holds requests for now, as sync-record fields.
    Empty when nothing does, or when that is not known for certain."""
    from monitor import ratelimit

    gate = ratelimit.installed()
    if gate is None:
        return {}
    held = gate.hold()
    if held is None or gate.last_view is None or gate._pending:
        return {}
    return {"hold": PAUSED, "hold_until": to_iso(held[0])} if ratelimit.gate_ends(gate) else {"hold": REFUSED}


def record_hold(region_slug: str, *, mirror: bool = False, platform: str = "bookmyshow") -> None:
    """A run that was not allowed to ask: say so in the record, and nothing
    else. No sync took place, so its time, its outcome and the films stay. A
    hold that is recorded already is not written again: every write is a
    commit, and a new deployment of the page."""
    hold = hold_now()
    known = _sync_record(region_slug, platform)
    if not hold or hold == {k: known[k] for k in ("hold", "hold_until") if known.get(k)}:
        return
    catalogue = load_catalogue(platform)
    catalogue.setdefault("sync", {})[region_slug] = {
        "status": SyncStatus.NEVER.value, "message": "",
        **{k: v for k, v in known.items() if k not in ("hold", "hold_until")}, **hold}
    save_catalogue(catalogue, mirror=mirror, platform=platform)


#: Sync-record fields a run that does not set them (a failed listing) keeps:
#: when the last full sync was complete, and the pass that was cut short,
#: with why, and how many films the city had.
#: ``outcome`` and ``stopped`` are always the last run's own.
CARRIED = ("completed_at", "open_pass", "open_reason", "expected_films", "expected_at")


def _sync_record(region_slug: str, platform: str = "bookmyshow") -> dict[str, Any]:
    raw = (load_catalogue(platform).get("sync") or {}).get(region_slug)
    return dict(raw) if isinstance(raw, dict) else {}


def _record_sync(region_slug: str, status: SyncStatus, message: str = "",
                 movie_count: int = 0, *, mirror: bool, platform: str = "bookmyshow",
                 extra: dict[str, Any] | None = None) -> None:
    catalogue = load_catalogue(platform)
    previous = (catalogue.get("sync") or {}).get(region_slug)
    previous = previous if isinstance(previous, dict) else {}
    record = {
        "status": status.value,
        "message": message,
        "at": to_iso(now_ist()),
        "movie_count": movie_count,
    }
    record.update({k: previous[k] for k in CARRIED if previous.get(k) is not None})
    record.update({k: v for k, v in (extra or {}).items() if v is not None})
    catalogue.setdefault("sync", {})[region_slug] = record
    catalogue["updated_at"] = to_iso(now_ist())
    save_catalogue(catalogue, mirror=mirror, platform=platform)


# ──────────────────────────────────────────────────────────────────────────
# Writing
# ──────────────────────────────────────────────────────────────────────────
def _upsert(entries: list[dict[str, Any]], *, region_slug: str, mirror: bool,
            platform: str = "bookmyshow") -> None:
    """Replace this region's rows, leaving other regions alone."""
    catalogue = load_catalogue(platform)
    keep = [
        e for e in catalogue.get("movies", [])
        if isinstance(e, dict) and e.get("movie")
        and movie_from_entry(e).region_slug != region_slug
    ]
    catalogue["movies"] = entries + keep
    catalogue["updated_at"] = to_iso(now_ist())
    save_catalogue(catalogue, mirror=mirror, platform=platform)


def store_snapshot(snapshot: Snapshot, *, mirror: bool = True) -> dict[str, Any]:
    """Upsert one fully-resolved movie, keeping what the city listing knew.

    The two sources describe the same film but not equally well. The city
    listing carries the poster, the language and the marketing title; the
    showtimes response carries the theatres and formats. Letting the second
    overwrite the first wholesale would blank every poster in the grid the
    moment detail was resolved — so listing-only fields are merged forward
    rather than replaced.
    """
    entry = entry_from_snapshot(snapshot)
    platform = snapshot.movie.platform or "bookmyshow"
    catalogue = load_catalogue(platform)

    movies = [e for e in catalogue.get("movies", []) if isinstance(e, dict) and e.get("movie")]
    position = next(
        (i for i, e in enumerate(movies) if movie_from_entry(e).id == snapshot.movie.id),
        None,
    )
    previous = movies[position] if position is not None else None
    if previous is not None:
        known = movie_from_entry(previous)
        merged = dict(entry["movie"])
        if previous.get("dimension"):
            entry["dimension"] = previous["dimension"]   # the listing's, not the showtimes'
        for name in ("title", "poster_url", "language", "source_url", "variants"):
            # The listing wins: it is what the user saw and clicked. Resolving
            # detail adds theatres and formats — it must never rename a movie
            # out from under the person who picked it.
            merged[name] = getattr(known, name) or merged.get(name, "")
        entry["movie"] = merged

    if position is None:
        movies.insert(0, entry)
    else:
        # Replace in place. Resolving detail must not reshuffle the grid —
        # the order is BookMyShow's own, and the user's eye is already on it.
        movies[position] = entry
    catalogue["movies"] = movies
    catalogue["updated_at"] = to_iso(now_ist())
    save_catalogue(catalogue, mirror=mirror, platform=platform)
    return entry


def remove_entry(movie_id: str, *, mirror: bool = True) -> None:
    platform = platform_of(movie_id)
    catalogue = load_catalogue(platform)
    catalogue["movies"] = [
        e for e in catalogue.get("movies", [])
        if isinstance(e, dict) and e.get("movie") and movie_from_entry(e).id != movie_id
    ]
    catalogue["updated_at"] = to_iso(now_ist())
    save_catalogue(catalogue, mirror=mirror, platform=platform)


def _sound_row(entry: dict[str, Any]) -> dict[str, Any]:
    """The catalogue row without detail of a shape this module never writes:
    damaged detail counts as not known, and is read again."""
    def names(raw: Any) -> bool:
        return isinstance(raw, list) and all(isinstance(x, str) for x in raw)

    out = dict(entry)
    if out.get("venues") is not None:
        out["venues"] = [v for v in out["venues"] if isinstance(v, dict) and isinstance(v.get("code"), str)
                         and names(v.get("formats") or [])] if isinstance(out["venues"], list) else []
    if out.get("listings") is not None:
        out["listings"] = {day: {code: found for code, found in theatres.items() if names(found)}
                           for day, theatres in (out["listings"].items() if isinstance(out["listings"], dict) else ())
                           if isinstance(theatres, dict)}
    for name in ("bookable_dates", "closed_dates"):
        if out.get(name) is not None and not names(out[name]):
            out[name] = []
    return out


# ──────────────────────────────────────────────────────────────────────────
# The full sync of a city
# ──────────────────────────────────────────────────────────────────────────
@dataclass
class SyncReport:
    """What a full pass over the city's catalogue did, counted from what is
    stored when it ends, not from what was attempted."""

    pass_started_at: str = ""
    resumed: bool = False
    eligible: int = 0            # films BookMyShow lists in the city, and those it left out but sells
    attempted: int = 0           # ...of them, with at least one answer asked for in this pass
    synced: int = 0              # every event on every date of the film read in this pass
    partial: int = 0             # some of it
    failed: int = 0              # asked for, nothing answered
    not_attempted: int = 0       # never reached
    required: int = 0            # event-and-date reads the catalogue needs
    read: int = 0                # ...of them, answered in this pass
    stale: int = 0               # ...not answered, an older answer is kept
    missing: int = 0             # ...not answered, nothing is stored
    requests: int = 0            # requests this run made
    retried: int = 0             # ...of them, for a read that had failed before
    stopped: str = ""            # why BookMyShow was not asked further ("": it was all asked)
    unsaved: str = ""            # what could not be written
    dates: int = 0               # different dates covered
    versions: int = 0            # versions (2D, 3D, 4DX…) of the eligible films
    shows: int = 0               # shows stored for them
    listed: int = 0              # films in BookMyShow's list
    unlisted: int = 0            # films it left out that it still sells (they are among the eligible)
    list_short: bool = False     # ...so many that the list cannot be trusted to name every film
    list_off: bool = False       # the list was not asked for: only films already known were read
    incomplete: list[dict[str, Any]] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return (self.synced == self.eligible and self.read == self.required
                and not self.stopped and not self.unsaved and not self.list_short and not self.list_off
                and self.eligible > 0)

    @property
    def percent(self) -> int:
        """100 only when nothing is left out."""
        if self.complete:
            return 100
        return min(99, int(100 * self.read / self.required)) if self.required else 0

    def table(self) -> list[tuple[str, int | str, int | str]]:
        """``(metric, expected, actual)``."""
        return [("Films left out of the list", 0, self.unlisted), ("Eligible films", self.eligible, self.eligible), ("Films attempted", self.eligible, self.attempted),
                ("Films fully synced", self.eligible, self.synced), ("Films partially synced", 0, self.partial),
                ("Failed films", 0, self.failed), ("Films not reached", 0, self.not_attempted),
                ("Event-and-date reads", self.required, self.read),
                ("Missing required details", 0, self.missing + self.stale),
                ("Overall completion", "100%", f"{self.percent}%")]

    def record(self) -> dict[str, Any]:
        """For the city's sync record in ``data/catalogue.json``."""
        out = {k: v for k, v in asdict(self).items() if k != "incomplete"}
        return {**out, "incomplete": self.incomplete[:MAX_NAMED], "percent": self.percent,
                "outcome": "complete" if self.complete else "incomplete"}


#: Why a read is missing: what BookMyShow itself does not have, what it did not
#: answer, what was never asked, and a fault of this program.
UNAVAILABLE, NO_ANSWER = "not available at BookMyShow", "no answer from BookMyShow"
NOT_REACHED, SOFTWARE = "not reached", "software error"


class _Stop(Exception):
    """BookMyShow is not to be asked further in this run."""


def _pass_start(record: dict[str, Any], now: datetime) -> tuple[datetime, bool]:
    """When the pass this run belongs to began, and whether it goes on with
    one that was cut short: killed, refused, or with films never reached.
    What that one has read already is not asked again. A pass that reached
    every film and has single reads missing is over; all is read anew."""
    begun = parse_iso(record.get("open_pass"))
    if begun is not None and timedelta(0) <= now - begun < RESUME_WITHIN:
        return begun, True
    return now, False


def sync_region(region_slug: str, platform: str = "bookmyshow", *, mirror: bool = False,
                detail: bool = True, on_progress: Callable[[str], None] | None = None) -> dict[str, Any]:
    """Sync a whole city: its list of films, then every film. Never raises.

    Every event of every listed film (its own, 3D, 4DX, Dolby…) is read on the
    first :data:`DATE_SWEEP` dates on sale, with its theatres, screens, formats
    and showtimes. There is no budget and no rotation: a run ends when all of
    it is read, or when BookMyShow refuses (:class:`SyncReport` says which).

    Each answer is stored before the next request, so nothing answered is lost
    and what is not answered keeps what was known, with its own age. A read
    that fails is tried again after the others. A run that ends early is never
    recorded as OK, and the next one goes on where it stopped.

    On a failed listing the catalogue is left exactly as it was — a bot check
    must not look like "the city has no movies today".
    """
    say = on_progress or (lambda msg: print(f"[catalogue] {msg}", flush=True))

    def ended(status: SyncStatus, message: str) -> dict[str, Any]:
        """No list of films, no sync: the films stored stay as they are, and
        so does a pass that is still open."""
        _record_sync(region_slug, status, message, movie_count=len(list_entries(region_slug, platform)),
                     mirror=mirror, platform=platform,
                     extra={"outcome": "incomplete", "stopped": message[:300], **hold_now()})
        return {"ok": False, "status": status, "message": message, "movies": 0, "complete": False}

    if not is_enabled(platform):
        # A disabled platform is never read and its catalogue never written.
        message = f"{platform} is not enabled; nothing was synced."
        say(message)
        return {"ok": False, "status": SyncStatus.ERROR, "message": message, "movies": 0, "complete": False}
    provider = get_provider(platform)
    before = _sync_record(region_slug, platform)
    begun, resumed = _pass_start(before, now_ist())
    expected, counted = before.get("expected_films"), parse_iso(before.get("expected_at"))
    if type(expected) is not int or counted is None or now_ist() - counted > EXPECTED_FOR:
        expected, counted = len(list_entries(region_slug, platform)), now_ist()

    known_only = platform == "bookmyshow" and detail and not access.CITY_LIST_VERIFIED
    try:
        movies = ([movie_from_entry(e) for e in list_entries(region_slug, platform)] if known_only
                  else provider.list_movies(region_slug))
    except PlatformBlocked as exc:
        say(f"blocked: {exc}")
        return ended(SyncStatus.BLOCKED, str(exc))
    except PlatformError as exc:
        say(f"failed: {exc}")
        return ended(SyncStatus.ERROR, str(exc))
    # One row per film: a listing that names a film twice must not store it
    # twice, nor count it twice.
    unique: dict[str, MovieRef] = {}
    for movie in movies:
        unique.setdefault(movie.id, movie)
    if len(unique) != len(movies):
        say(f"listing named {len(movies) - len(unique)} film(s) more than once; each is kept once")
    movies = list(unique.values())
    if not movies:
        # A city always has something on. An empty list is a fault somewhere,
        # never a finished sync, whatever is stored.
        if known_only:
            say("no film is known, and the list of films is not asked for")
            return ended(SyncStatus.ERROR, f"No film is stored for this city, and {access.CITY_LIST_OFF}.")
        say("failed: the city listing came back empty")
        return ended(SyncStatus.ERROR, "BookMyShow's list of films came back empty, so nothing was synced.")
    say(f"{len(movies)} movie(s) {'known' if known_only else 'listed'} in {region_slug}"
        + (f"; {access.CITY_LIST_OFF}" if known_only else ""))

    unlisted = [] if platform != "bookmyshow" else _unlisted(movies, region_slug, platform, now_ist())
    if unlisted and detail:
        say(f"{len(unlisted)} film(s) known to be on sale are not in the list; each is asked for by itself")
    entries = _merge_listing(movies, region_slug, platform, dict(getattr(provider, "base_dimensions", None) or {}))
    entries += unlisted
    _upsert(entries, region_slug=region_slug, mirror=mirror, platform=platform)
    if not detail:
        # Only the list was asked for: no pass began, and none is called complete.
        message = "Only the list of films was read; theatres and showtimes are as they were."
        _record_sync(region_slug, SyncStatus.PARTIAL, message, movie_count=len(entries), mirror=mirror,
                     platform=platform)
        return {"ok": True, "status": SyncStatus.PARTIAL, "message": message, "movies": len(entries), "complete": False}

    if getattr(provider, "city_snapshots", None) is not None:
        report = _sync_by_cinema(provider, region_slug, entries, say)
    else:
        # Should this process be killed, the record says so and the next goes on.
        _record_sync(region_slug, SyncStatus.PARTIAL, "A full sync has begun and has not ended yet.",
                     movie_count=len(entries), mirror=mirror, platform=platform,
                     extra={"outcome": "running", "open_pass": to_iso(begun), "open_reason": "the run ended without a word"})
        say(f"full sync: every event of {len(entries)} film(s) on up to {DATE_SWEEP} dates"
            + (f"; going on with the pass of {to_iso(begun)[:16]}" if resumed else ""))
        report = _sync_films(provider, region_slug, entries, begun, resumed, mirror=mirror, platform=platform, say=say,
                             unlisted={movie_from_entry(e).id for e in unlisted}, expected=expected,
                             known_only=known_only)
        entries = list_entries(region_slug, platform)
        if not report.list_short and not known_only:
            expected, counted = report.eligible, now_ist()

    status = SyncStatus.OK if report.complete else SyncStatus.PARTIAL
    left = report.eligible - report.synced
    message = "" if report.complete else " ".join(part for part in (
        f"{report.synced} of {report.eligible} movie(s) fully synced ({report.percent}%).",
        f"{left} movie(s) are not complete; what was known about them is kept." if left else "",
        f"It stopped early: {report.stopped}." if report.stopped else "",
        f"Not everything read could be written: {report.unsaved}." if report.unsaved else "",
        "New films are not found by themselves for now; one can be added by its link in Settings." if known_only else "",
        f"BookMyShow's list of films is too short to be all of them: it names {report.listed}, where {expected} were "
        f"known, and leaves out {report.unlisted} still on sale." if report.list_short else "") if part)
    # Cut short: the next run goes on with this pass. Else the pass is over.
    open_pass = report.pass_started_at if not report.complete and (report.stopped or report.not_attempted) else ""
    _record_sync(region_slug, status, message, movie_count=len(entries), mirror=mirror, platform=platform,
                 extra={**report.record(), "expected_films": expected, "expected_at": to_iso(counted), "open_pass": open_pass,
                        "open_reason": (report.stopped or "not every film was reached")[:300] if open_pass else "",
                        **(hold_now() if report.stopped else {}),
                        **({"completed_at": to_iso(now_ist())} if report.complete else {})})
    say(f"outcome: {'COMPLETE' if report.complete else 'INCOMPLETE'} — {report.synced} of {report.eligible} film(s) "
        f"fully synced, {report.partial} partly, {report.failed} failed, {report.not_attempted} not reached; "
        f"{report.read} of {report.required} reads ({report.percent}%), {report.requests} request(s)"
        + (f"; stopped: {report.stopped}" if report.stopped else ""))
    return {"ok": True, "status": status, "message": message, "movies": len(entries), "complete": report.complete,
            "detailed": report.synced, "partial": report.partial, "failed": report.failed,
            "skipped": report.not_attempted, "report": report}


def _merge_listing(movies: list[MovieRef], region_slug: str, platform: str,
                   dimensions: dict[str, str]) -> list[dict[str, Any]]:
    """The city's rows for the films listed now. What is known of a film is
    kept; its title, poster and list of events are the listing's."""
    existing = {movie_from_entry(e).id: e for e in list_entries(region_slug, platform)}
    entries: list[dict[str, Any]] = []
    for movie in movies:
        prior = existing.get(movie.id)
        if prior is None:
            entries.append(entry_from_movie(movie))
        elif is_detailed(prior) and siblings_changed(prior, movie):
            # Other premium events than the stored detail was read with: kept
            # until they have been read.
            entries.append({**prior, "movie": asdict(movie), "detail_stale": True})
        else:
            stored = movie_from_entry(prior)
            entries.append({**prior, "movie": asdict(replace(
                stored, title=movie.title or stored.title, poster_url=movie.poster_url or stored.poster_url,
                language=movie.language or stored.language, variants=movie.variants))})
        if dimensions.get(movie.event_code):
            entries[-1]["dimension"] = dimensions[movie.event_code]
    return entries


def _unlisted(movies: list[MovieRef], region_slug: str, platform: str, at: datetime) -> list[dict[str, Any]]:
    """Stored films with a date on sale from today on that the list leaves
    out. Taken off, or a list cut short? Each is asked for: only BookMyShow's
    own answer removes it."""
    listed, today = {m.id for m in movies}, at.strftime("%Y%m%d")
    return [e for e in list_entries(region_slug, platform) if movie_from_entry(e).id not in listed
            and any(str(d) >= today for d in e.get("bookable_dates") or ())]


def _sync_by_cinema(provider, region_slug: str, entries: list[dict[str, Any]],
                    say: Callable[[str], None]) -> SyncReport:
    """A provider that reads per cinema (PVR INOX) answers for every film at
    once: one bounded sweep of the city's cinemas over the first dates."""
    report = SyncReport(pass_started_at=to_iso(now_ist()), eligible=len(entries), required=len(entries))
    listed = {movie_from_entry(e).id: movie_from_entry(e).title for e in entries}
    done: dict[str, bool] = {}
    try:
        for snapshot in provider.city_snapshots(region_slug, sale_dates_for_catalogue()):
            if snapshot.movie.id in listed:
                store_snapshot(snapshot, mirror=False)
                done[snapshot.movie.id] = snapshot.complete
    except PlatformError as exc:
        say(f"theatre/format detail not read: {exc}")
        report.stopped = str(exc)
    report.attempted = len(done)
    report.synced = report.read = sum(done.values())
    report.partial = len(done) - report.synced
    report.not_attempted = report.eligible - len(done)
    report.missing = report.required - report.read
    report.incomplete = [{"id": i, "title": t, "why": "not read"} for i, t in listed.items() if not done.get(i)]
    return report


def _records(region_slug: str, rows: dict[str, dict[str, Any]], films: dict[str, MovieRef], data: dict[str, Any],
             at: datetime, say: Callable[[str], None]) -> dict[str, Any]:
    """Each listed film's stored record, ready to be read into."""
    records = data["movies"]
    for movie_id, movie in films.items():
        try:
            rec = refresh.adopt(records.get(movie_id), movie, rows[movie_id], at)
            rec.pop("delisted_at", None)
            removed = refresh.tidy(rec, movie, at)
            refresh.catalogue_entry(rows[movie_id], rec, movie, at)
        except Exception as exc:  # noqa: BLE001 - one damaged film must not end every sync
            say(f"::warning::{movie.title or movie_id}: its stored record is damaged ({type(exc).__name__}); "
                "it will be read again")
            rec, removed = {**refresh.blank(movie), "inherit": True}, []
        for code in removed:
            say(f"  {movie.title or movie_id}: event {code} is no longer listed; its shows were removed")
        records[movie_id] = rec
    for movie_id in [m for m, r in records.items() if m not in films]:
        rec = records[movie_id]
        if not isinstance(rec, dict):
            del records[movie_id]
        elif rec.get("region") == region_slug:
            # A film the listing leaves out is hidden at once (its catalogue
            # row is gone); its shows are kept a day in case it comes back.
            gone = parse_iso(rec.get("delisted_at"))
            if gone is None:
                rec["delisted_at"] = to_iso(at)
            elif at - gone >= refresh.FILM_GONE_AFTER:
                del records[movie_id]
    return records


def _sync_films(provider, region_slug: str, entries: list[dict[str, Any]], begun: datetime, resumed: bool, *,
                mirror: bool, platform: str, say: Callable[[str], None], unlisted: set[str] = frozenset(),
                expected: int = 0, known_only: bool = False) -> SyncReport:
    """Read every event of every film on every date it covers. ``unlisted``:
    films the list left out (:func:`_unlisted`), read after the others.
    ``known_only``: there was no list. A few films are read at each run, the
    oldest first, and only BookMyShow's own answer takes one off."""
    from explorer import snapshot as explorer_snapshot
    from monitor import ratelimit

    report = SyncReport(pass_started_at=to_iso(begun), resumed=resumed, eligible=len(entries))
    data = explorer_snapshot.load()
    rows = {movie_from_entry(e).id: _sound_row(e) for e in entries}
    films = {movie_id: movie_from_entry(e) for movie_id, e in rows.items()}
    report.list_off = known_only
    #: Films that were on sale once: without a date from today on they have ended.
    #: One that never was (added by its link before its release) is waited for.
    were_on_sale = {i for i, e in rows.items() if known_only and e.get("bookable_dates")}
    records = _records(region_slug, rows, films, data, now_ist(), say)
    #: (film, event, date) -> (kind, text): why it did not answer
    why: dict[tuple[str, str, str], tuple[str, str]] = {}
    #: Films left out of the list that BookMyShow, asked for them, no longer has.
    taken_off: set[str] = set()
    #: ...and that is BookMyShow's answer: not asked again in this run.
    said: set[tuple[str, str, str]] = set()

    def save(movie_id: str = "", venues: Iterable[Venue] = ()) -> None:
        at = now_ist()
        for i in [movie_id] if movie_id else list(films):
            rows[i] = refresh.catalogue_entry(rows[i], records[i], films[i], at, venues)
        # The catalogue first: if the run is killed between the two, the parts
        # still count as unread and their prices are not lost.
        report.unsaved = ""
        try:
            _upsert(list(rows.values()), region_slug=region_slug, mirror=mirror, platform=platform)
            explorer_snapshot.save(data, at=at, mirror=mirror)
        except Exception as exc:  # noqa: BLE001 - reported, and the sync is not called complete
            report.unsaved = f"{type(exc).__name__}: {exc}"[:160]
            say(f"::warning::what was read could not be written ({report.unsaved})")

    def left(movie_id: str) -> list[refresh.Part]:
        return refresh.unread_since(records[movie_id], films[movie_id], begun, now_ist())

    def ask(movie_id: str) -> list[refresh.Part]:
        return [] if movie_id in taken_off else [p for p in left(movie_id) if (movie_id, p.event, p.date) not in said]

    def read(movie_id: str, part: refresh.Part) -> bool:
        """One request, stored at once. False: it did not answer. Raises
        :class:`_Stop` when BookMyShow refuses."""
        if known_only and report.requests >= KNOWN_FILMS_REQUESTS:
            raise _Stop(f"this run's {KNOWN_FILMS_REQUESTS} requests are used, the next run goes on")
        movie, rec = films[movie_id], records[movie_id]
        label = dict(movie.variants).get(part.event, "")
        name, key = f"{movie.title or movie_id} · {label or 'main event'} · {part.date or 'first date'}", (
            movie_id, part.event, part.date)
        report.requests += 1
        report.retried += key in why
        try:
            snapshot = provider.fetch(refresh.request_for(movie, part.event), [part.date] if part.date else None)
            if not snapshot.complete:
                failure = snapshot.failures[0]
                if rate_limited(failure.message):
                    raise _Stop(failure.message)
                raise (PlatformBlocked if failure.blocked else PlatformError)(failure.message)
        except _Stop:
            raise
        except PlatformNotFound as exc:
            gone = part.event != movie.event_code and refresh.not_found(rec, part, now_ist())
            if part.event == movie.event_code:
                refresh.failed(rec, part, now_ist())
                if movie_id in unlisted or movie_id in were_on_sale:
                    taken_off.add(movie_id)
                    say(f"  {name}: not in the list, and BookMyShow no longer has it")
                    return True
            if gone:
                say(f"  {name}: BookMyShow no longer has this version; it holds no shows")
            else:
                why[key] = UNAVAILABLE, str(exc)
                if part.event != movie.event_code:
                    said.add(key)
                say(f"  {name}: {exc}")
            save(movie_id)
            return gone
        except Exception as exc:  # noqa: BLE001 - one bad answer must not end the sync
            if isinstance(exc, PlatformBlocked) or rate_limited(exc):
                if held_by_gate(exc):
                    report.requests -= 1                       # nothing was sent
                raise _Stop(str(exc)) from exc
            refresh.failed(rec, part, now_ist())
            why[key] = ((NO_ANSWER, str(exc)) if isinstance(exc, PlatformError) else
                        (SOFTWARE, f"unexpected {type(exc).__name__}"))
            say(f"  {name}: {why[key][1]}")
            save(movie_id)
            return False
        snapshot = refresh.named(snapshot, label)
        settled = refresh.merge(rec, part.event, part.date, snapshot, now_ist()) is not None
        save(movie_id, snapshot.venues)
        if not settled:
            why[key] = UNAVAILABLE, ("the answer does not cover this date" if part.date else
                                     "the answer names no show and no date")
            if part.date:
                said.add(key)
            say(f"  {name}: {why[key][1]}")
            return False
        why.pop(key, None)
        return True

    gate = ratelimit.installed()
    waited = gate.hold_wait if gate is not None else None
    if gate is not None:                                       # a short hold is waited for, at the request it holds
        gate.hold_wait = max(gate.hold_wait, HELD_WAIT_MAX)
    try:
        save()
        # Films nothing is known about first, then the one read longest ago.
        never = datetime.min.replace(tzinfo=begun.tzinfo)
        order = sorted(films, key=lambda i: (i in unlisted, parse_iso(records[i].get("read_at")) or never))
        for turn in range(1 + RETRIES):
            waiting = [i for i in order if ask(i)]
            if not waiting:
                break
            if turn:
                say(f"{len(waiting)} film(s) are not complete yet: asking again ({turn} of {RETRIES})")
                provider_sleep(provider, RETRY_DELAY * turn)
            silent = 0
            for nth, movie_id in enumerate(waiting):
                if nth:
                    provider_sleep(provider, DETAIL_DELAY)
                tried: set[refresh.Part] = set()
                answered = False
                while parts := [p for p in ask(movie_id) if p not in tried]:
                    if tried:
                        provider_sleep(provider, PART_DELAY)
                    tried.add(parts[0])
                    answered = read(movie_id, parts[0]) or answered
                rec = records[movie_id]
                say(f"  {films[movie_id].title or movie_id}: {len(rec['venues'])} theatre(s), {len(rec['shows'])} "
                    f"showtime(s)" + (f", {len(left(movie_id))} read(s) missing" if left(movie_id) else ""))
                silent = 0 if answered else silent + 1
                if silent >= SILENT_FILMS:
                    say(f"  {silent} films in a row were not answered: BookMyShow is not reachable just now")
                    break
    except _Stop as exc:
        report.stopped = str(exc).rstrip(".")
        say(f"  BookMyShow is not asked further: {report.stopped}")
        save()
    finally:
        if gate is not None:
            gate.hold_wait = waited

    # A film left out of the list and sold on no date from today on has ended.
    at = now_ist()
    taken_off |= {i for i in {*unlisted, *were_on_sale} if not left(i) and not refresh.window(records[i], films[i], at)}
    for movie_id in taken_off:
        records[movie_id]["delisted_at"] = to_iso(at)         # its shows are kept a day, as for any film taken off
        del rows[movie_id], films[movie_id]
    if taken_off:
        save()
    report.eligible = len(films)
    report.unlisted = len(set(unlisted) - taken_off)
    report.listed = report.eligible - report.unlisted
    report.list_short = not known_only and (report.unlisted > max(UNLISTED_FEW, report.eligible * UNLISTED_SHARE)
                         or report.listed < expected * SHORT_SHARE)
    if report.list_short:
        say(f"::warning::BookMyShow's list names {report.listed} film(s), where {expected} were known, and leaves "
            f"out {report.unlisted} it still sells: it cannot be trusted to name them all")
    # Counted from what is stored now.
    asked = {movie_id for movie_id, *_ in why}
    for movie_id, movie in films.items():
        rec, parts = records[movie_id], refresh.parts_of(records[movie_id], movie, at)
        stamps = {(e, d): parse_iso((rec["parts"].get(f"{e}{refresh.SEP}{d}") or {}).get("read_at")) for e, d in parts}
        holes = [key for key, when in stamps.items() if when is None or when < begun]
        lost = {p.event for p in left(movie_id)}               # a 404 whose own page has not settled it
        got = len(parts) - len(holes)
        report.required += len(parts)
        report.read += got
        report.stale += sum(stamps[key] is not None for key in holes)
        report.missing += sum(stamps[key] is None for key in holes)
        if not holes and not lost:
            report.synced += 1
            continue
        if got:
            report.partial += 1
        elif movie_id in asked:
            report.failed += 1
        else:
            report.not_attempted += 1
        labels = dict(movie.variants)
        report.incomplete.append({
            "id": movie_id, "title": movie.title, "missing": [f"{labels.get(e) or 'main event'}|{d or 'first date'}" for e, d in holes],
            **dict(zip(("kind", "why"), next((w for (i, *_), w in why.items() if i == movie_id), (
                NOT_REACHED, report.stopped or "not asked"))))})
    report.attempted = report.eligible - report.not_attempted
    report.versions = sum(len(refresh.events_of(m)) for m in films.values())
    report.shows = sum(len(records[i]["shows"]) for i in films)
    report.dates = len({d for i, m in films.items() for _e, d in refresh.parts_of(records[i], m, at) if d})
    return report


def sale_dates_for_catalogue() -> list[str]:
    """The dates a per-cinema catalogue read covers: today and the next
    ``DATE_SWEEP - 1`` days (IST) — the same breadth BookMyShow's detail
    read has."""
    from datetime import timedelta as _td

    today = now_ist().date()
    return [(today + _td(days=i)).strftime("%Y%m%d") for i in range(DATE_SWEEP)]


def _rate_limited_text() -> str:
    """The BookMyShow adapter's own error text for a request BookMyShow
    answered with HTTP 429 (``platforms.bookmyshow.RATE_LIMITED_TEXT``) —
    raised as the ``PlatformRateLimited`` of a terminal read, and kept
    verbatim as the ``ReadFailure.message`` of a sibling or date read inside
    a snapshot. A 429 is never retried, so it is one attempt."""
    from platforms.bookmyshow import RATE_LIMITED_TEXT

    return RATE_LIMITED_TEXT


def rate_limited(error: BaseException | str) -> bool:
    """Is this the adapter's rate-limited error — its typed exception (a 429,
    or a request the gate held during a pause), or exactly its text — and
    not any text that merely mentions 429?"""
    from platforms.base import PlatformRateLimited
    from platforms.bookmyshow import NOT_REQUESTED_TEXT

    if isinstance(error, PlatformRateLimited):
        return True
    return str(error) in (_rate_limited_text(), NOT_REQUESTED_TEXT)


def held_by_gate(error: BaseException) -> bool:
    """Did the shared request gate hold this request back — nothing was sent
    (``PlatformRateLimited.refused``) — as opposed to BookMyShow answering
    HTTP 429? Both stop the pass (``rate_limited``); only BookMyShow's own
    refusal says anything about how much BookMyShow will answer."""
    from platforms.base import PlatformRateLimited

    return isinstance(error, PlatformRateLimited) and bool(getattr(error, "refused", False))


def snapshot_rate_limited(snapshot: Snapshot) -> bool:
    """Did any request behind this snapshot (a sibling event, a date) end in
    HTTP 429 — or go unsent after one?"""
    return any(rate_limited(failure.message) for failure in snapshot.failures)


def provider_sleep(provider, seconds: float) -> None:
    """Sleep using the provider's own sleeper, so tests stay instant."""
    getattr(provider, "_sleep", lambda _s: None)(seconds)


def resolve_url(url: str, platform: str = "bookmyshow", *, mirror: bool = True) -> dict[str, Any]:
    """Resolve one listing URL into the catalogue.

    Admin/debug path only — reachable from ``resolve_movie.py``, never from
    the UI. The user-facing flow is location -> catalogue -> movie and must
    never ask anyone for a BookMyShow URL.
    """
    snapshot = get_provider(platform).resolve(url)
    return store_snapshot(snapshot, mirror=mirror)


def add_by_link(link: str, *, mirror: bool = False) -> dict[str, Any]:
    """Take one film into the catalogue from its BookMyShow link: one request,
    for its booking page. While the list of films is not read this is how a
    new film gets there.

    A version of a film that is known in the same language (a new "Dolby
    Cinema 3D") joins that film, so its watches read it too. Raises
    :class:`PlatformError` when the link is none, or the page has no title."""
    provider, parsed = get_provider("bookmyshow"), link_parts(link)
    code, region = parsed["event_code"], parsed["region_slug"]
    rows = list_entries(region)
    owner = next((e for e in rows if code in (movie_from_entry(e).event_code, *movie_from_entry(e).variant_codes)), None)
    if owner is not None:
        return owner                                              # known: the sync and the watches read it
    snapshot = provider.resolve(parsed["url"])
    movie = snapshot.movie
    if not movie.title or movie.title == code:
        raise PlatformError("BookMyShow's page does not name the film, so it was not added.")
    # "Telugu • 2D • …": only the language is the film's.
    movie = replace(movie, language=movie.language.partition("•")[0].partition(" · ")[0].strip(), source_url=parsed["url"])
    same = (movie.title.casefold(), movie.language.casefold())
    family = next((e for e in rows if movie.language and same == (
        movie_from_entry(e).title.casefold(), movie_from_entry(e).language.casefold())), None)
    if family is None:
        return store_snapshot(replace(snapshot, movie=movie), mirror=mirror)
    known = movie_from_entry(family)
    row = {**family, "movie": asdict(replace(known, variants=(*known.variants, (code, "")))), "detail_stale": True}
    _upsert([row if e is family else e for e in rows], region_slug=region, mirror=mirror)
    return row


def link_parts(link: str) -> dict[str, str]:
    """``event_code``, ``region_slug`` and the plain ``url`` of a film's
    BookMyShow link (or bare ET code), without a date or anything else that
    was in it. Raises :class:`PlatformError` for any other text."""
    from config.locations import enabled_locations
    from platforms.bookmyshow import EVENT_CODE_RE, SITE, is_bookmyshow_url, parse_listing_url

    text = (link or "").strip()
    if len(text) > 300 or not (EVENT_CODE_RE.match(text) or is_bookmyshow_url(text)):
        raise PlatformError("That is not a BookMyShow film link. Open the film on in.bookmyshow.com and copy its address.")
    parsed = parse_listing_url(text)
    city = re.search(r"/movies/([a-z0-9-]+)/", text.lower())
    region = city.group(1) if city else parsed["region_slug"]
    if region not in {c.slug for c in enabled_locations()}:
        raise PlatformError("That link is for a city TicketRadar does not cover.")
    title = re.search(r"/movies/[^/]+/([a-z0-9-]+)/(?:buytickets/)?ET\d", text, re.IGNORECASE)
    slug = f"/{title.group(1).lower()}" if title and title.group(1).lower() != "buytickets" else ""
    return {"event_code": parsed["event_code"], "region_slug": region,
            "url": f"{SITE}/movies/{region}{slug}/buytickets/{parsed['event_code']}"}


def refresh_entry(movie_id: str, *, mirror: bool = True) -> dict[str, Any]:
    """Re-read one movie's theatres and formats."""
    entry = find_entry(movie_id)
    if entry is None:
        raise KeyError(f"{movie_id} is not in the catalogue.")
    movie = movie_from_entry(entry)
    snapshot = read_detail(get_provider(movie.platform), movie)
    return store_snapshot(snapshot, mirror=mirror)


def ensure_detail(movie_id: str, *, mirror: bool = True) -> tuple[dict[str, Any] | None, str]:
    """Make sure a movie has theatre/format detail, reading it live if not.

    Returns ``(entry, problem)``. ``problem`` is empty on success; when it is
    set the caller shows it verbatim rather than an empty theatre list.
    """
    entry = find_entry(movie_id)
    if entry is None:
        return None, "That movie is no longer in the catalogue."
    if is_detailed(entry):
        return entry, ""
    try:
        return refresh_entry(movie_id, mirror=mirror), ""
    except PlatformBlocked as exc:
        return entry, str(exc)
    except (PlatformError, KeyError) as exc:
        return entry, str(exc)


__all__ = [
    "DATE_SWEEP", "DETAIL_OVERDUE", "DETAIL_TTL", "SyncReport", "SyncStatus", "add_by_link", "ensure_detail", "entry_from_movie",
    "entry_from_snapshot", "find_entry", "is_detailed", "is_stale", "link_parts", "list_entries", "listings_from_entry",
    "listings_from_showtimes", "merge_snapshots", "movie_from_entry", "platform_of", "rate_limited", "read_detail",
    "refresh_entry", "remove_entry", "resolve_url", "sale_dates_for_catalogue", "search_entries", "siblings_changed",
    "snapshot_rate_limited", "store_snapshot", "sync_region", "sync_state", "venues_from_entry",
]
