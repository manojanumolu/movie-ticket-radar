"""The shared BookMyShow cooldown's rules, pinned directly.

* A pause only moves later: a shorter 429, recorded before or after a longer
  one, by this process or another, never shortens it.
* A valid Retry-After is honoured in full up to seven days (the 15 Dec
  incident: ``Retry-After: 86400`` was cut to 30 minutes on main).
* Missing state is "no pause"; corrupt or unreadable state sends nothing.
* Only an answer to the recovery probe moves the episode on; nothing the
  supervisor or watchdog does writes the cooldown or sends a request.

No network: the real gate over the test's own store, the real adapter over
queued fake responses.
"""

from __future__ import annotations

import ast
from datetime import timedelta
from pathlib import Path

import pytest

from monitor import ratelimit
from monitor import state as state_mod
from platforms import request_gate as rg
from platforms.base import PlatformRateLimited
from tests.conftest import build_payload
from tests.test_bookmyshow_rate_limit_gate import Clock, Limited, seed, stored

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def clock(at):
    c = Clock(at)
    ratelimit.reset_memory()
    gate = ratelimit.install(clock=c)
    gate.virtual_sleep = True
    return c


@pytest.mark.parametrize("order", [(86400.0, 60.0), (60.0, 86400.0)])
def test_concurrent_429s_keep_the_longest_pause_in_either_order(at, order):
    first, second = order
    cur = rg.after_429(rg.Cooldown(), at, first)
    cur = rg.after_429(cur, at + timedelta(seconds=1), second)
    assert cur.until >= at + timedelta(days=1)
    assert cur.open and cur.strikes == 2


def test_a_shorter_429_through_the_gate_never_shortens_a_recorded_day(provider_factory, listing_url, clock):
    provider = provider_factory([Limited(86400), build_payload([])])
    with pytest.raises(PlatformRateLimited):
        provider.resolve(listing_url)
    long_until = stored().until
    gate = ratelimit.installed()
    gate.rate_limited("bookmyshow", at=clock.at + timedelta(seconds=5), retry_after=60.0, where="peer")
    assert stored().until == long_until == clock.at + timedelta(days=1)


@pytest.mark.parametrize("retry_after,expected", [
    (86400.0, timedelta(days=1)), (3 * 86400.0, timedelta(days=3)),
    (7 * 86400.0, timedelta(days=7)), (30 * 86400.0, timedelta(days=7)),
])
def test_long_retry_after_is_honoured_up_to_seven_days(retry_after, expected):
    assert rg.pause_for(1, retry_after)[0] == expected
    assert rg.RETRY_AFTER_MAX == timedelta(days=7)


def test_no_request_is_sent_while_a_day_long_pause_holds(provider_factory, listing_url, clock):
    seed(rg.Cooldown(until=clock.at + timedelta(days=1), strikes=1, open=True, last_429_at=clock.at,
                     pause_s=86400.0))
    provider = provider_factory([build_payload([])])
    for hours in (0, 1, 12, 23):
        clock.at = stored().last_429_at + timedelta(hours=hours)
        with pytest.raises(PlatformRateLimited) as exc:
            provider.resolve(listing_url)
        assert exc.value.refused
    assert provider.session.calls == []


@pytest.mark.parametrize("raw", [
    {"until": 5}, {"strikes": -1}, {"open": "yes"}, {"pause_s": "x"}, ["not", "a", "mapping"],
])
def test_corrupt_cooldown_state_sends_nothing(provider_factory, listing_url, clock, raw):
    if isinstance(raw, dict):
        state_mod.worker_store().save_worker_doc(ratelimit.COOLDOWN_DOC, raw)
    else:
        state_mod.worker_store()._worker_file(ratelimit.COOLDOWN_DOC).write_text('["x"]', encoding="utf-8")
    provider = provider_factory([build_payload([])])
    with pytest.raises(PlatformRateLimited) as exc:
        provider.resolve(listing_url)
    assert exc.value.refused and provider.session.calls == []


def test_missing_state_is_no_pause(provider_factory, listing_url, clock):
    provider = provider_factory([build_payload([])])
    provider.resolve(listing_url)
    assert len(provider.session.calls) == 1


def test_only_the_probe_owner_s_answer_moves_recovery_on(at):
    cur = rg.Cooldown(until=at, strikes=1, open=True, last_429_at=at - timedelta(days=1), pause_s=86400.0)
    probe = rg.decide(cur, at + timedelta(seconds=1), "worker").new
    assert probe.probe_owner == "worker"
    assert rg.after_answer(probe, at + timedelta(seconds=2), "supervisor") is None   # not its probe
    assert rg.after_answer(cur, at - timedelta(seconds=1), "worker") is None          # pause in force
    moved = rg.after_answer(probe, at + timedelta(seconds=2), "worker")
    assert moved.open and moved.ramp_until is not None                                # ramp, not closed


@pytest.mark.parametrize("module", ["monitor/supervisor.py", "monitor/watchdog.py"])
def test_health_checks_never_send_to_bookmyshow_or_write_the_cooldown(module):
    tree = ast.parse((ROOT / module).read_text(encoding="utf-8"))
    names = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    names |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert not any(n.startswith("platforms.bookmyshow") or n == "platforms.http" for n in names)
    calls = {n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    assert not calls & {"update_worker_doc", "save_worker_doc", "install", "before_request", "rate_limited"}


def test_reading_the_pause_for_health_changes_nothing(clock):
    from monitor import watchdog

    seed(rg.Cooldown(until=clock.at + timedelta(days=1), strikes=1, open=True, last_429_at=clock.at,
                     pause_s=86400.0))
    path = state_mod.worker_store()._worker_file(ratelimit.COOLDOWN_DOC)
    before = path.read_bytes()
    hold = watchdog.provider_hold(lambda: state_mod.worker_store().load_worker_doc_strict(ratelimit.COOLDOWN_DOC),
                                  clock.at, lambda _m: None)
    assert hold is not None and hold.until == clock.at + timedelta(days=1)
    assert path.read_bytes() == before
