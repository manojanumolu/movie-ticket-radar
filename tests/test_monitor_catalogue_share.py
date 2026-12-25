"""Monitors and the catalogue sync on one runner, over virtual days.

The real worker tick, planner, adapter, gate and request ledger run against a
synthetic BookMyShow: each run is one 50-minute segment with a tick a minute
and the sync beside it. Nothing leaves the test. By default one short check
runs. The whole table of docs/TICKET_RADAR_COMPLETE_RECOVERY_REPORT.md:

    MONITOR_SHARE=1 PYTHONHASHSEED=1 python -m pytest -q -s tests/test_monitor_catalogue_share.py

It uses only names commit 2225288 has, so it can be copied into a worktree of it.
"""

from __future__ import annotations

import json
import os
import statistics
from dataclasses import replace
from datetime import timedelta

import pytest

import tests.conftest as suite
from config.timezone import now_ist
from monitor import allowance, catalogue, checker, discovery, ratelimit
from monitor.models import TheatreTarget
from monitor.state import load_state, upsert_monitor
from tests.conftest import FakeResponse
from tests.test_catalogue import _patch_provider
from tests.test_catalogue_capacity_table import FRESH, LABELS, OBSERVED, City
from tests.test_catalogue_rate_limit import films

DOLBY = TheatreTarget("ALUC", "Allu Cinemas", "Kokapet", "Dolby Cinema")
LASER = replace(DOLBY, fmt="Laser 4K")
#: Film 0 has one event, film 9 seven (three of them other screens' only).
ONE, SEVEN = 0, 9
#: (film, theatre and format, minutes between checks, dates)
SCENARIOS = {
    "no monitor": {},
    "Dolby, one event": {"watches": [(ONE, DOLBY, 5, 1)]},
    "Dolby, seven events": {"watches": [(SEVEN, DOLBY, 5, 1)]},
    "mixed: Dolby seven events, two others": {"watches": [(SEVEN, DOLBY, 5, 1), (ONE, DOLBY, 5, 1), (3, LASER, 10, 1)]},
    "oversized watch alone": {"watches": [(SEVEN, LASER, 5, 3)]},
    "oversized beside Dolby, seven events": {"watches": [(SEVEN, LASER, 5, 3), (SEVEN, DOLBY, 5, 3)]},
    "Dolby, one event, observed runs": {"watches": [(ONE, DOLBY, 5, 1)], "runs": "observed"},
    "Dolby, seven events, observed runs": {"watches": [(SEVEN, DOLBY, 5, 1)], "runs": "observed"},
    "Dolby, one event, 24-hour refusal": {"watches": [(ONE, DOLBY, 5, 1)], "refused_at": 24},
    "Dolby, seven events, 24-hour refusal": {"watches": [(SEVEN, DOLBY, 5, 1)], "refused_at": 24},
    **{f"Dolby, seven events, {n} requests set aside": {"watches": [(SEVEN, DOLBY, 5, 1)], "aside": n}
       for n in (2, 4, 6, 8)},
}


def set_aside(monkeypatch, n):
    """An owner's option, for the numbers only: ``n`` requests of every
    runner are the sync's, whatever the monitors need."""
    before = allowance._room

    def room(led, role):
        total, sync = allowance.CAP - sum(led["spent"].values()), led["spent"].get(allowance.SYNC, 0)
        owed = max(0, n - sync)
        if role == allowance.SYNC:
            return max(before(led, role), min(owed, max(0, total)))
        return max(0, before(led, role) - owed)
    monkeypatch.setattr(allowance, "_room", room)


def simulate(make_monitor, monkeypatch, tmp_path, *, days=4, watches=(), runs="slots", refused_at=None, aside=0):
    base, start = films(make_monitor, 1)[0], suite.SUITE_NOW
    siblings = (0, 0, 0, 1, 0, 0, 2, 0, 1, 6)
    movies = [replace(base, event_code=f"ET0070{i:04d}", title=f"F{i}", variants=tuple(
        (f"ET8{i:03d}{k:04d}", LABELS[k]) for k in range(siblings[i % 10]))) for i in range(28)]
    city, by_sync, refusing = City(movies, 20, 0.0), {}, [False]
    answer = city.get

    def get(url, headers=None, params=None, timeout=None):
        if refusing[0]:
            city.sent, city.refused, refusing[0] = city.sent + 1, city.refused + 1, False
            refusal = FakeResponse(429)
            refusal.headers = {"Retry-After": "86400"}
            return refusal
        before = dict(city.answered)
        out = answer(url, headers, params, timeout)
        if ratelimit.install().role == allowance.SYNC:
            by_sync.update({k: v for k, v in city.answered.items() if before.get(k) != v})
        return out

    city.get = get
    _patch_provider(monkeypatch, city)
    city.real.list_movies = city.list_movies
    for module in (checker, discovery):
        monkeypatch.setattr(module, "get_provider", lambda _p: city.real)
    if aside:
        set_aside(monkeypatch, aside)
    last_day = [(start + timedelta(days=days + k)).strftime("%Y%m%d") for k in range(1, 4)]
    monitors = []
    for n, (film, target, interval, dates) in enumerate(watches):
        m = make_monitor(interval=interval, until=start + timedelta(days=days + 5), targets=[target])
        monitors.append(replace(m, id=f"m{n}", owner_uid=f"u{n}", movie=movies[film], date_codes=last_day[:dates]))
        upsert_monitor(monitors[-1], mirror=False)

    def at(hours):
        monkeypatch.setattr(suite, "SUITE_NOW", start + timedelta(hours=hours))
        return now_ist()

    times = OBSERVED if runs == "observed" else [2 * k + 0.3 for k in range(12 * days)]
    rows, checks, gaps, synced, last, held = [], {m.id: [] for m in monitors}, [], 0, -9.0, -1.0
    for t in (t for t in times if t < days * 24):
        if t - last < 0.85 or t < held:
            continue
        last, now = t, at(t)
        for i, movie in enumerate(movies):
            ahead = 1 + i % 3 - (now.hour < i * 7 % 24)
            days_on_sale = [(now + timedelta(days=k)).strftime("%Y%m%d") for k in range(ahead + 1)]
            city.on_sale.update(dict.fromkeys((movie.event_code, *movie.variant_codes), days_on_sale))
        ratelimit.reset_memory()
        ratelimit.install().virtual_sleep = True
        monkeypatch.setenv(allowance.LEDGER_ENV, str(tmp_path / f"ledger{len(rows)}.json"))
        city.this_run = 0
        if refused_at is not None and t >= refused_at:
            refusing[0], refused_at, held = True, None, t + 24.5
        seen = {m.id: [] for m in monitors}
        allowance.reserve(0, now)
        for minute in range(50):
            now = at(t + minute / 60)
            if monitors:
                checker.run_once(at=now, mirror=False, notifier=lambda *_a, **_k: True)
                state = load_state()
                for m in monitors:
                    stamp = getattr(state.get(m.id), "last_success_at", None)
                    if stamp and (not checks[m.id] or stamp > checks[m.id][-1]):
                        checks[m.id].append(stamp)
                        seen[m.id].append(stamp)
            if minute == 0:
                before = city.sent
                catalogue.sync_region("hyderabad", budgeted=True)
                synced += city.sent - before
        gaps.append({i: len(v) for i, v in seen.items()})
        now, near = at(t + 1), now_ist().strftime("%Y%m%d")
        codes = {m.id: (m.event_code, *m.variant_codes) for m in movies}
        old = sum(any(now - by_sync.get((c, near), now - 2 * FRESH) > FRESH for c in cs) for cs in codes.values())
        parts = [(c, d) for cs in codes.values() for c in cs for d in city.on_sale[c]]
        rows.append({"t": t, "old": old,
                     "holes": sum(now - by_sync.get(p, now - 2 * FRESH) > FRESH for p in parts) / len(parts)})
    late = [r for r in rows if r["t"] > days * 12]
    steady = [g for r, g in zip(rows, gaps) if r["t"] < held - 24.5 or r["t"] >= held] if held > 0 else gaps
    per_run = {m.id: statistics.mean(g[m.id] for g in steady) for m in monitors}
    return {"runs": len(rows), "refusals": city.refused, "sync_requests_per_run": round(synced / len(rows), 1),
            "monitor_requests_per_run": round((city.sent - synced) / len(rows), 1),
            "checks_per_run": [round(v, 1) for v in per_run.values()],
            "minutes_between_checks": [round(50 / v, 1) if v else None for v in per_run.values()],
            "films_missing_nearest_date": round(statistics.mean(r["old"] for r in late), 1),
            "covered_percent": round(100 - 100 * statistics.mean(r["holes"] for r in late)),
            "hours_until_under_3_missing": next((round(r["t"], 1) for r in rows if r["old"] <= 3), None),
            **({"hours_after_the_pause": next((round(r["t"] - held, 1) for r in rows if r["t"] >= held
                                               and r["old"] <= 3), None)} if held > 0 else {})}


def test_the_sync_takes_only_what_no_watch_could_use(make_monitor, monkeypatch, tmp_path):
    """One check of 12 requests fits in a run, and the 6 left over are two
    checks of the Dolby event on three dates."""
    result = simulate(make_monitor, monkeypatch, tmp_path, days=1,
                      watches=SCENARIOS["oversized beside Dolby, seven events"]["watches"])
    assert result["refusals"] == 0 and result["checks_per_run"] == [0, 3], result
    assert result["sync_requests_per_run"] == 0, result


@pytest.mark.skipif(not os.environ.get("MONITOR_SHARE"), reason="the full table: set MONITOR_SHARE=1")
@pytest.mark.parametrize("name", SCENARIOS)
def test_share_table(make_monitor, monkeypatch, tmp_path, capsys, name):
    result = simulate(make_monitor, monkeypatch, tmp_path, **SCENARIOS[name])
    with capsys.disabled():
        print(f"\nSHARE {name}: {json.dumps(result)}")
