"""A film whose read the shared gate holds part-way through.

Reproduced by an independent review of d72f5c3: the base event answered, a
sibling request met a gate hold, the adapter raised without returning the
base answer, and the sync either re-read the whole film or subtracted its
full planned cost and logged "nothing sent". These tests run the real
adapter over queued responses and the real gate over the test's own store:

* a short hold is waited for by the gate at the exact request that met it —
  the base answer is kept and nothing is asked twice;
* a long hold after part of a film was answered is reported as such, with
  its actual request count, stored detail kept, no film failed, and no
  budget, ceiling or cooldown learned from it;
* the learned limit after a genuine 429 counts requests BookMyShow actually
  answered, not the planned cost of the films read.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from monitor import catalogue, ratelimit
from monitor.catalogue import SyncStatus
from platforms import request_gate as rg
from tests.conftest import FakeResponse, FakeSession, build_payload
from tests.test_bookmyshow_rate_limit_gate import Clock, seed, stored
from tests.test_catalogue import _patch_provider
from tests.test_catalogue_rate_limit import D1, D2, R429, entry, films, shows

SIBLING = (("ET00999901", "4DX 3D"),)


def ok(dates=(D1,)):
    return FakeResponse(200, build_payload(shows(D1), bookable_dates=dates))


class Session(FakeSession):
    """Queued responses; ``after`` runs a side effect once the n-th request
    has been answered (another process recording a pause, say)."""

    def __init__(self, responses, after=None):
        super().__init__(responses)
        self.after = after or {}

    def get(self, url, headers=None, params=None, timeout=None):
        answer = super().get(url, headers=headers, params=params, timeout=timeout)
        hook = self.after.pop(len(self.calls), None)
        if hook:
            hook()
        return answer


class Provider:
    def __init__(self, movies, session, clock):
        from platforms.bookmyshow import BookMyShowProvider

        self.movies, self.session, self.clock = movies, session, clock
        self.real = BookMyShowProvider(session=session, sleeper=self._sleep)

    def _sleep(self, seconds):
        self.clock.advance(seconds=seconds)

    def list_movies(self, slug):
        return list(self.movies)

    def fetch(self, movie, dates=None):
        return self.real.fetch(movie, dates)

    def requested(self):
        return [(c["params"]["eventCode"], c["params"]["dateCode"]) for c in self.session.calls]


@pytest.fixture
def clock(at):
    c = Clock(at)
    ratelimit.reset_memory()
    gate = ratelimit.install(clock=c)
    gate.virtual_sleep = True
    return c


def sync(provider, monkeypatch):
    _patch_provider(monkeypatch, provider)
    return catalogue.sync_region("hyderabad", budgeted=True)


def record():
    return catalogue._sync_record("hyderabad")


def long_pause(clock):
    seed(rg.Cooldown(until=clock.at + timedelta(hours=20), strikes=1, open=True, last_429_at=clock.at,
                     pause_s=72000.0, reason="HTTP 429 (another process); Retry-After 72000s"))


def ramp_spacing(clock):
    """The gate's post-recovery spacing: the next slot 60 s away."""
    cur = stored()
    seed(rg.Cooldown(until=clock.at - timedelta(minutes=1), strikes=1, open=True,
                     last_429_at=clock.at - timedelta(days=1), pause_s=86400.0, ramp_until=clock.at +
                     timedelta(minutes=3), next_slot_at=clock.at + timedelta(seconds=60), slot_owner="peer",
                     permit_at=cur.permit_at, permit_owner=cur.permit_owner))


# ── a long hold mid-film ───────────────────────────────────────────────────
def test_a_long_hold_on_a_sibling_after_the_base_answered(make_monitor, monkeypatch, clock, capsys):
    a, b = films(make_monitor, 2, siblings=SIBLING)
    session = Session([ok(), ok(), ok()], after={})
    p = Provider([a, b], session, clock)
    sync(p, monkeypatch)                                        # a, b read: base + sibling each
    before = entry(a)
    monkeypatch.setattr(catalogue, "_needs_refresh", lambda e, at: True)
    session2 = Session([ok()], after={1: lambda: long_pause(clock)})
    p2 = Provider([a, b], session2, clock)
    capsys.readouterr()
    result = sync(p2, monkeypatch)
    out = capsys.readouterr().out
    assert p2.requested() == [(a.event_code, "")]               # base only: never repeated, sibling held
    assert result.get("held") and result["status"] is SyncStatus.PARTIAL and result["deferred"] == 2
    assert "held mid-film after 1 request(s) were answered" in out
    assert "nothing sent" not in out
    assert "sent 1, answered 1" in out and "interrupted 1" in out
    after = entry(a)
    assert after["venues"] == before["venues"] and after["resolved_at"] == before["resolved_at"]
    assert not after.get("detail_failed_at")
    rec = record()
    assert rec["requests_sent"] == 1 and rec["requests_answered"] == 1
    assert not rec.get("rate_limited_at") and rec.get("request_ceiling") is None
    assert rec["request_budget"] == catalogue.BUDGET_START


def test_a_film_held_before_any_request_is_reported_as_nothing_sent(make_monitor, monkeypatch, clock, capsys):
    a, = films(make_monitor, 1, siblings=SIBLING)
    long_pause(clock)
    p = Provider([a], Session([]), clock)
    result = sync(p, monkeypatch)
    out = capsys.readouterr().out
    assert p.requested() == [] and result.get("held")
    assert "nothing sent" in out and "sent 0, answered 0" in out


# ── a short hold is waited for at the exact request ───────────────────────
def test_a_short_hold_on_a_sibling_is_waited_for_and_nothing_is_repeated(make_monitor, monkeypatch, clock,
                                                                        capsys):
    a, b = films(make_monitor, 2, siblings=SIBLING)
    p = Provider([a, b], Session([ok()] * 4, after={1: lambda: ramp_spacing(clock)}), clock)
    result = sync(p, monkeypatch)
    out = capsys.readouterr().out
    assert p.requested() == [(a.event_code, ""), (SIBLING[0][0], ""), (b.event_code, ""), (SIBLING[0][0], "")]
    assert result["status"] is SyncStatus.OK and result["detailed"] == 2 and "held" not in result
    assert "waiting at this request" in out and "sent 4, answered 4" in out


def test_a_short_hold_on_the_further_dates_is_waited_for_and_nothing_is_repeated(make_monitor, monkeypatch,
                                                                                 clock, capsys):
    a, = films(make_monitor, 1)
    two_days = FakeResponse(200, build_payload(shows(D1), bookable_dates=(D1, D2)))
    more = FakeResponse(200, build_payload([{**s, "date": D2} for s in shows(D1)], bookable_dates=(D1, D2)))
    p = Provider([a], Session([two_days, more], after={1: lambda: ramp_spacing(clock)}), clock)
    result = sync(p, monkeypatch)
    out = capsys.readouterr().out
    assert p.requested() == [(a.event_code, ""), (a.event_code, D2)]
    assert result["status"] is SyncStatus.OK and result["detailed"] == 1
    assert "waiting at this request" in out
    assert sorted(entry(a)["bookable_dates"]) == [D1, D2]


def test_a_hold_longer_than_the_wait_is_never_waited_for(make_monitor, monkeypatch, clock):
    a, = films(make_monitor, 1)
    seed(rg.Cooldown(until=clock.at + catalogue.HELD_WAIT_MAX + timedelta(seconds=5), strikes=1, open=True,
                     last_429_at=clock.at, pause_s=(catalogue.HELD_WAIT_MAX + timedelta(seconds=5)).total_seconds()))
    start = clock.at
    p = Provider([a], Session([]), clock)
    result = sync(p, monkeypatch)
    assert p.requested() == [] and result.get("held")
    assert ratelimit.installed().now() - start < timedelta(seconds=5)          # no wait at all
    assert ratelimit.installed().hold_wait == timedelta(0)                    # restored after the sync


# ── genuine 429: the learned limit counts actual answers ──────────────────
def test_after_a_429_the_budget_learns_what_was_actually_answered(make_monitor, monkeypatch, clock, capsys):
    movies = films(make_monitor, 6)                    # never read: each planned at 3 requests
    p = Provider(movies, Session([ok(), ok(), ok(), ok(), R429]), clock)
    result = sync(p, monkeypatch)
    out = capsys.readouterr().out
    assert len(p.requested()) == 5 and result.get("throttled")
    rec = record()
    assert rec["requests_sent"] == 5 and rec["requests_answered"] == 4
    # Planned cost of the four answered films would claim 12: the limit is 4
    # answered requests (raised to the floor BUDGET_MIN), never the plan.
    assert rec["request_ceiling"] == rec["request_budget"] == max(catalogue.BUDGET_MIN, 4)
    assert rec["rate_limited_at"]
    assert "sent 5, answered 4" in out
    assert stored().until > clock.at                   # the shared pause is in force
