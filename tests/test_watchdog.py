"""Offline tests for watchdog observation, durable episodes and delivery faults."""

from __future__ import annotations

import json
import urllib.error
from datetime import timedelta
from pathlib import Path

import pytest
import yaml

from config import firestore as fs
from monitor import watchdog
from monitor.models import MonitorStatus
from monitor.state import MonitorState
from notifications.email import DeliveryUncertain

ROOT = Path(__file__).resolve().parents[1]


class GitHub:
    def __init__(self):
        self.issue = None
        self.worker_runs = []
        self.fail_read = None
        self.fail_write = None
        self.writes = []

    def __call__(self, path, *, method="GET", data=None):
        if method == "GET":
            if self.fail_read and self.fail_read in path:
                raise urllib.error.HTTPError("https://api.github.com", 429, "rate limited", {}, None)
            if path.startswith("/actions/"):
                assert watchdog.WORKER_WORKFLOW in path
                return {"workflow_runs": self.worker_runs}
            if path.startswith("/issues?"):
                return [self.issue.copy()] if self.issue else []
            assert path == "/issues/7" and self.issue
            return self.issue.copy()

        if method == "POST":
            assert path == "/issues" and self.issue is None
            self.issue = {"number": 7, "title": data["title"], "body": data["body"],
                          "user": {"login": watchdog.ISSUE_BOT}}
        else:
            assert method == "PATCH" and path == "/issues/7"
            assert self.issue is not None
            if self.fail_write and self.fail_write(watchdog._episode_from_body(data["body"])):
                raise OSError("write failed")
            self.issue.update(data)
        self.writes.append(method)
        return self.issue.copy()

    @property
    def episode(self):
        return watchdog._episode_from_body(self.issue["body"]) if self.issue else None

    def set_delivery(self, kind, state):
        from dataclasses import replace

        store = watchdog.IssueStore(self)
        store.load()
        store.save(replace(self.episode, **{kind: state}))


class Fleet:
    def __init__(self, monitor, at):
        self.at = at
        self.monitor = monitor
        self.monitors = [monitor]
        self.states = {monitor.id: MonitorState()}
        self.success(at - timedelta(minutes=2))
        self.error = None
        self.github = GitHub()
        self.outbox = []
        self.log = []

    @property
    def state(self):
        return self.states[self.monitor.id]

    def success(self, at):
        self.state.last_success_at = self.state.last_check_at = at

    def stale(self):
        self.success(self.at - timedelta(minutes=25))

    def read(self):
        if self.error:
            raise self.error
        return self.monitors, self.states

    def run(self, *, send=None, at=None):
        return watchdog.run(read=self.read, api=self.github, at=at or self.at,
                            send=send or (lambda subject, text: self.outbox.append((subject, text))),
                            say=self.log.append)


@pytest.fixture
def fleet(make_monitor, at, monkeypatch):
    import notifications.email as email

    def unexpected_send(*args, **kwargs):
        pytest.fail("real SMTP must not be used in these tests")

    monkeypatch.setattr(email, "send_email", unexpected_send)
    monitor = make_monitor(interval=5, until=at + timedelta(days=1))
    monitor.created_at = at - timedelta(days=2)
    return Fleet(monitor, at)


def test_healthy_no_ticket_checks_are_quiet_even_if_no_worker_history(fleet):
    assert fleet.run()
    assert fleet.outbox == [] and fleet.github.writes == []


@pytest.mark.parametrize("status,conclusion",
                         [("queued", None), ("completed", "success"),
                          ("completed", "cancelled"), ("completed", "failure"),
                          ("in_progress", None), ("waiting", None)])
def test_worker_state_is_diagnostic_and_staleness_decides(fleet, status, conclusion):
    fleet.github.worker_runs = [{"status": status, "conclusion": conclusion}]
    fleet.success(fleet.at - timedelta(minutes=20))
    assert fleet.run() and not fleet.outbox
    fleet.stale()
    assert fleet.run()
    assert len(fleet.outbox) == 1
    assert status in fleet.log[-2] or (conclusion and conclusion in fleet.log[-2])


@pytest.mark.parametrize("minutes,threshold", [(5, 20), (10, 30), (15, 45), (30, 90)])
def test_threshold(minutes, threshold):
    assert watchdog.stale_after(minutes) == timedelta(minutes=threshold)


def test_never_started_worker_is_detected_after_monitor_grace(fleet):
    fleet.states.clear()
    assert fleet.run()
    assert fleet.github.episode.outage == "confirmed"
    assert "worker=no_runs" in fleet.log[0]


def test_429_updates_attempts_without_outage_or_private_output(fleet):
    fleet.state.last_success_at = fleet.at - timedelta(hours=2)
    fleet.state.consecutive_errors = 5
    fleet.state.last_error = "HTTP 429 confidential provider error"
    assert fleet.run() and not fleet.outbox
    log = "\n".join(fleet.log)
    assert "failed_checks=1" in log and "confidential" not in log


def test_confirmed_outage_survives_failed_cancelled_and_missing_watchdog_runs(fleet):
    fleet.stale()
    assert fleet.run()
    prior = fleet.github.episode
    writes = list(fleet.github.writes)
    # Each invocation creates a new store client. It has no watchdog run history.
    assert fleet.run(at=fleet.at + timedelta(hours=3))
    assert fleet.github.episode == prior and fleet.github.writes == writes
    assert len(fleet.outbox) == 1
    fleet.success(fleet.at + timedelta(hours=3, minutes=4))
    assert fleet.run(at=fleet.at + timedelta(hours=3, minutes=5))
    assert fleet.github.episode.phase == "recovered"
    assert fleet.github.episode.recovery == "confirmed"
    assert fleet.run(at=fleet.at + timedelta(hours=3, minutes=6))
    assert len(fleet.outbox) == 2
    assert fleet.run(at=fleet.at + timedelta(hours=4))
    assert len(fleet.outbox) == 3 and fleet.github.episode.started != prior.started


@pytest.mark.parametrize("path", ["/issues?", "/issues/7", "/actions/"])
def test_api_error_during_recovery_keeps_confirmed_state(fleet, path):
    fleet.stale()
    assert fleet.run()
    original = fleet.github.episode
    fleet.success(fleet.at + timedelta(minutes=1))
    fleet.github.fail_read = path
    assert not fleet.run(at=fleet.at + timedelta(minutes=2))
    assert fleet.github.episode == original and len(fleet.outbox) == 1
    fleet.github.fail_read = None
    assert fleet.run(at=fleet.at + timedelta(minutes=3))
    assert len(fleet.outbox) == 2


def test_unknown_issue_list_or_duplicate_record_blocks_send(fleet):
    fleet.stale()
    gh = fleet.github
    for result in (None, {}, [None]):
        api = lambda path, **kwargs: result
        assert not watchdog.run(read=fleet.read, api=api, at=fleet.at,
                                send=lambda *args: pytest.fail("SMTP"), say=fleet.log.append)
    assert fleet.run()
    api = lambda path, **kwargs: [gh.issue, gh.issue]
    assert not watchdog.run(read=fleet.read, api=api, at=fleet.at,
                            send=lambda *args: pytest.fail("SMTP"), say=fleet.log.append)


def test_corrupt_or_missing_episode_body_cannot_clear_the_alert(fleet):
    fleet.stale()
    assert fleet.run()
    fleet.github.issue["body"] = "invalid"
    assert not fleet.run()
    assert len(fleet.outbox) == 1


@pytest.mark.parametrize("status,reason", [(503, "store_unavailable"), (403, "credentials_refused")])
def test_firestore_failure_creates_an_outage_and_cannot_clear_it(fleet, status, reason):
    fleet.error = fs.FirestoreError("private failure details", status)
    assert fleet.run()
    episode = fleet.github.episode
    assert episode.reason == reason and episode.outage == "confirmed"
    assert fleet.run()
    assert fleet.github.episode == episode and len(fleet.outbox) == 1
    fleet.error = None
    assert fleet.run(at=fleet.at + timedelta(minutes=1))
    assert len(fleet.outbox) == 1
    fleet.success(fleet.at + timedelta(minutes=2))
    assert fleet.run(at=fleet.at + timedelta(minutes=3))
    assert len(fleet.outbox) == 2 and fleet.github.episode.phase == "recovered"
    assert "private failure details" not in "\n".join(fleet.log)


def test_malformed_firestore_snapshot_leaves_existing_episode_untouched(fleet):
    fleet.stale()
    assert fleet.run()
    original = fleet.github.episode
    fleet.error = watchdog.StateUnavailable("invalid snapshot")
    assert not fleet.run()
    assert fleet.github.episode == original


@pytest.mark.parametrize("reason", ["stopped", "expired", "deleted", "replaced"])
def test_last_affected_monitor_leaving_closes_without_recovery(fleet, reason, make_monitor):
    fleet.stale()
    assert fleet.run()
    if reason == "stopped":
        fleet.monitor.status = MonitorStatus.STOPPED
    elif reason == "expired":
        fleet.monitor.monitor_until = fleet.at
    elif reason == "deleted":
        fleet.monitors.clear()
    else:
        fresh = make_monitor(interval=5, until=fleet.at + timedelta(days=1))
        fresh.id = "aabbcc112233"
        fresh.created_at = fleet.at + timedelta(minutes=1)
        fleet.monitors = [fresh]
    assert fleet.run(at=fleet.at + timedelta(minutes=2))
    assert fleet.github.episode.phase == "ended"
    assert len(fleet.outbox) == 1


def test_new_monitor_and_failed_attempt_do_not_supply_recovery(fleet, make_monitor):
    fleet.stale()
    assert fleet.run()
    fresh = make_monitor(interval=5, until=fleet.at + timedelta(days=1))
    fresh.id = "aabbcc112233"
    fresh.created_at = fleet.at + timedelta(minutes=1)
    fleet.monitors.append(fresh)
    fleet.states[fresh.id] = MonitorState(last_success_at=fleet.at + timedelta(minutes=2),
                                          last_check_at=fleet.at + timedelta(minutes=2))
    fleet.state.last_check_at = fleet.at + timedelta(minutes=2)
    fleet.state.consecutive_errors = 3
    assert fleet.run(at=fleet.at + timedelta(minutes=3))
    assert fleet.github.episode.phase == "active" and len(fleet.outbox) == 1
    fleet.success(fleet.at + timedelta(minutes=4))
    assert fleet.run(at=fleet.at + timedelta(minutes=5))
    assert fleet.github.episode.phase == "recovered" and len(fleet.outbox) == 2


def test_definite_email_failures_retry_outage_and_recovery(fleet):
    def refuse(*args):
        raise OSError("private SMTP error")

    fleet.stale()
    assert not fleet.run(send=refuse) and fleet.github.episode.outage == "pending"
    assert fleet.run() and fleet.github.episode.outage == "confirmed"
    fleet.success(fleet.at + timedelta(minutes=1))
    assert not fleet.run(at=fleet.at + timedelta(minutes=2), send=refuse)
    assert fleet.github.episode.recovery == "pending"
    assert fleet.run(at=fleet.at + timedelta(minutes=3))
    assert fleet.github.episode.recovery == "confirmed"
    assert len(fleet.outbox) == 2 and "private SMTP error" not in "\n".join(fleet.log)


@pytest.mark.parametrize("notification", ["outage", "recovery"])
@pytest.mark.parametrize("fault", ["smtp_ambiguous", "runner_cancelled", "confirmation_lost"])
def test_uncertain_delivery_remains_distinct_and_requires_reconciliation(fleet, notification, fault):
    fleet.stale()
    at = fleet.at
    if notification == "recovery":
        assert fleet.run()
        at += timedelta(minutes=2)
        fleet.success(at - timedelta(minutes=1))
    baseline = len(fleet.outbox)

    def send(subject, body):
        assert getattr(fleet.github.episode, notification) == "sending"
        fleet.outbox.append((subject, body))
        if fault == "smtp_ambiguous":
            raise DeliveryUncertain("response lost")
        if fault == "runner_cancelled":
            raise KeyboardInterrupt

    if fault == "runner_cancelled":
        with pytest.raises(KeyboardInterrupt):
            fleet.run(at=at, send=send)
    else:
        if fault == "confirmation_lost":
            fleet.github.fail_write = lambda e: getattr(e, notification) == "confirmed"
        assert not fleet.run(at=at, send=send)
        fleet.github.fail_write = None
    assert not fleet.run(at=at)
    assert len(fleet.outbox) == baseline + 1
    assert getattr(fleet.github.episode, notification) == "uncertain"
    assert "acceptance is uncertain" in fleet.log[-1]
    fleet.github.set_delivery(notification, "confirmed")
    assert fleet.run(at=at)
    assert len(fleet.outbox) == baseline + 1
    if notification == "recovery":
        assert fleet.github.episode.phase == "recovered"
        assert fleet.run(at=at + timedelta(hours=1))
        assert len(fleet.outbox) == baseline + 2


def test_github_write_failure_before_send_cannot_send_email(fleet):
    fleet.stale()
    fleet.github.fail_write = lambda e: e.outage == "sending"
    assert not fleet.run()
    assert fleet.outbox == [] and fleet.github.episode.outage == "pending"


def test_operator_can_authorize_retry_after_mailbox_check(fleet):
    fleet.stale()

    def uncertain(*_):
        raise DeliveryUncertain("response lost")

    assert not fleet.run(send=uncertain)
    fleet.github.set_delivery("outage", "pending")
    assert fleet.run() and len(fleet.outbox) == 1


def test_durable_record_and_logs_contain_no_raw_monitor_data(fleet):
    fleet.stale()
    assert fleet.run()
    content = json.dumps(fleet.github.issue) + "\n".join(fleet.log)
    assert fleet.monitor.id not in content
    assert fleet.monitor.movie.title not in content
    assert all(target.venue_name not in content and target.fmt not in content
               for target in fleet.monitor.targets)


def test_workflow_schedule_permissions_and_timeout():
    doc = yaml.safe_load((ROOT / ".github/workflows/monitor-watchdog.yml").read_text(encoding="utf-8"))
    on = doc[True]
    assert set(on) == {"schedule", "workflow_dispatch"} and on["schedule"] == [{"cron": "11,41 * * * *"}]
    assert doc["concurrency"] == {"group": "monitor-watchdog", "cancel-in-progress": False}
    assert doc["permissions"] == {"contents": "read", "actions": "read", "issues": "write"}
    [job] = doc["jobs"].values()
    assert job["timeout-minutes"] == 5 and job["environment"] == "production"
    assert job["steps"][-1]["run"] == "python -m monitor.watchdog"


def test_real_reads_use_the_worker_store_without_provider_calls_or_writes(monkeypatch, at):
    from monitor import state
    from monitor import worker
    from tests.test_expedited_dolby_discovery import BookMyShow, VersionedFirestore, tick, watch

    service = VersionedFirestore()
    client = fs.FirestoreClient("p", lambda: "worker-token", transport=service)
    store = state._FirestoreStore(client, uid=None)
    monkeypatch.setattr(state, "_backend", lambda: store)
    monkeypatch.setattr(fs, "_sleep", lambda _s: None)
    monkeypatch.setattr(worker, "require_worker_backend", lambda **k: "firestore")
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    stopped = watch(at, interval=10)
    stopped.status = MonitorStatus.STOPPED
    store.save_monitors([allu, stopped], mirror=False)
    tick(at)
    bms.tick_counts()

    def forbid(*args, **kwargs):
        pytest.fail("watchdog attempted a Firestore write")

    monkeypatch.setattr(client, "commit", forbid)
    monkeypatch.setattr(client, "set", forbid)
    gets = []
    real_get = client.get
    monkeypatch.setattr(client, "get", lambda *a, **k: (gets.append(a), real_get(*a, **k))[1])
    monitors, states = watchdog._read_store(at)
    assert [monitor.id for monitor in monitors] == [allu.id]
    assert list(states) == [allu.id] and gets == [(state.STATES, allu.id)]
    assert bms.tick_counts() == (0, [])
