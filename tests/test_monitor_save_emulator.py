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


def repository_rules() -> str:
    rules = (ROOT / "firestore.rules").read_text(encoding="utf-8")
    assert rules.count(CURRENT) == 1
    return rules


def test_with_the_repository_rules_a_two_minute_monitor_is_saved(signed_in_admin):
    publish(repository_rules())
    monitor = allu_dolby(2)
    state_mod.upsert_monitor(monitor, mirror=False)
    doc = stored(monitor.id)
    assert doc and doc["interval_minutes"] == 2 and doc["status"] == "ACTIVE"
    assert doc["date_codes"] == ["20261217"] and doc["targets"][0]["venue_code"] == "ALUC"


def test_with_the_rules_production_still_had_two_minutes_is_refused_and_nothing_is_written(signed_in_admin):
    publish(repository_rules().replace(CURRENT, PUBLISHED_BEFORE))
    monitor = allu_dolby(2)
    with pytest.raises(fs.FirestoreError) as refused:
        state_mod.upsert_monitor(monitor, mirror=False)
    assert refused.value.status == 403 and refused.value.reason == "PERMISSION_DENIED"   # the production log's
    assert stored(monitor.id) is None                                                    # nothing partly written
    five = allu_dolby(5)                                                                 # and creation still works
    state_mod.upsert_monitor(five, mirror=False)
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
        state_mod.upsert_monitor(monitor, mirror=False)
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
    state_mod.upsert_monitor(finished, mirror=False)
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
