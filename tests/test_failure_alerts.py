"""Failure and recovery emails for the ALLU Dolby watch (monitor.failure_alerts).

Production, 5 Dec 2026, 12:12–12:37 AM IST: BookMyShow refused six
consecutive ALLU checks (HTTP 429) and nobody was told; 1 Dec, 11:23 PM IST:
one check failed on an HTTP 408 from one premium event. These tests drive
the real worker tick and the real BookMyShow adapter over a fake session that
answers chosen events with 429 or 408, with SMTP replaced: no real email is
ever sent here.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from monitor import allowance, failure_alerts
from monitor.models import Availability
from monitor.state import invalidate_cache, load_state, upsert_monitor
from notifications.email import DeliveryUncertain, NotificationError
from tests.conftest import FakeResponse
from tests.test_expedited_dolby_discovery import (  # noqa: F401 - fixtures are used by name
    ALLU_DOLBY,
    DOLBY,
    DOOMSDAY,
    KNOWN,
    PRASADS_PCX,
    BookMyShow,
    _seed,
    bound_watch,
    firestore,
    tick,
    watch,
    worker_view,
)


@pytest.fixture(autouse=True)
def no_real_email(monkeypatch):
    """Nothing in this module may reach Gmail."""
    import notifications.email as email

    def refuse(*_a, **_k):
        raise AssertionError("a real email was about to be sent")

    monkeypatch.setattr(email, "send_email", refuse)


@pytest.fixture
def outbox(monkeypatch):
    sent: list[tuple[str, str, str]] = []
    monkeypatch.setattr(failure_alerts, "_send", lambda to, subject, html, text: sent.append((to, subject, text)))
    return sent


class Refusing:
    """Wraps the fake BookMyShow session: chosen events answer ``status``."""

    def __init__(self, inner):
        self.inner, self.codes, self.status = inner, set(), 429

    def get(self, url, headers=None, params=None, timeout=None):
        if (params or {}).get("eventCode") in self.codes:
            return FakeResponse(self.status)
        return self.inner.get(url, headers=headers, params=params, timeout=timeout)


@pytest.fixture
def bms(monkeypatch):
    b = BookMyShow(monkeypatch)
    b.refusing = Refusing(b.provider._session)
    b.provider._session = b.refusing
    return b


def refuse_everything(bms, status=429):
    bms.refusing.status = status
    bms.refusing.codes = {DOOMSDAY, *(c for c, _ in KNOWN), DOLBY}


def recover(bms):
    bms.refusing.codes = set()


def state_of(monitor):
    invalidate_cache()
    return load_state()[monitor.id]


def failures(outbox):
    return [s for _, s, _ in outbox if "couldn't check" in s]


def recoveries(outbox):
    return [s for _, s, _ in outbox if "checking BookMyShow again" in s]


#: The test's own clock: the last moment a tick ran. Time never runs back.
_CLOCK: dict = {"t": None}


@pytest.fixture(autouse=True)
def fresh_clock():
    _CLOCK["t"] = None
    yield
    _CLOCK["t"] = None


def check_at(t, sent=None, **kw):
    """One check as the worker makes it. BookMyShow answering 429 holds
    every read for a while (``platforms.request_gate``); the worker polls
    every 30 s and sleeps until a hold ends — so does this: it ticks at
    ``t`` and again (on the next poll, or when the hold ends) until the
    monitor is actually checked."""
    if _CLOCK["t"] is not None and t < _CLOCK["t"]:
        t = _CLOCK["t"]
    for _ in range(80):
        report = tick(t, sent, **kw)
        _CLOCK["t"] = t
        if report.checked or report.failed:
            return report
        t = max(report.rate_limited_until or t, t + timedelta(seconds=30))
    return report


def run(at, steps, start=0):
    return [check_at(at + timedelta(minutes=5 * (start + i))) for i in range(steps)]


# ── when the emails go out ─────────────────────────────────────────────────
def test_one_failed_check_sends_nothing_two_send_one_email_and_more_send_no_more(bms, outbox, at):
    allu = watch(at)
    upsert_monitor(allu, mirror=False)
    tick(at)                                                         # a good check first
    refuse_everything(bms)
    run(at, 1, start=1)
    assert outbox == []                                              # exactly one failure: silence
    run(at, 1, start=2)
    assert len(failures(outbox)) == 1                                # the second: one email
    run(at, 4, start=3)                                              # 12:12–12:37 AM had six
    assert len(failures(outbox)) == 1 and recoveries(outbox) == []   # never repeated in the episode


def test_the_first_good_check_after_a_failure_email_sends_one_recovery_and_a_new_episode_alerts_again(
        bms, outbox, at):
    allu = watch(at)
    upsert_monitor(allu, mirror=False)
    tick(at)
    refuse_everything(bms)
    run(at, 3, start=1)
    recover(bms)
    run(at, 3, start=4)
    assert len(failures(outbox)) == 1 and len(recoveries(outbox)) == 1
    refuse_everything(bms)
    run(at, 2, start=7)
    assert len(failures(outbox)) == 2                                # a new, separate episode


def test_a_single_failure_followed_by_success_sends_nothing_and_leaves_no_trace(bms, outbox, at):
    allu = watch(at)
    upsert_monitor(allu, mirror=False)
    tick(at)
    refuse_everything(bms)
    run(at, 1, start=1)
    recover(bms)
    run(at, 1, start=2)
    assert outbox == []
    ms = state_of(allu)
    assert (ms.failing_since, ms.episode_failures, ms.failure_alert, ms.failure_alert_tries) == (None, 0, "", 0)


# ── the email itself ───────────────────────────────────────────────────────
def test_the_failure_email_says_availability_is_unknown_and_never_that_tickets_are_unavailable(bms, outbox, at):
    allu = watch(at)
    upsert_monitor(allu, mirror=False)
    tick(at)
    refuse_everything(bms)
    run(at, 2, start=1)
    [(to, subject, text)] = outbox
    assert to == allu.notify_email                                   # the monitor's own alert address
    assert "Avengers: Doomsday" in subject and "ALLU Cinemas · Dolby Cinema" in subject
    assert "UNKNOWN" in text and "not a 'no tickets' result" in text
    assert "Failed checks in a row: 2" in text and "First failure:" in text and "Latest failure:" in text
    assert "HTTP 429" in text
    assert allu.id not in subject + text and allu.owner_uid not in subject + text


# ── safe failure semantics ─────────────────────────────────────────────────
@pytest.mark.parametrize("status", [429, 408])
def test_a_failed_check_never_records_no_tickets_and_keeps_the_last_real_observation(bms, outbox, at, status):
    allu = watch(at)
    upsert_monitor(allu, mirror=False)
    tick(at)
    before = state_of(allu)
    assert before.targets[ALLU_DOLBY.key].availability is Availability.SHOW_NOT_AVAILABLE
    refuse_everything(bms, status)
    run(at, 3, start=1)
    after = state_of(allu)
    assert after.targets[ALLU_DOLBY.key].availability is Availability.SHOW_NOT_AVAILABLE   # unchanged
    assert after.targets[ALLU_DOLBY.key].since == before.targets[ALLU_DOLBY.key].since
    assert (after.check_count, after.success_count) == (before.check_count + 3, before.success_count)
    assert after.consecutive_errors == 3


def test_an_408_on_one_premium_event_still_reads_the_others_and_counts_as_one_failed_check(bms, outbox, at):
    """1 Dec, 11:23 PM IST: HTTP 408 on the 4DX 3D event only."""
    allu = watch(at)
    upsert_monitor(allu, mirror=False)
    tick(at)
    bms.tick_counts()
    bms.refusing.status, bms.refusing.codes = 408, {"ET00526320"}
    # The next clock hour's first check, which reads the whole family; the
    # checks inside an hour leave the 4DX event out (monitor/reads.py).
    report = tick(at + timedelta(hours=1))
    _, requested = bms.tick_counts()
    assert {DOOMSDAY, "ET00526306", "ET00526287", "ET00526396"} <= set(requested)   # the rest were read
    assert report.failed == [allu.id] and outbox == []               # one failure: no email yet
    assert state_of(allu).targets[ALLU_DOLBY.key].availability is Availability.SHOW_NOT_AVAILABLE


def test_a_4dx_event_that_refuses_cannot_fail_a_dolby_check_that_does_not_need_it(
        bms, outbox, at, tmp_path, monkeypatch):
    """Once every event has been read, the next check asks the film's
    own event alone (this film has none named Dolby Cinema), so another
    event's refusal is no failed check; that event's own still is one."""
    monkeypatch.setenv(allowance.LEDGER_ENV, str(tmp_path / "ledger.json"))
    allu = watch(at)
    upsert_monitor(allu, mirror=False)
    tick(at)
    bms.tick_counts()
    bms.refusing.status, bms.refusing.codes = 408, {"ET00526320"}
    report = tick(at + timedelta(minutes=5))
    _, requested = bms.tick_counts()
    assert set(requested) == {DOOMSDAY} and report.failed == []
    bms.refusing.codes = {DOOMSDAY}
    assert tick(at + timedelta(minutes=10)).failed == [allu.id]


def test_tickets_seen_in_the_events_that_answered_still_alert_despite_a_failed_event(bms, outbox, at):
    allu = watch(at)
    upsert_monitor(allu, mirror=False)
    sent: list = []
    tick(at, sent)
    bms.publish_dolby()
    bms.refusing.status, bms.refusing.codes = 408, {"ET00526320"}     # one event still failing
    tick(at + timedelta(minutes=5), sent)
    assert [c.target_key for _, _, c in sent] == [ALLU_DOLBY.key]    # the ticket alert went out
    assert state_of(allu).targets[ALLU_DOLBY.key].availability is Availability.AVAILABLE


def test_the_ticket_alert_and_the_recovery_email_both_go_out_when_checks_resume_on_sale(bms, outbox, at):
    allu = watch(at)
    upsert_monitor(allu, mirror=False)
    sent: list = []
    tick(at, sent)
    refuse_everything(bms)
    for i in (1, 2):
        check_at(at + timedelta(minutes=5 * i), sent)
    bms.publish_dolby()
    recover(bms)
    check_at(at + timedelta(minutes=15), sent)
    assert len(sent) == 1                                            # the ticket alert, unchanged
    assert len(failures(outbox)) == 1 and len(recoveries(outbox)) == 1


# ── duplicates, restarts, SMTP failures ────────────────────────────────────
def test_the_mark_is_stored_before_smtp_so_a_new_process_never_resends(bms, outbox, at):
    """Each tick here is a fresh read of the store (as after a 50-minute
    handover or a restart); the mark written before SMTP is what stops a
    repeat."""
    allu = watch(at)
    upsert_monitor(allu, mirror=False)
    tick(at)
    refuse_everything(bms)
    run(at, 2, start=1)
    assert state_of(allu).failure_alert == "sent"
    invalidate_cache()
    run(at, 3, start=3)
    assert len(failures(outbox)) == 1


def test_an_uncertain_delivery_is_never_resent(bms, monkeypatch, at):
    calls = []

    def uncertain(*a):
        calls.append(a)
        raise DeliveryUncertain("the server's reply was lost")

    monkeypatch.setattr(failure_alerts, "_send", uncertain)
    allu = watch(at)
    upsert_monitor(allu, mirror=False)
    tick(at)
    refuse_everything(bms)
    run(at, 5, start=1)
    assert len(calls) == 1


def test_an_smtp_failure_never_stops_monitoring_and_is_retried_a_bounded_number_of_times(bms, monkeypatch, at):
    calls = []

    def down(*a):
        calls.append(a)
        raise NotificationError("Gmail is down")

    monkeypatch.setattr(failure_alerts, "_send", down)
    allu = watch(at)
    upsert_monitor(allu, mirror=False)
    tick(at)
    refuse_everything(bms)
    reports = run(at, 8, start=1)
    assert all(r.failed == [allu.id] for r in reports)               # every check still ran (after each pause)
    assert len(calls) == failure_alerts.MAX_TRIES                    # tried, then given up
    recover(bms)
    report = check_at(at + timedelta(minutes=45))
    assert report.checked == [allu.id] and len(calls) == failure_alerts.MAX_TRIES   # nothing to recover from


def test_an_email_whose_mark_cannot_be_stored_is_not_sent(bms, outbox, monkeypatch, at):
    from monitor import checker

    allu = watch(at)
    upsert_monitor(allu, mirror=False)
    tick(at)
    refuse_everything(bms)
    run(at, 1, start=1)
    real = checker._persist_now
    monkeypatch.setattr(checker, "_persist_now", lambda *a, **k: "failed")
    run(at, 1, start=2)
    assert outbox == []                                              # no mark, no email
    monkeypatch.setattr(checker, "_persist_now", real)
    run(at, 1, start=3)
    assert len(failures(outbox)) == 1                                # the next failing check sends it


# ── scope ──────────────────────────────────────────────────────────────────
def test_no_other_monitor_gets_failure_emails_or_new_state_fields(bms, outbox, at):
    prasads = watch(at, PRASADS_PCX, interval=10)
    upsert_monitor(prasads, mirror=False)
    tick(at)
    refuse_everything(bms)
    for i in range(1, 5):
        tick(at + timedelta(minutes=10 * i))
    assert outbox == []
    raw = state_of(prasads).to_dict()
    assert not {"failing_since", "episode_failures", "failure_alert", "failure_alert_tries"} & set(raw)


def test_a_dry_run_never_sends_or_marks(bms, outbox, at):
    allu = watch(at)
    upsert_monitor(allu, mirror=False)
    tick(at)
    refuse_everything(bms)
    for i in (1, 2, 3):
        tick(at + timedelta(minutes=5 * i), dry_run=True)
    assert outbox == []


def test_the_new_fields_round_trip_and_are_absent_when_unset():
    from monitor.state import MonitorState

    blank = MonitorState().to_dict()
    assert not {"failing_since", "episode_failures", "failure_alert", "failure_alert_tries"} & set(blank)
    ms = MonitorState(episode_failures=3, failure_alert="sent", failure_alert_tries=1)
    again = MonitorState.from_dict(ms.to_dict())
    assert (again.episode_failures, again.failure_alert, again.failure_alert_tries) == (3, "sent", 1)


# ── the seven historical failures under the new rule (not a production claim) ──
def test_under_the_new_rule_5_dec_would_have_sent_one_failure_and_one_recovery_and_1_dec_nothing(
        bms, outbox, at):
    """Replays the shape of production's failures: 1 Dec, one 408 between good
    checks; 5 Dec, six 429s in a row, then a good check."""
    allu = watch(at)
    upsert_monitor(allu, mirror=False)
    tick(at)
    bms.refusing.status, bms.refusing.codes = 408, {"ET00526320"}
    run(at, 1, start=1)
    recover(bms)
    run(at, 1, start=2)
    assert outbox == []                                              # 1 Dec: no email
    refuse_everything(bms)
    run(at, 6, start=3)
    recover(bms)
    check_at(at + timedelta(minutes=45))                             # the next check after the pause
    assert len(failures(outbox)) == 1 and len(recoveries(outbox)) == 1   # 5 Dec: one of each


def test_through_the_firestore_store_the_mark_survives_a_new_process(firestore, bms, outbox, at):
    """The worker's Firestore store (service account): the mark written
    before SMTP is in the state document a new process reads."""
    allu = watch(at)
    _seed(firestore, allu)
    tick(at)
    refuse_everything(bms)
    run(at, 2, start=1)
    doc = firestore.docs[("monitor_state", allu.id)]
    assert doc["failure_alert"] == "sent" and doc["episode_failures"] == 2
    invalidate_cache()
    run(at, 2, start=3)
    recover(bms)
    run(at, 1, start=5)
    assert len(failures(outbox)) == 1 and len(recoveries(outbox)) == 1
    assert "failure_alert" not in firestore.docs[("monitor_state", allu.id)]   # episode closed
