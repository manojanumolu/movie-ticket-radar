"""Regression tests for the independent review of PR #32 (HIGH-2, HIGH-3A/B/C).

HIGH-1 (unreadable monitors in the supervisor) is covered in
``tests/test_supervisor.py``.

Concurrency here is genuine, not sequential:

* JSON store: two real threads; thread A is held *inside* its locked
  read-modify-write (between the read and the write) while thread B tries
  to change the same file. B must wait for the lock, and both changes must
  survive.
* Firestore: worker B's whole ``run_once`` runs inside worker A's
  reservation transaction, after A's reads and before A's commit — the
  interleaving that let both reserve the same alert. The fake aborts A's
  commit as Firestore does (409 ABORTED), and A must then lose cleanly.

No network, no real email (scripted SMTP), no production Firestore.
"""

from __future__ import annotations

import contextlib
import json
import threading
from datetime import timedelta

import pytest

from config.firestore import FirestoreError
from config.timezone import now_ist
from monitor import checker
from monitor import state as state_mod
from monitor.changes import Change, ChangeKind
from monitor.models import Availability, MonitorStatus
from tests.smtp_protocol import install_smtp
from tests.test_expedited_dolby_discovery import (  # noqa: F401 - fixtures (two autouse)
    ALLU_DOLBY, BookMyShow, _allu_with_prior_state, bound_watch, firestore, github_issues, watch, worker_view)
from tests.test_high_reliability import crash_on, later

KEY = ALLU_DOLBY.key


def target(firestore, monitor_id):  # noqa: F811
    return dict(firestore.docs[("monitor_state", monitor_id)]["targets"][KEY])


@pytest.fixture
def tickets(monkeypatch, firestore, at):  # noqa: F811
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu, _ = _allu_with_prior_state(firestore, at)
    allu.bms = bms
    return allu


def _change(key, venue, fmt):
    return Change(ChangeKind.TICKETS_LIVE, "mon-x", key, venue, fmt, "Avengers: Doomsday",
                  Availability.SHOW_NOT_AVAILABLE, Availability.AVAILABLE, detected_at=now_ist())


def observations(firestore, monitor_id):  # noqa: F811
    return target(firestore, monitor_id).get("observations", [])


def fallbacks(firestore, monitor_id):  # noqa: F811
    return [o["fallback"] for o in observations(firestore, monitor_id) if o.get("fallback")]


def tickets_gone(bms):
    bms.dolby_published = bms.dolby_on_sale = False


# ══════════════════════════════════════════════════════════════════════════
# HIGH-3A: reservation is a compare-and-set on the state document
# ══════════════════════════════════════════════════════════════════════════
def _race_inside(monkeypatch, firestore, at, stage: str, *, b_smtp="confirmed"):  # noqa: F811
    """Run worker A; when A writes ``stage`` (reserve / arm / submit), run
    worker B's complete check inside A's transaction, after A's reads."""
    real = checker._persist_now
    seen = {"b": None}

    def persist(state, carry, monitor_id, **kw):
        ts = state[monitor_id].targets.get(KEY)
        now = {"reserve": state[monitor_id].prepared_alert == KEY and (ts is None or not ts.delivery),
               "arm": ts is not None and ts.delivery == "sending",
               "submit": ts is not None and ts.delivery == "submitting"}[stage]
        if now and seen["b"] is None:
            def worker_b():
                seen["b"] = "ran"
                monkeypatch.setattr(checker, "_persist_now", real)      # B runs unhooked
                state_mod.invalidate_cache()
                seen["b_report"] = checker.run_once(at=at, mirror=False)
                monkeypatch.setattr(checker, "_persist_now", persist)
                state_mod.invalidate_cache()
            firestore.during_transaction = worker_b
        return real(state, carry, monitor_id, **kw)

    monkeypatch.setattr(checker, "_persist_now", persist)
    report = checker.run_once(at=at, mirror=False)
    assert seen["b"] == "ran", "the race never happened"
    return report, seen["b_report"]


@pytest.mark.parametrize("stage", ["reserve", "arm", "submit"])
def test_two_workers_racing_for_one_alert_send_exactly_one_email(monkeypatch, firestore, at, tickets, stage):  # noqa: F811
    """Both workers start from the same stored state and reach the store's
    reservation together. Exactly one reservation wins; the loser never
    reaches SMTP (no CONNECT at all from it)."""
    smtp = install_smtp(monkeypatch, "confirmed")
    a_report, b_report = _race_inside(monkeypatch, firestore, at, stage)
    assert smtp.accepted == 1                                             # exactly one email
    assert smtp.commands.count("DATA") == 1                               # exactly one hand-over
    assert target(firestore, tickets.id)["delivery"] == "sent"
    # Exactly one winner. Racing the reservation or the arming, B commits
    # first and A's compare-and-set loses ("changed"); racing the hand-over,
    # A has already armed it, so B sees A's live mark and stands down.
    assert a_report.emails_sent + b_report.emails_sent == 1
    if stage in ("reserve", "arm"):
        assert b_report.emails_sent == 1 and any("changed" in w for w in a_report.withheld_alerts)
    else:
        assert a_report.emails_sent == 1 and b_report.emails_sent == 0


def test_the_loser_of_a_race_opens_no_smtp_connection(monkeypatch, firestore, at, tickets):  # noqa: F811
    connects = []
    smtp = install_smtp(monkeypatch, "confirmed")
    import smtplib
    real = smtplib.SMTP_SSL.__init__

    def counting(self, *a, **k):
        connects.append(1)
        return real(self, *a, **k)
    monkeypatch.setattr(smtplib.SMTP_SSL, "__init__", counting)
    _race_inside(monkeypatch, firestore, at, "reserve")
    assert smtp.accepted == 1 and len(connects) <= 1


def test_a_confirmed_send_is_never_resent_after_a_race(monkeypatch, firestore, at, tickets):  # noqa: F811
    smtp = install_smtp(monkeypatch, "confirmed")
    _race_inside(monkeypatch, firestore, at, "arm")
    for minutes in (11, 60):
        later(monkeypatch, minutes)
        checker.run_once(at=at + timedelta(minutes=minutes), mirror=False)
    assert smtp.accepted == 1


def test_a_transaction_conflict_retries_and_then_loses_without_sending(monkeypatch, firestore, at, tickets):  # noqa: F811
    """The conflict alone (409 ABORTED, a stranger's state write landing
    mid-transaction) is retried; the retry sees the stranger's record and
    refuses rather than overwrite it — and nothing is sent by this worker."""
    smtp = install_smtp(monkeypatch, "confirmed")
    real = checker._persist_now
    fired = []

    def persist(state, carry, monitor_id, **kw):
        if state[monitor_id].prepared_alert == KEY and not fired:
            fired.append(1)

            def stranger():
                doc = dict(firestore.docs[("monitor_state", monitor_id)])
                doc["targets"] = {**doc.get("targets", {}),
                                  KEY: {**doc["targets"].get(KEY, {}), "delivery": "sending",
                                        "delivery_at": now_ist().isoformat(),
                                        "notified_availability": "AVAILABLE"}}
                firestore.write_raw("monitor_state", monitor_id, doc)
            firestore.during_transaction = stranger
        return real(state, carry, monitor_id, **kw)
    monkeypatch.setattr(checker, "_persist_now", persist)
    report = checker.run_once(at=at, mirror=False)
    assert fired and smtp.accepted == 0 and "MAIL" not in smtp.commands
    assert target(firestore, tickets.id)["delivery"] == "sending"        # the stranger's, kept
    assert report.withheld_alerts


@pytest.mark.parametrize(("crash", "expected"), [("CONNECT", "resent"), ("DATA", "uncertain")])
def test_a_stale_reservation_is_recovered_by_its_stage(monkeypatch, firestore, at, tickets, github_issues,
                                                       crash, expected):  # noqa: F811
    smtp = install_smtp(monkeypatch, "confirmed")
    crash_on(monkeypatch, smtp, crash)
    with pytest.raises(SystemExit):
        checker.run_once(at=at, mirror=False)
    smtp = install_smtp(monkeypatch, "confirmed")
    later(monkeypatch, 11)
    checker.run_once(at=at + timedelta(minutes=5), mirror=False)
    if expected == "resent":
        assert smtp.accepted == 1 and target(firestore, tickets.id)["delivery"] == "sent"
    else:
        assert smtp.accepted == 0 and target(firestore, tickets.id)["delivery"] == "uncertain"


# ── The JSON store's equivalent: save_state(expect=…) is a compare-and-set ─
@pytest.fixture
def json_store(tmp_path, monkeypatch):
    monkeypatch.setattr(state_mod, "MONITORS_FILE", tmp_path / "monitors.json")
    monkeypatch.setattr(state_mod, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(state_mod, "_backend", lambda: state_mod._JsonStore())
    monkeypatch.setattr(state_mod, "write_json", _plain_write)
    state_mod.invalidate_cache()
    return tmp_path


def _plain_write(path, payload, *, mirror=True, message=""):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)


def test_json_reservation_from_the_same_baseline_has_one_winner(json_store, at):
    monitor = watch(at)
    state_mod._JsonStore().save_monitors([monitor], mirror=False)
    base = {monitor.id: state_mod.MonitorState()}
    state_mod.save_state(base, mirror=False)
    a = state_mod.load_state(); state_mod.invalidate_cache(); b = state_mod.load_state()
    for worker, stamp in ((a, "A"), (b, "B")):
        worker[monitor.id].prepared_alert = KEY
        worker[monitor.id].last_email_error = stamp
    first = state_mod.save_state(b, mirror=False, only=[monitor.id], expect=[monitor.id])
    second = state_mod.save_state(a, mirror=False, only=[monitor.id], expect=[monitor.id])
    assert not first and second == {monitor.id: "changed"}
    state_mod.invalidate_cache()
    assert state_mod.load_state()[monitor.id].last_email_error == "B"   # the winner's, untouched


def test_json_reservations_in_two_threads_have_exactly_one_winner(json_store, at, monkeypatch):
    monitor = watch(at)
    state_mod._JsonStore().save_monitors([monitor], mirror=False)
    state_mod.save_state({monitor.id: state_mod.MonitorState()}, mirror=False)
    a = state_mod.load_state(); state_mod.invalidate_cache(); b = state_mod.load_state()
    for worker in (a, b):
        worker[monitor.id].prepared_alert = KEY
    barrier = threading.Barrier(2)
    results = {}

    def run(name, worker):
        barrier.wait()
        results[name] = state_mod.save_state(worker, mirror=False, only=[monitor.id], expect=[monitor.id])
    threads = [threading.Thread(target=run, args=(n, w)) for n, w in (("a", a), ("b", b))]
    [t.start() for t in threads]
    [t.join(5) for t in threads]
    assert sorted(bool(r) for r in results.values()) == [False, True]


# ══════════════════════════════════════════════════════════════════════════
# HIGH-2: JSON retry and stop are locked, fresh, field-only updates
# ══════════════════════════════════════════════════════════════════════════
def _hold_inside_lock(monkeypatch):
    """Pause the *next* strict read of the monitors file (taken under the
    lock) until released: the gap between read and write, held open."""
    entered, release = threading.Event(), threading.Event()
    real = state_mod._read_strict
    armed = [True]

    def read(path, kind):
        data = real(path, kind)
        if armed[0] and str(path) == str(state_mod.MONITORS_FILE):
            armed[0] = False
            entered.set()
            assert release.wait(5)
        return data
    monkeypatch.setattr(state_mod, "_read_strict", read)
    return entered, release


def _file(json_store):
    return {m["id"]: m for m in json.loads((json_store / "monitors.json").read_text())}


@pytest.mark.parametrize("operation", ["retry", "stop"])
@pytest.mark.parametrize("concurrent", ["extension", "sibling"])
def test_a_concurrent_change_between_read_and_write_survives(json_store, at, monkeypatch, operation, concurrent):
    monitor, other = watch(at, monitor_id="mon-a"), watch(at, monitor_id="mon-b")
    monitor.set_problem("FIRST_CHECK_NOT_STARTED", "fixture")
    state_mod._JsonStore().save_monitors([monitor, other], mirror=False)
    until = monitor.monitor_until
    entered, release = _hold_inside_lock(monkeypatch)
    errors = []

    def first():
        try:
            if operation == "retry":
                assert state_mod.record_retry(monitor.id, ok=True, at=at, mirror=False) is not None
            else:
                assert state_mod.stop_monitor(monitor.id, at=at, mirror=False) is not None
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    b_done = threading.Event()

    def second():
        try:
            if concurrent == "extension":
                state_mod._JsonStore().update_monitor_fields(
                    monitor.id, lambda m: {"monitor_until": (until + timedelta(days=3)).isoformat()}, mirror=False)
            else:
                state_mod._JsonStore().update_monitor_fields(
                    other.id, lambda m: {"monitor_until": (until + timedelta(days=5)).isoformat()}, mirror=False)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        b_done.set()

    a = threading.Thread(target=first)
    a.start()
    assert entered.wait(5)                       # A has read the file and holds the lock
    b = threading.Thread(target=second)
    b.start()
    assert not b_done.wait(0.3)                  # B must wait: the lock covers A's whole update
    release.set()
    a.join(5); b.join(5)
    assert not errors, errors
    saved = _file(json_store)
    if concurrent == "extension":
        assert saved[monitor.id]["monitor_until"] == (until + timedelta(days=3)).isoformat()
    else:
        assert saved[other.id]["monitor_until"] == (until + timedelta(days=5)).isoformat()
    if operation == "retry":
        assert saved[monitor.id].get("problem") is None and saved[monitor.id]["first_check_requested_at"]
    else:
        assert saved[monitor.id]["status"] == MonitorStatus.STOPPED.value


@pytest.mark.parametrize("operation", ["retry", "stop"])
def test_a_page_copy_is_never_written_back(json_store, at, operation):
    monitor = watch(at)
    state_mod._JsonStore().save_monitors([monitor], mirror=False)
    state_mod.load_monitors()                                              # the page's cached copy
    later_until = monitor.monitor_until + timedelta(days=2)
    raw = json.loads((json_store / "monitors.json").read_text())
    raw[0]["monitor_until"] = later_until.isoformat()
    (json_store / "monitors.json").write_text(json.dumps(raw))            # another tab extended it
    if operation == "retry":
        state_mod.record_retry(monitor.id, ok=True, at=at, mirror=False)
    else:
        state_mod.stop_monitor(monitor.id, at=at, mirror=False)
    assert _file(json_store)[monitor.id]["monitor_until"] == later_until.isoformat()


@pytest.mark.parametrize("operation", ["retry", "stop"])
def test_a_deleted_monitor_is_never_recreated(json_store, at, operation):
    monitor, other = watch(at, monitor_id="mon-a"), watch(at, monitor_id="mon-b")
    state_mod._JsonStore().save_monitors([monitor, other], mirror=False)
    state_mod.load_monitors()
    (json_store / "monitors.json").write_text(json.dumps([other.to_dict()]))   # deleted elsewhere
    call = (state_mod.record_retry(monitor.id, ok=True, at=at, mirror=False) if operation == "retry"
            else state_mod.stop_monitor(monitor.id, at=at, mirror=False))
    assert call is None and set(_file(json_store)) == {other.id}


@pytest.mark.parametrize("operation", ["retry", "stop"])
def test_a_malformed_file_raises_and_is_not_overwritten(json_store, at, operation):
    monitor = watch(at)
    state_mod._JsonStore().save_monitors([monitor], mirror=False)
    state_mod.load_monitors()
    (json_store / "monitors.json").write_text("[{not json")
    with pytest.raises(state_mod.StoreWriteError):
        if operation == "retry":
            state_mod.record_retry(monitor.id, ok=True, at=at, mirror=False)
        else:
            state_mod.stop_monitor(monitor.id, at=at, mirror=False)
    assert (json_store / "monitors.json").read_text() == "[{not json"


@pytest.mark.parametrize("operation", ["retry", "stop"])
def test_a_write_failure_raises_never_a_silent_success(json_store, at, monkeypatch, operation):
    monitor = watch(at)
    state_mod._JsonStore().save_monitors([monitor], mirror=False)
    before = (json_store / "monitors.json").read_text()

    def disk_full(*_a, **_k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(state_mod, "write_json", disk_full)
    with pytest.raises(state_mod.StoreWriteError):
        if operation == "retry":
            state_mod.record_retry(monitor.id, ok=True, at=at, mirror=False)
        else:
            state_mod.stop_monitor(monitor.id, at=at, mirror=False)
    assert (json_store / "monitors.json").read_text() == before


def test_other_records_and_fields_are_untouched(json_store, at):
    monitor, other = watch(at, monitor_id="mon-a"), watch(at, monitor_id="mon-b")
    state_mod._JsonStore().save_monitors([monitor, other], mirror=False)
    raw = json.loads((json_store / "monitors.json").read_text())
    raw[0]["future_field"] = {"kept": True}                              # a field this code does not know
    (json_store / "monitors.json").write_text(json.dumps(raw))
    before_other = _file(json_store)[other.id]
    state_mod.record_retry(monitor.id, ok=False, message="no token", at=at, mirror=False)
    saved = _file(json_store)
    assert saved[other.id] == before_other
    assert saved[monitor.id]["future_field"] == {"kept": True}
    assert saved[monitor.id]["problem"]["kind"] == "RETRY_FAILED"


def test_the_app_shows_a_json_write_error_instead_of_success(make_monitor, monkeypatch):
    from tests.test_high_reliability import _app_with

    def broken(*_a, **_k):
        raise state_mod.StoreWriteError("monitors.json could not be written (OSError)")
    monkeypatch.setattr(state_mod, "stop_monitor", broken)
    monitor, app = _app_with(make_monitor)
    app.button(key=f"m_stop_{monitor.id}").click().run()
    assert not app.exception
    assert any("Couldn't confirm the stop" in e.value for e in app.error)
    assert state_mod.get_monitor(monitor.id).status is MonitorStatus.ACTIVE


def test_the_app_shows_a_json_write_error_on_retry(make_monitor, monkeypatch):
    from monitor import dispatch
    from tests.test_high_reliability import _app_with

    monkeypatch.setattr(dispatch, "check_now", lambda monitor_id="", **k: (True, ""))
    monitor, app = _app_with(make_monitor, problem=True)

    def broken(*_a, **_k):
        raise state_mod.StoreWriteError("monitors.json is malformed; not changed")
    monkeypatch.setattr(state_mod, "record_retry", broken)
    app.button(key=f"prob_{monitor.id}").click().run()
    app.button(key=f"retry_{monitor.id}").click().run()
    assert not app.exception
    assert any("saving that on the monitor failed" in e.value for e in app.error)


# ══════════════════════════════════════════════════════════════════════════
# HIGH-3B: the GitHub fallback is a durable obligation
# ══════════════════════════════════════════════════════════════════════════
def test_a_failed_fallback_stays_owed_and_is_published_later(monkeypatch, firestore, at, tickets, github_issues):  # noqa: F811
    smtp = install_smtp(monkeypatch, ["body_disconnect"])
    github_issues.fail = True
    checker.run_once(at=at, mirror=False)
    assert fallbacks(firestore, tickets.id) == ["uncertain"]             # durably owed
    assert github_issues.posts == []
    github_issues.fail = False
    later(monkeypatch, 6)
    checker.run_once(at=at + timedelta(minutes=5), mirror=False)
    [issue] = github_issues.posts
    assert "Email status: uncertain" in issue["body"]
    assert fallbacks(firestore, tickets.id) == []                          # cleared only now
    assert smtp.commands.count("BODY") == 1                               # never resent


def test_a_definite_failure_issue_is_updated_when_the_alert_becomes_uncertain(
        monkeypatch, firestore, at, tickets, github_issues):  # noqa: F811
    smtp = install_smtp(monkeypatch, ["auth_reject_close", "body_disconnect"])
    checker.run_once(at=at, mirror=False)
    [issue] = github_issues.posts
    assert "Email status: failed" in issue["body"]
    checker.run_once(at=at + timedelta(minutes=5), mirror=False)
    assert len(github_issues.posts) == 1 and github_issues.patches       # updated, not duplicated
    assert "Email status: uncertain" in github_issues.issues[0]["body"]
    assert smtp.commands.count("BODY") == 1


@pytest.mark.parametrize("stranger", ["other-author", "closed"])
def test_a_look_alike_or_closed_issue_does_not_suppress_the_warning(
        monkeypatch, firestore, at, tickets, github_issues, stranger):  # noqa: F811
    from notifications import fallback

    snapshot = _change(KEY, ALLU_DOLBY.venue_name, ALLU_DOLBY.fmt).to_dict()
    monitor = state_mod.get_monitor(tickets.id)
    title, _ = fallback._alert_issue(monitor, KEY, snapshot, "uncertain", "")
    github_issues.issues.append({"number": 1, "title": title, "body": "old", "state":
                                 "closed" if stranger == "closed" else "open",
                                 "user": {"login": "github-actions[bot]" if stranger == "closed" else "someone"}})
    install_smtp(monkeypatch, ["body_disconnect"])
    checker.run_once(at=at, mirror=False)
    assert len(github_issues.posts) == 1 and not github_issues.patches   # a new bot issue, not theirs
    assert "Email status: uncertain" in github_issues.posts[0]["body"]


def test_a_state_save_failure_after_publishing_repeats_without_a_duplicate(
        monkeypatch, firestore, at, tickets, github_issues):  # noqa: F811
    from notifications import fallback

    install_smtp(monkeypatch, ["body_disconnect"])
    real = checker._settle_fallbacks

    def settle_then_store_down(monitor, ms):
        owed = any(o.get("fallback") for ts in ms.targets.values() for o in ts.observations)
        real(monitor, ms)
        if owed:
            firestore.fail_state_writes = True                             # clearing it is not stored
    monkeypatch.setattr(checker, "_settle_fallbacks", settle_then_store_down)
    with contextlib.suppress(FirestoreError):                              # the worker dies here
        checker.run_once(at=at, mirror=False)
    assert fallbacks(firestore, tickets.id) == ["uncertain"]              # still owed in the store
    firestore.fail_state_writes = False
    monkeypatch.setattr(checker, "_settle_fallbacks", real)
    monkeypatch.setattr(fallback, "_published", {})                        # a fresh worker
    later(monkeypatch, 6)
    checker.run_once(at=at + timedelta(minutes=5), mirror=False)
    assert len(github_issues.posts) == 1                                   # found, not reposted
    assert fallbacks(firestore, tickets.id) == []


def test_an_update_failure_keeps_the_obligation(monkeypatch, firestore, at, tickets, github_issues):  # noqa: F811
    install_smtp(monkeypatch, ["auth_reject_close", "body_disconnect"])
    checker.run_once(at=at, mirror=False)                                  # "failed" issue opened
    real = github_issues.__call__

    def no_patch(path, *, method="GET", data=None):
        if method == "PATCH":
            raise OSError("fixture GitHub refuses the edit")
        return real(path, method=method, data=data)
    github_issues.__class__ = type("NoPatch", (type(github_issues),), {"__call__": lambda s, p, **k: no_patch(p, **k)})
    checker.run_once(at=at + timedelta(minutes=5), mirror=False)          # now uncertain; update fails
    assert fallbacks(firestore, tickets.id) == ["uncertain"]
    assert "Email status: failed" in github_issues.issues[0]["body"]


def test_repeated_reconciliation_creates_one_issue(monkeypatch, firestore, at, tickets, github_issues):  # noqa: F811
    from notifications import fallback

    smtp = install_smtp(monkeypatch, "confirmed")
    crash_on(monkeypatch, smtp, "DATA")
    with pytest.raises(SystemExit):
        checker.run_once(at=at, mirror=False)
    install_smtp(monkeypatch, "confirmed")
    for minutes in (11, 20, 40, 90):
        monkeypatch.setattr(fallback, "_published", {})
        later(monkeypatch, minutes)
        checker.run_once(at=at + timedelta(minutes=minutes), mirror=False)
    assert len(github_issues.posts) == 1


def test_the_fallback_issue_is_privacy_safe(monkeypatch, firestore, at, tickets, github_issues):  # noqa: F811
    install_smtp(monkeypatch, ["auth_reject_close"])
    checker.run_once(at=at, mirror=False)
    [issue] = github_issues.posts
    text = issue["title"] + issue["body"]
    assert tickets.id not in text and "watcher@example.com" not in text
    assert (tickets.owner_uid or "uid-never-present") not in text


# ══════════════════════════════════════════════════════════════════════════
# HIGH-3C: a durable, dated record of what was observed
# ══════════════════════════════════════════════════════════════════════════
def test_the_observation_is_saved_before_smtp(monkeypatch, firestore, at, tickets):  # noqa: F811
    smtp = install_smtp(monkeypatch, "confirmed")
    crash_on(monkeypatch, smtp, "CONNECT")
    with pytest.raises(SystemExit):
        checker.run_once(at=at, mirror=False)
    [entry] = observations(firestore, tickets.id)
    assert entry["status"] == "inflight"                                   # carried by the dead attempt
    snap = entry["change"]
    assert snap["kind"] == ChangeKind.TICKETS_LIVE.value and snap["venue_name"] == ALLU_DOLBY.venue_name
    assert snap["detected_at"] and "watcher@example.com" not in json.dumps(snap)


def test_tickets_gone_by_the_next_scan_still_sends_a_dated_historical_email(
        monkeypatch, firestore, at, tickets):  # noqa: F811
    smtp = install_smtp(monkeypatch, "confirmed")
    crash_on(monkeypatch, smtp, "CONNECT")
    with pytest.raises(SystemExit):
        checker.run_once(at=at, mirror=False)
    tickets_gone(tickets.bms)
    smtp = install_smtp(monkeypatch, "confirmed")
    later(monkeypatch, 11)
    checker.run_once(at=at + timedelta(minutes=5), mirror=False)
    assert smtp.accepted == 1
    message = smtp.message.decode("utf-8", "replace")
    assert "WERE available" in message and "not a claim" in message.replace("=\r\n", "")
    t = target(firestore, tickets.id)
    assert t["delivery"] == "sent" and "observations" not in t
    assert t.get("notified_availability") != Availability.AVAILABLE.value  # their return still emails
    later(monkeypatch, 30)
    checker.run_once(at=at + timedelta(minutes=10), mirror=False)
    assert smtp.accepted == 1                                             # never duplicated


def test_a_failed_historical_send_keeps_the_fallback(monkeypatch, firestore, at, tickets, github_issues):  # noqa: F811
    smtp = install_smtp(monkeypatch, "confirmed")
    crash_on(monkeypatch, smtp, "CONNECT")
    with pytest.raises(SystemExit):
        checker.run_once(at=at, mirror=False)
    tickets_gone(tickets.bms)
    github_issues.fail = True
    install_smtp(monkeypatch, ["auth_reject_close"])
    later(monkeypatch, 11)
    checker.run_once(at=at + timedelta(minutes=5), mirror=False)
    t = target(firestore, tickets.id)
    [entry] = t["observations"]
    assert entry["fallback"] == "failed" and entry["status"] == "owed" and entry["change"]   # owed, kept
    github_issues.fail = False
    smtp = install_smtp(monkeypatch, "confirmed")
    checker.run_once(at=at + timedelta(minutes=10), mirror=False)
    assert len(github_issues.posts) == 1 and smtp.accepted == 1           # fallback out, then delivered


def test_an_ambiguous_submission_is_not_resent_when_the_tickets_are_gone(
        monkeypatch, firestore, at, tickets, github_issues):  # noqa: F811
    smtp = install_smtp(monkeypatch, "confirmed")
    crash_on(monkeypatch, smtp, "DATA")
    with pytest.raises(SystemExit):
        checker.run_once(at=at, mirror=False)
    tickets_gone(tickets.bms)
    smtp = install_smtp(monkeypatch, "confirmed")
    for minutes in (11, 30):
        later(monkeypatch, minutes)
        checker.run_once(at=at + timedelta(minutes=minutes), mirror=False)
    assert smtp.accepted == 0 and "MAIL" not in smtp.commands
    assert target(firestore, tickets.id)["delivery"] == "uncertain"
    assert len(github_issues.posts) == 1


def test_a_confirmed_delivery_is_never_followed_by_a_historical_one(monkeypatch, firestore, at, tickets):  # noqa: F811
    smtp = install_smtp(monkeypatch, "confirmed")
    checker.run_once(at=at, mirror=False)
    tickets_gone(tickets.bms)
    for minutes in (11, 60):
        later(monkeypatch, minutes)
        checker.run_once(at=at + timedelta(minutes=minutes), mirror=False)
    assert smtp.accepted == 1 and "observations" not in target(firestore, tickets.id)


def test_observations_of_two_targets_stay_independent():
    ms = state_mod.MonitorState()
    a = _change("t-a", "Venue A", "Dolby")
    b = _change("t-b", "Venue B", "IMAX")
    ms.target("t-a").observations = [{"change": a.to_dict(), "status": "owed", "fallback": ""}]
    ms.target("t-b").observations = [{"change": b.to_dict(), "status": "inflight", "fallback": ""}]
    ms.target("t-b").delivery = "submitting"                               # in flight: never re-sent
    owed = checker._owed_observations(ms, [])
    assert [c.venue_name for c in owed] == ["Venue A"] and owed[0].historical
    round_trip = state_mod.MonitorState.from_dict(ms.to_dict())
    assert round_trip.target("t-a").observations[0]["change"]["venue_name"] == "Venue A"
    assert round_trip.target("t-b").observations[0]["change"]["venue_name"] == "Venue B"
    assert checker._owed_observations(ms, [a]) == []                       # this check's own: not doubled


def test_a_genuine_return_after_a_historical_alert_emails_again(monkeypatch, firestore, at, tickets):  # noqa: F811
    smtp = install_smtp(monkeypatch, "confirmed")
    crash_on(monkeypatch, smtp, "CONNECT")
    with pytest.raises(SystemExit):
        checker.run_once(at=at, mirror=False)
    tickets_gone(tickets.bms)
    smtp = install_smtp(monkeypatch, "confirmed")
    later(monkeypatch, 11)
    checker.run_once(at=at + timedelta(minutes=5), mirror=False)
    assert smtp.accepted == 1
    tickets.bms.publish_dolby()
    later(monkeypatch, 20)
    checker.run_once(at=at + timedelta(minutes=10), mirror=False)
    assert smtp.accepted == 2 and "WERE available" not in smtp.message.decode("utf-8", "replace")
