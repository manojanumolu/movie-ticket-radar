"""Firestore ``RESOURCE_EXHAUSTED`` (a spent daily quota) is never retried.

A quota does not come back within seconds of backoff, and every retry is
another billed request. The REST client raises it after one request, the
worker transactions raise it without beginning again, and the worker loop
waits fifteen minutes — never past its segment's end. Other transient errors
keep their bounded retries. Offline: a fake transport and a fake clock.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from config import firestore as fs
from monitor import state as state_mod
from monitor import worker

QUOTA = (429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "Quota exceeded."}})
UNAVAILABLE = (503, {"error": {"code": 503, "status": "UNAVAILABLE", "message": "injected outage"}})


class Transport:
    """Answers every request with ``answer``; counts requests by kind."""

    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def __call__(self, method, url, token, body):
        self.calls.append((method, url.rsplit("/", 1)[-1]))
        if url.endswith(":beginTransaction"):
            return 200, {"transaction": "dHg="}
        if url.endswith(":rollback"):
            return 200, {}
        return self.answer


@pytest.fixture
def sleeps(monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr(fs, "_sleep", slept.append)
    return slept


def _client(transport):
    return fs.FirestoreClient("p", lambda: "token", transport=transport)


# ── The REST client ────────────────────────────────────────────────────────
def test_call_makes_one_request_and_raises_the_original_quota_error(sleeps):
    transport = Transport(QUOTA)
    with pytest.raises(fs.FirestoreError) as exc:
        _client(transport).get("monitor_state", "m1")
    assert len(transport.calls) == 1 and sleeps == []
    assert exc.value.reason == "RESOURCE_EXHAUSTED" and exc.value.status == 429
    assert exc.value.transient                    # still classified transient, but not retried here


def test_other_transient_errors_keep_their_retries(sleeps):
    transport = Transport(UNAVAILABLE)
    with pytest.raises(fs.FirestoreError) as exc:
        _client(transport).get("monitor_state", "m1")
    assert len(transport.calls) == fs.MAX_ATTEMPTS and len(sleeps) == fs.MAX_ATTEMPTS - 1
    assert exc.value.reason == "UNAVAILABLE"


def test_a_plain_429_without_the_quota_reason_keeps_its_retries(sleeps):
    transport = Transport((429, {"error": {"code": 429, "message": "slow down"}}))
    with pytest.raises(fs.FirestoreError):
        _client(transport).get("monitor_state", "m1")
    assert len(transport.calls) == fs.MAX_ATTEMPTS


# ── Worker transactions (monitor.state) ────────────────────────────────────
def _worker_store(transport):
    return state_mod._FirestoreStore(_client(transport), uid=None)


@pytest.mark.parametrize(("answer", "attempts"), [
    (QUOTA, 1),
    (UNAVAILABLE, state_mod._FirestoreStore.WORKER_DOC_ATTEMPTS),
])
def test_update_worker_doc_does_not_begin_again_on_quota(sleeps, answer, attempts):
    transport = Transport(answer)
    with pytest.raises(fs.FirestoreError) as exc:
        _worker_store(transport).update_worker_doc("bookmyshow_cooldown", lambda current: {"x": 1})
    assert sum(call[1].endswith(":beginTransaction") for call in transport.calls) == attempts
    assert exc.value.reason == answer[1]["error"]["status"]


@pytest.mark.parametrize(("answer", "attempts"), [
    (QUOTA, 1),
    (UNAVAILABLE, state_mod._FirestoreStore.STATE_SAVE_ATTEMPTS),
])
def test_save_state_does_not_begin_again_on_quota(sleeps, answer, attempts):
    transport = Transport(answer)
    ms = state_mod.MonitorState(check_count=1)
    with pytest.raises(fs.FirestoreError) as exc:
        _worker_store(transport).save_state({"m1": ms})
    assert sum(call[1].endswith(":beginTransaction") for call in transport.calls) == attempts
    assert exc.value.reason == answer[1]["error"]["status"]


def test_the_transaction_retry_rule():
    retry = state_mod._retry_transaction
    assert not retry(fs.FirestoreError("quota", 429, "RESOURCE_EXHAUSTED"))
    assert retry(fs.FirestoreError("busy", 503, "UNAVAILABLE"))
    assert retry(fs.FirestoreError("lost", 409, "ABORTED"))
    assert retry(fs.FirestoreError("unreachable", 0, ""))
    assert not retry(fs.FirestoreError("refused", 403, "PERMISSION_DENIED"))


# ── The worker loop ────────────────────────────────────────────────────────
class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)
        self.sleeps: list[float] = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += timedelta(seconds=seconds)


def _loop(monkeypatch, error, *, max_minutes=50):
    clock = Clock()
    calls = []

    def failing_tick(**_kwargs):
        calls.append(clock.now)
        raise error

    monkeypatch.setattr(worker, "run_once", failing_tick)
    result = worker.run_loop(max_minutes=max_minutes, poll_seconds=30, use_git=False, chain=False,
                             clock=clock, sleeper=clock.sleep, notifier=lambda *_a: None)
    return result, clock, calls


def test_run_loop_waits_fifteen_minutes_after_a_quota_error(monkeypatch):
    result, clock, calls = _loop(monkeypatch, fs.FirestoreError("quota", 429, "RESOURCE_EXHAUSTED"))
    assert clock.sleeps and set(clock.sleeps) == {15 * 60}
    # 50-minute segment: ticks at 0, 15, 30 and 45 minutes; a fourth wait would cross the end.
    assert len(calls) == 4 and result.failed_ticks == 4
    assert calls[-1] - calls[0] == timedelta(minutes=45)


def test_run_loop_never_sleeps_past_the_segment_deadline(monkeypatch):
    start = Clock().now
    result, clock, calls = _loop(monkeypatch, fs.FirestoreError("quota", 429, "RESOURCE_EXHAUSTED"),
                                 max_minutes=20)
    assert clock.sleeps == [15 * 60]              # 0 → 15 min; another 15 would pass 20 min
    assert len(calls) == 2
    assert clock.now <= start + timedelta(minutes=20)


def test_run_loop_other_transient_errors_keep_the_short_backoff(monkeypatch):
    _, clock, _ = _loop(monkeypatch, fs.FirestoreError("busy", 503, "UNAVAILABLE"), max_minutes=10)
    assert clock.sleeps[0] == 30 and max(clock.sleeps) < 15 * 60
