"""The catalogue as the UI reads it — parsed once, served from cache.

``monitor.catalogue`` reads and parses ``data/catalogue.json`` on every call,
and a single Streamlit rerun used to ask it a dozen times: the theatre count
on the platform card, the movie grid, the search, every summary row, the
step being drawn. At 140 KB that is most of what made Home feel slow.

The catalogue only changes when the sync job commits a new file, so the
parsed view is cached on the file's *content* (path + digest) and invalidates
itself the moment the file does. Hashing 140 KB is well under a millisecond;
parsing it a dozen times was not.

This is a read-only view. Nothing here writes, and nothing here talks to
BookMyShow — ``monitor.catalogue`` stays the single source for the sync job
and the worker, and everything below is derived from what it stored.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

import streamlit as st

from config import store
from config.theatre_capabilities import premium_formats
from monitor import catalogue, engine, engine_catalogue
from config.timezone import now_ist, parse_iso
from monitor.models import MovieRef, Venue, dedupe, describe_date_codes, is_infinity_vision, normalise_format
from platforms import DEFAULT_PLATFORM, is_enabled
from platforms.bookmyshow import clean_format, split_venue_name


@dataclass(frozen=True)
class MovieCard:
    """One selectable movie, with the numbers the picker shows next to it."""

    id: str
    title: str
    language: str
    poster_url: str
    venue_count: int
    showtime_count: int
    rank: int                 # position in BookMyShow's own listing order
    #: Only while the engine is on (``monitor.engine_catalogue``): ``now``,
    #: ``soon`` (listed, from a later date on) or ``saved`` (known from before).
    shelf: str = ""
    new: bool = False
    cinemas: int = 0          # the engine's theatres that list it from today on
    first_date: str = ""      # the first of those dates
    saved_from: str = ""      # a saved film: what it is known from
    tell: str = ""            # what tells it apart from another of the same name

    def _when(self) -> str:
        if self.shelf == "saved":
            return self.saved_from
        where = f"{self.cinemas} cinema{'s' if self.cinemas != 1 else ''}"
        return f"{where} · from {describe_date_codes([self.first_date])}" if self.shelf == "soon" else where

    @property
    def label(self) -> str:
        """What the search box shows: title · language · theatre count. Never a code."""
        if self.shelf:
            return " · ".join(p for p in (self.title, self.language, self.tell, "new" if self.new else "", self._when()) if p)
        parts = [self.title]
        if self.language:
            parts.append(self.language)
        parts.append(f"{self.venue_count} theatre{'s' if self.venue_count != 1 else ''}"
                     if self.venue_count else "no theatres yet")
        return " · ".join(parts)

    @property
    def meta(self) -> str:
        if self.shelf:
            return " · ".join(p for p in (self.language, self.tell, self._when()) if p)
        if not self.venue_count:
            return f"{self.language} · no theatres yet" if self.language else "no theatres yet"
        theatres = f"{self.venue_count} theatre{'s' if self.venue_count != 1 else ''}"
        return f"{self.language} · {theatres}" if self.language else theatres


@dataclass(frozen=True)
class CatalogueView:
    slug: str
    entries: list[dict[str, Any]]
    movies: list[MovieCard]
    by_id: dict[str, dict[str, Any]]
    venues_by_id: dict[str, list[Venue]]
    theatre_count: int
    sync: dict[str, Any]
    labels: dict[str, str] = field(default_factory=dict)   # search label -> movie id
    #: Every theatre the catalogue has seen in this city, by BookMyShow venue
    #: code, with every format ever seen there. This is what lets a theatre be
    #: watched *before* it lists a film: the code the worker will match on,
    #: and the formats it is known to run, both come from real listings.
    directory: dict[str, Venue] = field(default_factory=dict)


# ──────────────────────────────────────────────────────────────────────────
# Cache keyed on the file's content
# ──────────────────────────────────────────────────────────────────────────
#: The last digest computed, against the file's stat that produced it.
#: ``view()`` is called a dozen times per rerun (every lookup goes through
#: it) and each call was reading and hashing the whole catalogue — 140 KB,
#: twelve times, for a key that had not changed. The file is only ever
#: rewritten when its content differs (``store.sync_from_github``,
#: ``catalogue.sync_region``), so an unchanged ``(mtime_ns, size)`` means an
#: unchanged digest; the content is hashed again only when the stat moves.
_last_stat: tuple[str, int, int] | None = None
_last_digest: str = ""


def current_platform() -> str:
    """The platform this session is setting up a monitor on.

    Only an *enabled* platform the person chose counts; anything else —
    no choice, a disabled platform, no session at all — is BookMyShow, so
    with PVR INOX switched off every screen reads exactly what it always
    did."""
    try:
        chosen = st.session_state.get("platform")
    except Exception:  # noqa: BLE001 - no Streamlit session (the worker, a test)
        chosen = None
    return chosen if isinstance(chosen, str) and chosen and is_enabled(chosen) else DEFAULT_PLATFORM


def _signature(platform: str = DEFAULT_PLATFORM) -> tuple[str, str]:
    global _last_stat, _last_digest
    path = store.catalogue_file(platform)
    try:
        st_ = path.stat()
        stat = (str(path), st_.st_mtime_ns, st_.st_size)
    except OSError:
        _last_stat, _last_digest = None, ""
        return str(path), ""
    if stat != _last_stat:
        try:
            _last_digest = hashlib.blake2b(path.read_bytes(), digest_size=16).hexdigest()
        except OSError:
            _last_digest = ""
        _last_stat = stat
    return str(path), _last_digest


@st.cache_resource(show_spinner=False, max_entries=16)
def _build(signature: tuple[str, str], slug: str, platform: str = DEFAULT_PLATFORM,
           _engine: Any = None) -> CatalogueView:
    """Parse once per (file content, city). ``signature`` is only the cache
    key; ``_engine`` is what its engine part stands for, given by the caller:
    sessions that hold different readings must never share one."""
    entries = catalogue.list_entries(slug, platform)
    if _engine is not None:
        # What the engine read at its theatres since (monitor.engine_catalogue).
        entries = engine_catalogue.merged(entries, _engine.days, slug, today=_engine.today, memory=_engine.memory)
    by_id: dict[str, dict[str, Any]] = {}
    venues_by_id: dict[str, list[Venue]] = {}
    movies: list[MovieCard] = []
    labels: dict[str, str] = {}
    for rank, entry in enumerate(entries):
        movie = catalogue.movie_from_entry(entry)
        venues = catalogue.venues_from_entry(entry)
        by_id[movie.id] = entry
        venues_by_id[movie.id] = venues
        card = MovieCard(
            id=movie.id, title=movie.title, language=movie.language,
            poster_url=movie.poster_url, venue_count=len(venues),
            showtime_count=int(entry.get("showtime_count", 0) or 0), rank=rank,
        )
        if _engine is not None:
            card = replace(card, **_shelf(entry, _engine.today))
        movies.append(card)
    if _engine is not None:
        movies = _told_apart(sorted(movies, key=_order), by_id)
    for card in movies:
        labels.setdefault(card.label, card.id)
    directory: dict[str, Venue] = {}
    for venues in venues_by_id.values():
        for v in venues:
            known = directory.get(v.code)
            if known is None:
                directory[v.code] = v
            else:
                directory[v.code] = Venue(
                    code=v.code, name=known.name or v.name, area=known.area or v.area,
                    formats=tuple(dict.fromkeys((*known.formats, *v.formats))),
                    categories=tuple({c.key: c for c in (*known.categories, *v.categories)}.values()),
                )
    for code, v in (_engine.venues if _engine is not None else {}).items():
        if code not in directory:                          # one the administrator added, not read yet
            name, area = split_venue_name(str(v.get("name") or code))
            directory[code] = Venue(code=code, name=name, area=area)
    return CatalogueView(
        slug=slug, entries=entries, movies=movies, by_id=by_id, venues_by_id=venues_by_id,
        theatre_count=len(directory), sync=catalogue.sync_state(slug, platform), labels=labels,
        directory=directory,
    )


# ──────────────────────────────────────────────────────────────────────────
# What the engine read (monitor/engine_catalogue.py)
# ──────────────────────────────────────────────────────────────────────────
#: The engine's status as the page holds it (``app.ENGINE_KEY``), and the films
#: this account added by link (``app.load_view``).
STATUS_KEY = "_tr_engine_status"
ADDED_KEY = "_tr_added_films"


@dataclass(frozen=True)
class EngineReadings:
    days: list[dict[str, Any]]
    memory: dict[str, Any]
    venues: dict[str, dict[str, Any]]
    today: str
    read_at: datetime | None = None
    problem: str = ""         # why these are not the newest, "" when they are
    digest: str = ""


@dataclass(frozen=True)
class _Stored:
    days: list[dict[str, Any]]
    memory: dict[str, Any]
    digest: str
    read_at: datetime | None


#: The last readings that could be read, for when Firestore cannot be: about
#: theatres, nobody's data.
_last_good: _Stored | None = None


@st.cache_resource(ttl=1800, show_spinner=False, max_entries=8)
def _engine_read(revision: str) -> _Stored:
    """The engine's stored readings, about twenty small documents, read, sorted
    out and hashed once per revision for every session together: a page asks
    for them dozens of times. Nobody changes what it gets. Only a read that
    worked is kept."""
    from monitor import state

    raw = state.load_engine_catalogue() or {}
    days, memory = engine_catalogue.days(raw), engine_catalogue.remembered(raw)
    return _Stored(days, memory, engine_catalogue.fingerprint(days, memory), now_ist())


def _status() -> Any:
    try:
        return st.session_state.get(STATUS_KEY)
    except Exception:  # noqa: BLE001 - no Streamlit session
        return None


def engine_readings() -> EngineReadings | None:
    """What the engine's catalogue holds, from today on; None while it is off."""
    global _last_good
    if not engine.enabled():
        return None
    status, problem = _status(), ""
    try:
        kept = _last_good = _engine_read(engine_catalogue.revision(getattr(status, "catalogue", None)))
    except Exception as exc:  # noqa: BLE001 - the last good one and the repository's catalogue still stand
        print(f"[catalogue] the engine's readings are not available ({type(exc).__name__})", flush=True)
        problem = type(exc).__name__
        kept = _last_good or _Stored([], {}, "", None)
    from ui import engine_panel

    today = now_ist().strftime("%Y%m%d")
    return EngineReadings([d for d in kept.days if d["date"] >= today], kept.memory,
                          engine.venues(engine_panel.added_venues()), today, kept.read_at, problem, kept.digest)


def engine_days() -> list[dict[str, Any]]:
    """The engine's days from today on; [] while it is off or unreadable."""
    found = engine_readings()
    return found.days if found else []


def refresh_engine() -> None:
    """Forget what was read, so the next look reads Firestore again. Asks no
    cinema anything."""
    from monitor import state

    _engine_read.clear()
    state.invalidate_cache("engine")


def _shelf(entry: dict[str, Any], today: str) -> dict[str, Any]:
    """Where a film stands in the picker. Only a listing the engine read says
    "now"; that an old catalogue has a film says nothing about today."""
    seen = entry.get("engine") or {}
    dates = sorted(d for d in seen.get("dates") or {} if d >= today)
    if dates:
        return {"shelf": "now" if dates[0] == today else "soon", "new": bool(seen.get("new")), "first_date": dates[0],
                "cinemas": len({c for d in dates for c in seen["dates"][d]}), "showtime_count": int(seen.get("times") or 0)}
    if entry.get("added"):
        return {"shelf": "saved", "saved_from": "added by link"}
    if entry.get("last_listed"):
        return {"shelf": "saved", "saved_from": f"last listed {describe_date_codes([entry['last_listed']])}"}
    ahead = sorted(d for d in entry.get("bookable_dates") or [] if d > today)
    read = parse_iso(entry.get("resolved_at"))
    if ahead and ahead[0] == min(entry.get("bookable_dates") or [""]):
        return {"shelf": "saved", "first_date": ahead[0], "saved_from": f"was listed for {describe_date_codes([ahead[0]])}"}
    return {"shelf": "saved", "saved_from": f"saved {read.day} {read.strftime('%b')}" if read else "saved"}


_SHELVES = {"now": 0, "soon": 1, "saved": 2}


def _order(m: MovieCard) -> tuple:
    return (_SHELVES.get(m.shelf, 3), m.first_date if m.shelf == "soon" else "", -m.cinemas, -m.showtime_count if m.shelf != "saved" else 0, m.rank)


def _told_apart(cards: list[MovieCard], by_id: dict[str, dict[str, Any]]) -> list[MovieCard]:
    """Two films of one name and language are two events of BookMyShow that
    nothing proves to be one: both can be picked, each by what it is shown in."""
    seen: dict[str, int] = {}
    out = []
    for card in cards:
        key = f"{card.title}|{card.language}".casefold()
        seen[key] = seen.get(key, 0) + 1
        if seen[key] > 1:
            formats = dedupe(f for v in by_id[card.id].get("venues") or [] for f in v.get("formats") or [])
            card = replace(card, tell=formats[0] if formats else f"version {seen[key]}")
        out.append(card)
    return out


def added_films() -> list[dict[str, Any]]:
    """The films this account added by their link, newest first."""
    try:
        kept = st.session_state.get(ADDED_KEY)
    except Exception:  # noqa: BLE001 - no Streamlit session
        kept = None
    return [f for f in kept or [] if isinstance(f, dict) and f.get("code") and f.get("title")]


def _with_added(found: CatalogueView) -> CatalogueView:
    """This account's own additions, over the view every session shares."""
    extra = []
    for film in added_films():
        entry = engine_catalogue.link_entry(film)
        movie = catalogue.movie_from_entry(entry) if entry else None
        known = {movie.event_code, *(c for c, _ in movie.variants)} if movie else set()
        if movie and not any(known & {e["movie"].get("event_code"), *(v[0] for v in e["movie"].get("variants") or [] if v)} for e in found.entries):
            extra.append((movie, {**entry, "added": True}))
    if not extra:
        return found
    cards = [MovieCard(id=m.id, title=m.title, language=m.language, poster_url="", venue_count=0, showtime_count=0, rank=len(found.movies) + i,
                       **_shelf(e, "")) for i, (m, e) in enumerate(extra)]
    first_saved = next((i for i, m in enumerate(found.movies) if m.shelf == "saved"), len(found.movies))
    return replace(found, entries=[*found.entries, *(e for _, e in extra)], movies=[*found.movies[:first_saved], *cards, *found.movies[first_saved:]],
                   by_id={**found.by_id, **{m.id: e for m, e in extra}}, venues_by_id={**found.venues_by_id, **{m.id: [] for m, _ in extra}},
                   labels={**found.labels, **{c.label: c.id for c in cards}})


def signature(platform: str = DEFAULT_PLATFORM, found: EngineReadings | None = None) -> tuple[str, str]:
    """Changes when what :func:`view` shows does (but for this account's own
    additions): the file, and what the engine read."""
    path, digest = _signature(platform)
    found = found or (engine_readings() if platform == DEFAULT_PLATFORM else None)
    if found is None:
        return path, digest
    return path, f"{digest}+{found.digest}+{found.today}+{','.join(sorted(found.venues))}"


def view(slug: str, platform: str | None = None) -> CatalogueView:
    platform = platform or current_platform()
    found = engine_readings() if platform == DEFAULT_PLATFORM else None
    shown = _build(signature(platform, found), slug, platform, found)
    return shown if found is None else _with_added(shown)


def engine_shows(date: str, *, codes: set[str] | None = None, venue: str = "") -> list[Any]:
    """What the engine read for one date, of some films (by event code) or at
    one theatre, as the Explorer's shows (``explorer.query.ExplorerShow``)."""
    from explorer import current

    found = engine_readings()
    if found is None:
        return []
    ids: dict[str, tuple[str, str]] = {}
    areas: dict[str, tuple[str, str]] = {}
    for row in view("hyderabad", DEFAULT_PLATFORM).entries:
        movie_ = row["movie"]
        for code in (movie_.get("event_code"), *(v[0] for v in movie_.get("variants") or [] if v)):
            ids.setdefault(str(code), (f"{movie_.get('platform')}:{movie_.get('event_code')}", str(movie_.get("poster_url") or "")))
        for v in row.get("venues") or []:
            if isinstance(v, dict) and v.get("code") in found.venues and v.get("name"):
                areas.setdefault(v["code"], (str(v["name"]), str(v.get("area") or "")))
    return current.shows(found.days, found.venues, date, ids, areas=areas, codes=codes, venue=venue)


def engine_read_at(date: str, codes: list[str]) -> list[datetime]:
    """When each of these theatres was last read for this date."""
    found = engine_readings()
    times = [parse_iso(d.get("read_at")) for d in (found.days if found else []) if d["date"] == date and d["venue"] in codes]
    return sorted(t for t in times if t)


# ──────────────────────────────────────────────────────────────────────────
# Lookups
# ──────────────────────────────────────────────────────────────────────────
def entry(movie_id: str, slug: str = "") -> dict[str, Any] | None:
    """The catalogue row for a movie, whatever city it belongs to."""
    if not movie_id:
        return None
    if slug:
        found = view(slug).by_id.get(movie_id)
        if found is not None:
            return found
    return view("", DEFAULT_PLATFORM).by_id.get(movie_id)


def movie(movie_id: str, slug: str = "") -> MovieRef | None:
    found = entry(movie_id, slug)
    return catalogue.movie_from_entry(found) if found else None


def venues(movie_id: str, slug: str = "") -> list[Venue]:
    """Every theatre the catalogue says this movie plays at — no more, no less."""
    if not movie_id:
        return []
    if slug and movie_id in view(slug).venues_by_id:
        return view(slug).venues_by_id[movie_id]
    return view("", DEFAULT_PLATFORM).venues_by_id.get(movie_id, [])


def current_film(film: MovieRef) -> MovieRef:
    """The film with its sibling events as the catalogue lists them today, or
    as given when the catalogue no longer has it."""
    found = view("", DEFAULT_PLATFORM).by_id.get(film.id)
    return catalogue.movie_from_entry(found) if found else film


def other_language_listings(movie: MovieRef, venue_code: str, slug: str = "",
                            rows: list[dict[str, Any]] | None = None) -> tuple[str, ...]:
    """The other languages this film is listed in at one theatre.

    BookMyShow sells each language of a film as its own event, and a
    monitor watches one of them. The 6 Nov 2026 incident was exactly this:
    a monitor on Ramayana (Telugu) at ALLU Cinemas, Dolby Cinema, reported
    the Telugu shows (7 AM, 7 PM) correctly — while the 11 AM Dolby show
    the user meant was the *Hindi* event, which that monitor never read.
    Saying so is the fix; nothing here changes what a monitor reads."""
    if movie is None or not venue_code:
        return ()
    key = " ".join((movie.title or "").casefold().split())
    if rows is None:
        rows = view(slug).entries if slug else view("", DEFAULT_PLATFORM).entries
    out: list[str] = []
    for row in rows:
        other = catalogue.movie_from_entry(row)
        if (other.id == movie.id or other.platform != movie.platform
                or " ".join((other.title or "").casefold().split()) != key):
            continue
        here = (any(v.code == venue_code for v in catalogue.venues_from_entry(row))
                or any(venue_code in venues for venues in catalogue.listings_from_entry(row).values()))
        if here and other.language and other.language != movie.language:
            out.append(other.language)
    return tuple(dedupe(out))


def merge_formats(listed: tuple[str, ...] | list[str], known: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    """Formats listed for this movie first, then every other format the
    theatre is known to run — one entry per format, first spelling kept.

    Equality is on :func:`normalise_format`, the key the checker matches
    showtimes with, so "Dolby Cinema" and "DOLBY CINEMA" are one option and
    "Laser" and "Laser 3D" stay two.
    """
    out: dict[str, str] = {}
    for fmt in (*listed, *known):
        fmt = (fmt or "").strip()
        if fmt:
            out.setdefault(normalise_format(fmt), fmt)
    return tuple(out.values())


def listings(movie_id: str, slug: str = "") -> dict[str, dict[str, tuple[str, ...]]]:
    """``{date_code: {venue_code: formats}}`` — what BookMyShow lists for this
    movie, per date, per theatre, as the catalogue read it. A row detailed
    before listings were kept has none; its venues' formats then stand in,
    undated (key ``""``)."""
    found = entry(movie_id, slug)
    if not found:
        return {}
    dated = catalogue.listings_from_entry(found)
    if engine.enabled() and catalogue.platform_of(movie_id) == DEFAULT_PLATFORM:
        # A day that is over lists nothing, and a theatre's old formats are
        # no listing either.
        today = now_ist().strftime("%Y%m%d")
        return {d: day for d, day in dated.items() if d >= today}
    if dated:
        return dated
    undated = {v.code: v.formats for v in catalogue.venues_from_entry(found)}
    return {"": undated} if undated else {}


def listed_formats(movie_id: str, slug: str, codes: list[str],
                   dates: list[str] | None = None) -> dict[str, tuple[str, ...]]:
    """code -> the formats this movie *actually lists* at that theatre — on
    the given show dates, or across every date the catalogue read when no
    date is chosen. Never a theatre's general capability."""
    by_date = listings(movie_id, slug)
    wanted = [d for d in (dates or []) if d]
    picked = [by_date[d] for d in wanted if d in by_date] if wanted else list(by_date.values())
    if wanted and not picked and "" in by_date:
        picked = [by_date[""]]                       # an old row: undated formats are all it knows
    out: dict[str, tuple[str, ...]] = {}
    for code in codes:
        out[code] = tuple(sorted(dedupe(f for day in picked for f in day.get(code, ()))))
    return out


def listed_dates(movie_id: str, slug: str, code: str) -> dict[str, tuple[str, ...]]:
    """date_code -> formats this movie lists at one theatre on that date."""
    return {d: day[code] for d, day in listings(movie_id, slug).items() if d and code in day}


def capabilities(slug: str, codes: list[str]) -> dict[str, tuple[str, ...]]:
    """code -> the theatre's verified premium screens (PXL, PCX, EPIQ, Dolby
    Cinema, 4DX…) from ``config.theatre_capabilities`` — what the theatre
    *has*, offered as formats to wait for when it has not listed the movie,
    and never as a format the movie is playing in. BookMyShow's alone: the
    table is keyed on BookMyShow venue codes, and another platform's formats
    come only from what that platform lists."""
    if current_platform() != "bookmyshow":
        return {code: () for code in codes}
    return {code: premium_formats(code) for code in codes}


def release_watch_formats(movie_id: str, slug: str = "") -> tuple[str, ...]:
    """Premium formats **this film** is sold in in this city that no theatre
    can be waited for any other way — its Infinity Vision sibling events.

    A theatre is watched for a format it does not list yet through
    :func:`capabilities`, the verified list of screens it *has*. Infinity
    Vision is in that list for no theatre and deliberately so
    (``config.theatre_capabilities``: the source does not verify it
    anywhere), so before BookMyShow lists a film in it at a theatre there is
    nothing to select — and the one format whose screens move between
    theatres release by release is the one that cannot be waited for. That
    is the gap this closes.

    The basis is BookMyShow's own data and only that: ``MovieRef.variants``
    are the sibling *events* it created for this film — "Ms - Infinity
    Vision" (2D) and "Ms-Infinity Vsn 3D" — which is the platform saying
    this film is sold in Infinity Vision here. A film with no such sibling
    returns nothing, so nothing is ever inferred from a theatre's name or a
    film's franchise, and the worker (``monitor.discovery``) keeps the list
    current if BookMyShow creates one later.
    """
    if catalogue.platform_of(movie_id) != "bookmyshow":
        return ()                         # Infinity Vision release watches are BookMyShow's
    film = movie(movie_id, slug)
    if film is None:
        return ()
    labels = (clean_format(label) for _, label in film.variants)
    return tuple(dedupe(f for f in labels if is_infinity_vision(f)))


def seen_formats(slug: str, codes: list[str]) -> dict[str, tuple[str, ...]]:
    """code -> every format string BookMyShow has been seen to use at the
    theatre, for any film (the city directory). Background only: it is what
    the start guard checks a chosen format against, beside the capability."""
    directory = view(slug).directory
    return {code: (tuple(sorted(directory[code].formats)) if code in directory else ()) for code in codes}


def selected_venues(movie_id: str, slug: str, codes: list[str],
                    dates: list[str] | None = None) -> list[Venue]:
    """The Venue for each chosen code, its ``formats`` being exactly what
    this movie lists there — on the chosen dates when given, else on any
    date the catalogue read — and its categories the union of what the
    movie's own listing and the city directory know. Name and area are the
    movie's own when it lists the theatre, the directory's otherwise."""
    own_by_code = {v.code: v for v in venues(movie_id, slug)}
    directory = view(slug).directory
    listed = listed_formats(movie_id, slug, codes, dates)
    out: list[Venue] = []
    for code in codes:
        own, known = own_by_code.get(code), directory.get(code)
        venue = own or known
        if venue is None:
            continue
        categories = tuple({c.key: c for c in (*(own.categories if own else ()),
                                               *(known.categories if known else ()))}.values())
        # per-screen prices are this film's own only: the city directory's
        # are other films' shows, priced their own way
        out.append(Venue(code=venue.code, name=venue.name, area=venue.area,
                         formats=listed.get(code, ()), categories=categories,
                         screen_categories=own.screen_categories if own else ()))
    return out


def coming_soon_codes(movie_id: str, slug: str, codes: list[str],
                      dates: list[str] | None = None) -> set[str]:
    """Which of the chosen codes this movie does *not* list — on the chosen
    dates when given, else on any date the catalogue read."""
    by_date = listings(movie_id, slug)
    wanted = [d for d in (dates or []) if d]
    days = [by_date[d] for d in wanted if d in by_date] if wanted else list(by_date.values())
    if wanted and not days and "" in by_date:
        days = [by_date[""]]
    listed = {code for day in days for code in day}
    return {c for c in codes if c not in listed}


def card(movie_id: str, slug: str) -> MovieCard | None:
    return next((m for m in view(slug).movies if m.id == movie_id), None)


# ──────────────────────────────────────────────────────────────────────────
# The engine's theatres in the picker
# ──────────────────────────────────────────────────────────────────────────
def engine_venues(slug: str) -> list[Venue]:
    """The theatres the engine can check, as the picker shows them."""
    found = engine_readings()
    directory = view(slug).directory
    return [directory[c] for c in (found.venues if found else {}) if c in directory]


def engine_unread(codes: list[str], dates: list[str]) -> bool:
    """Has the engine not read one of these theatres on one of these dates
    (any date: today and the two after it)? Then that a film is not listed
    there says nothing."""
    found = engine_readings()
    if found is None:
        return True
    read = {(d["venue"], d["date"]) for d in found.days}
    start = datetime.strptime(found.today, "%Y%m%d")
    wanted = [d for d in dates if d >= found.today] or [(start + timedelta(days=i)).strftime("%Y%m%d") for i in range(engine.ANY_DATE_SPAN)]
    return any((c, d) not in read for c in codes for d in wanted)


#: The picker's sections, in order, and how each is called.
SHELF_NAMES = {"now": "Now showing", "new": "Recently added", "soon": "Upcoming", "saved": "Saved"}


def on_shelf(slug: str, shelf: str) -> list[MovieCard]:
    """``new`` cuts across the others: a new film is also showing, or soon.
    ``soon`` ends with the saved ones that were listed for a date ahead."""
    cards = view(slug).movies
    if shelf == "new":
        return [m for m in cards if m.new]
    if shelf == "soon":
        return [m for m in cards if m.shelf == "soon" or (m.shelf == "saved" and m.first_date)]
    return [m for m in cards if m.shelf == shelf and not (shelf == "saved" and m.first_date)]


# ──────────────────────────────────────────────────────────────────────────
# Movies: search and the popular shelf
# ──────────────────────────────────────────────────────────────────────────
def search_movies(query: str, slug: str) -> list[MovieCard]:
    """Case-insensitive substring match on title and language, in catalogue order."""
    q = (query or "").strip().lower()
    cards = view(slug).movies
    if not q:
        return list(cards)
    return [m for m in cards if q in f"{m.title} {m.language}".lower()]


def popular(slug: str, limit: int = 6) -> list[MovieCard]:
    """Up to ``limit`` films for the "Now showing" shelf.

    The signal is BookMyShow's own listing order — the order its city page
    ranks films in, which the sync preserves — restricted to films that
    actually have theatres. One tile per film: a title listed in several
    languages shows once, as the language with the most theatres, and the
    other languages stay a search away. Nothing is invented and nothing is
    alphabetical.
    """
    best: dict[str, MovieCard] = {}
    order: list[str] = []
    for m in view(slug).movies:
        if not m.venue_count:
            continue
        key = m.title.strip().lower()
        if key not in best:
            best[key] = m
            order.append(key)
        elif m.venue_count > best[key].venue_count:
            best[key] = m
    return [best[k] for k in order[:limit]]


def movie_for_label(label: str, slug: str) -> str:
    """The movie a search-box choice names, or '' for free text."""
    if not label:
        return ""
    labels = view(slug).labels
    if label in labels:
        return labels[label]
    wanted = label.strip().lower()
    return next((mid for text, mid in labels.items() if text.lower() == wanted), "")


# ──────────────────────────────────────────────────────────────────────────
# Theatres: search and the featured shelf
# ──────────────────────────────────────────────────────────────────────────
def search_venues(query: str, candidates: list[Venue]) -> list[Venue]:
    q = (query or "").strip().lower()
    if not q:
        return list(candidates)
    return [v for v in candidates if q in f"{v.name} {v.area}".lower()]


@dataclass(frozen=True)
class Featured:
    """A premium quick-pick. Matched against the *movie's* theatres by name —
    it is a shortcut to a row that already exists, never a row of its own."""

    name: str
    area: str
    needles: tuple[str, ...]      # any of these in the venue name (lower-case)
    area_needle: str = ""         # and, when set, this in the venue's area


FEATURED: tuple[Featured, ...] = (
    Featured("Allu Cinemas", "Kokapet", ("allu cinemas",)),
    Featured("Prasads Multiplex (PCX)", "Khairtabad", ("prasads",)),
    Featured("AMB Cinemas", "Gachibowli", ("amb cinemas",)),
    Featured("AAA Cinemas", "Ameerpet", ("aaa cinemas",), "ameerpet"),
    Featured("PVR Lakeshore Mall", "Y Junction", ("lakeshore",)),
    Featured("PVR Superplex Inorbit", "Inorbit Mall", ("superplex inorbit",)),
)


@dataclass(frozen=True)
class FeaturedMatch:
    pick: Featured
    venue: Venue | None       # the theatre as the catalogue knows it, or None
    released: bool            # True when this movie is listed there right now

    @property
    def selectable(self) -> bool:
        return self.venue is not None


def _match(pick: Featured, candidates) -> Venue | None:
    for venue in candidates:
        name = venue.name.lower()
        area = venue.area.lower()
        if any(n in name for n in pick.needles) and (
            not pick.area_needle or pick.area_needle in area or pick.area_needle in name
        ):
            return venue
    return None


def featured(candidates: list[Venue], directory: dict[str, Venue] | None = None) -> list[FeaturedMatch]:
    """Each featured theatre in one of three states.

    *Released*: the movie is listed there now — the tile shows its formats.
    *Coming soon*: the catalogue knows the theatre (from other films) but not
    for this movie yet — still selectable, so it can be watched until
    BookMyShow releases tickets; the formats shown are the ones the theatre
    is known to run. *Unknown*: the catalogue has never seen the theatre, so
    there is no venue code to watch — the tile says so and cannot be picked.
    Availability is never assumed from the theatre being featured.
    """
    out: list[FeaturedMatch] = []
    known = list((directory or {}).values())
    for pick in FEATURED:
        listed = _match(pick, candidates)
        if listed is not None:
            out.append(FeaturedMatch(pick, listed, True))
            continue
        out.append(FeaturedMatch(pick, _match(pick, known), False))
    return out


__all__ = [
    "ADDED_KEY",
    "FEATURED",
    "SHELF_NAMES",
    "STATUS_KEY",
    "CatalogueView",
    "EngineReadings",
    "Featured",
    "FeaturedMatch",
    "MovieCard",
    "card",
    "capabilities",
    "current_film",
    "coming_soon_codes",
    "seen_formats",
    "listed_dates",
    "listed_formats",
    "listings",
    "merge_formats",
    "entry",
    "featured",
    "movie",
    "movie_for_label",
    "popular",
    "release_watch_formats",
    "search_movies",
    "search_venues",
    "selected_venues",
    "venues",
    "added_films",
    "engine_days",
    "engine_readings",
    "engine_shows",
    "engine_unread",
    "engine_venues",
    "on_shelf",
    "refresh_engine",
    "signature",
    "view",
]
