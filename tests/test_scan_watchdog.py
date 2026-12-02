"""The missed-scan watchdog (``monitor/scan_watchdog.py``).

Two layers. The watchdog's own logic with a fake clock, an in-memory private
document and a recording SMTP stand-in; then the real tick (``run_once`` on
the versioned fake Firestore, the real BookMyShow parser, PR #12's shared
read) feeding it, as ``worker.run_loop`` does — including segment handovers
and a worker that stopped for a while.
"""

from __future__ import annotations

import copy
from datetime import timedelta

import pytest

from monitor import checker, scan_watchdog, worker
from monitor import state as state_mod
from monitor.models import MonitorStatus
from monitor.scan_watchdog import GRACE, THRESHOLD, ScanWatchdog, missed_scans
from monitor.state import MonitorState
from notifications.email import DeliveryUncertain, NotificationError
from tests.test_expedited_dolby_discovery import (  # noqa: F401 - fixtures and helpers
    ALLU_DOLBY,
    PRASADS_PCX,
    BookMyShow,
    _seed,
    firestore,
    watch,
)
from platforms.base import PlatformBlocked


# ──────────────────────────────────────────────────────────────────────────
# Fakes
# ──────────────────────────────────────────────────────────────────────────
class Docs:
    """The private worker document store, in memory."""

    def __init__(self):
        self.docs: dict[str, dict] = {}
        self.reads = 0
        self.writes = 0
        self.fail_writes = False

    def load(self, name):
        self.reads += 1
        return copy.deepcopy(self.docs.get(name))

    def save(self, name, fields):
        if self.fail_writes:
            raise RuntimeError("store down")
        self.writes += 1
        self.docs[name] = copy.deepcopy(fields)


class Mail:
    def __init__(self):
        self.sent: list[tuple[str, str, str]] = []
        self.fail: list[Exception] = []      # raised by the next sends, in order

    def __call__(self, to, subject, html, text):
        if self.fail:
            raise self.fail.pop(0)
        self.sent.append((to, subject, text))

    @property
    def subjects(self) -> list[str]:
        return [s for _, s, _ in self.sent]


@pytest.fixture
def env():
    return Docs(), Mail()


def dog(env, states=None, started=None) -> ScanWatchdog:
    docs, mail = env
    return ScanWatchdog(load_doc=docs.load, save_doc=docs.save, send=mail,
                        load_states=lambda ids: {i: states[i] for i in ids if i in (states or {})},
                        recipient=lambda: "operator@example.com", segment_started=started)


def ms(last, *, checked=None, errors=0, kind="", error="") -> MonitorState:
    return MonitorState(last_check_at=checked or last, last_success_at=last, consecutive_errors=errors,
                        last_error_kind=kind, last_error=error)


def run_scans(d, monitors, at, until, *, scanning, step=timedelta(seconds=30), states=None):
    """Tick every ``step`` from ``at`` to ``until``. ``scanning(monitor, t)``
    says whether the monitor's due scan succeeds at ``t``; a successful scan
    happens when the monitor is due, like the worker."""
    states = states if states is not None else {}
    events = []
    t = at
    while t <= until:
        for m in monitors:
            cur = states.get(m.id)
            due = cur is None or cur.last_check_at is None or \
                (t - cur.last_check_at).total_seconds() >= m.interval_minutes * 60 - 30
            if due and m.is_running(t):
                ok = scanning(m, t)
                prev = cur.last_success_at if cur else None
                states[m.id] = ms(t if ok else prev, checked=t, errors=0 if ok else (cur.consecutive_errors + 1 if cur else 1),
                                  kind="" if ok else "BLOCKED", error="" if ok else "refused (HTTP 403)")
        events += d.after_tick(monitors, states, t)
        t += step
    return events, states


# ──────────────────────────────────────────────────────────────────────────
# Counting
# ──────────────────────────────────────────────────────────────────────────
def test_the_count_is_expected_scans_overdue_by_more_than_the_grace(at):
    last = at
    assert missed_scans(last, at + timedelta(minutes=5) + GRACE - timedelta(seconds=1), 5) == 0
    assert missed_scans(last, at + timedelta(minutes=5) + GRACE, 5) == 1
    assert missed_scans(last, at + timedelta(minutes=15) + GRACE, 5) == 3
    assert missed_scans(last, at + timedelta(minutes=15) + GRACE, 10) == 1
    assert missed_scans(None, at, 5) == 0


@pytest.mark.parametrize("interval", [5, 10])
def test_1_2_normal_scans_never_alert_and_write_only_once(env, at, interval):
    docs, mail = env
    m = watch(at, interval=interval)
    d = dog(env)
    events, _ = run_scans(d, [m], at, at + timedelta(hours=3), scanning=lambda m, t: True)
    assert events == [] and mail.sent == []
    assert docs.writes == 1, "one write when the monitor is first seen — never one per scan"
    assert docs.reads == 1, "the private document is read once per segment"


@pytest.mark.parametrize(("missed", "alerts"), [(1, 0), (2, 0), (3, 1)])
def test_3_4_5_one_or_two_missed_scans_are_quiet_and_the_third_alerts(env, at, missed, alerts):
    docs, mail = env
    m = watch(at)
    d = dog(env)
    states = {m.id: ms(at)}
    d.after_tick([m], states, at)
    # No successful scan after ``at``: look just after the n-th expected scan is GRACE overdue.
    when = at + timedelta(minutes=5 * missed) + GRACE + timedelta(seconds=1)
    events = d.after_tick([m], states, when)
    assert len([e for e in events if e.kind == "missed"]) == alerts
    assert len(mail.sent) == alerts
    if alerts:
        to, subject, text = mail.sent[0]
        assert to == "operator@example.com" and "missed 3+ scans" in subject
        assert m.id[:8] in text and "Avengers: Doomsday" in text and "ALLU Cinemas · Dolby Cinema" in text
        assert "every 5 min" in text and "Missed expected scans: 3" in text
        assert "IST" in text and "UTC" in text and "Worker: running" in text and "First step:" in text


def test_6_four_or_more_missed_scans_send_no_repeated_alert(env, at):
    docs, mail = env
    m = watch(at)
    d = dog(env)
    states = {m.id: ms(at)}
    d.after_tick([m], states, at)
    t = at
    for _ in range(200):                                   # 100 minutes of ticks, no scan succeeds
        t += timedelta(seconds=30)
        d.after_tick([m], states, t)
    assert len(mail.sent) == 1


def test_7_a_successful_scan_after_an_alert_sends_one_recovery(env, at):
    docs, mail = env
    m = watch(at)
    d = dog(env)
    states = {m.id: ms(at)}
    d.after_tick([m], states, at)
    d.after_tick([m], states, at + timedelta(minutes=20))
    states[m.id] = ms(at + timedelta(minutes=21))
    events = d.after_tick([m], states, at + timedelta(minutes=21))
    assert [e.kind for e in events] == ["recovered"]
    assert len(mail.sent) == 2 and "recovered" in mail.subjects[1]
    for k in range(1, 6):                                  # scanning normally again: nothing more
        states[m.id] = ms(at + timedelta(minutes=21 + 5 * k))
        d.after_tick([m], states, at + timedelta(minutes=21 + 5 * k))
    assert len(mail.sent) == 2


def test_after_a_recovery_a_new_outage_alerts_again(env, at):
    docs, mail = env
    m = watch(at)
    d = dog(env)
    states = {m.id: ms(at)}
    d.after_tick([m], states, at)
    d.after_tick([m], states, at + timedelta(minutes=20))
    states[m.id] = ms(at + timedelta(minutes=21))
    d.after_tick([m], states, at + timedelta(minutes=21))
    d.after_tick([m], states, at + timedelta(minutes=45))
    assert [("alert" in s) for s in mail.subjects] == [True, False, True]


def test_8_a_worker_restart_keeps_the_alert_state(env, at):
    docs, mail = env
    m = watch(at)
    states = {m.id: ms(at)}
    first = dog(env)
    first.after_tick([m], states, at)
    first.after_tick([m], states, at + timedelta(minutes=20))
    assert len(mail.sent) == 1
    second = dog(env, states)                              # a new process: the store is all it has
    second.start(at + timedelta(minutes=21))
    second.after_tick([m], states, at + timedelta(minutes=22))
    assert len(mail.sent) == 1, "no second alert for the same outage"
    states[m.id] = ms(at + timedelta(minutes=23))
    second.after_tick([m], states, at + timedelta(minutes=23))
    assert "recovered" in mail.subjects[-1] and len(mail.sent) == 2


def test_9_a_normal_handover_is_not_a_missed_scan(env, at):
    docs, mail = env
    m5, m10 = watch(at), watch(at, PRASADS_PCX, interval=10, owner="uid-b")
    d = dog(env)
    _, states = run_scans(d, [m5, m10], at, at + timedelta(minutes=50), scanning=lambda m, t: True)
    # The segment ends; the next starts about two minutes later (job start-up).
    restart = at + timedelta(minutes=52)
    nxt = dog(env, states, started=restart)
    nxt.start(restart)
    events, _ = run_scans(nxt, [m5, m10], restart, restart + timedelta(minutes=50),
                          scanning=lambda m, t: True, states=states)
    assert events == [] and mail.sent == []


def test_11_12_expired_or_stopped_monitors_never_alert(env, at):
    docs, mail = env
    expired, stopped = watch(at), watch(at, PRASADS_PCX, interval=10, owner="uid-b")
    d = dog(env)
    states = {expired.id: ms(at), stopped.id: ms(at)}
    d.after_tick([expired, stopped], states, at)
    expired.monitor_until = at + timedelta(minutes=1)
    stopped.status = MonitorStatus.STOPPED
    d.after_tick([expired, stopped], states, at + timedelta(hours=3))
    assert mail.sent == [] and docs.docs["scan_watchdog"]["monitors"] == {}


def test_13_a_failing_listing_is_named_and_one_failure_is_not_an_alert(env, at):
    docs, mail = env
    m = watch(at)
    d = dog(env)
    fails_once = {at + timedelta(minutes=10)}
    run_scans(d, [m], at, at + timedelta(minutes=40), scanning=lambda m, t: t not in fails_once)
    assert mail.sent == []
    events, _ = run_scans(d, [m], at + timedelta(minutes=40, seconds=30), at + timedelta(minutes=70),
                          scanning=lambda m, t: False, states={m.id: ms(at + timedelta(minutes=40))})
    assert [e.kind for e in events] == ["missed"]
    text = mail.sent[0][2]
    assert "refused by the platform (BLOCKED)" in text and "refused (HTTP 403)" in text
    assert "the worker is attempting scans" in text


def test_14_an_interval_change_recalculates_the_threshold(env, at):
    docs, mail = env
    m = watch(at, interval=10)
    d = dog(env)
    states = {m.id: ms(at)}
    d.after_tick([m], states, at)
    d.after_tick([m], states, at + timedelta(minutes=20))            # 1 missed at 10 min
    assert mail.sent == []
    m.interval_minutes = 5                                           # now 3 missed at 5 min
    d.after_tick([m], states, at + timedelta(minutes=20))
    assert len(mail.sent) == 1 and "every 5 min" in mail.sent[0][2]


def test_15_a_failed_send_is_retried_and_goes_out_exactly_once(env, at):
    docs, mail = env
    m = watch(at)
    d = dog(env)
    states = {m.id: ms(at)}
    d.after_tick([m], states, at)
    mail.fail = [NotificationError("Could not send mail: ConnectionRefusedError")]
    d.after_tick([m], states, at + timedelta(minutes=20))
    assert mail.sent == [] and docs.docs["scan_watchdog"]["outbox"][0]["status"] == "queued"
    d.after_tick([m], states, at + timedelta(minutes=20, seconds=30))
    d.after_tick([m], states, at + timedelta(minutes=21))
    assert len(mail.sent) == 1 and docs.docs["scan_watchdog"]["outbox"] == []


def test_16_an_uncertain_delivery_is_never_sent_again(env, at):
    docs, mail = env
    m = watch(at)
    d = dog(env)
    states = {m.id: ms(at)}
    d.after_tick([m], states, at)
    mail.fail = [DeliveryUncertain("SMTP acceptance is unknown (TimeoutError)")]
    d.after_tick([m], states, at + timedelta(minutes=20))
    for k in range(10):
        d.after_tick([m], states, at + timedelta(minutes=21 + k))
    assert mail.sent == [] and docs.docs["scan_watchdog"]["outbox"] == []


def test_a_process_lost_mid_send_does_not_send_again(env, at):
    docs, mail = env
    m = watch(at)
    states = {m.id: ms(at)}
    d = dog(env)
    d.after_tick([m], states, at)
    docs_before_send = {}

    def crash(*a):
        docs_before_send.update(copy.deepcopy(docs.docs))
        raise SystemExit("runner lost")

    d._send = crash
    with pytest.raises(SystemExit):
        d.after_tick([m], states, at + timedelta(minutes=20))
    docs.docs = docs_before_send                       # what the store held when the process died
    assert docs.docs["scan_watchdog"]["outbox"][0]["status"] == "sending"
    nxt = dog(env, states)
    nxt.start(at + timedelta(minutes=22))
    nxt.after_tick([m], states, at + timedelta(minutes=22))
    assert mail.sent == [], "possibly accepted before the crash: never sent twice"


def test_17_several_monitors_failing_are_one_email_naming_each(env, at):
    docs, mail = env
    a, b = watch(at), watch(at, PRASADS_PCX, interval=10, owner="uid-b")
    d = dog(env)
    states = {a.id: ms(at), b.id: ms(at)}
    d.after_tick([a, b], states, at)
    d.after_tick([a, b], states, at + timedelta(minutes=35))
    assert len(mail.sent) == 1 and "2 monitor(s)" in mail.subjects[0]
    text = mail.sent[0][2]
    assert a.id[:8] in text and b.id[:8] in text and "ALLU Cinemas" in text and "Prasads Multiplex" in text
    states[a.id] = ms(at + timedelta(minutes=36))
    d.after_tick([a, b], states, at + timedelta(minutes=36))
    assert len(mail.sent) == 2 and a.id[:8] in mail.sent[1][2] and b.id[:8] not in mail.sent[1][2]
    d.after_tick([a, b], states, at + timedelta(minutes=37))
    assert len(mail.sent) == 2


def test_18_a_stopped_worker_is_reported_by_the_segment_that_restarts_it(env, at):
    """Nothing runs while the worker is stopped, so nothing can be sent then.
    The schedule starts a new segment; its first tick sees the gap."""
    docs, mail = env
    m = watch(at)
    d = dog(env)
    _, states = run_scans(d, [m], at, at + timedelta(minutes=30), scanning=lambda m, t: True)
    last = states[m.id].last_success_at
    # 40 minutes with no worker at all. Then a new segment starts and scans.
    restart = last + timedelta(minutes=40)
    nxt = dog(env, states, started=restart)
    nxt.start(restart)
    states[m.id] = ms(restart + timedelta(seconds=20))
    events = nxt.after_tick([m], states, restart + timedelta(seconds=20))
    assert [e.kind for e in events] == ["resumed"] and len(mail.sent) == 1
    assert "resumed" in mail.subjects[0] and "Missed expected scans: 7" in mail.sent[0][2]
    nxt.after_tick([m], states, restart + timedelta(seconds=50))
    assert len(mail.sent) == 1


def test_18_a_worker_that_never_runs_again_sends_nothing(env, at):
    """The documented limit: with no tick there is no code to send anything."""
    docs, mail = env
    m = watch(at)
    d = dog(env)
    d.after_tick([m], {m.id: ms(at)}, at)
    assert mail.sent == []          # … and nothing else in this module runs without a tick


def test_a_watchdog_that_cannot_reach_its_store_never_fails_the_tick(env, at):
    docs, mail = env
    m = watch(at)
    d = dog(env)
    docs.fail_writes = True
    assert d.after_tick([m], {m.id: ms(at)}, at) == []
    d._load_doc = lambda name: (_ for _ in ()).throw(RuntimeError("down"))
    assert d.after_tick([m], {m.id: ms(at)}, at + timedelta(minutes=20)) == []
    assert mail.sent == []


def test_nothing_is_sent_that_was_not_recorded_first(env, at):
    docs, mail = env
    m = watch(at)
    d = dog(env)
    states = {m.id: ms(at)}
    d.after_tick([m], states, at)
    docs.fail_writes = True
    d.after_tick([m], states, at + timedelta(minutes=20))
    assert mail.sent == []
    docs.fail_writes = False
    d.after_tick([m], states, at + timedelta(minutes=20, seconds=30))
    assert len(mail.sent) == 1


def test_the_email_carries_no_owner_or_credential(env, at):
    docs, mail = env
    m = watch(at)
    d = dog(env)
    states = {m.id: ms(at)}
    d.after_tick([m], states, at)
    d.after_tick([m], states, at + timedelta(minutes=20))
    _, _, text = mail.sent[0]
    assert m.owner_uid not in text and m.notify_email not in text and m.id not in text


# ──────────────────────────────────────────────────────────────────────────
# The real tick feeding it (fake Firestore, real parser, PR #12 sharing)
# ──────────────────────────────────────────────────────────────────────────
def real_ticks(watchdog, monitors_at, start, minutes, step=30):
    events = []
    for k in range(int(minutes * 60 // step) + 1):
        t = start + timedelta(seconds=k * step)
        report = checker.run_once(at=t, mirror=False, notifier=lambda m, c: None)
        events += watchdog.after_tick(report.monitors, report.state, t, deferred=report.deferred)
    return events


def store_dog(mail, started=None) -> ScanWatchdog:
    return ScanWatchdog(send=mail, recipient=lambda: "operator@example.com", segment_started=started)


def test_10_shared_reads_and_handovers_on_the_real_tick_never_alert(firestore, monkeypatch, at):  # noqa: F811
    BookMyShow(monkeypatch)
    allu, prasads = watch(at), watch(at, PRASADS_PCX, interval=10, owner="uid-b")
    _seed(firestore, allu, prasads)
    mail = Mail()
    d = store_dog(mail, at)
    d.start(at)
    events = real_ticks(d, None, at, 50)
    restart = at + timedelta(minutes=52)
    nxt = store_dog(mail, restart)
    nxt.start(restart)
    events += real_ticks(nxt, None, restart, 50)
    assert events == [] and mail.sent == []
    doc = firestore.docs[("worker_runtime", "scan_watchdog")]
    assert set(doc["monitors"]) == {allu.id, prasads.id} and doc["outbox"] == []


def test_a_blocked_listing_on_the_real_tick_alerts_then_recovers(firestore, monkeypatch, at):  # noqa: F811
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    _seed(firestore, allu)
    mail = Mail()
    d = store_dog(mail, at)
    d.start(at)
    real_ticks(d, None, at, 10)
    real = bms.provider.fetch

    def refused(*a, **k):
        raise PlatformBlocked("refused (HTTP 403)")

    monkeypatch.setattr(bms.provider, "fetch", refused)
    real_ticks(d, None, at + timedelta(minutes=10, seconds=30), 25)
    assert len(mail.sent) == 1 and "BLOCKED" in mail.sent[0][2]
    monkeypatch.setattr(bms.provider, "fetch", real)
    real_ticks(d, None, at + timedelta(minutes=36), 10)
    assert len(mail.sent) == 2 and "recovered" in mail.subjects[1]


def test_a_stopped_worker_on_the_real_tick_is_one_resumed_email(firestore, monkeypatch, at):  # noqa: F811
    BookMyShow(monkeypatch)
    allu = watch(at)
    _seed(firestore, allu)
    mail = Mail()
    d = store_dog(mail, at)
    d.start(at)
    real_ticks(d, None, at, 20)
    restart = at + timedelta(minutes=60)                  # 40 minutes with no worker
    nxt = store_dog(mail, restart)                        # a new process: nothing in memory
    nxt.start(restart)
    real_ticks(nxt, None, restart, 5)
    assert len(mail.sent) == 1 and "resumed" in mail.subjects[0]


# ──────────────────────────────────────────────────────────────────────────
# The worker loop wires it in — and a dry run does not
# ──────────────────────────────────────────────────────────────────────────
def test_the_loop_runs_the_watchdog_after_each_tick_and_never_in_a_dry_run(monkeypatch, at):
    calls = []

    class Spy:
        def __init__(self, **kw):
            calls.append(("init", kw.get("segment_started")))

        def start(self, now):
            calls.append(("start", now))

        def after_tick(self, monitors, state, now, deferred=()):
            calls.append(("tick", now))
            return []

    monkeypatch.setattr(scan_watchdog, "ScanWatchdog", Spy)
    from tests.test_scheduling import Clock

    clock = Clock(at)
    monkeypatch.setattr(worker, "preflight", lambda **kw: ("json", None))
    monkeypatch.setattr(worker, "run_once", lambda **kw: checker.RunReport(started_at=kw["at"]))
    worker.run_loop(max_minutes=2, poll_seconds=30, use_git=False, chain=False, clock=clock, sleeper=clock.sleep)
    assert calls[0][0] == "init" and calls[1][0] == "start"
    assert [c[0] for c in calls[2:]] and all(c[0] == "tick" for c in calls[2:])
    calls.clear()
    worker.run_loop(max_minutes=2, poll_seconds=30, use_git=False, chain=False, clock=clock,
                    sleeper=clock.sleep, dry_run=True)
    assert calls == []
