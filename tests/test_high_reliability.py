"""HIGH-2 (retry handler lost update) and HIGH-3 (ticket alert lost when a
worker is interrupted), on the worker's real path: BookMyShow fake →
TICKETS_LIVE → reservation → real smtplib against a scripted Gmail →
versioned Firestore fake (update masks, ``updateTime`` preconditions).

A *crash* is a ``SystemExit`` raised inside SMTP: nothing in the worker
catches it, exactly like a runner being killed — whatever the store holds at
that moment is all the next worker gets. No network, no real email.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from config import firestore as fs
from config.timezone import now_ist, parse_iso
from monitor import checker
from monitor import state as state_mod
from monitor.models import MonitorStatus
from tests.smtp_protocol import SMTPProtocol, install_smtp
from tests.test_expedited_dolby_discovery import (  # noqa: F401 - fixtures (two autouse)
    ALLU_DOLBY, BookMyShow, _allu_with_prior_state, firestore, github_issues, watch, worker_view)

KEY = ALLU_DOLBY.key


def delivery(firestore, monitor_id):  # noqa: F811
    target = firestore.docs[("monitor_state", monitor_id)]["targets"][KEY]
    return target.get("delivery", ""), target.get("notified_availability")


def later(monkeypatch, minutes):
    """Run the next worker this many minutes in the future (its wall clock)."""
    real = now_ist
    monkeypatch.setattr(checker, "now_ist", lambda: real() + timedelta(minutes=minutes))
    state_mod.invalidate_cache()


def crash_on(monkeypatch, transport: SMTPProtocol, command: str):
    """The worker is killed when it sends ``command`` (CONNECT = at connect)."""
    if command == "CONNECT":
        def killed(*_a):
            raise SystemExit("worker killed")
        monkeypatch.setattr("smtplib.SMTP_SSL._get_socket", staticmethod(killed))
        monkeypatch.setattr("smtplib.SMTP._get_socket", staticmethod(killed))
        return
    real = transport.sendall

    def sendall(data):
        if data.split(maxsplit=1)[0].decode("ascii", "replace").upper() == command:
            raise SystemExit("worker killed")
        return real(data)
    transport.sendall = sendall


@pytest.fixture
def tickets(monkeypatch, firestore, at):  # noqa: F811
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu, _ = _allu_with_prior_state(firestore, at)
    return allu


# ══════════════════════════════════════════════════════════════════════════
# HIGH-3: an interrupted alert is recovered, never silently lost or doubled
# ══════════════════════════════════════════════════════════════════════════
def test_crash_before_smtp_connects_is_resent_by_the_next_worker(monkeypatch, firestore, at, tickets):  # noqa: F811
    """The audit's case: the alert is marked, the worker dies before Gmail is
    reached. Before: the mark made every later worker think it was sent."""
    smtp = install_smtp(monkeypatch, "confirmed")
    crash_on(monkeypatch, smtp, "CONNECT")
    with pytest.raises(SystemExit):
        checker.run_once(at=at, mirror=False)
    assert delivery(firestore, tickets.id) == ("sending", "AVAILABLE")   # marked, nothing sent
    smtp = install_smtp(monkeypatch, "confirmed")
    later(monkeypatch, 11)
    checker.run_once(at=at + timedelta(minutes=5), mirror=False)
    assert smtp.accepted == 1 and b"To: watcher@example.com" in smtp.message
    assert delivery(firestore, tickets.id) == ("sent", "AVAILABLE")
    later(monkeypatch, 30)
    checker.run_once(at=at + timedelta(minutes=10), mirror=False)       # and never again
    assert smtp.accepted == 1


def test_crash_after_login_before_hand_over_is_resent(monkeypatch, firestore, at, tickets):  # noqa: F811
    smtp = install_smtp(monkeypatch, "confirmed")
    crash_on(monkeypatch, smtp, "AUTH")
    with pytest.raises(SystemExit):
        checker.run_once(at=at, mirror=False)
    assert delivery(firestore, tickets.id)[0] == "sending"
    smtp = install_smtp(monkeypatch, "confirmed")
    later(monkeypatch, 11)
    checker.run_once(at=at + timedelta(minutes=5), mirror=False)
    assert smtp.accepted == 1


def test_crash_while_handing_over_is_uncertain_never_resent_and_surfaced(
        monkeypatch, firestore, at, tickets, github_issues):  # noqa: F811
    """Killed after 'submitting' was recorded (during MAIL/RCPT/DATA): Gmail
    may have it. Not resent — the GitHub fallback tells the owner instead."""
    smtp = install_smtp(monkeypatch, "confirmed")
    crash_on(monkeypatch, smtp, "DATA")
    with pytest.raises(SystemExit):
        checker.run_once(at=at, mirror=False)
    assert delivery(firestore, tickets.id)[0] == "submitting"
    smtp = install_smtp(monkeypatch, "confirmed")
    later(monkeypatch, 11)
    checker.run_once(at=at + timedelta(minutes=5), mirror=False)
    assert smtp.accepted == 0 and "DATA" not in smtp.commands              # not resent
    assert delivery(firestore, tickets.id) == ("uncertain", "AVAILABLE")
    [issue] = github_issues.posts
    assert "needs your attention (reference " in issue["title"]
    assert not any(name in issue["title"] + issue["body"] for name in (ALLU_DOLBY.venue_name, tickets.movie.title))
    assert "Email status: uncertain" in issue["body"]
    assert "watcher@example.com" not in issue["title"] + issue["body"] and tickets.id not in issue["body"]
    later(monkeypatch, 30)
    checker.run_once(at=at + timedelta(minutes=10), mirror=False)
    assert smtp.accepted == 0 and len(github_issues.posts) == 1           # one issue, still not resent


def test_a_live_attempt_in_another_worker_is_not_doubled(monkeypatch, firestore, at, tickets):  # noqa: F811
    """A second worker within the stale window sees the first one's mark and
    sends nothing; only once that mark is clearly abandoned is it re-armed."""
    smtp = install_smtp(monkeypatch, "confirmed")
    crash_on(monkeypatch, smtp, "CONNECT")
    with pytest.raises(SystemExit):
        checker.run_once(at=at, mirror=False)
    smtp = install_smtp(monkeypatch, "confirmed")
    later(monkeypatch, 2)                                                 # fresh: maybe still in flight
    checker.run_once(at=at + timedelta(minutes=5), mirror=False)
    assert smtp.accepted == 0 and delivery(firestore, tickets.id)[0] == "sending"
    later(monkeypatch, 12)
    checker.run_once(at=at + timedelta(minutes=10), mirror=False)
    assert smtp.accepted == 1


def test_smtp_success_is_confirmed_in_the_store_at_once(monkeypatch, firestore, at, tickets):  # noqa: F811
    smtp = install_smtp(monkeypatch, "confirmed")
    checker.run_once(at=at, mirror=False)
    assert smtp.accepted == 1 and delivery(firestore, tickets.id) == ("sent", "AVAILABLE")


def test_a_confirmed_delivery_is_never_sent_again(monkeypatch, firestore, at, tickets):  # noqa: F811
    smtp = install_smtp(monkeypatch, "confirmed")
    checker.run_once(at=at, mirror=False)
    for minutes in (11, 60, 600):
        later(monkeypatch, minutes)
        checker.run_once(at=at + timedelta(minutes=minutes), mirror=False)
    assert smtp.accepted == 1


def test_a_definite_smtp_failure_is_rearmed_and_retried_once(monkeypatch, firestore, at, tickets):  # noqa: F811
    smtp = install_smtp(monkeypatch, ["auth_reject_close", "confirmed"])
    checker.run_once(at=at, mirror=False)
    assert smtp.accepted == 0
    assert delivery(firestore, tickets.id)[1] != "AVAILABLE"              # owed again
    checker.run_once(at=at + timedelta(minutes=5), mirror=False)
    assert smtp.accepted == 1 and delivery(firestore, tickets.id) == ("sent", "AVAILABLE")


@pytest.mark.parametrize("outcome", ["body_disconnect", "final_reply_lost"])
def test_a_lost_reply_after_hand_over_is_uncertain_and_not_resent(
        monkeypatch, firestore, at, tickets, github_issues, outcome):  # noqa: F811
    smtp = install_smtp(monkeypatch, [outcome, "confirmed"])
    checker.run_once(at=at, mirror=False)
    assert delivery(firestore, tickets.id) == ("uncertain", "AVAILABLE")
    later(monkeypatch, 30)
    checker.run_once(at=at + timedelta(minutes=5), mirror=False)
    assert smtp.commands.count("BODY") == 1                               # never a second hand-over
    assert len(github_issues.posts) == 1


def test_a_store_failure_recording_the_hand_over_stops_the_send(monkeypatch, firestore, at, tickets):  # noqa: F811
    """If 'submitting' cannot be recorded, nothing is handed to Gmail: a
    definite failure, retried on the next check — never an unrecorded send."""
    smtp = install_smtp(monkeypatch, "confirmed")
    real = checker._persist_now
    calls = []

    def persist(state, carry, monitor_id, **kw):
        calls.append(state[monitor_id].targets.get(KEY) and state[monitor_id].target(KEY).delivery)
        if calls[-1] == "submitting":
            return "failed"
        return real(state, carry, monitor_id, **kw)
    monkeypatch.setattr(checker, "_persist_now", persist)
    checker.run_once(at=at, mirror=False)
    assert smtp.accepted == 0 and "MAIL" not in smtp.commands
    monkeypatch.setattr(checker, "_persist_now", real)
    checker.run_once(at=at + timedelta(minutes=5), mirror=False)
    assert smtp.accepted == 1


def test_a_failing_fallback_never_marks_an_uncertain_alert_delivered(monkeypatch, firestore, at, tickets):  # noqa: F811
    from notifications import fallback
    from tests.test_email_fallback import FakeGitHub

    monkeypatch.setattr(fallback, "_announced", set())
    monkeypatch.setattr(fallback, "_published", {})
    monkeypatch.setattr(fallback, "_default_api", lambda: FakeGitHub(fail=True))
    smtp = install_smtp(monkeypatch, "confirmed")
    crash_on(monkeypatch, smtp, "DATA")
    with pytest.raises(SystemExit):
        checker.run_once(at=at, mirror=False)
    install_smtp(monkeypatch, "confirmed")
    later(monkeypatch, 11)
    checker.run_once(at=at + timedelta(minutes=5), mirror=False)
    assert delivery(firestore, tickets.id)[0] == "uncertain"             # not "sent"


def test_an_existing_fallback_issue_is_not_duplicated(monkeypatch, firestore, at, tickets, github_issues):  # noqa: F811
    from notifications import fallback

    monitor = state_mod.get_monitor(tickets.id)
    snapshot = {"kind": "TICKETS_LIVE", "movie_title": "Avengers: Doomsday", "venue_name": "ALLU Cinemas",
                "fmt": "Dolby Cinema"}
    assert fallback.publish_alert_status(monitor, KEY, snapshot, "uncertain")
    monkeypatch.setattr(fallback, "_published", {})                       # a fresh worker
    assert fallback.publish_alert_status(monitor, KEY, snapshot, "uncertain")
    assert len(github_issues.posts) == 1


def test_delivery_state_round_trips_and_ignores_unknown_values():
    ts = state_mod.TargetState(delivery="submitting", delivery_at=now_ist())
    back = state_mod.TargetState.from_dict(ts.to_dict())
    assert back.delivery == "submitting" and back.delivery_at is not None
    assert state_mod.TargetState.from_dict({**ts.to_dict(), "delivery": "nonsense"}).delivery == ""
    assert "delivery" not in state_mod.TargetState().to_dict()            # old records stay as they were


# ══════════════════════════════════════════════════════════════════════════
# HIGH-2: "Retry now" writes only its own fields, on the stored record
# ══════════════════════════════════════════════════════════════════════════
def stored(firestore, monitor_id):  # noqa: F811
    return dict(firestore.docs[("monitors", monitor_id)])


@pytest.fixture
def card(firestore, at):  # noqa: F811
    """A monitor as a page drew it, with a problem showing."""
    monitor = watch(at)
    monitor.set_problem("FIRST_CHECK_NOT_STARTED", "fixture")
    firestore.store.save_monitors([monitor], mirror=False)
    return monitor


def test_a_retry_keeps_an_extension_made_after_the_page_was_drawn(firestore, at, card):  # noqa: F811
    doc = stored(firestore, card.id)
    doc["monitor_until"] = (card.monitor_until + timedelta(days=3)).isoformat()
    firestore.write_raw("monitors", card.id, doc)                        # extended in another tab
    mark = len(firestore.calls)
    assert state_mod.record_retry(card.id, ok=True, at=at) is not None
    after = stored(firestore, card.id)
    assert parse_iso(after["monitor_until"]) == card.monitor_until + timedelta(days=3)
    assert after.get("problem") is None and after["first_check_requested_at"]
    [write] = [w for c, b in firestore.calls[mark:] if c.startswith("POST") and b and "writes" in b
               for w in b["writes"]]
    assert write["updateMask"]["fieldPaths"] == list(state_mod._FirestoreStore.RETRY_FIELDS)
    assert "updateTime" in write["currentDocument"]


def test_a_retry_keeps_a_sibling_event_discovered_meanwhile(firestore, at, card):  # noqa: F811
    doc = stored(firestore, card.id)
    doc["movie"] = {**doc["movie"], "variants": [["ET00999999", "Dolby Cinema"]]}
    firestore.write_raw("monitors", card.id, doc)
    state_mod.record_retry(card.id, ok=True, at=at)
    assert stored(firestore, card.id)["movie"]["variants"] == [["ET00999999", "Dolby Cinema"]]


def test_a_retry_never_recreates_a_deleted_monitor(firestore, at, card):  # noqa: F811
    state_mod.load_monitors()
    firestore.write_raw("monitors", card.id, None)
    state_mod.invalidate_cache()
    assert state_mod.record_retry(card.id, ok=True, at=at) is None
    assert ("monitors", card.id) not in firestore.docs


def test_a_stale_version_is_reread_and_the_newer_write_kept(firestore, at, card):  # noqa: F811
    def extend_meanwhile():
        doc = stored(firestore, card.id)
        doc["monitor_until"] = (card.monitor_until + timedelta(days=1)).isoformat()
        firestore.write_raw("monitors", card.id, doc)
    firestore.before_conditional = extend_meanwhile
    state_mod.record_retry(card.id, ok=True, at=at)
    after = stored(firestore, card.id)
    assert parse_iso(after["monitor_until"]) == card.monitor_until + timedelta(days=1)
    assert after.get("problem") is None


def test_a_failed_retry_records_its_problem_and_nothing_else(firestore, at, card):  # noqa: F811
    before = stored(firestore, card.id)
    state_mod.record_retry(card.id, ok=False, message="no token", at=at)
    after = stored(firestore, card.id)
    assert after["problem"]["kind"] == "RETRY_FAILED" and "no token" in after["problem"]["message"]
    assert {k: v for k, v in after.items() if k not in state_mod._FirestoreStore.RETRY_FIELDS} == \
        {k: v for k, v in before.items() if k not in state_mod._FirestoreStore.RETRY_FIELDS}


def test_a_retry_cannot_touch_another_accounts_monitor(make_monitor):
    from tests.test_isolation import MemoryFirestore, PROJECT, Scope, monitor_for

    import pytest as _pytest

    monkeypatch = _pytest.MonkeyPatch()
    try:
        store = MemoryFirestore()
        monkeypatch.setattr(state_mod, "_transport", store)
        monkeypatch.setattr(state_mod, "_admin", None)
        monkeypatch.setattr(state_mod, "_owner_of", {})
        monkeypatch.setenv("FIREBASE_PROJECT_ID", PROJECT)
        monkeypatch.setenv("TICKETRADAR_FIRESTORE_ENABLED", "true")
        state_mod.set_scope_provider(lambda: Scope(PROJECT, "uid-a", lambda: "id.uid-a", admin=True))
        a = monitor_for(make_monitor, "uid-a", "a@example.com")
        a.monitor_until = now_ist() + timedelta(days=2)
        state_mod.upsert_monitor(a, mirror=False)
        before = dict(store.docs["monitors"][a.id])
        state_mod.set_scope_provider(lambda: Scope(PROJECT, "uid-b", lambda: "id.uid-b", admin=True))
        state_mod.invalidate_cache()
        assert state_mod.record_retry(a.id, ok=True) is None
        assert store.docs["monitors"][a.id] == before
    finally:
        state_mod.set_scope_provider(None)
        monkeypatch.undo()


# ── The app: Firestore errors are shown, never a false success ───────────
def _app_with(make_monitor, *, problem=False):
    from tests.test_app import run

    monitor = make_monitor(until=now_ist() + timedelta(days=2))
    if problem:
        monitor.set_problem("FIRST_CHECK_NOT_STARTED", "fixture")
    state_mod.upsert_monitor(monitor, mirror=False)
    run()
    return monitor, run("My Monitors")


def _unavailable(*_a, **_k):
    raise fs.FirestoreError("unavailable", 503, "UNAVAILABLE")


def test_a_store_error_on_retry_is_shown_as_an_error(make_monitor, monkeypatch):
    from monitor import dispatch

    monkeypatch.setattr(dispatch, "check_now", lambda monitor_id="", **k: (True, ""))
    monitor, app = _app_with(make_monitor, problem=True)
    monkeypatch.setattr(state_mod, "record_retry", _unavailable)
    app.button(key=f"prob_{monitor.id}").click().run()
    app.button(key=f"retry_{monitor.id}").click().run()
    assert not app.exception
    assert any("saving that on the monitor failed" in e.value for e in app.error)


def test_a_retry_through_the_app_keeps_a_concurrent_extension(make_monitor, monkeypatch):
    from monitor import dispatch

    monkeypatch.setattr(dispatch, "check_now", lambda monitor_id="", **k: (True, ""))
    monitor, app = _app_with(make_monitor, problem=True)
    app.button(key=f"prob_{monitor.id}").click().run()
    seen = state_mod.get_monitor(monitor.id).monitor_until
    state_mod.extend_monitor_by(monitor.id, 3, seen_until=seen, mirror=False)    # another tab
    app.button(key=f"retry_{monitor.id}").click().run()
    assert not app.exception
    saved = state_mod.get_monitor(monitor.id)
    assert saved.monitor_until == seen + timedelta(days=3) and saved.problem is None


def test_a_store_error_on_stop_is_shown_and_not_claimed_as_stopped(make_monitor, monkeypatch):
    # Patched before the page first runs: its button callback is bound then.
    monkeypatch.setattr(state_mod, "stop_monitor", _unavailable)
    monitor, app = _app_with(make_monitor)
    app.button(key=f"m_stop_{monitor.id}").click().run()
    assert not app.exception
    assert any("Couldn't confirm the stop" in e.value for e in app.error)
    assert state_mod.get_monitor(monitor.id).status is MonitorStatus.ACTIVE
