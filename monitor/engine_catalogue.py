"""What the Apps Script engine read at its theatres, laid over the catalogue
(``engine/src/42_catalogue.js`` writes it, four times a day).

It is not a catalogue of the city. A theatre's own answer names the films,
languages, formats, screens, dates and seat categories there; it has no
poster, no release date and no film that is not on sale yet. So:

* a film the catalogue knows keeps everything it has, and gets newer dates and
  formats at those theatres;
* a film it does not know is added with what there is, marked ``partial``;
* nothing is ever taken away from another theatre, and at a supported theatre
  only a day that was read replaces what was known of that day.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from typing import Any, Iterable

from config.locations import get_location
from monitor.models import dedupe, normalise_format, screen_key
from platforms.bookmyshow import clean_format, split_venue_name

_EVENT = re.compile(r"^ET\d{1,12}$")
_DATE = re.compile(r"^20\d{6}$")
_VENUE = re.compile(r"^[A-Z0-9]{3,6}$")
_IN_BRACKETS = re.compile(r"\(([^()]+)\)\s*$")
_PLAIN = {"2d", "3d"}


def days(raw: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The readable days among the stored documents, oldest date first."""
    out = [d for d in (raw or {}).values() if isinstance(d, dict) and d.get("kind") == "day" and _VENUE.match(str(d.get("venue") or ""))
           and _DATE.match(str(d.get("date") or "")) and isinstance(d.get("films"), list)]
    return sorted(out, key=lambda d: (d["date"], d["venue"]))


def fingerprint(found: Iterable[dict[str, Any]]) -> str:
    text = json.dumps([[d["venue"], d["date"], d["films"]] for d in found], sort_keys=True, default=str)
    return hashlib.blake2b(text.encode(), digest_size=8).hexdigest()


def language(film: dict[str, Any]) -> str:
    """Said by the answer, or in brackets after the title: "Film (Telugu)"."""
    if said := str(film.get("language") or "").strip():
        return said.title()
    name = _IN_BRACKETS.search(str(film.get("name") or ""))
    word = name.group(1).split("-")[-1].split(",")[0].strip() if name else ""
    return word.title() if word.isalpha() and normalise_format(word) not in _PLAIN else ""


def _formats(film: dict[str, Any]) -> list[str]:
    return dedupe(clean_format(str(f)) for f in film.get("formats") or [] if isinstance(f, str))


def _same(title: str, other: str) -> bool:
    return bool(title) and normalise_format(title) == normalise_format(other)


def _find(entries: list[dict[str, Any]], film: dict[str, Any], spoken: str) -> dict[str, Any] | None:
    code, title = str(film.get("code") or ""), str(film.get("title") or "")
    for entry in entries:
        movie = entry["movie"]
        if code and code in {movie.get("event_code"), *(v[0] for v in movie.get("variants") or [] if v)}:
            return entry
    return next((e for e in entries if _same(title, e["movie"].get("title", "")) and spoken
                 and spoken.casefold() == str(e["movie"].get("language") or "").casefold()), None)


def _new_entry(film: dict[str, Any], spoken: str, slug: str) -> dict[str, Any] | None:
    code, title = str(film.get("code") or ""), str(film.get("title") or "").strip()
    if not _EVENT.match(code) or not title:
        return None                                    # nothing a monitor could be saved with
    return {"movie": {"platform": "bookmyshow", "event_code": code, "title": title, "region_code": "HYD", "region_slug": slug,
                      "city": get_location(slug).name if get_location(slug) else "Hyderabad", "language": spoken, "poster_url": "",
                      "source_url": f"https://in.bookmyshow.com/movies/{slug}/buytickets/{code}", "variants": []},
            "venues": [], "listings": {}, "bookable_dates": [], "closed_dates": [], "showtime_count": 0, "resolved_at": None,
            "partial": True}


def _venue(entry: dict[str, Any], code: str, names: dict[str, dict[str, str]]) -> dict[str, Any]:
    for venue in entry["venues"]:
        if venue.get("code") == code:
            return venue
    known = names.get(code) or {}
    venue = {"code": code, "name": known.get("name") or code, "area": known.get("area") or "", "formats": [], "categories": [],
             "screen_categories": {}}
    entry["venues"].append(venue)
    return venue


def _add_categories(venue: dict[str, Any], film: dict[str, Any], formats: list[str]) -> None:
    dimension = "3D" if any("3d" in normalise_format(f) for f in formats) else "2D"
    keys = dedupe(f"{k}|{dimension}" for k in map(screen_key, formats) if k)
    for c in film.get("categories") or []:
        if not isinstance(c, dict) or not c.get("name"):
            continue
        price = c.get("price")
        found = {"code": "", "name": str(c["name"]), "availability": "UNKNOWN", "price": f"{price:.2f}" if type(price) in (int, float) else "",
                 "area_code": str(c.get("area") or ""), "has_seat_layout": False}
        for held in (venue["categories"], *(venue["screen_categories"].setdefault(k, []) for k in keys)):
            if not any(h.get("area_code") == found["area_code"] and h.get("name") == found["name"] for h in held):
                held.append(found)


def merged(entries: list[dict[str, Any]], found: list[dict[str, Any]], slug: str) -> list[dict[str, Any]]:
    """``entries`` with the engine's days over them. The given ones are not
    touched. Theatres the engine reads are all in Hyderabad."""
    if not found or slug not in ("", "hyderabad"):
        return entries
    out = [copy.deepcopy(e) for e in entries]
    for entry in out:
        entry.setdefault("venues", [])
        entry["listings"] = entry.get("listings") if isinstance(entry.get("listings"), dict) else {}
    names: dict[str, dict[str, str]] = {}
    for entry in out:
        for venue in entry["venues"]:
            if isinstance(venue, dict) and venue.get("code"):
                names.setdefault(venue["code"], {"name": venue.get("name", ""), "area": venue.get("area", "")})
    from monitor.engine import builtin_venues

    for code, venue in builtin_venues().items():
        name, area = split_venue_name(venue["name"])
        names.setdefault(code, {"name": name, "area": area})
    for day in found:
        code, date = day["venue"], day["date"]
        read_at = str(day.get("read_at") or "")
        for entry in out:
            listed = entry["listings"].get(date)
            if isinstance(listed, dict) and code in listed and read_at > str(entry.get("resolved_at") or ""):
                del listed[code]                       # this theatre's own answer for this day follows
        for film in day["films"]:
            if not isinstance(film, dict):
                continue
            spoken = language(film)
            entry = _find(out, film, spoken)
            if entry is None:
                entry = _new_entry(film, spoken, "hyderabad")
                if entry is None:
                    continue
                out.append(entry)
            formats, movie = _formats(film), entry["movie"]
            event = str(film.get("code") or "")
            if _EVENT.match(event) and event != movie["event_code"] and event not in {v[0] for v in movie.get("variants") or [] if v}:
                movie["variants"] = [*(movie.get("variants") or []), [event, formats[0] if formats else ""]][:12]
            venue = _venue(entry, code, names)
            venue["formats"] = dedupe([*(venue.get("formats") or []), *formats])
            venue["categories"] = list(venue.get("categories") or [])
            venue["screen_categories"] = dict(venue.get("screen_categories") or {})
            _add_categories(venue, film, formats)
            here = entry["listings"].setdefault(date, {})
            here[code] = dedupe([*(here.get(code) or []), *formats])
            entry["bookable_dates"] = sorted({*(entry.get("bookable_dates") or []), date})
            if entry.get("partial"):
                entry["showtime_count"] = int(entry.get("showtime_count") or 0) + len(film.get("times") or [])
    return out


__all__ = ["days", "fingerprint", "language", "merged"]
