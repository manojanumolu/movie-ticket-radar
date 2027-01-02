"""The supported cinemas' shows as the engine last read them, as the
Explorer's own rows: so every filter of the page applies to them as it does to
any other show (``explorer.query.apply``).

An answer that was read hours ago says which shows are listed, on which
screen, how they are shown and what a seat costs. It does not say whether one
can still be booked, so nothing here is ever "sold out" or "available"."""

from __future__ import annotations

from typing import Any, Iterable

from config import screens
from explorer.classify import classify
from explorer.prices import SeatPrice, parse_amount
from explorer.query import ExplorerShow, parse_minutes
from monitor import engine_catalogue
from platforms.bookmyshow import split_venue_name

_PAGE = "https://in.bookmyshow.com/cinemas/hyderabad/{slug}/buytickets/{venue}/{date}"


def _listed(film: dict[str, Any]) -> list[tuple[str, str, str, tuple[str, ...], tuple[str, ...]]]:
    """(time, screen, dimension, labels, screens it may be on). An engine
    before 3.2 keeps a film's times and its screens apart: with one screen that
    is the same; with several, which time is on which is not known, and said."""
    pairs = [s for s in film.get("shows") or [] if isinstance(s, dict) and s.get("time")]
    if pairs:
        return [(str(s["time"]), str(s.get("screen") or ""), str(s.get("dimension") or ""), tuple(str(x) for x in s.get("labels") or []), ()) for s in pairs]
    names = [str(s) for s in film.get("screens") or [] if s]
    labels = tuple(str(f) for f in film.get("formats") or [])
    ways = [x for x in labels if "2d" in x.lower() or "3d" in x.lower()]
    shown = ways[0] if len(ways) == 1 else ""
    one = names[0] if len(names) == 1 else ""
    return [(str(t), one, shown, tuple(x for x in labels if x != shown), () if one else tuple(names)) for t in film.get("times") or []]


def shows(days: Iterable[dict[str, Any]], venues: dict[str, dict[str, Any]], date: str, ids: dict[str, tuple[str, str]], *,
          areas: dict[str, tuple[str, str]] | None = None, codes: set[str] | None = None, venue: str = "") -> list[ExplorerShow]:
    """``ids``: event code -> (the catalogue row's id, its poster). ``codes``:
    only these films. ``venue``: only this theatre."""
    out: list[ExplorerShow] = []
    for day in days:
        if day["date"] != date or (venue and day["venue"] != venue):
            continue
        code, known = day["venue"], venues.get(day["venue"]) or {}
        name, area = (areas or {}).get(code) or split_venue_name(str(known.get("name") or code))
        facts = classify(name, area)
        link = _PAGE.format(slug=known["slug"], venue=code, date=date) if known.get("slug") else ""
        for film in day["films"]:
            event = str(film.get("code") or "") if isinstance(film, dict) else ""
            if not event or (codes is not None and event not in codes):
                continue
            movie_id, poster = ids.get(event, (f"bookmyshow:{event}", ""))
            for time, screen, dimension, labels, maybe in _listed(film):
                room = screens.room_of(code, screen, labels, dimension)
                seats = tuple(SeatPrice(name=str(c["name"]), amount=parse_amount(c.get("price"))) for c in film.get("categories") or []
                              if isinstance(c, dict) and c.get("name") and (not screen or c.get("screen") == screen))
                names = ([dimension] if dimension else []) + list(dict.fromkeys(x for x in (*labels, room.name) if x))
                out.append(ExplorerShow(
                    movie_id=movie_id, movie_title=str(film.get("title") or ""), language=engine_catalogue.language(film), event_code=event,
                    venue_code=code, venue_name=name, area=area, locality=facts.locality, operator=facts.operator, theatre_type=facts.theatre_type,
                    date_code=date, time_label="", minutes=parse_minutes(time), formats=tuple(names), dimension=dimension,
                    session_id=f"{event}-{time}-{screen}", booking_url=link, poster_url=poster, seats=seats, room=room, screens=maybe))
    return out


__all__ = ["shows"]
