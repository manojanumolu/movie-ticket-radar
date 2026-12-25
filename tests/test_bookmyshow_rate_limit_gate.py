"""Every BookMyShow request behind one shared, fail-closed rate-limit gate.

Production, 14 Dec 2026: BookMyShow answered HTTP 429 to the worker during a
release; every request kept retrying (three attempts each), every sibling
listing and every monitor kept asking, so the refusal was renewed. The fix:

* the request boundary (``platforms.bookmyshow.BookMyShowProvider._send``)
  stops at the first 429 — no retry, no further sibling, date or strategy;
* one authoritative pause, the worker-only document
  ``worker_runtime/bookmyshow_cooldown`` behind ``monitor.ratelimit.SharedGate``
  (atomic transactions; every authorisation reads it fresh);
* every process without that gate is denied (``request_gate.DeniedGate``);
* recovery is one leased probe, then shared, paced slots.

The audit's scenarios (numbered as in the audit) are reproduced where they
happen — through the real adapter, the worker's tick, the catalogue sync,
the Explorer's queue, the command-line entry points — and across real OS
processes (``tests/rate_limit_procs.py``; the Firestore-emulator variant is
``tests/test_rate_limit_emulator.py``). No test reaches BookMyShow, Gmail or
production: BookMyShow is a fake session and Firestore the suite's fakes.
"""
from __future__ import annotations

import ast
import multiprocessing
import os
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import requests

from config import firestore as fs
from config import store as config_store
from monitor import checker, ratelimit
from monitor import state as state_mod
from monitor.checker import run_once
from monitor.models import Availability, MovieRef
from platforms import request_gate as rg
from platforms.base import PlatformBlocked, PlatformError, PlatformRateLimited
from platforms.bookmyshow import NOT_REQUESTED_TEXT, RATE_LIMITED_TEXT, TIMEOUT, BookMyShowProvider
from tests import rate_limit_procs
from tests.conftest import FakeResponse, FakeSession, build_payload
from tests.test_expedited_dolby_discovery import (  # noqa: F401 - fixtures used by name
    BookMyShow,
    VersionedFirestore,
    firestore,
    tick,
    watch,
)
from tests.test_worker_reads import firestore_worker  # noqa: F401 - fixture used by `live`
from tests.test_worker_resilience import _monitor as _worker_monitor, live  # noqa: F401 - fixture

ROOT = Path(__file__).resolve().parents[1]


class Limited(FakeResponse):
    def __init__(self, retry_after=None):
        super().__init__(429)
        self.headers = {} if retry_after is None else {"Retry-After": str(retry_after)}


def movie(variants=(), code="ET00439706") -> MovieRef:
    return MovieRef("bookmyshow", code, "Doomsday", "HYD", "hyderabad", variants=tuple(variants))


SIBLINGS = (("ET00526336", "Dolby Cinema 3D"), ("ET00526289", "3D"), ("ET00526320", "4DX 3D"))


class Clock:
    def __init__(self, at):
        self.at = at

    def __call__(self):
        return self.at

    def advance(self, **kw):
        self.at = self.at + timedelta(**kw)
        return self.at


@pytest.fixture
def clock(at):
    """This process's shared gate (over the test's own store) on a test clock."""
    c = Clock(at)
    ratelimit.install(clock=c)
    return c


def stored() -> rg.Cooldown:
    """The shared pause as the store holds it."""
    return rg.Cooldown.parse(state_mod.worker_store().load_worker_doc_strict(ratelimit.COOLDOWN_DOC))


def seed(cooldown: rg.Cooldown) -> None:
    state_mod.worker_store().save_worker_doc(ratelimit.COOLDOWN_DOC, cooldown.to_dict())


def new_process(clock_=None) -> ratelimit.SharedGate:
    """What a freshly started worker (or a restart) has: nothing in memory."""
    ratelimit.reset_memory()
    gate = ratelimit.install(clock=clock_)
    gate.virtual_sleep = True
    return gate


class Down:
    """A worker store that cannot be reached at all."""

    def load_worker_doc_strict(self, name):
        raise fs.FirestoreError("UNAVAILABLE", status=503)

    def update_worker_doc(self, name, change):
        raise fs.FirestoreError("UNAVAILABLE", status=503)


class ReadOnly:
    """A worker store that reads but cannot write (quota, permissions)."""

    def __init__(self, inner):
        self.inner = inner

    def load_worker_doc_strict(self, name):
        return self.inner.load_worker_doc_strict(name)

    def update_worker_doc(self, name, change):
        raise fs.FirestoreError("PERMISSION_DENIED", status=403)


# ══════════════════════════════════════════════════════════════════════════
# The request boundary: the first 429 stops the request and the read
# ══════════════════════════════════════════════════════════════════════════
def test_the_first_429_aborts_its_request_no_retry(provider_factory, listing_url, clock):
    provider = provider_factory([Limited(), build_payload([])])
    with pytest.raises(PlatformRateLimited) as exc:
        provider.resolve(listing_url)
    assert len(provider.session.calls) == 1                     # was three attempts
    assert not exc.value.refused and exc.value.at == clock.at and str(exc.value) == RATE_LIMITED_TEXT


def test_a_429_then_200_cannot_hide_the_rate_limit(provider_factory, listing_url, clock):
    provider = provider_factory([Limited(), build_payload([])])
    with pytest.raises(PlatformRateLimited):
        provider.resolve(listing_url)
    with pytest.raises(PlatformRateLimited) as exc:
        provider.resolve(listing_url)                           # the 200 is never even asked for
    assert exc.value.refused and len(provider.session.calls) == 1


# ══════════════════════════════════════════════════════════════════════════
# 1 · 2 · 3 · Retry-After: huge, malformed, an HTTP date — never an
#             exception, never a bypass
# ══════════════════════════════════════════════════════════════════════════
HUGE = ["9" * 400, "99999999999999999999", str(10 ** 18), "999999999999", str(2 ** 63), "9" * 70]


def test_one_day_retry_after_is_honored(clock):
    pause, reason = rg.pause_for(1, 86400)
    assert pause == timedelta(days=1)
    assert "86400" in reason


@pytest.mark.parametrize("header", HUGE)
def test_1_a_huge_retry_after_is_clamped_and_the_pause_is_recorded(header, provider_factory, listing_url, clock):
    provider = provider_factory([Limited(header), build_payload([])])
    with pytest.raises(PlatformRateLimited) as exc:              # not OverflowError
        provider.resolve(listing_url)
    assert not exc.value.refused
    assert stored().until == clock.at + rg.RETRY_AFTER_MAX
    clock.advance(minutes=29)
    with pytest.raises(PlatformRateLimited) as held:
        provider.resolve(listing_url)
    assert held.value.refused and len(provider.session.calls) == 1


@pytest.mark.parametrize("value", [float("inf"), float("nan"), 1e308, -1e308, 10 ** 400, "x", object()])
def test_1b_pause_for_never_builds_an_overflowing_timedelta(value):
    pause, _why = rg.pause_for(1, value)
    assert rg.RETRY_AFTER_MIN <= pause <= rg.RETRY_AFTER_MAX


MALFORMED = ["soon", "-5", "0", "1.5", "", "   ", "Wed, 99 Foo 2026 99:99:99 GMT", "\x00\x01", "x" * 300,
             "+60", "60s", "0x10", "1e9", "Retry-After: 60"]


@pytest.mark.parametrize("header", MALFORMED)
def test_2_a_malformed_retry_after_falls_back_to_backoff_never_to_no_pause(header, provider_factory,
                                                                         listing_url, clock):
    provider = provider_factory([Limited(header), build_payload([])])
    with pytest.raises(PlatformRateLimited):
        provider.resolve(listing_url)
    assert stored().until == clock.at + rg.BASE_COOLDOWN         # the backoff, not "go"
    with pytest.raises(PlatformRateLimited) as held:
        provider.resolve(listing_url)
    assert held.value.refused and len(provider.session.calls) == 1


def test_2b_parse_retry_after_never_raises_on_anything():
    for value in MALFORMED + HUGE + [None, b"\xff\xfe", 12.5, -3, object(), "Sun, 31 Dec 9999 23:59:59 GMT",
                                     "Mon, 01 Jan 0001 00:00:00 GMT", "Mon, 14 Dec 2026 10:03:00"]:
        got = rg.parse_retry_after(value)
        assert got is None or 0 < got <= rg.RETRY_AFTER_CEILING_S


def test_3_an_http_date_retry_after_is_measured_on_the_gates_clock(provider_factory, listing_url, clock):
    from email.utils import format_datetime

    when = (clock.at + timedelta(minutes=7)).astimezone(timezone.utc)
    provider = provider_factory([Limited(format_datetime(when, usegmt=True)), build_payload([])])
    with pytest.raises(PlatformRateLimited) as exc:
        provider.resolve(listing_url)
    assert exc.value.retry_after == 420.0
    assert stored().until == clock.at + timedelta(minutes=7)


def test_3b_a_past_or_absurd_http_date_is_safe(provider_factory, listing_url, clock):
    provider = provider_factory([Limited("Wed, 21 Oct 2015 07:28:00 GMT")])
    with pytest.raises(PlatformRateLimited):
        provider.resolve(listing_url)
    assert stored().until == clock.at + rg.BASE_COOLDOWN          # in the past: the backoff
    clock.advance(minutes=2, seconds=1)
    provider = provider_factory([Limited("Sun, 31 Dec 9999 23:59:59 GMT")])
    with pytest.raises(PlatformRateLimited):
        provider.resolve(listing_url)                            # the probe: 429 again
    assert stored().until == clock.at + rg.RETRY_AFTER_MAX       # year 9999: capped


def test_3c_backoff_is_unchanged_and_retry_after_takes_both_formats():
    assert [rg.pause_for(n, None)[0] for n in (1, 2, 3, 4, 5)] == [
        timedelta(minutes=m) for m in (2, 4, 8, 15, 15)]
    assert rg.pause_for(1, 5)[0] == rg.RETRY_AFTER_MIN and rg.pause_for(1, 7200)[0] == timedelta(hours=2)
    now = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
    assert rg.parse_retry_after("120") == 120.0
    assert rg.parse_retry_after("Mon, 14 Dec 2026 10:03:00 GMT", now=now) == 180.0


# ══════════════════════════════════════════════════════════════════════════
# 4 · 5 · The store is down when a 429 happens, or cannot be written
# ══════════════════════════════════════════════════════════════════════════
class Flaky:
    """The Firestore REST surface, answering 503 while ``down``."""

    def __init__(self, inner):
        self.inner, self.down = inner, False

    def __call__(self, method, url, token, body):
        if self.down:
            return 503, {"error": {"code": 503, "status": "UNAVAILABLE", "message": "injected outage"}}
        return self.inner(method, url, token, body)


@pytest.fixture
def flaky_firestore(monkeypatch):
    service = Flaky(VersionedFirestore())
    worker = state_mod._FirestoreStore(fs.FirestoreClient("p", lambda: "worker-token", transport=service),
                                       uid=None)
    monkeypatch.setattr(state_mod, "_backend", lambda: worker)
    monkeypatch.setattr(state_mod, "_owner_of", {})
    monkeypatch.setattr(fs, "_sleep", lambda _s: None)
    return service


def test_4_firestore_down_when_the_429_arrives_blocks_at_once_and_records_it_later(
        flaky_firestore, listing_url, clock):
    calls = []

    class Session:
        def get(self, url, headers=None, params=None, timeout=None):
            calls.append(url)
            if len(calls) == 1:
                return FakeResponse(200, build_payload([]))
            flaky_firestore.down = True                          # Firestore fails mid-request…
            return Limited(600)                                  # …and BookMyShow answers 429

    provider = BookMyShowProvider(session=Session(), sleeper=lambda _s: None)
    provider.resolve(listing_url)                                # Firestore up: a normal read
    with pytest.raises(PlatformRateLimited) as exc:
        provider.resolve(listing_url)
    assert not exc.value.refused
    met_at = clock.at
    clock.advance(minutes=3)
    with pytest.raises(PlatformRateLimited) as held:
        provider.resolve(listing_url)                            # nothing sent while unshared
    assert held.value.refused and "could not be recorded" in held.value.reason
    assert ratelimit.current_hold(clock.at) is not None
    flaky_firestore.down = False                                 # Firestore answers again:
    with pytest.raises(PlatformRateLimited) as held:             # the 429 is written first, and
        provider.resolve(listing_url)                            # its own pause holds this request
    assert held.value.refused and held.value.until == met_at + timedelta(seconds=600)
    assert stored().strikes == 1 and stored().last_429_at == met_at
    assert len(calls) == 2


def test_4b_firestore_down_holds_a_fresh_process_and_its_reads(flaky_firestore, provider_factory, at):
    flaky_firestore.down = True
    gate = new_process(lambda: at)
    assert gate.begin(at)[0] == at + ratelimit.UNVERIFIED_RETRY  # never "no cooldown"
    provider = provider_factory([build_payload([])])
    with pytest.raises(PlatformRateLimited) as exc:
        provider.fetch(movie(), ["20261217"])
    assert exc.value.refused and provider.session.calls == []


def test_5_a_cooldown_write_failure_degrades_the_gate_to_deny(monkeypatch, provider_factory, listing_url, clock):
    readable = ReadOnly(state_mod.worker_store())
    monkeypatch.setattr(state_mod, "worker_store", lambda: readable)
    provider = provider_factory([Limited(60)] + [build_payload([])] * 3)
    with pytest.raises(PlatformRateLimited):
        provider.resolve(listing_url)
    assert stored().until is None                                # nothing could be written…
    clock.advance(minutes=10)
    with pytest.raises(PlatformRateLimited) as held:             # …so nothing is sent
        provider.resolve(listing_url)
    assert held.value.refused and len(provider.session.calls) == 1
    assert ratelimit.installed().begin(clock.at) is not None     # the next tick is held too


def test_5b_a_store_that_reads_but_cannot_write_holds_every_tick(live, monkeypatch):
    m = live.seed(_worker_monitor("ET2", live.now, interval=2), checked=False)
    readable = ReadOnly(state_mod.worker_store())
    monkeypatch.setattr(state_mod, "worker_store", lambda: readable)
    report = run_once(at=live.now, notifier=live.notify)
    assert report.rate_limited_until == live.now + ratelimit.UNVERIFIED_RETRY
    assert m.id not in report.checked and m.id not in report.failed
    assert m.id not in live.docs.get("monitor_state", {})       # nothing recorded: still due


def test_5c_an_unreachable_store_holds_the_tick_and_records_nothing(live, monkeypatch):
    m = live.seed(_worker_monitor("ET2", live.now, interval=2), checked=False)
    monkeypatch.setattr(state_mod, "worker_store", lambda: Down())
    report = run_once(at=live.now, notifier=live.notify)
    assert report.rate_limited_until == live.now + ratelimit.UNVERIFIED_RETRY
    assert m.id not in report.checked and m.id not in report.failed
    assert m.id not in live.docs.get("monitor_state", {})


# ══════════════════════════════════════════════════════════════════════════
# 6 · 7 · A new worker, a restart, a damaged or half-written record
# ══════════════════════════════════════════════════════════════════════════
def test_6_a_new_worker_starting_during_a_pause_sends_nothing(monkeypatch, at):
    from monitor.state import upsert_monitor

    bms = BookMyShow(monkeypatch)
    upsert_monitor(watch(at, interval=2), mirror=False)
    # Another worker met the 429, through its own adapter, a minute ago.
    other = BookMyShowProvider(session=FakeSession([Limited(600)]), sleeper=lambda _s: None)
    new_process(lambda: at - timedelta(minutes=1))
    with pytest.raises(PlatformRateLimited):
        other.fetch(movie(), ["20261217"])
    new_process()                                                # this worker: a fresh process
    report = tick(at)
    assert bms.tick_counts() == (0, [])
    assert report.rate_limited_until == at + timedelta(minutes=9)
    assert report.checked == [] and report.failed == []


def test_7_a_restart_during_a_pause_keeps_it_and_the_strike_count(provider_factory, listing_url, clock):
    provider = provider_factory([Limited(), build_payload([])])
    with pytest.raises(PlatformRateLimited):
        provider.resolve(listing_url)
    new_process(clock)                                           # restarted: nothing in memory
    clock.advance(minutes=1)
    with pytest.raises(PlatformRateLimited) as held:
        provider.resolve(listing_url)
    assert held.value.refused and held.value.until == clock.at + timedelta(minutes=1)
    clock.advance(minutes=1, seconds=1)
    provider2 = provider_factory([Limited()])
    new_process(clock)
    with pytest.raises(PlatformRateLimited):
        provider2.resolve(listing_url)                           # the probe: 429 again
    assert stored().strikes == 2 and stored().until == clock.at + timedelta(minutes=4)


@pytest.mark.parametrize("damage", [
    "{not json", "[]", '"text"', "null", "",
    '{"until": 12345}', '{"until": "next tuesday"}', '{"strikes": "two"}', '{"strikes": -1}',
    '{"open": "yes"}', '{"pause_s": "inf"}', '{"probe_owner": 7}'])
def test_7b_a_damaged_record_is_unsafe_never_no_pause(damage, provider_factory, at):
    path = state_mod.worker_store()._worker_file(ratelimit.COOLDOWN_DOC)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(damage, encoding="utf-8")
    gate = new_process(lambda: at)
    provider = provider_factory([build_payload([])])
    with pytest.raises(PlatformRateLimited) as exc:
        provider.fetch(movie(), ["20261217"])
    assert exc.value.refused and provider.session.calls == []
    assert "could not be verified" in exc.value.reason
    assert gate.begin(at) is not None                            # every tick held
    assert path.read_text(encoding="utf-8") == damage            # never "repaired" into "go"


def test_7c_the_local_record_is_replaced_atomically(monkeypatch, at):
    gate = new_process(lambda: at)
    gate.rate_limited(rg.PLATFORM, at=at, retry_after=600)
    path = state_mod.worker_store()._worker_file(ratelimit.COOLDOWN_DOC)
    before = path.read_text(encoding="utf-8")
    real_replace = os.replace

    def crash(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", crash)                   # the write dies half-way
    gate.rate_limited(rg.PLATFORM, at=at + timedelta(seconds=5), retry_after=900)
    assert path.read_text(encoding="utf-8") == before           # the old record, whole
    assert [p.name for p in path.parent.iterdir() if p.name.startswith(f".{path.name}")] == []
    gate.use_clock(lambda: at + timedelta(minutes=11))          # past the recorded pause…
    with pytest.raises(PlatformRateLimited) as exc:              # …the unrecorded 429 still holds
        gate.before_request(rg.PLATFORM)
    assert exc.value.refused
    monkeypatch.setattr(os, "replace", real_replace)
    with pytest.raises(PlatformRateLimited):
        gate.before_request(rg.PLATFORM)                         # recorded now: its 900 s pause
    assert stored().until == at + timedelta(seconds=905) and stored().strikes == 2


def test_7d_concurrent_local_writers_never_lose_a_429():
    """Eight writers at once on the local record (the file lock): every 429
    read-modify-write lands; none overwrites another."""
    at = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
    gates = [ratelimit.SharedGate(owner=f"T{i}", clock=lambda: at) for i in range(8)]
    threads = [threading.Thread(target=g.rate_limited, args=(rg.PLATFORM,),
                                kwargs={"at": at + timedelta(seconds=i), "retry_after": None})
               for i, g in enumerate(gates)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert stored().strikes == 8                                 # counted atomically
    assert stored().until >= at + rg.MAX_BACKOFF


# ══════════════════════════════════════════════════════════════════════════
# 8 · 9 · Recovery across workers: one probe, then shared, paced slots
# ══════════════════════════════════════════════════════════════════════════
def test_8_two_workers_recovering_together_send_exactly_one_probe(firestore, at):  # noqa: F811
    """B decides "take the probe" on a fresh read; A's probe lands while B's
    transaction is open; Firestore aborts B's commit, B re-applies on A's
    record and finds the lease taken."""
    firestore.hook_gate_transactions = True
    seed(rg.Cooldown(until=at, strikes=1, open=True, last_429_at=at - timedelta(minutes=2), pause_s=120))
    later = at + timedelta(seconds=1)
    a = ratelimit.SharedGate(owner="A", clock=lambda: later)
    b = ratelimit.SharedGate(owner="B", clock=lambda: later)
    firestore.during_transaction = lambda: a.before_request(rg.PLATFORM)
    with pytest.raises(PlatformRateLimited) as exc:
        b.before_request(rg.PLATFORM)
    assert exc.value.refused and "another process's recovery probe" in exc.value.reason
    assert stored().probe_owner == "A"


def test_8b_the_probe_answer_starts_the_ramp_and_peers_take_paced_slots(provider_factory, at):
    seed(rg.Cooldown(until=at, strikes=2, open=True, last_429_at=at - timedelta(minutes=4), pause_s=240))
    t = Clock(at + timedelta(seconds=1))
    a = ratelimit.SharedGate(owner="A", clock=t, virtual_sleep=True)
    b = ratelimit.SharedGate(owner="B", clock=t, virtual_sleep=True)
    rg.set_request_gate(a)
    provider_factory([build_payload([])]).fetch(movie(), ["20261217"])           # A's probe answered
    after = stored()
    assert after.ramp_until is not None and after.next_slot_at == t.at + rg.RECOVERY_SPACING   # prolonged
    rg.set_request_gate(b)
    with pytest.raises(PlatformRateLimited) as exc:              # B: still spacing out
        provider_factory([build_payload([])]).fetch(movie(), ["20261217"])
    assert exc.value.refused and "recovering" in exc.value.reason
    t.advance(seconds=60)
    sent = []
    for gate in (a, b, a, b):
        rg.set_request_gate(gate)
        provider_factory([build_payload([])]).fetch(movie(), ["20261217"])
        sent.append(gate.now())
    assert all(later - earlier >= rg.RAMP_STEP for earlier, later in zip(sent, sent[1:])), sent


def test_8c_after_a_prolonged_pause_the_full_sweep_waits_after_the_probe(provider_factory, clock):
    gate = rg.request_gate()
    gate.rate_limited(rg.PLATFORM, at=clock.at, retry_after=None)
    gate.rate_limited(rg.PLATFORM, at=clock.at, retry_after=None)       # a second 429: prolonged
    clock.advance(minutes=4, seconds=1)
    provider = provider_factory([build_payload([])] * 10)
    with pytest.raises(PlatformRateLimited) as exc:
        provider.fetch(movie(SIBLINGS), ["20261217"])
    assert len(provider.session.calls) == 1 and exc.value.refused       # the probe, then held
    clock.advance(seconds=int(rg.RECOVERY_SPACING.total_seconds()))
    provider.fetch(movie(SIBLINGS), ["20261217"])                       # the full read, paced
    assert len(provider.session.calls) == 1 + 4


def test_8d_the_strike_count_survives_a_success_on_another_endpoint(clock):
    """During a block the city listing answered while showtimes kept
    answering 429: a success does not reset the strikes."""
    gate = rg.request_gate()
    gate.rate_limited(rg.PLATFORM, at=clock.at, retry_after=None)        # 2 min
    clock.advance(minutes=2, seconds=1)
    gate.before_request(rg.PLATFORM)
    gate.answered(rg.PLATFORM)                                          # the listing answered
    gate.rate_limited(rg.PLATFORM, at=clock.at, retry_after=None)        # showtimes: 429 again
    assert stored().until == clock.at + timedelta(minutes=4)            # escalated, not reset


def spawn_reads(n, *, kind, where, at, status=200):
    """``n`` OS processes, released together, each making one read."""
    ctx = multiprocessing.get_context("spawn")
    barrier, results = ctx.Barrier(n), ctx.Queue()
    procs = [ctx.Process(target=rate_limit_procs.read_once,
                         args=(kind, where, f"P{i}", at.isoformat(), status, barrier, results))
             for i in range(n)]
    for p in procs:
        p.start()
    out = [results.get(timeout=180) for _ in procs]
    for p in procs:
        p.join(timeout=60)
        assert p.exitcode == 0
    assert not [r for r in out if r[1] == "error"], out
    return out


def test_8e_separate_processes_at_the_probe_boundary_send_exactly_one_request(at):
    """Six OS processes (spawned interpreters: nothing shared but the store)
    reach the end of a prolonged pause together: exactly one request leaves."""
    seed(rg.Cooldown(until=at, strikes=2, open=True, last_429_at=at - timedelta(minutes=4), pause_s=240))
    out = spawn_reads(6, kind="json", where=str(config_store.DATA_DIR), at=at + timedelta(seconds=1))
    sent = [r for r in out if r[2]]
    assert len(sent) == 1 and sent[0][2] == 1 and sent[0][1] == "sent", out
    assert all(r[1] == "held" for r in out if not r[2]), out
    after = stored()
    assert after.ramp_until is not None and after.probe_owner == ""     # its answer started the ramp


def test_9_separate_processes_in_the_ramp_never_send_at_the_same_instant(at):
    """Multiple processes at the recovery boundary: each request takes its
    own shared slot, at least RAMP_STEP apart; who cannot get one soon is held."""
    seed(rg.Cooldown(until=at - timedelta(minutes=3), strikes=1, open=True, pause_s=120,
                     last_429_at=at - timedelta(minutes=5), ramp_until=at + rg.RAMP, next_slot_at=at))
    out = spawn_reads(6, kind="json", where=str(config_store.DATA_DIR), at=at)
    times = sorted(datetime.fromisoformat(r[3]) for r in out if r[2])
    assert len(times) >= 2, out
    assert all(b - a >= rg.RAMP_STEP for a, b in zip(times, times[1:])), out
    assert all(r[1] == "held" and r[2] == 0 for r in out if not r[2]), out
    assert stored().next_slot_at == times[-1] + rg.RAMP_STEP


def test_9b_a_429_in_one_process_holds_every_other_process(at):
    out = spawn_reads(1, kind="json", where=str(config_store.DATA_DIR), at=at, status=429)
    assert out[0][1] == "limited" and out[0][2] == 1
    assert stored().until == at + timedelta(seconds=600)
    out = spawn_reads(4, kind="json", where=str(config_store.DATA_DIR), at=at + timedelta(minutes=5))
    assert [r[2] for r in out] == [0, 0, 0, 0] and {r[1] for r in out} == {"held"}


# ══════════════════════════════════════════════════════════════════════════
# 10 · A stale worker after a peer records a 429
# ══════════════════════════════════════════════════════════════════════════
def test_10_a_stale_worker_cannot_send_after_a_peer_records_a_429(provider_factory, at):
    b = new_process(lambda: at)
    assert b.begin(at) is None and b.last_view.until is None     # B's view: no pause
    a = ratelimit.SharedGate(owner="A", clock=lambda: at)
    a.rate_limited(rg.PLATFORM, at=at, retry_after=900)          # the peer's 429
    assert ratelimit.current_hold(at) is None                    # B's cached view is stale…
    provider = provider_factory([build_payload([])])
    with pytest.raises(PlatformRateLimited) as exc:              # …and authorises nothing
        provider.fetch(movie(), ["20261217"])
    assert exc.value.refused and exc.value.until == at + timedelta(seconds=900)
    assert provider.session.calls == []


def test_10b_a_60s_pause_cannot_overwrite_a_600s_one(firestore, at):  # noqa: F811
    firestore.hook_gate_transactions = True
    a = ratelimit.SharedGate(owner="A", clock=lambda: at)
    b = ratelimit.SharedGate(owner="B", clock=lambda: at)
    firestore.during_transaction = lambda: a.rate_limited(rg.PLATFORM, at=at, retry_after=600)
    b.rate_limited(rg.PLATFORM, at=at + timedelta(seconds=1), retry_after=60)
    assert stored().until == at + timedelta(seconds=600)        # never shortened
    assert stored().strikes == 2                                 # both 429s counted, atomically


def test_10c_a_stale_probe_answer_cannot_clear_a_newer_pause(firestore, at):  # noqa: F811
    old = at - timedelta(minutes=40)
    b = ratelimit.SharedGate(owner="B", clock=lambda: old)
    b.rate_limited(rg.PLATFORM, at=old, retry_after=None)        # an old 2-minute episode
    b.use_clock(lambda: old + timedelta(minutes=3))
    b.before_request(rg.PLATFORM)                               # B takes the recovery probe
    a = ratelimit.SharedGate(owner="A", clock=lambda: at)
    a.rate_limited(rg.PLATFORM, at=at, retry_after=900)          # the new, active pause
    b.use_clock(lambda: at + timedelta(seconds=10))
    b.answered(rg.PLATFORM)                                     # B's probe answer arrives late
    assert stored().until == at + timedelta(seconds=900) and stored().open


# ══════════════════════════════════════════════════════════════════════════
# 11 · A queued request while another request meets a 429
# ══════════════════════════════════════════════════════════════════════════
def test_11_a_queued_explorer_request_does_not_escape_after_a_429(at):
    from explorer.source import GatedSession

    new_process(lambda: at)
    first_in_flight, release_first, second_queued = threading.Event(), threading.Event(), threading.Event()
    sent: list[str] = []

    class Inner:
        def get(self, url, headers=None, params=None, timeout=None):
            sent.append((params or {}).get("eventCode", ""))
            first_in_flight.set()
            release_first.wait(10)
            return Limited(300)

    class Slots:
        def __init__(self):
            self._sem = threading.BoundedSemaphore(1)

        def __enter__(self):
            if first_in_flight.is_set():
                second_queued.set()
            self._sem.acquire()

        def __exit__(self, *exc):
            self._sem.release()

    class Bucket:
        def acquire(self):
            return None

    outcomes: dict[str, object] = {}

    def read(name, code):
        provider = BookMyShowProvider(session=GatedSession(Inner(), Bucket(), slots), sleeper=lambda _s: None)
        try:
            outcomes[name] = provider.fetch(movie(code=code), ["20261217"])
        except PlatformRateLimited as exc:
            outcomes[name] = exc

    slots = Slots()
    one = threading.Thread(target=read, args=("one", "ET1"))
    one.start()
    assert first_in_flight.wait(10)
    two = threading.Thread(target=read, args=("two", "ET2"))     # authorised now: no pause yet…
    two.start()
    assert second_queued.wait(10)                                # …and waiting for the slot
    release_first.set()                                          # the first answers 429
    one.join(10)
    two.join(10)
    assert sent == ["ET1"]                                       # the queued one never left
    assert not outcomes["one"].refused and outcomes["two"].refused


# ══════════════════════════════════════════════════════════════════════════
# 12 · 13 · Catalogue and discovery
# ══════════════════════════════════════════════════════════════════════════
def test_12_a_catalogue_city_listing_429_sets_the_shared_pause_and_stops_the_sync(monkeypatch, at):
    import sync_catalogue
    from monitor import catalogue

    session = FakeSession([Limited(300)] + [build_payload([])] * 20)
    provider = BookMyShowProvider(session=session, sleeper=lambda _s: None)
    monkeypatch.setattr(catalogue, "get_provider", lambda _slug: provider)
    new_process(lambda: at)
    sync_catalogue.main(["--city", "hyderabad"])
    assert len(session.calls) == 1                               # no other strategy, no detail
    assert stored().until == at + timedelta(seconds=300) and stored().strikes == 1
    # The next scheduled sync, a new process, during the pause:
    new_process(lambda: at + timedelta(minutes=2))
    with pytest.raises(SystemExit) as exit_:
        sync_catalogue.main(["--city", "hyderabad"])
    assert exit_.value.code == 0 and len(session.calls) == 1     # a skip, nothing sent


def test_12b_the_city_listing_tries_no_other_strategy_after_a_429(clock):
    session = FakeSession([Limited()] * 5)
    with pytest.raises(PlatformRateLimited):
        BookMyShowProvider(session=session, sleeper=lambda _s: None).list_movies("hyderabad")
    assert len(session.calls) == 1                               # quickbook, then nothing


def test_13_a_discovery_429_ends_the_tick_no_sibling_no_date_no_monitor(monkeypatch, at):
    from monitor import discovery
    from monitor.state import upsert_monitor

    BookMyShow(monkeypatch)
    upsert_monitor(watch(at, interval=2), mirror=False)
    listing_session = FakeSession([Limited(600)] + [build_payload([])] * 10)
    showtimes_session = FakeSession([build_payload([])] * 10)
    monkeypatch.setattr(discovery, "get_provider",
                        lambda _s: BookMyShowProvider(session=listing_session, sleeper=lambda _s: None))
    monkeypatch.setattr(checker, "get_provider",
                        lambda _s: BookMyShowProvider(session=showtimes_session, sleeper=lambda _s: None))
    new_process()
    report = tick(at)
    assert len(listing_session.calls) == 1 and showtimes_session.calls == []
    # (the tick's decision time is a few microseconds into the tick)
    assert abs(stored().until - (at + timedelta(seconds=600))) < timedelta(seconds=1)
    assert report.rate_limited_until == stored().until


def test_13b_a_429_on_a_sibling_ends_the_read_and_says_what_was_not_read(provider_factory, clock):
    provider = provider_factory([build_payload([], bookable_dates=("20261217", "20261218")),
                                 build_payload([]), Limited()] + [build_payload([])] * 8)
    snap = provider.fetch(movie(SIBLINGS), ["20261217", "20261218"])
    asked = [(c["params"]["eventCode"], c["params"]["dateCode"]) for c in provider.session.calls]
    assert asked == [("ET00439706", "20261217"), ("ET00439706", "20261218"), ("ET00526336", "20261217")]
    messages = [f.message for f in snap.failures]
    assert messages[0] == RATE_LIMITED_TEXT
    assert messages[1:] == [NOT_REQUESTED_TEXT] * 5             # 1 sibling date + 2 siblings × 2 dates
    assert checker._rate_limited(checker.Listing(snapshot=snap))


def test_13c_a_429_on_the_first_request_is_the_whole_read(provider_factory, clock):
    provider = provider_factory([Limited()] + [build_payload([])] * 8)
    with pytest.raises(PlatformRateLimited):
        provider.fetch(movie(SIBLINGS), ["20261217", "20261218"])
    assert len(provider.session.calls) == 1


def test_13d_the_explorer_read_stops_at_a_sibling_429(provider_factory, clock):
    provider = provider_factory([build_payload([]), Limited()] + [build_payload([])] * 4)
    day = provider.read_day(movie(SIBLINGS), "20261217")
    assert len(provider.session.calls) == 2
    assert [m for _c, m in day.errors] == [RATE_LIMITED_TEXT, NOT_REQUESTED_TEXT, NOT_REQUESTED_TEXT]


def test_13e_while_paused_neither_the_city_listing_nor_showtimes_are_requested(monkeypatch, at):
    from monitor.state import upsert_monitor

    bms = BookMyShow(monkeypatch)
    upsert_monitor(watch(at, interval=2), mirror=False)
    ratelimit.SharedGate(clock=lambda: at).rate_limited(rg.PLATFORM, at=at, retry_after=600)
    report = tick(at + timedelta(minutes=1))
    assert bms.tick_counts() == (0, [])
    assert report.rate_limited_until == at + timedelta(minutes=10)
    report = tick(at + timedelta(minutes=10))                    # one probe: the city listing
    assert bms.tick_counts() == (1, [])
    assert abs(report.rate_limited_until - (at + timedelta(minutes=10) + rg.RECOVERY_SPACING)) < timedelta(seconds=1)
    report = tick(report.rate_limited_until)                     # then the monitor is checked
    _listings, requests_ = bms.tick_counts()
    assert requests_ and report.checked


# ══════════════════════════════════════════════════════════════════════════
# 14 · The Explorer, the diagnostics and the command-line tools obey it
# ══════════════════════════════════════════════════════════════════════════
def test_14_the_apps_explorer_is_denied_without_the_shared_gate(at):
    from explorer.source import GatedSession, TokenBucket

    ratelimit.reset_memory()                                     # the Streamlit app: no shared gate
    assert isinstance(rg.request_gate(), rg.DeniedGate)
    inner = FakeSession([build_payload([])] * 4)
    provider = BookMyShowProvider(session=GatedSession(inner, TokenBucket(), threading.BoundedSemaphore(2)),
                                  sleeper=lambda _s: None)
    try:
        provider.read_day(movie(SIBLINGS), "20261217")
    except PlatformRateLimited as exc:
        assert exc.refused
    with pytest.raises(PlatformRateLimited) as exc:
        provider.list_movies("hyderabad")
    assert exc.value.refused and inner.calls == []


@pytest.mark.parametrize("entry, argv", [
    ("sync_catalogue", ["--city", "hyderabad"]),
    ("sync_catalogue", ["--probe", "--city", "hyderabad"]),
    ("resolve_movie", ["ET00439706"]),
    ("resolve_movie", ["--refresh-all"]),
    ("tools.bms_diagnose", ["--city", "hyderabad"]),
])
@pytest.mark.parametrize("situation, code", [("paused", 0), ("unreachable", 2), ("unwritable", 2)])
def test_14b_every_command_line_entry_point_obeys_the_gate(entry, argv, situation, code, monkeypatch, at, capsys):
    import importlib

    import requests as real_requests

    import platforms.bookmyshow as bms_module

    module = importlib.import_module(entry)
    sent = []

    class Refuse:
        def get(self, *a, **k):
            sent.append(a)
            raise AssertionError("a BookMyShow request was sent")

    monkeypatch.setattr(bms_module.BookMyShowProvider, "_send",
                        lambda self, *a, **k: sent.append(a) or (_ for _ in ()).throw(AssertionError("sent")))
    monkeypatch.setattr(real_requests, "get", Refuse().get)
    if entry == "resolve_movie":
        monkeypatch.setattr(module, "list_entries", lambda: [], raising=False)
    if situation == "paused":
        ratelimit.SharedGate(clock=lambda: at).rate_limited(rg.PLATFORM, at=at, retry_after=600)
    elif situation == "unreachable":
        monkeypatch.setattr(state_mod, "worker_store", lambda: Down())
    else:
        readable = ReadOnly(state_mod.worker_store())
        monkeypatch.setattr(state_mod, "worker_store", lambda: readable)
    new_process(lambda: at + timedelta(minutes=1))
    try:
        module.main(argv)
    except SystemExit as exit_:
        result = exit_.code
    else:
        result = "ran"
    if entry == "resolve_movie" and argv == ["--refresh-all"]:
        assert result in (code, 2)                               # no cached movie: argparse's own exit
    else:
        assert result == code
        out = capsys.readouterr().out
        assert ("::notice::" if code == 0 else "::error::") in out and "Nothing was requested" in out
    assert sent == []


def test_14c_the_diagnostics_raw_requests_go_through_the_gate_too(monkeypatch, clock):
    """``tools/bms_diagnose.py`` compares raw HTTP stacks (no adapter). Its
    BookMyShow requests are gated: after the first 429, none is sent."""
    import requests as real_requests

    from tools import bms_diagnose

    sent = []

    class Fake:
        status_code, text, headers = 429, "", {}

    def fake_get(url, *a, **k):
        sent.append(url)
        if "ipify" in url:
            ok = Fake()
            ok.status_code = 200
            return ok
        return Fake()

    class Session:
        cookies: dict = {}

        def get(self, url, *a, **k):
            return fake_get(url)

    monkeypatch.setattr(real_requests, "get", fake_get)
    monkeypatch.setattr(real_requests, "Session", Session)
    bms_diagnose.probe_requests("hyderabad")
    bms = [u for u in sent if "bookmyshow" in u]
    assert len(bms) == 1                                         # the first 429, then nothing
    assert stored().until is not None


def test_14d_a_transport_retry_asks_the_gate_again(monkeypatch, at):
    """``ImpersonatingSession`` re-sends after a 401/403 with another
    browser profile. A pause recorded meanwhile stops the retry."""
    from platforms import http

    gate = new_process(lambda: at)
    attempts = []

    class Curl:
        def get(self, url, headers=None, params=None, timeout=None):
            attempts.append(url)
            ratelimit.SharedGate(clock=lambda: at).rate_limited(rg.PLATFORM, at=at, retry_after=300)
            return FakeResponse(403)

    session = http.ImpersonatingSession(sleeper=lambda _s: None)
    monkeypatch.setattr(session, "_open", lambda: Curl())
    monkeypatch.setattr(session, "_rotate", lambda: None)
    with pytest.raises(PlatformRateLimited) as exc:
        session.get("https://in.bookmyshow.com/api/x")
    assert exc.value.refused and len(attempts) == 1 and gate.hold(at, force=True) is not None


def test_14e_a_process_that_never_installed_the_gate_is_denied(provider_factory, listing_url):
    ratelimit.reset_memory()
    provider = provider_factory([build_payload([])] * 3)
    for call in (lambda: provider.resolve(listing_url), lambda: provider.list_movies("hyderabad"),
                 lambda: provider.fetch(movie(), ["20261217"])):
        with pytest.raises(PlatformRateLimited) as exc:
            call()
        assert exc.value.refused
    assert provider.session.calls == []


# ══════════════════════════════════════════════════════════════════════════
# 15 · Every BookMyShow request path is inventoried and gated
# ══════════════════════════════════════════════════════════════════════════
ENTRY_POINTS = {
    "monitor fetch": lambda p, u: p.fetch(movie(SIBLINGS), ["20261217"]),
    "explorer read_day": lambda p, u: p.read_day(movie(SIBLINGS), "20261217"),
    "city listing / discovery / catalogue": lambda p, u: p.list_movies("hyderabad"),
    "URL resolution (resolve_movie, admin)": lambda p, u: p.resolve(u),
    "catalogue detail": lambda p, u: __import__("monitor.catalogue", fromlist=["x"]).read_detail(p, movie()),
    "probe_listing (diagnostics)": lambda p, u: p.probe_listing("hyderabad"),
    "check_monitor / fetch_listing": lambda p, u: checker.fetch_listing(movie(), ["20261217"]),
}


@pytest.mark.parametrize("name", list(ENTRY_POINTS))
def test_15_every_entry_point_sends_nothing_while_the_pause_holds(name, provider_factory, listing_url,
                                                                  monkeypatch, clock):
    ratelimit.SharedGate(clock=clock).rate_limited(rg.PLATFORM, at=clock.at, retry_after=300)
    provider = provider_factory([build_payload([])] * 10)
    monkeypatch.setattr(checker, "get_provider", lambda _p: provider)
    try:
        ENTRY_POINTS[name](provider, listing_url)
    except PlatformError:
        pass
    assert provider.session.calls == []                          # held before anything was sent


#: Every file that can put a request on the wire, and why its requests are
#: (or are not) BookMyShow's. The scan below fails on any file not listed.
HTTP_SITES = {
    "platforms/bookmyshow.py": "gated: BookMyShowProvider._send, the adapter's one request site",
    "platforms/http.py": "gated: ImpersonatingSession.get asks the gate before every retry",
    "tools/bms_diagnose.py": "gated: ratelimit.require in main; raw sessions wrapped in GatedTransport",
    # (In GitHub Actions the catalogue, resolve and diagnose workflows hold no
    # production credential, so their gate fails closed: test_15f.)
    "platforms/pvr_inox.py": "not BookMyShow: PVR INOX's own API",
    "monitor/policy.py": "not BookMyShow: Firebase identity lookup",
    "monitor/supervisor.py": "not BookMyShow: the GitHub API",
    "monitor/watchdog.py": "not BookMyShow: the GitHub API",
    "config/firestore.py": "not BookMyShow: Firestore REST",
    "auth/firebase.py": "not BookMyShow: Firebase Auth",
    "auth/google.py": "not BookMyShow: Google sign-in",
    "tools/export_auth_backup.py": "not BookMyShow: Firebase Auth",
    "tools/grant_admin.py": "not BookMyShow: Firebase Auth",
    "tools/refresh_disposable_list.py": "not BookMyShow: a public block list",
    "tools/dependency_fixes.py": "not BookMyShow: PyPI, from the credential-free dependency audit",
    "worker_candidate/overlay/monitor/catalogue_refresh.py": "not BookMyShow: raw.githubusercontent.com",
    "app.py": "no request: names curl_cffi in a message only",
}
_HTTP = ("requests.get", "requests.post", "requests.request", "requests.Session", "urlopen", "httpx",
         "curl_cffi", "_curl.Session", "creq.Session", "session.get(", "socket.create_connection",
         "http.client", "aiohttp")


def _python_files() -> list[str]:
    files = subprocess.run(["git", "ls-files", "*.py"], cwd=ROOT, capture_output=True, text=True,
                           check=True).stdout.split()
    return [f for f in files if not f.startswith("tests/") and "/tests/" not in f]


def test_15b_every_file_that_can_send_http_is_inventoried():
    found = {f for f in _python_files() if any(p in (ROOT / f).read_text(encoding="utf-8") for p in _HTTP)}
    assert found - set(HTTP_SITES) == set(), "a new HTTP call site: gate it, then list it here"


def test_15c_the_adapter_sends_from_one_place_and_asks_the_gate_first():
    tree = ast.parse((ROOT / "platforms/bookmyshow.py").read_text(encoding="utf-8"))
    senders = set()
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef):
            for node in ast.walk(fn):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "get" and isinstance(node.func.value, ast.Attribute)
                        and node.func.value.attr in ("_session", "session")):
                    senders.add(fn.name)
    assert senders == {"_send"}
    send = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_send")
    calls = [n.func.attr for n in ast.walk(send) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)]
    assert "before_request" in calls and calls.index("before_request") < calls.index("get")


def test_15d_no_file_outside_the_gated_ones_names_bookmyshow_and_sends_http():
    """Any BookMyShow host named outside the adapter is in a gated file, or
    in a file that cannot send a request (an HTML link, a referer)."""
    gated = {"platforms/bookmyshow.py", "platforms/http.py", "tools/bms_diagnose.py"}
    for f in _python_files():
        text = (ROOT / f).read_text(encoding="utf-8")
        if "bookmyshow.com" not in text or f in gated:
            continue
        assert not any(p in text for p in _HTTP), f"{f} names a BookMyShow host and can send HTTP"


def test_15e_the_diagnostics_raw_sessions_are_all_wrapped():
    text = (ROOT / "tools/bms_diagnose.py").read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get":
            src = ast.get_source_segment(text, node) or ""
            if "ipify" in src:
                continue                                         # the control request: not BookMyShow
            base = ast.get_source_segment(text, node.func.value) or ""
            assert base != "requests", f"an ungated raw BookMyShow request: {src[:80]}"
    assert text.count("GatedTransport(") >= 3


def test_15f_a_github_actions_job_without_the_worker_store_fails_closed(monkeypatch, at, capsys):
    """The catalogue sync, URL resolution and diagnostics workflows hold no
    production credential (``tests/test_phase7_environments.py``), so in
    Actions they have only the runner's own local files — never the shared
    pause. They fail closed: nothing is sent to BookMyShow."""
    import yaml

    import sync_catalogue

    for name in ("catalogue-sync.yml", "resolve-movie.yml", "bms-diagnose.yml"):
        text = (ROOT / ".github/workflows" / name).read_text(encoding="utf-8")
        assert "FIREBASE_SERVICE_ACCOUNT" not in text, name
        assert all("environment" not in job for job in yaml.safe_load(text)["jobs"].values()), name
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    session = FakeSession([build_payload([])] * 5)
    monkeypatch.setattr("monitor.catalogue.get_provider",
                        lambda _s: BookMyShowProvider(session=session, sleeper=lambda _s: None))
    new_process(lambda: at)
    with pytest.raises(SystemExit) as exit_:
        sync_catalogue.main(["--city", "hyderabad"])
    assert exit_.value.code == 2 and session.calls == []
    assert "::error::" in capsys.readouterr().out
    provider = BookMyShowProvider(session=session, sleeper=lambda _s: None)
    with pytest.raises(PlatformRateLimited) as exc:              # nor through the adapter directly
        provider.list_movies("hyderabad")
    assert exc.value.refused and session.calls == []


# ══════════════════════════════════════════════════════════════════════════
# Preserved: successful reads, other errors, notifications
# ══════════════════════════════════════════════════════════════════════════
def test_a_successful_read_sends_the_same_requests_and_parses_the_same(provider_factory, clock):
    from platforms.bookmyshow import API_URL, region_for

    payload = build_payload([], bookable_dates=("20261217",))
    provider = provider_factory([payload])
    snap = provider.fetch(movie(), ["20261217"])
    (call,) = provider.session.calls
    region = region_for("hyderabad")
    assert call["url"] == API_URL
    assert call["headers"] == provider._headers(*region, "ET00439706")
    assert call["params"]["eventCode"] == "ET00439706" and call["params"]["dateCode"] == "20261217"
    direct = provider._snapshot(payload, provider._movie_ref(payload, {"event_code": "ET00439706",
                                "region_slug": "hyderabad", "date_code": "20261217"}, region,
                                source_url="", fallback_title="Doomsday"))
    assert [s.__dict__ for s in snap.showtimes] == [s.__dict__ for s in direct.showtimes]
    assert snap.failures == [] and stored().until is None


def test_a_403_is_a_bot_check_not_a_rate_limit(provider_factory, listing_url, clock):
    provider = provider_factory([FakeResponse(403)])
    with pytest.raises(PlatformBlocked) as exc:
        provider.resolve(listing_url)
    assert not isinstance(exc.value, PlatformRateLimited) and stored().until is None


@pytest.mark.parametrize("status, kind, calls", [
    (408, PlatformError, 1), (500, PlatformError, 3), (403, PlatformBlocked, 1)])
def test_other_errors_are_handled_exactly_as_before(provider_factory, listing_url, clock, status, kind, calls):
    provider = provider_factory([FakeResponse(status)] * 3)
    with pytest.raises(kind) as exc:
        provider.resolve(listing_url)
    assert not isinstance(exc.value, PlatformRateLimited) and len(provider.session.calls) == calls


def test_timeouts_are_still_retried(provider_factory, listing_url, clock):
    provider = provider_factory([requests.Timeout("t")] * 3)
    with pytest.raises(PlatformError):
        provider.resolve(listing_url)
    assert len(provider.session.calls) == 3 and TIMEOUT


def test_ticket_emails_still_go_through_the_existing_pipeline(live, monkeypatch):
    import notifications.email as email

    sent = []

    def fake_send(to, subject, html, text, *, before_submit=None, **_k):
        if before_submit:
            before_submit()
        sent.append((to, subject))

    monkeypatch.setattr(email, "send_email", fake_send)
    m = live.seed(_worker_monitor("ET2", live.now, interval=2), checked=False)
    run_once(at=live.now)
    assert len(sent) == 1 and "TICKETS" in sent[0][1].upper()
    run_once(at=live.now + timedelta(minutes=2))                 # still live: no second email
    assert len(sent) == 1 and live.stored(m).check_count == 2


def test_a_429_is_a_failed_check_never_sold_out_and_sends_no_ticket_email(monkeypatch, at):
    from monitor.state import upsert_monitor

    bms = BookMyShow(monkeypatch)
    allu = watch(at, interval=2)
    upsert_monitor(allu, mirror=False)
    sent: list = []
    tick(at, sent)

    class Refusing:
        def get(self, url, headers=None, params=None, timeout=None):
            return Limited()

    bms.provider._session = Refusing()
    report = tick(at + timedelta(minutes=2), sent)
    assert report.failed == [allu.id] and sent == []
    state_mod.invalidate_cache()
    target = state_mod.load_state()[allu.id].targets.get(next(iter(allu.targets)).key)
    assert target is None or target.availability is not Availability.SOLD_OUT
