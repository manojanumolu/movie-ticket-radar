"""The ALLU Dolby discovery fix against the real Firestore emulator.

``tests/test_expedited_dolby_discovery.py`` proves the behaviour over an
in-memory model of Firestore's REST surface. This module runs the same
production paths — ``checker.run_once`` and ``state.update_monitor_variants``
— against the Firebase Firestore emulator, so that document versions, update
masks, ``currentDocument`` preconditions, NOT_FOUND and FAILED_PRECONDITION
are Firestore's own, not the model's.

Every race is injected where a real one happens: just before the worker's
conditional write reaches Firestore, an "app" client makes its own
whole-document write (or deletion) through the emulator's REST API.

Run with ``npm test`` from ``tests/firestore_rules`` (CI's firebase-emulators
job), which starts the emulator on 127.0.0.1:8080; skipped otherwise.
"""

from __future__ import annotations

import os
from datetime import timedelta
from typing import Callable

import pytest
import requests

from config import firestore as fs
from config import store
from config.timezone import to_iso
from monitor import discovery
from monitor import state as state_mod
from monitor.models import Availability, Monitor, MonitorStatus
from monitor.state import MonitorState, TargetState, load_state
from tests.test_expedited_dolby_discovery import (
    ALLU_DOLBY,
    ALLU_ID,
    ALLU_OWNER,
    DOLBY,
    PRASADS_PCX,
    BookMyShow,
    minutes,
    tick,
    watch,
)

FIRESTORE = os.environ.get("FIRESTORE_EMULATOR_HOST")
pytestmark = pytest.mark.skipif(not FIRESTORE, reason="requires the loopback Firestore emulator "
                                                      "(tests/firestore_rules: npm test)")

PROJECT = "demo-ticketradar-discovery"
HEADERS = {"Authorization": "Bearer owner"}       # the emulator's admin token: no rules


class Emulator:
    """REST transport to the emulator, with the race and outage hooks."""

    def __init__(self):
        assert FIRESTORE == "127.0.0.1:8080", "only the fixed loopback emulator port"
        self.session = requests.Session()
        self.session.trust_env = False            # never a proxy, never a redirect
        self.before_conditional: Callable[[], None] | None = None
        self.fail_for: set[str] = set()
        self.fail_state_writes = False
        self.fail_get: set[str] = set()
        self.fail_get_times: dict[str, int] = {}
        self.fail_pending_writes = False
        #: answer 503 to every commit that deletes a monitor_state document
        self.fail_state_deletes = False
        self.before_transaction: Callable[[], None] | None = None
        self.after_state_commit: Callable[[], None] | None = None
        self.conditional_writes = 0

    def raw(self, method, url, _token, body):
        path = url.removeprefix(fs.BASE)
        assert path.startswith(f"/projects/{PROJECT}/")
        reply = self.session.request(method, f"http://{FIRESTORE}/v1{path}", headers=HEADERS,
                                     json=body, timeout=10, allow_redirects=False)
        return reply.status_code, reply.json()

    def __call__(self, method, url, token, body):
        if method == "GET" and url.rsplit("/", 1)[-1] in self.fail_get:
            return 503, {"error": {"code": 503, "status": "UNAVAILABLE", "message": "injected outage"}}
        if method == "GET" and self.fail_get_times.get(url.rsplit("/", 1)[-1], 0) > 0:
            self.fail_get_times[url.rsplit("/", 1)[-1]] -= 1
            return 503, {"error": {"code": 503, "status": "UNAVAILABLE", "message": "injected outage"}}
        if url.endswith(":beginTransaction") and self.before_transaction is not None:
            hook, self.before_transaction = self.before_transaction, None
            hook()
        writes = (body or {}).get("writes") or []
        if self.fail_state_writes and any("/monitor_state/" in (w.get("update") or {}).get("name", "")
                                          for w in writes):
            return 503, {"error": {"code": 503, "status": "UNAVAILABLE", "message": "injected outage"}}
        if self.fail_pending_writes and any("/discovery_pending" in (w.get("update") or {}).get("name", "")
                                            for w in writes):
            return 503, {"error": {"code": 503, "status": "UNAVAILABLE", "message": "injected outage"}}
        if self.fail_state_deletes and any("/monitor_state/" in w.get("delete", "") for w in writes):
            return 503, {"error": {"code": 503, "status": "UNAVAILABLE", "message": "injected outage"}}
        if self.after_state_commit is not None and any(
                "/monitor_state/" in (w.get("update") or {}).get("name", "") for w in writes):
            status, payload = self.raw(method, url, token, body)
            if status == 200:
                hook, self.after_state_commit = self.after_state_commit, None
                hook()
            return status, payload
        conditional = [w for w in writes if "currentDocument" in w]
        if conditional:
            self.conditional_writes += 1
            if self.before_conditional is not None:
                hook, self.before_conditional = self.before_conditional, None
                hook()
            doc = conditional[0]["update"]["name"].rsplit("/", 1)[-1]
            if doc in self.fail_for:
                return 503, {"error": {"code": 503, "status": "UNAVAILABLE", "message": "injected outage"}}
        return self.raw(method, url, token, body)

    def reset(self) -> None:
        reply = self.session.delete(
            f"http://{FIRESTORE}/emulator/v1/projects/{PROJECT}/databases/(default)/documents",
            timeout=10, allow_redirects=False)
        assert reply.status_code == 200


@pytest.fixture
def emulator(monkeypatch):
    service = Emulator()
    service.reset()
    worker = state_mod._FirestoreStore(fs.FirestoreClient(PROJECT, lambda: "owner", transport=service),
                                       uid=None)
    service.app = fs.FirestoreClient(PROJECT, lambda: "owner", transport=service.raw)   # the app's writes
    service.store = worker
    monkeypatch.setattr(state_mod, "_backend", lambda: worker)
    monkeypatch.setattr(state_mod, "_owner_of", {})
    monkeypatch.setattr(fs, "_sleep", lambda _s: None)
    state_mod.set_scope_provider(None)
    state_mod.invalidate_cache()
    # The private, worker-only configuration — a real document in the
    # emulator, read by the worker's own store like production's.
    service.app.set("worker_runtime", "expedited_discovery", {"monitor_id": ALLU_ID, "owner_uid": ALLU_OWNER})
    yield service
    service.reset()


def pending(emulator) -> dict:
    """The private pending-work records, straight from the emulator."""
    return (emulator.app.get("worker_runtime", "discovery_pending") or {}).get("records") or {}


def doc(emulator, monitor_id: str, collection: str = "monitors") -> dict | None:
    return emulator.app.get(collection, monitor_id)


def variants(emulator, monitor_id: str) -> list[str]:
    return [code for code, _ in (doc(emulator, monitor_id) or {}).get("movie", {}).get("variants") or []]


def app_edit(emulator, monitor: Monitor, edit: str, at) -> None:
    """The app's whole-document write (or deletion), as the Streamlit app makes it."""
    if edit == "delete":
        emulator.app.commit([("monitors", monitor.id, None), ("monitor_state", monitor.id, None)])
        return
    fields = doc(emulator, monitor.id)
    if edit == "shorten-expiry":
        fields["monitor_until"] = to_iso(at - timedelta(seconds=1))
    elif edit == "stop":
        fields["status"] = MonitorStatus.STOPPED.value
    elif edit == "other-movie":
        fields["movie"]["event_code"] = "ET00514163"
    elif edit == "other-venue":
        fields["targets"][0]["venue_code"] = "AMBH"
    elif edit == "other-format":
        fields["targets"][0]["fmt"] = "Dolby Cinema 2D"
    elif edit == "other-region":
        fields["movie"]["region_slug"], fields["movie"]["region_code"] = "bengaluru", "BANG"
    elif edit == "unrelated":
        fields["notify_email"] = "new-address@example.com"
        fields["monitor_until"] = to_iso(at + timedelta(days=4))
    else:
        raise AssertionError(edit)
    emulator.app.set("monitors", monitor.id, fields)


# ── Firestore's own semantics, which the fix relies on ───────────────────
def test_the_emulator_refuses_a_stale_conditional_write_and_never_recreates_a_document(emulator, at):
    allu = watch(at)
    emulator.store.save_monitors([allu], mirror=False)
    client = emulator.store.client
    fields, version = client.get_versioned("monitors", allu.id)
    emulator.app.set("monitors", allu.id, {**fields, "notify_email": "x@example.com"})
    with pytest.raises(fs.FirestoreError) as refused:
        client.update_fields("monitors", allu.id, {"movie": {"variants": [[DOLBY, "Dolby Cinema"]]}},
                             mask=["movie.variants"], update_time=version)
    assert refused.value.conflict and refused.value.reason == "FAILED_PRECONDITION"
    fields, version = client.get_versioned("monitors", allu.id)
    client.update_fields("monitors", allu.id, {"movie": {"variants": [[DOLBY, "Dolby Cinema"]]}},
                         mask=["movie.variants"], update_time=version)
    after = doc(emulator, allu.id)
    assert after["notify_email"] == "x@example.com"                  # the mask kept every other field
    assert after["movie"]["variants"] == [[DOLBY, "Dolby Cinema"]]
    assert after["movie"]["event_code"] == allu.movie.event_code
    _, version = client.get_versioned("monitors", allu.id)
    emulator.app.delete("monitors", allu.id)
    with pytest.raises(fs.FirestoreError) as gone:
        client.update_fields("monitors", allu.id, {"movie": {"variants": []}},
                             mask=["movie.variants"], update_time=version)
    assert gone.value.conflict
    assert doc(emulator, allu.id) is None                            # never recreated


# ── Blocker 1 ─────────────────────────────────────────────────────────────
@pytest.mark.parametrize("edit", ["shorten-expiry", "other-movie", "other-venue", "other-format",
                                  "other-region", "stop", "delete"])
def test_b1_a_racing_edit_withdraws_the_watch_with_nothing_applied_evaluated_or_alerted(
        emulator, monkeypatch, at, edit):
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu = watch(at)
    emulator.store.save_monitors([allu], mirror=False)
    emulator.before_conditional = lambda: app_edit(emulator, allu, edit, at)
    sent: list = []
    report = tick(at, sent)
    assert report.discovery.withdrawn == {allu.id: {"delete": "missing", "stop": "not_running"}.get(edit, "ineligible")}
    assert report.checked == [] and report.fetches == 0 and sent == []
    assert DOLBY not in variants(emulator, allu.id)
    assert doc(emulator, allu.id, "monitor_state") is None
    if edit == "delete":
        assert doc(emulator, allu.id) is None


def test_b1_an_unrelated_racing_edit_is_kept_and_the_watch_still_stored_and_alerted(emulator, monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu = watch(at)
    emulator.store.save_monitors([allu], mirror=False)
    emulator.before_conditional = lambda: app_edit(emulator, allu, "unrelated", at)
    sent: list = []
    report = tick(at, sent)
    stored = doc(emulator, allu.id)
    assert stored["notify_email"] == "new-address@example.com"
    assert stored["monitor_until"] == to_iso(at + timedelta(days=4))
    assert DOLBY in variants(emulator, allu.id)
    assert emulator.conditional_writes == 2                          # refused once, then landed
    assert report.checked == [allu.id] and [c.kind.value for _, _, c in sent] == ["TICKETS_LIVE"]


# ── Blocker 2 ─────────────────────────────────────────────────────────────
def test_b2_a_deleted_monitor_s_dirty_carry_never_recreates_its_documents(emulator, monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu, prasads = watch(at), watch(at, PRASADS_PCX, interval=10, owner="uid-b")
    emulator.store.save_monitors([allu, prasads], mirror=False)
    unresolved = lambda t: {t.key: TargetState(availability=Availability.SHOW_NOT_AVAILABLE)}  # noqa: E731
    state_mod.save_state({
        allu.id: MonitorState(last_check_at=at - timedelta(minutes=5), targets=unresolved(ALLU_DOLBY)),
        prasads.id: MonitorState(last_check_at=at - timedelta(minutes=10), targets=unresolved(PRASADS_PCX)),
    }, mirror=False)
    carry = dict(load_state())
    for ms in carry.values():
        ms.check_count += 7
    expected = carry[prasads.id].check_count + 1
    emulator.before_conditional = lambda: app_edit(emulator, allu, "delete", at)
    report = tick(at, carry=carry)
    assert report.discovery.withdrawn[allu.id] == "missing" and allu.id not in carry
    assert doc(emulator, allu.id) is None and doc(emulator, allu.id, "monitor_state") is None
    assert report.checked == [prasads.id]
    assert doc(emulator, prasads.id, "monitor_state")["check_count"] == expected
    tick(at + timedelta(minutes=5), carry=carry)
    assert doc(emulator, allu.id, "monitor_state") is None


def test_b2_a_failed_state_save_never_parks_the_deleted_monitor_in_carry(emulator, monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu, prasads = watch(at), watch(at, PRASADS_PCX, interval=10, owner="uid-b")
    emulator.store.save_monitors([allu, prasads], mirror=False)
    unresolved = lambda t: {t.key: TargetState(availability=Availability.SHOW_NOT_AVAILABLE)}  # noqa: E731
    state_mod.save_state({
        allu.id: MonitorState(last_check_at=at - timedelta(minutes=5), targets=unresolved(ALLU_DOLBY)),
        prasads.id: MonitorState(last_check_at=at - timedelta(minutes=10), targets=unresolved(PRASADS_PCX)),
    }, mirror=False)
    carry = dict(load_state())
    for ms in carry.values():
        ms.check_count += 7
    emulator.before_conditional = lambda: app_edit(emulator, allu, "delete", at)
    emulator.fail_state_writes = True
    with pytest.raises(fs.FirestoreError):
        tick(at, carry=carry)
    assert allu.id not in carry and prasads.id in carry
    emulator.fail_state_writes = False
    tick(at + timedelta(minutes=5), carry=carry)
    assert doc(emulator, allu.id, "monitor_state") is None and doc(emulator, allu.id) is None
    assert doc(emulator, prasads.id, "monitor_state") is not None


# ── Blocker 3 ─────────────────────────────────────────────────────────────
def test_b3_a_newer_catalogue_sync_cannot_postpone_a_failed_save(emulator, monkeypatch, at):
    from monitor import catalogue

    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    emulator.store.save_monitors([allu], mirror=False)
    sent: list = []
    tick(at, sent)
    bms.publish_dolby()
    emulator.fail_for = {allu.id}
    assert allu.id in tick(at + timedelta(minutes=5), sent).discovery.save_failed
    monkeypatch.setattr(catalogue, "now_ist", lambda: at + timedelta(minutes=6))
    catalogue._record_sync("hyderabad", catalogue.SyncStatus.OK, "", 44, mirror=False)
    emulator.fail_for = set()
    bms.tick_counts()
    report = tick(at + timedelta(minutes=10), sent)
    assert report.discovery.retried == {allu.id: [(DOLBY, "Dolby Cinema")]} and bms.tick_counts()[0] == 0
    assert [minutes(at, w) for w, _, _ in sent] == [10]
    assert variants(emulator, allu.id).count(DOLBY) == 1


def test_b3_partial_success_keeps_the_failed_watch_s_work_and_restores_the_shared_read(
        emulator, monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    allu, prasads = watch(at), watch(at, PRASADS_PCX, interval=10, owner="uid-b")
    emulator.store.save_monitors([allu, prasads], mirror=False)
    sent: list = []
    tick(at, sent)
    bms.publish_dolby()
    emulator.fail_for = {prasads.id}
    report = tick(at + timedelta(minutes=5), sent)
    assert allu.id in report.discovery.updated and prasads.id in report.discovery.save_failed
    assert list(pending(emulator)) == [prasads.id]
    emulator.fail_for = set()
    state_mod.invalidate_cache()                                     # as a new segment would start
    report = tick(at + timedelta(minutes=10), sent)                  # shared boundary
    assert report.discovery.retried == {prasads.id: [(DOLBY, "Dolby Cinema")]}
    assert sorted(report.checked) == sorted([allu.id, prasads.id])
    assert report.fetches == 1 and report.sharing.shared_fetches == 1
    assert DOLBY in variants(emulator, prasads.id) and variants(emulator, allu.id).count(DOLBY) == 1
    assert pending(emulator) == {}
    assert [(m, minutes(at, w)) for w, m, _ in sent] == [(allu.id, 5)]


@pytest.mark.parametrize("change", ["stop", "delete", "expire"])
def test_b3_pending_work_is_discarded_for_a_stopped_deleted_or_expired_watch(emulator, monkeypatch, at, change):
    bms = BookMyShow(monkeypatch)
    allu, prasads = watch(at), watch(at, PRASADS_PCX, interval=10, owner="uid-b")
    emulator.store.save_monitors([allu, prasads], mirror=False)
    sent: list = []
    tick(at, sent)
    bms.publish_dolby()
    emulator.fail_for = {allu.id}
    tick(at + timedelta(minutes=5), sent)
    emulator.fail_for = set()
    when = at + timedelta(minutes=10)
    if change == "expire":
        fields = doc(emulator, allu.id)
        fields["monitor_until"] = to_iso(when - timedelta(minutes=1))
        emulator.app.set("monitors", allu.id, fields)
    else:
        app_edit(emulator, allu, change, at)
    report = tick(when, sent)
    assert allu.id in report.discovery.discarded and allu.id not in report.checked
    assert pending(emulator) == {}
    assert DOLBY not in variants(emulator, allu.id) and sent == []


# ── Blocker 4 ─────────────────────────────────────────────────────────────
def test_b4_only_the_bound_document_is_expedited_and_only_when_naturally_due(emulator, monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    twin = watch(at, monitor_id="d44a3e4b0004", owner="uid-someone-else")
    emulator.store.save_monitors([allu, twin], mirror=False)
    tick(at)
    bms.publish_dolby()
    bms.tick_counts()
    early = tick(at + timedelta(minutes=4), force=True, monitor_id=allu.id)
    assert early.checked == [allu.id] and early.discovery.expedited == [] and bms.tick_counts()[0] == 0
    natural = tick(at + timedelta(minutes=9))
    assert natural.discovery.expedited == ["hyderabad"]
    assert DOLBY in variants(emulator, allu.id) and DOLBY in variants(emulator, twin.id)
    state_mod.save_monitors([twin], mirror=False)                    # only the twin left running
    emulator.app.delete("monitors", allu.id)
    assert not discovery.expedited_reason(twin, None)


# ── Review 2 · blocker 1: nothing stale is accepted ──────────────────────
def _store_dolby(emulator, *monitors):
    for m in monitors:
        fields = doc(emulator, m.id)
        fields["movie"]["variants"] = [*fields["movie"].get("variants", []), [DOLBY, "Dolby Cinema"]]
        emulator.app.set("monitors", m.id, fields)


@pytest.mark.parametrize("save", ["state-save-succeeds", "state-save-fails"])
def test_r1_deletion_during_the_in_flight_showtime_request(emulator, monkeypatch, at, save):
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu, prasads = watch(at), watch(at, PRASADS_PCX, interval=10, owner="uid-b")
    emulator.store.save_monitors([allu, prasads], mirror=False)
    _store_dolby(emulator, allu, prasads)
    unresolved = lambda t: {t.key: TargetState(availability=Availability.SHOW_NOT_AVAILABLE)}  # noqa: E731
    state_mod.save_state({
        allu.id: MonitorState(last_check_at=at - timedelta(minutes=5), targets=unresolved(ALLU_DOLBY)),
        prasads.id: MonitorState(last_check_at=at - timedelta(minutes=10), targets=unresolved(PRASADS_PCX)),
    }, mirror=False)
    carry = dict(load_state())
    for ms in carry.values():
        ms.check_count += 7
    bms.on_request = lambda: app_edit(emulator, allu, "delete", at)
    emulator.fail_state_writes = save == "state-save-fails"
    sent: list = []
    if save == "state-save-fails":
        with pytest.raises(fs.FirestoreError):
            tick(at, sent, carry=carry)
    else:
        report = tick(at, sent, carry=carry)
        assert report.withheld == {allu.id: "missing"} and report.checked == [prasads.id]
    assert sent == [] and allu.id not in carry
    assert doc(emulator, allu.id, "monitor_state") is None
    emulator.fail_state_writes = False
    tick(at + timedelta(minutes=10), sent, carry=carry)
    assert doc(emulator, allu.id) is None and doc(emulator, allu.id, "monitor_state") is None
    assert doc(emulator, prasads.id, "monitor_state")["check_count"] >= 8


def test_r1_a_terminal_503_on_the_re_read_is_not_accepted(emulator, monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu = watch(at)
    emulator.store.save_monitors([allu], mirror=False)
    _store_dolby(emulator, allu)
    emulator.fail_get = {allu.id}
    sent: list = []
    report = tick(at, sent)
    assert report.withheld == {allu.id: "unverified"} and sent == []
    assert doc(emulator, allu.id, "monitor_state") is None
    emulator.fail_get = set()
    report = tick(at + timedelta(seconds=30), sent)                       # still due: checked now
    assert report.checked == [allu.id] and [c.kind.value for _, _, c in sent] == ["TICKETS_LIVE"]


def test_r1_a_deletion_just_before_the_alert_is_recorded_stops_the_alert(emulator, monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu = watch(at)
    emulator.store.save_monitors([allu], mirror=False)
    _store_dolby(emulator, allu)
    emulator.before_transaction = lambda: app_edit(emulator, allu, "delete", at)
    sent: list = []
    report = tick(at, sent)
    assert sent == [] and allu.id in report.gone
    assert doc(emulator, allu.id, "monitor_state") is None


# ── Review 2 · blocker 2: private, valid, durable across processes ───────
def test_r2_pending_work_is_valid_firestore_and_recovered_by_a_new_worker_process(
        emulator, monkeypatch, at, isolated_data):
    import json
    import subprocess
    import sys
    from pathlib import Path

    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    emulator.store.save_monitors([allu], mirror=False)
    tick(at)
    bms.publish_dolby()
    emulator.fail_for = {allu.id}
    tick(at + timedelta(minutes=5))
    # Accepted by the real Firestore (no array inside an array) …
    assert pending(emulator)[allu.id]["codes"] == [{"code": DOLBY, "label": "Dolby Cinema"}]
    # … and nothing about it in the public clock file.
    assert allu.id not in store.DISCOVERY_FILE.read_text()
    emulator.fail_for = set()
    root = Path(__file__).resolve().parents[1]
    child = subprocess.run(
        [sys.executable, str(root / "tests" / "discovery_worker_invocation.py")],
        env={**os.environ, "RADAR_TEST_INVOCATION": json.dumps(
            {"data_dir": str(isolated_data), "at": (at + timedelta(minutes=10)).isoformat(), "dolby": True})},
        capture_output=True, text=True, timeout=120, cwd=str(root))
    assert child.returncode == 0, child.stderr[-2000:]
    result = json.loads(child.stdout.strip().splitlines()[-1])
    assert result["pid"] != os.getpid()                                  # a different process
    assert result["retried"] == {allu.id: [[DOLBY, "Dolby Cinema"]]}
    assert result["sent"] == ["TICKETS_LIVE"]
    assert pending(emulator) == {} and DOLBY in variants(emulator, allu.id)


# ── Review 2 · blocker 5: the private configuration ──────────────────────
def test_r5_the_watch_is_bound_only_by_the_private_document(emulator, monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    emulator.store.save_monitors([allu], mirror=False)
    emulator.app.delete("worker_runtime", "expedited_discovery")          # not configured
    tick(at)
    bms.publish_dolby()
    assert tick(at + timedelta(minutes=5)).discovery.expedited == []
    emulator.app.set("worker_runtime", "expedited_discovery", {"monitor_id": ALLU_ID})   # incomplete
    assert tick(at + timedelta(minutes=10)).discovery.expedited == []
    emulator.app.set("worker_runtime", "expedited_discovery", {"monitor_id": ALLU_ID, "owner_uid": ALLU_OWNER})
    assert tick(at + timedelta(minutes=15)).discovery.expedited == ["hyderabad"]


def test_r5_real_firestore_errors_reach_no_log_with_a_document_id(emulator, capsys, at):
    allu = watch(at)
    emulator.store.save_monitors([allu], mirror=False)
    _, version = emulator.store.client.get_versioned("monitors", allu.id)
    emulator.app.delete("monitors", allu.id)
    with pytest.raises(fs.FirestoreError) as refused:
        emulator.store.client.update_fields("monitors", allu.id, {"movie": {"variants": []}},
                                            mask=["movie.variants"], update_time=version)
    out = capsys.readouterr().out
    assert allu.id not in out and allu.id not in str(refused.value)


# ── Review 3 ──────────────────────────────────────────────────────────────
def _new_worker(at_, isolated_data, **faults):
    """One worker tick in a brand-new process (tests/discovery_worker_invocation.py)."""
    import json
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    child = subprocess.run(
        [sys.executable, str(root / "tests" / "discovery_worker_invocation.py")],
        env={**os.environ, "RADAR_TEST_INVOCATION": json.dumps(
            {"data_dir": str(isolated_data), "at": at_.isoformat(), "dolby": True, **faults})},
        capture_output=True, text=True, timeout=120, cwd=str(root))
    assert child.returncode == 0, child.stderr[-2000:]
    result = json.loads(child.stdout.strip().splitlines()[-1])
    assert result["pid"] != os.getpid()
    return result


def test_q1_expiry_during_the_request_is_judged_at_accept_time(emulator, monkeypatch, at):
    from monitor import checker

    clock = [1000.0]
    monkeypatch.setattr(checker, "_monotonic", lambda: clock[0])
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu = watch(at)
    allu.monitor_until = at + timedelta(seconds=10)
    emulator.store.save_monitors([allu], mirror=False)
    _store_dolby(emulator, allu)
    bms.on_request = lambda: clock.__setitem__(0, clock[0] + 30)
    sent: list = []
    report = tick(at, sent)
    assert report.withheld == {allu.id: "not_running"} and sent == []
    assert doc(emulator, allu.id, "monitor_state") is None


@pytest.mark.parametrize("edit", ["stop", "other-venue"])
def test_q1_a_stop_or_edit_before_the_reservation_stops_the_alert(emulator, monkeypatch, at, edit):
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu = watch(at)
    emulator.store.save_monitors([allu], mirror=False)
    _store_dolby(emulator, allu)
    emulator.before_transaction = lambda: app_edit(emulator, allu, edit, at)
    marked: list = []                                                    # notified_at in the first state commit
    emulator.after_state_commit = lambda: marked.append(
        (((doc(emulator, allu.id, "monitor_state") or {}).get("targets") or {}).get(ALLU_DOLBY.key) or {})
        .get("notified_at"))
    sent: list = []
    report = tick(at, sent)
    assert sent == [] and report.withheld_alerts
    assert not any(marked)                                               # the reservation itself was refused
    assert doc(emulator, allu.id, "monitor_state") is None              # and the stale observation discarded
    assert report.discarded == {allu.id: "changed" if edit == "other-venue" else "not_running"}


@pytest.mark.parametrize("edit", ["delete", "stop"])
def test_q1_a_deletion_or_stop_after_the_reservation_stops_the_email(emulator, monkeypatch, at, edit):
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu = watch(at)
    emulator.store.save_monitors([allu], mirror=False)
    _store_dolby(emulator, allu)
    emulator.after_state_commit = lambda: app_edit(emulator, allu, edit, at)
    sent: list = []
    report = tick(at, sent)
    assert sent == [] and report.withheld_alerts == [
        f"{allu.id[:8]}: {'missing' if edit == 'delete' else 'not_running'}"]


def test_q2_the_app_s_delete_racing_the_first_state_record_leaves_no_orphan(emulator, at):
    allu = watch(at)
    emulator.store.save_monitors([allu], mirror=False)
    raced = []

    def app_transport(method, url, token, body):
        status, payload = emulator.raw(method, url, token, body)
        if method == "GET" and url.endswith(f"/monitor_state/{allu.id}") and status == 404 and not raced:
            raced.append(True)                       # the worker writes the first record now
            assert state_mod.save_state({allu.id: MonitorState(check_count=1)}, mirror=False) == {}
        return status, payload

    app = state_mod._FirestoreStore(fs.FirestoreClient(PROJECT, lambda: "owner", transport=app_transport),
                                    uid=ALLU_OWNER)
    app.delete_monitor(allu.id)
    assert raced and doc(emulator, allu.id) is None
    assert doc(emulator, allu.id, "monitor_state") is None
    assert state_mod.save_state({allu.id: MonitorState(check_count=2)}, mirror=False) == {allu.id: "missing"}


def test_q2_a_terminal_503_on_a_mixed_batch_still_forgets_the_deleted_monitor(emulator, monkeypatch, at):
    BookMyShow(monkeypatch)
    allu, prasads = watch(at), watch(at, PRASADS_PCX, interval=10, owner="uid-b")
    emulator.store.save_monitors([allu, prasads], mirror=False)
    unresolved = lambda t: {t.key: TargetState(availability=Availability.SHOW_NOT_AVAILABLE)}  # noqa: E731
    state_mod.save_state({
        allu.id: MonitorState(last_check_at=at - timedelta(minutes=5), targets=unresolved(ALLU_DOLBY)),
        prasads.id: MonitorState(last_check_at=at - timedelta(minutes=10), targets=unresolved(PRASADS_PCX)),
    }, mirror=False)
    carry = dict(load_state())
    for ms in carry.values():
        ms.check_count += 7
    emulator.before_transaction = lambda: app_edit(emulator, allu, "delete", at)
    emulator.fail_state_writes = True
    with pytest.raises(fs.FirestoreError):
        tick(at, carry=carry)
    assert allu.id not in carry and prasads.id in carry
    emulator.fail_state_writes = False
    tick(at + timedelta(minutes=10), carry=carry)
    assert doc(emulator, allu.id, "monitor_state") is None
    assert doc(emulator, prasads.id, "monitor_state")["check_count"] >= 8


def test_q3_double_failure_then_a_newer_catalogue_sync_is_recovered_by_a_new_worker(
        emulator, monkeypatch, at, isolated_data):
    from monitor import catalogue

    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    emulator.store.save_monitors([allu], mirror=False)
    tick(at)
    bms.publish_dolby()
    emulator.fail_for = {allu.id}                     # the sibling write fails …
    emulator.fail_pending_writes = True               # … and so does the pending write
    tick(at + timedelta(minutes=5))
    assert pending(emulator) == {}
    assert store.load_discovery()["bookmyshow:hyderabad"]["relist"] is True
    monkeypatch.setattr(catalogue, "now_ist", lambda: at + timedelta(minutes=6))
    catalogue._record_sync("hyderabad", catalogue.SyncStatus.OK, "", 44, mirror=False)
    emulator.fail_for, emulator.fail_pending_writes = set(), False
    result = _new_worker(at + timedelta(minutes=10), isolated_data)
    assert result["listed"] == ["hyderabad"] and result["sent"] == ["TICKETS_LIVE"]
    assert DOLBY in variants(emulator, allu.id)


def test_q3_a_new_worker_whose_pending_read_recovers_merges_and_never_overwrites(
        emulator, monkeypatch, at, isolated_data):
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    emulator.store.save_monitors([allu], mirror=False)
    tick(at)
    older = {"code": "ET00599900", "label": "IMAX 3D"}
    emulator.app.set("worker_runtime", "discovery_pending", {"records": {allu.id: {
        "region": "bookmyshow:hyderabad", "codes": [older],
        "identity": discovery.watch_identity(allu), "at": to_iso(at)}}})
    bms.publish_dolby()
    result = _new_worker(at + timedelta(minutes=5), isolated_data,
                         fail_get_times={"discovery_pending": fs.MAX_ATTEMPTS}, fail_for=[allu.id])
    assert result["unused_get_failures"] == {"discovery_pending": 0}     # the failed-read path was taken
    assert pending(emulator)[allu.id]["codes"] == [older, {"code": DOLBY, "label": "Dolby Cinema"}]


# ══════════════════════════════════════════════════════════════════════════
# Review 4 — the six reproduced defects, against the real emulator
# ══════════════════════════════════════════════════════════════════════════
def _remove_dolby(emulator, monitor):
    fields = doc(emulator, monitor.id)
    fields["movie"]["variants"] = [p for p in fields["movie"].get("variants", []) if p[0] != DOLBY]
    emulator.app.set("monitors", monitor.id, fields)


@pytest.mark.parametrize("when", ["during-the-fetch", "before-the-reservation", "before-delivery"])
def test_t1_a_removed_sibling_event_never_alerts(emulator, monkeypatch, at, when):
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu = watch(at)
    emulator.store.save_monitors([allu], mirror=False)
    _store_dolby(emulator, allu)
    remove = lambda: _remove_dolby(emulator, allu)  # noqa: E731
    if when == "during-the-fetch":
        bms.on_request = remove
    elif when == "before-the-reservation":
        emulator.before_transaction = remove
    else:
        emulator.after_state_commit = remove
    sent: list = []
    report = tick(at, sent)
    assert sent == [] and report.emails_sent == 0
    assert "event_removed" in {*report.withheld.values(), *report.discarded.values()}
    target = ((doc(emulator, allu.id, "monitor_state") or {}).get("targets") or {}).get(ALLU_DOLBY.key) or {}
    assert not target.get("notified_at") and target.get("availability") in (None, "UNKNOWN")


@pytest.mark.parametrize("window", ["before-the-reservation", "before-the-final-look"])
def test_t2_a_rejected_stale_observation_leaves_the_previous_record(emulator, monkeypatch, at, window):
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu = watch(at)
    emulator.store.save_monitors([allu], mirror=False)
    _store_dolby(emulator, allu)
    state_mod.save_state({allu.id: MonitorState(
        last_check_at=at - timedelta(minutes=5), check_count=3,
        targets={ALLU_DOLBY.key: TargetState(availability=Availability.SHOW_NOT_AVAILABLE)})}, mirror=False)
    prior = doc(emulator, allu.id, "monitor_state")
    edit = lambda: app_edit(emulator, allu, "other-venue", at)  # noqa: E731
    if window == "before-the-reservation":
        emulator.before_transaction = edit
    else:
        emulator.after_state_commit = edit
    sent: list = []
    report = tick(at, sent)
    assert sent == [] and report.discarded == {allu.id: "changed"}
    assert doc(emulator, allu.id, "monitor_state") == prior


def test_t3_a_demoted_owner_s_normalized_watch_keeps_being_checked(emulator, monkeypatch, at):
    from monitor import policy
    from monitor.models import TheatreTarget

    amb = TheatreTarget("AMBH", "AMB Cinemas", "Gachibowli", "2D")
    demoted = watch(at, amb, interval=5, owner="uid-demoted")
    demoted.categories = ["GOLD"]
    emulator.store.save_monitors([demoted], mirror=False)
    policy.set_identity_resolver(lambda uids: {
        uid: policy.OwnerIdentity(email="member@example.com", email_verified=True, admin=False) for uid in uids})
    BookMyShow(monkeypatch)
    checked = [minute for minute in range(0, 31, 5)
               if demoted.id in tick(at + timedelta(minutes=minute)).checked]
    assert checked == [0, 10, 20, 30]
    assert doc(emulator, demoted.id)["interval_minutes"] == 5            # the store is never rewritten


def test_t4_a_terminal_503_on_the_app_s_sweep_is_cleaned_up_by_delete_again_or_the_worker(
        emulator, monkeypatch, at):
    allu = watch(at)
    emulator.store.save_monitors([allu], mirror=False)
    raced = []

    def app_transport(method, url, token, body):
        if method == "POST" and url.endswith(":commit") and emulator.fail_state_deletes and any(
                "/monitor_state/" in w.get("delete", "") for w in (body or {}).get("writes") or []):
            return 503, {"error": {"code": 503, "status": "UNAVAILABLE", "message": "injected outage"}}
        status, payload = emulator.raw(method, url, token, body)
        if method == "GET" and url.endswith(f"/monitor_state/{allu.id}") and status == 404 and not raced:
            raced.append(True)
            assert state_mod.save_state({allu.id: MonitorState(check_count=1)}, mirror=False) == {}
        return status, payload

    app = state_mod._FirestoreStore(fs.FirestoreClient(PROJECT, lambda: "owner", transport=app_transport),
                                    uid=ALLU_OWNER)
    emulator.fail_state_deletes = True
    app.delete_monitor(allu.id)
    emulator.fail_state_deletes = False
    assert doc(emulator, allu.id) is None and doc(emulator, allu.id, "monitor_state") is not None
    # A stopped monitor's state is not an orphan and must survive the sweep.
    stopped = watch(at, PRASADS_PCX, interval=10, owner="uid-b")
    stopped.status = MonitorStatus.STOPPED
    emulator.store.save_monitors([stopped], mirror=False)
    state_mod.save_state({stopped.id: MonitorState(check_count=9)}, mirror=False)
    BookMyShow(monkeypatch)
    report = tick(at)                                                    # the worker's next invocation
    assert report.orphans_swept == [allu.id]
    assert doc(emulator, allu.id, "monitor_state") is None
    assert doc(emulator, stopped.id, "monitor_state")["check_count"] == 9


def test_t4_deleting_again_retries_the_cleanup(emulator, at):
    allu = watch(at)
    emulator.store.save_monitors([allu], mirror=False)
    state_mod.save_state({allu.id: MonitorState(check_count=1)}, mirror=False)
    emulator.app.commit([("monitors", allu.id, None)])                   # deleted; its sweep never ran
    app = state_mod._FirestoreStore(fs.FirestoreClient(PROJECT, lambda: "owner", transport=emulator.raw),
                                    uid=ALLU_OWNER)
    app.delete_monitor(allu.id)
    assert doc(emulator, allu.id, "monitor_state") is None


def test_t5_a_relist_mark_lists_the_city_in_a_new_worker_for_a_resolved_watch(
        emulator, monkeypatch, at, isolated_data):
    from monitor import catalogue

    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    emulator.store.save_monitors([allu], mirror=False)
    tick(at)
    bms.publish_dolby()
    emulator.fail_for = {allu.id}                     # the sibling write fails …
    emulator.fail_pending_writes = True               # … and so does the pending write
    tick(at + timedelta(minutes=5))
    assert pending(emulator) == {}
    assert store.load_discovery()["bookmyshow:hyderabad"]["relist"] is True
    # The watch has since resolved from the events it already knew.
    state_mod.save_state({allu.id: MonitorState(
        last_check_at=at + timedelta(minutes=5), check_count=2,
        targets={ALLU_DOLBY.key: TargetState(availability=Availability.AVAILABLE,
                                             notified_availability=Availability.AVAILABLE)})}, mirror=False)
    monkeypatch.setattr(catalogue, "now_ist", lambda: at + timedelta(minutes=6))
    catalogue._record_sync("hyderabad", catalogue.SyncStatus.OK, "", 44, mirror=False)   # newer timestamp
    emulator.fail_for, emulator.fail_pending_writes = set(), False
    result = _new_worker(at + timedelta(minutes=10), isolated_data)
    assert result["listed"] == ["hyderabad"]                             # the mark enqueued the city
    assert DOLBY in variants(emulator, allu.id)
    assert "relist" not in store.load_discovery()["bookmyshow:hyderabad"]


def test_fresh_worker_retries_alert_after_failed_last_look_and_rollback(
        emulator, monkeypatch, at, isolated_data):
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu = watch(at)
    emulator.store.save_monitors([allu], mirror=False)
    _store_dolby(emulator, allu)
    sent = []

    def fail_after_preparation():
        emulator.fail_get.add(allu.id)
        emulator.fail_state_writes = True

    emulator.after_state_commit = fail_after_preparation
    report = tick(at, sent, carry={})
    assert report.withheld_alerts == [f"{allu.id[:8]}: unverified"] and not sent
    assert emulator.fail_get and emulator.fail_state_writes
    result = _new_worker(at + timedelta(minutes=5), isolated_data)
    assert result["sent"] == ["TICKETS_LIVE"]
    result = _new_worker(at + timedelta(minutes=10), isolated_data)
    assert result["sent"] == []



@pytest.mark.parametrize(("outcome", "retry", "stage"), [
    ("mail_disconnect", True, "MAIL"),
    ("rcpt_disconnect", True, "RCPT"),
    ("mail_reject", True, "MAIL"),
    ("rcpt_reject", True, "RCPT"),
    ("data_timeout", True, "DATA"),
    ("final_reject", True, "BODY"),
    ("body_disconnect", False, "BODY"),
    ("final_reply_lost", False, "BODY"),
    ("confirmed", False, "BODY"),
])
def test_smtp_stage_controls_alert_recovery_in_a_fresh_worker(
        emulator, monkeypatch, at, isolated_data, outcome, retry, stage):
    from monitor import checker
    from tests.smtp_protocol import install_smtp

    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu = watch(at)
    emulator.store.save_monitors([allu], mirror=False)
    _store_dolby(emulator, allu)
    smtp = install_smtp(monkeypatch, outcome)

    report = checker.run_once(at=at, mirror=False)
    assert report.emails_sent == int(outcome == "confirmed")
    assert [cmd for cmd in smtp.commands if cmd not in {"QUIT", "RSET"}][-1] == stage

    before = doc(emulator, allu.id, "monitor_state")["targets"][ALLU_DOLBY.key]
    assert (before["notified_availability"] == "AVAILABLE") is not retry

    recovered = _new_worker(at + timedelta(minutes=5), isolated_data, smtp_protocol=True)
    assert recovered["emails_sent"] == int(retry)
    assert recovered["smtp_commands"] == (
        ["EHLO", "AUTH", "MAIL", "RCPT", "DATA", "BODY", "QUIT"] if retry else []
    )
    mark = doc(emulator, allu.id, "monitor_state")["targets"][ALLU_DOLBY.key]
    assert mark["notified_availability"] == "AVAILABLE"


# ══════════════════════════════════════════════════════════════════════════
# The missed-scan watchdog's private document, on the real emulator
# ══════════════════════════════════════════════════════════════════════════
def test_scan_watchdog_state_survives_a_restart_and_alerts_once(emulator, monkeypatch, at):
    """An outage while the worker runs (BookMyShow refusing it): one alert,
    stored in worker_runtime/scan_watchdog as valid Firestore values; a new
    process reads it back and neither repeats the alert nor misses the
    recovery."""
    from monitor import checker
    from monitor.scan_watchdog import ScanWatchdog
    from platforms.base import PlatformBlocked

    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    emulator.store.save_monitors([allu], mirror=False)
    sent = []

    def ticks(dog, start, minutes):
        for k in range(minutes * 2 + 1):
            t = start + timedelta(seconds=30 * k)
            report = checker.run_once(at=t, mirror=False, notifier=lambda m, c: None)
            dog.after_tick(report.monitors, report.state, t, deferred=report.deferred)

    def new_dog(started):
        dog = ScanWatchdog(send=lambda to, s, h, x: sent.append(s), recipient=lambda: "ops@example.com",
                           segment_started=started)
        dog.start(started)
        return dog

    ticks(new_dog(at), at, 10)
    real = bms.provider.fetch
    monkeypatch.setattr(bms.provider, "fetch", lambda *a, **k: (_ for _ in ()).throw(PlatformBlocked("403")))
    ticks(new_dog(at + timedelta(minutes=10, seconds=30)), at + timedelta(minutes=10, seconds=30), 22)
    assert len(sent) == 1 and "alert" in sent[0]
    stored = emulator.app.get("worker_runtime", "scan_watchdog")
    assert stored["monitors"][allu.id]["alert"]["missed"] >= 3 and stored["outbox"] == []
    ticks(new_dog(at + timedelta(minutes=33)), at + timedelta(minutes=33), 2)     # restart, still failing
    assert len(sent) == 1
    monkeypatch.setattr(bms.provider, "fetch", real)
    ticks(new_dog(at + timedelta(minutes=36)), at + timedelta(minutes=36), 6)
    assert len(sent) == 2 and "recovered" in sent[1]
    assert "alert" not in emulator.app.get("worker_runtime", "scan_watchdog")["monitors"][allu.id]
