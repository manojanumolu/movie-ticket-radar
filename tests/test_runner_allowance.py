"""The shared allowance of BookMyShow showtime requests (``monitor.allowance``).

``LimitedBookMyShow`` answers like the measured one: 20 showtime requests
close together, the next one HTTP 429 with a one-day Retry-After. No request
leaves the test.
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


# ── the shared count ───────────────────────────────────────────────────────
def gate_at(clock, owner="p"):
    """A gate as a new process has it, over the same shared store."""
    gate = ratelimit.SharedGate(clock=clock, owner=owner, virtual_sleep=True)
    gate.use_clock(clock)
    return gate


def send(gate, n=1):
    """How many of ``n`` requests the gate let through."""
    for sent in range(n):
        try:
            gate.before_request("bookmyshow")
        except PlatformRateLimited as exc:
            assert exc.refused and "request limit" in exc.reason
            return sent
        gate.finished("bookmyshow")
    return n


def test_a_new_runner_is_not_a_new_allowance_however_the_last_one_ended(tmp_path, monkeypatch, at, ledger):
    """Killed, cancelled or finished: what it sent was counted before it was sent."""
    clock, store = Clock(at), worker_store()
    assert send(gate_at(clock), allowance.CAP + 1) == allowance.CAP
    allowance.note_events("film", {"read": {}}, at)
    allowance.hand_on(store, at + timedelta(minutes=1))
    monkeypatch.setenv(allowance.LEDGER_ENV, str(tmp_path / "next.json"))
    clock.advance(seconds=120)
    allowance.resume(store, clock())
    assert allowance.left(clock()) == 0 and allowance.events(at) == {"film": {"read": {}}}
    assert send(gate_at(clock, "q")) == 0
    monkeypatch.setenv(allowance.LEDGER_ENV, str(tmp_path / "late.json"))
    allowance.resume(store, at + timedelta(hours=2))                # too old to mean anything
    assert allowance.events(at) == {} and allowance.left(at + timedelta(hours=2)) == allowance.CAP


def test_workers_that_share_nothing_but_the_store_share_the_limits(at, monkeypatch):
    """Two branches, two runners, no common file: 18 in ten minutes and 36 in
    thirty, together. The count is always on, also where there is no plan."""
    monkeypatch.setattr(ratelimit.SharedGate, "_count", lambda self, now, planned: allowance.take(
        self._store(), self.role, now, planned))
    clock, sent = Clock(at), []
    gates = [gate_at(clock, str(i)) for i in range(3)]
    for minute in range(120):
        for gate in gates:
            for _ in range(4):
                if send(gate):
                    sent.append(gate.now())
                gate._skew = timedelta(0)
        clock.advance(seconds=60)
    for window, limit in allowance.LIMITS:
        assert max(sum(t <= u < t + window for u in sent) for t in sent) == limit
    assert len(sent) >= 36 * 3


def test_the_time_a_request_is_really_sent_is_what_counts(at, ledger):
    """A check that took its requests 40 seconds late does not give the next
    one its place 40 seconds early: it waits, once and shortly."""
    clock = Clock(at)
    gate = gate_at(clock)
    clock.advance(seconds=40)
    with allowance.counted_at(at):
        assert send(gate, allowance.CAP) == allowance.CAP
    clock.advance(seconds=560)                                      # ten minutes after the check, not the requests
    assert allowance.left(clock()) == allowance.CAP
    assert send(gate) == 1 and gate._skew == timedelta(seconds=40) + allowance.MARGIN


def test_a_request_much_too_early_is_held_not_waited_for(at, ledger):
    clock = Clock(at)
    gate = gate_at(clock)
    assert send(gate, allowance.CAP) == allowance.CAP
    clock.advance(seconds=300)
    assert send(gate) == 0 and gate._skew == timedelta(0) and gate.sent == allowance.CAP


def test_a_pause_that_begins_during_the_wait_holds_the_request(at, ledger):
    clock = Clock(at)
    gate = gate_at(clock)
    send(gate, allowance.CAP)
    clock.advance(seconds=590)
    real = gate._wait

    def wait(seconds):
        real(seconds)
        gate_at(clock, "other").rate_limited("bookmyshow", at=clock(), retry_after=600)
    gate._wait = wait
    with pytest.raises(PlatformRateLimited) as held:
        gate.before_request("bookmyshow")
    assert "429" in held.value.reason and gate.sent == allowance.CAP


@pytest.mark.parametrize("doc", [{"sent": 3}, {"sent": [["x"]]}, {"other": 1},
                                 {"sent": [{"at": "2026-09-25T10:00:00", "for": "2026-09-25T10:00:00", "by": "x"}]}])
def test_a_damaged_count_holds_every_request(at, ledger, doc):
    gate_at(Clock(at)).begin()
    worker_store().save_worker_doc(allowance.REQUESTS_DOC, doc)
    with pytest.raises(PlatformRateLimited) as held:
        gate_at(Clock(at)).before_request("bookmyshow")
    assert "could not be read" in held.value.reason


def test_an_unreachable_count_holds_every_request(at, ledger, monkeypatch):
    store = worker_store()
    real = type(store).update_worker_doc
    monkeypatch.setattr(type(store), "update_worker_doc", lambda self, name, change: (
        (_ for _ in ()).throw(OSError("synthetic")) if name == allowance.REQUESTS_DOC else real(self, name, change)))
    with pytest.raises(PlatformRateLimited):
        gate_at(Clock(at)).before_request("bookmyshow")


def test_a_dry_run_counts_what_it_sends_and_writes_nothing_else(at, ledger):
    from config import readonly

    with readonly.read_only():
        assert send(gate_at(Clock(at)), allowance.CAP + 1) == allowance.CAP
        with pytest.raises(readonly.ReadOnlyViolation):
            worker_store().save_worker_doc("anything", {})
    assert send(gate_at(Clock(at), "next")) == 0


def test_a_retry_and_a_city_listing_are_requests_too(at, ledger):
    clock = Clock(at)
    ratelimit.reset_memory()
    ratelimit.install(clock=clock).virtual_sleep = True

    class Session:
        def get(self, url, **_k):
            return FakeResponse(503)
    provider = BookMyShowProvider(session=Session(), sleeper=lambda _s: None)
    for call in (lambda: provider.list_movies("hyderabad"), lambda: provider.fetch(
            MovieRef(platform="bookmyshow", event_code="ET00000001", title="x", region_code="HYD",
                     region_slug="hyderabad"), ["20260926"])):
        with pytest.raises(Exception):
            call()
    raw = worker_store().load_worker_doc(allowance.REQUESTS_DOC)
    assert len(raw["sent"]) == 3 + 3 == ratelimit.install().sent


def _take_many(args):
    from datetime import datetime, timezone
    from pathlib import Path

    from monitor.state import _JsonStore

    folder, n = args

    class Store(_JsonStore):
        def _worker_file(self, name):
            return Path(folder) / f"{name}.json"
    return sum(allowance.take(Store(), "x", now, now) is None for now in (datetime.now(timezone.utc) for _ in range(n)))


def test_processes_that_count_at_once_never_pass_the_limit(tmp_path):
    with multiprocessing.get_context("spawn").Pool(3) as pool:
        assert sum(pool.map(_take_many, [(str(tmp_path), 12)] * 3)) == allowance.CAP


@pytest.mark.parametrize("doc", [{"ledger": "{}"}, {"at": "x"}, {"ledger": "[]"}, "broken"])
def test_a_damaged_or_unreachable_hand_over_costs_only_what_was_read(at, ledger, doc):
    class Store:
        def load_worker_doc(self, _name):
            if doc == "broken":
                raise OSError("synthetic")
            return {"at": at.isoformat(), "ledger": "{}", **doc}

        def load_worker_doc_strict(self, _name):
            return None

        def save_worker_doc(self, *_a):
            raise OSError("synthetic")
    allowance.resume(Store(), at)
    assert allowance.events(at) == {} and allowance.left(at) == allowance.CAP
    allowance.hand_on(Store(), at)


def test_the_very_first_runner_starts_with_everything(at, ledger):
    allowance.resume(worker_store(), at)
    assert allowance.left(at) == allowance.CAP


# ── the ledger ─────────────────────────────────────────────────────────────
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
        gate.finished("bookmyshow")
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


@pytest.mark.parametrize("read", ["showtimes", "listing"])
def test_a_redirect_is_not_followed(read):
    """The HTTP library would follow up to 30 of them, each a request that
    nobody counted."""
    from requests.adapters import BaseAdapter
    from requests.models import Response

    from platforms import http
    from platforms.base import PlatformError
    from platforms.bookmyshow import BookMyShowProvider, region_for

    sent = []

    class Moved(BaseAdapter):
        def send(self, request, **_kwargs):
            sent.append(request.url)
            answer = Response()
            answer.status_code, answer.url, answer.request = 302, request.url, request
            answer.headers["Location"] = "https://in.bookmyshow.com/elsewhere"
            return answer

        def close(self):
            pass

    session = http._Session()                       # the real one, on a wire that goes nowhere
    session.mount("https://", Moved())
    provider = BookMyShowProvider(session=session, sleeper=lambda _s: None)
    gate = ratelimit.install()
    with pytest.raises(PlatformError):
        if read == "listing":
            provider.list_movies("hyderabad")
        else:
            provider._get("ET00000001", "", region_for("hyderabad"))
    # Nor is the listing asked for in another form after it: that is held.
    assert len(sent) == gate.sent == 1
    assert not any("elsewhere" in url for url in sent)
