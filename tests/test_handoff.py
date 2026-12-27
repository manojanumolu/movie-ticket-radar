"""One answer for everybody it answers: watches of one film, the catalogue's
sync, the pages. Fresh stays fresh, old stays old, partial stays partial, and
nothing gets past the gate. Offline."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

import tests.conftest as suite
from config.timezone import now_ist, parse_iso
from explorer import snapshot as pages
from monitor import catalogue, checker, handoff, ratelimit, reads
from monitor.models import Availability, Monitor, TheatreTarget
from monitor.state import MonitorState, load_state, upsert_monitor
from platforms.bookmyshow import BookMyShowProvider
from tests.conftest import FakeResponse, build_payload
from tests.test_catalogue_rate_limit import films
from tests.test_event_reads import DAY, MAIN, NAMES, NEXT, city, film, run, show, watch  # noqa: F401 - a fixture
from tools import bms_requests

ALLU = TheatreTarget("ALUC", "Allu Cinemas", "Kokapet", "Dolby Cinema")


@pytest.fixture(autouse=True)
def folder(tmp_path, monkeypatch):
    monkeypatch.setenv(handoff.FOLDER_ENV, str(tmp_path / "answers"))
    return tmp_path / "answers"


def later(monkeypatch, **by):
    monkeypatch.setattr(suite, "SUITE_NOW", suite.SUITE_NOW + timedelta(**by))


# ── within a tick ──────────────────────────────────────────────────────────
def test_watches_with_dates_in_common_ask_for_them_once(city):  # noqa: F811
    watch(city, "a", dates=(DAY,))
    watch(city, "b", dates=(DAY, NEXT))
    watch(city, "c", dates=(NEXT,))
    run(city, 1, minutes=21)
    asked = [(at, code, day) for at, code, day in city.asked]
    assert len(asked) == len(set(asked))                       # no event and date twice at one moment
    state = load_state()
    assert [state[n].check_count for n in "abc"] == [5, 5, 5]  # and nobody waits for room
    assert min(state[n].success_count for n in "abc") >= 3     # fourteen parts take a moment to be read first


def test_a_shared_answer_serves_every_watch_as_its_own(city):  # noqa: F811
    from tests.test_event_reads import DOLBY

    watch(city, "a", dates=(DAY,))
    watch(city, "b", dates=(DAY, NEXT))
    city.shows[DOLBY] = [show()]
    run(city, 1, minutes=2)
    assert {(m, times) for _, m, _, times in city.mails} == {("a", ("09:30 AM",)), ("b", ("09:30 AM",))}


class Site:
    def __init__(self, answer):
        self.answer, self.asked = answer, 0

    def get(self, *_a, **_k):
        self.asked += 1
        return self.answer


def ask(site, tick, movie=None):
    provider = BookMyShowProvider(session=site, sleeper=lambda _s: None)
    provider.tick = tick
    return provider.fetch(movie or film(names=()), [DAY])


def test_an_answer_is_shared_for_two_minutes_and_not_longer(monkeypatch):
    tick, site = handoff.Tick(), Site(FakeResponse(200, build_payload([show()])))
    ask(site, tick), ask(site, tick)
    assert (site.asked, tick.saved) == (1, 1)
    later(monkeypatch, minutes=2, seconds=1)
    ask(site, tick)
    assert site.asked == 2
    ask(site, handoff.Tick())                                  # another tick shares nothing
    assert site.asked == 3


@pytest.mark.parametrize("bad", [FakeResponse(503), FakeResponse(403), FakeResponse(200, {"x": 1}),
                                 FakeResponse(200, None, text="<title>Access Denied</title>")])
def test_what_is_no_answer_is_not_passed_on(bad):
    tick = handoff.Tick()
    with pytest.raises(Exception):
        ask(Site(bad), tick)
    assert not tick.has("hyderabad", MAIN, DAY)


def test_outside_a_worker_nothing_is_kept_or_shared(monkeypatch, folder):
    monkeypatch.setenv(handoff.FOLDER_ENV, "off")
    site = Site(FakeResponse(200, build_payload([show()])))
    ask(site, None), ask(site, None)
    assert site.asked == 2 and not folder.exists()
    monkeypatch.delenv(handoff.FOLDER_ENV)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    assert handoff.folder() is None


# ── from the watches to the catalogue ──────────────────────────────────────
TODAY = "20260925"


@pytest.fixture
def world(make_monitor, monkeypatch):
    """Two films of the city; the second has a 4DX event."""
    a, b = films(make_monitor, 2)
    b = replace(b, variants=(("ET00999901", "4DX 3D"),))

    class City:
        base_dimensions: dict = {}
        listed, asked = 0, []

        def __init__(self):
            self.asked = []
            self.real = BookMyShowProvider(session=self, sleeper=lambda _s: None)

        def list_movies(self, _slug):
            self.listed += 1
            return [a, b]

        def get(self, _url, headers=None, params=None, timeout=None):
            self.asked.append((params["eventCode"], params["dateCode"]))
            return FakeResponse(200, build_payload([show("2330", date=params["dateCode"] or TODAY)],
                                                   bookable_dates=(TODAY, DAY), closed_dates=()))

        def fetch(self, movie, dates=None):
            return self.real.fetch(movie, dates)
    it = City()
    it.a, it.b = a, b
    monkeypatch.setattr(catalogue, "get_provider", lambda _p: it)
    return it


def read_by_a_watch(world, movie, days, tick=None):
    world.real.tick = tick or handoff.Tick()
    world.real.fetch(movie, days)
    world.real.tick = None
    asked, world.asked = world.asked, []
    return asked


def parts(movie):
    rec = pages.load()["movies"].get(movie.id) or {}
    return {k: p["read_at"] for k, p in (rec.get("parts") or {}).items() if p.get("read_at")}


def suite_data():
    from config import store

    return store.DATA_DIR


def test_an_empty_listing_is_not_passed_on():
    handoff.keep_listing("hyderabad", [], {}, now_ist())
    assert handoff.listing("hyderabad") is None


# ── the sync's turn ────────────────────────────────────────────────────────
# ── the planner ────────────────────────────────────────────────────────────
def _record(group, at, minutes):
    """All of the film's events were last read ``minutes`` ago."""
    return {reads.film_key(group): {"read": {c: (at - timedelta(minutes=minutes)).isoformat()
                                             for c in (MAIN, *(c for c, _ in NAMES))}}}


def test_the_catalogue_is_parsed_once_while_it_does_not_change(world, monkeypatch):
    from config import store

    catalogue.sync_region("hyderabad")
    parsed, real = [], store.read_json
    monkeypatch.setattr(store, "read_json", lambda p: parsed.append(p) or real(p))
    alone = replace(world.b, variants=())
    assert {checker.with_current_variants(alone).variants for _ in range(30)} == {(("ET00999901", "4DX 3D"),)}
    assert len(parsed) == 1
    data = store.load_catalogue()
    next(e for e in data["movies"] if e["movie"]["event_code"] == alone.event_code)["movie"]["variants"].append(
        ["ET00999902", "IMAX 3D"])
    store.save_catalogue(data, mirror=False)
    assert checker.with_current_variants(alone).variant_codes == ("ET00999901", "ET00999902")       # seen at once


# ── the runner's last act ──────────────────────────────────────────────────
from tests.test_bms_requests import World, template  # noqa: E402,F401 - a fixture


# ── what the card says ─────────────────────────────────────────────────────
def test_a_check_answered_in_part_is_called_that_and_no_connection_problem(make_monitor, monkeypatch, at):
    from monitor.models import ReadFailure
    from ui import components as C
    from ui import detail

    monitor = make_monitor(interval=5, until=at + timedelta(days=1))
    for why in (reads.UNREAD, "HTTP 503"):
        state = MonitorState(last_check_at=at, last_success_at=at - timedelta(minutes=5), check_count=2, success_count=1,
                             consecutive_errors=1, last_error_kind="ERROR",
                             last_error=checker.describe_failures([ReadFailure("ET1", DAY, why)]))
        assert C.phase_for(monitor, state, at=at).label == "PARTLY CHECKED"
        note = C._note(monitor, state, C.phase_for(monitor, state, at=at), at)
        assert "answered in part" in note and "Connection problem" not in note and "not a \"no tickets\" answer" in note
        assert "Read in part" in detail.checks_now(monitor, state, at)[0]
        assert C.problems_for(monitor, state, at=at) == []
    state.last_error = "Could not reach BookMyShow after 3 attempts"
    assert C.phase_for(monitor, state, at=at).key == "error"
    state.targets[monitor.targets[0].key] = state.target(monitor.targets[0].key)
    state.targets[monitor.targets[0].key].availability = Availability.AVAILABLE
    state.last_error = checker.describe_failures([ReadFailure("ET1", DAY, reads.UNREAD)])
    # Found earlier, and not said again by the last check: last seen, not on sale now.
    assert C.phase_for(monitor, state, at=at).key == "partial" and C.live_target_keys(monitor, state, at) == []
