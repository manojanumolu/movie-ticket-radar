"""Extending a monitor by 1–5 days, before or after it ends.

Store level: the versioned Firestore fake (update masks, ``updateTime``
preconditions, a hook for a write that lands in between) — the same fake the
discovery's field-masked writes are proven against. UI level: the app run
with Streamlit's AppTest on the JSON store, with the worker dispatch replaced
by a recorder. No network, no dispatch, no email.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from config.timezone import IST, now_ist, parse_iso
from monitor import state as state_mod
from monitor.models import MonitorStatus
from monitor.state import (EXTENSION_DAYS, MonitorState, extend_monitor_by, get_monitor, load_state,
                           save_state, upsert_monitor)
from tests.test_expedited_dolby_discovery import firestore, watch  # noqa: F401 - the fixture

AT = datetime(2026, 12, 11, 10, 0, tzinfo=IST)


def stored(firestore, monitor_id):  # noqa: F811
    return dict(firestore.docs[("monitors", monitor_id)])


def last_commit(firestore):  # noqa: F811
    return [body for call, body in firestore.calls if call.startswith("POST") and body and "writes" in body][-1]


def seeded(firestore, *, until=None, status=None):  # noqa: F811
    monitor = watch(AT)
    if until is not None:
        monitor.monitor_until = until
    if status is MonitorStatus.STOPPED:
        monitor.stop(AT - timedelta(hours=1))
    firestore.store.save_monitors([monitor], mirror=False)
    return monitor


# ── Each duration, before expiry: only the end time moves ────────────────
@pytest.mark.parametrize("days", EXTENSION_DAYS)
def test_an_active_monitor_is_extended_by_each_duration_and_nothing_else_changes(firestore, days):  # noqa: F811
    monitor = seeded(firestore)
    before = stored(firestore, monitor.id)
    result = extend_monitor_by(monitor.id, days, seen_until=monitor.monitor_until, at=AT)
    assert result.outcome == "extended" and result.was_running
    after = stored(firestore, monitor.id)
    assert parse_iso(after["monitor_until"]) == monitor.monitor_until + timedelta(days=days)
    assert {k: v for k, v in after.items() if k != "monitor_until"} == \
        {k: v for k, v in before.items() if k != "monitor_until"}           # status, targets, dates, email…
    write = last_commit(firestore)["writes"][0]
    assert write["updateMask"]["fieldPaths"] == ["monitor_until"]            # an update mask, not a whole doc
    assert "updateTime" in write["currentDocument"]                         # conditioned on the version read


def test_the_new_end_is_counted_from_the_current_end_not_from_now(firestore):  # noqa: F811
    monitor = seeded(firestore, until=AT + timedelta(days=20))
    result = extend_monitor_by(monitor.id, 2, seen_until=monitor.monitor_until, at=AT)
    assert result.until == AT + timedelta(days=22)


def test_a_later_end_is_never_shortened(firestore):  # noqa: F811
    monitor = seeded(firestore, until=AT + timedelta(days=9))
    result = extend_monitor_by(monitor.id, 1, seen_until=AT + timedelta(days=2), at=AT)   # a stale page
    assert result.outcome == "changed"
    assert parse_iso(stored(firestore, monitor.id)["monitor_until"]) == AT + timedelta(days=9)


# ── After expiry, or stopped: made active again from now ─────────────────
@pytest.mark.parametrize("days", EXTENSION_DAYS)
def test_an_expired_monitor_restarts_from_now(firestore, days):  # noqa: F811
    monitor = seeded(firestore, until=AT - timedelta(minutes=10))
    result = extend_monitor_by(monitor.id, days, seen_until=monitor.monitor_until, at=AT)
    assert result.outcome == "restarted" and not result.was_running
    after = stored(firestore, monitor.id)
    assert parse_iso(after["monitor_until"]) == AT + timedelta(days=days)
    assert after["status"] == "ACTIVE"
    assert last_commit(firestore)["writes"][0]["updateMask"]["fieldPaths"] == list(state_mod.EXTEND_RESTART_FIELDS)


def test_a_stopped_monitor_restarts_and_its_stop_is_cleared(firestore):  # noqa: F811
    monitor = seeded(firestore, status=MonitorStatus.STOPPED)
    result = extend_monitor_by(monitor.id, 3, seen_until=monitor.monitor_until, at=AT)
    after = stored(firestore, monitor.id)
    assert result.outcome == "restarted"
    assert after["status"] == "ACTIVE" and after.get("stopped_at") is None and after["stopped_reason"] == ""
    assert parse_iso(after["monitor_until"]) == monitor.monitor_until + timedelta(days=3)


# ── Double clicks, two tabs, a write in between ──────────────────────────
def test_a_repeated_confirmation_extends_once(firestore):  # noqa: F811
    monitor = seeded(firestore)
    seen = monitor.monitor_until
    first = extend_monitor_by(monitor.id, 1, seen_until=seen, at=AT)
    second = extend_monitor_by(monitor.id, 1, seen_until=seen, at=AT + timedelta(seconds=1))
    assert (first.outcome, second.outcome) == ("extended", "changed")
    assert parse_iso(stored(firestore, monitor.id)["monitor_until"]) == seen + timedelta(days=1)


def test_another_extension_landing_mid_write_is_not_doubled(firestore):  # noqa: F811
    """Tab B extends between tab A's read and write: A's conditional write
    is refused, A reads again, sees an end it did not confirm, writes nothing."""
    monitor = seeded(firestore)
    seen = monitor.monitor_until

    def tab_b():
        doc = stored(firestore, monitor.id)
        doc["monitor_until"] = (seen + timedelta(days=4)).isoformat()
        firestore.write_raw("monitors", monitor.id, doc)
    firestore.before_conditional = tab_b
    result = extend_monitor_by(monitor.id, 1, seen_until=seen, at=AT)
    assert result.outcome == "changed"
    assert parse_iso(stored(firestore, monitor.id)["monitor_until"]) == seen + timedelta(days=4)


def test_a_worker_write_mid_extension_is_kept_and_the_extension_still_lands(firestore):  # noqa: F811
    """The worker stores a discovered sibling event in between: the
    extension is re-decided on the fresh record and keeps the worker's write."""
    monitor = seeded(firestore)
    seen = monitor.monitor_until

    def worker():
        doc = stored(firestore, monitor.id)
        doc["movie"] = {**doc["movie"], "variants": [["ET00999999", "Dolby Cinema"]]}
        firestore.write_raw("monitors", monitor.id, doc)
    firestore.before_conditional = worker
    result = extend_monitor_by(monitor.id, 2, seen_until=seen, at=AT)
    after = stored(firestore, monitor.id)
    assert result.outcome == "extended"
    assert parse_iso(after["monitor_until"]) == seen + timedelta(days=2)
    assert after["movie"]["variants"] == [["ET00999999", "Dolby Cinema"]]


def test_a_monitor_deleted_meanwhile_is_not_recreated(firestore):  # noqa: F811
    monitor = seeded(firestore)
    firestore.write_raw("monitors", monitor.id, None)
    assert extend_monitor_by(monitor.id, 1, seen_until=monitor.monitor_until, at=AT).outcome == "missing"
    assert ("monitors", monitor.id) not in firestore.docs


# ── The active worker and its scan state are not touched ─────────────────
def test_extending_an_active_monitor_leaves_its_check_state_and_dispatches_nothing(firestore, monkeypatch):  # noqa: F811
    from config import store

    dispatched = []
    monkeypatch.setattr(store, "dispatch_workflow", lambda *a, **k: dispatched.append(a) or (True, ""))
    monitor = seeded(firestore)
    save_state({monitor.id: MonitorState(last_check_at=AT - timedelta(minutes=3), check_count=3889,
                                         success_count=3881, consecutive_errors=0)}, mirror=False)
    state_before = dict(firestore.docs[("monitor_state", monitor.id)])
    calls_before = len(firestore.calls)
    extend_monitor_by(monitor.id, 5, seen_until=monitor.monitor_until, at=AT)
    assert firestore.docs[("monitor_state", monitor.id)] == state_before
    new_writes = [b for c, b in firestore.calls[calls_before:] if c.startswith("POST") and b and "writes" in b]
    assert len(new_writes) == 1 and all("monitor_state" not in w.get("update", {}).get("name", "")
                                        for w in new_writes[0]["writes"])
    assert dispatched == []
    assert load_state()[monitor.id].check_count == 3889


# ── Time and arguments ───────────────────────────────────────────────────
def test_a_utc_clock_gives_the_same_instant_stored_in_ist(firestore):  # noqa: F811
    monitor = seeded(firestore, until=AT - timedelta(hours=1))
    utc_now = AT.astimezone(timezone.utc)
    result = extend_monitor_by(monitor.id, 1, seen_until=monitor.monitor_until, at=utc_now)
    raw = stored(firestore, monitor.id)["monitor_until"]
    assert parse_iso(raw) == AT + timedelta(days=1) == result.until
    assert raw.endswith("+05:30")


@pytest.mark.parametrize("days", [0, 6, 24, -1])
def test_only_one_to_five_days(firestore, days):  # noqa: F811
    monitor = seeded(firestore)
    with pytest.raises(ValueError):
        extend_monitor_by(monitor.id, days, seen_until=monitor.monitor_until, at=AT)


# ── The JSON store behaves the same ──────────────────────────────────────
def test_the_json_store_writes_only_the_end_time_and_extends_once(make_monitor):
    monitor = make_monitor(until=now_ist() + timedelta(days=2))
    upsert_monitor(monitor, mirror=False)
    before = get_monitor(monitor.id).to_dict()
    seen = get_monitor(monitor.id).monitor_until
    assert extend_monitor_by(monitor.id, 3, seen_until=seen, mirror=False).outcome == "extended"
    assert extend_monitor_by(monitor.id, 3, seen_until=seen, mirror=False).outcome == "changed"
    after = get_monitor(monitor.id).to_dict()
    assert parse_iso(after["monitor_until"]) == seen + timedelta(days=3)
    assert {k: v for k, v in after.items() if k != "monitor_until"} == \
        {k: v for k, v in before.items() if k != "monitor_until"}


# ── The app: choose, see the exact new end, confirm ──────────────────────
@pytest.fixture
def checks(monkeypatch):
    from monitor import dispatch

    started = []
    monkeypatch.setattr(dispatch, "check_now", lambda monitor_id="", **k: started.append(monitor_id) or (True, ""))
    return started


def _app_with(monitor):
    from tests.test_app import run

    upsert_monitor(monitor, mirror=False)
    run()
    return run("My Monitors")


def _shown(app) -> str:
    from tests.test_app import text

    return text(app)


def test_extend_opens_choices_and_changes_nothing_until_confirmed(make_monitor, checks):
    from config.timezone import fmt_datetime

    until = (now_ist() + timedelta(days=2)).replace(second=0, microsecond=0)
    monitor = make_monitor(until=until)
    app = _app_with(monitor)
    app.button(key=f"m_ext_{monitor.id}").click().run()
    assert get_monitor(monitor.id).monitor_until == until                  # opening is not extending
    body = _shown(app)
    assert "Active — checking now" in body
    assert f"Current end time:** {fmt_datetime(until)} IST" in body or fmt_datetime(until) in body
    assert f"New end time:** {fmt_datetime(until + timedelta(days=1))} IST" in body
    assert "no restart" in body
    assert [r.options for r in app.radio if r.key == f"m_extdays_{monitor.id}"] == [["1 day", "2 days", "3 days",
                                                                                     "4 days", "5 days"]]


def test_choosing_three_days_shows_and_saves_exactly_that_end_without_a_restart(make_monitor, checks):
    from config.timezone import fmt_datetime

    until = (now_ist() + timedelta(days=2)).replace(second=0, microsecond=0)
    monitor = make_monitor(until=until)
    app = _app_with(monitor)
    app.button(key=f"m_ext_{monitor.id}").click().run()
    app.radio(key=f"m_extdays_{monitor.id}").set_value(3).run()
    assert f"New end time:** {fmt_datetime(until + timedelta(days=3))} IST" in _shown(app)
    app.button(key=f"m_extok_{monitor.id}").click().run()
    saved = get_monitor(monitor.id)
    assert saved.monitor_until == until + timedelta(days=3) and saved.status is MonitorStatus.ACTIVE
    assert checks == []                                                   # no worker started for a running one
    assert not app.exception


def test_cancel_changes_nothing(make_monitor, checks):
    until = (now_ist() + timedelta(days=2)).replace(second=0, microsecond=0)
    monitor = make_monitor(until=until)
    app = _app_with(monitor)
    app.button(key=f"m_ext_{monitor.id}").click().run()
    app.button(key=f"m_extno_{monitor.id}").click().run()
    assert get_monitor(monitor.id).monitor_until == until and checks == []
    assert not [b for b in app.button if b.key == f"m_extok_{monitor.id}"]


def test_an_expired_monitor_is_restarted_with_a_check(make_monitor, checks):
    monitor = make_monitor(until=now_ist() - timedelta(minutes=5))
    app = _app_with(monitor)
    app.button(key=f"m_ext_{monitor.id}").click().run()
    assert "Finished" in _shown(app) and "starts again" in _shown(app)
    app.radio(key=f"m_extdays_{monitor.id}").set_value(2).run()
    app.button(key=f"m_extok_{monitor.id}").click().run()
    saved = get_monitor(monitor.id)
    assert saved.status is MonitorStatus.ACTIVE
    assert timedelta(days=2) - timedelta(minutes=2) < saved.monitor_until - now_ist() <= timedelta(days=2)
    assert checks == [monitor.id]                                         # one check, as before


def test_a_second_tab_confirming_the_same_extension_changes_nothing(make_monitor, checks):
    from tests.test_app import run

    until = (now_ist() + timedelta(days=2)).replace(second=0, microsecond=0)
    monitor = make_monitor(until=until)
    upsert_monitor(monitor, mirror=False)
    run()
    tab_a, tab_b = run("My Monitors"), run("My Monitors")
    for tab in (tab_a, tab_b):
        tab.button(key=f"m_ext_{monitor.id}").click().run()
    tab_a.button(key=f"m_extok_{monitor.id}").click().run()
    tab_b.button(key=f"m_extok_{monitor.id}").click().run()
    assert get_monitor(monitor.id).monitor_until == until + timedelta(days=1)
    assert any("Not extended" in w.value for w in tab_b.warning) or "Not extended" in _shown(tab_b)


def test_the_30_day_limit_is_shown_and_cannot_be_confirmed(make_monitor, checks):
    until = (now_ist() + timedelta(days=28)).replace(second=0, microsecond=0)
    monitor = make_monitor(until=until)
    app = _app_with(monitor)
    app.button(key=f"m_ext_{monitor.id}").click().run()
    app.radio(key=f"m_extdays_{monitor.id}").set_value(5).run()
    assert any("at most 30 days" in w.value for w in app.warning)
    assert app.button(key=f"m_extok_{monitor.id}").disabled


# ── Regression: the confirmation path never touches the old 24-hour call ─
@pytest.fixture
def spies(monkeypatch, checks):
    """The old ``extend_monitor`` fails the test if called; the new one is
    counted; every flash shown is recorded."""
    from ui import components

    def old(*args, **kwargs):
        raise AssertionError(f"the old 24-hour extend_monitor was called: {args} {kwargs}")

    calls, flashes = [], []
    real = state_mod.extend_monitor_by

    def counted(monitor_id, days, **kwargs):
        calls.append((monitor_id, days))
        return real(monitor_id, days, **kwargs)

    monkeypatch.setattr(state_mod, "extend_monitor", old)
    monkeypatch.setattr(state_mod, "extend_monitor_by", counted)
    real_flash = components.flash
    monkeypatch.setattr(components, "flash", lambda kind, message: flashes.append((kind, message))
                        or real_flash(kind, message))
    return SimpleNamespace(calls=calls, flashes=flashes, checks=checks)


@pytest.mark.parametrize("days", [1, 5])
def test_confirming_an_active_extension_never_calls_the_old_24_hour_extension(make_monitor, spies, days):
    """The defect a review feared: the old ``extend_monitor(id, 24)`` running
    before the new one. Confirming calls the new function exactly once, with
    the chosen duration, starts no check, and says so once."""
    from config.timezone import fmt_datetime

    until = (now_ist() + timedelta(days=2)).replace(second=0, microsecond=0)
    monitor = make_monitor(until=until)
    app = _app_with(monitor)
    app.button(key=f"m_ext_{monitor.id}").click().run()
    app.radio(key=f"m_extdays_{monitor.id}").set_value(days).run()
    preview = f"New end time:** {fmt_datetime(until + timedelta(days=days))} IST"
    assert preview in _shown(app)
    app.button(key=f"m_extok_{monitor.id}").click().run()
    assert not app.exception
    assert spies.calls == [(monitor.id, days)]                            # once, the chosen days
    assert spies.checks == []                                             # no check, no worker
    saved = get_monitor(monitor.id)
    assert saved.monitor_until == until + timedelta(days=days)            # preview == persisted
    assert saved.status is MonitorStatus.ACTIVE
    successes = [m for k, m in spies.flashes if k == "success"]
    assert len(successes) == 1 and "kept running" in successes[0]
    assert f"Extended by {days} day" in successes[0]


def test_confirming_an_expired_extension_restarts_once_with_the_chosen_duration(make_monitor, spies):
    monitor = make_monitor(until=now_ist() - timedelta(minutes=5))
    app = _app_with(monitor)
    app.button(key=f"m_ext_{monitor.id}").click().run()
    app.radio(key=f"m_extdays_{monitor.id}").set_value(5).run()
    app.button(key=f"m_extok_{monitor.id}").click().run()
    assert not app.exception
    assert spies.calls == [(monitor.id, 5)]
    assert spies.checks == [monitor.id]                                   # exactly one check
    saved = get_monitor(monitor.id)
    assert saved.status is MonitorStatus.ACTIVE
    assert timedelta(days=5) - timedelta(minutes=2) < saved.monitor_until - now_ist() <= timedelta(days=5)
    successes = [m for k, m in spies.flashes if k == "success"]
    assert len(successes) == 1 and "worker check was requested" in successes[0]


def test_a_stale_confirmation_writes_nothing_and_starts_nothing(make_monitor, spies):
    from tests.test_app import run

    until = (now_ist() + timedelta(days=2)).replace(second=0, microsecond=0)
    monitor = make_monitor(until=until)
    upsert_monitor(monitor, mirror=False)
    run()
    tab_a, tab_b = run("My Monitors"), run("My Monitors")
    for tab in (tab_a, tab_b):
        tab.button(key=f"m_ext_{monitor.id}").click().run()
    tab_a.button(key=f"m_extok_{monitor.id}").click().run()
    tab_b.button(key=f"m_extok_{monitor.id}").click().run()
    assert get_monitor(monitor.id).monitor_until == until + timedelta(days=1)
    assert spies.checks == []
    assert [k for k, _ in spies.flashes] == ["success"]                   # tab B: a warning, not a 2nd success


@pytest.mark.parametrize("days", [1, 5])
def test_an_active_extension_is_exactly_one_conditional_expiry_update(firestore, days):  # noqa: F811
    monitor = seeded(firestore)
    calls_before = len(firestore.calls)
    extend_monitor_by(monitor.id, days, seen_until=monitor.monitor_until, at=AT)
    writes = [w for c, b in firestore.calls[calls_before:] if c.startswith("POST") and b and "writes" in b
              for w in b["writes"]]
    assert len(writes) == 1
    assert writes[0]["updateMask"]["fieldPaths"] == ["monitor_until"]
    assert "updateTime" in writes[0]["currentDocument"]


def test_the_old_24_hour_extension_still_serves_its_existing_callers(make_monitor):
    """Kept unchanged for the store's existing callers (limits, rules, isolation)."""
    monitor = make_monitor(until=now_ist() - timedelta(minutes=5))
    upsert_monitor(monitor, mirror=False)
    extended = state_mod.extend_monitor(monitor.id, 24, mirror=False)
    assert extended.status is MonitorStatus.ACTIVE
    assert timedelta(hours=23, minutes=58) < get_monitor(monitor.id).monitor_until - now_ist() <= timedelta(hours=24)


def test_worker_expiry_cannot_overwrite_an_extension(firestore):
    monitor = seeded(firestore, until=AT - timedelta(seconds=1))
    key = ("monitors", monitor.id)
    until = AT + timedelta(days=3)

    def concurrent_extension():
        live = stored(firestore, monitor.id)
        live["monitor_until"] = until.isoformat()
        firestore.write_raw(*key, live)

    firestore.before_conditional = concurrent_extension
    current, expired = state_mod.expire_due_monitors([monitor], at=AT)
    assert expired == [] and current[0].monitor_until == until
    assert stored(firestore, monitor.id)["status"] == "ACTIVE"
    assert not any(k[0] == "history" for k in firestore.docs)


def test_worker_expiry_cannot_recreate_a_deleted_monitor(firestore):
    monitor = seeded(firestore, until=AT - timedelta(seconds=1))
    key = ("monitors", monitor.id)
    firestore.before_conditional = lambda: firestore.write_raw(*key, None)
    assert state_mod.expire_due_monitors([monitor], at=AT) == ([], [])
    assert key not in firestore.docs


def test_expiry_records_history_only_after_conditional_update(firestore):
    monitor = seeded(firestore, until=AT - timedelta(seconds=1))
    current, expired = state_mod.expire_due_monitors([monitor], at=AT)
    assert current == expired and expired[0].status is MonitorStatus.EXPIRED
    transition = [w for call, body in firestore.calls if isinstance(body, dict)
                  for w in body.get("writes", []) if "updateMask" in w]
    assert len(transition) == 1
    assert set(transition[0]["updateMask"]["fieldPaths"]) == {"status", "stopped_at", "stopped_reason"}
    assert "updateTime" in transition[0]["currentDocument"]
    assert state_mod.expire_due_monitors([monitor], at=AT)[1] == []


def test_active_preview_must_be_reconfirmed_if_the_monitor_expires(firestore):
    from monitor.policy import MonitorNotAllowed

    monitor = seeded(firestore, until=AT + timedelta(seconds=10))
    with pytest.raises(MonitorNotAllowed, match="status changed"):
        extend_monitor_by(monitor.id, 1, seen_until=monitor.monitor_until, seen_running=True,
                          at=AT + timedelta(seconds=11))
    assert parse_iso(stored(firestore, monitor.id)["monitor_until"]) == monitor.monitor_until


def test_finished_extension_reports_dispatch_failure(monkeypatch, capsys):
    from types import SimpleNamespace
    from app import do_extend_monitor
    import app

    monkeypatch.setattr(app, "extend_monitor_by", lambda *a, **k: SimpleNamespace(outcome="restarted", until=AT))
    monkeypatch.setattr(app, "request_check", lambda *_: (False, "GitHub refused the request."))
    monkeypatch.setattr(app, "flash", lambda kind, message: print(kind, message))
    do_extend_monitor("fixture")
    text = capsys.readouterr().out
    assert "warning" in text and "immediate check could not be requested" in text
    assert "GitHub refused the request" in text
