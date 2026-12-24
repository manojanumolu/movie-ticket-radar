"""One runner's shared allowance of BookMyShow showtime requests
(``monitor.allowance``).

``LimitedBookMyShow`` answers like the measured one (worker logs, 14–23 Dec
2026): 20 showtime requests per runner, the next one HTTP 429 with a one-day
Retry-After; the city listing is not counted. No request leaves the test.
"""
from __future__ import annotations

import json
import multiprocessing
from dataclasses import replace
from datetime import timedelta

import pytest

from monitor import allowance, catalogue, checker, discovery, ratelimit, worker
from monitor.models import MovieRef, TheatreTarget
from monitor.state import upsert_monitor
from platforms.base import PlatformRateLimited
from platforms.bookmyshow import API_URL, BookMyShowProvider
from tests.conftest import FakeResponse, build_payload
from tests.test_bookmyshow_rate_limit_gate import Clock
from tests.test_catalogue import _patch_provider
from tests.test_catalogue_rate_limit import films

ANSWERED = 20


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    path = tmp_path / "allowance.json"
    monkeypatch.setenv(allowance.LEDGER_ENV, str(path))
    return path


class LimitedBookMyShow:
    def __init__(self, clock):
        self.clock, self.asked, self.refused, self.listed = clock, [], 0, 0

    def get(self, url, headers=None, params=None, timeout=None):
        assert url == API_URL
        if len(self.asked) >= ANSWERED:
            self.refused += 1
            refusal = FakeResponse(429)
            refusal.headers = {"Retry-After": "86400"}
            return refusal
        self.asked.append(self.clock())
        return FakeResponse(200, build_payload([]))


def segment(make_monitor, monkeypatch, at, *, interval, variants=(), beside=None):
    """One 50-minute worker segment through the real loop, checker, gate and
    adapter. Returns (BookMyShow, minutes at which showtimes were asked)."""
    clock = Clock(at)
    bms = LimitedBookMyShow(clock)
    ratelimit.reset_memory()
    ratelimit.install(clock=clock).virtual_sleep = True

    class Provider(BookMyShowProvider):
        def list_movies(self, slug="hyderabad"):
            bms.listed += 1
            return []

    provider = Provider(session=bms, sleeper=lambda _s: None)
    monkeypatch.setattr(checker, "get_provider", lambda _p: provider)
    monkeypatch.setattr(discovery, "get_provider", lambda _p: provider)
    monkeypatch.setattr(checker, "_decision_time", lambda t: t)
    base = make_monitor(interval=interval, until=at + timedelta(days=1),
                        targets=[TheatreTarget("AMBH", "AMB Cinemas", "Gachibowli", "HDR By Barco")])
    upsert_monitor(replace(base, date_codes=("20260926",) if isinstance(base.date_codes, tuple) else ["20260926"],
                           movie=replace(base.movie, variants=tuple(variants))), mirror=False)

    def sleep(seconds):
        clock.advance(seconds=seconds)
        if beside is not None:
            beside(clock, bms)

    worker.run_loop(max_minutes=50, poll_seconds=30, clock=clock, sleeper=sleep, use_git=False, chain=False)
    return bms, [(t - at).total_seconds() / 60 for t in bms.asked]


def gaps(minutes):
    return [b - a for a, b in zip(minutes, minutes[1:])]


# ── monitors ───────────────────────────────────────────────────────────────
def test_without_the_allowance_a_two_minute_watch_is_refused_mid_segment(make_monitor, monkeypatch, at):
    """The defect: what a 2-minute watch did before this change."""
    bms, asked = segment(make_monitor, monkeypatch, at, interval=2)
    assert bms.refused == 1 and max(asked) < 42


def test_a_two_minute_watch_is_never_refused_and_is_spread_over_the_segment(make_monitor, monkeypatch, at, ledger):
    bms, asked = segment(make_monitor, monkeypatch, at, interval=2)
    assert bms.refused == 0
    assert 17 <= len(asked) <= allowance.CAP
    assert max(gaps(asked)) <= 3.5 and max(asked) >= 45          # no blind stretch


@pytest.mark.parametrize("interval, checks", [(5, 10), (10, 5)])
def test_a_watch_that_fits_keeps_its_exact_interval(make_monitor, monkeypatch, at, ledger, interval, checks):
    bms, asked = segment(make_monitor, monkeypatch, at, interval=interval)
    assert bms.refused == 0 and len(asked) == checks
    assert all(abs(g - interval) < 0.1 for g in gaps(asked))


def test_a_film_with_many_versions_is_held_not_refused(make_monitor, monkeypatch, at, ledger):
    siblings = tuple((f"ET0052{i:04d}", f"V{i}") for i in range(3))              # 4 requests a check
    bms, asked = segment(make_monitor, monkeypatch, at, interval=5, variants=siblings)
    assert bms.refused == 0 and len(asked) <= allowance.CAP


# ── the sync beside them ───────────────────────────────────────────────────
def test_the_sync_beside_a_two_minute_watch_takes_nothing(make_monitor, monkeypatch, at, ledger):
    rooms = []
    bms, asked = segment(make_monitor, monkeypatch, at, interval=2,
                         beside=lambda c, _b: rooms.append(allowance.room_for_sync(c())))
    assert set(rooms) == {0} and bms.refused == 0


def test_the_sync_takes_only_what_a_five_minute_watch_leaves(make_monitor, monkeypatch, at, ledger):
    def beside(clock, bms):
        while not allowance.spend(allowance.SYNC, clock()):
            bms.asked.append(clock())
    bms, asked = segment(make_monitor, monkeypatch, at, interval=5, beside=beside)
    spent = json.loads(ledger.read_text())["spent"]
    assert spent == {"monitor": 10, "sync": allowance.CAP - 10} and bms.refused == 0


def sync_with(monkeypatch, movies):
    class P:
        reads: list = []

        def list_movies(self, slug):
            return list(movies)

        def fetch(self, movie, dates=None):
            raise AssertionError("no showtimes may be read")
    _patch_provider(monkeypatch, P())
    return catalogue.sync_region("hyderabad", budgeted=True)


def test_a_sync_with_no_room_refreshes_the_listing_and_counts_as_done(make_monitor, monkeypatch, at, ledger):
    allowance.reserve(25, at)
    result = sync_with(monkeypatch, films(make_monitor, 4))
    assert result["movies"] == 4 and result["complete"] and result["waiting"] == 4
    assert "paused" not in catalogue._sync_record("hyderabad")["message"]
    assert catalogue._sync_record("hyderabad")["request_budget"] == catalogue.BUDGET_START    # learned nothing


# ── the ledger ─────────────────────────────────────────────────────────────
def test_the_listing_is_not_counted_and_everything_else_is(ledger, at):
    with allowance.uncounted():
        assert allowance.spend("monitor", at) == ""
    assert not ledger.exists()
    assert allowance.spend("other", at) == ""
    assert json.loads(ledger.read_text())["spent"] == {"other": 1}


@pytest.mark.parametrize("damage", ["", "[]", '{"spent": {"monitor": -3}}',
                                    '{"spent": {"monitor": 1}, "started": "yesterday"}'])
def test_a_damaged_ledger_holds_every_request(ledger, at, damage):
    ledger.write_text(damage)
    assert "could not be read" in allowance.spend("monitor", at)
    assert allowance.pace(at) is not None and allowance.room_for_sync(at) == 0


def test_a_spent_allowance_holds_at_the_gate_and_records_no_429(ledger, at):
    ratelimit.reset_memory()
    gate = ratelimit.install(clock=lambda: at)
    for _ in range(allowance.CAP):
        gate.before_request("bookmyshow")
    with pytest.raises(PlatformRateLimited) as held:
        gate.before_request("bookmyshow")
    assert held.value.refused and gate.sent == allowance.CAP
    assert gate._read().until is None                                # no shared pause for anyone else


def _spend_many(n):
    from datetime import datetime, timezone

    return sum(allowance.spend("monitor", datetime.now(timezone.utc)) == "" for _ in range(n))


def test_two_processes_never_overspend(ledger):
    with multiprocessing.get_context("spawn").Pool(3) as pool:
        assert sum(pool.map(_spend_many, [12, 12, 12])) == allowance.CAP


def test_the_sync_waits_for_the_worker_to_state_its_need(ledger, at):
    slept = []

    def sleeper(s):
        slept.append(s)
        if len(slept) == 2:
            allowance.reserve(25, at)
    assert allowance.room_for_sync(at, sleeper=sleeper) == 0 and len(slept) == 2


def test_the_ledger_is_off_outside_a_runner(monkeypatch, at):
    monkeypatch.delenv(allowance.LEDGER_ENV)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    assert allowance.spend("monitor", at) == "" and allowance.pace(at) is None
    assert allowance.room_for_sync(at) is None
