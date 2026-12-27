"""The Showtime Explorer where BookMyShow may not be read (the public app).

The app's process has no shared rate-limit gate, so every BookMyShow request
it made was refused before being sent. The page now knows that: it reads the
saved showtimes, makes no attempt, and says what the saved file does and does
not cover. Synthetic data throughout.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

import tests.conftest as suite
from config.timezone import IST, now_ist, to_iso
from explorer import snapshot as snap, source as S
from monitor import catalogue, refresh
from platforms import access
from platforms.request_gate import DeniedGate, set_request_gate
from tests.test_showtime_explorer import (  # noqa: F401 - fixture
    ENTRIES, TODAY, TOMORROW, body, ok, page_env, pick_movie, ramayana, run,
)
from ui import explorer as ux

LATER = "20260928"


@pytest.fixture
def denied(monkeypatch):
    """The public app: no shared gate — and nothing that could reach out."""
    import platforms.http

    set_request_gate(DeniedGate())

    def forbidden(*_a, **_k):
        raise AssertionError("the saved-only page tried to reach BookMyShow")

    monkeypatch.setattr(platforms.http, "build_session", forbidden)
    monkeypatch.setattr(S.LiveReader, "read", forbidden)
    monkeypatch.setattr(S, "ThreadPoolExecutor", forbidden)
    monkeypatch.setattr(S, "reader", forbidden)


def part(hours):
    return {"read_at": to_iso(now_ist() - timedelta(hours=hours))}


def save(movie, reads, shows=(), dates=(TODAY, TOMORROW), unread_events=()):
    """``reads``: {(event, date): hours ago}; ``shows``: (venue, date, clock, fmt, event)."""
    rec = refresh.blank(movie)
    for code in {movie.event_code, *(c for c, _ in reads)}:
        rec["events"][code] = {"at": to_iso(now_ist()), "dates": sorted(dates), "closed": []}
    for (code, day), hours in reads.items():
        rec["parts"][f"{code}|{day}"] = part(hours)
    for code in unread_events:
        rec["parts"][f"{code}|"] = {"since": to_iso(now_ist())}
    for venue, day, clock, fmt, event in shows:
        rec["venues"][venue] = [f"Theatre {venue}", "Gachibowli"]
        rec["shows"].append([venue, day, clock, clock, fmt, "", f"{event}{venue}{day}{clock}", 0, event])
    data = snap.load()
    data["movies"][movie.id] = rec
    snap.save(data, at=now_ist())
    return rec


FILM = ramayana(variants=())
CODE = FILM.event_code
WANTED = S.Wanted(FILM, FILM.id, title=FILM.title)


def read(date, wanted=(WANTED,)):
    return S.read_many(list(wanted), date)


# ── no attempt, ever ──────────────────────────────────────────────────────
def test_without_the_shared_gate_nothing_is_tried(denied):
    save(FILM, {(CODE, TOMORROW): 2}, [("AMBH", TOMORROW, "1900", "2D", CODE)])
    assert S.can_read_live() is False
    [day] = read(TOMORROW)
    assert day.origin == S.SNAPSHOT and day.state == snap.COMPLETE and len(day.shows) == 1 and not day.error
    assert len(read(TOMORROW, [WANTED] * 30)) == 30          # a whole theatre: still no pool, no reader


def test_with_the_shared_gate_live_reads_are_as_before():
    assert S.can_read_live() is True


# ── each date by its own read ─────────────────────────────────────────────
def test_an_old_date_never_hides_or_freshens_another(denied):
    save(FILM, {(CODE, TODAY): 31, (CODE, TOMORROW): 3},
         [("AMBH", TODAY, "2330", "2D", CODE), ("AMBH", TOMORROW, "1900", "2D", CODE)])
    today, tomorrow = read(TODAY)[0], read(TOMORROW)[0]
    assert today.origin == S.UNSAVED and today.state == snap.EXPIRED and today.shows == []
    assert tomorrow.state == snap.COMPLETE and [s.date_code for s in tomorrow.shows] == [TOMORROW]
    assert tomorrow.read_at == now_ist() - timedelta(hours=3)      # its own time, not the film's oldest


@pytest.mark.parametrize("reads,unread,date,state", [
    ({(CODE, TOMORROW): 1}, (), TOMORROW, snap.COMPLETE),
    ({(CODE, TOMORROW): 1}, ("ET00900077",), TOMORROW, snap.PARTIAL),          # an event nothing is known of
    ({(CODE, TOMORROW): 1, ("ET00900077", TOMORROW): 40}, (), TOMORROW, snap.PARTIAL),
    ({(CODE, TOMORROW): 40}, (), TOMORROW, snap.EXPIRED),
    ({(CODE, TOMORROW): 1}, (), TODAY, snap.UNREAD),
    ({(CODE, TOMORROW): 1}, (), "20261001", snap.NOT_ON_SALE),
    ({(CODE, TOMORROW): 30}, (), TOMORROW, snap.COMPLETE),                     # the limit itself is offered
])
def test_what_is_known_about_a_date(reads, unread, date, state):
    assert snap.day_state(save(FILM, reads, unread_events=unread), date).state == state


@pytest.mark.parametrize("broken", [None, "x", {}, {"parts": {}, "events": {}}, {"read_at": "?"},
                                    {"parts": {"a|b": 3}, "events": {"a": 4}}])
def test_a_broken_record_is_only_unread(broken):
    assert snap.day_state(broken, TODAY).state == snap.UNREAD
    assert snap.movie_record("m", data={"movies": {"m": broken}}) is None


# ── what the strip says ───────────────────────────────────────────────────
def strip(date, wanted=(WANTED,)):
    return ux.freshness(read(date, wanted))


def test_the_strip_names_each_state_as_what_it_is(denied):
    other = ramayana(event_code="ET00900555", variants=(), title="Other")
    pair = (WANTED, S.Wanted(other, other.id, title="Other"))
    save(FILM, {(CODE, TOMORROW): 2}, [("AMBH", TOMORROW, "1900", "2D", CODE)])
    kind, head, detail = strip(TOMORROW)
    assert kind == "snap" and head == "Saved showtimes · read 8:20 PM IST" and "check BookMyShow" in detail
    assert strip(TODAY)[:2] == ("wait", "Not read yet")
    kind, _head, detail = strip(TOMORROW, pair)
    assert kind == "warn" and "1 film not read yet for this date" in detail
    save(FILM, {(CODE, TOMORROW): 31})
    kind, head, detail = strip(TOMORROW)
    assert kind == "warn" and head == "Saved showtimes are out of date" and "3:20 PM IST" in detail
    for text in (head, detail):
        assert "couldn't be read" not in text and "Live" not in text


def test_old_saved_showtimes_are_called_old(denied):
    show = [("AMBH", TOMORROW, "1900", "2D", CODE)]
    save(FILM, {(CODE, TOMORROW): 11}, show)
    assert strip(TOMORROW)[:2] == ("snap", "Saved showtimes · read 11:20 AM IST")
    save(FILM, {(CODE, TOMORROW): 13}, show)
    kind, head, detail = strip(TOMORROW)
    assert kind == "warn" and head.startswith("Old saved showtimes · read") and "about 13 hours ago" in detail


def test_while_live_checks_are_off_no_state_promises_a_read_or_asks_for_approval(denied, monkeypatch):
    monkeypatch.setattr(access, "BOOKMYSHOW_APPROVED", False)
    save(FILM, {(CODE, TOMORROW): 2}, [("AMBH", TOMORROW, "1900", "2D", CODE)])
    states = [strip(TOMORROW), strip(TODAY)]
    save(FILM, {(CODE, TOMORROW): 31})
    states.append(strip(TOMORROW))
    assert [head.split(" ·")[0] for _, head, _ in states] == [
        "Saved showtimes", "Not read yet", "Saved showtimes are out of date"]
    for kind, _, detail in states:
        assert kind in ("snap", "warn", "wait") and "check BookMyShow" in detail
        assert not any(word in detail for word in ("scheduled", "again", "approv", "switched off"))


# ── the page ──────────────────────────────────────────────────────────────
def test_the_page_shows_saved_times_and_offers_reload(page_env, denied):
    movie = catalogue.movie_from_entry(ENTRIES[0])
    save(movie, {(c, TOMORROW): 2 for c in (movie.event_code, *movie.variant_codes)},
         [("AMBH", TOMORROW, "1900", "2D", movie.event_code)])
    app = pick_movie(ok(run(sx_date=TOMORROW)))
    html = body(app)
    assert "Saved showtimes" in html and "7:00" in html
    assert app.button(key="sx_refresh").label == "Reload"
    assert "couldn't be read" not in html and "Price unavailable" not in html and "Refresh failed" not in html


def test_newly_saved_showtimes_appear_without_waiting_for_the_page_s_cache(page_env, denied):
    movie = catalogue.movie_from_entry(ENTRIES[0])
    codes = (movie.event_code, *movie.variant_codes)
    save(movie, {(c, TOMORROW): 2 for c in codes}, [("AMBH", TOMORROW, "1900", "2D", movie.event_code)])
    app = pick_movie(ok(run(sx_date=TOMORROW)))
    assert "9:45" not in body(app)
    save(movie, {(c, TOMORROW): 0 for c in codes}, [("AMBH", TOMORROW, "1900", "2D", movie.event_code),
                                                    ("AMBH", TOMORROW, "2145", "2D", movie.event_code)])
    assert "9:45" in body(ok(app.run()))


def test_nothing_read_is_never_shown_as_zero_shows(page_env, denied):
    html = body(pick_movie(ok(run(sx_date=LATER))))
    assert "<b>0</b> showtime" not in html and "Showtimes not known" in html and "Not read yet" in html
    assert "lists no shows" not in html


def test_a_read_that_found_nothing_is_an_answer(page_env, denied):
    for entry in ENTRIES:                      # every language of the film: one unread would leave it unknown
        movie = catalogue.movie_from_entry(entry)
        save(movie, {(c, d): 2 for c in (movie.event_code, *movie.variant_codes) for d in (TODAY, TOMORROW)})
    html = body(pick_movie(ok(run(sx_date=TOMORROW))))
    assert "<b>0</b> showtimes" in html and "Nothing listed for this date" in html


def test_a_refused_live_read_is_not_zero_shows_either(page_env):
    bms, _ = page_env
    for code in list(bms.answers):
        bms.answers[code] = 403
    html = body(pick_movie(ok(run(sx_date=TOMORROW))))
    assert "<b>0</b> showtime" not in html and "Showtimes not known" in html


def test_dolby_cinema_at_allu_from_saved_showtimes(page_env, denied):
    """The owner's own question: Dolby Cinema at ALLU tomorrow. Its other
    screens, and Dolby Atmos anywhere, are not Dolby Cinema."""
    movie = catalogue.movie_from_entry(ENTRIES[0])
    sib = movie.variant_codes[0]
    save(movie, {(c, TOMORROW): 1 for c in (movie.event_code, *movie.variant_codes)}, [
        ("ALUC", TOMORROW, "1000", "Dolby Cinema", sib), ("ALUC", TOMORROW, "1030", "Dolby Atmos", sib),
        ("ALUC", TOMORROW, "1100", "2D", movie.event_code), ("AMBH", TOMORROW, "1200", "Dolby Atmos", sib)])
    data = catalogue.load_catalogue()
    data["movies"][0]["venues"].append({"code": "ALUC", "name": "Allu Cinemas", "area": "Kokapet, Hyderabad",
                                        "formats": ["Dolby Cinema"], "categories": []})
    data["movies"][0]["listings"] = {}
    catalogue.save_catalogue(data, mirror=False)
    app = ok(run(sx_date=TOMORROW, sx_mode="theatre"))
    box = app.selectbox(key="sx_theatre")
    app = ok(box.select(next(o for o in box.options if o.startswith("Allu"))).run())
    assert "<b>3</b> showtimes" in body(app)
    app.session_state["sx_fmt"] = ["Dolby Cinema"]
    html = body(ok(app.run()))
    assert "<b>1</b> showtime" in html and "10:00" in html and "10:30" not in html


def test_the_suite_clock_is_the_one_used():
    assert now_ist() == suite.SUITE_NOW == datetime(2026, 9, 25, 22, 20, tzinfo=IST)


# ── what a saved read may not claim (independent review) ──────────────────
def test_an_old_list_of_dates_is_no_proof_that_a_date_has_no_shows(denied):
    rec = save(FILM, {(CODE, TOMORROW): 1, ("ET00900077", TODAY): 200}, dates=(TODAY, TOMORROW))
    rec["events"]["ET00900077"] = {"at": to_iso(now_ist() - timedelta(hours=200)), "dates": [TODAY], "closed": []}
    assert snap.day_state(rec, TOMORROW).state == snap.PARTIAL
    rec["events"]["ET00900077"]["at"] = to_iso(now_ist())
    assert snap.day_state(rec, TOMORROW).state == snap.COMPLETE


def test_a_partly_read_date_always_says_so(denied):
    save(FILM, {(CODE, TOMORROW): 1}, dates=(TODAY,), unread_events=("ET00900077",))
    day = read(TOMORROW)[0]
    assert day.state == snap.PARTIAL and day.missing and not ux._known([day])


def test_a_saved_show_is_never_called_sold_out(denied):
    rec = save(FILM, {(CODE, TOMORROW): 20}, [("AMBH", TOMORROW, "1900", "2D", CODE)])
    rec["shows"][0][7] = 1
    data = snap.load()
    data["movies"][FILM.id] = rec
    snap.save(data, at=now_ist())
    shows = read(TOMORROW)[0].shows
    assert shows and "old out" not in ux.time_rows_markup(shows, "movie", True)


@pytest.mark.parametrize("bad", [
    {"venues": {"AMBH": ["one"]}}, {"venues": {"AMBH": {"n": 1}}}, {"shows": [[["A"], TOMORROW, "1", "", "", "", "", 0, CODE]]},
    {"shows": 4}, {"parts": {f"{CODE}|{TOMORROW}": {"read_at": 7}}}, {"events": {CODE: {"dates": 5}}}])
def test_one_damaged_record_never_breaks_the_page(denied, bad):
    rec = save(FILM, {(CODE, TOMORROW): 1}, [("AMBH", TOMORROW, "1900", "2D", CODE)])
    data = snap.load()
    data["movies"][FILM.id] = {**rec, **bad}
    snap.save(data, at=now_ist())
    ux.freshness(read(TOMORROW))
    snap.path().write_bytes(b"\xff\xfe{}")
    assert read(TOMORROW)[0].state == snap.UNREAD
