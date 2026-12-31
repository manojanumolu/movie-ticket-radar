"""Normalised domain model shared by the UI, the checker and every platform.

Nothing in here knows what BookMyShow is. Providers in ``platforms/`` translate
their own payloads into these types, so adding District or PVR later means
writing one more provider — not touching the monitoring engine.
"""

from __future__ import annotations

import re
import uuid
from functools import lru_cache
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, Iterable

from config.seat_sections import parse_entry as parse_section_entry
from config.seat_sections import section_for_entry
from config.timezone import IST, now_ist, parse_iso, to_iso

ANY_FORMAT = "Any format"


# ──────────────────────────────────────────────────────────────────────────
# Availability
# ──────────────────────────────────────────────────────────────────────────
class Availability(str, Enum):
    """What we know about one theatre+format target, right now.

    Deliberately *not* a boolean. The difference between "we looked and the
    tickets are not on sale" and "we could not look" is the whole point of
    this application — collapsing them is how you end up trusting a network
    timeout as an answer.
    """

    UNKNOWN = "UNKNOWN"                          # never checked yet
    NOT_FOUND = "NOT_FOUND"                      # the movie/event itself is gone
    THEATRE_NOT_AVAILABLE = "THEATRE_NOT_AVAILABLE"  # movie listed, this theatre isn't
    SHOW_NOT_AVAILABLE = "SHOW_NOT_AVAILABLE"    # theatre listed, no show in this format
    NOT_BOOKABLE = "NOT_BOOKABLE"                # shows listed but booking not open
    AVAILABLE = "AVAILABLE"                      # at least one seat category is buyable
    SOLD_OUT = "SOLD_OUT"                        # shows exist, every category is full
    ERROR = "ERROR"                              # we could not check — NOT an answer
    EXPIRED = "EXPIRED"                          # monitor passed its end time
    STOPPED = "STOPPED"                          # user stopped the monitor

    @property
    def is_answer(self) -> bool:
        """True when the platform actually told us something.

        ``ERROR`` / ``UNKNOWN`` are not answers and must never overwrite the
        last real observation, or a flaky night would silently reset state and
        re-trigger notifications.
        """
        return self not in (Availability.ERROR, Availability.UNKNOWN)

    @property
    def is_bookable(self) -> bool:
        return self is Availability.AVAILABLE

    @property
    def is_terminal(self) -> bool:
        return self in (Availability.EXPIRED, Availability.STOPPED)


#: States that, when followed by AVAILABLE, are worth an email.
NOTIFIABLE_FROM = frozenset(
    {
        Availability.UNKNOWN,
        Availability.NOT_FOUND,
        Availability.THEATRE_NOT_AVAILABLE,
        Availability.SHOW_NOT_AVAILABLE,
        Availability.NOT_BOOKABLE,
        Availability.SOLD_OUT,
    }
)


#: ``Monitor.engine`` of the monitors the Apps Script engine checks.
ENGINE_V3 = "v3"


class MonitorStatus(str, Enum):
    ACTIVE = "ACTIVE"
    STOPPED = "STOPPED"
    EXPIRED = "EXPIRED"

    @property
    def is_running(self) -> bool:
        return self is MonitorStatus.ACTIVE


# ──────────────────────────────────────────────────────────────────────────
# Platform-neutral view of a listing
# ──────────────────────────────────────────────────────────────────────────
# ──────────────────────────────────────────────────────────────────────────
# Seat categories — the grain of the admin-only category watch
# ──────────────────────────────────────────────────────────────────────────
def normalise_category(value: str) -> str:
    """Comparison key for a category *name*: case and spacing do not
    matter, punctuation does — BookMyShow tells two sections of one
    theatre apart by a trailing dot ("3D GOLD" and "3D GOLD.", ALLU
    Cinemas, Sept 2026), so squashing it would merge two categories."""
    return " ".join((value or "").lower().split())


def _stored_text(raw: dict[str, Any], key: str, default: str = "") -> str:
    """A text field of a stored document: a string, or absent/None for
    ``default``. Any other type is a document this application did not
    write — a direct Firestore write — and raises TypeError, which every
    store treats as "skip this document" rather than letting it crash the
    worker's tick for every other monitor."""
    value = raw.get(key)
    if value is None:
        return default
    if not isinstance(value, str):
        raise TypeError(f"{key} is a {type(value).__name__}, not text")
    return value


def _squash(value: str) -> str:
    """Alphanumerics only, lower-case — for show times ("07:15 PM" / "1915")."""
    return "".join(ch for ch in (value or "").lower() if ch.isalnum())


@dataclass(frozen=True)
class SeatCategory:
    """One seat category — a price tier such as PLATINUM or GOLD — of one
    show, as the platform reports it.

    This is the finest grain BookMyShow's showtimes payload carries (verified
    from a live read, Sept 2026: ``additionalData.categories[]`` with
    ``priceDesc``, ``priceCode``, ``areaCatCode``, ``curPrice``,
    ``availStatus`` and a ``seatLayout`` flag). Rows and individual seats are
    *not* in it — the web client draws those from an endpoint this
    application does not know and will not guess — so nothing here claims to
    be a row or a seat.

    A category is not always one physical block. ALLU sells its two GOLD
    blocks as two categories (areas 3 and 5); AMB sells both of its GOLD
    blocks as one — verified live (bms-diagnose, 15 Oct 2026): every AMB
    show lists a single ``GOLD`` (priceCode 0002, area 0000000002) with one
    ``availStatus`` for both blocks, so which block a free seat is in is
    not in the payload, and nothing here pretends to know it.
    """

    code: str                     # priceCode, "0002"
    name: str                     # priceDesc, "GOLD"
    availability: Availability    # from availStatus, as the checker reads it
    price: str = ""               # curPrice, "295.00"
    area_code: str = ""           # areaCatCode, "0000000002"
    #: The platform says a seat map exists for this category. It is a flag,
    #: not the map: the layout itself is not in the payload.
    has_seat_layout: bool = False
    #: A theatre-level summary only (``merge_categories``): the highest price
    #: this category was listed at across the theatre's shows, when it differs
    #: from ``price`` (then the lowest). One show's category never sets it.
    price_high: str = ""

    @property
    def key(self) -> str:
        """The platform's identity of this section: its area code (or
        price code) and its exact name. Two categories that share a name
        keep separate keys, which is what a watch is stored against."""
        return f"{self.area_code or self.code}|{self.name}"

    @property
    def label(self) -> str:
        """What an administrator sees: the exact name, the price, and the
        area when the platform gave one — "3D GOLD. · ₹395 · area 5"."""
        parts = [self.name]
        if self.price:
            low = _rupees(self.price)
            high = _rupees(self.price_high) if self.price_high else ""
            # a category is priced per show, so a theatre-wide summary says
            # the range, never one show's price
            parts.append(f"₹{low}–{high}" if high and high != low else f"₹{low}")
        if self.area_code:
            parts.append(f"area {self.area_code.lstrip('0') or '0'}")
        return " · ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        out = {
            "code": self.code, "name": self.name, "availability": self.availability.value,
            "price": self.price, "area_code": self.area_code, "has_seat_layout": self.has_seat_layout,
        }
        if self.price_high:
            out["price_high"] = self.price_high
        return out

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> SeatCategory:
        try:
            availability = Availability(str(raw.get("availability", "UNKNOWN")))
        except ValueError:
            availability = Availability.UNKNOWN
        return cls(
            code=str(raw.get("code", "") or ""),
            name=str(raw.get("name", "") or ""),
            availability=availability,
            price=str(raw.get("price", "") or ""),
            area_code=str(raw.get("area_code", "") or ""),
            has_seat_layout=bool(raw.get("has_seat_layout", False)),
            price_high=str(raw.get("price_high", "") or ""),
        )


def _rupees(price: str) -> str:
    try:
        return f"{float(price):g}"
    except ValueError:
        return price


def _price_value(price: str) -> float | None:
    try:
        return float(price)
    except (TypeError, ValueError):
        return None


def merge_categories(*groups) -> tuple[SeatCategory, ...]:
    """One theatre's categories across many shows: one entry per platform
    identity (``SeatCategory.key`` — area and exact name, never the price),
    first seen first, carrying the lowest and highest price any show listed
    it at. Before this, the first show seen set the price for all of them.
    (ALLU's "3D GOLD" at ₹335 and ₹395 is not one category at two prices:
    it is two auditoriums reusing one key — see ``Venue.screen_categories``.)"""
    out: dict[str, SeatCategory] = {}
    lows: dict[str, float] = {}
    highs: dict[str, float] = {}
    for group in groups:
        for c in group:
            out.setdefault(c.key, c)
            for price in (c.price, c.price_high):
                v = _price_value(price)
                if v is None:
                    continue
                lows[c.key] = min(lows.get(c.key, v), v)
                highs[c.key] = max(highs.get(c.key, v), v)
    merged = []
    for key, c in out.items():
        if key in lows:
            low, high = lows[key], highs[key]
            c = replace(c, price=f"{low:.2f}", price_high=f"{high:.2f}" if high != low else "")
        merged.append(c)
    return tuple(merged)


@dataclass(frozen=True)
class Showtime:
    """One bookable (or not) screening."""

    venue_code: str
    venue_name: str
    session_id: str
    date_code: str          # YYYYMMDD
    time_label: str         # "07:30 PM"
    time_code: str          # "1930"
    format_label: str       # "Dolby Cinema 2D", "IMAX", "" when unknown
    availability: Availability
    #: Where a click on this showtime should land. Either a show-level link the
    #: platform itself published, or the most specific page we can *derive*
    #: (the date's booking page). Never a guessed pattern.
    booking_url: str = ""
    #: The show's seat categories (price tiers) as the platform lists them,
    #: read from the same response as everything above. Empty when the
    #: listing publishes none — a show not yet on sale.
    categories: tuple[SeatCategory, ...] = ()
    #: The platform's own format string before ``clean_format`` tidied it
    #: ("BARCO FLAGSHIP LASER DOLBY ATMOS"); "" when the show carried none.
    format_raw: str = ""
    #: The format of the premium *sibling event* the show was listed under
    #: ("Infinity Vision 2D", "4DX 3D"), canonicalised; "" for the base
    #: event. BookMyShow names a premium format by its event, not by the
    #: show: verified live (bms-diagnose, 24 Sep 2026), every show in
    #: "MS - Infinity Vision" (ET00516224) at AMB carries the screen's own
    #: ``screenAttr`` "BARCO FLAGSHIP LASER DOLBY ATMOS", so ``format_label``
    #: alone never says Infinity Vision.
    event_format: str = ""

    @property
    def format_labels(self) -> tuple[str, ...]:
        """Every name this show is listed under — its screen attribute and
        its event's format — distinct, non-empty, screen first."""
        return tuple(dedupe(f for f in (self.format_label, self.event_format) if f))

    @property
    def key(self) -> str:
        """Stable identity of a screening, used for new-showtime detection."""
        return f"{self.venue_code}|{self.date_code}|{self.session_id or self.time_code}"

    def category(self, wanted: str) -> SeatCategory | None:
        """This show's category by key ("0000000005|3D GOLD.") or, for a
        plain name, by name (``normalise_category``)."""
        return next((c for c in self.categories if category_matches(wanted, c, self)), None)

    @property
    def screen_keys(self) -> tuple[str, ...]:
        """``screen|dimension`` keys this show's categories belong under
        (:attr:`Venue.screen_categories`)."""
        return tuple(dedupe(f"{k}|{self.dimension}" for k in map(screen_key, self.format_labels) if k))

    @property
    def dimension(self) -> str:
        """"3D" or "2D", from what BookMyShow says about this show: its
        event's format or screen naming 3D, or — for a base event that says
        neither — every seat category named "3D …" (how ALLU prices 3D)."""
        labels = " ".join(self.format_labels).casefold()
        if "3d" in labels.split() or " 3d" in f" {labels}":
            return "3D"
        names = [c.name for c in self.categories if c.name]
        if names and all(n.upper().startswith("3D ") for n in names):
            return "3D"
        return "2D"


def _screen_matches(screen: str, show: Showtime) -> bool:
    """Is the show on this screen? Its screen label, or its event's format
    that is the screen plus a dimension ("Dolby Cinema 3D")."""
    want = screen_key(screen)
    return bool(want) and any(screen_key(label) == want for label in show.format_labels)


def screen_key(label: str) -> str:
    """A screen's comparison key without its dimension: "Dolby Cinema",
    "DOLBY CINEMA 3D" and "3D Dolby-Cinema" are all "dolbycinema"; a label
    that is only a dimension ("3D") is ""."""
    key = normalise_format(label)
    for dim in ("2d", "3d"):
        key = key.removesuffix(dim).removeprefix(dim)
    return key


def category_matches(wanted: str, category: SeatCategory, show: Showtime | None = None) -> bool:
    """Does a stored watch entry name this category?

    * ``@VENUE|screen|area`` — a logical section (``config.seat_sections``):
      that theatre, that screen, that BookMyShow area, whatever the 2D or 3D
      name of the section. Needs the show, because an area number only means
      something inside one auditorium; with no show it matches nothing.
    * ``area|name`` — a :attr:`SeatCategory.key`, matched exactly; by its
      exact name when BookMyShow lists the category without a number.
    * a plain name — how watches were stored before keys — by name alone.
    """
    if wanted.startswith("@"):
        parsed = parse_section_entry(wanted)
        if parsed is None or show is None:
            return False
        venue, screen, area = parsed
        return show.venue_code == venue and category.area_code == area and _screen_matches(screen, show)
    if "|" in wanted:
        if category.area_code or category.code:
            return wanted == category.key
        # BookMyShow listed no number: the exact name, and only while every
        # category of that name at this show has the same status.
        twins = [c for c in show.categories if c.name == category.name] if show is not None else []
        return wanted.partition("|")[2] == category.name and len({c.availability for c in twins}) <= 1
    return normalise_category(wanted) == normalise_category(category.name)


def category_display(entry: str) -> str:
    """A stored entry for people: a logical section's name and screen —
    "Gold Area 1 · Dolby Cinema"; a key's name and area — "3D GOLD. · area
    5"; a plain name stays a plain name."""
    if entry.startswith("@"):
        section = section_for_entry(entry)
        parsed = parse_section_entry(entry)
        if section is not None and parsed is not None:
            return f"{section.name} · {parsed[1]}"
        return entry[1:]
    if "|" not in entry:
        return entry
    area, _, name = entry.partition("|")
    return f"{name} · area {area.lstrip('0') or '0'}" if area else name


@dataclass(frozen=True)
class Venue:
    code: str
    name: str
    area: str = ""
    formats: tuple[str, ...] = ()
    #: Seat categories this theatre has been seen to list, from its
    #: showtimes, each with the platform's identity — what the category
    #: watch may pick from. Status is not meaningful here.
    categories: tuple[SeatCategory, ...] = ()
    #: The same, kept apart per screen and dimension — ``(("dolbycinema|3D",
    #: (…)), …)`` — because one theatre's auditoriums can reuse area numbers
    #: for different seats and price 2D and 3D differently. Prices here are
    #: that screen's, in that dimension, across its shows.
    screen_categories: tuple[tuple[str, tuple[SeatCategory, ...]], ...] = ()

    def categories_on(self, screen: str, dimension: str) -> tuple[SeatCategory, ...]:
        key = f"{screen_key(screen)}|{dimension}"
        return next((cats for k, cats in self.screen_categories if k == key), ())

    @property
    def abbr(self) -> str:
        words = [w for w in self.name.replace("-", " ").split() if w]
        if not words:
            return "???"
        if len(words) == 1:
            return words[0][:3].upper()
        return "".join(w[0] for w in words[:3]).upper()


@dataclass(frozen=True)
class MovieRef:
    """Everything needed to re-fetch a movie, plus what we show the user."""

    platform: str            # "bookmyshow"
    event_code: str          # "ET00123456"
    title: str
    region_code: str         # "HYD"
    region_slug: str         # "hyderabad"
    city: str = "Hyderabad"
    language: str = ""
    poster_url: str = ""
    source_url: str = ""     # the buytickets URL this was resolved from
    #: Sibling events for the same film in the same language — the premium
    #: formats BookMyShow lists as separate bookable events ("4DX 3D", "IMAX
    #: 3D", "EPIQ"…), as ``(event_code, format label)``. Their showtimes are
    #: *not* part of this event's answer, so a provider sweeps them too; the
    #: movie is still one row, identified by ``event_code``.
    variants: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        # JSON round-trips tuples as lists; keep the field hashable either way.
        pairs = tuple(
            (str(pair[0]), str(pair[1]) if len(pair) > 1 else "")
            for pair in (self.variants or ())
            if isinstance(pair, (list, tuple)) and pair and pair[0]
        )
        object.__setattr__(self, "variants", pairs)

    @property
    def id(self) -> str:
        return f"{self.platform}:{self.event_code}"

    @property
    def variant_codes(self) -> tuple[str, ...]:
        """Each sibling event once, first-seen order. One code can be stored
        under two labels ("Ms - Infinity Vision" on the monitor, "Infinity
        Vision 2D" from the catalogue — ``checker.with_current_variants``
        keeps both pairs), and it is still one event to read."""
        return tuple(dict.fromkeys(code for code, _ in self.variants if code != self.event_code))


#: MovieRef's text fields: what ``Monitor.from_dict`` requires to be text.
_MOVIE_TEXT_FIELDS = ("platform", "event_code", "title", "region_code", "region_slug",
                      "city", "language", "poster_url", "source_url")


@dataclass(frozen=True)
class ReadFailure:
    """One request of a listing read that did not produce an answer.

    A listing is read as several requests — one per show date, for the
    film's own event and for each premium-format sibling event. When one of
    them is refused or errors, the shows it would have carried are simply
    not in the snapshot. That is not the same as those shows not existing,
    so the failure travels with the snapshot and the checker refuses to
    read "not listed" or "sold out" out of data it knows is incomplete.
    """

    event_code: str
    #: The show date asked for; "" is the platform's default date.
    date_code: str = ""
    #: Why, in the provider's words. Never a credential or a person's data.
    message: str = ""
    #: The platform *refused* (bot check), as opposed to failing.
    blocked: bool = False
    #: The sibling event's format label ("4DX 3D"); "" for the film's own event.
    label: str = ""

    def concerns(self, date_codes: Iterable[str]) -> bool:
        """Could the shows this read would have carried fall on one of the
        watched dates? ``date_codes`` empty means every date is watched; a
        failure on the default date ("") could have carried any date."""
        wanted = {c for c in date_codes if c}
        return not wanted or not self.date_code or self.date_code in wanted

    @property
    def where(self) -> str:
        return f"{self.event_code}@{self.date_code or 'default date'}"


@dataclass
class Snapshot:
    """A successful read of a platform listing. Never constructed on failure.

    "Successful" means the film's own event answered for at least one date.
    A read can still be *partial*: :attr:`failures` names every request that
    did not answer, and :attr:`complete` is False while there is one.
    """

    movie: MovieRef
    venues: list[Venue]
    showtimes: list[Showtime]
    bookable_dates: list[str] = field(default_factory=list)
    closed_dates: list[str] = field(default_factory=list)
    fetched_at: datetime = field(default_factory=now_ist)
    #: Requests of this read that failed; the shows they would have carried
    #: are missing from ``showtimes`` (and their theatres from ``venues``).
    failures: list[ReadFailure] = field(default_factory=list)
    #: Versions of the film BookMyShow said it does not know (HTTP 404).
    #: That may be a slip: who reads this decides how often it takes.
    missing: list[str] = field(default_factory=list)
    #: Requests that were answered, but not about the date asked
    #: (``refresh.verdict``): another day's shows for a date that is on sale, or
    #: nothing to go by at all. No evidence that the date holds no show.
    unsettled: list[ReadFailure] = field(default_factory=list)
    #: ``(event, date)`` its version's own list of dates leaves out.
    not_on_sale: list[tuple[str, str]] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return not self.failures

    def failures_for(self, date_codes: Iterable[str]) -> list[ReadFailure]:
        """The failed requests that could have carried a show on these dates."""
        codes = list(date_codes)
        return [f for f in self.failures if f.concerns(codes)]

    def venue(self, code: str) -> Venue | None:
        return next((v for v in self.venues if v.code == code), None)

    def shows_for(self, venue_code: str) -> list[Showtime]:
        return [s for s in self.showtimes if s.venue_code == venue_code]


# ──────────────────────────────────────────────────────────────────────────
# Monitor configuration
# ──────────────────────────────────────────────────────────────────────────
@dataclass
class TheatreTarget:
    """One theatre inside a monitor, with the format the user cares about.

    Formats are per-target on purpose: "Allu Cinemas / Dolby" and
    "AMB Cinemas / HDR by Barco" are two independent things to watch, and one
    going live must never stop the other.
    """

    venue_code: str
    venue_name: str
    area: str = ""
    fmt: str = ANY_FORMAT
    #: One auditorium by BookMyShow's name for it ("SCREEN 1"); "" watches
    #: every one. Only the Apps Script engine reads it (``monitor.engine``).
    screen: str = ""

    @property
    def key(self) -> str:
        return f"{self.venue_code}::{self.fmt}" + (f"::{self.screen}" if self.screen else "")

    @property
    def label(self) -> str:
        return f"{self.venue_name} · {self.fmt}" + (f" · {self.screen}" if self.screen else "")

    def matches_format(self, showtime_format: str) -> bool:
        """The chosen format is in the show's label — or the show's label is
        one of BookMyShow's other names for that premium screen at this
        theatre (``config.theatre_capabilities``: AAA's EPIQ is sold as
        "Led Screen Dolby Atmos"). Ordinary formats match as they always
        have."""
        return _formats_match(self.venue_code, self.fmt, showtime_format)

    def matches_show(self, show: Showtime) -> bool:
        """The chosen format is any name the show is listed under
        (:attr:`Showtime.format_labels`) — its screen, or the premium event
        it belongs to. Each name is matched on its own, so "Infinity Vision
        2D" never matches a 3D event and a screen attribute never becomes an
        event format."""
        return any(self.matches_format(label) for label in show.format_labels or ("",))

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        if not self.screen:
            del out["screen"]              # as every target stored before it was
        return out

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> TheatreTarget:
        venue_code = raw["venue_code"]
        if not isinstance(venue_code, str):
            raise TypeError(f"venue_code is a {type(venue_code).__name__}, not text")
        return cls(
            venue_code=venue_code,
            venue_name=_stored_text(raw, "venue_name", venue_code),
            area=_stored_text(raw, "area"),
            fmt=_stored_text(raw, "fmt") or ANY_FORMAT,
            screen=_stored_text(raw, "screen"),
        )


#: Marvel Studios titles, the films Infinity Vision screens are sold for.
#: The catalogue carries no franchise metadata, so this is the smallest
#: explicit list that recognises them by title — matched on word
#: boundaries, case-insensitively. Add a title here when Marvel releases
#: one; nothing else about a film's handling depends on it.
MARVEL_TITLE_MARKERS = (
    "avengers", "marvel", "marvels", "spider-man", "spiderman", "captain america", "iron man", "thor",
    "black panther", "guardians of the galaxy", "doctor strange", "ant-man", "deadpool",
    "fantastic four", "thunderbolts", "black widow", "eternals", "shang-chi", "x-men", "wolverine",
)
_MARVEL_RE = re.compile(r"(?<![a-z0-9])(?:" + "|".join(re.escape(m) for m in MARVEL_TITLE_MARKERS) + r")(?![a-z0-9])", re.I)


def is_marvel_title(title: str) -> bool:
    """Is this a Marvel Studios film, by its title? Only what
    ``MARVEL_TITLE_MARKERS`` names; "Author" is not "Thor"."""
    return bool(_MARVEL_RE.search(title or ""))


def is_infinity_vision(fmt: str) -> bool:
    """Exactly a canonical Infinity Vision label ("Infinity Vision 2D"/"3D")
    — the provider's mapping of BookMyShow's "MS - Infinity Vision"
    strings. A theatre's own screen attribute that merely contains the
    words (Aparna's "Infinity Vision Dolby Atmos") is not claimed."""
    return normalise_format(fmt) in ("infinityvision2d", "infinityvision3d")


_HEX = frozenset("0123456789abcdef")


def is_monitor_id(value: object) -> bool:
    """Exactly the shape of an ID the app generates (``uuid4().hex[:12]``):
    twelve lowercase hexadecimal characters, the whole string — no
    whitespace, no newline, no prefix or suffix. Checked character by
    character, not with an anchored regex (``$`` also matches before a
    final newline)."""
    return isinstance(value, str) and len(value) == 12 and all(ch in _HEX for ch in value)


@lru_cache(maxsize=4096)
def normalise_format(value: str) -> str:
    """Loose comparison key for format strings.

    BookMyShow writes the same format several ways ("DOLBY CINEMA",
    "Dolby Cinema 2D", "2D Dolby-Cinema"), so we compare on a squashed,
    lowercase, alphanumeric-only key and use containment rather than equality.
    """
    return "".join(ch for ch in value.lower() if ch.isalnum())


@lru_cache(maxsize=8192)
def _formats_match(venue_code: str, fmt: str, showtime_format: str) -> bool:
    """:meth:`TheatreTarget.matches_format`. Of three texts only, and asked
    hundreds of thousands of times a day for the same few."""
    if fmt == ANY_FORMAT or not fmt.strip():
        return True
    listed = normalise_format(showtime_format)
    if normalise_format(fmt) in listed:
        return True
    from config.theatre_capabilities import format_aliases

    return any(normalise_format(alias) in listed for alias in format_aliases(venue_code, fmt))


@dataclass
class Monitor:
    """A user-created alert. This is what gets persisted and scheduled."""

    movie: MovieRef
    targets: list[TheatreTarget]
    interval_minutes: int = 10
    monitor_until: datetime = field(default_factory=lambda: now_ist() + timedelta(days=1))
    start_immediately: bool = True
    notify_email: str = ""
    date_codes: list[str] = field(default_factory=list)  # [] = every date the platform offers
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    status: MonitorStatus = MonitorStatus.ACTIVE
    created_at: datetime = field(default_factory=now_ist)
    stopped_at: datetime | None = None
    stopped_reason: str = ""
    #: When the UI asked the worker for an immediate first check (a workflow
    #: dispatch). None means it could not, and the schedule will pick it up.
    first_check_requested_at: datetime | None = None
    #: A failure the UI itself knows about — e.g. the first check could not be
    #: started. ``{"kind": ..., "message": ..., "at": iso}`` or None. Shown as
    #: PROBLEM OCCURRED until the worker's first real check supersedes it.
    problem: dict[str, Any] | None = None
    #: The Firebase UID of the account that created this monitor. Ownership
    #: — who may see it, whose history it writes — is keyed on this and only
    #: this; the legacy JSON store predates it and leaves it "".
    owner_uid: str = ""
    #: A *category watch* (admin only): the seat categories — GOLD,
    #: PLATINUM… — that must be bookable before this monitor counts a show
    #: as AVAILABLE. Empty for an ordinary monitor, where any category will
    #: do; nothing else about the monitor changes.
    categories: list[str] = field(default_factory=list)
    #: Optionally one show time, "07:15 PM" or "1915"; "" watches every
    #: show at the theatre.
    show_time: str = ""
    #: Who checks it: "" the GitHub worker, "v3" the Apps Script engine. The
    #: worker leaves a "v3" monitor alone, and the engine every other.
    engine: str = ""
    #: What only the engine reads: ``times`` ("1915"), ``time_from`` and
    #: ``time_to``, ``high_priority``, ``high_window_min``, ``repeat_minutes``.
    watch: dict[str, Any] = field(default_factory=dict)
    #: Stopped by "Pause", to go on later: STOPPED for everything else, so an
    #: older version of this application does not check it either.
    paused_at: datetime | None = None

    # ── lifecycle ────────────────────────────────────────────────────────
    def is_expired(self, at: datetime | None = None) -> bool:
        return (at or now_ist()) >= self.monitor_until

    def is_running(self, at: datetime | None = None) -> bool:
        """The single source of truth for 'should the worker check this?'."""
        return self.status.is_running and not self.is_expired(at)

    @property
    def on_engine(self) -> bool:
        return self.engine == ENGINE_V3

    @property
    def is_paused(self) -> bool:
        return self.status is MonitorStatus.STOPPED and self.paused_at is not None

    def pause(self, at: datetime | None = None) -> None:
        self.stop(at)
        self.stopped_reason = "Paused."
        self.paused_at = self.stopped_at

    def resume(self) -> None:
        self.status = MonitorStatus.ACTIVE
        self.stopped_at = self.paused_at = None
        self.stopped_reason = ""

    def expire(self, at: datetime | None = None) -> None:
        self.status = MonitorStatus.EXPIRED
        self.stopped_at = at or now_ist()
        self.stopped_reason = "Reached the end time you set."

    def stop(self, at: datetime | None = None) -> None:
        self.status = MonitorStatus.STOPPED
        self.stopped_at = at or now_ist()
        self.stopped_reason = "Stopped manually."

    def extend(self, hours: int = 24, at: datetime | None = None) -> None:
        base = max(self.monitor_until, at or now_ist())
        self.monitor_until = base + timedelta(hours=hours)
        self.status = MonitorStatus.ACTIVE
        self.stopped_at = self.paused_at = None
        self.stopped_reason = ""

    def target(self, key: str) -> TheatreTarget | None:
        return next((t for t in self.targets if t.key == key), None)

    # ── category watch ───────────────────────────────────────────────────
    @property
    def is_category_watch(self) -> bool:
        return bool(self.categories)

    @property
    def category_label(self) -> str:
        return ", ".join(category_display(c) for c in self.categories)

    def watches_category(self, category: SeatCategory, show: Showtime | None = None) -> bool:
        """Entries are logical sections (``@venue|screen|area``, matched with
        the show), keys (``area|name``) or, for watches saved before keys,
        plain names — see ``category_matches``."""
        return any(category_matches(entry, category, show) for entry in self.categories)

    def matches_show_time(self, show: Showtime) -> bool:
        """``show_time`` compared loosely to the show's label and its code:
        "7:15 PM", "07:15 PM" and "1915" all name the same show."""
        wanted = _squash(self.show_time)
        if not wanted:
            return True
        return wanted in (_squash(show.time_label).lstrip("0"), _squash(show.time_code)) \
            or wanted.lstrip("0") == _squash(show.time_label).lstrip("0")

    def set_problem(self, kind: str, message: str, at: datetime | None = None) -> None:
        self.problem = {"kind": kind, "message": message, "at": to_iso(at or now_ist())}

    def clear_problem(self) -> None:
        self.problem = None

    @property
    def date_range_label(self) -> str:
        """'25 Sep 2026' · '25–28 Sep 2026' · '' when every date is watched."""
        return describe_date_codes(self.date_codes)

    # ── persistence ──────────────────────────────────────────────────────
    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "movie": asdict(self.movie),
            "targets": [t.to_dict() for t in self.targets],
            "interval_minutes": self.interval_minutes,
            "monitor_until": to_iso(self.monitor_until),
            "start_immediately": self.start_immediately,
            "notify_email": self.notify_email,
            "date_codes": list(self.date_codes),
            "status": self.status.value,
            "created_at": to_iso(self.created_at),
            "stopped_at": to_iso(self.stopped_at) if self.stopped_at else None,
            "stopped_reason": self.stopped_reason,
            "first_check_requested_at": to_iso(self.first_check_requested_at),
            "problem": dict(self.problem) if self.problem else None,
            "owner_uid": self.owner_uid,
            "categories": list(self.categories),
            "show_time": self.show_time,
            # Written for the engine's monitors only: every other document
            # stays exactly as it always was.
            **({"engine": self.engine, "watch": dict(self.watch),
                "paused_at": to_iso(self.paused_at) if self.paused_at else None} if self.engine else {}),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Monitor:
        movie = raw["movie"]
        if not isinstance(movie, dict):
            raise TypeError("movie is not a map")
        for key in _MOVIE_TEXT_FIELDS:
            if key in movie and not isinstance(movie[key], str):
                raise TypeError(f"movie.{key} is a {type(movie[key]).__name__}, not text")
        date_codes = raw.get("date_codes", [])
        if not isinstance(date_codes, list) or not all(isinstance(c, str) for c in date_codes):
            raise TypeError("date_codes is not a list of text")
        return cls(
            id=raw.get("id") or uuid.uuid4().hex[:12],
            movie=MovieRef(**movie),
            targets=[TheatreTarget.from_dict(t) for t in raw.get("targets", [])],
            interval_minutes=int(raw.get("interval_minutes", 10)),
            monitor_until=parse_iso(raw["monitor_until"]),
            start_immediately=bool(raw.get("start_immediately", True)),
            notify_email=raw.get("notify_email", ""),
            date_codes=list(date_codes),
            status=MonitorStatus(raw.get("status", "ACTIVE")),
            created_at=parse_iso(raw.get("created_at")) or now_ist(),
            stopped_at=parse_iso(raw.get("stopped_at")),
            stopped_reason=raw.get("stopped_reason", ""),
            first_check_requested_at=parse_iso(raw.get("first_check_requested_at")),
            problem=dict(raw["problem"]) if isinstance(raw.get("problem"), dict) else None,
            owner_uid=str(raw.get("owner_uid", "") or ""),
            categories=[str(c) for c in (raw.get("categories") or []) if str(c).strip()],
            show_time=str(raw.get("show_time", "") or ""),
            engine=_stored_text(raw, "engine"),
            watch=dict(raw["watch"]) if isinstance(raw.get("watch"), dict) else {},
            paused_at=parse_iso(raw.get("paused_at")),
        )


# ──────────────────────────────────────────────────────────────────────────
# Results of a single check
# ──────────────────────────────────────────────────────────────────────────
@dataclass
class TargetResult:
    """What one check said about one theatre+format target."""

    target_key: str
    venue_name: str
    fmt: str
    availability: Availability
    showtimes: list[Showtime] = field(default_factory=list)
    date_code: str = ""
    booking_url: str = ""
    detail: str = ""

    @property
    def showtime_keys(self) -> list[str]:
        return sorted({s.key for s in self.showtimes})

    @property
    def date_codes(self) -> list[str]:
        """Every distinct show date in this result, ascending."""
        return sorted({s.date_code for s in self.showtimes if s.date_code})

    def _label(self, show: Showtime) -> str:
        """'07:30 PM', or '25 Sep · 07:30 PM' when the result spans dates."""
        if len(self.date_codes) > 1 and show.date_code:
            return f"{short_date(show.date_code)} · {show.time_label}"
        return show.time_label

    @property
    def time_labels(self) -> list[str]:
        seen: dict[str, None] = {}
        for s in sorted(self.showtimes, key=lambda s: (s.date_code, s.time_code or s.time_label)):
            if s.time_label:
                seen.setdefault(self._label(s), None)
        return list(seen)

    @property
    def time_links(self) -> list[list[str]]:
        """``[[label, url], …]`` in showtime order — what the email links.

        The URL is whatever the provider attached to the showtime; when a
        label has no URL of its own it inherits the target's booking page, so
        a chip is never a dead end. Serialised as lists so it round-trips
        through JSON unchanged.
        """
        seen: dict[str, str] = {}
        for s in sorted(self.showtimes, key=lambda s: (s.date_code, s.time_code or s.time_label)):
            if s.time_label:
                seen.setdefault(self._label(s), s.booking_url or self.booking_url)
        return [[label, url] for label, url in seen.items()]


@dataclass
class CheckOutcome:
    """The whole result of checking one monitor once."""

    monitor_id: str
    checked_at: datetime
    ok: bool
    results: list[TargetResult] = field(default_factory=list)
    error: str = ""
    #: True when the platform *refused* us (bot check / WAF), as opposed to a
    #: network or parsing failure. The UI words the two differently.
    blocked: bool = False
    #: The listing was read only in part (``Snapshot.failures``): some of its
    #: requests did not answer. Targets the missing part could concern carry
    #: ``UNKNOWN`` and keep their last real observation.
    partial: bool = False
    #: The oldest read a "not available" of this check rests on, when some of
    #: the film's versions were read earlier (``monitor.reads``); None: all now.
    rests_on: datetime | None = None
    #: ``reads.coverage``, and the share of what was asked that got no answer.
    coverage: tuple[int, int, int] | None = None
    unanswered: float | None = None
    #: ``reads.details``, and when BookMyShow's list of versions was last made.
    versions: list[list] = field(default_factory=list)
    listed_at: datetime | None = None

    @property
    def available_results(self) -> list[TargetResult]:
        return [r for r in self.results if r.availability.is_bookable]


def short_date(date_code: str) -> str:
    """'20260925' -> '25 Sep'."""
    try:
        return datetime.strptime(date_code, "%Y%m%d").strftime("%d %b").lstrip("0")
    except (ValueError, TypeError):
        return date_code


def describe_date_codes(codes: Iterable[str]) -> str:
    """Human label for a set of show dates: '', '25 Sep 2026', '25–28 Sep 2026',
    '30 Sep – 2 Oct 2026' or, for gaps, '25 Sep, 27 Sep 2026'."""
    days = []
    for c in sorted({c for c in codes if c}):
        try:
            days.append(datetime.strptime(c, "%Y%m%d"))
        except ValueError:
            continue
    if not days:
        return ""
    first, last = days[0], days[-1]
    if len(days) == 1:
        return f"{first.day} {first.strftime('%b %Y')}"
    contiguous = (last - first).days == len(days) - 1
    if contiguous and first.month == last.month and first.year == last.year:
        return f"{first.day}–{last.day} {first.strftime('%b %Y')}"
    if contiguous and first.year == last.year:
        return f"{first.day} {first.strftime('%b')} – {last.day} {last.strftime('%b %Y')}"
    if contiguous:
        return f"{first.day} {first.strftime('%b %Y')} – {last.day} {last.strftime('%b %Y')}"
    return ", ".join(f"{d.day} {d.strftime('%b')}" for d in days) + f" {last.year}"


def date_codes_between(start, end) -> list[str]:
    """Inclusive YYYYMMDD codes from ``start`` to ``end`` (date objects)."""
    if end < start:
        start, end = end, start
    out = []
    day = start
    while day <= end:
        out.append(day.strftime("%Y%m%d"))
        day = day + timedelta(days=1)
    return out


def dedupe(values: Iterable[str]) -> list[str]:
    """Order-preserving de-duplication, used for format lists."""
    out: dict[str, None] = {}
    for v in values:
        v = (v or "").strip()
        if v:
            out.setdefault(v, None)
    return list(out)


__all__ = [
    "ANY_FORMAT",
    "ENGINE_V3",
    "Availability",
    "CheckOutcome",
    "IST",
    "Monitor",
    "MonitorStatus",
    "MovieRef",
    "NOTIFIABLE_FROM",
    "ReadFailure",
    "SeatCategory",
    "Showtime",
    "category_display",
    "category_matches",
    "merge_categories",
    "Snapshot",
    "TargetResult",
    "TheatreTarget",
    "Venue",
    "date_codes_between",
    "dedupe",
    "describe_date_codes",
    "is_infinity_vision",
    "is_marvel_title",
    "normalise_category",
    "normalise_format",
    "short_date",
]
