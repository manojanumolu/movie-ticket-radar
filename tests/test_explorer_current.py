"""The Explorer while the engine is on: the supported cinemas' shows first,
through every filter of the page; the older city list folded away and dated.

Seen in production on 2 January 2027: a show at 11:05 PM under a window of
12 to 5 PM, and "28 theatres" from a list of 25 December."""

from __future__ import annotations

from datetime import time as dtime

import pytest

from explorer import current, query as Q
from monitor import engine
from tests.test_app import run, text
from tests.test_engine_catalogue_page import LATER, NEXT, TODAY, days, film, site  # noqa: F401 - a fixture
from tests.test_engine_site import engine_on  # noqa: F401 - used by name
from ui import catalogue_view as cv, explorer as page


def at(time, screen="SCREEN 1", dimension="2D", *labels):
    return {"time": time, "screen": screen, "dimension": dimension, "labels": list(labels)}


def paired(title, code, language, shows, cats=(("0000000001", "GOLD", 295),)):
    f = film(title, code, language, sorted({s["dimension"] for s in shows}), [s["time"] for s in shows], [s["screen"] for s in shows], cats)
    return {**f, "shows": shows}


DUNE = "ET00900010"
PRASADS = paired("Dune Part", DUNE, "English", [at("1015", "SCREEN 2"), at("1420", "SCREEN 6", "2D", "PCX SCREEN"), at("2305", "SCREEN 6", "3D", "PCX SCREEN")])
AMB = paired("Dune Part", DUNE, "English", [at("1645", "SCREEN 7"), at("2130", "SCREEN 1", "2D", "HDR By Barco")])
HINDI = paired("Dune Part", "ET00900011", "Hindi", [at("1300", "SCREEN 3")])
SHOWS = days(("PRHN", NEXT, [PRASADS, HINDI]), ("AMBH", NEXT, [AMB]), ("ALUC", NEXT, [paired("Another", "ET00900012", "Telugu", [at("1500", "SCREEN 1", "DOLBY CINEMA 3D")])]), ("PRHN", TODAY, []))


def opened(site, docs=SHOWS, mode="movie", pick="Dune Part", **state):
    site.engine(docs)
    app = run("Showtime Explorer", sx_mode=mode, sx_date=state.pop("sx_date", NEXT), **{"sx_view": "time", **state})
    box = next(b for b in app.selectbox if any(pick in str(o) for o in b.options))
    box.set_value(next(o for o in box.options if pick in str(o))).run()
    assert not app.exception, [str(e) for e in app.exception]
    return app, text(app)


def times(body: str, *wanted: str) -> list[str]:
    return [w for w in wanted if f"<b>{w}</b>" in body]


ALL = ("10:15", "1:00", "2:20", "4:45", "9:30", "11:05")


def test_a_late_show_is_not_listed_under_an_afternoon_window(site):
    app, body = opened(site, sx_from_keep=dtime(12, 0), sx_to_keep=dtime(17, 0))
    assert times(body, *ALL) == ["1:00", "2:20", "4:45"]


@pytest.mark.parametrize("preset, want", [("morning", ["10:15"]), ("afternoon", ["1:00", "2:20", "4:45"]), ("evening", []), ("night", ["9:30", "11:05"]), ("all_day", list(ALL))])
def test_every_part_of_the_day(site, preset, want):
    app, _ = opened(site)
    app.button(key=f"sxpre_{preset}").click().run()
    body = text(app)
    assert times(body, *ALL) == want
    if not want:
        assert "No shows match" in body and "6 shows outside 5:00 PM – 8:59 PM" in body and "Nothing listed" not in body


@pytest.mark.parametrize("state, want", [
    ({"sx_lang": ["Hindi"]}, ["1:00"]), ({"sx_lang": ["English"]}, ["10:15", "2:20", "4:45", "9:30", "11:05"]),
    ({"sx_fmt": ["PCX"]}, ["2:20", "11:05"]), ({"sx_fmt": ["3D"]}, ["11:05"]),
    ({"sx_area": ["Gachibowli"]}, ["4:45", "9:30"]), ({"sx_type": "Single screen"}, []),
])
def test_language_format_area_and_type(site, state, want):
    app, _ = opened(site)
    for key, value in state.items():
        app.session_state[key] = value
    app.run()
    assert not app.exception, [str(e) for e in app.exception]
    assert times(text(app), *ALL) == want


def test_by_theatre_lists_that_theatre_only_and_can_be_narrowed_to_one_film(site):
    _, body = opened(site, mode="theatre", pick="Prasads Multiplex")
    assert times(body, *ALL) == ["10:15", "1:00", "2:20", "11:05"] and "3:00" not in times(body, "3:00")
    _, body = opened(site, mode="theatre", pick="AMB Cinemas")
    assert times(body, *ALL) == ["4:45", "9:30"]


def test_a_theatre_nobody_reads_is_said_to_be_so(site):
    _, body = opened(site, mode="theatre", pick="Sudarshan")
    assert "isn't read now" in body.replace("&#x27;", "'") and "AMB Cinemas" in body and not times(body, *ALL)


def test_the_screens_number_and_name_are_shown_together(site):
    _, body = opened(site)
    assert "Screen 6" in body and ">PCX · large format<" in body and ">HDR by Barco<" in body and "Screen 7" in body
    _, body = opened(site, sx_view="group")
    # a card for each cinema, a line for each room: what is installed there, and under each time how it is shown
    assert ">Screen 6</span>" in body and ">PCX · large format</span>" in body and ">Screen 7</span>" in body
    assert "<b>11:05 PM</b><span>3D</span>" in body and "<b>2:20 PM</b><span>2D</span>" in body and ">Updated " in body


def test_the_old_list_is_history_in_words_and_place(site):
    app, body = opened(site)
    labels = [str(o) for b in app.selectbox for o in b.options]
    assert not any(" theatres" in o and "·" in o for o in labels), "no old count in the picker"
    assert any("listed now" in o for o in labels) and any("older list only" in o for o in labels)
    assert body.index("Supported cinemas, read") < body.index("Other Hyderabad theatres") and "Historical Hyderabad catalogue available" in body
    assert "Showtimes not known" not in body


def test_not_read_is_not_the_same_as_no_shows(site):
    _, body = opened(site, sx_date="20261001")
    assert "Not read for" in body and "Nothing listed" not in body


def test_a_day_that_was_read_and_is_empty_is_said_to_be_so(site):
    read = days(*[(v, LATER, []) for v in ("ALUC", "AMBH", "PRHN")], ("PRHN", NEXT, [PRASADS]))
    _, body = opened(site, read, sx_date=LATER)
    assert "Nothing listed for this date" in body and "Not read" not in body


def test_an_engine_before_3_2_says_which_screens_but_not_which_show(site):
    old = film("Dune Part", DUNE, "English", ("2D", "PCX SCREEN"), ("1420", "1800"), ("SCREEN 2", "SCREEN 6"))
    _, body = opened(site, days(("PRHN", NEXT, [old])))
    assert times(body, "2:20", "6:00") == ["2:20", "6:00"] and "Screen 2 or Screen 6" in body and "known yet" in body and "tr-badge room" not in body


def test_a_monitor_is_begun_from_what_is_listed_and_nothing_is_saved(site):
    from monitor.state import load_monitors

    app, _ = opened(site, sx_from_keep=dtime(12, 0), sx_to_keep=dtime(17, 0), sx_lang=["English"])
    app.button(key=f"sxwatch_bookmyshow:{DUNE}").click().run()
    assert not app.exception, [str(e) for e in app.exception]
    s = app.session_state
    assert (s["page"], s["step"], s["movie_id"], s["date_mode"]) == ("Home", 4, f"bookmyshow:{DUNE}", "single")
    assert sorted(s["theatres"]) == ["AMBH", "PRHN"] and s["show_date_single"].strftime("%Y%m%d") == NEXT
    assert load_monitors() == []


def test_no_seat_is_called_sold_out_or_available(site):
    _, body = opened(site)
    assert "Sold out" not in body and "isn't kept here" in body.replace("&#x27;", "'")


def test_a_show_keeps_its_own_screens_price():
    f = {**PRASADS, "categories": [{"area": "1", "name": "GOLD", "price": 295, "screen": "SCREEN 2"}, {"area": "1", "name": "RECLINER", "price": 500, "screen": "SCREEN 6"}]}
    out = current.shows([{"venue": "PRHN", "date": NEXT, "films": [f], "read_at": ""}], engine.venues(), NEXT, {})
    assert [(s.minutes // 60, [x.amount for x in s.seats]) for s in Q.sort_by_time(out)] == [(10, [295.0]), (14, [500.0]), (23, [500.0])]
    assert all(s.booking_url == f"https://in.bookmyshow.com/cinemas/hyderabad/prasads-multiplex-hyderabad/buytickets/PRHN/{NEXT}" for s in out)


def test_without_the_engine_the_page_is_as_it_was():
    assert page.catalog.titles([])== [] and cv.engine_shows(NEXT) == []
