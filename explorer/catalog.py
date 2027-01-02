"""What the catalogue tells the Explorer before anything is read live.

The catalogue (``data/catalogue.json``, written by the scheduled sync) lists
each film once per language, with the theatres it plays at and — for its
first few dates on sale — which theatres list it on which date. The Explorer
uses that for three things, none of which reads BookMyShow:

* the movie picker, by title — "Ramayana" once, with its languages, so the
  Language filter chooses which language rows are read;
* the theatre picker — every theatre the catalogue has seen in the city;
* for By theatre, which films to read: the ones the catalogue lists at that
  theatre on that date, or — for a date past the catalogue's per-date
  listings — the films whose theatre list includes it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from explorer.classify import TheatreFacts, classify, venue_display
from explorer.source import Wanted
from monitor.catalogue import listings_from_entry, movie_from_entry, venues_from_entry


@dataclass(frozen=True)
class Title:
    key: str                         # casefolded title
    title: str
    languages: tuple[str, ...]
    rows: tuple[Wanted, ...]         # one per language, catalogue order
    theatre_count: int
    rank: int
    #: While the engine reads some cinemas itself: is the film listed at one of
    #: them from today on? None without an engine.
    current: bool | None = None

    @property
    def label(self) -> str:
        parts = [self.title]
        if self.languages:
            parts.append(", ".join(self.languages))
        if self.current is not None:             # how many theatres once had it says nothing about today
            return " · ".join([*parts, "listed now" if self.current else "older list only"])
        parts.append(f"{self.theatre_count} theatre{'s' if self.theatre_count != 1 else ''}"
                     if self.theatre_count else "no theatres yet")
        return " · ".join(parts)


@dataclass(frozen=True)
class Theatre:
    code: str
    name: str
    area: str
    facts: TheatreFacts
    current: bool = False            # one of the cinemas the engine reads

    @property
    def title(self) -> str:
        """Full official name ("PVR: Atrium"), as the By-movie rows show it."""
        return venue_display(self.name, self.area)[0]

    @property
    def where(self) -> str:
        """Locality ("Gachibowli"), as the By-movie rows show it."""
        return venue_display(self.name, self.area)[1]

    @property
    def label(self) -> str:
        """The picker's text: the full name, then the locality unless the
        name already ends with it ("AMB Cinemas: Gachibowli")."""
        title, where = self.title, self.where
        text = title if where.casefold() in title.casefold() else f"{title} · {where}"
        return f"{text} · read now" if self.current else text


def titles(entries: list[dict[str, Any]], *, engine_on: bool = False) -> list[Title]:
    groups: dict[str, dict[str, Any]] = {}
    for rank, entry in enumerate(entries):
        movie = movie_from_entry(entry)
        if movie.platform != "bookmyshow" or not movie.title:
            continue
        key = " ".join(movie.title.casefold().split())
        g = groups.setdefault(key, {"title": movie.title, "rows": [], "venues": set(), "rank": rank, "now": False})
        g["rows"].append(Wanted(movie=movie, movie_id=movie.id, title=g["title"], poster=movie.poster_url,
                                base_format=str(entry.get("dimension") or "")))
        g["venues"].update(v.code for v in venues_from_entry(entry))
        g["now"] = g["now"] or bool(entry.get("engine"))
    out = []
    for key, g in groups.items():
        langs = tuple(dict.fromkeys(w.movie.language for w in g["rows"] if w.movie.language))
        out.append(Title(key=key, title=g["title"], languages=langs, rows=tuple(g["rows"]),
                         theatre_count=len(g["venues"]), rank=g["rank"], current=g["now"] if engine_on else None))
    return sorted(out, key=lambda t: (t.current is False, t.rank))


def theatres(entries: list[dict[str, Any]], supported: frozenset[str] = frozenset()) -> list[Theatre]:
    """Every theatre of the catalogue; those somebody reads now come first."""
    seen: dict[str, Theatre] = {}
    for entry in entries:
        for v in venues_from_entry(entry):
            if v.code and v.code not in seen:
                seen[v.code] = Theatre(code=v.code, name=v.name, area=v.area, facts=classify(v.name, v.area), current=v.code in supported)
    return sorted(seen.values(), key=lambda t: (not t.current, t.name.casefold(), t.area.casefold()))


def films_at(entries: list[dict[str, Any]], venue_code: str, date_code: str) -> list[Wanted]:
    """The catalogue rows worth reading for one theatre on one date.

    Listed first: the films the catalogue's per-date listing places at this
    theatre on this date (or, past the dates it swept, whose theatre list
    includes it). Then, ``listed=False``, the films that have played this
    theatre but were not listed there on this date when the catalogue was last
    synced — BookMyShow adds shows between syncs, and reading these (each read
    is city-wide and cached) is how a newly added show still turns up. A read
    that finds nothing at this theatre simply adds nothing.
    """
    listed: list[Wanted] = []
    maybe: list[Wanted] = []
    for entry in entries:
        movie = movie_from_entry(entry)
        if movie.platform != "bookmyshow":
            continue
        listings = listings_from_entry(entry)
        known_here = (any(v.code == venue_code for v in venues_from_entry(entry))
                      or any(venue_code in venues for venues in listings.values()))
        if not known_here:
            continue
        on_date = venue_code in listings[date_code] if date_code in listings else True
        w = Wanted(movie=movie, movie_id=movie.id, title=movie.title, poster=movie.poster_url,
                   base_format=str(entry.get("dimension") or ""), listed=on_date)
        (listed if on_date else maybe).append(w)
    return listed + maybe


def title_key(title: str) -> str:
    """The identity two catalogue rows share when they are the same film in
    different languages — the same key :func:`titles` groups by."""
    return " ".join((title or "").casefold().split())


@dataclass(frozen=True)
class FilmAt:
    """One film at one theatre, every language row of it together."""

    key: str
    title: str
    languages: tuple[str, ...]
    rows: tuple[Wanted, ...]
    listed: bool                     # the catalogue lists it here on the date

    @property
    def label(self) -> str:
        """The same on every date, so changing the date never drops the pick."""
        return " · ".join([self.title, ", ".join(self.languages)] if self.languages else [self.title])


def films_by_title(films: list[Wanted]) -> list[FilmAt]:
    """``films_at``'s rows gathered into films: one entry per title, with each
    language row kept as its own BookMyShow event. Films listed on the date
    come first, in catalogue order."""
    groups: dict[str, dict[str, Any]] = {}
    for w in films:
        key = title_key(w.title or w.movie.title)
        if not key:
            continue
        g = groups.setdefault(key, {"title": w.title or w.movie.title, "rows": [], "listed": False})
        g["rows"].append(w)
        g["listed"] = g["listed"] or w.listed
    out = [FilmAt(key=k, title=g["title"], rows=tuple(g["rows"]), listed=g["listed"],
                  languages=tuple(dict.fromkeys(w.movie.language for w in g["rows"] if w.movie.language)))
           for k, g in groups.items()]
    return sorted(out, key=lambda f: not f.listed)


__all__ = ["FilmAt", "Theatre", "Title", "films_at", "films_by_title", "theatres", "title_key", "titles"]
