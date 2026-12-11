"""Expiry and stop write only the lifecycle fields, on the stored version.

Before: both rewrote the whole monitor document from the caller's copy. With
the 1–5-day extension available before expiry, a worker tick that read a
monitor just before the owner extended it would then expire it from that
stale copy — putting back the old end time with status EXPIRED and ending
the watch. The same whole-document write could drop a sibling event the
worker had just stored. These tests drive the versioned Firestore fake
(update masks, ``updateTime`` preconditions, a write landing in between).
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from config.timezone import IST, parse_iso
from monitor import state as state_mod
from monitor.state import expire_due_monitors, extend_monitor_by, load_monitors, stop_monitor
from tests.test_expedited_dolby_discovery import firestore, watch  # noqa: F401 - the fixture

AT = datetime(2026, 12, 12, 0, 7, tzinfo=IST)


def stored(firestore, monitor_id):  # noqa: F811
    return dict(firestore.docs[("monitors", monitor_id)])


def writes_since(firestore, mark):  # noqa: F811
    return [w for c, b in firestore.calls[mark:] if c.startswith("POST") and b and "writes" in b
            for w in b["writes"]]


def seeded(firestore, until):  # noqa: F811
    monitor = watch(AT)
    monitor.monitor_until = until
    firestore.store.save_monitors([monitor], mirror=False)
    return monitor


# ── The race the 1–5-day extension made reachable ────────────────────────
def test_a_stale_tick_never_expires_a_monitor_extended_since_it_read_it(firestore):  # noqa: F811
    """The worker's tick read the monitor at 00:06:59 (end 00:07); the owner
    extends by 2 days at 00:07:00; the tick then runs its expiry with that
    copy. The extension must stand and the watch keep running."""
    monitor = seeded(firestore, AT)
    tick_copy = load_monitors()                                            # read before the extension
    assert extend_monitor_by(monitor.id, 2, seen_until=AT, at=AT - timedelta(seconds=1)).outcome == "extended"
    monitors, newly_expired = expire_due_monitors(tick_copy, at=AT + timedelta(seconds=5))
    assert newly_expired == []
    after = stored(firestore, monitor.id)
    assert after["status"] == "ACTIVE"
    assert parse_iso(after["monitor_until"]) == AT + timedelta(days=2)
    [current] = monitors
    assert current.is_running(AT + timedelta(seconds=5))                   # the tick's list follows the store


def test_an_extension_landing_between_the_expiry_read_and_write_wins(firestore):  # noqa: F811
    monitor = seeded(firestore, AT - timedelta(minutes=1))

    def extend_meanwhile():
        doc = stored(firestore, monitor.id)
        doc["monitor_until"] = (AT + timedelta(days=1)).isoformat()
        firestore.write_raw("monitors", monitor.id, doc)
    firestore.before_conditional = extend_meanwhile
    _, newly_expired = expire_due_monitors(load_monitors(), at=AT)
    assert newly_expired == []
    assert stored(firestore, monitor.id)["status"] == "ACTIVE"


# ── A real expiry: lifecycle fields only ─────────────────────────────────
def test_an_expiry_writes_only_status_and_stop_fields_on_the_version_read(firestore):  # noqa: F811
    monitor = seeded(firestore, AT - timedelta(minutes=1))
    before = stored(firestore, monitor.id)
    mark = len(firestore.calls)
    _, newly_expired = expire_due_monitors(load_monitors(), at=AT)
    assert [m.id for m in newly_expired] == [monitor.id]
    monitor_writes = [w for w in writes_since(firestore, mark) if "/monitors/" in w.get("update", {}).get("name", "")]
    assert len(monitor_writes) == 1
    assert monitor_writes[0]["updateMask"]["fieldPaths"] == list(state_mod._FirestoreStore.FINISH_FIELDS)
    assert "updateTime" in monitor_writes[0]["currentDocument"]
    after = stored(firestore, monitor.id)
    assert after["status"] == "EXPIRED"
    assert {k: v for k, v in after.items() if k not in state_mod._FirestoreStore.FINISH_FIELDS} == \
        {k: v for k, v in before.items() if k not in state_mod._FirestoreStore.FINISH_FIELDS}


def test_a_sibling_event_stored_by_the_worker_meanwhile_survives_the_expiry(firestore):  # noqa: F811
    monitor = seeded(firestore, AT - timedelta(minutes=1))
    tick_copy = load_monitors()
    doc = stored(firestore, monitor.id)
    doc["movie"] = {**doc["movie"], "variants": [["ET00999999", "Dolby Cinema"]]}
    firestore.write_raw("monitors", monitor.id, doc)
    expire_due_monitors(tick_copy, at=AT)
    after = stored(firestore, monitor.id)
    assert after["status"] == "EXPIRED" and after["movie"]["variants"] == [["ET00999999", "Dolby Cinema"]]


def test_an_expiry_that_cannot_be_saved_is_reported_and_retried_later_not_raised(firestore, capsys):  # noqa: F811
    monitor = seeded(firestore, AT - timedelta(minutes=1))
    firestore.fail_conditional = 503
    monitors, newly_expired = expire_due_monitors(load_monitors(), at=AT)
    assert newly_expired == []
    assert "expiry could not be saved" in capsys.readouterr().out
    assert not monitors[0].is_running(AT)                                 # past its end: not checked anyway
    firestore.fail_conditional = 0
    _, newly_expired = expire_due_monitors(load_monitors(), at=AT + timedelta(seconds=30))
    assert [m.id for m in newly_expired] == [monitor.id]


def test_a_monitor_deleted_meanwhile_is_not_recreated_by_its_expiry(firestore):  # noqa: F811
    monitor = seeded(firestore, AT - timedelta(minutes=1))
    tick_copy = load_monitors()
    firestore.write_raw("monitors", monitor.id, None)
    monitors, newly_expired = expire_due_monitors(tick_copy, at=AT)
    assert newly_expired == [] and monitors == []
    assert ("monitors", monitor.id) not in firestore.docs


def test_expiry_is_recorded_in_history_once(firestore, monkeypatch):  # noqa: F811
    seen = []
    monkeypatch.setattr(state_mod, "record_history", lambda m, kind, *a, **k: seen.append((m.id, kind)))
    monitor = seeded(firestore, AT - timedelta(minutes=1))
    expire_due_monitors(load_monitors(), at=AT)
    expire_due_monitors(load_monitors(), at=AT + timedelta(minutes=1))
    assert seen == [(monitor.id, "EXPIRED")]


# ── Stop ─────────────────────────────────────────────────────────────────
def test_a_stop_writes_only_the_lifecycle_fields_and_keeps_a_sibling_stored_meanwhile(firestore):  # noqa: F811
    monitor = seeded(firestore, AT + timedelta(days=1))
    load_monitors()                                                       # the page's read
    doc = stored(firestore, monitor.id)
    doc["movie"] = {**doc["movie"], "variants": [["ET00999999", "Dolby Cinema"]]}
    firestore.write_raw("monitors", monitor.id, doc)
    mark = len(firestore.calls)
    stopped = stop_monitor(monitor.id, at=AT)
    assert stopped is not None and stopped.status.value == "STOPPED"
    after = stored(firestore, monitor.id)
    assert after["status"] == "STOPPED" and after["movie"]["variants"] == [["ET00999999", "Dolby Cinema"]]
    monitor_writes = [w for w in writes_since(firestore, mark) if "/monitors/" in w.get("update", {}).get("name", "")]
    assert monitor_writes[0]["updateMask"]["fieldPaths"] == list(state_mod._FirestoreStore.FINISH_FIELDS)


def test_stopping_an_unknown_monitor_is_a_harmless_no_op(firestore):  # noqa: F811
    seeded(firestore, AT + timedelta(days=1))
    assert stop_monitor("not-a-monitor", at=AT) is None


def test_stopping_twice_records_one_stop(firestore, monkeypatch):  # noqa: F811
    seen = []
    monkeypatch.setattr(state_mod, "record_history", lambda m, kind, *a, **k: seen.append(kind))
    monitor = seeded(firestore, AT + timedelta(days=1))
    stop_monitor(monitor.id, at=AT)
    stop_monitor(monitor.id, at=AT + timedelta(seconds=1))
    assert seen == ["STOPPED"]


@pytest.mark.parametrize("extended_by", [1, 5])
def test_an_extension_after_a_stale_expiry_attempt_still_restarts_cleanly(firestore, extended_by):  # noqa: F811
    """The real expiry happens first; the owner then extends: the monitor is
    restarted from now, exactly as the extension promises."""
    monitor = seeded(firestore, AT - timedelta(minutes=1))
    expire_due_monitors(load_monitors(), at=AT)
    result = extend_monitor_by(monitor.id, extended_by, seen_until=AT - timedelta(minutes=1), at=AT)
    assert result.outcome == "restarted"
    assert stored(firestore, monitor.id)["status"] == "ACTIVE"
    assert parse_iso(stored(firestore, monitor.id)["monitor_until"]) == AT + timedelta(days=extended_by)
