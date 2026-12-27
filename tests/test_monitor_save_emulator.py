"""Saving a monitor as the signed-in administrator, on the Firestore emulator.

The production failure of 14 Dec 2026 — ``POST :commit: HTTP 403
PERMISSION_DENIED`` when starting a monitor — reproduced on the real
persistence path: ``monitor.state.upsert_monitor`` as a signed-in account
(an ID token with the ``admin`` claim, the app's own Firestore REST client),
judged by Firestore's own rules evaluation.

* With ``firestore.rules`` as in this repository, a two-minute ALLU Dolby
  monitor is saved, exactly as the app writes it.
* With the rules production still had (the administrator's interval clause
  before the 14 Dec release: five minutes only), the same save is refused
  with 403 PERMISSION_DENIED and nothing is written; five minutes is saved.

Run with ``npm test`` from ``tests/firestore_rules`` (CI's firebase-emulators
job), which starts the emulator on 127.0.0.1:8080; skipped otherwise.
"""
from __future__ import annotations

import base64
import json
import os
import time
from datetime import timedelta
from pathlib import Path

import pytest
import requests

from config import firestore as fs
from config.timezone import now_ist
from monitor import state as state_mod
from monitor.models import Monitor, MovieRef, TheatreTarget

FIRESTORE = os.environ.get("FIRESTORE_EMULATOR_HOST")
pytestmark = pytest.mark.skipif(not FIRESTORE, reason="requires the loopback Firestore emulator "
                                                      "(tests/firestore_rules: npm test)")
ROOT = Path(__file__).resolve().parents[1]
PROJECT = "demo-ticketradar-save"
ADMIN = {"uid": "uid-admin-save", "email": "admin@example.com"}
#: The administrator's interval clause as published before the 14 Dec release.
CURRENT = "(isAdmin() && d.interval_minutes in [2, 5])"
PUBLISHED_BEFORE = "(isAdmin() && d.interval_minutes == 5)"


def _b64(data: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")


def id_token(user: dict, *, admin: bool) -> str:
    """An unsigned Firebase ID token: the emulator accepts these, production never would."""
    now = int(time.time())
    claims = {"iss": f"https://securetoken.google.com/{PROJECT}", "aud": PROJECT, "sub": user["uid"],
              "user_id": user["uid"], "email": user["email"], "email_verified": True, "iat": now,
              "exp": now + 3600, "auth_time": now, "firebase": {"sign_in_provider": "password"},
              **({"admin": True} if admin else {})}
    return f"{_b64({'alg': 'none', 'typ': 'JWT'})}.{_b64(claims)}."


def transport(method, url, token, body):
    path = url.removeprefix(fs.BASE)
    reply = requests.request(method, f"http://{FIRESTORE}/v1{path}", json=body, timeout=10,
                             headers={"Authorization": f"Bearer {token}"}, allow_redirects=False)
    return reply.status_code, reply.json()


def publish(rules: str) -> None:
    reply = requests.put(f"http://{FIRESTORE}/emulator/v1/projects/{PROJECT}:securityRules", timeout=10,
                         json={"rules": {"files": [{"name": "firestore.rules", "content": rules}]}})
    assert reply.status_code == 200, reply.text


def stored(monitor_id: str) -> dict | None:
    admin = fs.FirestoreClient(PROJECT, lambda: "owner", transport=transport)   # the emulator's bypass
    return admin.get("monitors", monitor_id)


@pytest.fixture
def signed_in_admin(monkeypatch):
    assert FIRESTORE == "127.0.0.1:8080", "only the fixed loopback emulator port"
    requests.delete(f"http://{FIRESTORE}/emulator/v1/projects/{PROJECT}/databases/(default)/documents",
                    timeout=10)
    token = id_token(ADMIN, admin=True)
    monkeypatch.setattr(state_mod, "_transport", transport)
    monkeypatch.setattr(fs, "_sleep", lambda _s: None)
    state_mod.set_scope_provider(lambda: state_mod.Scope(PROJECT, ADMIN["uid"], lambda: token, admin=True,
                                                         email=ADMIN["email"], deployment=True))
    state_mod.invalidate_cache()
    yield
    state_mod.set_scope_provider(None)
    state_mod.invalidate_cache()


def allu_dolby(interval: int) -> Monitor:
    """What the wizard saves for ALLU · Dolby Cinema on 17 Dec (app.start_monitor)."""
    movie = MovieRef("bookmyshow", "ET00439706", "Avengers: Doomsday", "HYD", "hyderabad", city="Hyderabad",
                     language="English")
    monitor = Monitor(movie=movie, targets=[TheatreTarget("ALUC", "ALLU Cinemas", "Kokapet", "Dolby Cinema")],
                      interval_minutes=interval, monitor_until=now_ist() + timedelta(days=2),
                      notify_email=ADMIN["email"], start_immediately=True, date_codes=["20261217"],
                      owner_uid=ADMIN["uid"])
    monitor.first_check_requested_at = now_ist()
    return monitor


def _save(monitor: Monitor, *, mirror: bool = False) -> None:
    """As the app saves: a deployment's store takes a new monitor no other way."""
    state_mod.save_admitted(monitor, lambda _stored: None, mirror=mirror)


def repository_rules() -> str:
    rules = (ROOT / "firestore.rules").read_text(encoding="utf-8")
    assert rules.count(CURRENT) == 1
    return rules


def test_with_the_repository_rules_a_two_minute_monitor_is_saved(signed_in_admin):
    publish(repository_rules())
    monitor = allu_dolby(2)
    _save(monitor, mirror=False)
    doc = stored(monitor.id)
    assert doc and doc["interval_minutes"] == 2 and doc["status"] == "ACTIVE"
    assert doc["date_codes"] == ["20261217"] and doc["targets"][0]["venue_code"] == "ALUC"


def test_with_the_rules_production_still_had_two_minutes_is_refused_and_nothing_is_written(signed_in_admin):
    publish(repository_rules().replace(CURRENT, PUBLISHED_BEFORE))
    monitor = allu_dolby(2)
    with pytest.raises(fs.FirestoreError) as refused:
        _save(monitor, mirror=False)
    assert refused.value.status == 403 and refused.value.reason == "PERMISSION_DENIED"   # the production log's
    assert stored(monitor.id) is None                                                    # nothing partly written
    five = allu_dolby(5)                                                                 # and creation still works
    _save(five, mirror=False)
    assert stored(five.id)["interval_minutes"] == 5


def test_the_recent_history_range_is_allowed_by_the_rules_and_reads_only_recent_lines(signed_in_admin):
    """The id-range history query (15 Dec 2026: the full read spent the daily
    quota), as the signed-in account, judged by the repository's rules."""
    from datetime import timedelta as td

    from config.timezone import to_iso

    publish(repository_rules())
    admin = fs.FirestoreClient(PROJECT, lambda: "owner", transport=transport)
    for days in (40, 30, 1):
        at = now_ist() - td(days=days)
        stamp = to_iso(at).replace(":", "").replace("-", "")[:15]
        admin.set("history", f"{stamp}-m1-{days:06x}", {"monitor_id": "m1", "kind": "ERROR", "message": f"{days}",
                                                        "at": to_iso(at), "owner_uid": ADMIN["uid"]})
    state_mod.invalidate_cache()
    assert [h["message"] for h in state_mod.load_history()] == ["1"]


def test_the_worker_counts_monitors_and_reads_only_the_active_ones(signed_in_admin):
    """The aggregation query, answered by Firestore itself rather than the
    in-memory fake: what the worker's start-up report and idle ticks rely on."""
    publish(repository_rules())
    running, finished = allu_dolby(5), allu_dolby(5)
    for monitor in (running, finished):
        _save(monitor, mirror=False)
    state_mod.stop_monitor(finished.id, mirror=False)
    worker = state_mod._FirestoreStore(fs.FirestoreClient(PROJECT, lambda: "owner", transport=transport), uid=None)
    assert (worker.count_monitors(), worker.count_monitors(active=True)) == (2, 1)
    assert [m.id for m in worker.load_monitors_for_checking()] == [running.id]
    assert stored(finished.id)["status"] == "STOPPED"                     # kept, only not read
    # An account may count its own monitors and nobody else's.
    assert state_mod.count_monitors() == 2
    account = fs.FirestoreClient(PROJECT, lambda: id_token(ADMIN, admin=True), transport=transport)
    with pytest.raises(fs.FirestoreError) as refused:
        account.count("monitors")
    assert refused.value.status == 403


def test_an_orphan_is_swept_and_the_day_recorded(signed_in_admin, monkeypatch):
    from monitor import checker

    publish(repository_rules())
    worker = fs.FirestoreClient(PROJECT, lambda: "owner", transport=transport)
    finished = allu_dolby(5)
    _save(finished, mirror=False)
    state_mod.stop_monitor(finished.id, mirror=False)
    record = {**state_mod.MonitorState(check_count=3).to_dict(), fs.OWNER: ADMIN["uid"]}
    for monitor_id in (finished.id, "0123456789ab"):
        worker.set("monitor_state", monitor_id, record)
    store = state_mod._FirestoreStore(worker, uid=None)
    monkeypatch.setattr(state_mod, "_backend", lambda: store)
    at = now_ist()

    assert checker.run_once(at=at, notifier=lambda m, c: None).orphans_swept == ["0123456789ab"]
    assert worker.get("monitor_state", finished.id)["check_count"] == 3
    assert worker.get("worker_runtime", "orphan_sweep") == {"swept_at": at.isoformat()}
    checker._orphan_swept_at = None                                        # the next runner
    worker.set("monitor_state", "0123456789ab", record)
    assert checker.run_once(at=at + timedelta(hours=1), notifier=lambda m, c: None).orphans_swept == []


def _worker_store():
    return state_mod._FirestoreStore(fs.FirestoreClient(PROJECT, lambda: "owner", transport=transport), uid=None)


def test_firestore_itself_tells_a_swap_and_a_change_from_no_change(signed_in_admin):
    """``active_unchanged`` as Firestore evaluates it, on documents the app
    wrote and with more monitors than one query's alternatives."""
    publish(repository_rules())
    worker = _worker_store()
    for i in range(33):
        monitor = allu_dolby(5)
        monitor.id = f"{i:012x}"
        if i % 2:
            monitor.first_check_requested_at = now_ist()
        worker.client.set("monitors", monitor.id, {**monitor.to_dict(), fs.OWNER: f"uid-{i}"})
    held = worker.load_monitors_for_checking()
    assert len(held) == 33 and worker.active_unchanged(held)

    def changed(monitor_id, **fields):
        before = worker.client.get("monitors", monitor_id)
        worker.client.set("monitors", monitor_id, {**before, **fields})
        seen = not worker.active_unchanged(held)
        worker.client.set("monitors", monitor_id, before)
        assert worker.active_unchanged(held)
        return seen

    for monitor_id in ("000000000000", "000000000001", "000000000020"):       # the last is in the second query
        assert changed(monitor_id, monitor_until=(now_ist() + timedelta(days=3)).isoformat())
        assert changed(monitor_id, interval_minutes=2)
        assert changed(monitor_id, first_check_requested_at=(now_ist() + timedelta(seconds=1)).isoformat())
    # One stopped and another started: the number is the same.
    new = allu_dolby(5)
    worker.client.set("monitors", new.id, {**new.to_dict(), fs.OWNER: "uid-new"})
    assert not worker.active_unchanged(held)                                   # one more
    worker.client.set("monitors", held[0].id, {**worker.client.get("monitors", held[0].id), "status": "STOPPED"})
    assert worker.count_monitors(active=True) == len(held) and not worker.active_unchanged(held)


def test_a_monitor_saved_or_stopped_during_the_sweep_keeps_its_state(signed_in_admin, monkeypatch):
    """People create and stop monitors while the daily sweep is between its
    reads and its delete. Only the state of the monitor that is really gone
    may go; monitors and history are never touched."""
    publish(repository_rules())
    store = _worker_store()
    worker = store.client
    record = {**state_mod.MonitorState(check_count=3).to_dict(), fs.OWNER: ADMIN["uid"]}
    running, finished, back = allu_dolby(5), allu_dolby(5), allu_dolby(5)
    for monitor in (running, finished):
        _save(monitor, mirror=False)
    state_mod.stop_monitor(finished.id, mirror=False)
    gone = "0123456789ab"
    for monitor_id in (running.id, finished.id, back.id, gone):
        worker.set("monitor_state", monitor_id, record)
    worker.set("history", "20261225T000000-old", {"monitor_id": gone, "message": "kept", "owner_uid": ADMIN["uid"]})
    history = worker.query("history")

    real, acted = worker.begin_transaction, []

    def begin():
        # The candidates are chosen; now the app saves one of them again and
        # stops the running one, before this transaction looks.
        if not acted:
            acted.append(worker.set("monitors", back.id, {**back.to_dict(), fs.OWNER: ADMIN["uid"]}))
            worker.set("monitors", running.id, {**worker.get("monitors", running.id), "status": "STOPPED"})
        return real()

    monkeypatch.setattr(worker, "begin_transaction", begin)
    assert store.sweep_orphan_states([finished.id, back.id, running.id, gone]) == [gone]
    assert set(worker.query("monitor_state")) == {running.id, finished.id, back.id}
    assert set(worker.query("monitors")) == {running.id, finished.id, back.id}
    assert worker.query("history") == history


def test_a_monitor_saved_after_the_sweep_looked_is_not_undone(signed_in_admin, monkeypatch):
    """Saved between the transaction's read (absent) and its commit: Firestore
    makes one wait for the other, so the monitor is always there afterwards."""
    import threading

    publish(repository_rules())
    store = _worker_store()
    worker = store.client
    back = allu_dolby(5)
    record = {**state_mod.MonitorState(check_count=3).to_dict(), fs.OWNER: ADMIN["uid"]}
    worker.set("monitor_state", back.id, record)
    real, saves, errors = worker.commit_in, [], []

    def save():
        app = fs.FirestoreClient(PROJECT, lambda: "owner", transport=lambda m, u, t, b: _patient(m, u, t, b))
        try:
            app.set("monitors", back.id, {**back.to_dict(), fs.OWNER: ADMIN["uid"]})
        except Exception as exc:  # noqa: BLE001 - asserted below
            errors.append(exc)

    def commit(tx, writes):
        if not saves:
            saves.append(threading.Thread(target=save))
            saves[0].start()
            time.sleep(0.5)
        return real(tx, writes)

    monkeypatch.setattr(worker, "commit_in", commit)
    swept = store.sweep_orphan_states([back.id])
    saves[0].join(60)
    assert errors == [] and worker.get("monitors", back.id)["status"] == "ACTIVE"
    # Either the save came first (state kept) or the sweep did (state of the
    # monitor that did not exist then removed); a running monitor with no
    # record is a new one, checked at once.
    assert (worker.get("monitor_state", back.id) is None) is (swept == [back.id])


def _patient(method, url, token, body):
    reply = requests.request(method, f"http://{FIRESTORE}/v1{url.removeprefix(fs.BASE)}", json=body, timeout=50,
                             headers={"Authorization": f"Bearer {token}"}, allow_redirects=False)
    return reply.status_code, reply.json()


# ── admission (``monitor.admission``) with the account's own token ─────────
def _gate(running, new):
    from monitor import admission, capacity

    at = now_ist()
    seen = admission.assess(running, new, at, lambda these: capacity.estimate(these, at, catalogue_parts=110))
    return lambda stored: admission.admit(stored, new, seen, seen.key, at)


def test_a_monitor_is_saved_changed_and_started_again_only_as_it_was_decided(signed_in_admin):
    from monitor import admission

    publish(repository_rules())
    first, second = allu_dolby(5), allu_dolby(10)
    gates = [_gate([], m) for m in (first, second)]                       # two tabs: neither knows of the other
    state_mod.save_admitted(first, gates[0], mirror=False)
    with pytest.raises(admission.Changed):
        state_mod.save_admitted(second, gates[1], mirror=False)
    assert stored(second.id) is None and stored(first.id)["interval_minutes"] == 5
    before = stored(first.id)
    assert state_mod.change_interval(first.id, 30, seen=5, admit=lambda _s: None, mirror=False) == "changed"
    assert stored(first.id) == {**before, "interval_minutes": 30}         # that field and no other
    assert state_mod.change_interval("0123456789ab", 30, seen=5, admit=lambda _s: None, mirror=False) == "missing"


def test_what_another_process_saved_in_between_takes_ours_back(signed_in_admin, monkeypatch):
    """The race that no lock of ours covers, against Firestore itself."""
    from monitor import admission

    publish(repository_rules())
    ours, theirs = allu_dolby(5), allu_dolby(10)
    real = state_mod.upsert_monitor

    def meanwhile(monitor, **kw):
        fs.FirestoreClient(PROJECT, lambda: "owner", transport=transport).set("monitors", theirs.id, theirs.to_dict())
        return real(monitor, **kw)
    monkeypatch.setattr(state_mod, "upsert_monitor", meanwhile)
    with pytest.raises(admission.Changed):
        state_mod.save_admitted(ours, _gate([], ours), mirror=False)
    assert stored(ours.id) is None and stored(theirs.id) is not None


def test_the_store_starts_nothing_undecided_and_writes_no_more_than_it_says(signed_in_admin):
    """Phase 9, with the account's own token and Firestore's own answers."""
    publish(repository_rules())
    monitor = allu_dolby(5)
    with pytest.raises(state_mod.policy.MonitorNotAllowed):
        state_mod.upsert_monitor(monitor, mirror=False)
    assert stored(monitor.id) is None
    _save(monitor)
    before = stored(monitor.id)
    state_mod.record_first_check_problem(monitor.id, "no worker", mirror=False)
    after = stored(monitor.id)
    assert after["problem"]["kind"] == "FIRST_CHECK_NOT_STARTED"
    assert {k: v for k, v in after.items() if k not in ("problem", "first_check_requested_at")} == {
        k: v for k, v in before.items() if k not in ("problem", "first_check_requested_at")}
    state_mod.stop_monitor(monitor.id, mirror=False)
    with pytest.raises(state_mod.policy.MonitorNotAllowed):
        state_mod.extend_monitor_by(monitor.id, 1, mirror=False)
    assert stored(monitor.id)["status"] == "STOPPED"
    # Gone and not ours are one answer to an account: 403. It is said as "missing", not as a failure.
    assert state_mod.extend_monitor_by("0123456789ab", 1, mirror=False).outcome == "missing"
    state_mod.record_first_check_problem("0123456789ab", "no worker", mirror=False)
    assert stored("0123456789ab") is None
