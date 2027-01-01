"""The auditorium a show is in, for the eye only: its number from BookMyShow's
answer, its name and equipment from ``config/screen_registry.json``.

Nothing here decides whether a show matches a monitor, whether tickets are
available or whether an alert is owed. The engine does the same in
``engine/src/17_rooms.js``; both answer ``tests/fixtures/engine/rooms.json``."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

REGISTRY = Path(__file__).resolve().parent / "screen_registry.json"
_NUMBER = re.compile(r"(?:^|[^a-z])(?:screen|audi|auditorium)\s*[-#:.]?\s*0*(\d{1,2})(?!\d)", re.I)
_ALONE = re.compile(r"^\s*0*(\d{1,2})\s*$")
#: BookMyShow's spellings of one format, as in engine/src/11_parse.js.
_INFINITY = re.compile(r"^\s*ms\s*-?\s*inf(?:inity)?\s*-?\s*(?:vision|vsn)\.?\s*(4dx)?\s*(2\s*d|3\s*d)?\s*$", re.I)
_DIMENSION = re.compile(r"\b([23])\s*d\b", re.I)


def canonical_format(raw: str) -> str:
    m = _INFINITY.match(str(raw or ""))
    return str(raw or "").strip() if not m else f"Infinity Vision {'4DX ' if m.group(1) else ''}{(m.group(2) or '2D').replace(' ', '').upper()}"


@dataclass(frozen=True)
class Room:
    number: str = ""
    name: str = ""                    # "PCX", only when checked or said by BookMyShow
    large: bool = False
    gear: tuple[str, ...] = ()        # what the room has, not how a film is shown
    listed: str = ""                  # BookMyShow's own words, where nothing was checked
    shown: str = ""                   # the film's presentation: "2D", "3D", "4DX 3D"
    raw: str = ""                     # the screen as the answer names it

    @property
    def label(self) -> str:
        """"Screen 6", or what the answer calls it, or ""."""
        return f"Screen {self.number}" if self.number else self.raw[:40]

    @property
    def line(self) -> str:
        """"Screen 6 · PCX · 2D"."""
        name = "" if self.name and _words(self.name) in _words(self.label) else self.name
        return " · ".join(x for x in (self.label, name, self.shown) if x)


def venues() -> dict[str, dict[str, Any]]:
    return _load()["venues"]


@lru_cache(maxsize=1)
def _load() -> dict[str, Any]:
    return json.loads(REGISTRY.read_text(encoding="utf-8"))


def rooms(venue: str) -> dict[str, dict[str, Any]]:
    return venues().get(venue, {}).get("screens", {})


def _words(value: str) -> str:
    return f" {re.sub(r'[^a-z0-9]+', ' ', str(value or '').lower()).strip()} "


def _names(room: dict[str, Any]) -> list[str]:
    return [room["name"], *room.get("aliases", ())] if room.get("name") else []


def screen_number(label: str) -> str:
    """"SCREEN 6", "Audi 06", "Screen 6 PCX" or "6" -> "6"."""
    m = _NUMBER.search(str(label or "")) or _ALONE.match(str(label or ""))
    return m.group(1) if m else ""


def presentation(dimension: str, names: Iterable[str] = ()) -> str:
    """"DOLBY CINEMA 3D" -> "3D" in a room of that name; "4DX 3D" stays."""
    text = f" {' '.join(canonical_format(dimension).split())} "
    for name in sorted(names, key=len, reverse=True):
        at = text.lower().find(f" {name.lower()} ")
        if at >= 0:
            text = text[:at] + " " + text[at + len(name) + 1:]
    return _DIMENSION.sub(lambda m: f"{m.group(1)}D", " ".join(text.split()))


def room_of(venue: str, screen: str, labels: Iterable[str] = (), dimension: str = "") -> Room:
    known, number, labels = rooms(venue), screen_number(screen), [str(x).strip() for x in labels or () if str(x or "").strip()]
    own = known.get(number)
    said = [_words(x) for x in (screen, *labels, dimension) if str(x or "").strip()]
    named = [r for r in known.values() if any(_words(n) in s for n in _names(r) for s in said)]
    differs = own is not None and named and own not in named
    room = None if differs else own if own is not None else named[0] if len(named) == 1 else None
    gear = list(room.get("equipment", ())) if room and (own is not None or not number) else []
    shown = presentation(dimension, _names(room) if room else ())
    gear += [x for x in (room or {}).get("supports", ()) if shown and _words(shown) in _words(x)]
    plain = {" ".join(str(x or "").lower().split()) for x in (dimension, canonical_format(dimension))}
    rest = [x for x in dict.fromkeys(labels)
            if x.lower() not in plain and re.sub(r"[^a-z0-9]", "", x.lower()) != re.sub(r"[^a-z0-9]", "", canonical_format(dimension).lower())
            and not re.fullmatch(r"[23]\s*d", x, re.I) and _words(x) != _words(screen)
            and not (room and any(_words(n) == _words(x) for n in _names(room)))]
    return Room(number, str((room or {}).get("name") or ""), bool(room and room.get("large_format") and room.get("name")), tuple(gear),
                "" if gear else " · ".join(rest[:3])[:120], shown, str(screen or "").strip())


def number_of(venue: str, name: str) -> str:
    """"6" for Prasads' "PCX": the one screen of that name, or ""."""
    found = [number for number, room in rooms(venue).items() if any(_words(n) == _words(name) for n in _names(room))]
    return found[0] if len(found) == 1 else ""


__all__ = ["REGISTRY", "Room", "number_of", "presentation", "room_of", "rooms", "screen_number", "venues"]
