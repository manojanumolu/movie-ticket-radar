"""The shared allowance of BookMyShow showtime requests (``monitor.allowance``).

``LimitedBookMyShow`` answers like the measured one: 20 showtime requests
close together, the next one HTTP 429 with a one-day Retry-After; the city
listing is not counted. No request leaves the test.
"""
from __future__ import annotations

import json
import multiprocessing
import random
from dataclasses import replace
from datetime import timedelta

import pytest

from monitor import allowance, catalogue, checker, discovery, ratelimit, worker
from monitor.models import MovieRef, TheatreTarget
from monitor.state import upsert_monitor, worker_store
from platforms.base import PlatformRateLimited
from platforms.bookmyshow import API_URL, BookMyShowProvider
from tests.conftest import FakeResponse, build_payload
from tests.test_bookmyshow_rate_limit_gate import Clock
from tests.test_catalogue import _patch_provider
from tests.test_catalogue_rate_limit import films

ANSWERED = 20
CLOSE = timedelta(minutes=10)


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
        if sum(t > self.clock() - CLOSE for t in self.asked) >= ANSWERED:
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
FILM = tuple((f"ET0052{i:04d}", f"V{i}") for i in range(12))                      # 13 events


def test_without_the_allowance_reading_every_event_every_time_is_refused(make_monitor, monkeypatch, at):
    """What the simplest collection does to a film with many events."""
    bms, asked = segment(make_monitor, monkeypatch, at, interval=5, variants=FILM)
    assert bms.refused == 1 and max(asked) <= 10


def test_with_it_the_same_watch_is_never_refused(make_monitor, monkeypatch, at, ledger):
    bms, asked = segment(make_monitor, monkeypatch, at, interval=5, variants=FILM)
    assert bms.refused == 0 and sorted({round(m) for m in asked}) == list(range(0, 50, 5))


@pytest.mark.parametrize("interval, checks", [(2, 25), (5, 10), (10, 5)])
def test_a_watch_that_fits_keeps_its_exact_interval(make_monitor, monkeypatch, at, ledger, interval, checks):
    bms, asked = segment(make_monitor, monkeypatch, at, interval=interval)
    assert bms.refused == 0 and len(asked) == checks
    assert all(abs(g - interval) < 0.1 for g in gaps(asked))


# ── the sync beside them ───────────────────────────────────────────────────
@pytest.mark.parametrize("interval, least", [(2, 8), (5, 20)])
def test_the_sync_takes_only_what_a_watch_leaves(make_monitor, monkeypatch, at, ledger, interval, least):
    taken = []

    def beside(clock, bms):
        while not allowance.spend(allowance.SYNC, clock()):
            bms.asked.append(clock())
            taken.append(clock())
    checked = []
    real = checker._check_one
    monkeypatch.setattr(checker, "_check_one", lambda *a, **k: (checked.append(k["at"]), real(*a, **k))[1])
    bms, _ = segment(make_monitor, monkeypatch, at, interval=interval, beside=beside)
    assert bms.refused == 0 and len(taken) >= least
    assert {b - a for a, b in zip(checked, checked[1:])} == {timedelta(minutes=interval)}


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
    allowance.expect(lambda _seen: [(at, allowance.CAP)], at)
    result = sync_with(monkeypatch, films(make_monitor, 4))
    assert result["movies"] == 4 and result["complete"] and result["waiting"] == 4
    assert "paused" not in catalogue._sync_record("hyderabad")["message"]
    assert catalogue._sync_record("hyderabad")["request_budget"] == catalogue.BUDGET_START    # learned nothing


# ── the arithmetic ─────────────────────────────────────────────────────────
def test_no_window_is_ever_exceeded_and_what_is_ahead_always_fits(at):
    """Random histories and plans: after sending all that ``spare`` allows,
    now and every planned check still fit in every window."""
    rng = random.Random(3)
    minute = lambda m: at + timedelta(minutes=m)                    # noqa: E731
    allowed = 0
    for _ in range(3000):
        ahead = [(minute(rng.uniform(0, 29)), rng.randint(1, 4)) for _ in range(rng.randrange(6))]
        sent = []
        for m in sorted(rng.uniform(-35, 0) for _ in range(rng.randrange(40))):
            if allowance.spare(sent, [], minute(m)):
                sent.append(minute(m))
        fits = lambda more: all(                                    # noqa: E731
            sum(t > end - w for t in more if t <= end) + sum(n for t, n in ahead if end - w < t <= end) <= limit
            for w, limit in allowance.LIMITS for end in (at, *(t for t, _ in ahead)))
        room = allowance.spare(sent, ahead, at)
        allowed += room
        assert not room or fits(sent + [at] * room)
        assert room == allowance.CAP or not fits(sent + [at] * (room + 1))
    assert allowed > 3000


def test_a_request_counts_at_the_time_of_its_check(ledger, at):
    late = at + timedelta(seconds=20)
    with allowance.counted_at(at):
        for _ in range(allowance.CAP):
            assert allowance.spend(allowance.MONITOR, late) is None
        assert allowance.spend(allowance.MONITOR, late) is not None
    assert allowance.left(at + timedelta(minutes=10)) == allowance.CAP
    with allowance.counted_at(at):                                  # a check that hangs is not back-dated
        allowance.spend(allowance.MONITOR, at + timedelta(minutes=12))
    assert allowance.left(at + timedelta(minutes=12)) == allowance.CAP - 1


def test_it_says_when_a_request_is_free(ledger, at):
    for i in range(allowance.CAP):
        assert allowance.spend(allowance.MONITOR, at + timedelta(seconds=i)) is None
    until, why = allowance.spend(allowance.MONITOR, at + timedelta(minutes=1))
    assert until == at + timedelta(minutes=10) and "request limit" in why
    assert allowance.free_at(3, at + timedelta(minutes=1)) == at + timedelta(minutes=10, seconds=2)
    assert allowance.spend(allowance.MONITOR, until) is None


# ── from one runner to the next ────────────────────────────────────────────
def test_a_new_runner_is_not_a_new_allowance(tmp_path, monkeypatch, at, ledger):
    store = worker_store()
    for _ in range(allowance.CAP):
        allowance.spend(allowance.MONITOR, at)                      # the same instant: each still counts
    allowance.note_events("film", {"read": {}}, at)
    allowance.hand_on(store, at + timedelta(minutes=1), last=True)
    monkeypatch.setenv(allowance.LEDGER_ENV, str(tmp_path / "next.json"))
    allowance.resume(store, at + timedelta(minutes=2))
    assert allowance.left(at + timedelta(minutes=2)) == 0 and allowance.events(at) == {"film": {"read": {}}}
    assert allowance.left(at + timedelta(minutes=11)) == allowance.CAP
    monkeypatch.setenv(allowance.LEDGER_ENV, str(tmp_path / "late.json"))
    allowance.resume(store, at + timedelta(hours=2))                # too old to mean anything
    assert allowance.events(at) == {}


@pytest.mark.parametrize("ending", ["killed", "cancelled after the segment"])
def test_a_runner_that_ended_without_saying_is_allowed_for(tmp_path, monkeypatch, at, ledger, ending):
    """Killed, or gone while a sync still sent: what it really sent is not
    known, and the next runner must not start with a full allowance."""
    store = worker_store()
    allowance.resume(store, at)
    if ending != "killed":
        allowance.hand_on(store, at + timedelta(minutes=50))
    monkeypatch.setenv(allowance.LEDGER_ENV, str(tmp_path / "next.json"))
    now = at + timedelta(minutes=55)
    allowance.resume(store, now)
    assert allowance.left(now) == allowance.CAP - allowance.UNKNOWN > 0
    assert allowance.left(now + timedelta(minutes=10)) == allowance.CAP


def test_what_the_sync_sent_after_the_segment_is_handed_on_too(tmp_path, monkeypatch, at, ledger):
    """With nothing to watch the segment ends in seconds and the sync beside
    it goes on (tools/bms_requests.py); its requests were lost."""
    store = worker_store()
    allowance.resume(store, at)
    allowance.hand_on(store, at)
    for _ in range(allowance.CAP):
        allowance.spend(allowance.OTHER, at)
    monkeypatch.setattr("config.timezone.now_ist", lambda: at)
    allowance.complete()
    monkeypatch.setenv(allowance.LEDGER_ENV, str(tmp_path / "next.json"))
    allowance.resume(store, at + timedelta(minutes=5))
    assert allowance.left(at + timedelta(minutes=5)) == 0
    assert allowance.left(at + timedelta(minutes=10)) == allowance.CAP            # complete: nothing is added


@pytest.mark.parametrize("doc", [{"ledger": "{}"}, {"at": "x"}, {"ledger": "[]"}, "broken"])
def test_a_damaged_or_unreachable_hand_over_is_allowed_for(at, ledger, doc):
    class Store:
        def load_worker_doc(self, _name):
            if doc == "broken":
                raise OSError("synthetic")
            return {"at": at.isoformat(), "complete": True, "ledger": "{}", **doc}

        def save_worker_doc(self, *_a):
            raise OSError("synthetic")
    allowance.resume(Store(), at)
    assert allowance.left(at) == allowance.CAP - allowance.UNKNOWN
    allowance.hand_on(Store(), at)


def test_the_request_runner_completes_the_ledger_whatever_happens(monkeypatch):
    from tools import bms_requests

    ran = []

    def serve(_self):
        ran.append("serve")
        raise bms_requests.RequestError("synthetic")
    monkeypatch.setattr(bms_requests.Runner, "__init__", lambda self, **_k: None)
    monkeypatch.setattr(bms_requests.Runner, "serve", serve)
    monkeypatch.setattr(bms_requests, "_runner_worktree", lambda path: path)
    monkeypatch.setattr(bms_requests.subprocess, "run", lambda argv, **_k: (
        ran.append(argv[-1]), bms_requests.subprocess.CompletedProcess(argv, 0))[1])
    monkeypatch.setenv("GITHUB_REF_NAME", "main")
    assert bms_requests.main(["serve", "--worktree", "w", "--stop-file", "s"]) == 2
    assert ran == ["serve", "from monitor import allowance; allowance.complete()"]


def test_the_very_first_runner_starts_with_everything(at, ledger):
    allowance.resume(worker_store(), at)
    assert allowance.left(at) == allowance.CAP


# ── the ledger ─────────────────────────────────────────────────────────────
def test_the_listing_is_not_counted_and_everything_else_is(ledger, at):
    with allowance.uncounted():
        assert allowance.spend("monitor", at) is None
    assert not ledger.exists()
    assert allowance.spend("other", at) is None
    assert [who for _, who in json.loads(ledger.read_text())["sent"]] == ["other"]


@pytest.mark.parametrize("damage", ["", "[]", '{"sent": 3, "events": {}}', '{"sent": [["yesterday", "monitor"]], "events": {}}',
                                    '{"sent": [["2026-09-25T10:00:00", "monitor"]], "events": {}}',
                                    '{"spent": {"monitor": 1}, "started": "2026-09-25T10:00:00+05:30"}'])
def test_a_damaged_ledger_holds_every_request(ledger, at, damage):
    ledger.write_text(damage)
    until, why = allowance.spend("monitor", at)
    assert "could not be read" in why and until > at
    assert allowance.left(at) == allowance.extra([], at) == allowance.room_for_sync(at) == 0
    assert allowance.free_at(1, at) > at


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

    return sum(allowance.spend("monitor", datetime.now(timezone.utc)) is None for _ in range(n))


def test_two_processes_never_overspend(ledger):
    with multiprocessing.get_context("spawn").Pool(3) as pool:
        assert sum(pool.map(_spend_many, [12, 12, 12])) == allowance.CAP


def test_the_sync_waits_for_the_worker_to_state_its_need(ledger, at):
    slept = []

    def sleeper(s):
        slept.append(s)
        if len(slept) == 2:
            allowance.expect(lambda _seen: [(at, allowance.CAP)], at)
    assert allowance.room_for_sync(at, sleeper=sleeper) == 0 and len(slept) == 2


def test_the_sync_waits_until_the_monitors_leave_enough_to_start(ledger, at, monkeypatch):
    monkeypatch.setattr(allowance, "SYNC_WAIT_S", 720.0)
    for _ in range(allowance.CAP):
        allowance.spend(allowance.MONITOR, at)
    allowance.expect(lambda _seen: [], at)
    slept = []
    assert allowance.room_for_sync(at, sleeper=slept.append) == allowance.CAP and sum(slept) == 600
    allowance.expect(lambda _seen: [(at + timedelta(minutes=m), 6) for m in range(0, 30, 5)], at)     # no room at all
    slept.clear()
    assert allowance.room_for_sync(at, sleeper=slept.append) == 0 and sum(slept) == 720


def test_the_ledger_is_off_outside_a_runner(monkeypatch, at):
    monkeypatch.delenv(allowance.LEDGER_ENV)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    assert allowance.spend("monitor", at) is None and allowance.left(at) is None
    assert allowance.room_for_sync(at) is None and allowance.events(at) is None
