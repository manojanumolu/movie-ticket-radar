"""The engine's catalogue on the website (V3.1): what it read must be what a
person sees, and nothing old may pass for current.

The older city catalogue here is the repository's own of 25 December 2026, the
one production shows, with its dates moved back to the day before the suite's
clock: as far behind as it is in production. The engine's readings are made up."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from config.timezone import now_ist, parse_iso, to_iso
from monitor import dispatch, engine, engine_catalogue, policy
from monitor.state import load_monitors, upsert_monitor
from tests.test_app import run, text
from tests.test_engine_site import engine_on, status, watch  # noqa: F401 - the fixture is used by name
from ui import catalogue_health, catalogue_view as cv, components as C, engine_panel, flow

ROOT = Path(__file__).resolve().parent.parent
TODAY, NEXT, LATER = "20260925", "20260926", "20260928"
GOLDS = [("0000000003", "3D GOLD", 395), ("0000000005", "3D GOLD.", 395)]


def film(title, code, language="Telugu", formats=("2D",), times=("1920",), screens=("SCREEN 1",), cats=(("0000000001", "GOLD", 295),)):
    return {"title": title, "name": f"{title} ({language})" if language else title, "code": code, "language": "", "formats": list(formats), "screens": list(screens),
            "times": list(times), "categories": [{"area": a, "name": n, "price": p, "screen": screens[0]} for a, n, p in cats]}


AVENGERS = film("Avengers: Doomsday", "ET00439706", "English", ("DOLBY CINEMA 3D",), ("0930", "1920"), cats=GOLDS)
NEW = film("Brand New Film", "ET00900001")
AHEAD = film("Opening Later", "ET00900002", "Hindi")


def days(*parts, read_at=None):
    at = read_at or to_iso(now_ist())
    return {f"{v}-{d}": {"kind": "day", "venue": v, "date": d, "films": list(f), "read_at": at} for v, d, f in parts}


READ = days(("ALUC", TODAY, [AVENGERS, NEW]), ("ALUC", NEXT, [AVENGERS]), ("AMBH", TODAY, [NEW]), ("AMBH", LATER, [AHEAD]), ("PRHN", TODAY, []),
            ("ALUC", "20260924", [film("Over Now", "ET00900003")]))


def older_catalogue() -> dict:
    """25 December becomes 17 September: every date it lists is then over."""
    def back(match):
        sep = match.group(2)
        return (datetime(*(int(match.group(i)) for i in (1, 3, 4))) - timedelta(days=99)).strftime(f"%Y{sep}%m{sep}%d")
    text_ = (ROOT / "data" / "catalogue.json").read_text(encoding="utf-8")
    return json.loads(re.sub(r"(?<=\")(202[67])(-?)(\d\d)\2(\d\d)(?=[\"T])", back, text_))


@pytest.fixture
def site(engine_on, isolated_data):  # noqa: F811
    """The website with the engine on, over the production catalogue file."""
    (isolated_data / "catalogue.json").write_text(json.dumps(older_catalogue()), encoding="utf-8")

    class Site:
        calls = engine_on

        def engine(self, docs=READ, **changes):
            slot = {"slot": TODAY + "18", "state": "complete", "read": 15, "wanted": 15, "complete_at": to_iso(now_ist() - timedelta(minutes=30))}
            self.raw = status(**{"catalogue": {**slot, **changes.pop("catalogue", {})}, **changes})
            (isolated_data / "engine_status.local.json").write_text(json.dumps(self.raw), encoding="utf-8")
            if docs is not None:
                (isolated_data / "engine_catalogue.local.json").write_text(json.dumps(docs), encoding="utf-8")
            return self

    return Site().engine()


def tiles(app, shelf):
    return [b.label for b in app.button if (b.key or "").startswith(f"pick_{shelf}_") or (b.key or "").startswith(f"{shelf}_bookmyshow")]


# ── From Firestore to the picker ──────────────────────────────────────────
def control(tab: str):
    return run("Engine Control", control_tab=tab)


def test_what_the_engine_found_is_what_the_picker_opens_with(site):
    app = run(step=1, location="hyderabad")
    assert not app.exception, [str(e) for e in app.exception]
    body = text(app)
    assert "Listings from 3 cinemas, updated 9:50 PM." in body and "cinema-date" not in body
    told = text(control("catalogue"))
    assert "Supported cinemas updated at 9:50 PM" in told and "15 of 15 cinema-date combinations refreshed" in told and "3 cinemas currently configured" in told
    for gone in ("Listings from 25 Dec", "Blocked: BookMyShow refuses", "97 theatres tracked"):
        assert gone not in body, gone
    assert sorted(tiles(app, "now")) == ["Select Avengers: Doomsday", "Select Brand New Film"]
    for shelf, films in (("new", ["Select Brand New Film", "Select Opening Later"]), ("soon", ["Select Opening Later"])):
        app.button(key=f"shelf_{shelf}").click().run()
        assert not app.exception and set(films) <= set(tiles(app, shelf))
    app.button(key="shelf_saved").click().run()
    assert "Select Brand New Film" not in tiles(app, "saved") and tiles(app, "saved")


def test_a_new_film_is_found_by_search_and_can_be_monitored_to_the_end(site):
    app = run(step=1, location="hyderabad")
    options = app.selectbox(key="movie_query").options
    label, = [o for o in options if o.startswith("Brand New Film")]
    assert "Telugu" in label and "new" in label and "2 cinemas" in label
    app.selectbox(key="movie_query").set_value(label).run()
    assert app.session_state["movie_id"] == "bookmyshow:ET00900001" and app.session_state["step"] == 2
    body = text(app)
    assert body.count("Now listed") == 2 and C.UNCONFIRMED in body and "details are incomplete" not in body
    app.button(key="feat_ALUC").click().run()
    app.button(key="th_continue").click().run()
    assert not app.exception, [str(e) for e in app.exception]
    app.session_state["step"] = 5
    app.session_state["formats"] = {"ALUC": ["Any format"]}
    app.run()
    app.button(key="start").click().run()
    assert not app.exception, [str(e) for e in app.exception]
    saved, = load_monitors()
    assert (saved.movie.event_code, saved.movie.title, saved.movie.language, saved.targets[0].venue_code) == ("ET00900001", "Brand New Film", "Telugu", "ALUC")
    assert saved.on_engine and policy.shape_problem(saved) == "" and site.calls[0][1]["monitor_id"] == saved.id


def test_an_older_film_keeps_its_poster_and_gets_todays_dates_and_formats(site):
    run(step=1, location="hyderabad")
    found = cv.view("hyderabad")
    entry, card = found.by_id["bookmyshow:ET00439706"], cv.card("bookmyshow:ET00439706", "hyderabad")
    assert entry["movie"]["poster_url"].startswith("https://in.bmscdn.com/") and len(entry["movie"]["variants"]) == 6
    assert (card.shelf, card.cinemas, card.new) == ("now", 1, False)
    assert cv.listed_formats("bookmyshow:ET00439706", "hyderabad", ["ALUC"], [NEXT])["ALUC"] == ("Dolby Cinema 3D",)
    assert all(d >= TODAY for d in cv.listings("bookmyshow:ET00439706", "hyderabad"))


def test_a_film_of_the_old_catalogue_is_never_called_current(site):
    """Its dates are December's; on the suite's clock they lie ahead, so the
    clock is moved to after them."""
    memory: dict = {}
    entries = json.loads((ROOT / "data/catalogue.json").read_text(encoding="utf-8"))["movies"]
    for entry in engine_catalogue.merged(entries, [], "hyderabad", today="20270110", memory=memory):
        shelf = cv._shelf(entry, "20270110")
        assert shelf["shelf"] == "saved" and not shelf.get("first_date"), entry["movie"]["title"]
    ahead = [cv._shelf(e, "20270101") for e in entries if e["movie"]["title"] == "Alludu Seenu"]
    assert ahead[0]["shelf"] == "saved" and ahead[0]["first_date"] == "20270103", "listed for a date ahead, by the old catalogue only"


def test_days_that_are_over_are_out_of_the_picker(site):
    run(step=1, location="hyderabad")
    assert "Over Now" not in [m.title for m in cv.view("hyderabad").movies] and all(d["date"] >= TODAY for d in cv.engine_days())


def test_what_is_missing_from_a_partial_round_is_not_removed(site):
    """A theatre-date that was not read keeps its stored day; one that was
    read and lost the film moves it to Saved, with the engine's memory."""
    site.engine(READ, catalogue={"state": "partial", "read": 9})
    app = run(step=1, location="hyderabad")
    assert "A newer list is late, so very new films may be missing." in text(app) and len(tiles(app, "now")) == 2
    assert "9 of 15 cinema-date combinations refreshed. The others keep what was read before." in text(control("catalogue"))
    memory = {"films": {"kind": "films", "began": "20260901", "films": [{"title": "Brand New Film", "name": "Brand New Film (Telugu)", "code": "ET00900001", "language": "", "first_seen": "20260905", "last_date": "20260924", "venues": ["ALUC"]}]}}
    site.engine({**days(("ALUC", TODAY, [AVENGERS])), **memory})
    cv.refresh_engine()
    run(step=1, location="hyderabad")
    kept = cv.card("bookmyshow:ET00900001", "hyderabad")
    assert kept.shelf == "saved" and kept.meta == "Telugu · last listed 24 Sep 2026" and not kept.new


def test_new_is_by_when_it_was_first_seen_once_the_engine_remembers(site):
    def memory(first):
        return {"films": {"kind": "films", "began": "20260901", "films": [{"title": "Brand New Film", "name": "", "code": "ET00900001", "language": "", "first_seen": first, "last_date": TODAY, "venues": []}]}}
    for first, new in (("20260923", True), ("20260910", False)):
        site.engine({**READ, **memory(first)})
        cv.refresh_engine()
        run(step=1, location="hyderabad")
        assert cv.card("bookmyshow:ET00900001", "hyderabad").new is new
    site.engine({**READ, **memory("20260901")})
    cv.refresh_engine()
    run(step=1, location="hyderabad")
    assert cv.card("bookmyshow:ET00900001", "hyderabad").new, "seen on the memory's first day: the older catalogue decides"


def test_languages_and_versions_stay_apart_and_each_can_be_picked(site):
    site.engine(days(("ALUC", TODAY, [film("Twin", "ET00900010", "Telugu"), film("Twin", "ET00900011", "Hindi"), film("Twin", "ET00900012", "", ("4K Laser",)), film("Twin", "ET00900013", "", ("2D",))])))
    cv.refresh_engine()
    run(step=1, location="hyderabad")
    twins = [m for m in cv.view("hyderabad").movies if m.title == "Twin"]
    assert {m.language for m in twins} == {"Telugu", "Hindi", ""} and len({m.label for m in twins}) == len(twins) == 4
    assert all(cv.movie_for_label(m.label, "hyderabad") == m.id for m in twins)


def test_one_language_of_a_film_under_two_codes_is_one_film_with_both_codes(site):
    site.engine(days(("ALUC", TODAY, [AVENGERS, film("Avengers: Doomsday", "ET00900020", "English", ("3D",))])))
    cv.refresh_engine()
    run(step=1, location="hyderabad")
    film_ = cv.movie("bookmyshow:ET00439706", "hyderabad")
    assert "ET00900020" in film_.variant_codes and "bookmyshow:ET00900020" not in cv.view("hyderabad").by_id


# ── How fresh, and why not ────────────────────────────────────────────────
AT = now_ist


@pytest.mark.parametrize("raw, state, words", [
    ({}, "complete", "15 of 15 cinema-date combinations refreshed"), ({"catalogue": {"state": "partial", "read": 9}}, "partial", "9 of 15"),
    ({"catalogue": {"state": "failed", "read": 0}}, "failed", "read nothing"), ({"catalogue": {"state": "running", "read": 4}}, "running", "4 of 15 cinema-date combinations read"),
    ({"catalogue": {"state": "off"}}, "off", "switched off"), ({"catalogue": {"slot": TODAY + "12"}}, "delayed", "The round of 6:00 PM has not begun yet"),
    ({"mode": "stopped"}, "off", "stopped"), ({"heartbeat_at": "2026-09-25T20:00:00+05:30"}, "unavailable", "offline"),
    ({"source": {"state": "refused"}}, "refused", "refuses the engine's requests"), ({"source": {"state": "rate_limited"}}, "waiting", "asked the engine to wait"),
    ({"source": {"state": "not_authorised"}}, "waiting", "permission")])
def test_the_state_of_the_engines_catalogue_is_what_the_engine_recorded(site, raw, state, words):
    site.engine(None, **raw)
    known = catalogue_health.engine_catalogue(engine.read_status(site.raw), 3)
    assert known.state == state and words in " ".join(known.lines), known
    assert known.title == "Supported cinemas updated at 9:50 PM", "the last complete round stays said, whatever came after"


def test_nothing_is_said_that_was_not_recorded():
    none = catalogue_health.engine_catalogue(None, 3)
    assert none.state == "unavailable" and none.complete_at is None and "updated" not in none.title
    never = catalogue_health.engine_catalogue(engine.read_status(status(catalogue={"state": "never"})), 3)
    assert never.complete_at is None and never.title == "Supported cinemas: not read in full yet" and "haven't been read yet" in flow.listed_line(never)


@pytest.mark.parametrize("hm, due", [("00:10", "06:00"), ("05:59", "06:00"), ("06:00", "12:00"), ("17:59", "18:00"), ("18:30", "00:00")])
def test_the_next_round(hm, due):
    at = parse_iso(f"2026-09-25T{hm}:00+05:30")
    assert catalogue_health.next_round(at).strftime("%H:%M") == due


def test_home_and_settings_tell_the_engines_state_and_call_the_old_one_old(site):
    home = text(run("Home"))
    assert "Listings from 3 cinemas, updated 9:50 PM." in home and "theatres tracked" not in home and "istorical" not in home
    settings = text(control("catalogue"))
    assert "Historical Hyderabad catalogue available" in settings and "last read on 17 Sep 2026" in settings and "says nothing about today" in settings
    assert "Blocked: BookMyShow refuses our requests" not in settings and "No catalogue sync and no monitor can check" not in settings
    assert "That older job was refused by BookMyShow" in settings, "the refusal stays on record, and is said of the job it stopped"


# ── Caching ───────────────────────────────────────────────────────────────
@pytest.fixture
def reads(monkeypatch):
    from monitor import state

    seen, real = [], state.load_engine_catalogue
    monkeypatch.setattr(state, "load_engine_catalogue", lambda: seen.append(1) or real())
    return seen


def test_a_finished_round_is_on_the_page_at_the_next_load_and_nothing_is_read_twice(site, reads):
    for _ in range(3):
        run(step=1, location="hyderabad")
    assert len(reads) == 1, "one read serves every page and session"
    site.engine({**READ, **days(("PRHN", TODAY, [film("Seen A Minute Ago", "ET00900030")]))}, catalogue={"complete_at": to_iso(now_ist())})
    app = run(step=1, location="hyderabad")
    assert "Select Seen A Minute Ago" in tiles(app, "now") and len(reads) == 2


def test_a_round_under_way_is_followed_in_steps():
    of = lambda **c: engine_catalogue.revision({"slot": "a", "state": "running", "complete_at": "x", **c})      # noqa: E731
    assert len({of(read=n) for n in range(15)}) == 3 and of(read=3) != of(read=3, state="complete")
    assert engine_catalogue.revision(None) == engine_catalogue.revision({})


def test_refreshing_what_is_shown_reads_firestore_and_asks_no_cinema(site, reads):
    app = control("catalogue")
    before = len(reads)
    app.button(key="cat_reload").click().run()
    assert not app.exception and len(reads) == before + 1 and site.calls == []


def test_firestore_away_leaves_the_last_good_reading_and_says_so(site, monkeypatch):
    from monitor import state

    run(step=1, location="hyderabad")
    monkeypatch.setattr(state, "load_engine_catalogue", lambda: (_ for _ in ()).throw(OSError("away")))
    cv.refresh_engine()
    app = run(step=1, location="hyderabad")
    assert "Select Brand New Film" in tiles(app, "now")
    app = control("catalogue")
    app.button(key="cat_reload").click().run()
    assert "could not be read just now" in text(app) or any("could not be read just now" in w.value for w in app.warning)


def test_two_sessions_with_different_readings_never_share_a_view(site):
    """The readings are given to the cached view, not left in a global that
    another session may have changed in between."""
    run(step=1, location="hyderabad")
    first = cv.engine_readings()
    other = cv.EngineReadings([], {}, first.venues, first.today)
    sig = cv._signature()
    a = cv._build((sig[0], "one"), "hyderabad", "bookmyshow", first)
    b = cv._build((sig[0], "two"), "hyderabad", "bookmyshow", other)
    assert "Brand New Film" in [m.title for m in a.movies] and "Brand New Film" not in [m.title for m in b.movies]


def test_an_account_reads_the_days_with_its_own_token_and_one_query(monkeypatch):
    from config import firestore as fs
    from monitor import state as state_mod
    from monitor.state import Scope

    sent = []

    def transport(method, url, token, body):
        sent.append((method, url.rsplit("/", 1)[-1], token, body))
        return 200, [{"document": {"name": f"projects/p/databases/(default)/documents/engine_catalogue/{k}", "fields": fs.encode(v)["mapValue"]["fields"]}} for k, v in READ.items()]

    monkeypatch.setattr(state_mod, "_transport", transport)
    monkeypatch.setattr(state_mod, "_scope_provider", lambda: Scope("p", "uid-test-1", lambda: "my-token", admin=False, email="a@example.com"))
    assert engine_catalogue.days(state_mod.load_engine_catalogue()) == engine_catalogue.days(READ)
    (method, _, token, body), = sent
    assert token == "my-token" and body["structuredQuery"]["from"] == [{"collectionId": "engine_catalogue"}] and body["structuredQuery"]["limit"] == 100


# ── Asking the cinemas ────────────────────────────────────────────────────
def test_a_round_is_asked_for_only_of_an_engine_that_knows_how(site):
    app = control("catalogue")
    assert app.button(key="cat_ask").disabled, "the installed 3.0.0 does not"
    site.engine(None, version="3.1.0", can=["check", "sync"])
    app = control("catalogue")
    app.button(key="cat_ask").click().run()
    assert not app.exception and [b["action"] for _, b in site.calls] == ["sync"] and site.calls[0][1]["monitor_id"] == ""


@pytest.mark.parametrize("answer, ok, words", [({"ok": True, "status": "asked"}, True, "Asked"), ({"ok": True, "status": "running"}, True, "under way"), ({"ok": False, "why": "recent", "minutes": 12}, False, "12 minutes"),
                                               ({"ok": False, "why": "unknown"}, False, "3.1 update"), ({"ok": False, "why": "refused"}, False, "refuses"), ({"ok": False, "why": "stopped"}, False, "stopped"), ({}, False, "did not answer")])
def test_the_engines_answer_is_said_as_it_is(engine_on, answer, ok, words):  # noqa: F811
    said = engine.request_sync(call=lambda *a: answer)
    assert said[0] is ok and words in said[1]


def test_only_the_administrator_may_ask(site, signed_in):
    site.engine(None, can=["check", "sync"])
    signed_in.admin = False
    for page, more in (("Settings", {}), ("Home", {}), ("Engine Control", {"control_tab": "catalogue"}), ("Engine Control", {"control_tab": "theatres"})):
        app = run(page, **more)
        keys = {b.key for b in app.button}
        assert not {"cat_ask", "add_film"} & keys and not any("add_film" in (t.key or "") or "eng_venue" in (t.key or "") for t in app.text_input)
    assert "cat_reload" in {b.key for b in run("Home").button}, "reading the list again stays everybody's"


# ── Films by link, theatres, the dashboard ────────────────────────────────
@pytest.mark.parametrize("link, want", [
    ("https://in.bookmyshow.com/movies/hyderabad/the-next-one/ET00900099", ("ET00900099", "The Next One")),
    ("https://in.bookmyshow.com/movies/hyderabad/the-next-one/buytickets/ET00900099/20270105", ("ET00900099", "The Next One"))])
def test_a_link_gives_a_film_without_asking_anybody(link, want):
    film_ = engine_catalogue.link_film(link)
    assert (film_["code"], film_["title"]) == want


def test_a_film_added_by_its_link_can_be_picked_until_a_cinema_lists_it(site):
    app = control("catalogue")
    app.text_input(key="add_film_link").set_value("https://in.bookmyshow.com/movies/hyderabad/the-next-one/ET00900099")
    app.selectbox(key="add_film_language").set_value("Telugu")
    next(b for b in app.button if b.label == "Add film").click().run()
    assert not app.exception and site.calls == []
    app = run(step=1, location="hyderabad", **{})
    label, = [o for o in app.selectbox(key="movie_query").options if o.startswith("The Next One")]
    assert label == "The Next One · Telugu · added by link"
    app.selectbox(key="movie_query").set_value(label).run()
    assert not app.exception and app.session_state["movie_id"] == "bookmyshow:ET00900099" and C.UNCONFIRMED in text(app)
    site.engine({**READ, **days(("AMBH", TODAY, [film("The Next One", "ET00900099")]))}, catalogue={"complete_at": to_iso(now_ist())})
    app = run(step=1, location="hyderabad")
    assert [o for o in app.selectbox(key="movie_query").options if o.startswith("The Next One")] == ["The Next One · Telugu · new · 1 cinema"]


@pytest.mark.parametrize("link", ["https://evil.example/movies/hyderabad/x/ET00900099", "nonsense", "https://in.bookmyshow.com/movies/mumbai/x/ET00900099"])
def test_any_other_link_is_refused(site, link):
    app = control("catalogue")
    app.text_input(key="add_film_link").set_value(link)
    next(b for b in app.button if b.label == "Add film").click().run()
    assert not app.exception and cv.added_films() == []


def test_the_four_steps_of_a_theatre_are_told_apart(site):
    site.raw["venues"] = {"ALUC": {"name": "ALLU Cinemas", "state": "verified", "verified_at": to_iso(now_ist())}, "AMBH": {"name": "AMB", "state": "verified", "verified_at": to_iso(now_ist())},
                          "PRHN": {"name": "Prasads", "state": "unavailable", "verified_at": None}}
    rows = {r["code"]: r for r in engine_panel.theatre_rows(engine.read_status(site.raw), engine.venues(), engine_catalogue.days(READ), {"ALUC": to_iso(now_ist())}, {})}
    assert rows["ALUC"]["levels"] == (True, True, True, True) and rows["AMBH"]["levels"] == (True, True, True, False) and rows["PRHN"]["levels"] == (True, False, False, False)
    assert rows["PRHN"]["state"] == "unavailable"


def test_an_alert_counts_only_for_the_one_theatre_it_can_be_about():
    from monitor.models import TheatreTarget
    from monitor.state import MonitorState

    one, two = watch(id="a" * 12), watch(id="b" * 12, targets=[TheatreTarget("AMBH", "AMB", "", "2D"), TheatreTarget("PRHN", "Prasads", "", "2D")])
    sent = MonitorState(engine={"mail": {"status": "accepted", "at": "2027-01-01T22:00:00+05:30"}})
    assert engine_panel.alerted([one, two], {one.id: sent, two.id: sent}) == {"ALUC": "2027-01-01T22:00:00+05:30"}
    assert engine_panel.alerted([one], {one.id: MonitorState(engine={"mail": {"status": "uncertain", "at": "x"}})}) == {}


def test_the_settings_page_shows_the_coverage_as_it_is(site):
    body = text(control("theatres"))
    for words in ("ALLU Cinemas", "AMB Cinemas", "Prasads Multiplex", "BookMyShow's company code for them is not known here", "That a cinema was read does not prove that an alert for it works"):
        assert words in body, words


@pytest.mark.parametrize("changes, active, word", [
    ({"active_monitors": 0, "groups": {}}, 0, "IDLE"), ({}, 1, "CHECKING"), ({"last_ok_check_at": "2026-09-25T22:10:00+05:30"}, 1, "ONLINE"), ({"mode": "stopped"}, 0, "STOPPED"),
    ({"heartbeat_at": "2026-09-25T20:00:00+05:30"}, 1, "OFFLINE"), ({"mode": "quota"}, 1, "DELAYED"), ({"source": {"state": "refused"}}, 1, "DELAYED")])
def test_the_engine_in_one_word(changes, active, word):
    assert engine.activity(engine.read_status(status(**changes)), active, now_ist()) == word
    assert engine.activity(None, 0, now_ist()) == "OFFLINE"


@pytest.mark.parametrize("runs, kind, words", [
    (None, "info", "could not be read"), ([], "wait", "no run has looked yet"),
    ([{"event": "schedule", "status": "completed", "conclusion": "skipped", "updated_at": "2026-09-25T16:00:00Z"}], "wait", "no run has looked yet"),
    ([{"event": "workflow_dispatch", "status": "completed", "conclusion": "success", "updated_at": "2026-09-25T16:00:00Z"}], "ok", "by hand, or by TicketRadar itself"),
    ([{"event": "schedule", "status": "completed", "conclusion": "success", "updated_at": "2026-09-25T16:00:00Z"}], "ok", "GitHub's schedule"),
    ([{"event": "schedule", "status": "completed", "conclusion": "failure", "updated_at": "2026-09-25T16:00:00Z"}], "warn", "failure"),
    ([{"event": "schedule", "status": "completed", "conclusion": "success", "updated_at": "2026-09-23T16:00:00Z"}], "warn", "long ago"),
    ([{"event": "schedule", "status": "completed", "conclusion": "cancelled", "updated_at": "2026-09-25T16:30:00Z"}, {"event": "schedule", "status": "completed", "conclusion": "success", "updated_at": "2026-09-25T16:00:00Z"}], "ok", "last looked"),
    ([{"event": "schedule", "status": "in_progress", "created_at": "2026-09-25T16:00:00Z"}], "ok", "watching now")])
def test_the_watchdog_is_shown_by_what_github_lists(runs, kind, words):
    said = engine_panel.watchdog_line(runs, now_ist())
    assert said[0] == kind and words in said[1]


def test_a_monitor_that_begins_calls_the_watchdog_once_and_waits_for_nothing(site, monkeypatch):
    from config import store

    asked = []
    monkeypatch.setattr(dispatch, "_last", {})
    monkeypatch.setattr(store, "github_token", lambda: "t")
    monkeypatch.setattr(store, "dispatch_workflow", lambda name, inputs=None, ref="": asked.append((name, inputs)) or (True, ""))
    monkeypatch.setattr(dispatch, "_scope", lambda: type("S", (), {"uid": "uid-test-1", "admin": True})())
    monkeypatch.setattr(dispatch.threading, "Thread", lambda target, **k: type("T", (), {"start": lambda self: target(), "join": lambda self, wait=0: None})())
    m = watch()
    upsert_monitor(m, mirror=False)
    dispatch.check_now(m.id)
    dispatch.check_now(m.id)
    assert asked == [("engine-watchdog.yml", {"dry_run": "false", "by": "website"})], "nothing of the monitor is told, and once is enough"
    monkeypatch.setattr(store, "github_token", lambda: "")
    monkeypatch.setattr(dispatch, "_last", {})
    assert dispatch.watch_engine() is False


def test_the_version_is_said_in_one_place():
    from config.version import VERSION

    app = run("Home")
    assert VERSION == "3.3.1" and f"v{VERSION}" in text(app) and f"TicketRadar {VERSION}" in text(app)
    assert "2.6.0" not in (ROOT / "app.py").read_text(encoding="utf-8")


def test_an_expanders_own_icon_is_drawn_in_the_icon_font():
    from ui import theme

    rule = theme.CSS if hasattr(theme, "CSS") else (ROOT / "ui/theme.py").read_text(encoding="utf-8")
    icons = rule[rule.index('span[data-testid="stIconMaterial"]'):]
    assert '[data-testid="stExpanderIcon"]' in icons[:200] and "Material Symbols Rounded" in icons[:300]


def test_the_explorer_shows_the_cinemas_as_last_read_and_calls_the_rest_old(site):
    app = run("Showtime Explorer", sx_date=NEXT)
    assert not app.exception, [str(e) for e in app.exception]
    box = next(b for b in app.selectbox if "Avengers: Doomsday" in " ".join(map(str, b.options)))
    box.set_value(next(o for o in box.options if "Avengers: Doomsday" in str(o))).run()
    body = text(app)
    assert not app.exception, [str(e) for e in app.exception]
    assert "ALLU Cinemas" in body and "<b>7:20 PM</b>" in body and "Historical Hyderabad catalogue available" in body


def test_the_websites_test_mail_wears_the_alerts_clothes(monkeypatch):
    from notifications import email

    sent = []
    monkeypatch.setattr(email, "send_email", lambda *a, **k: sent.append(a))
    email.send_test_email("a@example.com")
    (_, subject, html, plain), = sent
    assert "test" in subject and "Ticket<span" in html and "TEST MESSAGE" in html and "no ticket alert" in html and "Email is working" in plain


def test_a_page_works_the_stored_days_out_once_however_often_it_asks(site, monkeypatch):
    done, real = [], engine_catalogue.fingerprint
    monkeypatch.setattr(engine_catalogue, "fingerprint", lambda *a: done.append(1) or real(*a))
    run(step=1, location="hyderabad")
    run("Settings")
    assert len(done) == 1
    before = json.dumps(cv.engine_days(), sort_keys=True)
    run(step=2, location="hyderabad", movie_id="bookmyshow:ET00439706")
    assert json.dumps(cv.engine_days(), sort_keys=True) == before, "what every session shares is changed by none"


def test_a_film_without_a_poster_gets_a_card_of_its_own(site, monkeypatch):
    from ui import components as C

    body = text(run(step=1, location="hyderabad"))
    assert '<b>Brand New Film</b><i>Telugu</i>' in body and "<img src=\"\"" not in body
    drawn = []
    monkeypatch.setattr(C, "html", drawn.append)
    C.poster_tile("A <b>Film</b>", "x", False, "", language="Hindi", upcoming=True)
    C.poster_tile("Film", "x", False, "https://in.bmscdn.com/events/moviecard/film-et1-1.jpg", language="Hindi", new=True)
    assert "A &lt;b&gt;Film" in drawn[0] and "UPCOMING" in drawn[0] and "<img" not in drawn[0]
    assert "<img" in drawn[1] and 'data-t="Film"' in drawn[1], "what stands there if it does not load"


def test_a_poster_is_taken_from_the_same_film_in_another_language_or_from_the_listings_own_image():
    old = [{"movie": {"platform": "bookmyshow", "event_code": "ET00000001", "title": "Some Film", "language": "English", "poster_url": "https://in.bmscdn.com/a.jpg", "variants": []},
            "venues": [], "listings": {}}]
    found = [{"kind": "day", "venue": "ALUC", "date": "20270105", "read_at": "", "films": [film("Some Film", "ET00000002", "Hindi"), film("Alone", "ET00000003"),
              {**film("Named", "ET00000004"), "image": "named-et00000004-1797"}, {**film("Evil", "ET00000005"), "image": "../x?y=//evil"}]}]
    posters = {e["movie"]["title"] + e["movie"]["language"]: e["movie"]["poster_url"] for e in engine_catalogue.merged(old, found, "hyderabad", today="20270101")}
    assert posters == {"Some FilmEnglish": "https://in.bmscdn.com/a.jpg", "Some FilmHindi": "https://in.bmscdn.com/a.jpg", "AloneTelugu": "",
                       "NamedTelugu": "https://in.bmscdn.com/events/moviecard/named-et00000004-1797.jpg", "EvilTelugu": ""}
