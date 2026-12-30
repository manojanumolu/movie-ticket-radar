"""BookMyShow provider.

Mechanism
---------
A film's public booking page, one per event, city and date:

    GET /movies/<city>/<title>/buytickets/ET00123456/YYYYMMDD

It carries the showtimes it shows as data (``showtimes_in_page``), and is asked
for under TicketRadar's own name, never as a browser.
The data is a widget tree; the parts we need are::

    data.topStickyWidgets[]  type=horizontal-block-list   -> the date strip
    data.showtimeWidgets[]   type=groupList
      └ venueGroup
         └ venue-card        additionalData.venueName / venueCode
            └ showtimes[]    title = "07:30 PM", screenAttr = format
              (or showtimesSections[].showtimes[], since December 2026,
              with the categories on each show's sheet: ``_sheet_categories``)
               └ additionalData.categories[].availStatus
                   0 sold out · 1 almost full · 2 filling fast · 3 available

Each category (verified from a live read, Sept 2026) is a price tier::

    {"priceCode": "0002", "priceDesc": "GOLD", "curPrice": "295.00",
     "areaCatCode": "0000000002", "availStatus": "3", "seatLayout": true,
     "categoryRange": "1|2|3|4|5|6"}

That is the finest grain this endpoint has. It carries no rows, no seats and
no seat map — ``seatLayout`` is a flag that the web client may draw one,
from an endpoint this module does not know. ``parse_seat_categories`` reads
the categories onto each ``Showtime`` (from the same response — no second
request) and nothing finer.

The page's data is not a published interface. It can change shape or start
refusing us without notice, which is exactly why every parse step below is
defensive and every failure raises :class:`PlatformError` rather than
returning an empty listing. An empty listing means "no shows"; a raised error
means "we don't know" — the monitoring engine treats those very differently.
"""

from __future__ import annotations

import json
import random
import re
import time
from dataclasses import dataclass, replace
from typing import Any, Iterable
from urllib.parse import urljoin, urlparse

from config import seat_sections
from config.timezone import now_ist
from platforms.http import REQUEST_ERRORS, USER_AGENT, build_session
from monitor.models import (
    Availability,
    MovieRef,
    ReadFailure,
    SeatCategory,
    Showtime,
    Snapshot,
    Venue,
    dedupe,
    merge_categories,
)
from platforms.base import PlatformBlocked, PlatformError, PlatformNotFound, PlatformRateLimited
from platforms import access, answers
from platforms.request_gate import NOT_DATA, PLATFORM as _GATED, WAIT_503, parse_retry_after, report_429, request_gate

#: The error of a request BookMyShow answered with HTTP 429. One attempt: a
#: 429 is never retried (``BookMyShowProvider._send``).
RATE_LIMITED_TEXT = "BookMyShow rate-limited the request (HTTP 429 (rate limited))."
#: A request of a read that was not sent because an earlier one met HTTP 429.
NOT_REQUESTED_TEXT = "Not requested: BookMyShow rate-limited an earlier request of this read (HTTP 429)."
#: The same after a refusal (``platforms.answers``).
REFUSED_TEXT = "Not requested: BookMyShow refused an earlier request of this read."
SITE = "https://in.bookmyshow.com"

#: City -> (regionCode, regionSlug, latitude, longitude, geohash).
#: V1 targets Hyderabad; the rest are here so the provider isn't city-locked.
REGIONS: dict[str, tuple[str, str, str, str, str]] = {
    "hyderabad": ("HYD", "hyderabad", "17.385", "78.487", "tep"),
    "bengaluru": ("BANG", "bengaluru", "12.972", "77.594", "tdr"),
    "chennai": ("CHEN", "chennai", "13.056", "80.206", "tf3"),
    "mumbai": ("MUMBAI", "mumbai", "19.076", "72.878", "te7"),
    "delhi-ncr": ("NCR", "delhi-ncr", "28.613", "77.209", "ttn"),
    "pune": ("PUNE", "pune", "18.520", "73.856", "te2"),
    "kolkata": ("KOLK", "kolkata", "22.573", "88.364", "tun"),
}
DEFAULT_CITY = "hyderabad"

#: BookMyShow's per-category seat status.
#: 1 and 2 still mean "you can buy a ticket right now", so they count as
#: AVAILABLE — a filling-fast show is a show you want to be emailed about.
AVAIL_STATUS = {
    "0": Availability.SOLD_OUT,
    "1": Availability.AVAILABLE,
    "2": Availability.AVAILABLE,
    "3": Availability.AVAILABLE,
}

DATE_STYLE = {
    "date-selected": "BOOKABLE",
    "date-default": "BOOKABLE",
    "date-disabled": "NOT_OPEN",
}

EVENT_CODE_RE = re.compile(r"^ET\d{6,}$", re.IGNORECASE)
DATE_CODE_RE = re.compile(r"^\d{8}$")
ANY_EVENT_CODE_RE = re.compile(r"ET\d{6,}")

TIMEOUT = 20
MAX_ATTEMPTS = 3
BACKOFF_BASE = 2.0

#: Where the browse page for a city lives. Used both as a Referer for the
#: listing endpoints and as the HTML fallback strategy's target.
BROWSE_PATH = "/explore/movies-{slug}"


# ──────────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────────
def parse_listing_url(url: str) -> dict[str, str]:
    """Pull the event code, city slug and optional date out of a BMS URL.

    Accepts any of::

        https://in.bookmyshow.com/movies/hyderabad/<title>/buytickets/ET00123456
        https://in.bookmyshow.com/movies/hyderabad/buytickets/ET00123456/20260925
        ET00123456
    """
    raw = (url or "").strip()
    if not raw:
        raise PlatformError("Paste a BookMyShow movie link first.")

    if EVENT_CODE_RE.match(raw):
        return {"event_code": raw.upper(), "region_slug": DEFAULT_CITY, "date_code": ""}

    parsed = urlparse(raw if "//" in raw else f"https://{raw}")
    if "bookmyshow" not in (parsed.netloc or "").lower():
        raise PlatformError("That doesn't look like a BookMyShow link.")

    parts = [p for p in (parsed.path or "").strip("/").split("/") if p]
    out = {"event_code": "", "region_slug": "", "date_code": ""}
    for part in parts:
        if EVENT_CODE_RE.match(part):
            out["event_code"] = part.upper()
        elif DATE_CODE_RE.match(part):
            out["date_code"] = part

    for anchor in ("movies", "buytickets"):
        if anchor in parts:
            idx = parts.index(anchor)
            if idx + 1 < len(parts) and not EVENT_CODE_RE.match(parts[idx + 1]):
                out["region_slug"] = parts[idx + 1]
                break

    if not out["event_code"]:
        raise PlatformError(
            "No event code in that link. Open the movie's 'Book tickets' page "
            "on BookMyShow and copy the URL — it contains an ET… code."
        )
    if not out["region_slug"] or out["region_slug"] not in REGIONS:
        out["region_slug"] = DEFAULT_CITY
    return out


def region_for(slug: str) -> tuple[str, str, str, str, str]:
    return REGIONS.get((slug or "").lower().strip(), REGIONS[DEFAULT_CITY])


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _dicts(value: Any) -> Iterable[dict[str, Any]]:
    """Iterate only the dicts in something that may not even be a list."""
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                yield item


def _dig(node: Any, *keys: str) -> Any:
    """Follow a key path, returning None the moment it doesn't exist."""
    for key in keys:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


def _walk_dicts(node: Any, depth: int = 0):
    """Yield every dict inside an arbitrarily nested payload."""
    if depth > 12:
        return
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk_dicts(value, depth + 1)
    elif isinstance(node, list):
        for item in node:
            yield from _walk_dicts(item, depth + 1)


def _event_code_in(node: dict[str, Any]) -> str:
    """The ET code carried by a node, if it has one on a plausible key."""
    for key, value in node.items():
        if not isinstance(value, str):
            continue
        candidate = value.strip().upper()
        if EVENT_CODE_RE.match(candidate) and (
            "code" in key.lower() or "id" in key.lower() or key.lower().startswith("event")
        ):
            return candidate
    return ""


def _first_text(node: dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        value = node.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, list):
            parts = [v.strip() for v in value if isinstance(v, str) and v.strip()]
            if parts:
                return ", ".join(dict.fromkeys(parts))
    return ""


def _first_url(node: dict[str, Any], keys: tuple[str, ...]) -> str:
    value = _first_text(node, keys)
    if value.startswith("//"):
        return f"https:{value}"
    return value if value.startswith("http") else ""


#: Keys under which a showtime *could* carry its own link. Live payloads
#: (see tools/bms_shape2.py output, Sept 2026) carry none of these — a
#: showtime's ``cta`` is ``{"type": "showTimeRedirect"}`` with analytics only,
#: and the web client builds the seat-layout navigation in JavaScript. So this
#: is opportunistic: if BookMyShow ever publishes one, we use it; until then
#: the showtime links to the date's booking page, which is derived, not made up.
SHOW_URL_KEYS = ("url", "webUrl", "deeplink", "deepLink", "redirectUrl",
                 "navigationUrl", "seatLayoutUrl", "href")


def is_bookmyshow_url(value: str) -> bool:
    """Only an absolute https link on a BookMyShow host is ever used."""
    try:
        parsed = urlparse((value or "").strip())
    except ValueError:
        return False
    host = (parsed.netloc or "").lower()
    return parsed.scheme == "https" and (host == "bookmyshow.com" or host.endswith(".bookmyshow.com"))


def published_show_url(show: dict[str, Any]) -> str:
    """A show-level link, if and only if the payload itself contains one."""
    for node in (show, show.get("cta"), _dig(show, "cta", "additionalData"),
                 show.get("additionalData")):
        if not isinstance(node, dict):
            continue
        for key in SHOW_URL_KEYS:
            value = _text(node.get(key))
            if value.startswith("//"):
                value = f"https:{value}"
            if is_bookmyshow_url(value):
                return value
    return ""


def _shape(node: Any) -> str:
    """What a value *is*, for a log line: its type, and a dict's key names.
    Names only — never a value — so a diagnostic cannot carry anything the
    response held."""
    if isinstance(node, dict):
        keys = sorted(str(k) for k in node)[:12]
        return "object{" + ",".join(keys) + ("…" if len(node) > 12 else "") + "}"
    if isinstance(node, list):
        return f"list[{len(node)}]"
    return type(node).__name__


def validate_showtimes_payload(payload: Any, event_code: str = "") -> dict[str, Any]:
    """The response's ``data``, once it is recognisably a showtimes answer.

    An HTTP 200 is not an answer by itself. BookMyShow can change this
    undocumented endpoint, and a bot check can be served as JSON with a 200:
    read leniently, either one parses to "no theatres, no shows" and every
    monitor on the film quietly reports *not listed yet* for as long as it
    lasts. So the envelope is checked before anything is read out of it, and
    anything else raises :class:`PlatformError` — "we don't know", which the
    checker never mistakes for "nothing is listed".

    What is required is only what every showtimes answer has carried
    (``tests/conftest.py`` ``build_payload`` mirrors a live read): an object
    with a ``data`` object holding a ``showtimeWidgets`` *list*, and — when
    it is there at all — a ``topStickyWidgets`` list (the date strip). An
    empty ``showtimeWidgets`` list, or one with no theatre cards in it, is a
    legitimate empty listing and passes; a theatre list whose structure is
    not the one the parser walks does not (``_theatre_list_problem``).
    """
    problem = ""
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(payload, dict):
        problem = "the response is not an object"
    elif not isinstance(data, dict):
        problem = "it has no 'data' object"
    elif not isinstance(data.get("showtimeWidgets"), list):
        problem = ("'showtimeWidgets' is missing" if "showtimeWidgets" not in data
                   else "'showtimeWidgets' is not a list")
    elif "topStickyWidgets" in data and not isinstance(data["topStickyWidgets"], list):
        problem = "the date strip ('topStickyWidgets') is not a list"
    elif data["showtimeWidgets"] and not any(
            isinstance(w, dict) and isinstance(w.get("type"), str) for w in data["showtimeWidgets"]):
        problem = "'showtimeWidgets' holds no widget TicketRadar recognises"
    else:
        problem = _theatre_list_problem(data["showtimeWidgets"])
    if problem:
        _unrecognised(problem, event_code, payload, data)
    return data


def _theatre_list_problem(widgets: list[Any]) -> str:
    """Why the theatre list inside ``showtimeWidgets`` is not one, or "".

    The path the parser walks is ``groupList → venueGroup → venue-card →
    showtimes[]``. Each level may be *empty* — that is a film with nothing
    listed — but a level that has content and none of the kind the next
    level needs is a structure this module does not know, and reading it
    would produce "no theatres" out of a response full of them.
    """
    for widget in _dicts(widgets):
        if widget.get("type") != "groupList":
            continue
        groups = widget.get("data")
        if not isinstance(groups, list):
            return "the theatre list ('groupList') has no list of groups"
        venue_groups = [g for g in _dicts(groups) if g.get("type") == "venueGroup"]
        if groups and not venue_groups:
            return "the theatre list holds no 'venueGroup'"
        for group in venue_groups:
            cards = group.get("data")
            if not isinstance(cards, list):
                return "a theatre group has no list of theatres"
            venue_cards = [c for c in _dicts(cards) if c.get("type") == "venue-card"]
            if cards and not venue_cards:
                return "a theatre group holds no 'venue-card'"
            if any("showtimes" in c and not isinstance(c["showtimes"], list) for c in venue_cards):
                return "a theatre's 'showtimes' is not a list"
            if any("showtimesSections" in c and not (
                    isinstance(c["showtimesSections"], list)
                    and all(isinstance(s, dict) and isinstance(s.get("showtimes"), list)
                            for s in c["showtimesSections"])) for c in venue_cards):
                return "a theatre's 'showtimesSections' hold no list of shows"
            if venue_cards and not any("showtimes" in c or "showtimesSections" in c for c in venue_cards):
                return "no theatre carries a list of shows"
    return ""


def _shows_of(card: dict[str, Any], event_code: str = ""):
    """A theatre card's shows: its own ``showtimes``, or those of its
    ``showtimesSections`` (how BookMyShow sends them since December 2026).
    A section names the event it is for; another event's shows are not this
    film in this language and format, so they are left out."""
    yield from _dicts(card.get("showtimes"))
    for section in _dicts(card.get("showtimesSections")):
        about = section.get("additionalData")
        named = _text(about.get("eventCode")) if isinstance(about, dict) else ""
        if not (named and event_code and named != event_code):
            yield from _dicts(section.get("showtimes"))


#: What a show's sheet says about a category, as the ``availStatus`` that
#: says the same. Anything else stays unknown.
_SHEET_STATUS = {"SOLD OUT": "0", "ALMOST FULL": "1", "FILLING FAST": "2", "AVAILABLE": "3"}


def _sheet_categories(show: dict[str, Any]) -> list[dict[str, Any]]:
    """The seat categories on a show's details sheet, written as the entries
    of ``additionalData.categories``. The sheet has names, prices and
    statuses, and no area numbers."""
    node: Any = show
    for key in ("customGestureCTA", "additionalData", "bottomSheetData"):
        node = node.get(key) if isinstance(node, dict) else None
    out = []
    for widget in _dicts(node.get("widgets") if isinstance(node, dict) else None):
        said = widget.get("variableData")
        if not isinstance(said, dict) or not _text(said.get("seatType")):
            continue
        out.append({
            "priceDesc": _text(said.get("seatType")),
            "curPrice": _text(said.get("seatCost")).lstrip("\u20b9").strip(),
            "availStatus": _SHEET_STATUS.get(" ".join(_text(said.get("seatAvalibility")).upper().split()), ""),
        })
    return out


def _numbered(show: Showtime) -> Showtime:
    """The show with the area numbers of a verified auditorium
    (``config.seat_sections``) on categories that came without one, by their
    exact name. Several sections of one name are told apart only when they
    all have the same status; otherwise they stay without a number."""
    if not show.categories or any(c.area_code for c in show.categories):
        return show
    known = seat_sections.on_screen(show.venue_code, show.format_labels)
    if not known:
        return show
    out = []
    for cat in show.categories:
        same = [c for c in show.categories if c.name == cat.name]
        areas = [s.area_code for s in known if seat_sections.listed_as(s, cat.name, len(same))]
        nth = next(i for i, c in enumerate(same) if c is cat)
        sure = len(areas) == len(same) and len({c.availability for c in same}) == 1
        out.append(replace(cat, area_code=areas[nth]) if sure else cat)
    return replace(show, categories=tuple(out))


def _unrecognised(problem: str, event_code: str, payload: Any, data: Any = None) -> None:
    """Log what came back (shapes and key names only) and raise."""
    print(f"[bookmyshow] unrecognised showtimes response for {event_code or '?'}: {problem} "
          f"— response={_shape(payload)} data={_shape(data)}", flush=True)
    raise PlatformError(
        f"BookMyShow answered, but not with a showtimes listing TicketRadar recognises ({problem}). "
        "This is not a 'no shows' answer — the response format may have changed."
    )


def _price(value: Any) -> str:
    """A price as the payload wrote it — "295.00" — or a number's text."""
    if isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        return f"{value:.2f}"
    return _text(value)


def parse_seat_categories(show_data: Any) -> tuple[SeatCategory, ...]:
    """The seat categories of one showtime's ``additionalData``.

    Reads only what the payload carries — name, code, price, area code,
    status, the seat-layout flag. Anything that is not a list of category
    dicts, or a category with neither a name nor a code, yields nothing:
    an empty tuple is "no categories published", which is what a listing
    not yet on sale looks like, never a guess.
    """
    if not isinstance(show_data, dict):
        return ()
    out: list[SeatCategory] = []
    for cat in _dicts(show_data.get("categories")):
        name = _text(cat.get("priceDesc")) or _text(cat.get("categoryName")) or _text(cat.get("name"))
        code = _text(cat.get("priceCode")) or _text(cat.get("categoryCode"))
        if not name and not code:
            continue
        status = AVAIL_STATUS.get(str(cat.get("availStatus", "")).strip())
        out.append(SeatCategory(
            code=code,
            name=name or code,
            availability=status or Availability.NOT_BOOKABLE,
            price=_price(cat.get("curPrice")),
            area_code=_text(cat.get("areaCatCode")),
            has_seat_layout=cat.get("seatLayout") is True or _text(cat.get("seatLayout")).lower() == "true",
        ))
    return tuple(out)


#: Script blocks that carry a page's server-rendered data.
_EMBEDDED_JSON_RE = re.compile(
    r"<script[^>]*(?:id=[\"'](?:__NEXT_DATA__|__NUXT_DATA__)[\"']|"
    r"type=[\"']application/json[\"'])[^>]*>(.*?)</script>",
    re.DOTALL | re.IGNORECASE,
)
#: ...and where a script assigns it. What follows the object on the same line
#: (another statement, a semicolon) does not matter: the object ends itself.
_ASSIGNED_JSON_RE = re.compile(r"window\.(?:__INITIAL_STATE__|__PRELOADED_STATE__|__DATA__)\s*=\s*(?=\{)")


def showtimes_in_page(html: str, event_code: str, region_code: str, date_code: str = "") -> dict[str, Any]:
    """The showtimes answer a booking page carries for this event, city and date.

    BookMyShow's page holds, in ``window.__INITIAL_STATE__``, the answers it
    was drawn from, each under its question
    (``fetchPrimaryDynamic-<event>-…-<date>-<city>-``). There may be several,
    for other dates among them, in any order. Only a completed answer to this
    very question counts (:func:`_answer_for`); anything else raises, and is
    never read as "no shows"."""
    for state in _embedded_json(html):
        node: Any = state
        for key in ("showtimesFunctionalApi", "queries"):
            node = node.get(key) if isinstance(node, dict) else None
        if not isinstance(node, dict):
            continue
        answers: list[tuple[str, dict[str, Any]]] = []
        for name, query in node.items():
            if not (name.startswith(f"fetchPrimaryDynamic-{event_code}-") and f"-{region_code}-" in name):
                continue
            if isinstance(query, dict) and query.get("status") == "fulfilled" and isinstance(query.get("data"), dict):
                day = re.search(rf"-(\d{{8}})-{re.escape(region_code)}-", name)
                answers.append((day.group(1) if day else "", query))
        if not answers:
            raise PlatformError(f"BookMyShow's page has no showtimes answer for {event_code}. "
                                "This is not a 'no shows' answer.")
        return _answer_for(answers, event_code, date_code)
    raise PlatformError("BookMyShow's page carries no data TicketRadar recognises. "
                        "This is not a 'no shows' answer — the page may have changed.")


def _answer_for(answers: list[tuple[str, dict[str, Any]]], event_code: str, date_code: str) -> dict[str, Any]:
    """Of a page's completed answers, ``(date asked, query)``, the one for
    ``date_code``.

    * The answer to that date's own question, the newest if there are several.
    * For a date that is not on sale BookMyShow answers for another day. Such
      an answer says something about the date asked only through its list of
      dates, and only when that list leaves the date out or names it closed.
    * With no date asked: the page's own first day.
    """
    own = [query for day, query in answers if day == date_code]
    if own:
        data = _newest(own, event_code)
        marked, on_sale, _closed = _date_strip(data)
        if (date_code and marked and marked != date_code and date_code in on_sale
                and date_code not in _show_dates(data)):
            raise PlatformError(f"BookMyShow's page answered for {event_code} on another day than the one asked for. "
                                "This is not a 'no shows' answer.")
        return data
    if not date_code:
        first = min(day for day, _ in answers)
        return _newest([query for day, query in answers if day == first], event_code)
    for _, query in sorted(answers, key=lambda a: _answered_at(a[1]), reverse=True):
        marked, on_sale, closed = _date_strip(query["data"])
        if marked == date_code or ((on_sale or closed) and date_code not in on_sale):
            return query["data"]
    raise PlatformError(f"BookMyShow's page has no showtimes answer for {event_code} on the date asked for. "
                        "This is not a 'no shows' answer.")


def _answered_at(query: dict[str, Any]) -> float:
    """When the page's own client had this answer, or 0 when it does not say."""
    at = query.get("fulfilledTimeStamp")
    return float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) else 0.0


def _newest(queries: list[dict[str, Any]], event_code: str) -> dict[str, Any]:
    """The newest of several answers to one question. Two that differ and do
    not say which is newer are no answer: one of them is out of date."""
    newest = max(_answered_at(q) for q in queries)
    latest = [q["data"] for q in queries if _answered_at(q) == newest]
    if any(data != latest[0] for data in latest[1:]):
        raise PlatformError(f"BookMyShow's page carries two different answers for {event_code} and does not say "
                            "which is newer. This is not a 'no shows' answer.")
    return latest[0]


def _date_strip(payload: dict[str, Any]) -> tuple[str, set[str], set[str]]:
    """An answer's list of dates: the one it marks as its own ("" for none),
    those on sale and those still closed."""
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    marked, on_sale, closed = "", set(), set()
    for widget in _dicts(data.get("topStickyWidgets")):
        if widget.get("type") != "horizontal-block-list":
            continue
        for item in _dicts(widget.get("data")):
            code, style = _text(item.get("id")), _text(item.get("styleId"))
            if DATE_CODE_RE.match(code):
                (closed if DATE_STYLE.get(style) == "NOT_OPEN" else on_sale).add(code)
                marked = marked or (code if style == "date-selected" else "")
    return marked, on_sale, closed


def _show_dates(payload: dict[str, Any]) -> set[str]:
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    return {_text(node["showDateCode"]) for node in _walk_dicts(data.get("showtimeWidgets")) if "showDateCode" in node}


def _other_events(payload: dict[str, Any], event_code: str) -> set[str]:
    """The events the theatres' sections of an answer name besides its own."""
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    named = {_text((section.get("additionalData") or {}).get("eventCode"))
             for card in _walk_dicts(data.get("showtimeWidgets")) if card.get("type") == "venue-card"
             for section in _dicts(card.get("showtimesSections")) if isinstance(section.get("additionalData"), dict)}
    return named - {"", event_code}


#: The one form a booking page's address may take when BookMyShow sends a read
#: on to it: the same city and event, on BookMyShow's own site.
_CANONICAL_RE = re.compile(r"/movies/([a-z0-9-]+)/(?:[a-z0-9-]+/)?buytickets/(ET\d+)(?:/(\d{8}))?/?", re.IGNORECASE)


def same_page_at(location: str, url: str) -> str:
    """The address a redirect names, when it is the very page that was asked
    for (same site, city and event, and the same date or none) under its
    proper title; else ""."""
    try:
        asked, to = urlparse(url), urlparse(urljoin(url, (location or "").strip()))
    except ValueError:
        return ""
    if (to.scheme, to.netloc.lower()) != ("https", asked.netloc.lower()):
        return ""
    was, now = _CANONICAL_RE.fullmatch(asked.path), _CANONICAL_RE.fullmatch(to.path)
    if not was or not now or was[1].lower() != now[1].lower() or was[2].upper() != now[2].upper():
        return ""
    if now[3] not in (None, was[3]) or to.path.rstrip("/") == asked.path.rstrip("/"):
        return ""
    return f"{SITE}{to.path.rstrip('/')}"


#: The part of a booking page's address that names its event.
_BOOKING_PAGE_RE = re.compile(r"/buytickets/ET\w+")


def _embedded_json(html: str):
    """Yield each parseable JSON blob embedded in a page."""
    for match in _EMBEDDED_JSON_RE.finditer(html or ""):
        blob = match.group(1).strip()
        if not blob.startswith(("{", "[")):
            continue
        try:
            yield json.loads(blob)
        except ValueError:
            continue
    for match in _ASSIGNED_JSON_RE.finditer(html or ""):
        try:
            yield json.JSONDecoder().raw_decode(html, match.end())[0]
        except ValueError:
            continue


#: BookMyShow serves posters keyed by the ``EventImageCode`` the listing
#: hands us. Verified against the live CDN from a runner: the
#: discovery-catalog path 404s, this one returns the image.
POSTER_CDN = "https://in.bmscdn.com/events/moviecard/{code}.jpg"


def poster_url(image_code: str) -> str:
    """A poster URL for a real image code, or '' — never a placeholder."""
    code = (image_code or "").strip()
    return POSTER_CDN.format(code=code) if code else ""


#: Dimensions that are just "the normal screening". Anything else is a
#: premium-format variant of the same film in the same language.
BASE_DIMENSIONS = {"2D", ""}


def _primary_children(children: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """One *row* per language, with the plain screening as its canonical event.

    BookMyShow lists a film once per language *and* once per premium format:
    Avengers Endgame: Encore appears as English 2D, English 3D, English 4DX
    3D, English MS-Infinity Vision (twice) and Telugu 2D. Showing all six in a
    movie picker is noise — the user wants "Avengers Endgame: Encore,
    English", and then to pick the theatre and format.

    The premium siblings are **not** interchangeable with the base event,
    though: each is its own event with its own showtimes, and the base
    event's answer does not include them. Verified live (bms-diagnose, Sept
    2026): the English 2D event returned 3 theatres, while the five siblings
    held the other 6 — every PVR, AMB and Cinepolis screen. So the siblings
    are kept on the row as :attr:`MovieRef.variants` and swept by
    :meth:`BookMyShowProvider.fetch`; collapsing them out of the *picker* is
    fine, dropping them from the *data* is how a theatre list ends up a third
    of the truth.
    """
    by_language: dict[str, dict[str, Any]] = {}
    for child in children:
        language = _text(child.get("EventLanguage"))
        dimension = _text(child.get("EventDimension")).upper()
        current = by_language.get(language)
        if current is None:
            by_language[language] = child
            continue
        # Prefer the plain screening as the canonical event for a language.
        current_dim = _text(current.get("EventDimension")).upper()
        if dimension in BASE_DIMENSIONS and current_dim not in BASE_DIMENSIONS:
            by_language[language] = child
    return by_language


def _sibling_events(children: list[dict[str, Any]], primary: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    """``(event_code, format label)`` for every other event in the primary's language."""
    language = _text(primary.get("EventLanguage"))
    primary_code = _text(primary.get("EventCode")).upper()
    out: list[tuple[str, str]] = []
    seen = {primary_code}
    for child in children:
        code = _text(child.get("EventCode")).upper()
        if _text(child.get("EventLanguage")) != language or code in seen:
            continue
        if not EVENT_CODE_RE.match(code):
            continue
        seen.add(code)
        out.append((code, clean_format(_text(child.get("EventDimension")))))
    return tuple(out)


@dataclass
class DayRead:
    """What :meth:`BookMyShowProvider.read_day` learned about one film on one
    date. ``errors`` holds ``(event_code, message)`` for each premium sibling
    that could not be read — those shows are missing, and the caller says so."""

    movie: MovieRef
    date_code: str
    venues: list[Venue]
    showtimes: list[Showtime]
    errors: list[tuple[str, str]]
    events: int
    fetched_at: Any = None


@dataclass(frozen=True)
class ListingResult:
    """What one listing strategy came back with.

    ``authoritative`` says whether an empty ``movies`` list can be trusted to
    mean "this city has nothing on". A structured endpoint whose wrapper we
    found and parsed can vouch for that; an HTML scrape that simply matched
    nothing cannot, and must let the next strategy try.
    """

    movies: list[MovieRef]
    authoritative: bool = False


def split_venue_name(full_name: str) -> tuple[str, str]:
    """'AMB Cinemas: Gachibowli' -> ('AMB Cinemas', 'Gachibowli').

    BookMyShow encodes the locality in the venue name rather than a separate
    field, so the split is how the UI gets a clean title and an area line.
    Names without the separator are returned unchanged with no area, rather
    than having one guessed for them.
    """
    name = (full_name or "").strip()
    if ":" in name:
        head, _, tail = name.partition(":")
        head, tail = head.strip(), tail.strip()
        if head and tail:
            return head, tail
    return name, ""


#: BookMyShow's spellings of Marvel Studios' Infinity Vision screen — "MS -
#: Infinity Vision", "Ms-Infinity Vsn 3D", "MS - Infinity Vision 3D" — as one
#: label each for 2D and 3D. Only a string that names it is ever mapped;
#: nothing is inferred from a theatre or a film.
INFINITY_VISION_RE = re.compile(r"^\s*ms\s*-?\s*infinity\s*(?:vision|vsn)\.?\s*(3\s*d|2\s*d)?\s*$", re.I)
INFINITY_VISION = "Infinity Vision"


def clean_format(raw: str) -> str:
    """'2D DOLBY CINEMA' -> 'Dolby Cinema 2D' is overkill; we just tidy case.

    BookMyShow returns things like ``"DOLBY CINEMA"``, ``"ICE 4K LASER"`` or
    ``"2D"``. We title-case words but keep known all-caps tokens intact so
    "IMAX" doesn't become "Imax". The one spelling we canonicalise is
    Infinity Vision (``INFINITY_VISION_RE``), which BookMyShow writes three
    ways for one screen.
    """
    infinity = INFINITY_VISION_RE.match(raw or "")
    if infinity:
        dim = (infinity.group(1) or "").replace(" ", "").upper() or "2D"
        return f"{INFINITY_VISION} {dim}"
    keep_upper = {"2D", "3D", "4DX", "IMAX", "ICE", "HDR", "4K", "MX4D", "EPIQ", "LUXE", "PXL", "PCX"}
    words = [w for w in re.split(r"\s+", (raw or "").strip()) if w]
    out = []
    for w in words:
        out.append(w.upper() if w.upper() in keep_upper else w.title())
    return " ".join(out)


# ──────────────────────────────────────────────────────────────────────────
# Provider
# ──────────────────────────────────────────────────────────────────────────
class BookMyShowProvider:
    slug = "bookmyshow"
    name = "BookMyShow"

    def __init__(self, session=None, sleeper=time.sleep) -> None:
        self._session = session if session is not None else build_session()
        self._sleep = sleeper
        #: Each listed row's own dimension ("2D", "3D"…) as the city listing
        #: gave it, by event code. Filled by the QUICKBOOK strategy, read by
        #: the catalogue sync (``monitor.catalogue``) so the Showtime Explorer
        #: can say "2D" for a base event's shows — its showtimes name only the
        #: screen. Nothing else reads it; ``MovieRef`` is unchanged.
        self.base_dimensions: dict[str, str] = {}
        #: Booking pages BookMyShow keeps under another title (``_forwarded``).
        self._moved: dict[str, str] = {}

    # ── HTTP ─────────────────────────────────────────────────────────────
    def _headers(self, region: tuple[str, str, str, str, str], *,
                 accept: str = "application/json, text/plain, */*") -> dict[str, str]:
        """What is asked for and for which city; nothing that poses as a browser."""
        region_code, region_slug, lat, lon, geohash = region
        return {
            "User-Agent": USER_AGENT,
            "Accept": accept,
            "Accept-Language": "en-US,en;q=0.9",
            "x-region-code": region_code,
            "x-region-slug": region_slug,
            "x-geohash": geohash,
            "x-latitude": lat,
            "x-longitude": lon,
            "x-location-selection": "manual",
            # The city listing takes the city from this cookie.
            "Cookie": f"Rgn=Code%3D{region_code}",
        }

    def _raw_get(self, url: str, headers: dict[str, str], params: dict[str, str] | None = None):
        """A single unretried request, for the city listing. Returns the response or raises."""
        return self._send(url, headers, params or {})

    def _send(self, url: str, headers: dict[str, str], params: dict[str, str]):
        """Every BookMyShow request goes through here, and through the
        process's request gate (``platforms.request_gate``).

        The gate may hold the request (``PlatformRateLimited``,
        ``refused=True``: nothing is sent). An HTTP 429 is reported to it
        with the server's ``Retry-After`` and the moment it arrived, then
        raised at once — never retried, never followed by another request of
        the read. A refusal (``platforms.answers.refusal``: HTTP 401 or 403,
        or a bot check under any status) is taken at its word: every process
        stops asking until the owner allows it again
        (``platforms.access.RESUME_REFUSALS_UNTIL``).

        ``before_request`` leaves a record that this request is under way.
        ``finished`` closes it. A process that dies in between leaves it
        open, and then nobody asks until the owner has looked (``SharedGate``).
        So only what is known closes it: an answer, or that none came.
        """
        gate = request_gate()
        gate.before_request(_GATED)
        try:
            resp = self._session.get(url, headers=headers, params=params, timeout=TIMEOUT)
        except REQUEST_ERRORS:
            gate.finished(_GATED)
            raise
        status = getattr(resp, "status_code", None)
        if status == 429:
            # Recorded, then raised — always, whatever the header holds.
            report_429(gate, resp, where=url.rsplit("/", 1)[-1][:40])
        text = getattr(resp, "text", "") or ""

        def stop(where: str) -> None:
            at = gate.now()
            asked = parse_retry_after((getattr(resp, "headers", None) or {}).get("Retry-After"), now=at)
            gate.rate_limited(_GATED, at=at, retry_after=asked, where=where)

        if refused := answers.refusal(resp, text):
            stop(refused)
            raise PlatformBlocked(f"BookMyShow refused the request ({refused.removesuffix(', refused by BookMyShow')}). "
                                  "This is not a 'no tickets' answer.")
        if answers.asked_to_wait(resp):
            stop(WAIT_503)
            raise PlatformRateLimited("BookMyShow asked TicketRadar to wait (HTTP 503 with Retry-After).",
                                      at=gate.now())
        got = answers.not_data(resp, text) if "json" in headers.get("Accept", "json") else (
            answers.not_the_page(resp, text, booking.group(0)) if (booking := _BOOKING_PAGE_RE.search(url)) else "")
        if got:
            stop(f"{NOT_DATA} ({got})")
            raise PlatformError(f"BookMyShow answered with {got} instead of data (HTTP {status}). "
                                "This is not a 'no tickets' answer.")
        if status == 200 or (300 <= (status or 0) < 400
                             and same_page_at((getattr(resp, "headers", None) or {}).get("Location") or "", url)):
            gate.answered(_GATED)
        gate.finished(_GATED)
        return resp

    def _get(self, event_code: str, date_code: str, region: tuple[str, str, str, str, str],
             page: str = "") -> dict[str, Any]:
        """One read of a film's public booking page, with bounded retries.

        The page (``page``, else the one without a title in its address) is
        the kind BookMyShow lists in its sitemap and describes to automated
        readers in ``llms.txt``. It carries the showtimes it shows
        (:func:`showtimes_in_page`), so nothing else is asked for.

        Retries only what retrying can fix: timeouts, connection resets and
        5xx. A refusal, a 429 and a request to wait are never retried:
        :meth:`_send` raises at once.
        """
        region_code, region_slug, *_ = region
        headers = {"User-Agent": USER_AGENT, "Accept": "text/html", "Accept-Language": "en-IN,en;q=0.9"}
        # Only the title comes from the stored link: the event is the one asked for.
        titled = re.search(r"/movies/[^/]+/([a-z0-9-]+)/buytickets/", page or "", re.IGNORECASE)
        url = self._listing_url(region_slug, event_code, titled.group(1) if titled else "")
        date_code = date_code if DATE_CODE_RE.match(date_code or "") else ""
        if date_code:
            url = f"{url}/{date_code}"
        url, moved = self._moved.get(url, url), False

        last_error = "unknown error"
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                resp = self._send(url, headers, {})
            except REQUEST_ERRORS as exc:
                last_error = f"{type(exc).__name__}: {exc}"
            else:
                if resp.status_code == 200:
                    payload = showtimes_in_page(resp.text or "", event_code, region_code, date_code)
                    # A 200 is only an answer once it looks like one.
                    validate_showtimes_payload(payload, event_code)
                    if others := _other_events(payload, event_code):
                        # Read under their own event, or not at all: which
                        # language or format they are is not said here.
                        print(f"[bookmyshow] this page also names {len(others)} other version(s); not counted here")
                    return payload

                if to := "" if moved else self._forwarded(resp, url):
                    # The page's own address under its proper title. Asked for
                    # once, through the gate like any request.
                    url, moved = to, True
                    continue

                if resp.status_code == 404:
                    raise PlatformNotFound(f"BookMyShow has no listing for {event_code} (HTTP 404).")
                if 500 <= resp.status_code < 600:
                    last_error = f"HTTP {resp.status_code} (BookMyShow server error)"
                else:
                    raise PlatformError(f"Unexpected HTTP {resp.status_code} from BookMyShow.")

            if attempt < MAX_ATTEMPTS:
                # Exponential backoff with jitter, so a scheduled fleet of
                # checks doesn't retry in lockstep.
                self._sleep(BACKOFF_BASE ** attempt + random.uniform(0, 0.75))

        raise PlatformError(f"Could not reach BookMyShow after {MAX_ATTEMPTS} attempts — {last_error}.")

    def _forwarded(self, resp, url: str) -> str:
        """Where BookMyShow keeps this very page, or "". Remembered when it is
        for the same date, so that later checks ask there at once."""
        if not 300 <= (getattr(resp, "status_code", None) or 0) < 400:
            return ""
        to = same_page_at((getattr(resp, "headers", None) or {}).get("Location") or "", url)
        if to and _CANONICAL_RE.fullmatch(urlparse(to).path)[3] == _CANONICAL_RE.fullmatch(urlparse(url).path)[3]:
            self._moved[url] = to
        return to

    # ── City catalogue ───────────────────────────────────────────────────
    #
    # BookMyShow has no public "what's showing in this city" API. `list_movies`
    # asks for its internal listing, and for another form of it only when one
    # answered with nothing usable (a changed format), never after a refusal.

    def listing_strategies(self):
        """(name, callable) pairs returning ListingResult, best-evidenced first.

        QUICKBOOK leads because it is the one that actually answered from a
        runner, and it answers with the richest data: 39 movie groups for
        Hyderabad, each with per-language child events, dimensions, censor
        rating, release date and a poster image code.
        """
        return [(name, read) for name, read in (
            ("quickbook", self._listing_quickbook),
            ("browse-html", self._listing_browse_html),
            # explore-api answered HTTP 500 on every runner attempt, so it is
            # last: kept because it costs nothing to try when the other two
            # have already failed, not because it has ever worked.
            ("explore-api", self._listing_explore_api),
        ) if name not in access.CITY_LIST_NOT_BY]

    def list_movies(self, region_slug: str = DEFAULT_CITY) -> list[MovieRef]:
        """Every movie currently listed in a city.

        Raises :class:`PlatformError` when no strategy could get an answer —
        which is emphatically different from returning ``[]``, meaning
        "we looked and the city has nothing listed".
        """
        region = region_for(region_slug)
        failures: list[str] = []
        if not access.CITY_LIST_VERIFIED:
            raise PlatformError(f"Nothing was asked: {access.CITY_LIST_OFF}.")

        for name, strategy in self.listing_strategies():
            try:
                result = strategy(region)
            except (PlatformRateLimited, PlatformBlocked):
                raise          # 429, held by the gate, or refused: no other way in is tried
            except PlatformError as exc:
                failures.append(f"{name}: {exc}")
                continue
            except Exception as exc:  # noqa: BLE001 - one bad parser must not end the chain
                failures.append(f"{name}: unexpected {type(exc).__name__}: {exc}")
                continue

            # An empty list from a strategy that genuinely parsed the listing
            # is an *answer*: this city has nothing on. Only fall through when
            # the strategy couldn't vouch for its own emptiness, or the city
            # would look unreachable every time it was simply quiet.
            if result.movies or result.authoritative:
                print(f"[bookmyshow] catalogue via '{name}': {len(result.movies)} movie(s)")
                return result.movies
            failures.append(f"{name}: returned nothing")

        raise PlatformError("Could not read the BookMyShow city listing — " + "; ".join(failures))

    def probe_listing(self, region_slug: str = DEFAULT_CITY) -> list[dict[str, Any]]:
        """Run every strategy and report what each did. Diagnostics only."""
        region = region_for(region_slug)
        report = []
        for name, strategy in self.listing_strategies():
            entry: dict[str, Any] = {"strategy": name}
            try:
                result = strategy(region)
            except Exception as exc:  # noqa: BLE001 - reporting, not flow control
                entry.update(ok=False, error=f"{type(exc).__name__}: {exc}")
            else:
                entry.update(
                    ok=bool(result.movies) or result.authoritative,
                    count=len(result.movies),
                    authoritative=result.authoritative,
                    sample=[f"{m.title} [{m.event_code}]" for m in result.movies[:5]],
                )
            report.append(entry)
        return report

    @staticmethod
    def _check_listing_response(resp) -> None:
        if resp.status_code != 200:
            raise PlatformError(f"HTTP {resp.status_code}")

    def _listing_explore_api(self, region: tuple[str, str, str, str, str]) -> ListingResult:
        """The JSON the browse page's own client calls."""
        region_code, region_slug, *_ = region
        url = f"{SITE}/api/explore/v1/discover/movies-{region_slug}"
        try:
            resp = self._raw_get(url, self._headers(region), {"regionCode": region_code})
        except REQUEST_ERRORS as exc:
            raise PlatformError(f"{type(exc).__name__}") from None
        self._check_listing_response(resp)
        try:
            payload = resp.json()
        except ValueError:
            raise PlatformError("not JSON") from None
        return ListingResult(self._movies_from_json(payload, region))

    def _listing_quickbook(self, region: tuple[str, str, str, str, str]) -> ListingResult:
        """The endpoint the city page's quick-book rail uses.

        Confirmed shape (see ``tools/bms_shape.py`` output)::

            moviesData.BookMyShow.arrEvents[]      one entry per movie *group*
              EventTitle      "Mandaadi"
              EventCode       "ET00442702"          group-level code
              ChildEvents[]                          one per language/format
                EventCode     "ET00514261"           the bookable code
                EventName     "Mandaadi (Telugu)"
                EventLanguage "Telugu"
                EventDimension "2D"
                EventImageCode "mandaadi-et00514261-…"

        The child events are what you can actually book, so each becomes its
        own selectable movie — that is how "Kantara (Telugu)" and
        "Kantara (Hindi)" end up as separate, separately-watchable rows.
        """
        region_code, region_slug, *_ = region
        headers = self._headers(region)
        try:
            resp = self._raw_get(
                f"{SITE}/serv/getData",
                headers,
                {"cmd": "QUICKBOOK", "type": "MT", "f": "json"},
            )
        except REQUEST_ERRORS as exc:
            raise PlatformError(f"{type(exc).__name__}") from None
        self._check_listing_response(resp)
        try:
            payload = resp.json()
        except ValueError:
            raise PlatformError("not JSON") from None

        events = _dig(payload, "moviesData", "BookMyShow", "arrEvents")
        if isinstance(events, list):
            # We found the wrapper, so we can vouch for an empty result.
            return ListingResult(self._movies_from_quickbook(payload, region), authoritative=True)
        # The wrapper moved: fall back to a generic tree walk and let a later
        # strategy speak if this finds nothing.
        return ListingResult(self._movies_from_json(payload, region))

    def _movies_from_quickbook(self, payload: Any,
                               region: tuple[str, str, str, str, str]) -> list[MovieRef]:
        groups = payload
        for key in ("moviesData", "BookMyShow", "arrEvents"):
            groups = groups.get(key) if isinstance(groups, dict) else None
            if groups is None:
                return []
        if not isinstance(groups, list):
            return []

        out: dict[str, MovieRef] = {}
        for group in groups:
            if not isinstance(group, dict):
                continue
            group_title = _text(group.get("EventTitle"))
            children = [c for c in _dicts(group.get("ChildEvents"))] or [group]

            for language, child in _primary_children(children).items():
                code = _text(child.get("EventCode")).upper()
                if not EVENT_CODE_RE.match(code) or code in out:
                    continue
                dimension = clean_format(_text(child.get("EventDimension")))
                if dimension:
                    self.base_dimensions[code] = dimension
                title = group_title or _text(child.get("EventName"))
                if not title:
                    continue
                out[code] = MovieRef(
                    platform=self.slug,
                    event_code=code,
                    title=title,
                    region_code=region[0],
                    region_slug=region[1],
                    city=region[1].replace("-", " ").title(),
                    language=language,
                    poster_url=poster_url(_text(child.get("EventImageCode"))),
                    source_url=self._listing_url(
                        region[1], code,
                        _text(child.get("EventURL")) or _text(group.get("EventURLTitle")),
                    ),
                    variants=_sibling_events(children, child),
                )
        return list(out.values())

    def _listing_browse_html(self, region: tuple[str, str, str, str, str]) -> ListingResult:
        """Parse the browse page itself.

        BookMyShow renders the city's movie list server-side and ships the
        data as JSON inside the document. We look for that payload first and
        only fall back to scraping links, because the embedded JSON carries
        titles and languages while the links carry only codes.
        """
        _, region_slug, *_ = region
        url = f"{SITE}{BROWSE_PATH.format(slug=region_slug)}"
        headers = self._headers(
            region, accept="text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        )
        try:
            resp = self._raw_get(url, headers)
        except REQUEST_ERRORS as exc:
            raise PlatformError(f"{type(exc).__name__}") from None
        self._check_listing_response(resp)

        html = resp.text or ""
        for payload in _embedded_json(html):
            movies = self._movies_from_json(payload, region)
            if movies:
                return ListingResult(movies)
        # Never authoritative: matching nothing in a page is as likely to mean
        # "the markup changed" as "the city is empty".
        return ListingResult(self._movies_from_links(html, region))

    # ── Turning whatever came back into MovieRefs ────────────────────────
    def _movies_from_json(self, payload: Any, region: tuple[str, str, str, str, str]) -> list[MovieRef]:
        """Walk an arbitrary payload for objects that look like a movie.

        These endpoints nest their results differently and rename their
        wrappers between releases, so instead of hard-coding a path we walk
        the tree for any dict carrying an event code plus a title. That
        survives re-nesting, which a fixed path does not.
        """
        found: dict[str, MovieRef] = {}
        for node in _walk_dicts(payload):
            code = _event_code_in(node)
            if not code or code in found:
                continue
            title = _first_text(node, ("EventTitle", "eventTitle", "title", "name",
                                       "EventName", "eventName", "movieName"))
            if not title:
                continue
            found[code] = MovieRef(
                platform=self.slug,
                event_code=code,
                title=title,
                region_code=region[0],
                region_slug=region[1],
                city=region[1].replace("-", " ").title(),
                language=_first_text(node, ("EventLanguage", "eventLanguage", "language",
                                            "languages", "movieLanguage")),
                poster_url=_first_url(node, ("EventImageURL", "eventImageUrl", "imageUrl",
                                             "posterUrl", "image", "portraitImageUrl")),
                source_url=self._listing_url(region[1], code),
            )
        return list(found.values())

    def _movies_from_links(self, html: str, region: tuple[str, str, str, str, str]) -> list[MovieRef]:
        """Last resort: event codes scraped out of the markup.

        Titles recovered this way are approximate — they come from the URL
        slug — so this strategy is only reached when nothing structured was
        available, and the sync step overwrites these titles with the real
        ones as soon as each movie's own listing is read.
        """
        out: dict[str, MovieRef] = {}
        pattern = re.compile(
            r'href="[^"]*?/movies/(?P<slug>[a-z0-9-]+)/(?P<title>[a-z0-9-]+)/(?P<code>ET\d{6,})',
            re.IGNORECASE,
        )
        for match in pattern.finditer(html):
            code = match.group("code").upper()
            if code in out:
                continue
            out[code] = MovieRef(
                platform=self.slug,
                event_code=code,
                title=match.group("title").replace("-", " ").title(),
                region_code=region[0],
                region_slug=region[1],
                city=region[1].replace("-", " ").title(),
                source_url=self._listing_url(region[1], code),
            )
        if out:
            return list(out.values())

        # Even the links changed shape: fall back to bare codes with no title,
        # which the sync step will fill in. Better than claiming the city is empty.
        return [
            MovieRef(
                platform=self.slug, event_code=code, title="",
                region_code=region[0], region_slug=region[1],
                city=region[1].replace("-", " ").title(),
                source_url=self._listing_url(region[1], code),
            )
            for code in dict.fromkeys(ANY_EVENT_CODE_RE.findall(html))
        ]

    def _listing_url(self, region_slug: str, event_code: str, title_slug: str = "") -> str:
        """The page a human would book on.

        BookMyShow accepts the form without a title slug, so the slug is
        included only when the listing gave us one — never guessed.
        """
        if title_slug:
            return f"{SITE}/movies/{region_slug}/{title_slug}/buytickets/{event_code}"
        return f"{SITE}/movies/{region_slug}/buytickets/{event_code}"

    # ── Public API ───────────────────────────────────────────────────────
    def resolve(self, url: str) -> Snapshot:
        parsed = parse_listing_url(url)
        region = region_for(parsed["region_slug"])
        payload = self._get(parsed["event_code"], parsed["date_code"], region, url)
        movie = self._movie_ref(payload, parsed, region, source_url=url.strip())
        return self._snapshot(payload, movie)

    #: The answers of the worker's present tick (``monitor.handoff.Tick``); None elsewhere.
    tick: Any = None

    def _answer(self, event_code: str, date_code: str, region: tuple[str, str, str, str, str],
                page: str = "") -> dict[str, Any]:
        """This tick's own answer to the same question, or BookMyShow's."""
        held = self.tick.get(region[1], event_code, date_code) if self.tick is not None else None
        if held is not None:
            return held
        payload = self._get(event_code, date_code, region, page)
        if self.tick is not None:
            on_sale, closed = self._parse_dates(payload.get("data") or {})
            self.tick.put(region[1], event_code, date_code, payload,
                          frozenset(on_sale) if on_sale or closed else None)
        return payload

    def answers_for(self, payload: dict[str, Any], asked: str) -> str:
        """The date an answer is for. Asked for one that is not on sale,
        BookMyShow answers for another and marks that one in its list."""
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        on_sale, closed = self._parse_dates(data)
        if not asked or asked in on_sale or not (on_sale or closed):
            return asked
        marked = self._answered_date(data)
        return marked if marked in on_sale else asked

    def read_kept(self, payload: dict[str, Any], movie: MovieRef, at: Any) -> Snapshot:
        """An answer that was kept (``monitor.handoff``), read as :meth:`fetch`
        reads one for this event alone, as old as it is."""
        validate_showtimes_payload(payload, movie.event_code)
        return replace(self._snapshot(payload, movie), fetched_at=at)

    def fetch(self, movie: MovieRef, date_codes: list[str] | None = None, *,
              skip: frozenset[tuple[str, str]] = frozenset(),
              last: frozenset[tuple[str, str]] = frozenset()) -> Snapshot:
        """``skip``: ``(event, date)`` not to ask (``monitor.reads.choose``).
        ``last``: those to ask after an event's other dates, whose answers
        will most likely do for them (``monitor.handoff.Tick``). For a watch
        (:attr:`tick`) the siblings are asked although the first event did not
        answer: it may need only one of them."""
        region = region_for(movie.region_slug)
        wanted = [c for c in (date_codes or []) if c] or [""]

        venues: dict[str, Venue] = {}
        showtimes: list[Showtime] = []
        bookable: list[str] = []
        closed: list[str] = []
        resolved = movie
        errors: list[PlatformError] = []
        #: Every request that did not answer. Kept, not dropped: the shows it
        #: would have carried are missing from this snapshot, and the checker
        #: must know that before it reads "not listed" out of what is left.
        failures: list[ReadFailure] = []
        missing: list[str] = []
        unsettled: list[ReadFailure] = []
        shut: list[tuple[str, str]] = []
        named = False
        #: The first HTTP 429 or refusal of this read: nothing more is requested after it.
        #: Every request it leaves unsent is a failure of the read, so the
        #: snapshot can never pass for a complete answer.
        limited: PlatformRateLimited | PlatformBlocked | None = None

        def in_turn(code: str) -> list[str]:
            return sorted((d for d in wanted if (code, d) not in skip), key=lambda d: (code, d) in last)
        own = in_turn(movie.event_code)
        for idx, date_code in enumerate(own):
            if limited is not None:
                failures.append(self._not_requested(movie.event_code, date_code, limited))
                continue
            if idx:  # be a polite client when sweeping several dates
                self._sleep(1.0)
            try:
                payload = self._answer(movie.event_code, date_code, region, movie.source_url)
            except (PlatformRateLimited, PlatformBlocked) as exc:
                if not named or getattr(exc, "refused", False):
                    raise            # held by the gate, or nothing answered yet: the read is the 429 or refusal
                limited = exc
                errors.append(exc)
                failures.append(self._failure(movie.event_code, date_code, exc))
                continue
            except PlatformError as exc:
                errors.append(exc)
                failures.append(self._failure(movie.event_code, date_code, exc))
                continue

            if not named:
                named = True
                resolved = replace(
                    self._movie_ref(
                        payload,
                        {"event_code": movie.event_code, "region_slug": movie.region_slug, "date_code": date_code},
                        region,
                        source_url=movie.source_url,
                        fallback_title=movie.title,
                    ),
                    variants=movie.variants,
                )
            snap = self._snapshot(payload, resolved)
            unsettled += self._unsettled(movie.event_code, date_code, snap)
            shut += self._shut(movie.event_code, date_code, snap)
            for v in snap.venues:
                venues.setdefault(v.code, v)
            showtimes.extend(snap.showtimes)
            bookable.extend(snap.bookable_dates)
            closed.extend(snap.closed_dates)

        go_on = self.tick is not None and bool(movie.variant_codes) and limited is None and not any(
            isinstance(e, PlatformNotFound) for e in errors)
        if errors and not showtimes and len(errors) == len(own) and not go_on:
            # Every date failed — we learned nothing. Say so, as what it was:
            # a refusal stays a refusal (``PlatformBlocked``).
            raise errors[0]

        # The premium-format siblings (3D, 4DX, IMAX, EPIQ…) are separate
        # events whose venues are *not* in the base event's answer — see
        # `_primary_children`. Sweep them too, so the snapshot is the whole
        # film. Best-effort per sibling: a refused 4DX event must not lose the
        # 2D answer we already have, and the checker treats what is returned
        # as the truth for the venues it contains.
        silent = int(bool(errors) and len(errors) == len(own))        # events in a row that did not answer
        for code in resolved.variant_codes:
            before = len(failures)
            sibling = replace(resolved, event_code=code, variants=(),
                              source_url=self._sibling_url(resolved, code))
            fallback = dict(resolved.variants).get(code, "")
            for date_code in in_turn(code):
                if limited is not None:
                    failures.append(self._not_requested(code, date_code, limited, label=fallback))
                    continue
                if self.tick is not None and silent >= 2:
                    # Nobody answers: the rest is asked at another check.
                    failures.append(ReadFailure(event_code=code, date_code=date_code or "", label=fallback,
                                                message="not asked: BookMyShow did not answer for two versions in a row"))
                    continue
                self._sleep(1.0)
                try:
                    payload = self._answer(code, date_code, region, sibling.source_url)
                    snap = self._snapshot(payload, sibling, default_format=fallback)
                except (PlatformRateLimited, PlatformBlocked) as exc:
                    if getattr(exc, "refused", False):
                        raise        # the gate holds the rest: the read is not complete
                    limited = exc
                    failures.append(self._failure(code, date_code, exc, label=fallback))
                    continue
                except PlatformNotFound:
                    # An answer of a kind: an event BookMyShow does not have
                    # holds no shows. Once may be a slip (``reads.learn``).
                    print(f"[bookmyshow] sibling event {code} was not found (HTTP 404)", flush=True)
                    missing.append(code)
                    continue
                except PlatformError as exc:
                    failures.append(self._failure(code, date_code, exc, label=fallback))
                    continue
                unsettled += self._unsettled(code, date_code, snap, label=fallback)
                shut += self._shut(code, date_code, snap)
                for v in snap.venues:
                    venues.setdefault(v.code, v)
                showtimes.extend(snap.showtimes)
                bookable.extend(snap.bookable_dates)
                closed.extend(snap.closed_dates)
            silent = silent + 1 if len(failures) > before else 0

        if errors and not any((showtimes, venues, bookable, closed, shut, missing)):
            raise errors[0]              # nobody answered

        for failure in failures:
            print(f"[bookmyshow] partial read: {failure.where}"
                  f"{f' ({failure.label})' if failure.label else ''} did not answer — "
                  f"{'refused' if failure.blocked else failure.message[:120]}", flush=True)

        return Snapshot(
            movie=resolved,
            venues=self._merge_venue_formats(list(venues.values()), showtimes),
            showtimes=showtimes,
            bookable_dates=dedupe(bookable),
            closed_dates=[d for d in dedupe(closed) if d not in set(bookable)],
            fetched_at=now_ist(),
            failures=failures,
            missing=dedupe(missing),
            unsettled=unsettled,
            not_on_sale=shut,
        )

    @staticmethod
    def _shut(event_code: str, date_code: str, snap: Snapshot) -> list[tuple[str, str]]:
        from monitor.refresh import NOT_ON_SALE, verdict

        return [(event_code, date_code)] if date_code and verdict(snap, date_code) == NOT_ON_SALE else []

    @staticmethod
    def _unsettled(event_code: str, date_code: str, snap: Snapshot, *, label: str = "") -> list[ReadFailure]:
        """The request as one that did not answer, when it says nothing about
        the date asked. (The catalogue decides that for itself.)"""
        from monitor.refresh import NOTHING, OTHER_DAY, verdict

        said = verdict(snap, date_code) if date_code else NOTHING if not (
            snap.showtimes or snap.venues or snap.bookable_dates or snap.closed_dates) else ""
        why = {OTHER_DAY: "answered with another day's shows", NOTHING: "answered with neither shows nor dates"}.get(said)
        return [ReadFailure(event_code=event_code, date_code=date_code, message=why, label=label)] if why else []

    @staticmethod
    def _failure(event_code: str, date_code: str, exc: PlatformError, *, label: str = "") -> ReadFailure:
        return ReadFailure(event_code=event_code, date_code=date_code or "", message=str(exc),
                           blocked=isinstance(exc, PlatformBlocked), label=label)

    @staticmethod
    def _not_requested(event_code: str, date_code: str, after: PlatformError, *, label: str = "") -> ReadFailure:
        """A request of the read left unsent after an earlier HTTP 429 or refusal."""
        refused = isinstance(after, PlatformBlocked)
        return ReadFailure(event_code=event_code, date_code=date_code or "", label=label, blocked=refused,
                           message=REFUSED_TEXT if refused else NOT_REQUESTED_TEXT)

    def read_day(self, movie: MovieRef, date_code: str) -> "DayRead":
        """One film's listing on one date — its base event and every premium
        sibling — with each event's failure kept, not swallowed.

        The Showtime Explorer's read. It is :meth:`fetch` for a single date
        with two differences, both about honesty: a sibling that fails is
        reported in ``errors`` (``fetch`` only needs the shows it got), and
        shows BookMyShow answered for a *different* date — it falls back to
        its default date when the one asked for is not open — are dated as
        it dated them, so the caller can tell them apart. Monitoring never
        calls this; ``fetch`` is unchanged.

        Raises :class:`PlatformError` (or ``PlatformBlocked``) only when the
        base event itself could not be read: then nothing is known.
        """
        region = region_for(movie.region_slug)
        events = [(movie.event_code, "", movie)] + [
            (code, dict(movie.variants).get(code, ""),
             replace(movie, event_code=code, variants=(), source_url=self._sibling_url(movie, code)))
            for code in movie.variant_codes
        ]
        showtimes: list[Showtime] = []
        venues: dict[str, Venue] = {}
        errors: list[tuple[str, str]] = []
        stopped = ""
        for index, (code, label, ref) in enumerate(events):
            if stopped:
                errors.append((code, stopped))
                continue
            if index:
                self._sleep(1.0)  # the same politeness gap fetch() keeps between events
            try:
                payload = self._get(code, date_code, region, ref.source_url)
            except PlatformRateLimited as exc:
                if index == 0 or exc.refused:
                    raise        # nothing known, or the gate holds the rest
                stopped = NOT_REQUESTED_TEXT   # no further event is requested after a 429
                errors.append((code, str(exc)))
                continue
            except PlatformBlocked:
                if index == 0:
                    raise
                stopped = REFUSED_TEXT         # nor after a refusal
                errors.append((code, "BookMyShow refused this request."))
                continue
            except PlatformError as exc:
                if index == 0:
                    raise
                errors.append((code, str(exc)))
                continue
            data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
            answered = self._answered_date(data)
            snap = self._snapshot(payload, ref, default_format=label)
            for v in snap.venues:
                venues.setdefault(v.code, v)
            for show in snap.showtimes:
                # An undated show belongs to whichever date the response says it answered.
                if not show.date_code and answered:
                    show = replace(show, date_code=answered)
                showtimes.append(show)
        return DayRead(movie=movie, date_code=date_code, venues=list(venues.values()),
                       showtimes=showtimes, errors=errors, events=len(events), fetched_at=now_ist())

    def _answered_date(self, data: dict[str, Any]) -> str:
        """The date the response is for: the date strip's selected entry."""
        for widget in _dicts(data.get("topStickyWidgets")):
            if widget.get("type") != "horizontal-block-list":
                continue
            for item in _dicts(widget.get("data")):
                code = _text(item.get("id"))
                if DATE_CODE_RE.match(code) and _text(item.get("styleId")) == "date-selected":
                    return code
        return ""

    def _sibling_url(self, movie: MovieRef, code: str) -> str:
        """The sibling's own booking page: the base page with its code swapped.

        BookMyShow's buytickets URLs end in the event code, and the form
        without a title slug is one it documents as accepted (`_listing_url`),
        so nothing here is guessed.
        """
        base = re.sub(r"/\d{8}$", "", (movie.source_url or "").strip().rstrip("/"))
        if base.upper().endswith("/" + movie.event_code.upper()):
            return base[: -len(movie.event_code)] + code
        return self._listing_url(movie.region_slug, code)

    def booking_url(self, movie: MovieRef, date_code: str = "") -> str:
        """Derived from the page the user gave us — never guessed.

        BookMyShow's own URLs take an optional trailing ``/YYYYMMDD``; that is
        the only thing we append.
        """
        base = (movie.source_url or "").strip().rstrip("/")
        if not base:
            base = f"{SITE}/movies/{movie.region_slug}/buytickets/{movie.event_code}"
        else:
            # strip a date already present so we don't end up with two
            base = re.sub(r"/\d{8}$", "", base)
        return f"{base}/{date_code}" if DATE_CODE_RE.match(date_code or "") else base

    def venue_booking_url(self, movie: MovieRef, venue_code: str, date_code: str = "") -> str:
        """The booking page for one theatre, on one date.

        Verified on a runner (bms-diagnose, 2026-09-15): BookMyShow answers
        ``/buytickets/<movie-slug>-<city>/cinema-<region>-<VENUE>-MT/<date>``
        with a redirect to its canonical theatre page
        (``/cinemas/hyde/amb-cinemas-gachibowli/buytickets/AMBH/20260925``,
        titled "AMB Cinemas: Gachibowli | Movie Showtimes & Ticket Booking"),
        while a bogus venue code lands on the generic cinemas index. The
        movie slug is the one from the listing's own URL — nothing here is
        invented, and without a venue code or slug the movie page is used.
        """
        code = (venue_code or "").strip().upper()
        match = re.search(r"/movies/[^/]+/([^/]+)/buytickets/", movie.source_url or "")
        slug = match.group(1) if match else ""
        if not code or not slug or not movie.region_slug:
            return self.booking_url(movie, date_code)
        url = f"{SITE}/buytickets/{slug}-{movie.region_slug}/cinema-{movie.region_slug[:4]}-{code}-MT"
        return f"{url}/{date_code}" if DATE_CODE_RE.match(date_code or "") else url

    # ── Parsing ──────────────────────────────────────────────────────────
    def _movie_ref(self, payload: dict[str, Any], parsed: dict[str, str],
                   region: tuple[str, str, str, str, str], *, source_url: str,
                   fallback_title: str = "") -> MovieRef:
        title, language, poster = self._movie_meta(payload)
        region_code, region_slug, *_ = region
        return MovieRef(
            platform=self.slug,
            event_code=parsed["event_code"],
            title=title or fallback_title or parsed["event_code"],
            region_code=region_code,
            region_slug=region_slug,
            city=region_slug.replace("-", " ").title(),
            language=language,
            poster_url=poster,
            source_url=source_url,
        )

    def _movie_meta(self, payload: dict[str, Any]) -> tuple[str, str, str]:
        """Best-effort title / language / poster.

        These live in presentational widgets that shift around between BMS
        releases, so each lookup is independent and an empty string is an
        acceptable outcome. We never fabricate a title: if nothing is found the
        caller falls back to the event code.
        """
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        title, language, poster = "", "", ""

        for widget in _dicts(data.get("bottomSheetData", {}).get("format-selector", {}).get("widgets", [])
                             if isinstance(data.get("bottomSheetData"), dict) else []):
            for item in _dicts(widget.get("data")):
                if item.get("styleId") == "bottomsheet-subtitle" and not title:
                    title = _text(item.get("text"))

        for widget in _dicts(data.get("topStickyWidgets")):
            if widget.get("type") != "horizontal-text-list":
                continue
            for item in _dicts(widget.get("data")):
                left = item.get("leftText")
                rows = left.get("data") if isinstance(left, dict) else None
                for row in _dicts(rows):
                    for comp in _dicts(row.get("components")):
                        text = _text(comp.get("text"))
                        if not text:
                            continue
                        if "•" in text and not language:
                            language = text
                        elif not title and "•" not in text:
                            title = text

        header = data.get("header")
        if not title and isinstance(header, dict):
            header_title = header.get("title")
            if isinstance(header_title, dict):
                title = _text(header_title.get("text"))

        meta = payload.get("metadata")
        analytics = meta.get("analytics") if isinstance(meta, dict) else None
        if isinstance(analytics, dict):
            title = title or _text(analytics.get("title"))
            language = language or " · ".join(
                x for x in (_text(analytics.get("language")), _text(analytics.get("format"))) if x
            )

        for key in ("eventTitle", "title", "movieName", "name"):
            if not title:
                title = _text(data.get(key))
        for key in ("posterUrl", "imageUrl", "eventImageUrl"):
            if not poster:
                poster = _text(data.get(key))

        return title, language, poster

    def _snapshot(self, payload: dict[str, Any], movie: MovieRef, *,
                  default_format: str = "") -> Snapshot:
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        bookable, closed = self._parse_dates(data)
        venues, showtimes = self._parse_shows(data, movie, default_format=default_format)
        return Snapshot(
            movie=movie,
            venues=self._merge_venue_formats(venues, showtimes),
            showtimes=showtimes,
            bookable_dates=bookable,
            closed_dates=closed,
            fetched_at=now_ist(),
        )

    def _parse_dates(self, data: dict[str, Any]) -> tuple[list[str], list[str]]:
        bookable: list[str] = []
        closed: list[str] = []
        for widget in _dicts(data.get("topStickyWidgets")):
            if widget.get("type") != "horizontal-block-list":
                continue
            for item in _dicts(widget.get("data")):
                code = _text(item.get("id"))
                if not DATE_CODE_RE.match(code):
                    continue
                status = DATE_STYLE.get(_text(item.get("styleId")), "UNKNOWN")
                (closed if status == "NOT_OPEN" else bookable).append(code)
        return dedupe(bookable), dedupe(closed)

    def _parse_shows(self, data: dict[str, Any], movie: MovieRef, *,
                     default_format: str = "") -> tuple[list[Venue], list[Showtime]]:
        venues: dict[str, Venue] = {}
        showtimes: list[Showtime] = []

        for widget in _dicts(data.get("showtimeWidgets")):
            if widget.get("type") != "groupList":
                continue
            for group in _dicts(widget.get("data")):
                if group.get("type") != "venueGroup":
                    continue
                for card in _dicts(group.get("data")):
                    if card.get("type") != "venue-card":
                        continue
                    addl = card.get("additionalData")
                    addl = addl if isinstance(addl, dict) else {}
                    code = _text(addl.get("venueCode")) or _text(card.get("id"))
                    name = _text(addl.get("venueName")) or _text(card.get("title"))
                    if not code and not name:
                        continue
                    code = code or name
                    # Live payloads carry no area field; the locality is the
                    # tail of the venue name ("AMB Cinemas: Gachibowli").
                    short_name, area = split_venue_name(name or code)
                    area = (
                        _text(addl.get("venueSubRegion"))
                        or _text(addl.get("subRegionName"))
                        or area
                    )
                    venues.setdefault(code, Venue(code=code, name=short_name, area=area))
                    showtimes.extend(self._parse_showtimes(card, code, short_name, movie,
                                                           default_format=default_format))

        return list(venues.values()), showtimes

    def _parse_showtimes(self, card: dict[str, Any], venue_code: str, venue_name: str,
                         movie: MovieRef, *, default_format: str = "") -> list[Showtime]:
        """``default_format`` is the sibling event's own format label ("4DX
        3D", "Ms - Infinity Vision") — real BookMyShow data for that event,
        never a guess. It names the show when the card carries no screen
        attribute, and is kept as ``event_format`` when it does: a premium
        event's shows carry the *screen's* attribute (AMB's Infinity Vision
        shows say "BARCO FLAGSHIP LASER DOLBY ATMOS"), so preferring one over
        the other loses the format the show is sold in."""
        # the sibling's label may have been stored before canonicalisation
        event_fmt = clean_format(default_format)
        out: list[Showtime] = []
        for show in _shows_of(card, movie.event_code):
            sa = show.get("additionalData")
            sa = sa if isinstance(sa, dict) else {}
            if "categories" not in sa and (sheet := _sheet_categories(show)):
                sa = {**sa, "categories": sheet}

            date_code = _text(sa.get("showDateCode")) or _text(sa.get("dateCode"))
            if not DATE_CODE_RE.match(date_code):
                cutoff = _text(sa.get("cutOffDateTime"))
                date_code = cutoff[:8] if DATE_CODE_RE.match(cutoff[:8]) else ""

            raw_fmt = (_text(show.get("screenAttr")) or _text(sa.get("attributes"))
                       or _text(sa.get("screenAttr")))
            fmt = clean_format(raw_fmt) or event_fmt

            out.append(
                _numbered(Showtime(
                    venue_code=venue_code,
                    venue_name=venue_name,
                    session_id=_text(sa.get("sessionId")),
                    date_code=date_code,
                    time_label=_text(show.get("title")) or _text(sa.get("showTime")),
                    time_code=_text(sa.get("showTimeCode")),
                    format_label=fmt,
                    availability=self._availability(sa),
                    booking_url=published_show_url(show) or self.booking_url(movie, date_code),
                    categories=parse_seat_categories(sa),
                    format_raw=raw_fmt,
                    event_format=event_fmt,
                ))
            )
        return out

    def _availability(self, show_data: dict[str, Any]) -> Availability:
        """A show is AVAILABLE when *any* seat category can still be bought.

        No categories at all means the listing exists but isn't on sale yet —
        that's NOT_BOOKABLE, which is distinct from SOLD_OUT.
        """
        categories = list(_dicts(show_data.get("categories")))
        if not categories:
            # Some payloads report only the showtime-level status.
            overall = AVAIL_STATUS.get(str(show_data.get("availStatus", "")).strip())
            return overall or Availability.NOT_BOOKABLE

        states = [AVAIL_STATUS.get(str(c.get("availStatus", "")).strip()) for c in categories]
        if any(s is Availability.AVAILABLE for s in states):
            return Availability.AVAILABLE
        # SOLD_OUT is a claim about *every* category, so every one of them
        # has to say so. A category whose status is missing or is a code we
        # do not know is "we can't tell" — and one of those is enough to keep
        # the show from being called sold out.
        if all(s is Availability.SOLD_OUT for s in states):
            return Availability.SOLD_OUT
        return Availability.NOT_BOOKABLE

    def _merge_venue_formats(self, venues: list[Venue], showtimes: list[Showtime]) -> list[Venue]:
        """Attach the formats each venue actually runs, discovered from shows.

        This is why the format list in the UI is never hard-coded: it is
        whatever this movie is screening at that theatre today.
        """
        by_code: dict[str, list[str]] = {}
        cats: dict[str, list[SeatCategory]] = {}
        per_screen: dict[str, dict[str, list[SeatCategory]]] = {}
        for s in showtimes:
            by_code.setdefault(s.venue_code, []).extend(s.format_labels)
            # one entry per platform identity — two "GOLD"s stay two — with
            # the price range across shows (``merge_categories``)
            cats.setdefault(s.venue_code, []).extend(s.categories)
            # and per screen and dimension: one theatre's auditoriums can
            # reuse an area number for different seats, at different prices
            for key in s.screen_keys:
                per_screen.setdefault(s.venue_code, {}).setdefault(key, []).extend(s.categories)
        return [
            Venue(code=v.code, name=v.name, area=v.area, formats=tuple(sorted(dedupe(by_code.get(v.code, [])))),
                  categories=merge_categories(cats.get(v.code, [])),
                  screen_categories=tuple((k, merge_categories(c))
                                          for k, c in sorted(per_screen.get(v.code, {}).items())))
            for v in sorted(venues, key=lambda v: v.name.lower())
        ]


__all__ = [
    "AVAIL_STATUS",
    "BookMyShowProvider",
    "DayRead",
    "DEFAULT_CITY",
    "REGIONS",
    "INFINITY_VISION",
    "clean_format",
    "is_bookmyshow_url",
    "parse_listing_url",
    "parse_seat_categories",
    "published_show_url",
    "region_for",
]
