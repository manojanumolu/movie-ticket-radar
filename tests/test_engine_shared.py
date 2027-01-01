"""The Apps Script engine and the website's models answer the same cases alike
(``tests/fixtures/engine/matching.json``; ``engine/test/shared.test.js`` runs
them in JavaScript), and the committed engine is the one ``engine/src`` makes."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from monitor.models import (Availability, Monitor, MovieRef, SeatCategory, Showtime, TheatreTarget,
                            category_matches, screen_key)

ROOT = Path(__file__).resolve().parent.parent
CASES = json.loads((ROOT / "tests" / "fixtures" / "engine" / "matching.json").read_text(encoding="utf-8"))


def show(labels=("2D",), time_code="1915", time_label="", venue="ALUC", categories=()) -> Showtime:
    first, *more = [*labels, ""]
    return Showtime(venue_code=venue, venue_name="", session_id="1", date_code="20270102", time_label=time_label,
                    time_code=time_code, format_label=first, event_format=more[0], availability=Availability.AVAILABLE,
                    categories=tuple(categories))


@pytest.mark.parametrize("venue, fmt, labels, want", CASES["format"])
def test_formats(venue, fmt, labels, want):
    assert TheatreTarget(venue, "", fmt=fmt).matches_show(show(labels)) is want


@pytest.mark.parametrize("label, want", CASES["screen_key"])
def test_screen_keys(label, want):
    assert screen_key(label) == want


@pytest.mark.parametrize("chosen, code, want", CASES["show_time"])
def test_show_times(chosen, code, want):
    hour = int(code[:2])
    label = f"{hour % 12 or 12:02d}:{code[2:]} {'AM' if hour < 12 else 'PM'}"
    monitor = Monitor(movie=MovieRef("bookmyshow", "ET1", "F", "HYD", "hyderabad"), targets=[], show_time=chosen)
    assert monitor.matches_show_time(show(time_code=code, time_label=label)) is want


@pytest.mark.parametrize("entry, area, name, want", CASES["category"])
def test_categories(entry, area, name, want):
    category = SeatCategory(code="1", name=name, availability=Availability.AVAILABLE, area_code=area)
    listed = show(("Dolby Cinema 3D",), categories=[category])
    assert category_matches(entry, category, listed) is want


def test_the_committed_engine_is_the_one_its_sources_make():
    from tools import build_engine

    for name, body in build_engine.build().items():
        assert (build_engine.DIST / name).read_text(encoding="utf-8") == body, "run python tools/build_engine.py"


def test_the_engine_holds_no_secret_no_personal_address_and_no_film():
    code = (ROOT / "engine" / "deploy" / "Code.js").read_text(encoding="utf-8")
    assert not re.search(r"BEGIN [A-Z ]*PRIVATE KEY|AIza[0-9A-Za-z_-]{20}|[\w.]+@gmail\.com", code)
    for word in ("Avengers", "Dune", "Dada", "20261217", "8202"):
        assert word not in code
    # One address for showtimes, and it is the only cinema one.
    assert set(re.findall(r"https://[a-z.]*bookmyshow\.com[/\w]*", code)) == {
        "https://cinemas.bookmyshow.com/api/getShowtimesByVenue", "https://in.bookmyshow.com"}
    assert "district" not in code.lower()


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed; CI runs these in a job of its own")
def test_the_engine_parses():
    subprocess.run(["node", "--check", str(ROOT / "engine" / "deploy" / "Code.js")], check=True)
