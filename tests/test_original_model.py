"""The original product, September 2026: a catalogue read again about every
six hours, beside watches that keep their own interval whatever it does, and
nothing already read lost on the way. Offline: a synthetic BookMyShow and, for
the stored records, a copy of the repository's own ``data/``."""

from __future__ import annotations

import json
import shutil
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import requests

import tests.conftest as suite
import tests.test_scheduling_benchmark as bench
from config import store
from config.timezone import IST
from explorer import snapshot as snap
from monitor import admission, allowance, catalogue, refresh
from monitor.admission import Verdict
from tests.conftest import FakeResponse, build_payload
from tests.test_admission import estimate_of, judged, one
from tests.test_catalogue import _patch_provider
from tests.test_catalogue_incremental import World, film, record, show, sync
from tests.test_catalogue_rate_limit import advance
from tools import catalogue_due
from ui import catalogue_health, catalogue_view

ROOT = Path(__file__).resolve().parent.parent
TODAY, D1, D2 = "20260925", "20260926", "20260927"


# ── six hours ─────────────────────────────────────────────────────────────
def simulated(make_monitor, monkeypatch, tmp_path, watches, days):
    monkeypatch.setattr(bench, "FRESH", timedelta(hours=6))          # the goal, not what may still be shown
    return bench.simulate(make_monitor, monkeypatch, tmp_path, days=days, tickets=False, watches=watches)


def test_the_catalogue_is_read_again_within_six_hours(make_monitor, monkeypatch, tmp_path):
    """28 films, about 110 listings. With the 12 to 30 hours that were aimed
    at in December a third of them was that recent."""
    result = simulated(make_monitor, monkeypatch, tmp_path, [], .8)
    assert result["fresh_percent"] >= 85 and result["films_never_read"] == 0
    assert result["in_10"] <= 18 and result["in_30"] <= 36 and result["at_once"] == 1


def test_a_five_minute_watch_keeps_every_check_beside_it(make_monitor, monkeypatch, tmp_path):
    """A film with seven versions on three dates: the most one watch asked for."""
    result = simulated(make_monitor, monkeypatch, tmp_path, [(9, 0, 5, 0, 3)], .6)
    assert result["checks"] == 173 and result["longest_gap"] == [5]    # one every five minutes, none late
    assert result["longest_without_full_answer"][0] <= 15
    assert result["fresh_percent"] >= 45                               # and the catalogue is not given up
    assert result["in_10"] <= 18 and result["in_30"] <= 36


def test_a_pass_goes_on_in_the_next_run_while_part_of_it_is_due(tmp_path):
    path = tmp_path / "catalogue.json"
    now = datetime(2026, 12, 27, 13, 50, tzinfo=IST)

    def due(minutes, **last):
        path.write_text(json.dumps({"sync": {"hyderabad": {
            "status": "OK", "outcome": "complete", "at": (now - timedelta(minutes=minutes)).isoformat(), **last}}}))
        return catalogue_due.is_due(path, "schedule", now)[0]
    assert due(26, parts_waiting=40) and not due(24, parts_waiting=40)
    assert not due(26, parts_waiting=0) and not due(26)                # its slot is synced
    assert not due(26, parts_waiting=40, outcome="incomplete")         # refused or failed: as before
    # Room ran out beside watches: soon again, unless they need nearly all of it.
    assert due(26, outcome="incomplete", outcome_why="no room", requests_sent=11)
    assert not due(44, outcome="incomplete", outcome_why="no room", requests_sent=2)
    # A refusal's own pause is not cut short by what is still due.
    assert not due(60, parts_waiting=40, rate_limited_at=(now - timedelta(minutes=60)).isoformat())


def test_a_run_sends_more_than_one_burst_but_no_larger_burst():
    assert catalogue.BUDGET_MAX == 36 and allowance.CAP == 18
    assert dict(allowance.LIMITS) == {timedelta(minutes=10): 18, timedelta(minutes=30): 36}


def test_what_a_refusal_taught_ends_after_days_without_another(make_monitor, monkeypatch):
    a = film(make_monitor)
    world = World([a], {a.event_code: {D1: [show("AMB", D1)]}})
    for days, ceiling in ((1, 18), (4, None)):
        at = catalogue.now_ist()
        catalogue._record_sync("hyderabad", catalogue.SyncStatus.OK, "", mirror=False, extra={
            "request_budget": 18, "request_ceiling": 18, "rate_limited_at": (at - timedelta(days=days)).isoformat()})
        sync(world, monkeypatch)
        assert catalogue._sync_record("hyderabad").get("request_ceiling") == ceiling


def test_beside_watches_the_sync_takes_its_share_and_no_more(monkeypatch, tmp_path):
    monkeypatch.setenv(allowance.LEDGER_ENV, str(tmp_path / "ledger.json"))
    now = datetime(2026, 12, 27, 12, 0, tzinfo=IST)

    def sent_by_sync(at):
        n = 0
        while allowance.spend(allowance.SYNC, at) is None:
            n += 1
        return n
    allowance.expect(lambda _seen: [(now + timedelta(minutes=15), 1)], now)
    assert allowance.watched(now)
    assert sent_by_sync(now) == 9 and sent_by_sync(now + timedelta(minutes=11)) == 3      # 9 in ten minutes, 12 in thirty
    # A new watch of a film with seven versions reads them all at once.
    assert all(allowance.spend(allowance.MONITOR, now + timedelta(minutes=12)) is None for _ in range(7))
    (tmp_path / "ledger.json").unlink()
    allowance.expect(lambda _seen: [], now)
    assert not allowance.watched(now) and sent_by_sync(now) == 18      # nobody waits: all of it


# ── monitors do not depend on the catalogue ───────────────────────────────
@pytest.mark.parametrize("parts", [None, 0, 110, 100_000])
def test_a_watch_is_never_judged_by_what_the_catalogue_gets(at, parts):
    seen = judged(at, [], one(at, 1, events=6), catalogue_parts=parts)
    assert seen.verdict is Verdict.SUPPORTED and not seen.asks
    assert not any("lists of theatres" in why for why in seen.why)
    for sync_room in (20.0, .5, 0.0):
        assert admission.judge(estimate_of(sync=sync_room))[0] is Verdict.SUPPORTED


def test_the_watches_that_worked_in_november_are_supported(at):
    """The two that ran together at five minutes from 23 to 25 November: one
    screen, and five screens of the same film."""
    first = one(at, 1, events=6)
    both = replace(first, id="five", targets=[replace(first.targets[0], fmt=f) for f in (
        "Dolby Cinema", "4DX 3D", "EPIQ", "IMAX 3D", "HDR")])
    assert judged(at, [], first).verdict is judged(at, [first], both).verdict is Verdict.SUPPORTED


# ── nothing already read is lost ──────────────────────────────────────────
def stored_copy(monkeypatch):
    """The repository's own catalogue, in this test's data directory, on the
    day after it was last read."""
    for name in ("catalogue.json", "showtimes.json"):
        shutil.copy(ROOT / "data" / name, store.DATA_DIR / name)
    data = snap.load()
    newest = max(datetime.fromisoformat(p["read_at"]) for r in data["movies"].values() for p in r["parts"].values()
                 if p.get("read_at"))
    monkeypatch.setattr(suite, "SUITE_NOW", newest + timedelta(hours=8))
    return data


@pytest.mark.parametrize("ending", ["refused", "network", "killed"])
def test_an_interrupted_sync_keeps_every_stored_record(monkeypatch, ending):
    before = stored_copy(monkeypatch)
    entries = catalogue.list_entries("hyderabad")
    movies = [catalogue.movie_from_entry(e) for e in entries]
    today = suite.SUITE_NOW.strftime("%Y%m%d")
    world = World(movies, {})

    def get(_url, headers=None, params=None, timeout=None):
        world.calls.append((params["eventCode"], params["dateCode"]))
        if len(world.calls) > 3:
            if ending == "refused":
                return FakeResponse(429, headers={"Retry-After": "86400"})
            if ending == "killed":
                raise KeyboardInterrupt
            raise requests.ConnectionError("synthetic")
        day = max(params["dateCode"], today)
        return FakeResponse(200, build_payload([show("NEWX", day)], bookable_dates=(day,), closed_dates=()))
    world.get = get
    _patch_provider(monkeypatch, world)
    if ending == "killed":
        with pytest.raises(KeyboardInterrupt):
            catalogue.sync_region("hyderabad", budgeted=True)
    else:
        assert catalogue.sync_region("hyderabad", budgeted=True)["complete"] is False
    after = snap.load()["movies"]
    asked = {code for code, _ in world.calls[:3]}
    assert set(after) == set(before["movies"]) and len(asked) >= 1
    for movie in movies:
        if asked.isdisjoint({movie.event_code, *movie.variant_codes}):
            old, new = before["movies"][movie.id], after[movie.id]
            upcoming = [r[:8] for r in old["shows"] if r[1] >= today]
            assert [r[:8] for r in new["shows"] if r[1] >= today] == upcoming
            for key, part in old["parts"].items():                     # and no older read passes for a new one
                if key in new["parts"] and part.get("read_at"):
                    assert new["parts"][key]["read_at"] == part["read_at"]
            entry = next(e for e in catalogue.list_entries("hyderabad") if e["movie"]["event_code"] == movie.event_code)
            assert {r[0] for r in upcoming} <= {v["code"] for v in entry["venues"]}      # every theatre still showing it


def test_the_next_sync_goes_on_where_an_interrupted_one_stopped(make_monitor, monkeypatch):
    movies = [film(make_monitor, i) for i in range(5)]
    world = World(movies, {m.event_code: {D1: [show("AMB", D1)]} for m in movies})
    world.override[3] = FakeResponse(429)
    sync(world, monkeypatch)
    kept = [record(m)["shows"] for m in movies[:2]]
    world.override.clear()
    advance(monkeypatch, 3)
    sync(world, monkeypatch)
    assert [code for code, _ in world.calls] == [m.event_code for m in movies[2:]]
    assert [record(m)["shows"] for m in movies[:2]] == kept and all(record(m)["shows"] for m in movies)


# ── the pages say how old it is ───────────────────────────────────────────
def test_the_stored_catalogue_is_shown_with_its_real_age(monkeypatch):
    stored_copy(monkeypatch)
    catalogue_view.view.clear() if hasattr(catalogue_view.view, "clear") else None
    view = catalogue_view.view("hyderabad")
    now = catalogue_health.health(view)
    assert now.films == 28 and now.recent == 0                         # eight hours after the last read
    assert catalogue_health.goal_line(now)[0] == "info" and "0 of" in catalogue_health.goal_line(now)[1]
    assert catalogue_health.listings_age(view) == ("neutral", "Updated 7h ago")           # the sync ended after its last read
    # Two days on nothing is called up to date, a film whose last show today
    # has begun included.
    monkeypatch.setattr(suite, "SUITE_NOW", (suite.SUITE_NOW + timedelta(days=2)).replace(hour=23, minute=55))
    late = catalogue_health.measure(view.entries, snap.load(), suite.SUITE_NOW)
    assert late.current == 0


def test_a_film_whose_shows_are_over_today_is_asked_for_its_next_dates(make_monitor, monkeypatch):
    a = film(make_monitor)
    world = World([a], {a.event_code: {TODAY: [show("AMB", TODAY, "2230")]}})
    sync(world, monkeypatch)
    monkeypatch.setattr(suite, "SUITE_NOW", suite.SUITE_NOW.replace(hour=23, minute=0))
    at = suite.SUITE_NOW
    rec = record(a)
    assert refresh.due(rec, a, at) == []                               # read an hour ago: nothing to learn
    old = {**rec, "events": {a.event_code: {**rec["events"][a.event_code], "at": (at - timedelta(hours=7)).isoformat()}},
           "parts": {k: {"read_at": (at - timedelta(hours=7)).isoformat()} for k in rec["parts"]}}
    assert [p.event for p in refresh.due(old, a, at)] == [a.event_code]
