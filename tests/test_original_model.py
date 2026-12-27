"""The original product, September 2026: a catalogue read again about every
six hours, beside watches that keep their own interval whatever it does, and
nothing already read lost on the way. Offline: a synthetic BookMyShow and, for
the stored records, a copy of the repository's own ``data/``."""

from __future__ import annotations

import shutil
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import requests

import tests.conftest as suite
from config import store
from explorer import snapshot as snap
from monitor import catalogue, refresh
from tests.conftest import FakeResponse, build_payload
from tests.test_catalogue import _patch_provider
from tests.test_catalogue_incremental import World, film, record, show, sync
from tests.test_catalogue_rate_limit import advance
from ui import catalogue_health, catalogue_view

ROOT = Path(__file__).resolve().parent.parent
TODAY, D1, D2 = "20260925", "20260926", "20260927"


# ── six hours ─────────────────────────────────────────────────────────────
# ── monitors do not depend on the catalogue ───────────────────────────────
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
            catalogue.sync_region("hyderabad")
    else:
        assert catalogue.sync_region("hyderabad")["complete"] is False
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
