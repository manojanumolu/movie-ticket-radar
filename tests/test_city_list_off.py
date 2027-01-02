"""While the city's list of films is not read: the films known are refreshed
from their booking pages, a new one is added by its link, and nothing asks
the address that refused."""

from __future__ import annotations

import ast
import json
from datetime import timedelta
from pathlib import Path

import pytest

import sync_catalogue
from config.store import load_catalogue
from monitor import catalogue
from monitor.checker import run_once, with_current_variants
from monitor.state import get_monitor_state, upsert_monitor
from platforms import access
from platforms.base import PlatformError
from tests.conftest import FakeResponse, build_payload
from tests.test_catalogue import _patch_provider
from tests.test_full_catalogue_sync import FILMS, advance, again, entry_of, record_of, site  # noqa: F401 - fixture

NOT_BY = access.CITY_LIST_NOT_BY


@pytest.fixture(autouse=True)
def off(monkeypatch, the_city_list_is_asked_for):
    monkeypatch.setattr(access, "CITY_LIST_VERIFIED", False)
    monkeypatch.setattr(access, "CITY_LIST_NOT_BY", NOT_BY)


def set_in_source(name):
    source = (Path(access.__file__)).read_text(encoding="utf-8")
    return [ast.literal_eval(n.value) for n in ast.parse(source).body if isinstance(n, ast.Assign)
            and getattr(n.targets[0], "id", "") == name]


def test_production_ships_with_it_off():
    assert set_in_source("CITY_LIST_VERIFIED") == [False]
    assert set_in_source("CITY_LIST_NOT_BY") == [("quickbook", "explore-api")]


@pytest.mark.parametrize("args", [[], ["--no-detail"], ["--probe"]])
def test_until_a_monitor_is_verified_the_catalogue_asks_nothing(monkeypatch, provider_factory, capsys, args):
    """...and what it stored stays. Only a film's link, given by hand, is read."""
    assert set_in_source("CATALOGUE_MAY_ASK") == [False]
    monkeypatch.setattr(access, "CATALOGUE_MAY_ASK", False)
    provider = provider_factory([build_payload(SHOWS, title="New Film")])
    _patch_provider(monkeypatch, provider)
    monkeypatch.setattr(sync_catalogue, "get_provider", lambda _p: provider)
    before = json.dumps(load_catalogue(), sort_keys=True)
    assert sync_catalogue.main(args) == sync_catalogue.INCOMPLETE
    assert provider.session.calls == [] and json.dumps(load_catalogue(), sort_keys=True) == before
    assert "NOT run" in capsys.readouterr().out
    assert sync_catalogue.main(["--add", LINK]) == 0 and len(provider.session.calls) == 1


def test_no_request_is_sent_for_it(provider_factory):
    provider = provider_factory([])
    with pytest.raises(PlatformError, match="Nothing was asked"):
        provider.list_movies("hyderabad")
    assert provider.session.calls == []


def test_switching_it_on_never_asks_the_address_that_refused(provider_factory, monkeypatch):
    """Else the first sync after that would meet the refusal again, and stop the monitors."""
    monkeypatch.setattr(access, "CITY_LIST_VERIFIED", True)
    provider = provider_factory([FakeResponse(200, text="<html></html>")] * 3)
    with pytest.raises(PlatformError):
        provider.list_movies("hyderabad")
    assert [c["url"] for c in provider.session.calls] == ["https://in.bookmyshow.com/explore/movies-hyderabad"]


def test_a_probe_asks_the_public_page_once(provider_factory, monkeypatch, capsys):
    provider = provider_factory([FakeResponse(200, text="<html></html>")])
    monkeypatch.setattr(sync_catalogue, "get_provider", lambda _p: provider)
    sync_catalogue.main(["--probe"])
    assert [c["url"].rsplit("/", 1)[-1] for c in provider.session.calls] == ["movies-hyderabad"]


def test_a_sync_of_the_list_alone_sends_nothing(monkeypatch, capsys):
    monkeypatch.setattr(sync_catalogue, "sync_region", lambda *a, **k: pytest.fail("a sync began"))
    assert sync_catalogue.main(["--no-detail"]) == sync_catalogue.INCOMPLETE


def test_a_monitor_checks_its_booking_page_and_nothing_else(make_monitor, provider_factory, monkeypatch, later):
    watch = make_monitor()
    upsert_monitor(watch, mirror=False)
    provider = provider_factory([build_payload([])] * 3)
    monkeypatch.setattr("monitor.checker.get_provider", lambda slug: provider)
    run_once(at=later(0), force=True, mirror=False, notifier=lambda m, c: None)
    assert provider.session.calls and all("/buytickets/" in c["url"] for c in provider.session.calls)
    assert get_monitor_state(watch.id).check_count == 1


# ── the films that are known ──────────────────────────────────────────────
@pytest.fixture
def known(site, monkeypatch):  # noqa: F811
    """A city that was read in full before the list was refused."""
    with monkeypatch.context() as patch:
        patch.setattr(access, "CITY_LIST_VERIFIED", True)
        patch.setattr(access, "CITY_LIST_NOT_BY", ())
        assert sync_catalogue.main([]) == 0
    again(site)
    return site


def test_known_films_are_refreshed_a_few_at_a_time_and_never_called_complete(known, monkeypatch, capsys):
    before = json.dumps(load_catalogue()["movies"], sort_keys=True)
    advance(monkeypatch, 7)
    assert sync_catalogue.main([]) == sync_catalogue.INCOMPLETE
    assert len(known.asked) == catalogue.KNOWN_FILMS_REQUESTS
    record = load_catalogue()["sync"]["hyderabad"]
    assert record["status"] == "PARTIAL" and record["outcome"] == "incomplete" and record["percent"] < 100
    assert "New films are not found by themselves" in record["message"]
    assert "too short" not in record["message"]
    assert len(catalogue.list_entries("hyderabad")) == FILMS and len(before) > 1000      # none lost
    # The next run goes on; it does not begin again with the same films.
    first = list(known.asked)
    again(known)
    advance(monkeypatch, 6)
    sync_catalogue.main([])
    assert len(known.asked) == catalogue.KNOWN_FILMS_REQUESTS and not set(first) & set(known.asked)


def test_all_known_films_read_is_still_not_complete(known, monkeypatch):
    """Nobody knows which films are missing."""
    monkeypatch.setattr(catalogue, "KNOWN_FILMS_REQUESTS", 10_000)
    advance(monkeypatch, 7)
    result = catalogue.sync_region("hyderabad", mirror=False)
    assert result["report"].read == result["report"].required and not result["complete"]
    assert result["report"].percent == 99


def test_a_refusal_leaves_the_catalogue_as_it_was(known, monkeypatch):
    before = json.dumps(load_catalogue()["movies"], sort_keys=True)
    advance(monkeypatch, 1)
    monkeypatch.setattr(known, "get", lambda *a, **k: FakeResponse(403, text="no"))
    assert sync_catalogue.main([]) == sync_catalogue.INCOMPLETE
    assert json.dumps(load_catalogue()["movies"], sort_keys=True) == before


def test_no_film_known_is_an_error_not_an_empty_city(monkeypatch, provider_factory):
    provider = provider_factory([])
    _patch_provider(monkeypatch, provider)
    result = catalogue.sync_region("hyderabad", mirror=False)
    assert not result["ok"] and provider.session.calls == []


# ── a new film, by its link ───────────────────────────────────────────────
LINK = "https://in.bookmyshow.com/movies/hyderabad/new-film/buytickets/ET00600001"
SHOWS = [{"venue_code": "ALUC", "venue_name": "ALLU Cinemas", "area": "Kokapet", "time": "07:30 PM", "time_code": "1930",
          "date": "20260925", "fmt": "DOLBY CINEMA", "status": "3"}]


@pytest.fixture
def adding(provider_factory, monkeypatch):
    def add(link, *answers):
        provider = provider_factory(list(answers))
        _patch_provider(monkeypatch, provider)
        code = sync_catalogue.main(["--add", link])
        return code, [c["url"] for c in provider.session.calls]
    return add


@pytest.mark.parametrize("link", [LINK, LINK + "/20260925", LINK + "?utm=1", "https://in.bookmyshow.com/movies/hyderabad/new-film/ET00600001"])
def test_a_film_is_added_by_its_link_with_one_request(adding, link):
    code, urls = adding(link, build_payload(SHOWS, title="New Film"))
    assert code == 0 and urls == [LINK]
    entry = catalogue.find_entry("bookmyshow:ET00600001")
    movie = catalogue.movie_from_entry(entry)
    assert (movie.title, movie.language, movie.source_url) == ("New Film", "English", LINK)
    assert [v.name for v in catalogue.venues_from_entry(entry)] == ["ALLU Cinemas"]
    from ui import catalogue_view as cv
    assert "New Film" in " ".join(m.title for m in cv.view("hyderabad").movies)


def test_a_new_version_of_a_known_film_joins_it_and_its_watches(adding, make_monitor):
    adding(LINK, build_payload(SHOWS, title="New Film"))
    watched = catalogue.movie_from_entry(catalogue.find_entry("bookmyshow:ET00600001"))
    assert adding(LINK.replace("600001", "600002"), build_payload(SHOWS, title="New Film"))[0] == 0
    assert len(catalogue.list_entries("hyderabad")) == 1
    assert with_current_variants(watched).variant_codes == ("ET00600002",)
    # Known now: asked for a second time it costs nothing.
    assert adding(LINK.replace("600001", "600002")) == (0, [])


def test_another_language_is_a_film_of_its_own(adding):
    adding(LINK, build_payload(SHOWS, title="New Film"))
    telugu = json.loads(json.dumps(build_payload(SHOWS, title="New Film")).replace("English", "Telugu"))
    adding(LINK.replace("600001", "600003"), telugu)
    assert {catalogue.movie_from_entry(e).language for e in catalogue.list_entries("hyderabad")} == {"English", "Telugu"}


@pytest.mark.parametrize("link", ["", "new film", "https://example.com/movies/hyderabad/x/buytickets/ET00600001",
                                  "https://in.bookmyshow.com.example.com/movies/hyderabad/x/ET00600001",
                                  "https://in.bookmyshow.com/movies/chennai/x/buytickets/ET00600001",
                                  "https://in.bookmyshow.com/explore/movies-hyderabad", "ET00600001; rm -rf /",
                                  "http://in.bookmyshow.com/movies/hyderabad/x/buytickets/ET00600001"])
def test_what_is_no_link_of_a_film_here_is_refused_before_any_request(link):
    with pytest.raises(PlatformError):
        catalogue.link_parts(link)


def test_a_page_that_cannot_be_read_adds_nothing(adding):
    assert adding(LINK, FakeResponse(200, text="<html>__INITIAL_STATE__</html>"))[0] == 1
    assert not catalogue.list_entries("hyderabad")


def test_an_upcoming_film_added_by_link_is_kept_until_it_is_released(adding, monkeypatch, provider_factory):
    """No date is on sale yet. That is no reason to take it off again."""
    from tests import conftest

    adding(LINK, build_payload([], title="New Film", bookable_dates=()))
    monkeypatch.setattr(conftest, "SUITE_NOW", conftest.SUITE_NOW + timedelta(hours=7))
    _patch_provider(monkeypatch, provider_factory([build_payload([], title="New Film", bookable_dates=())] * 3))
    catalogue.sync_region("hyderabad", mirror=False)
    assert catalogue.find_entry("bookmyshow:ET00600001") is not None


def test_only_the_administrator_adds_a_film(monkeypatch):
    from monitor import dispatch

    sent = []
    monkeypatch.setattr(dispatch.store, "dispatch_workflow", lambda *a: sent.append(a) or (True, ""))
    monkeypatch.setattr(dispatch, "_scope", lambda: type("S", (), {"admin": False})())
    with pytest.raises(dispatch.DispatchNotAllowed):
        dispatch.add_film(LINK)
    monkeypatch.setattr(dispatch, "_scope", lambda: type("S", (), {"admin": True})())
    assert not dispatch.add_film("nonsense")[0] and not sent
    assert dispatch.add_film(LINK + "/20260925?x=$(id)")[0]
    assert sent == [("catalogue-sync.yml", {"link": LINK})]


def test_the_field_for_a_link_is_in_engine_control_and_nowhere_else(monkeypatch):
    """The wizard never asks for a link (``test_app``). While films are not
    listed, the administrator's Engine Control does."""
    from tests.test_app import run, text

    assert "not found by themselves" in text(run("Engine Control"))
    for page in ("Home", "My Monitors", "History", "Settings"):
        assert not [w for w in run(page).text_input if w.key == "add_film_link"]
    app, sent = run("Engine Control"), []
    monkeypatch.setattr("monitor.dispatch.store.dispatch_workflow", lambda *a: sent.append(a) or (True, ""))
    app.text_input(key="add_film_link").set_value(LINK)
    next(b for b in app.button if b.label == "Add film").click().run()
    assert not app.exception and sent == [("catalogue-sync.yml", {"link": LINK})]
    monkeypatch.setattr(access, "CITY_LIST_VERIFIED", True)
    assert not [w for w in run("Engine Control").text_input if w.key == "add_film_link"]


def test_an_ordinary_account_is_not_offered_it(signed_in):
    from tests.test_app import run

    signed_in.admin = False
    for page in ("Settings", "Engine Control"):
        assert not [w for w in run(page).text_input if w.key == "add_film_link"]
