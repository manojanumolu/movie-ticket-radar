"""How much of the catalogue the scheduled sync can keep fresh.

The real sync, planner, adapter and request ledger run over virtual days
against a synthetic BookMyShow. Nothing leaves the test. By default one short
scenario runs, as a regression test. All of them, over seven days, print the
rows of the capacity table in docs/TICKET_RADAR_COMPLETE_RECOVERY_REPORT.md:

    CATALOGUE_CAPACITY=1 PYTHONHASHSEED=1 python -m pytest -q -s tests/test_catalogue_capacity_table.py

For another revision's rows, copy this file into a worktree of it: it uses
only names both releases have.
"""

from __future__ import annotations

import json
import os
import random
import statistics
from dataclasses import replace
from datetime import timedelta

import pytest

import tests.conftest as suite
from config.timezone import parse_iso
from monitor import allowance, catalogue, ratelimit
from platforms.bookmyshow import BookMyShowProvider
from tests.conftest import FakeResponse, build_payload
from tests.test_catalogue import _patch_provider
from tests.test_catalogue_rate_limit import films

FRESH = timedelta(hours=30)
LABELS = ("Dolby Cinema 3D", "4DX 3D", "3D", "EPIQ", "IMAX 3D", "HDR By Barco")
#: When GitHub really started the worker, in hours, over the seven days to
#: 24 December 2026, 20:06 UTC (from the workflow's run list).
OBSERVED = (
    3.00, 5.61, 6.03, 11.97, 17.76, 18.78, 23.19, 23.22, 26.76, 29.51, 29.63, 34.10, 34.86, 36.54, 38.16,
    40.81, 41.13, 42.60, 43.47, 45.28, 45.56, 46.78, 48.26, 50.92, 51.08, 51.76, 53.75, 56.91, 59.06, 64.19,
    65.11, 69.62, 70.28, 71.22, 72.63, 75.47, 75.75, 76.28, 78.62, 81.59, 83.15, 85.58, 91.28, 95.32, 98.92,
    101.56, 106.64, 107.42, 107.81, 115.27, 120.78, 121.84, 124.72, 126.24, 127.22, 130.51, 135.38, 138.16,
    142.89, 143.49, 143.86, 147.81, 148.27, 149.35, 151.83, 156.76, 158.22, 158.96, 165.16, 165.53, 168.00)
SCENARIOS = {
    "28 films, observed runs": {},
    "28 films, all 12 slots": {"runs": "slots"},
    "12 slots, one 5-minute monitor": {"runs": "slots", "room": 8},
    "12 slots, monitors use everything": {"runs": "slots", "room": 0},
    "12 slots, every date opens at midnight": {"runs": "slots", "opens": "midnight"},
    "60 films, every date opens at midnight": {"runs": "slots", "films": 60, "opens": "midnight"},
    "60 films, 12 slots": {"runs": "slots", "films": 60},
    "100 films, 12 slots": {"runs": "slots", "films": 100},
    "12 films with 6 events each": {"films": 12, "siblings": (5,)},
    "28 single-event films": {"siblings": (0,)},
    "one request in ten fails": {"fail": 0.1},
    "BookMyShow refuses after 12": {"limit": 12},
}


class City:
    """Synthetic BookMyShow: refuses a run's request after ``limit``."""

    def __init__(self, movies, limit, fail):
        self.movies, self.limit, self.fail, self.rng = movies, limit, fail, random.Random(7)
        self.on_sale: dict[str, list[str]] = {}
        self.answered: dict = {}
        self.sent = self.this_run = self.refused = 0
        self.real = BookMyShowProvider(session=self, sleeper=lambda _s: None)
        self._sleep = lambda _s: None

    def get(self, url, headers=None, params=None, timeout=None):
        self.sent, self.this_run = self.sent + 1, self.this_run + 1
        if self.this_run > self.limit:
            self.refused += 1
            return FakeResponse(429)
        if self.rng.random() < self.fail:
            return FakeResponse(503)
        code, asked = params["eventCode"], params["dateCode"]
        dates = self.on_sale[code]
        day = asked if asked in dates else min(dates, default="")
        self.answered[(code, day)] = catalogue.now_ist()
        shows = []
        for n in range(3 if day else 0):
            venue = hash((code, day, n)) % 60
            shows.append({"venue_code": f"V{venue:02d}", "venue_name": f"T{venue}", "area": "H", "time": "11:30 PM",
                          "time_code": "2330", "date": day, "status": "3", "session_id": f"{code}{day}{n}"})
        return FakeResponse(200, build_payload(shows, bookable_dates=tuple(sorted(dates)), closed_dates=()))

    def list_movies(self, _slug):
        return list(self.movies)

    def fetch(self, movie, dates=None):
        return self.real.fetch(movie, dates)


def simulate(make_monitor, monkeypatch, tmp_path, *, days, films_=28, siblings=(0, 0, 0, 1, 0, 0, 2, 0, 1, 6),
             runs="observed", room=None, limit=20, fail=0.0, opens="spread", settle=48):
    base, start = films(make_monitor, 1)[0], suite.SUITE_NOW
    movies = [replace(base, event_code=f"ET0070{i:04d}", title=f"F{i}", variants=tuple(
        (f"ET8{i:03d}{k:04d}", LABELS[k]) for k in range(siblings[i % len(siblings)]))) for i in range(films_)]
    city = City(movies, limit, fail)
    _patch_provider(monkeypatch, city)
    times = OBSERVED if runs == "observed" else [2 * k + 0.3 for k in range(12 * days)]
    rows, last, held = [], -9.0, -1.0
    for t in (t for t in times if t < days * 24):
        if int(t // 2) == int(last // 2) or t - last < 0.75 or t < held:
            continue                              # one sync a slot, 45 minutes apart, none in a cooldown
        last = t
        monkeypatch.setattr(suite, "SUITE_NOW", start + timedelta(hours=t))
        now = catalogue.now_ist()
        for i, movie in enumerate(movies):
            # Today and, one to three days ahead, a last date that opens at the
            # film's own hour — or, for ``opens="midnight"``, all at once.
            ahead = 1 + i % 3 - (opens == "spread" and now.hour < i * 7 % 24)
            dates = [(now + timedelta(days=k)).strftime("%Y%m%d") for k in range(ahead + 1)]
            city.on_sale.update(dict.fromkeys((movie.event_code, *movie.variant_codes), dates))
        ratelimit.reset_memory()
        ratelimit.install().virtual_sleep = True
        monkeypatch.setenv(allowance.LEDGER_ENV, str(tmp_path / f"ledger{len(rows)}.json"))
        allowance.expect(lambda _seen: [] if room is None else [(now, allowance.CAP - room)], now)
        city.this_run, refused = 0, city.refused
        catalogue.sync_region("hyderabad", budgeted=True)
        if city.refused > refused:
            held = t + 24
        near = now.strftime("%Y%m%d")
        stored = {catalogue.movie_from_entry(e).id: e for e in catalogue.load_catalogue()["movies"]}
        row = {"t": t, "never": 0, "stale": 0, "false": 0, "holes": 0, "parts": 0}
        for movie in movies:
            codes, entry = (movie.event_code, *movie.variant_codes), stored.get(movie.id) or {}
            old = any(now - city.answered.get((c, near), now - 2 * FRESH) > FRESH for c in codes)
            read_at = parse_iso(entry.get("resolved_at"))
            claims = (read_at and now - read_at <= FRESH and entry.get("venues")
                      and not (entry.get("detail_incomplete") or entry.get("detail_stale")))
            parts = [(c, d) for c in codes for d in city.on_sale[c]]
            row["never"] += not entry.get("venues")
            row["stale"] += old
            row["false"] += bool(claims and old)
            row["parts"] += len(parts)
            row["holes"] += sum(now - city.answered.get(p, now - 2 * FRESH) > FRESH for p in parts)
        rows.append(row)
    late = [r for r in rows if r["t"] > settle]
    return {"runs": len(rows), "requests": city.sent, "refusals": city.refused,
            "hours_to_every_film": next((round(r["t"], 1) for r in rows if not r["never"]), None),
            "reads_in_a_full_pass": rows[-1]["parts"],
            "nearest_date_missing_mean": round(statistics.mean(r["stale"] for r in late), 1),
            "nearest_date_missing_max": max(r["stale"] for r in late),
            "wrongly_fresh_mean": round(statistics.mean(r["false"] for r in late), 1),
            "covered_percent": round(100 - 100 * statistics.mean(r["holes"] / r["parts"] for r in late))}


def test_every_film_is_known_the_same_day_and_none_is_wrongly_fresh(make_monitor, monkeypatch, tmp_path):
    result = simulate(make_monitor, monkeypatch, tmp_path, days=3, settle=24)
    assert result["hours_to_every_film"] <= 12, result
    assert result["wrongly_fresh_mean"] == 0 and result["refusals"] == 0, result
    assert result["requests"] <= allowance.CAP * result["runs"], result
    assert result["nearest_date_missing_mean"] <= 3, result


@pytest.mark.skipif(not os.environ.get("CATALOGUE_CAPACITY"), reason="the full table: set CATALOGUE_CAPACITY=1")
@pytest.mark.parametrize("name", SCENARIOS)
def test_capacity_table(make_monitor, monkeypatch, tmp_path, capsys, name):
    options = dict(SCENARIOS[name])
    options["films_"] = options.pop("films", 28)
    result = simulate(make_monitor, monkeypatch, tmp_path, days=7, **options)
    with capsys.disabled():
        print(f"\nCAPACITY {name}: {json.dumps(result)}")
