"""The shared cooldown record: malformed active records fail closed, a 429
that cannot be published still holds the other processes on the runner, and
a renewed pause stays one continuous hold for the health checks.

No network, no production store: the real gate over the test's JSON store
(a file lock and atomic replace between real OS processes), the real
adapter over queued responses.
"""

from __future__ import annotations

import multiprocessing
from datetime import timedelta

import pytest

from config import store as config_store
from monitor import ratelimit
from monitor import state as state_mod
from monitor import supervisor as sup
from monitor import watchdog
from platforms import request_gate as rg
from platforms.base import PlatformRateLimited
from tests import rate_limit_procs
from tests.conftest import build_payload
from tests.test_bookmyshow_pause_health import HIT, T0, HeldWorld, assert_no_outage, watch
from tests.test_bookmyshow_rate_limit_gate import Clock, seed, stored


@pytest.fixture
def clock(at):
    c = Clock(at)
    ratelimit.reset_memory()
    gate = ratelimit.install(clock=c)
    gate.virtual_sleep = True
    return c


def iso(t):
    return t.isoformat()


# ── malformed active records fail closed ──────────────────────────────────
def valid(at):
    return {"open": True, "strikes": 1, "pause_s": 86400.0, "last_429_at": iso(at - timedelta(days=1)),
            "until": iso(at - timedelta(seconds=1))}


@pytest.mark.parametrize("change", [
    {"until": None}, {"until": ""}, {"last_429_at": None}, {"strikes": 0}, {"pause_s": 0.0},
    {"until": 12345}, {"strikes": "1"}, {"pause_s": True}, {"open": 1},
    {"until": "2026-09-23T10:00:00+05:30", "last_429_at": "2026-09-24T10:00:00+05:30"},
    {"hold_started_at": "2026-09-25T00:00:00+05:30", "last_429_at": "2026-09-24T22:20:00+05:30"},
], ids=["no_until", "empty_until", "no_429_time", "no_strike", "no_pause", "until_not_text",
        "strikes_text", "pause_bool", "open_not_flag", "until_before_429", "start_after_429"])
def test_a_malformed_active_record_sends_nothing_and_takes_no_probe(provider_factory, listing_url, clock, change):
    raw = {**valid(clock.at), **{k: v for k, v in change.items()}}
    raw = {k: v for k, v in raw.items() if v is not None}
    state_mod.worker_store().save_worker_doc(ratelimit.COOLDOWN_DOC, raw)
    before = state_mod.worker_store().load_worker_doc_strict(ratelimit.COOLDOWN_DOC)
    with pytest.raises(rg.CorruptState):
        rg.Cooldown.parse(raw)
    provider = provider_factory([build_payload([])])
    with pytest.raises(PlatformRateLimited) as exc:
        provider.resolve(listing_url)
    assert exc.value.refused and provider.session.calls == []
    assert state_mod.worker_store().load_worker_doc_strict(ratelimit.COOLDOWN_DOC) == before   # no probe taken


def test_a_valid_expired_record_allows_exactly_one_recovery_probe(provider_factory, listing_url, clock):
    state_mod.worker_store().save_worker_doc(ratelimit.COOLDOWN_DOC, valid(clock.at))
    provider = provider_factory([build_payload([]), build_payload([])])
    provider.resolve(listing_url)
    assert len(provider.session.calls) == 1 and stored().ramp_until is not None


def test_a_closed_record_without_times_is_no_pause():
    assert not rg.Cooldown.parse({"open": False, "strikes": 0}).open


# ── overlapping 429s ──────────────────────────────────────────────────────
def test_two_processes_recording_429s_together_keep_the_longest_and_the_earliest_start(clock):
    a = ratelimit.SharedGate(owner="A", clock=lambda: clock.at, virtual_sleep=True)
    b = ratelimit.SharedGate(owner="B", clock=lambda: clock.at, virtual_sleep=True)
    a.rate_limited("bookmyshow", at=clock.at, retry_after=600.0)
    b.rate_limited("bookmyshow", at=clock.at - timedelta(seconds=2), retry_after=86400.0)
    a.rate_limited("bookmyshow", at=clock.at + timedelta(seconds=1), retry_after=60.0)
    cur = stored()
    assert cur.until == clock.at - timedelta(seconds=2) + timedelta(days=1)
    assert cur.hold_started_at == clock.at - timedelta(seconds=2)
    assert cur.last_429_at == clock.at + timedelta(seconds=1)


# ── a 429 that cannot be published ────────────────────────────────────────
def test_an_unpublished_429_holds_another_process_on_the_runner_until_published(clock, monkeypatch):
    store = state_mod.worker_store()
    real = store.update_worker_doc
    a = ratelimit.SharedGate(owner="A", clock=lambda: clock.at, virtual_sleep=True)
    monkeypatch.setattr(store, "update_worker_doc", lambda *_a, **_k: (_ for _ in ()).throw(OSError("down")))
    a.rate_limited("bookmyshow", at=clock.at, retry_after=86400.0)
    assert a._pending                                                     # A holds
    b = ratelimit.SharedGate(owner="B", clock=lambda: clock.at, virtual_sleep=True)
    with pytest.raises(PlatformRateLimited) as held:                     # B holds too (spool), store down
        b.before_request("bookmyshow")
    assert held.value.refused and b.sent == 0
    monkeypatch.setattr(store, "update_worker_doc", real)
    with pytest.raises(PlatformRateLimited) as paused:                   # B publishes it, then obeys it
        b.before_request("bookmyshow")
    assert paused.value.refused and stored().until == clock.at + timedelta(days=1)
    assert rate_limit_spool() == []


def rate_limit_spool():
    path = ratelimit._spool_path()
    return ratelimit._spool_read(path) if path else None


def test_a_short_lived_process_that_cannot_publish_its_429_leaves_it_for_the_next(at, clock):
    ctx = multiprocessing.get_context("spawn")
    results = ctx.Queue()
    proc = ctx.Process(target=rate_limit_procs.limited_without_store_writes,
                       args=("json", str(config_store.DATA_DIR), clock.at.isoformat(), results))
    proc.start()
    outcome, sent, pending = results.get(timeout=120)
    proc.join(timeout=60)
    assert proc.exitcode == 0 and (outcome, sent, pending) == ("limited", 1, 1)
    assert len(rate_limit_spool()) == 1                                   # survives the process
    assert not stored().open                                              # never reached the store
    gate = ratelimit.SharedGate(owner="next", clock=lambda: clock.at, virtual_sleep=True)
    with pytest.raises(PlatformRateLimited) as exc:                       # the next process publishes and holds
        gate.before_request("bookmyshow")
    assert exc.value.refused and gate.sent == 0
    assert stored().open and stored().until == clock.at + timedelta(seconds=600)
    assert rate_limit_spool() == []


def test_an_unreadable_spool_holds_every_process(clock, monkeypatch):
    path = ratelimit._spool_path()
    path.write_text("{not json", encoding="utf-8")
    store = state_mod.worker_store()
    monkeypatch.setattr(store, "update_worker_doc", lambda *_a, **_k: (_ for _ in ()).throw(OSError("down")))
    gate = ratelimit.SharedGate(owner="C", clock=lambda: clock.at, virtual_sleep=True)
    with pytest.raises(PlatformRateLimited) as exc:
        gate.before_request("bookmyshow")
    assert exc.value.refused and gate.sent == 0


# ── renewed pauses stay one hold ──────────────────────────────────────────
def test_a_renewal_within_the_gap_keeps_the_hold_start_and_a_later_one_starts_anew(at):
    first = rg.after_429(rg.Cooldown(), at, 86400.0)
    renewed = rg.after_429(first, first.until + timedelta(minutes=2), 86400.0)
    again = rg.after_429(renewed, renewed.until + timedelta(minutes=5), 86400.0)
    assert first.hold_started_at == renewed.hold_started_at == again.hold_started_at == at
    assert again.last_429_at == renewed.until + timedelta(minutes=5)
    late = rg.after_429(first, first.until + rg.RENEWAL_GAP + timedelta(minutes=1), 60.0)
    assert late.hold_started_at == late.last_429_at                      # a dead gap is not continuous
    closed = rg.replace(first, open=False)
    fresh = rg.after_429(closed, first.until + timedelta(minutes=2), 60.0)
    assert fresh.hold_started_at == fresh.last_429_at


def renewed_pause(times=1):
    cur = rg.after_429(rg.Cooldown(), HIT, 86400.0)
    for _ in range(times):
        cur = rg.after_429(cur, cur.until + timedelta(minutes=1), 86400.0)
    return cur


@pytest.mark.parametrize("times", [1, 3])
def test_the_supervisor_keeps_recognising_a_renewed_pause(times):
    hold = renewed_pause(times)
    world = HeldWorld(cooldown=hold.to_dict())
    world.now = hold.last_429_at + timedelta(hours=1)
    world.running_worker()
    outcome = world.supervise(after_run_id=None)
    assert outcome.verdict == "paused"
    assert_no_outage(world)
    assert len(world.mail) == 1


def test_a_renewal_updates_the_same_notice_without_another_email():
    first = rg.after_429(rg.Cooldown(), HIT, 86400.0)
    world = HeldWorld(cooldown=first.to_dict())
    world.now = HIT + timedelta(hours=3)
    world.running_worker()
    assert world.supervise(after_run_id=None).verdict == "paused"
    renewed = rg.after_429(first, first.until + timedelta(minutes=1), 86400.0)
    world.cooldown_doc = renewed.to_dict()
    world.now = renewed.last_429_at + timedelta(hours=1)
    assert world.supervise(after_run_id=None).verdict == "paused"
    assert len(world.mail) == 1 and world.titles() == [sup.PAUSE_TITLE]
    assert "renewed the pause" in world.issues[0]["body"]


@pytest.mark.parametrize("times", [1, 3])
def test_the_watchdog_keeps_recognising_a_renewed_pause(times):
    hold = renewed_pause(times)
    result = watch(cooldown=hold.to_dict(), at=hold.last_429_at + timedelta(hours=1))
    assert result.outbox == [] and any("paused by BookMyShow" in line for line in result.log)


def test_without_the_start_a_renewed_pause_would_be_an_outage():
    hold = renewed_pause(1)
    legacy = {k: v for k, v in hold.to_dict().items() if k != "hold_started_at"}
    result = watch(cooldown=legacy, at=hold.last_429_at + timedelta(hours=1))
    assert result.outbox == ["TicketRadar monitoring is interrupted"]


def test_a_renewed_pause_with_no_running_worker_still_alerts():
    hold = renewed_pause(2)
    assert watch(cooldown=hold.to_dict(), at=hold.last_429_at + timedelta(hours=1),
                 status="completed").outbox == ["TicketRadar monitoring is interrupted"]


def test_a_gap_before_the_original_hold_is_not_hidden_by_renewals():
    hold = renewed_pause(2)
    assert watch(cooldown=hold.to_dict(), at=hold.last_429_at + timedelta(hours=1),
                 last_check=HIT - timedelta(hours=3)).outbox == ["TicketRadar monitoring is interrupted"]


def test_after_genuine_recovery_the_notice_closes_as_resumed():
    hold = renewed_pause(1)
    world = HeldWorld(cooldown=hold.to_dict())
    world.now = hold.last_429_at + timedelta(hours=1)
    world.running_worker()
    assert world.supervise(after_run_id=None).verdict == "paused"
    world.now = hold.until + timedelta(minutes=10)
    for monitor in world.monitors:
        world.check(monitor.id)
    assert world.supervise(after_run_id=None).verdict == "healthy"
    assert world.titles("closed") == [sup.PAUSE_TITLE] and "running again" in world.comments[-1][1]
