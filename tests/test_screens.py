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
        for number, room in venue["screens"].items():
            assert number == str(int(number)) and set(room) <= {"name", "aliases", "large_format", "equipment", "supports"} and room


def test_the_registry_and_the_formats_that_can_be_watched_name_the_same_screens():
    for venue in screens.venues():
        named = {r["name"].casefold() for r in screens.rooms(venue).values() if r.get("name")}
        assert {f.casefold() for f in PREMIUM_SCREENS[venue][1]} <= named


def test_a_cinema_added_later_needs_no_entry():
    room = screens.room_of("ZZZZ", "SCREEN 8", ["2D"], "2D")
    assert (room.line, room.name, room.gear) == ("Screen 8 · 2D", "", ())
