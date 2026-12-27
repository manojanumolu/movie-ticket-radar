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

import time
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, Callable

from config.store import load_catalogue, save_catalogue
from config.timezone import now_ist, parse_iso, to_iso
from monitor import allowance, handoff, metrics, refresh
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
from platforms import get_provider, is_enabled
from platforms.base import PlatformBlocked, PlatformError, PlatformNotFound

#: How many movies a single sync will resolve theatre/format detail for.
#: Each one is its own request, so this is the difference between a polite
#: two-minute job and hammering BookMyShow a hundred times in a row.
DETAIL_LIMIT = 60

#: Gap between two films' detail reads, in seconds. The adapter keeps its
#: own one-second gap between a film's requests (dates, premium siblings);
#: this is the pause between films. From 13 Sep to 27 Nov a full pass of
#: ~140 requests at the old 1.2 s gap was answered every time; since 27 Nov
#: BookMyShow refuses the runner (HTTP 429) after roughly 20–30 requests at
#: that pace (run #239: the 22nd), so the scheduled sync now reads fewer
#: films per run, slower.
DETAIL_DELAY = 4.0
#: Gap between two requests for the same film: the adapter's own.
PART_DELAY = 1.0
#: After this many unanswered requests in a row (errors, a bot check) the
#: incremental pass stops: the source is down, not one film.
FAILURES_IN_A_ROW = 3

#: The scheduled sync's request budget (``plan_budget``): how many detail
#: requests one run may send (one event on one date each). It starts at
#: ``BUDGET_START`` — below the 21 requests run #239 had answered when its
#: 22nd was refused — grows by ``BUDGET_STEP`` after every run that used it in full
#: without a refusal, and after a refusal drops under what that run had
#: answered (``REFUSAL_MARGIN``), never below ``BUDGET_MIN``. Persisted in the city's sync record, so
#: it carries across runs.
BUDGET_START = 18
BUDGET_STEP = 8
BUDGET_MIN = 8
#: Hard cap for one run, whatever the learning says: what the shared limits
#: allow in half an hour. How many go out *close together* is not decided here:
#: BookMyShow answers about 20 in a row and refuses the next for a day, so the
#: shared gate (``monitor.allowance``) lets no more than 18 out in any ten
#: minutes, the monitors' included, and a run sends its second half after a
#: wait. That is for a runner with nothing to watch: beside watches a run stays
#: at ``allowance.CAP``. With 18 for every run (24 Dec 2026) a full pass of about 110 reads
#: took a day, not the six hours it is meant to.
BUDGET_MAX = dict(allowance.LIMITS)[allowance.HORIZON]

#: After a refusal the budget is set to what that run had answered — the
#: limit BookMyShow just showed (runs #239, #242: 21 and 20 detail requests
#: answered, the next refused) — and held there: it is probed
#: ``CEILING_PROBE`` higher only after ``CEILING_HOLD`` clean runs at it,
#: instead of climbing ``BUDGET_STEP`` a run back into the same refusal.
CEILING_HOLD = 4
#: The learned limit is set this far under what BookMyShow answered before
#: refusing (``next_budget``).
REFUSAL_MARGIN = 2
CEILING_PROBE = 2
#: What a refusal taught is kept this long. Afterwards the budget grows from
#: where it is, step by step, as if never refused; a new refusal teaches anew.
CEILING_KEPT = timedelta(days=3)

#: After a refusal, the next scheduled run inside this window reads only the
#: city listing (one request), not details: the same workload is not
#: restarted against a limit that has just said no. Shorter than the six
#: hours between slots, so the next slot always resumes.
RATE_LIMIT_COOLDOWN = timedelta(hours=2)

#: A request the shared gate held back (nothing was sent: ``held_by_gate``)
#: whose hold ends within this long is waited for once, then retried: after a
#: prolonged pause the gate spaces the first reads ``RECOVERY_SPACING`` apart,
#: and a sync that stopped there would read nothing for six hours. A longer
#: hold stops the pass. Waiting is all it does — the gate still decides.
HELD_WAIT_MAX = timedelta(seconds=90)

#: A film whose detail is older than this — the Showtime Explorer's own
#: ``MAX_AGE`` — or that was never detailed, is *overdue*: the run is
#: reported PARTIAL while any listed film is.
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


def _queue_time(entry: dict[str, Any]) -> datetime:
    """When the sync last tried this film's detail: its last unsuccessful
    attempt (``detail_failed_at``) or its last successful read
    (``resolved_at``), whichever is later. Ordering by it puts a film that
    just failed behind the others, without pretending it was refreshed."""
    times = [t for t in (parse_iso(entry.get("detail_failed_at")), parse_iso(entry.get("resolved_at"))) if t]
    return max(times) if times else datetime.min.replace(tzinfo=now_ist().tzinfo)


def _pending_order(entry: dict[str, Any]) -> tuple[bool, datetime]:
    """The detail pass's order.

    First: films with no usable detail — never detailed, or invalidated by a
    sibling change — in listing order. Then the rest, the one touched longest
    ago (:func:`_queue_time`) first.

    A film whose last attempt did not produce a complete read
    (``detail_failed_at`` is set; a complete read clears it) loses its place
    in the first group and queues with the rest by the time of that attempt.
    So a film refused on every sync (a 429 stops the pass at it) cannot hold
    the others back, in its own group or the next: every film it was ahead
    of, and every film last touched before it, gets its turn first, and it
    is tried again after them — its ``resolved_at`` untouched.

    A provisional read with no ``detail_failed_at`` — a film read for the
    first time whose read the run's rate limit cut short (``sync_region``)
    — has no usable detail either and stays in the first group: it goes
    first next time rather than behind every film read since."""
    first = (not is_detailed(entry) or bool(entry.get("detail_stale"))
             or bool(entry.get("detail_incomplete")))
    if first and not entry.get("detail_failed_at"):
        return False, datetime.min.replace(tzinfo=now_ist().tzinfo)
    return True, _queue_time(entry)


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
        "movie_count": int(raw.get("movie_count", 0) or 0),
        "strategy": raw.get("strategy", ""),
    }


#: Sync-record fields the scheduled sync carries from run to run: a run that
#: does not set them (a failed listing, an unbudgeted sync) keeps them.
CARRIED = ("request_budget", "rate_limited_at", "request_ceiling", "ceiling_clean_runs", "requests_turn")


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
    for name in ("rate_limited_at", "request_ceiling"):              # None: over, not merely unsaid
        if extra is not None and name in extra and extra[name] is None:
            record.pop(name, None)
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
        for field in ("title", "poster_url", "language", "source_url", "variants"):
            # The listing wins: it is what the user saw and clicked. Resolving
            # detail adds theatres and formats — it must never rename a movie
            # out from under the person who picked it.
            merged[field] = getattr(known, field) or merged.get(field, "")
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


# ──────────────────────────────────────────────────────────────────────────
# Syncing a city
# ──────────────────────────────────────────────────────────────────────────
def request_cost(entry: dict[str, Any]) -> int:
    """How many detail requests reading this film plans: its base event and
    every premium sibling, on each date the read covers — the platform's
    default date plus up to ``DATE_SWEEP - 1`` more it lists. A film never
    detailed is costed at the full ``DATE_SWEEP``. (A request the adapter
    retries after a 429 or 5xx counts once here; the pass stops at the
    first film a 429 refused.)"""
    movie = movie_from_entry(entry)
    dates = DATE_SWEEP
    if is_detailed(entry):
        dates = min(DATE_SWEEP, max(1, len(entry.get("bookable_dates") or ())))
    return (1 + len(movie.variant_codes)) * dates


def plan_budget(record: dict[str, Any] | None, at: datetime) -> tuple[int, datetime | None]:
    """(this run's request budget, the cooldown's end if one is running) from
    the city's last sync record. 0 while a cooldown runs."""
    record = record if isinstance(record, dict) else {}
    limited = parse_iso(record.get("rate_limited_at"))
    if limited is not None and at < limited + RATE_LIMIT_COOLDOWN:
        return 0, limited + RATE_LIMIT_COOLDOWN
    try:
        budget = int(record.get("request_budget") or BUDGET_START)
    except (TypeError, ValueError):
        budget = BUDGET_START
    return max(BUDGET_MIN, min(BUDGET_MAX, budget)), None


def next_budget(budget: int, used: int, *, throttled: bool, waiting: int,
                accepted: int | None = None, ceiling: int | None = None,
                clean_runs: int = 0) -> tuple[int, int | None, int]:
    """(next budget, ceiling, clean runs at the ceiling).

    A refusal: the budget becomes what this run had answered before it
    (``accepted``; half of what it had planned when that is unknown), and
    that becomes the ceiling. A run that had more to read than its budget
    allowed and was not refused: one step more — up to the ceiling, which is
    raised by ``CEILING_PROBE`` only after ``CEILING_HOLD`` such runs.
    Otherwise unchanged."""
    if throttled:
        # Two requests under what BookMyShow answered: on 19 and 20 Dec it
        # refused at the same count both times, so the exact count is the edge.
        limit = max(BUDGET_MIN, min(BUDGET_MAX, used // 2 if accepted is None else accepted - REFUSAL_MARGIN))
        return limit, limit, 0
    if not (budget and waiting):
        return max(BUDGET_MIN, min(BUDGET_MAX, budget or BUDGET_START)), ceiling, clean_runs
    if ceiling is None:
        return min(BUDGET_MAX, budget + BUDGET_STEP), None, 0
    clean_runs += 1
    if clean_runs >= CEILING_HOLD:
        ceiling, clean_runs = min(BUDGET_MAX, ceiling + CEILING_PROBE), 0
    return max(BUDGET_MIN, min(BUDGET_MAX, budget + BUDGET_STEP, ceiling)), ceiling, clean_runs


def _overdue(entry: dict[str, Any], at: datetime) -> bool:
    resolved = parse_iso(entry.get("resolved_at"))
    return resolved is None or at - resolved > DETAIL_OVERDUE


def _city(provider, region_slug: str, platform: str, say: Callable[[str], None]) -> tuple[list[MovieRef], dict[str, str]]:
    """The city's films and their dimensions: the list the watches asked for
    within the hour when there is one, else BookMyShow's."""
    known = handoff.listing(region_slug) if platform == "bookmyshow" else None
    if known is not None:
        at, movies, dimensions = known
        metrics.add("reused_listing")
        say(f"the city was listed for the watches at {to_iso(at)[11:16]}: not asked again")
        return movies, dimensions
    movies = _list_city(provider, region_slug)
    dimensions = dict(getattr(provider, "base_dimensions", None) or {})
    if platform == "bookmyshow":
        handoff.keep_listing(region_slug, movies, dimensions, now_ist())
    return movies, dimensions


def _list_city(provider, region_slug: str) -> list[MovieRef]:
    """The city's films. This one request counts like any other, but does not
    wait until the monitors leave room: a sync beside many monitors would
    otherwise end as an error and the list of films would age with the rest."""
    from platforms.request_gate import request_gate

    gate = request_gate()
    role = getattr(gate, "role", None)
    if role is None:
        return provider.list_movies(region_slug)
    gate.role = allowance.OTHER
    try:
        return provider.list_movies(region_slug)
    finally:
        gate.role = role


def sync_region(region_slug: str, platform: str = "bookmyshow", *, mirror: bool = False,
                detail_limit: int = DETAIL_LIMIT, detail: bool = True, budgeted: bool = False,
                on_progress: Callable[[str], None] | None = None) -> dict[str, Any]:
    """Read a city's listing and cache it. Never raises.

    Returns a summary dict. On failure the previous catalogue is left exactly
    as it was — a bot check must not be allowed to look like "the city has no
    movies today", because tomorrow the UI would show an empty grid and the
    user would believe it.

    ``budgeted`` (the scheduled sync): the detail pass sends at most the
    city's request budget (``plan_budget``, carried in its sync record) and
    nothing during a cooldown after a refusal. It reads one event on one date
    at a time, the most urgent first (:func:`_read_parts`), and stores each
    answer at once; what the budget leaves waits for the next run, its stored
    shows untouched. Without it, the pass reads whole films, unbudgeted
    (every film past ``DETAIL_TTL``, up to ``detail_limit``).
    """
    # Flushed, so each line's Actions timestamp is when it happened (the job
    # pipes stdout; buffered, every line carried the run's last timestamp).
    say = on_progress or (lambda msg: print(f"[catalogue] {msg}", flush=True))
    if not is_enabled(platform):
        # A disabled platform is never read and its catalogue never written.
        message = f"{platform} is not enabled; nothing was synced."
        say(message)
        return {"ok": False, "status": SyncStatus.ERROR, "message": message, "movies": 0}
    provider = get_provider(platform)
    started = now_ist()
    budget, cooldown_until = (plan_budget(_sync_record(region_slug, platform), started)
                              if budgeted else (None, None))

    #: This runner's allowance is shared with the monitors it is checking,
    #: which come first: plan only what they leave.
    turn = allowance.begin_turn(started) if budget and platform == "bookmyshow" else None
    try:
        return _sync_region(region_slug, platform, provider, started, budget, cooldown_until, turn, mirror=mirror,
                            detail_limit=detail_limit, detail=detail, budgeted=budgeted, say=say)
    finally:
        if turn is not None:
            allowance.end_turn(now_ist())


def _sync_region(region_slug: str, platform: str, provider, started: datetime, budget: int | None,
                 cooldown_until: datetime | None, turn: datetime | None, *, mirror: bool, detail_limit: int,
                 detail: bool, budgeted: bool, say: Callable[[str], None]) -> dict[str, Any]:
    # In its turn it takes room as it comes, one request at a time. Waiting for
    # six at once spent most of the turn: beside many watches they never come.
    room = (allowance.room_for_sync(started, **({"worth": 1} if turn is not None and allowance.TURN_S else {}))
            if budget and platform == "bookmyshow" else None)
    if budget and platform == "bookmyshow" and allowance.watched(now_ist()):
        # Beside watches a run sends no more than it always did: the watches'
        # checks come first. What stays due goes on in the next run. The same
        # where nothing plans the ten minutes (no ledger): one burst, not two.
        budget = min(budget, allowance.CAP)
    if room:
        room -= 1                                    # the city listing is one of the requests
    reserved = allowance.CAP - room if room is not None else None
    # Beside monitors, less room than a runner that sends nothing else has.
    limited = room is not None and room < min(budget, allowance.CAP - 1)
    if room is not None and room < budget and allowance.TURN_S and turn is not None:
        say(f"room for {room} request(s) beside the running monitors now; more as it comes, until "
            f"{to_iso(turn)[11:16]}")
    elif limited:
        say(f"request budget {budget} reduced to {room}: this runner's allowance is shared with the "
            "running monitors")
        budget = room

    try:
        movies, dimensions = _city(provider, region_slug, platform, say)
    except PlatformBlocked as exc:
        say(f"blocked: {exc}")
        _record_sync(region_slug, SyncStatus.BLOCKED, str(exc), mirror=mirror, platform=platform)
        return {"ok": False, "status": SyncStatus.BLOCKED, "message": str(exc), "movies": 0}
    except PlatformError as exc:
        say(f"failed: {exc}")
        _record_sync(region_slug, SyncStatus.ERROR, str(exc), mirror=mirror, platform=platform)
        return {"ok": False, "status": SyncStatus.ERROR, "message": str(exc), "movies": 0}

    # One row per film: a listing that names a film twice (two groups, a
    # repeated row) must not store it twice or read its detail twice.
    unique: dict[str, MovieRef] = {}
    for movie in movies:
        unique.setdefault(movie.id, movie)
    if len(unique) != len(movies):
        say(f"listing named {len(movies) - len(unique)} film(s) more than once; each is kept once")
    movies = list(unique.values())

    if not movies:
        say("the city listing came back empty")
        _record_sync(region_slug, SyncStatus.EMPTY, "No movies listed.", mirror=mirror, platform=platform)
        return {"ok": True, "status": SyncStatus.EMPTY, "message": "No movies listed.", "movies": 0}

    say(f"{len(movies)} movie(s) listed in {region_slug}")

    # ``dimensions``: the listing's own per row ("2D"…), kept beside the movie
    # for the Showtime Explorer; empty when the listing strategy gives none.
    # Keep whatever detail we already have; only re-read what we must.
    existing = {movie_from_entry(e).id: e for e in list_entries(region_slug, platform)}
    entries: list[dict[str, Any]] = []
    for movie in movies:
        prior = existing.get(movie.id)
        if prior and is_detailed(prior) and siblings_changed(prior, movie):
            # The listing names different premium siblings than the stored
            # detail was read with. Take the listing's film row (so the next
            # read sweeps the new siblings) but keep the last known-good
            # detail, marked for re-reading, until a complete read replaces it.
            prior = dict(prior)
            prior["movie"] = asdict(movie)
            prior["detail_stale"] = True
            entries.append(prior)
        elif prior and is_detailed(prior):
            # Carry the resolved detail forward, but take the fresher title.
            prior = dict(prior)
            stored = movie_from_entry(prior)
            prior["movie"] = asdict(
                MovieRef(
                    **{
                        **asdict(stored),
                        "title": movie.title or stored.title,
                        "poster_url": movie.poster_url or stored.poster_url,
                        "language": movie.language or stored.language,
                    }
                )
            )
            entries.append(prior)
        else:
            entries.append(entry_from_movie(movie))
            if prior and prior.get("detail_failed_at"):
                # A film never detailed keeps the record of its failed
                # attempt, or a film refused every time would be first again.
                entries[-1]["detail_failed_at"] = prior["detail_failed_at"]
        if dimensions.get(movie.event_code):
            entries[-1]["dimension"] = dimensions[movie.event_code]

    _upsert(entries, region_slug=region_slug, mirror=mirror, platform=platform)

    detailed = failed = partial = deferred = 0
    waiting = used = 0
    #: Planned requests of the films answered before a refusal: what
    #: BookMyShow accepted this run (``next_budget``).
    accepted: int | None = None
    throttled = False
    #: The shared gate held a request back (nothing sent): the pass stops,
    #: but BookMyShow refused nothing, so the budget, its ceiling and the
    #: catalogue's own cooldown learn nothing from it (``held_by_gate``).
    held: BaseException | None = None
    pending: list[dict[str, Any]] = []
    #: Films whose read the gate held after some of its requests were answered.
    interrupted = 0
    counts = _RequestCounts(budgeted)
    #: This sync's reads, kept for the Showtime Explorer's snapshot (below).
    read: list[Snapshot] = []
    #: What the incremental pass knows at its end (``_read_parts``).
    passed: _Pass | None = None
    city_read = getattr(provider, "city_snapshots", None)
    if detail and city_read is not None:
        # A provider that reads per cinema (PVR INOX) answers for every film
        # at once: one bounded sweep of the city's cinemas over the first
        # dates on sale, instead of one read per film.
        try:
            snapshots = city_read(region_slug, sale_dates_for_catalogue())
        except PlatformError as exc:
            say(f"theatre/format detail not read: {exc}")
            failed = len(entries)
        else:
            listed = {movie_from_entry(e).id for e in entries}
            for snapshot in snapshots:
                if snapshot.movie.id in listed:
                    store_snapshot(snapshot, mirror=False)
                    detailed += int(snapshot.complete)
                    partial += int(not snapshot.complete)
    elif detail and budgeted:
        if budget == 0 and not limited:
            say(f"detail refresh paused until {to_iso(cooldown_until)[:16]} (cooldown after BookMyShow "
                "rate-limited a sync); stored detail kept")
        passed = _read_parts(provider, region_slug, entries, budget=budget or 0, film_limit=detail_limit,
                             counts=counts, mirror=mirror, platform=platform, say=say, until=turn)
        detailed, partial, failed = passed.refreshed, passed.partial, passed.failed
        used, waiting, deferred = passed.used, passed.waiting, passed.deferred
        throttled, held, interrupted = passed.throttled, passed.held, passed.interrupted
        accepted = counts.accepted(passed.answered) if throttled else None
    elif detail:
        # Never-detailed films first — with them, films whose detail a sibling
        # change invalidated (they used to be emptied and so came first) —
        # then the stalest. A film whose last attempt failed queues with the
        # stale ones by that attempt's time (``_pending_order``), so one that
        # keeps failing rotates behind the rest instead of being first
        # every time.
        pending = sorted((e for e in entries if not is_detailed(e) or is_stale(e)),
                         key=_pending_order)[:detail_limit]
        say(f"resolving theatres/formats for {len(pending)} movie(s)")
        for index, entry in enumerate(pending):
            movie = movie_from_entry(entry)
            used += request_cost(entry)
            if index:
                provider_sleep(provider, DETAIL_DELAY)
            attempted = now_ist()
            holds: list = []
            try:
                # A short hold is waited for by the gate itself, at the very
                # request that met it (``gate.hold_wait``): nothing already
                # answered is asked again.
                snapshot = read_detail(provider, movie, stop_on_rate_limit=True, holds=holds)
            except PlatformError as exc:
                if held_by_gate(exc):
                    held = exc
                    deferred = len(pending) - index
                    say(f"  {movie.title or movie.event_code}: {exc} — kept in the queue")
                    break
                failed += 1
                _mark_failed(movie.id, attempted, mirror=False)
                say(f"  {movie.title or movie.event_code}: {exc}")
                if rate_limited(exc):
                    throttled = True
                    deferred = len(pending) - index - 1
                    break
                continue
            except Exception as exc:  # noqa: BLE001 - one bad movie must not end the sync
                failed += 1
                _mark_failed(movie.id, attempted, mirror=False)
                say(f"  {movie.title or movie.event_code}: unexpected {type(exc).__name__}")
                continue
            refused = snapshot_rate_limited(snapshot)
            _store_detail(snapshot, attempted,
                          record_failure=refused or not holds)
            # Every read is kept for the Explorer; whether a partial one may
            # replace the film's record is decided when it is published
            # (``record_explorer_snapshot``), on the Explorer's own record —
            # not the catalogue row, which can disagree with it.
            read.append(snapshot)
            detailed += int(snapshot.complete)
            partial += int(not snapshot.complete)
            if not snapshot.complete:
                say(f"  {snapshot.movie.title}: {len(snapshot.failures)} listing read(s) incomplete")
            say(
                f"  {snapshot.movie.title}: {len(snapshot.venues)} theatre(s), "
                f"{len(snapshot.showtimes)} showtime(s)"
            )
            if refused:
                throttled = True
                deferred = len(pending) - index - 1
                break
            if holds:
                held = holds[0]
                deferred = len(pending) - index - 1
                say(f"  {snapshot.movie.title}: further dates held by the shared BookMyShow gate; "
                    "the pass stops here")
                break
        if held is not None:
            say(f"  held by the shared BookMyShow gate ({held}); detail pass stopped, nothing more sent; "
                f"{deferred} movie refresh(es) wait for the next sync")
        if throttled:
            say(f"  rate limited by BookMyShow (HTTP 429): detail pass stopped; "
                f"{deferred} movie refresh(es) skipped until the next sync")

    if detail and platform == "bookmyshow" and passed is None:
        record_explorer_snapshot(region_slug, read, entries, mirror=mirror, say=say)

    counts.close()
    incomplete = failed + partial + deferred
    finished = now_ist()
    overdue = 0
    if passed is not None:
        overdue = passed.overdue
    elif budgeted and detail:
        current = {movie_from_entry(e).id: e for e in list_entries(region_slug, platform)}
        overdue = sum(_overdue(current.get(movie_from_entry(e).id, e), finished) for e in entries)
    paused = budget == 0 and waiting > 0 and not limited
    #: Every planned detail read was carried out (a budget's backlog is
    #: planned for later runs and does not make a run incomplete); an
    #: interrupted, refused, failed or partly read pass, or a cooldown run
    #: that read nothing, did not.
    complete = not (held is not None or throttled or failed or partial or deferred or paused)
    status = (SyncStatus.PARTIAL if incomplete or throttled or overdue or paused or held is not None
              else SyncStatus.OK)
    message = " ".join(part for part in (
        (f"Showtime details could not be fully refreshed for {incomplete} movie(s). "
         "Some theatres, formats or showtimes may be missing.") if incomplete or throttled else "",
        (f"BookMyShow rate-limited the refresh (HTTP 429); it stopped early and skipped "
         f"{deferred} movie refresh(es).") if throttled else "",
        (f"The shared BookMyShow rate-limit gate held the refresh; {deferred} movie refresh(es) wait for "
         "the next sync.") if held is not None and not throttled else "",
        (f"Detail refresh paused until {to_iso(cooldown_until)[11:16]} after BookMyShow rate-limited a "
         f"sync; {waiting} movie(s) wait, their stored details kept.") if paused else "",
        (f"{overdue} movie(s) have details older than {int(DETAIL_OVERDUE.total_seconds() // 3600)} h "
         "or none yet; they are refreshed a few per sync to stay within BookMyShow's limits.")
        if overdue else "",
    ) if part) if status is SyncStatus.PARTIAL else ""
    extra = None
    if budget is not None:
        previous = _sync_record(region_slug, platform)
        try:
            ceiling = int(previous["request_ceiling"]) if previous.get("request_ceiling") is not None else None
            clean_runs = int(previous.get("ceiling_clean_runs") or 0)
        except (TypeError, ValueError):
            ceiling, clean_runs = None, 0
        refused_at = parse_iso(previous.get("rate_limited_at"))
        if refused_at is not None and finished - refused_at > CEILING_KEPT:
            ceiling, clean_runs = None, 0
        if budget and (throttled or not limited):
            following, ceiling, clean_runs = next_budget(
                budget, used, throttled=throttled, waiting=waiting, accepted=accepted,
                ceiling=ceiling, clean_runs=clean_runs)
        else:   # a cooldown run, or one the monitors left little room: the budget it found stands
            following = plan_budget({**previous, "rate_limited_at": None}, finished)[0]
        extra = {
            "request_budget": following,
            "request_ceiling": ceiling,
            "ceiling_clean_runs": clean_runs,
            "requests_planned": used,
            "requests_sent": counts.sent(),
            "requests_answered": counts.answered(),
            # What this runner kept for its monitors; None where it has no ledger.
            "requests_reserved": reserved,
            "details_refreshed": detailed + partial,
            "details_waiting": waiting + deferred,
            "details_overdue": overdue,
            **(passed.record() if passed is not None else {}),
            "rate_limited_at": to_iso(finished) if throttled else previous.get("rate_limited_at"),
        }
        say(f"budget: {used} of {budget} request(s) planned; next sync's budget {extra['request_budget']}"
            + (f"; cooldown until {to_iso(finished + RATE_LIMIT_COOLDOWN)[:16]}" if throttled else ""))
    say(f"outcome: {status.value} — listed {len(entries)}, planned {passed.films if passed is not None else len(pending)}, "
        f"planned requests {used}, sent {counts.sent()}, answered {counts.answered()}, "
        f"complete {detailed}, partial {partial}, failed {failed}, interrupted {interrupted}, "
        f"deferred {deferred + waiting}, overdue {overdue}"
        + (", rate limited by BookMyShow" if throttled else "")
        + (", held by the shared gate" if held is not None and not throttled else ""))
    extra = {**(extra or {}), "outcome": "complete" if complete else "incomplete",
             **({"outcome_why": "no room"} if not complete and not (throttled or failed or partial)
                and getattr(held, "reason", "") in (allowance.SPENT, allowance.KEPT_FOR_CHECKS) else {})}
    _record_sync(region_slug, status, message, movie_count=len(entries), mirror=mirror, platform=platform,
                 extra=extra)
    return {
        "ok": True,
        "status": status,
        "complete": complete,
        "movies": len(entries),
        **({"held": True, "deferred": deferred} if held is not None and not throttled else {}),
        "detailed": detailed,
        "failed": failed,
        "partial": partial,
        **({"throttled": True, "deferred": deferred} if throttled else {}),
        **({"budget": budget, "planned": used, "waiting": waiting, "overdue": overdue}
           if budget is not None else {}),
    }


@dataclass
class _Pass:
    """What one incremental detail pass (:func:`_read_parts`) did."""

    used: int = 0            # requests planned and started
    answered: int = 0        # parts BookMyShow answered
    films: int = 0           # films with at least one part asked
    refreshed: int = 0       # films every asked part of which was answered
    partial: int = 0         # films with some parts answered and some failed
    failed: int = 0          # films with only failed parts
    waiting: int = 0         # films with parts due that the budget left
    deferred: int = 0        # films with parts due left by a refusal or a hold
    interrupted: int = 0     # of those, films this run had started
    overdue: int = 0         # films whose nearest date is not known or is too old
    taken: int = 0           # reads taken over from the watches
    throttled: bool = False
    stopped: bool = False    # too many requests in a row were not answered
    held: BaseException | None = None
    totals: dict[str, int] = field(default_factory=dict)

    def record(self) -> dict[str, Any]:
        return dict(self.totals)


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


def _take_in(records: dict[str, Any], films: dict[str, MovieRef], region_slug: str, fresh: dict[str, list[Venue]],
             say: Callable[[str], None], done: set[tuple], *, after: datetime | None = None) -> int:
    """Put what the watches were answered (``monitor.handoff``) into the
    films' records, exactly as an answer of the sync's own, each as old as it
    is, and only what the sync would have asked for itself by now. The file is
    public: films whose times are always minutes old would tell which ones
    somebody watches. ``done``: those looked at before, each only once.
    Returns how many reads were taken in."""
    from platforms.bookmyshow import BookMyShowProvider

    owner = {code: (movie_id, label) for movie_id, movie in films.items() for code, label in refresh.events_of(movie)}
    reader, taken, now = BookMyShowProvider(session=object()), 0, now_ist()
    due = {movie_id: {(p.event, p.date) for p in refresh.due(records[movie_id], movie, now)}
           for movie_id, movie in films.items() if movie_id in records}
    for at, event, date, payload in handoff.kept(region_slug, after):
        movie_id, label = owner.get(event, ("", ""))
        rec = records.get(movie_id)
        if (at, event, date) in done:
            continue
        done.add((at, event, date))
        if rec is None or not any(e == event for e, _ in due[movie_id]):
            continue
        # A watch on a date not on sale yet was answered with another day's
        # listing, whole, and that one the catalogue can use.
        date = reader.answers_for(payload, date)
        if date and date < now_ist().strftime("%Y%m%d"):
            continue
        part = rec["parts"].get(f"{event}{refresh.SEP}{date}") or {}
        seen = [parse_iso(part.get(k)) for k in ("read_at", "failed_at")]
        about = rec["events"].get(event) or {}
        if not date or date not in (about.get("dates") or ()):
            seen.append(parse_iso(about.get("at")))        # "not on sale" leaves no part behind
        if any(t is not None and t >= at for t in seen):
            continue
        if date and not {(event, date), (event, "")} & due[movie_id]:
            continue
        try:
            snapshot = refresh.named(reader.read_kept(payload, refresh.request_for(films[movie_id], event), at), label)
            answered = refresh.merge(rec, event, date, snapshot, now_ist())
        except Exception as exc:  # noqa: BLE001 - then it is asked for as before
            say(f"::warning::an answer the watches read could not be used ({type(exc).__name__})")
            continue
        fresh.setdefault(movie_id, []).extend(snapshot.venues)
        taken += answered is not None
        metrics.add("reused_by_sync", int(answered is not None))
    return taken


def absorb(region_slug: str, platform: str = "bookmyshow", *, mirror: bool = False,
           say: Callable[[str], None] = lambda text: print(f"[catalogue] {text}", flush=True)) -> int:
    """Write for the pages what the watches read and a sync would have to ask
    for by now. Sends nothing, and is no sync: the time of the last one stays.
    Returns how many reads were taken in; 0 when there was none to write."""
    from explorer import snapshot as explorer_snapshot
    from platforms.bookmyshow import BookMyShowProvider

    data, now, news, reader = explorer_snapshot.load(), now_ist(), False, BookMyShowProvider(session=object())
    entries = list_entries(region_slug, platform)
    events = {code: movie_from_entry(e).id for e in entries for code, _ in refresh.events_of(movie_from_entry(e))}
    for at, event, date, payload in handoff.kept(region_slug):
        date = reader.answers_for(payload, date)
        rec = data["movies"].get(events.get(event, ""))
        parts = rec.get("parts") if isinstance(rec, dict) else None
        read = (parts.get(f"{event}{refresh.SEP}{date}") or {}).get("read_at") if isinstance(parts, dict) else None
        known = parse_iso(read) if isinstance(read, str) else None
        news = news or event in events and bool(date) and (known is None or now - known >= min(refresh.NEAR))
    if not news:
        return 0
    counts = _RequestCounts(False)
    try:
        passed = _read_parts(None, region_slug, entries, budget=0, film_limit=0, counts=counts,
                             mirror=mirror, platform=platform, say=say)
    finally:
        counts.close()
    say(f"{passed.taken} read(s) of the watches written for the pages at {to_iso(now)[11:16]}; nothing was requested")
    return passed.taken


#: While the sync has its turn it looks for room this often.
TURN_STEP_S = 30.0
MAX_WAITS = int(allowance.TURN_S / TURN_STEP_S)
_sleep = time.sleep


def _worth_waiting(exc: BaseException, turn: datetime | None) -> bool:
    """Held only by the request limit, and the sync's turn is not over. A
    pause, a refusal or a state nobody can verify is never waited out here."""
    reason = getattr(exc, "reason", "")
    return (turn is not None and now_ist() + timedelta(seconds=TURN_STEP_S) < turn
            and reason in (allowance.SPENT, allowance.KEPT_FOR_CHECKS))


def _read_parts(provider, region_slug: str, entries: list[dict[str, Any]], *, budget: int, film_limit: int,
                counts: _RequestCounts, mirror: bool, platform: str, say: Callable[[str], None],
                until: datetime | None = None) -> _Pass:
    """The scheduled sync's detail pass: one request at a time, the most
    urgent (film, event, date) of the whole city next (``monitor.refresh``),
    until the budget is spent, nothing is due, BookMyShow refuses or the
    shared gate holds. Every answer is written to disk before the next request,
    so a refusal, a timeout or a crash of the sync loses nothing already
    answered; the files are committed when it ends (``tools.bms_requests``),
    so only a runner that disappears takes its last answers with it."""
    from explorer import snapshot as explorer_snapshot

    out = _Pass()
    data = explorer_snapshot.load()
    records = data["movies"]
    rows = {movie_from_entry(e).id: _sound_row(e) for e in entries}
    films = {movie_id: movie_from_entry(e) for movie_id, e in rows.items()}
    order = {movie_id: i for i, movie_id in enumerate(films)}
    begun = now_ist()
    for movie_id, movie in films.items():
        try:
            rec = refresh.adopt(records.get(movie_id), movie, rows[movie_id], begun)
            rec.pop("delisted_at", None)
            removed = refresh.tidy(rec, movie, begun)
            refresh.due(rec, movie, begun)
            refresh.catalogue_entry(rows[movie_id], rec, movie, begun)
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
                rec["delisted_at"] = to_iso(begun)
            elif begun - gone >= refresh.FILM_GONE_AFTER:
                del records[movie_id]

    fresh: dict[str, list[Venue]] = {}
    saved = [True]
    looked = now_ist()
    done: set[tuple] = set()
    out.taken = _take_in(records, films, region_slug, fresh, say, done)
    if out.taken:
        say(f"{out.taken} event-and-date read(s) taken over from the watches: not asked again")

    def save() -> None:
        at = now_ist()
        for movie_id, movie in films.items():
            rows[movie_id] = refresh.catalogue_entry(rows[movie_id], records[movie_id], movie, at,
                                                     fresh.pop(movie_id, ()))
        # The catalogue first: if the run is killed between the two, the parts
        # still count as unread and their prices are not lost.
        _upsert(list(rows.values()), region_slug=region_slug, mirror=mirror, platform=platform)
        try:
            explorer_snapshot.save(data, at=at, mirror=mirror)
        except Exception as exc:  # noqa: BLE001 - reported; the catalogue above holds what was read
            if saved[0]:
                say(f"::warning::the showtimes record could not be written ({type(exc).__name__}: {exc}); "
                    "what this sync reads will be read again")
            saved[0] = False

    good: set[str] = set()
    bad: set[str] = set()
    last, misses, waits = "", 0, 0

    def queue() -> list[refresh.Part]:
        at = now_ist()
        waiting = [p for m, movie in films.items() for p in refresh.due(records[m], movie, at)
                   if p.key not in tried.get(m, ())]
        return sorted(waiting, key=lambda p: (p.tier, p.deadline, order[p.movie_id]))

    tried: dict[str, set[str]] = {}
    turn = _sync_record(region_slug, platform).get("requests_turn")
    turn = turn if type(turn) is int and turn >= 0 else 0      # goes on from run to run: some send very few
    waiting = queue()
    save()
    say(f"{len(waiting)} request(s) due for {len({p.movie_id for p in waiting})} movie(s); "
        f"this run may send {budget}")
    while waiting:
        # What was really sent counts, a request the adapter retried included.
        if max(out.used, counts.sent()) >= budget:
            break
        since, looked = looked, now_ist()
        if more := _take_in(records, films, region_slug, fresh, say, done, after=since - timedelta(minutes=1)):
            out.taken += more                      # a watch was answered meanwhile
            waiting = queue()
            continue
        allowed = [p for p in waiting if p.movie_id in tried or len(tried) < film_limit]
        if not allowed:
            break
        part = refresh.choose(allowed, turn + out.used + 1)
        movie = films[part.movie_id]
        if last:
            provider_sleep(provider, PART_DELAY if last == part.movie_id else DETAIL_DELAY)
        last = part.movie_id
        first = out.used == 0
        name = f"{movie.title or movie.event_code} · {dict(movie.variants).get(part.event) or 'main event'}" \
               f" · {part.date or 'first date'}"
        tried.setdefault(part.movie_id, set()).add(part.key)
        out.used += 1
        rec = records[part.movie_id]
        try:
            # A short hold is waited for by the gate itself, at the very
            # request that met it (``gate.hold_wait``).
            snapshot = provider.fetch(refresh.request_for(movie, part.event), [part.date] if part.date else None)
            if not snapshot.complete:
                raise PlatformError(snapshot.failures[0].message)
        except PlatformNotFound as exc:
            if part.event == movie.event_code:
                bad.add(part.movie_id)
                refresh.failed(rec, part, now_ist())
                say(f"  {name}: {exc}")
            else:
                out.answered += 1
                good.add(part.movie_id)
                gone = refresh.not_found(rec, part, now_ist())
                say(f"  {name}: no such event (HTTP 404)" + ("; it holds no shows" if gone else
                                                             "; what is stored stays, and its own page is asked next"))
        except Exception as exc:  # noqa: BLE001 - one bad answer must not end the sync
            if held_by_gate(exc):
                out.used -= 1                          # nothing was sent
                if waits < MAX_WAITS and _worth_waiting(exc, until):
                    waits += 1
                    tried[part.movie_id].discard(part.key)
                    _sleep(TURN_STEP_S)
                    waiting = queue()
                    continue
                out.held = exc
                say(f"  {name}: {exc} — nothing sent; everything already answered is stored")
                break
            say(f"  {name}: {exc if isinstance(exc, PlatformError) else f'unexpected {type(exc).__name__}'}")
            if rate_limited(exc):
                # The run's limit, not this part's fault — unless it was the
                # run's first request: then it moves behind the others, so
                # one request that is always refused cannot block the queue.
                out.throttled = True
                if first:
                    refresh.failed(rec, part, now_ist())
                    save()
                break
            bad.add(part.movie_id)
            refresh.failed(rec, part, now_ist())
            metrics.add("failed")
            misses += 1
            if misses >= FAILURES_IN_A_ROW:
                say(f"  {misses} requests in a row were not answered: the pass stops here instead of asking "
                    "for more")
                out.stopped = True
                save()
                break
        else:
            misses = 0
            out.answered += 1
            good.add(part.movie_id)
            snapshot = refresh.named(snapshot, dict(movie.variants).get(part.event, ""))
            answered = refresh.merge(rec, part.event, part.date, snapshot, now_ist())
            fresh.setdefault(part.movie_id, []).extend(snapshot.venues)
            if answered is None:
                bad.add(part.movie_id)
                say(f"  {name}: the answer " + ("does not cover this date" if part.date else "names no show and no date")
                    + "; nothing is taken from it as known, and it is asked again later")
                save()
                waiting = queue()
                continue
            say(f"  {name}: {len(snapshot.venues)} theatre(s), {len(snapshot.showtimes)} showtime(s)"
                + (f" for {answered}" if answered and not part.date else ""))
        save()
        waiting = queue()

    out.films = len(tried)
    out.refreshed, out.partial, out.failed = len(good - bad), len(good & bad), len(bad - good)
    at = now_ist()
    still_due = [p for m, movie in films.items() for p in refresh.due(records[m], movie, at)]
    left = {p.movie_id for p in still_due}
    if out.throttled or out.stopped or out.held is not None:
        out.deferred = len(left)
        out.interrupted = len(left & good)
    else:
        out.waiting = len(left)
    known = [refresh.coverage(records[m], movie, at) for m, movie in films.items()]
    if budget:
        metrics.add("already_fresh", sum(k["parts"] for k in known) - len(still_due) - out.answered)
    out.overdue = sum(bool(k["overdue"]) for k in known)
    out.totals = {
        "parts_total": sum(k["parts"] for k in known),
        "parts_unread": sum(k["unread"] for k in known),
        "parts_expired": sum(k["expired"] for k in known),
        "parts_recent": sum(k["recent"] for k in known),
        "films_never_read": sum(bool(k["never"]) for k in known),
        "parts_waiting": len(still_due),
        "requests_turn": (turn + out.used) % refresh.FURTHER_EVERY,
    }
    if not saved[0]:
        out.failed += 1
    say(f"coverage: {out.totals['parts_total'] - out.totals['parts_unread'] - out.totals['parts_expired']} of "
        f"{out.totals['parts_total']} film/event/date reads can be shown, {out.totals['parts_recent']} were read in the last "
        f"{int(refresh.TARGET.total_seconds() // 3600)} h; {out.totals['parts_waiting']} due")
    return out


def record_explorer_snapshot(region_slug: str, snapshots: list[Snapshot], entries: list[dict[str, Any]],
                             *, mirror: bool, say: Callable[[str], None]) -> None:
    """Keep the times this sync just read for the Showtime Explorer
    (``explorer.snapshot``). The responses are already in hand — nothing
    more is requested — and it is strictly best-effort: whatever goes wrong
    here is logged and the catalogue, written above, is untouched.

    An incomplete read never replaces a film's complete record that is still
    offered (:func:`_offered_complete`). That is decided here, at
    publication, against one reference time — the same one the file is
    written with — so a record that expires while the detail pass runs no
    longer counts, and the partial read (with its ``missing_dates`` and its
    own ``read_at``) is published in its place."""
    try:
        from explorer import snapshot as explorer_snapshot

        at = now_ist()
        existing = explorer_snapshot.load()
        publish = [s for s in snapshots
                   if s.complete or not _offered_complete(existing, s.movie.id, at)]
        kept = explorer_snapshot.record(region_slug, publish,
                                        listed_ids={movie_from_entry(e).id for e in entries},
                                        mirror=mirror, at=at)
        held = len(snapshots) - len(publish)
        say(f"showtimes snapshot: {len(publish)} film(s) re-read, {kept} kept"
            + (f", {held} incomplete read(s) not replacing a complete record" if held else ""))
    except Exception as exc:  # noqa: BLE001 - the Explorer's snapshot must never fail a sync
        say(f"showtimes snapshot not written ({type(exc).__name__}: {exc})")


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


class _RequestCounts:
    """What this sync actually sent and had answered, from the process's
    shared gate (``SharedGate.sent`` / ``.ok``). While it runs, a budgeted
    sync lets the gate wait out holds of up to ``HELD_WAIT_MAX`` at the
    request that met them. Without a shared gate (tests with a fake provider,
    an unbudgeted run) the planned counts stand in."""

    def __init__(self, budgeted: bool):
        from monitor import ratelimit

        self.gate = ratelimit.installed()
        self._sent0 = self.gate.sent if self.gate is not None else 0
        self._ok0 = self.gate.ok if self.gate is not None else 0
        self._wait0 = self.gate.hold_wait if self.gate is not None else None
        self._role0 = self.gate.role if self.gate is not None else None
        if self.gate is not None:
            self.gate.role = allowance.SYNC
        if self.gate is not None and budgeted:
            self.gate.hold_wait = max(self.gate.hold_wait, HELD_WAIT_MAX)

    def sent(self) -> int:
        return self.gate.sent - self._sent0 if self.gate is not None else 0

    def answered(self) -> int:
        return self.gate.ok - self._ok0 if self.gate is not None else 0

    def accepted(self, planned: int) -> int:
        """What BookMyShow answered before a refusal: the actual count when
        the gate saw the requests, else the planned stand-in."""
        return self.answered() if self.gate is not None and self.sent() else planned

    def close(self) -> None:
        if self.gate is not None and self._wait0 is not None:
            self.gate.hold_wait = self._wait0
            self.gate.role = self._role0


def snapshot_rate_limited(snapshot: Snapshot) -> bool:
    """Did any request behind this snapshot (a sibling event, a date) end in
    HTTP 429 — or go unsent after one?"""
    return any(rate_limited(failure.message) for failure in snapshot.failures)


def _offered_complete(data: dict[str, Any], movie_id: str, at: datetime) -> bool:
    """Is the film's Showtime Explorer record complete (no ``missing_dates``)
    and still offered at ``at`` (``explorer.snapshot.movie_record``: not
    older than its ``MAX_AGE``, the boundary included)? Each record is judged
    on its own: a missing or malformed one is simply not a complete record,
    and never affects another film's."""
    try:
        from explorer import snapshot as explorer_snapshot

        rec = explorer_snapshot.movie_record(movie_id, at=at, data=data)
        return isinstance(rec, dict) and not rec.get("missing_dates")
    except Exception:  # noqa: BLE001 - one unreadable record is just not a complete one
        return False


def _store_detail(snapshot: Snapshot, attempted: datetime, *, record_failure: bool = True) -> bool:
    """The scheduled sync's write of one film's read to the catalogue.
    Returns whether it was written.

    A complete read replaces the stored detail and clears any invalidation.
    An incomplete read is stored only for a film never detailed before
    (flagged ``detail_incomplete``); it never replaces detail already stored,
    so the last good theatres, formats, dated listings and showtimes — and
    their ``resolved_at`` — stay as they were. An incomplete read is
    recorded as a failed attempt (``detail_failed_at``) for the next sync's
    ordering — unless ``record_failure`` is False (the run's own rate limit
    cut it short: the film keeps its place); a complete one writes a fresh
    entry without it."""
    previous = find_entry(snapshot.movie.id)
    written = snapshot.complete or previous is None or not is_detailed(previous)
    if written:
        store_snapshot(snapshot, mirror=False)
    if not snapshot.complete and record_failure:
        _mark_failed(snapshot.movie.id, attempted, mirror=False)
    return written


def _mark_failed(movie_id: str, at: datetime, *, mirror: bool) -> None:
    """Record that the sync's attempt at this film's detail at ``at`` did not
    produce a complete read — and nothing else: ``resolved_at`` (the last
    successful read) is not touched."""
    platform = platform_of(movie_id)
    catalogue = load_catalogue(platform)
    for entry in catalogue.get("movies", []):
        if isinstance(entry, dict) and entry.get("movie") and movie_from_entry(entry).id == movie_id:
            entry["detail_failed_at"] = to_iso(at)
            save_catalogue(catalogue, mirror=mirror, platform=platform)
            return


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
    "BUDGET_START",
    "DATE_SWEEP",
    "DETAIL_LIMIT",
    "DETAIL_OVERDUE",
    "DETAIL_TTL",
    "RATE_LIMIT_COOLDOWN",
    "SyncStatus",
    "ensure_detail",
    "entry_from_movie",
    "entry_from_snapshot",
    "find_entry",
    "is_detailed",
    "is_stale",
    "listings_from_entry",
    "listings_from_showtimes",
    "merge_snapshots",
    "absorb",
    "next_budget",
    "plan_budget",
    "platform_of",
    "rate_limited",
    "sale_dates_for_catalogue",
    "snapshot_rate_limited",
    "read_detail",
    "list_entries",
    "movie_from_entry",
    "refresh_entry",
    "remove_entry",
    "request_cost",
    "resolve_url",
    "search_entries",
    "siblings_changed",
    "store_snapshot",
    "sync_region",
    "sync_state",
    "venues_from_entry",
]
