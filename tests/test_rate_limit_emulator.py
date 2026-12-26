"""The shared BookMyShow pause across OS processes, on the real Firestore emulator.

``tests/test_bookmyshow_rate_limit_gate.py`` runs the same races over the
local file store and over an in-memory model of Firestore. Here each worker
is a separate interpreter (``tests/rate_limit_procs.py``) whose gate talks to
the Firebase Firestore emulator, so the read-write transactions, their
contention and their aborts are Firestore's own.

Run with ``npm test`` from ``tests/firestore_rules`` (CI's firebase-emulators
job), which starts the emulator on 127.0.0.1:8080; skipped otherwise. Nothing
here reaches BookMyShow or production.
"""
from __future__ import annotations

import multiprocessing
import os
from datetime import datetime, timedelta

import pytest
import requests

from config import firestore as fs
from monitor import allowance, ratelimit
from platforms import request_gate as rg
from tests import rate_limit_procs

FIRESTORE = os.environ.get("FIRESTORE_EMULATOR_HOST")
pytestmark = pytest.mark.skipif(not FIRESTORE, reason="requires the loopback Firestore emulator "
                                                      "(tests/firestore_rules: npm test)")
PROJECT = rate_limit_procs.EMULATOR_PROJECT


def _transport(method, url, _token, body):
    path = url.removeprefix(fs.BASE)
    reply = requests.request(method, f"http://{FIRESTORE}/v1{path}", json=body, timeout=10,
                             headers={"Authorization": "Bearer owner"}, allow_redirects=False)
    return reply.status_code, reply.json()


@pytest.fixture
def emulator():
    assert FIRESTORE == "127.0.0.1:8080", "only the fixed loopback emulator port"
    clear = f"http://{FIRESTORE}/emulator/v1/projects/{PROJECT}/databases/(default)/documents"
    assert requests.delete(clear, timeout=10).status_code == 200
    client = fs.FirestoreClient(PROJECT, lambda: "owner", transport=_transport)
    yield client
    requests.delete(clear, timeout=10)


def _stored(client) -> rg.Cooldown:
    return rg.Cooldown.parse(client.get("worker_runtime", ratelimit.COOLDOWN_DOC))


def _spawn(n, at, status=200):
    ctx = multiprocessing.get_context("spawn")
    barrier, results = ctx.Barrier(n), ctx.Queue()
    procs = [ctx.Process(target=rate_limit_procs.read_once,
                         args=("emulator", FIRESTORE, f"P{i}", at.isoformat(), status, barrier, results))
             for i in range(n)]
    for p in procs:
        p.start()
    out = [results.get(timeout=180) for _ in procs]
    for p in procs:
        p.join(timeout=60)
        assert p.exitcode == 0
    assert not [r for r in out if r[1] == "error"], out
    return out


AT = datetime.fromisoformat("2026-12-14T10:00:00+05:30")


def test_processes_at_the_probe_boundary_send_exactly_one_request(emulator):
    emulator.set("worker_runtime", ratelimit.COOLDOWN_DOC, rg.Cooldown(
        until=AT, strikes=2, open=True, last_429_at=AT - timedelta(minutes=4), pause_s=240).to_dict())
    out = _spawn(6, AT + timedelta(seconds=1))
    sent = [r for r in out if r[2]]
    assert len(sent) == 1 and sent[0][1] == "sent", out
    assert all(r[1] == "held" and r[2] == 0 for r in out if not r[2]), out
    after = _stored(emulator)
    assert after.ramp_until is not None and after.probe_owner == ""


def test_processes_in_the_ramp_never_send_at_the_same_instant(emulator):
    emulator.set("worker_runtime", ratelimit.COOLDOWN_DOC, rg.Cooldown(
        until=AT - timedelta(minutes=3), strikes=1, open=True, pause_s=120,
        last_429_at=AT - timedelta(minutes=5), ramp_until=AT + rg.RAMP, next_slot_at=AT).to_dict())
    out = _spawn(6, AT)
    times = sorted(datetime.fromisoformat(r[3]) for r in out if r[2])
    assert times, out
    assert all(b - a >= rg.RAMP_STEP for a, b in zip(times, times[1:])), out
    assert all(r[1] == "held" and r[2] == 0 for r in out if not r[2]), out


def test_a_429_in_one_process_holds_every_other_process(emulator):
    out = _spawn(1, AT, status=429)
    assert out[0][1] == "limited" and out[0][2] == 1
    assert _stored(emulator).until == AT + timedelta(seconds=600)
    out = _spawn(4, AT + timedelta(minutes=5))
    assert [r[2] for r in out] == [0, 0, 0, 0] and {r[1] for r in out} == {"held"}


def test_concurrent_429s_from_processes_are_all_counted(emulator):
    out = _spawn(4, AT, status=429)
    assert {r[1] for r in out} <= {"limited", "held"}
    limited = [r for r in out if r[1] == "limited"]
    assert limited, out
    assert _stored(emulator).strikes == len(limited)             # no 429 lost to a race


# ── the requested catalogue / resolve / diagnose work, in the worker job ──
from tests.test_bms_requests import World, template  # noqa: E402,F401 - fixture used by name


@pytest.fixture
def requested(tmp_path, template, emulator, monkeypatch):  # noqa: F811
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    world = World(tmp_path, template)
    world.kind, world.where = "emulator", FIRESTORE
    return world


def test_a_worker_429_holds_the_requested_resolution(requested, emulator):
    out = _spawn(1, datetime.now().astimezone(), status=429)          # the worker's monitor read
    assert out[0][1] == "limited" and _stored(emulator).until is not None
    req = requested.request("resolve", url="ET00439706")
    requested.serve(scheduled=False)
    assert requested.sent() == [] and req.id in requested.requests_on_main()


def test_a_429_met_by_the_requested_sync_holds_the_worker(requested, emulator):
    requested.answers(429)
    requested.request("catalogue", city="hyderabad", no_detail=True)
    requested.serve(scheduled=False)
    assert len(requested.sent()) == 1 and _stored(emulator).strikes == 1
    out = _spawn(3, datetime.now().astimezone())
    assert [r[2] for r in out] == [0, 0, 0] and {r[1] for r in out} == {"held"}


def test_the_requested_diagnostics_run_through_the_emulator_gate(requested, emulator):
    req = requested.request("diagnose", city="hyderabad")
    requested.serve(scheduled=False)
    assert requested.sent() and req.id not in requested.requests_on_main()
    assert _stored(emulator).permit_owner                             # it verified the shared gate first


def test_processes_that_share_only_firestore_never_pass_the_request_limit(emulator):
    """Six workers on six machines, two requests left in these ten minutes."""
    before = [(AT - timedelta(minutes=1)).isoformat()] * (allowance.CAP - 2)
    # Written before the first request ever, so it is there when requests are.
    emulator.set("worker_runtime", ratelimit.COOLDOWN_DOC, rg.Cooldown(permit_at=AT, permit_owner="sync").to_dict())
    emulator.set("worker_runtime", allowance.REQUESTS_DOC, {"sent": [{"at": t, "for": t, "by": "sync"} for t in before]})
    out = _spawn(6, AT)
    assert sum(r[2] for r in out) == 2, out
    assert all("request limit" in r[4] for r in out if not r[2]), out
    assert len(emulator.get("worker_runtime", allowance.REQUESTS_DOC)["sent"]) == allowance.CAP


def test_a_runner_killed_during_a_request_stops_the_machines_after_it(emulator):
    """Real processes that share Firestore and nothing else."""
    child = multiprocessing.get_context("spawn").Process(
        target=rate_limit_procs.lost_during_a_request, args=("emulator", FIRESTORE, AT.isoformat()))
    child.start()
    child.join(timeout=60)
    entry, = emulator.get("worker_runtime", allowance.REQUESTS_DOC)["sent"]
    assert child.exitcode == 9 and entry["open"]
    assert [r[2] for r in _spawn(4, AT + timedelta(minutes=4))] == [0, 0, 0, 0]
    assert _stored(emulator).refused_at and _stored(emulator).reason.startswith(rg.UNKNOWN_ANSWER)
    assert [r[2] for r in _spawn(2, AT + timedelta(days=400))] == [0, 0]
    entry, = emulator.get("worker_runtime", allowance.REQUESTS_DOC)["sent"]
    assert "open" not in entry


def test_every_request_leaves_a_closed_entry(emulator):
    out = _spawn(5, AT)
    entries = emulator.get("worker_runtime", allowance.REQUESTS_DOC)["sent"]
    assert sum(r[2] for r in out) == len(entries) >= 1 and not any("open" in e for e in entries), out


def test_processes_never_give_the_same_room_twice(emulator):
    """Four workers at once, each with other monitors in hand, then one that
    knows them all: what is reserved in Firestore was given once, fits, and
    nobody that was let in is put out."""
    from monitor import admission, capacity, reservations
    from tests.test_reservations import PARTS, large

    ctx = multiprocessing.get_context("spawn")
    hands = ([1, 2], [3, 4], [1, 2, 3, 4], [4, 3])
    barrier, results = ctx.Barrier(len(hands)), ctx.Queue()
    procs = [ctx.Process(target=rate_limit_procs.reserve_once,
                         args=("emulator", FIRESTORE, f"P{n}", AT.isoformat(), hand, barrier, results))
             for n, hand in enumerate(hands)]
    [p.start() for p in procs]
    out = [results.get(timeout=240) for _ in procs]
    [p.join(timeout=60) for p in procs]
    assert not [r for r in out if r[1] == "error"], out
    held = set(emulator.get("worker_runtime", reservations.DOC)["held"])
    assert held and all(set(r[1]) <= held for r in out), (out, held)
    fits = capacity.estimate([large(AT, int(i[1:]), "ab"[int(i[1:]) % 2]) for i in held], AT, catalogue_parts=PARTS)
    assert admission.judge(fits)[0] is not admission.Verdict.UNSUPPORTED
