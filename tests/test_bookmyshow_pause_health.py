"""Supervisor and watchdog during a long shared BookMyShow pause.

A 429 can hold every BookMyShow request for up to a year
(``RETRY_AFTER_MAX``). No check can succeed meanwhile, so ``last_success_at``
stops moving. Before this change both health checks read that as an outage
("monitoring has STOPPED") even with a healthy worker waiting out the pause.

These tests pin the corrected behaviour: a valid, unexpired pause with a
worker run in progress is reported as paused (once per 429), while a dead
worker, a missing, corrupt, unreadable, implausible or long-expired pause,
and a gap that began before the 429 keep the ordinary outage behaviour.
Everything is simulated: GitHub, Firestore, the clock and email.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest

from config import firestore as fs
from monitor import supervisor as sup
from monitor import watchdog, worker
from monitor.ratelimit import COOLDOWN_DOC
from monitor.state import MonitorState
from platforms.request_gate import Cooldown
from tests.test_supervisor import T0, Monitor, World
from tests.test_worker_reads import _monitor, firestore_worker  # noqa: F401

#: The incident shape: a one-day Retry-After met three hours ago.
HIT = T0 - timedelta(hours=3)
INTERVALS = [2, 5, 5, 10, 10]


def pause(*, at=HIT, length=timedelta(days=1)) -> dict:
    return Cooldown(until=at + length, strikes=1, open=True, last_429_at=at,
                    pause_s=length.total_seconds(), reason="HTTP 429 (listing); Retry-After 86400s").to_dict()


@pytest.fixture(autouse=True)
def not_the_alu_watch(monkeypatch):
    monkeypatch.setattr("monitor.failure_alerts.watched", lambda monitor: False)


class HeldWorld(World):
    """``World`` with the shared pause document, its reads counted, and
    issue bodies that can be edited."""

    def __init__(self, *, cooldown=None, last_success=HIT - timedelta(minutes=1), **kwargs):
        monitors = [Monitor(f"m{i}", interval=n) for i, n in enumerate(INTERVALS)]
        super().__init__(monitors=monitors, last_check=last_success, **kwargs)
        self.cooldown_doc = pause() if cooldown is None else cooldown
        self.cooldown_reads = 0
        self.cooldown_error: Exception | None = None

    def cooldown(self):
        self.cooldown_reads += 1
        if self.cooldown_error is not None:
            raise self.cooldown_error
        return self.cooldown_doc

    def api(self, path, *, method="GET", data=None):
        if method == "PATCH" and "body" in (data or {}):
            number = int(path.split("/")[2])
            next(i for i in self.issues if i["number"] == number)["body"] = data["body"]
            return {}
        return super().api(path, method=method, data=data)

    def supervise(self, after_run_id="pred"):
        run_id = self.pred["id"] if after_run_id == "pred" else after_run_id
        return sup.supervise(after_run_id=run_id, api=self.api, read=self.read, notify=self.notify,
                             operator=lambda: "operator@example.com", now=lambda: self.now,
                             sleep=self.sleep, say=self.log.append, cooldown=self.cooldown)

    def running_worker(self):
        return self.add_run(number=1183, status="in_progress", created=self.now - timedelta(minutes=5))

    def titles(self, state="open"):
        return [i["title"] for i in self.issues if i["state"] == state]


def assert_no_outage(world):
    assert sup.OUTAGE_TITLE not in world.titles()
    assert not any("STOPPED" in subject for _, subject in world.mail)
    assert not any("MONITORING HAS STOPPED" in line for line in world.log)


# ── Supervisor ─────────────────────────────────────────────────────────────
def test_handover_during_a_valid_pause_reports_paused_promptly():
    world = HeldWorld()
    world.successor(start_after=timedelta(seconds=40))
    begun = world.now
    outcome = world.supervise()
    assert outcome.verdict == "paused" and outcome.ok and outcome.recoveries == 0
    assert world.now - begun < timedelta(minutes=2)                 # not the 15-minute window
    assert world.dispatches == []
    assert_no_outage(world)
    assert world.titles() == [sup.PAUSE_TITLE]
    body = world.issues[0]["body"]
    assert "UNKNOWN" in body and "not a 'no tickets' result" in body
    assert "stopped" not in body.lower()
    assert [subject for _, subject in world.mail] == [
        f"TicketRadar: BookMyShow has paused checks until {sup.fmt_datetime(HIT + timedelta(days=1))} IST"]
    assert world.cooldown_reads == 1


def test_scheduled_supervisor_during_a_valid_pause_reports_paused():
    world = HeldWorld()
    world.running_worker()
    outcome = world.supervise(after_run_id=None)
    assert outcome.verdict == "paused" and world.dispatches == []
    assert_no_outage(world)
    assert world.titles() == [sup.PAUSE_TITLE] and len(world.mail) == 1
    assert world.cooldown_reads == 1


def test_the_pause_notice_is_sent_once_per_pause():
    world = HeldWorld()
    world.running_worker()
    for _ in range(3):                                    # three scheduled runs, 30 minutes apart
        assert world.supervise(after_run_id=None).verdict == "paused"
        world.sleep(30 * 60)
    assert world.titles() == [sup.PAUSE_TITLE] and len(world.mail) == 1
    assert sum("already announces this pause" in line for line in world.log) == 2
    # Checks resumed, then a later 429 began a new pause: the same notice is
    # updated and one more email goes out.
    for monitor_id in world.states:
        world.states[monitor_id].last_success_at = world.now - timedelta(minutes=40)
    world.cooldown_doc = pause(at=world.now - timedelta(minutes=30))
    assert world.supervise(after_run_id=None).verdict == "paused"
    assert world.titles() == [sup.PAUSE_TITLE] and len(world.mail) == 2
    assert world.cooldown_doc["last_429_at"] in world.issues[0]["body"]


def test_a_refusal_that_ends_a_pause_is_news_and_is_not_called_a_429():
    """The 429's notice said that checks resume by themselves."""
    from platforms.request_gate import after_429

    world = HeldWorld()
    world.running_worker()
    world.supervise(after_run_id=None)
    met = world.now + timedelta(minutes=1)
    refused = after_429(Cooldown.parse(pause()), met, None, "HTTP 403, refused by BookMyShow")
    assert refused.hold_started_at == HIT                            # one unbroken hold
    world.cooldown_doc = refused.to_dict()
    for _ in range(3):
        world.sleep(30 * 60)
        assert world.supervise(after_run_id=None).verdict == "paused"
    [notice] = world.issues
    assert len(world.mail) == 2 and "refused" in world.mail[1][0 if "refused" in world.mail[1][0] else 1]
    assert "429" not in notice["title"] + notice["body"] and "nothing starts again by itself" in notice["body"]


def test_no_pause_email_when_the_notice_cannot_be_recorded():
    """Without the issue nothing could stop the next run repeating the email."""
    world = HeldWorld()
    world.running_worker()
    world.fail_issues = True
    assert world.supervise(after_run_id=None).verdict == "paused"
    assert world.mail == [] and any("no email sent" in line for line in world.log)


def test_checks_resuming_close_the_pause_notice_quietly():
    world = HeldWorld()
    world.running_worker()
    world.supervise(after_run_id=None)
    for monitor in world.monitors:
        world.check(monitor.id)
    assert world.supervise(after_run_id=None).verdict == "healthy"
    assert world.titles() == [] and world.titles("closed") == [sup.PAUSE_TITLE]
    assert len(world.mail) == 1                                       # only the pause notice


def test_dead_worker_during_a_pause_is_still_recovered():
    """No worker queued or running: recovery dispatch works as before; the
    recovered worker waiting out the pause is then reported as paused."""
    world = HeldWorld()

    def dispatched():
        run = world.add_run(number=1190, status="queued")
        world.at(timedelta(seconds=40), lambda: run.update(status="in_progress"))
    world.on_dispatch = dispatched
    outcome = world.supervise(after_run_id=None)
    assert outcome.recoveries == 1 and len(world.dispatches) == 1
    assert outcome.verdict == "paused"
    assert_no_outage(world)


def test_dead_worker_during_a_pause_that_cannot_be_recovered_is_an_outage():
    world = HeldWorld()

    def dead_on_arrival():
        run = world.add_run(number=1190 + len(world.dispatches), status="queued")
        world.at(timedelta(minutes=1), lambda: run.update(status="completed", conclusion="startup_failure"))
    world.on_dispatch = dead_on_arrival
    outcome = world.supervise(after_run_id=None)
    assert outcome.verdict == "outage" and outcome.recoveries == sup.MAX_RECOVERIES
    assert sup.OUTAGE_TITLE in world.titles() and sup.PAUSE_TITLE not in world.titles()


@pytest.mark.parametrize("case", ["missing", "corrupt", "unreadable", "expired", "implausible", "not_open"])
@pytest.mark.parametrize("handover", [False, True])
def test_without_a_valid_pause_the_outage_behaviour_is_unchanged(case, handover):
    docs = {
        "missing": None,
        "corrupt": {"until": 5, "open": True},
        "unreadable": pause(),
        # Ended long enough ago for every interval's grace (max 30 minutes here).
        "expired": pause(at=T0 - timedelta(days=1, hours=2)),
        # Longer than the gate's one-year cap: not something the gate wrote.
        "implausible": pause(length=timedelta(days=400)),
        "not_open": {**pause(), "open": False},
    }
    world = HeldWorld(cooldown=docs[case] if docs[case] is not None else {})
    if case == "missing":
        world.cooldown_doc = None
    if case == "unreadable":
        world.cooldown_error = OSError("fixture Firestore down")
    if case == "expired":
        for monitor_id in world.states:                    # last success just before that 429
            world.states[monitor_id].last_success_at = T0 - timedelta(days=1, hours=2, minutes=1)
    if handover:
        world.successor(start_after=timedelta(seconds=40))
    else:
        world.running_worker()
    outcome = world.supervise(after_run_id="pred" if handover else None)
    assert outcome.verdict == "outage"
    assert sup.OUTAGE_TITLE in world.titles() and sup.PAUSE_TITLE not in world.titles()
    assert any("STOPPED" in subject for _, subject in world.mail)
    assert world.cooldown_reads >= 1
    # Re-read at most every HOLD_REREAD while it explains nothing.
    assert world.cooldown_reads <= sup.MAX_SUPERVISE // sup.HOLD_REREAD + 1


def test_a_gap_that_began_before_the_429_is_not_hidden():
    world = HeldWorld(last_success=HIT - timedelta(hours=5))
    world.running_worker()
    assert world.supervise(after_run_id=None).verdict == "outage"
    assert sup.OUTAGE_TITLE in world.titles()


def test_after_the_pause_ends_a_grace_period_then_normal_alerting():
    # Ended five minutes ago: every monitor is within its grace for a first check.
    world = HeldWorld(cooldown=pause(at=T0 - timedelta(days=1)))
    for monitor_id in world.states:
        world.states[monitor_id].last_success_at = T0 - timedelta(days=1, minutes=1)
    world.now = T0 + timedelta(minutes=5)
    world.running_worker()
    assert world.supervise(after_run_id=None).verdict == "paused"
    assert world.mail == [] and world.issues == []                # an ended pause is not announced
    # Forty minutes after it ended nothing has checked: the 10-minute monitors'
    # 30-minute grace is over and the ordinary outage follows.
    world.now = T0 + timedelta(minutes=40)
    assert world.supervise(after_run_id=None).verdict == "outage"
    assert sup.OUTAGE_TITLE in world.titles()


def test_unreadable_monitor_records_are_never_excused_by_a_pause():
    world = HeldWorld()
    world.running_worker()
    world.unknown = {"broken"}
    assert world.supervise(after_run_id=None).verdict == "outage"


def test_without_a_reader_nothing_changes():
    """``cooldown=None`` (the default) never reads it: the old behaviour."""
    world = HeldWorld()
    world.running_worker()
    outcome = sup.supervise(after_run_id=None, api=world.api, read=world.read, notify=world.notify,
                            operator=lambda: "operator@example.com", now=lambda: world.now,
                            sleep=world.sleep, say=world.log.append)
    assert outcome.verdict == "outage" and world.cooldown_reads == 0


# ── Watchdog ───────────────────────────────────────────────────────────────
class WatchGitHub:
    def __init__(self, status="in_progress"):
        self.runs = [{"status": status, "conclusion": None}]
        self.issue = None

    def __call__(self, path, *, method="GET", data=None):
        if path.startswith("/actions/"):
            return {"workflow_runs": self.runs}
        if method == "GET" and path.startswith("/issues?"):
            return [dict(self.issue)] if self.issue else []
        if method == "GET" and "/comments?" in path:
            return []
        if method == "GET":
            return dict(self.issue)
        if method == "POST":
            self.issue = {"number": 7, "title": data["title"], "body": data["body"],
                          "user": {"login": watchdog.ISSUE_BOT}}
        else:
            self.issue.update(data)
        return dict(self.issue)


def watch(*, cooldown, at=T0, status="in_progress", last_check=HIT - timedelta(minutes=1)):
    monitors = [Monitor(f"m{i}", interval=n) for i, n in enumerate(INTERVALS)]
    states = {m.id: SimpleNamespace(last_check_at=last_check, last_success_at=last_check,
                                    consecutive_errors=0) for m in monitors}
    github, outbox, log, reads = WatchGitHub(status), [], [], []

    def read_cooldown():
        reads.append(1)
        if isinstance(cooldown, Exception):
            raise cooldown
        return cooldown

    ok = watchdog.run(read=lambda: (monitors, states, set()), api=github, at=at,
                      send=lambda subject, text: outbox.append(subject), say=log.append,
                      sleep=lambda _s: None, census=lambda: {}, cooldown=read_cooldown)
    return SimpleNamespace(ok=ok, outbox=outbox, log=log, reads=len(reads), github=github)


def test_watchdog_during_a_valid_pause_is_quiet():
    result = watch(cooldown=pause())
    assert result.ok and result.outbox == [] and result.github.issue is None
    assert result.reads == 1
    assert any("paused by BookMyShow" in line and "not an outage" in line for line in result.log)


def test_watchdog_dead_worker_during_a_pause_alerts():
    result = watch(cooldown=pause(), status="completed")
    assert result.outbox == ["TicketRadar monitoring is interrupted"]
    assert result.reads == 0                              # no running worker: the pause is not even read


@pytest.mark.parametrize("cooldown", [None, {"until": "garbage", "open": True}, OSError("down"),
                                      pause(at=T0 - timedelta(days=2)), pause(length=timedelta(days=400))],
                         ids=["missing", "corrupt", "unreadable", "expired", "implausible"])
def test_watchdog_without_a_valid_pause_alerts_as_before(cooldown):
    result = watch(cooldown=cooldown)
    assert result.outbox == ["TicketRadar monitoring is interrupted"]


def test_watchdog_after_the_pause_ends_grace_then_alert():
    ended = pause(at=T0 - timedelta(days=1))
    last = T0 - timedelta(days=1, minutes=1)
    assert watch(cooldown=ended, at=T0 + timedelta(minutes=15), last_check=last).outbox == []
    assert watch(cooldown=ended, at=T0 + timedelta(minutes=40), last_check=last).outbox == [
        "TicketRadar monitoring is interrupted"]


def test_watchdog_gap_before_the_429_is_not_hidden():
    assert watch(cooldown=pause(), last_check=HIT - timedelta(hours=2)).outbox == [
        "TicketRadar monitoring is interrupted"]


# ── Firestore read counts (counting fake, real readers) ─────────────────────
def _fleet(w, *, success_at):
    for i, interval in enumerate(INTERVALS):
        monitor = _monitor(f"Pause {i}", until=w.now + timedelta(days=2), interval=interval)
        monitor.created_at = w.now - timedelta(days=10)
        w.docs.setdefault("monitors", {})[monitor.id] = monitor.to_dict()
        w.docs.setdefault("monitor_state", {})[monitor.id] = {
            **MonitorState(check_count=1, last_check_at=success_at, last_success_at=success_at).to_dict(),
            fs.OWNER: monitor.owner_uid}


def _github(now):
    def api(path, *, method="GET", data=None):
        if path.startswith("/actions/runs/"):
            return {"status": "completed", "updated_at": (now - timedelta(minutes=1)).isoformat(),
                    "run_number": 1}
        if path.startswith("/actions/workflows/"):
            return {"workflow_runs": [{"id": 9, "run_number": 2, "status": "in_progress", "conclusion": None,
                                       "created_at": now.isoformat()}]}
        if path.startswith("/issues?"):
            return []
        if path == "/issues" and method == "POST":
            return {"number": 1}
        raise AssertionError(f"unexpected {method} {path}")
    return api


def _reads(w):
    return sum(max(1, n) for _, n, _ in w.queries()) + w.gets() + w.transaction_reads()


def _cooldown_reads(w):
    return sum(path == f"/worker_runtime/{COOLDOWN_DOC}" for path in w.get_paths())


@pytest.mark.parametrize("held", [False, True])
@pytest.mark.parametrize("who", ["handover", "scheduled", "watchdog"])
def test_snapshot_read_counts(firestore_worker, monkeypatch, held, who):
    w = firestore_worker
    monkeypatch.setattr(worker, "require_worker_backend", lambda **_kwargs: "firestore")
    hit = w.now - timedelta(hours=3)
    _fleet(w, success_at=(hit - timedelta(minutes=1)) if held else (w.now - timedelta(minutes=1)))
    w.docs.setdefault("worker_runtime", {})[COOLDOWN_DOC] = pause(at=hit)
    w.reset()
    if who == "watchdog":
        outbox = []
        assert watchdog.run(read=lambda: watchdog._read_store(w.now), api=_github(w.now), at=w.now,
                            send=lambda s, t: outbox.append(s), say=lambda _m: None, sleep=lambda _s: None,
                            census=lambda: {}, cooldown=watchdog._read_cooldown)
        assert outbox == []
        expected = 10 + held
    else:
        outcome = sup.supervise(after_run_id=1 if who == "handover" else None, api=_github(w.now),
                                read=lambda: watchdog._read_store(w.now), notify=lambda *_a: None,
                                operator=lambda: "", now=lambda: w.now, sleep=lambda _s: None,
                                say=lambda _m: None, cooldown=watchdog._read_cooldown)
        assert outcome.verdict == ("paused" if held else "healthy")
        # The scheduled run's first snapshot decides it is stale; the loop reads again.
        expected = {("handover", False): 10, ("handover", True): 11,
                    ("scheduled", False): 10, ("scheduled", True): 21}[(who, held)]
    assert _reads(w) == expected
    assert _cooldown_reads(w) == int(held)
    assert w.writes() == 0                                       # read-only on Firestore


@pytest.mark.parametrize(("who", "expected"), [("handover", 290), ("scheduled", 20)])
def test_without_the_pause_reader_a_held_snapshot_is_an_outage(firestore_worker, monkeypatch, who, expected):
    """The behaviour before this change, measured on the same fake: the
    handover polls until its 15-minute window ends (29 snapshots here: the
    supervised run ended a minute before it started) and both paths
    end in a false outage."""
    w = firestore_worker
    monkeypatch.setattr(worker, "require_worker_backend", lambda **_kwargs: "firestore")
    hit = w.now - timedelta(hours=3)
    _fleet(w, success_at=hit - timedelta(minutes=1))
    w.docs.setdefault("worker_runtime", {})[COOLDOWN_DOC] = pause(at=hit)
    w.reset()
    clock = SimpleNamespace(now=w.now)

    def sleep(seconds):
        clock.now += timedelta(seconds=seconds)

    outcome = sup.supervise(after_run_id=1 if who == "handover" else None, api=_github(w.now),
                            read=lambda: watchdog._read_store(clock.now), notify=lambda *_a: None,
                            operator=lambda: "", now=lambda: clock.now, sleep=sleep, say=lambda _m: None)
    assert outcome.verdict == "outage"
    assert _reads(w) == expected and _cooldown_reads(w) == 0 and w.writes() == 0


# ── Review corrections ────────────────────────────────────────────────────
#: Parseable records that request_gate.after_429 could never have written.
INCONSISTENT = {
    "strikes_missing": {k: v for k, v in pause().items() if k != "strikes"},
    "strikes_zero": {**pause(), "strikes": 0},
    "pause_s_missing": {k: v for k, v in pause().items() if k != "pause_s"},
    "pause_s_zero": {**pause(), "pause_s": 0.0},
    "pause_s_below_minimum": {**pause(), "pause_s": 5.0},
    "until_before_429": {**pause(), "until": (HIT - timedelta(minutes=1)).isoformat()},
    "until_equals_429": {**pause(), "until": HIT.isoformat()},
    "until_beyond_pause_s": {**pause(), "pause_s": 3600.0},
    "only_open_and_until": {"open": True, "until": (HIT + timedelta(days=1)).isoformat(),
                            "last_429_at": HIT.isoformat()},
}


#: Records the parser itself now refuses (an open episode missing what
#: after_429 always writes); the rest parse and are caught by the health
#: checks' own consistency rule.
REFUSED_AT_PARSE = {"strikes_missing", "strikes_zero", "pause_s_missing", "pause_s_zero",
                    "until_before_429", "until_equals_429", "only_open_and_until"}


def test_inconsistent_records_are_refused_at_parse_or_by_the_health_rule():
    from platforms.request_gate import CorruptState

    for name, raw in INCONSISTENT.items():
        if name in REFUSED_AT_PARSE:
            with pytest.raises(CorruptState):
                Cooldown.parse(raw)
        else:
            assert watchdog._hold_inconsistency(Cooldown.parse(raw), T0) is not None, name


@pytest.mark.parametrize("case", sorted(INCONSISTENT))
def test_an_inconsistent_pause_record_never_hides_an_outage(case):
    world = HeldWorld(cooldown=INCONSISTENT[case])
    world.running_worker()
    assert world.supervise(after_run_id=None).verdict == "outage"
    assert sup.OUTAGE_TITLE in world.titles() and sup.PAUSE_TITLE not in world.titles()
    assert any("inconsistent" in line or "could not read the shared BookMyShow pause" in line
               for line in world.log)
    result = watch(cooldown=INCONSISTENT[case])
    assert result.outbox == ["TicketRadar monitoring is interrupted"]


def test_the_gate_s_own_records_are_consistent():
    """Every phase the gate writes for an open episode passes validation:
    the 429 itself (Retry-After and backoff), a second strike, the probe
    and the ramp."""
    from platforms import request_gate as rg

    at = T0
    records = [rg.after_429(Cooldown(), HIT, 86_400.0), rg.after_429(Cooldown(), HIT, None),
               rg.after_429(rg.after_429(Cooldown(), HIT, None), HIT + timedelta(seconds=30), 600.0),
               rg.after_429(Cooldown(), HIT, 30.0)]
    probe = rg.decide(rg.after_429(Cooldown(), HIT, 60.0), HIT + timedelta(minutes=2), "w").new
    records += [probe, rg.after_answer(probe, HIT + timedelta(minutes=2, seconds=5), "w")]
    for record in records:
        assert watchdog._hold_inconsistency(Cooldown.parse(record.to_dict()), at) is None, record


def _with_notice(world):
    """A pause notice opened by an earlier paused run."""
    world.running_worker()
    assert world.supervise(after_run_id=None).verdict == "paused"
    assert world.titles() == [sup.PAUSE_TITLE]


@pytest.mark.parametrize("how", ["stopped", "expired", "inactive"])
def test_no_running_monitor_closes_the_notice_without_claiming_checks_resumed(how):
    world = HeldWorld()
    _with_notice(world)
    real = _monitor("Gone", until=world.now + timedelta(days=1), interval=5)
    real.created_at = world.now - timedelta(days=10)
    if how == "stopped":
        real.stop(world.now - timedelta(minutes=5))
    elif how == "expired":
        real.expire(world.now - timedelta(minutes=5))
    else:                                      # still ACTIVE, but past its end time
        real.monitor_until = world.now - timedelta(minutes=5)
    assert not real.is_running(world.now)
    world.monitors, world.states = [real], {}
    assert world.supervise(after_run_id=None).verdict == "idle"
    assert world.titles() == [] and world.titles("closed") == [sup.PAUSE_TITLE]
    closing = world.comments[-1][1]
    assert "does not mean checks resumed" in closing and "running again" not in closing
    assert len(world.mail) == 1                                       # only the pause notice


def test_a_healthy_snapshot_without_a_check_after_the_429_keeps_the_notice_open():
    """'Not stale' alone is no evidence: successes from before the 429 can
    still be inside the stale limit."""
    world = HeldWorld()
    _with_notice(world)
    for monitor_id in world.states:
        world.states[monitor_id].last_success_at = HIT - timedelta(seconds=30)   # before the 429
    world.now = HIT + timedelta(minutes=5)                                        # recent enough
    assert world.supervise(after_run_id=None).verdict == "healthy"
    assert world.titles() == [sup.PAUSE_TITLE]
    assert any("kept open" in line for line in world.log)


def test_a_check_after_the_429_closes_the_notice_as_resumed():
    world = HeldWorld()
    _with_notice(world)
    for monitor in world.monitors:
        world.check(monitor.id)
    assert world.supervise(after_run_id=None).verdict == "healthy"
    assert world.titles("closed") == [sup.PAUSE_TITLE]
    assert "checks are running again" in world.comments[-1][1]


@pytest.mark.parametrize("listing", ["not_a_list", "too_many"])
def test_no_pause_email_unless_the_open_issues_were_listed_with_certainty(listing):
    """A malformed or truncated listing must not read as 'no notice yet':
    that would send a new notice and email on every run."""
    world = HeldWorld()
    world.running_worker()
    real_api = world.api

    def api(path, *, method="GET", data=None):
        if path.startswith("/issues?state=open"):
            if listing == "not_a_list":
                return {"message": "Server Error"}
            return [{"number": 9000 + i, "title": "other", "user": {"login": "someone"}} for i in range(100)]
        return real_api(path, method=method, data=data)
    world.api = api
    for _ in range(3):
        assert world.supervise(after_run_id=None).verdict == "paused"
        world.sleep(30 * 60)
    assert world.mail == [] and world.issues == []
    assert sum("no email sent" in line for line in world.log) == 3


def test_a_dead_worker_outage_costs_a_bounded_number_of_reads(firestore_worker, monkeypatch, capsys):
    """A real outage, measured: the scheduled supervisor finds stale monitors,
    no worker runs, both recovery dispatches die on arrival. It polls until
    the second recovery's window passes, then alerts — bounded, not a loop."""
    w = firestore_worker
    monkeypatch.setattr(worker, "require_worker_backend", lambda **_kwargs: "firestore")
    _fleet(w, success_at=w.now - timedelta(hours=2))
    w.reset()
    clock = SimpleNamespace(now=w.now)
    runs = []

    def sleep(seconds):
        clock.now += timedelta(seconds=seconds)

    def api(path, *, method="GET", data=None):
        if path.endswith("/dispatches"):
            runs.insert(0, {"id": 100 + len(runs), "run_number": 50 + len(runs), "status": "completed",
                            "conclusion": "startup_failure", "created_at": clock.now.isoformat()})
            return None
        if path.startswith("/actions/workflows/"):
            return {"state": "active", "workflow_runs": [dict(r) for r in runs]}
        if path.startswith("/issues?"):
            return []
        if path == "/issues" and method == "POST":
            return {"number": 1}
        raise AssertionError(f"unexpected {method} {path}")

    outcome = sup.supervise(after_run_id=None, api=api, read=lambda: watchdog._read_store(clock.now),
                            notify=lambda *_a: None, operator=lambda: "", now=lambda: clock.now, sleep=sleep,
                            say=lambda _m: None, cooldown=watchdog._read_cooldown)
    with capsys.disabled():
        print(f"OUTAGE_CAPACITY scheduled reads={_reads(w)} cooldown_reads={_cooldown_reads(w)} "
              f"minutes={(clock.now - w.now).total_seconds() / 60:.1f} dispatches={len(runs)}")
    assert outcome.verdict == "outage" and outcome.recoveries == sup.MAX_RECOVERIES
    assert _reads(w) == 220 and w.writes() == 0      # 22 snapshots over ten minutes


@pytest.mark.parametrize("how", ["stopped", "expired", "inactive"])
def test_an_outage_issue_with_no_running_monitor_is_closed_without_a_recovery_email(how):
    world = HeldWorld()
    world.issues.append({"number": 7, "title": sup.OUTAGE_TITLE, "body": "outage", "state": "open",
                         "user": {"login": sup.ISSUE_BOT}})
    real = _monitor("Gone", until=world.now + timedelta(days=1), interval=5)
    if how == "stopped":
        real.stop(world.now - timedelta(minutes=5))
    elif how == "expired":
        real.expire(world.now - timedelta(minutes=5))
    else:
        real.monitor_until = world.now - timedelta(minutes=5)
    world.monitors, world.states = [real], {}
    assert world.supervise(after_run_id=None).verdict == "idle"
    assert world.titles() == [] and world.mail == []
    closing = world.comments[-1][1]
    assert "does not mean checks resumed" in closing and "checking BookMyShow again" not in closing
