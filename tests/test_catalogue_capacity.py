"""Firestore cost of one scheduled catalogue sync, counted on the worker's
rules-enforcing Firestore fake (document reads and committed writes).

The catalogue itself is a committed file (``data/catalogue.json``), not
Firestore; the sync's Firestore traffic is the shared BookMyShow gate: one
cooldown read before every request, and a transaction when a request moves
the recovery on (probe, ramp slot) or records a 429. These counts feed the
capacity report; they are offline measurements, not production billing.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from monitor import catalogue, ratelimit
from monitor.ratelimit import COOLDOWN_DOC
from platforms import request_gate as rg
from tests.conftest import FakeResponse, build_payload
from tests.test_catalogue import _patch_provider
from tests.test_catalogue_rate_limit import D1, R429, films, shows
from tests.test_catalogue_sync_integrity import GatedDetail
from tests.test_bookmyshow_rate_limit_gate import Clock
from tests.test_worker_reads import firestore_worker  # noqa: F401 - fixture


def ok():
    return FakeResponse(200, build_payload(shows(D1), bookable_dates=(D1,)))


def reads(w):
    return sum(max(1, n) for _, n, _ in w.queries()) + w.gets() + w.transaction_reads()


@pytest.fixture
def gate(firestore_worker, at):  # noqa: F811
    clock = Clock(at)
    ratelimit.reset_memory()
    g = ratelimit.install(clock=clock)
    g.virtual_sleep = True
    return firestore_worker, clock


def run(w, clock, movies, responses, monkeypatch):
    p = GatedDetail(movies, responses, clock)
    _patch_provider(monkeypatch, p)
    w.reset()
    result = catalogue.sync_region("hyderabad", budgeted=True)
    return result, p, reads(w), w.writes()


@pytest.mark.parametrize("n", [1, 6])
def test_an_open_sync_costs_two_reads_per_request(gate, make_monitor, monkeypatch, capsys, n):
    w, clock = gate
    result, p, r, wr = run(w, clock, films(make_monitor, n), [ok()] * n, monkeypatch)
    with capsys.disabled():
        print(f"CATALOGUE_CAPACITY open requests={len(p.session.calls)} reads={r} writes={wr}")
    assert result["detailed"] == n and len(p.session.calls) == n
    # Before a request, and again once it is this one's turn. The first ever
    # also finds no record of pauses and writes it.
    assert (r, wr) == (2 * n + 3, 1)


def test_a_sync_during_a_pause_costs_one_read_and_sends_nothing(gate, make_monitor, monkeypatch, capsys):
    w, clock = gate
    w.docs.setdefault("worker_runtime", {})[COOLDOWN_DOC] = rg.Cooldown(
        until=clock.at + timedelta(days=1), strikes=1, open=True, last_429_at=clock.at,
        pause_s=86400.0).to_dict()
    result, p, r, wr = run(w, clock, films(make_monitor, 18), [], monkeypatch)
    with capsys.disabled():
        print(f"CATALOGUE_CAPACITY held requests=0 reads={r} writes={wr}")
    assert p.session.calls == [] and result.get("held")
    assert (r, wr) == (1, 0)


def test_a_recovering_sync_pays_for_the_probe_and_the_ramp(gate, make_monitor, monkeypatch, capsys):
    w, clock = gate
    w.docs.setdefault("worker_runtime", {})[COOLDOWN_DOC] = rg.Cooldown(
        until=clock.at - timedelta(seconds=1), strikes=1, open=True, last_429_at=clock.at - timedelta(days=1),
        pause_s=86400.0).to_dict()
    result, p, r, wr = run(w, clock, films(make_monitor, 6), [ok()] * 6, monkeypatch)
    with capsys.disabled():
        print(f"CATALOGUE_CAPACITY recovery requests={len(p.session.calls)} reads={r} writes={wr}")
    assert result["detailed"] == 6 and len(p.session.calls) == 6
    assert (r, wr) == (20, 7)              # probe + ramp-slot transactions on top of per-request reads


def test_a_429_costs_its_transaction_and_stops(gate, make_monitor, monkeypatch, capsys):
    w, clock = gate
    result, p, r, wr = run(w, clock, films(make_monitor, 6), [ok(), ok(), R429], monkeypatch)
    with capsys.disabled():
        print(f"CATALOGUE_CAPACITY 429 requests={len(p.session.calls)} reads={r} writes={wr}")
    assert result.get("throttled") and len(p.session.calls) == 3
    assert (r, wr) == (2 * 3 + 3 + 1, 1 + 1)      # the first record, and the pause
