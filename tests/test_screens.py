"""The auditoriums' names and equipment (``config/screen_registry.json``)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from config import screens
from config.theatre_capabilities import PREMIUM_SCREENS
from monitor import engine

ROOT = Path(__file__).resolve().parent.parent
CASES = json.loads((ROOT / "tests" / "fixtures" / "engine" / "rooms.json").read_text(encoding="utf-8"))["rooms"]


@pytest.mark.parametrize("venue, screen, labels, dimension, want", CASES)
def test_the_website_names_the_rooms_as_the_engine_does(venue, screen, labels, dimension, want):
    room = screens.room_of(venue, screen, labels, dimension)
    assert {k: getattr(room, k) for k in want} == want


def test_every_entry_is_of_a_supported_cinema_and_says_where_it_is_from():
    assert set(screens.venues()) == set(engine.builtin_venues())
    for venue in screens.venues().values():
        assert venue["source"].startswith("https://www.hyderabadtheatres.com/")
        assert re.fullmatch(r"20\d\d-\d\d-\d\d", venue["checked"])
        assert all(u.startswith("https://") for u in venue["also"])
        for number, room in venue["screens"].items():
            assert number == str(int(number)) and set(room) <= {"name", "aliases", "large_format", "equipment", "supports"} and room


def test_the_registry_and_the_formats_that_can_be_watched_name_the_same_screens():
    for venue in screens.venues():
        named = {r["name"].casefold() for r in screens.rooms(venue).values() if r.get("name")}
        assert {f.casefold() for f in PREMIUM_SCREENS[venue][1]} <= named


def test_every_screen_of_the_three_cinemas_is_known():
    assert {v: list(screens.rooms(v)) for v in screens.venues()} == {"PRHN": list("123456"), "ALUC": list("1234"), "AMBH": list("12345678")}
    assert screens.room_of("PRHN", "SCREEN 3", ["2D"], "2D").gear == ("Barco 4K Laser", "Dolby Atmos"), "able to show 3D says nothing of a 2D show"
    assert "Triple Beam 3D" in screens.room_of("PRHN", "SCREEN 3", ["3D"], "3D").gear
    assert screens.room_of("AMBH", "SCREEN 7", ["2D", "BARCO FLAGSHIP DOLBY ATMOS"], "2D").line == "Screen 7 · 2D"


def test_the_format_picker_names_the_screen_too():
    from ui.flow import format_option

    assert format_option("PRHN", "PCX", "Dune") == "PCX · Screen 6" and format_option("PRHN", "2D", "Dune") == "2D"
    assert format_option("ALUC", "Dolby Cinema", "Avengers: Doomsday") == "Dolby Cinema (Infinity Vision Certified) · Screen 1"


def test_a_cinema_added_later_needs_no_entry():
    room = screens.room_of("ZZZZ", "SCREEN 8", ["2D"], "2D")
    assert (room.line, room.name, room.gear) == ("Screen 8 · 2D", "", ())
