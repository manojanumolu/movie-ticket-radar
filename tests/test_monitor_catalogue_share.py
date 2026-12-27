"""Monitors and the catalogue sync on one runner, over virtual days.

The real worker tick, planner, adapter, gate and request ledger run against a
synthetic BookMyShow: a tick a minute and a sync every two hours. Nothing leaves the test. By default one short check
runs. The whole table of docs/ARCHITECTURE_RECOVERY_REPORT.md:

    MONITOR_SHARE=1 PYTHONHASHSEED=1 python -m pytest -q -s tests/test_monitor_catalogue_share.py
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
from tests.test_catalogue_capacity_table import FRESH, LABELS, City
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
    "Dolby, one event, 24-hour refusal": {"watches": [(ONE, DOLBY, 5, 1)], "refused_at": 12},
    "Dolby, seven events, 24-hour refusal": {"watches": [(SEVEN, DOLBY, 5, 1)], "refused_at": 12},
    "five films": {"watches": [(f, DOLBY, 5, 1) for f in (ONE, 3, 6, 8, SEVEN)]},
}


def simulate(make_monitor, monkeypatch, tmp_path, *, days=2, watches=(), refused_at=None):
    allowance_wait = 12
    base, start = films(make_monitor, 1)[0], suite.SUITE_NOW
    siblings = (0, 0, 0, 1, 0, 0, 2, 0, 1, 6)
    movies = [replace(base, event_code=f"ET0070{i:04d}", title=f"F{i}", variants=tuple(
        (f"ET8{i:03d}{k:04d}", LABELS[k]) for k in range(siblings[i % 10]))) for i in range(28)]
    city, by_sync, refusing, sent = City(movies, 10**9, 0.0), {}, [False], []
    answer = city.get

    def get(url, headers=None, params=None, timeout=None):
        if refusing[0]:
            city.sent, city.refused, refusing[0] = city.sent + 1, city.refused + 1, False
            refusal = FakeResponse(429)
            refusal.headers = {"Retry-After": "86400"}
            return refusal
        before = dict(city.answered)
        sent.append(ratelimit.install().now())            # with the seconds the gate waited
        out = answer(url, headers, params, timeout)
        if ratelimit.install().role == allowance.SYNC:
            by_sync.update({k: v for k, v in city.answered.items() if before.get(k) != v})
        return out

    city.get = get
    _patch_provider(monkeypatch, city)

    def list_movies(slug):
        ratelimit.install().before_request("bookmyshow")        # a city listing is a request like any other
        ratelimit.install().finished("bookmyshow")
        city.sent += 1
        sent.append(ratelimit.install().now())            # with the seconds the gate waited
        return city.list_movies(slug)

    city.real.list_movies = list_movies
    for module in (checker, discovery):
        monkeypatch.setattr(module, "get_provider", lambda _p: city.real)
    last_day = [(start + timedelta(days=days + k)).strftime("%Y%m%d") for k in range(1, 4)]
    monitors = []
    for n, (film, target, interval, dates) in enumerate(watches):
        m = make_monitor(interval=interval, until=start + timedelta(days=days + 5), targets=[target])
        monitors.append(replace(m, id=f"m{n}", owner_uid=f"u{n}", movie=movies[film], date_codes=last_day[:dates]))
        upsert_monitor(monitors[-1], mirror=False)

    def at(hours):
        monkeypatch.setattr(suite, "SUITE_NOW", start + timedelta(hours=hours))
        return now_ist()

    ratelimit.reset_memory()
    ratelimit.install().virtual_sleep = True
    monkeypatch.setenv(allowance.LEDGER_ENV, str(tmp_path / "ledger.json"))       # handed on from run to run
    allowance.expect(lambda _seen: [], at(0))
    rows, checks, synced, wanted, held = [], {m.id: [] for m in monitors}, 0, None, -1.0
    for minute in range(int(days * 24 * 60)):
        t = minute / 60
        now = at(t)
        if minute % 60 == 0:
            for i, movie in enumerate(movies):
                ahead = 1 + i % 3 - (now.hour < i * 7 % 24)
                days_on_sale = [(now + timedelta(days=k)).strftime("%Y%m%d") for k in range(ahead + 1)]
                city.on_sale.update(dict.fromkeys((movie.event_code, *movie.variant_codes), days_on_sale))
        if refused_at is not None and t >= refused_at:
            refusing[0], refused_at, held = True, None, t + 24.5
        if monitors:
            checker.run_once(at=now, mirror=False, notifier=lambda *_a, **_k: True)
            state = load_state()
            for m in monitors:
                stamp = getattr(state.get(m.id), "last_success_at", None)
                if stamp and (not checks[m.id] or stamp > checks[m.id][-1]):
                    checks[m.id].append(stamp)
        if minute % 120 == 1:                                                     # one sync every two hours…
            wanted = minute
        room = allowance.room_for_sync(now) if wanted is not None else 0          # …once there is room for it
        if wanted is not None and (room >= allowance.KEPT_FOR_SYNC or minute >= wanted + allowance_wait):
            before, city.this_run, wanted = city.sent, 0, None
            catalogue.sync_region("hyderabad", budgeted=True)
            synced += city.sent - before
        if minute % 60 == 59:
            near = now.strftime("%Y%m%d")
            codes = {m.id: (m.event_code, *m.variant_codes) for m in movies}
            old = sum(any(now - by_sync.get((c, near), now - 2 * FRESH) > FRESH for c in cs) for cs in codes.values())
            parts = [(c, d) for cs in codes.values() for c in cs for d in city.on_sale[c]]
            rows.append({"t": t, "old": old,
                         "holes": sum(now - by_sync.get(p, now - 2 * FRESH) > FRESH for p in parts) / len(parts)})
    for window, limit in allowance.LIMITS:
        assert all(b - a >= window for a, b in zip(sent, sent[limit:])), f"over {limit} in {window}"
    late = [r for r in rows if r["t"] > days * 12]
    gaps = {i: [(b - a).total_seconds() / 60 for a, b in zip(v, v[1:])] for i, v in checks.items()}
    return {"refusals": city.refused, "sync_requests_per_hour": round(synced / days / 24, 1),
            "monitor_requests_per_hour": round((city.sent - synced) / days / 24, 1),
            "minutes_between_checks": [round(statistics.mean(v), 1) if v else None for v in gaps.values()],
            "longest": [max(v, default=None) for v in gaps.values()],
            "films_missing_nearest_date": round(statistics.mean(r["old"] for r in late), 1),
            "covered_percent": round(100 - 100 * statistics.mean(r["holes"] for r in late)),
            "hours_until_under_3_missing": next((round(r["t"], 1) for r in rows if r["old"] <= 3), None),
            **({"hours_after_the_pause": next((round(r["t"] - held, 1) for r in rows if r["t"] >= held
                                               and r["old"] <= 3), None)} if held > 0 else {})}


def test_a_watch_keeps_its_five_minutes_and_the_sync_its_turn(make_monitor, monkeypatch, tmp_path):
    result = simulate(make_monitor, monkeypatch, tmp_path, days=.5, watches=SCENARIOS["Dolby, seven events"]["watches"])
    assert result["refusals"] == 0 and result["longest"] == [5.0], result
    # One sync every two hours, its city listing counted: 6 requests, 5 now and then.
    assert result["sync_requests_per_hour"] >= (allowance.KEPT_FOR_SYNC - 1) / 2, result


@pytest.mark.skipif(not os.environ.get("MONITOR_SHARE"), reason="the full table: set MONITOR_SHARE=1")
@pytest.mark.parametrize("name", SCENARIOS)
def test_share_table(make_monitor, monkeypatch, tmp_path, capsys, name):
    result = simulate(make_monitor, monkeypatch, tmp_path, **SCENARIOS[name])
    with capsys.disabled():
        print(f"\nSHARE {name}: {json.dumps(result)}")
