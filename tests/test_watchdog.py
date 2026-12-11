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
        self.supervisor_runs = []
        self.fail_read = None
        self.fail_write = None
        self.writes = []
        self.reads = []
        self.comments = []

    def __call__(self, path, *, method="GET", data=None):
        if method == "GET":
            self.reads.append(path)
            if self.fail_read and self.fail_read in path:
                raise urllib.error.HTTPError("https://api.github.com", 429, "rate limited", {}, None)
            if "monitor-supervisor.yml" in path:
                return {"workflow_runs": self.supervisor_runs}
            if path.startswith("/actions/"):
                assert watchdog.WORKER_WORKFLOW in path
                return {"workflow_runs": self.worker_runs}
            if path.startswith("/issues?"):
                return [self.issue.copy()] if self.issue else []
            if path.startswith("/issues/7/comments?"):
                page = int(path.rsplit("page=", 1)[1])
                return [dict(c) for c in self.comments[(page - 1) * 100:page * 100]]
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
        self.unknown = set()
        self.extra_statuses = {}
        self.sleeps = []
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
            error, self.error = self.error, (None if getattr(self, "error_once", False) else self.error)
            raise error
        return self.monitors, self.states, set(self.unknown)

    def census(self):
        """Every stored monitor's status, as the unfiltered collection read
        reports it (ACTIVE query results plus records it filters out)."""
        return {**{m.id: m.status.value for m in self.monitors}, **self.extra_statuses}

    def run(self, *, send=None, at=None):
        return watchdog.run(read=self.read, api=self.github, at=at or self.at,
                            send=send or (lambda subject, text: self.outbox.append((subject, text))),
                            say=self.log.append, sleep=self.sleeps.append, census=self.census)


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


def test_repeated_429_alerts_without_exposing_private_provider_output(fleet):
    fleet.state.last_success_at = fleet.at - timedelta(hours=2)
    fleet.state.consecutive_errors = 5
    fleet.state.last_error = "HTTP 429 confidential provider error"
    assert fleet.run() and len(fleet.outbox) == 1
    log = "\n".join(fleet.log)
    assert "failed_checks=1" in log and "confidential" not in log
    assert "confidential" not in str(fleet.outbox)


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


@pytest.mark.parametrize("path", ["/issues?", "/issues/7"])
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
    twin = {**gh.issue, "number": 8}
    api = lambda path, **kwargs: [gh.issue, twin]
    assert not watchdog.run(read=fleet.read, api=api, at=fleet.at,
                            send=lambda *args: pytest.fail("SMTP"), say=fleet.log.append)
    assert "#7, #8" in fleet.log[-1] and "retitle all but the oldest" in fleet.log[-1]


def test_corrupt_or_missing_episode_body_cannot_clear_the_alert(fleet):
    fleet.stale()
    assert fleet.run()
    fleet.github.issue["body"] = "invalid"
    assert not fleet.run()
    assert len(fleet.outbox) == 1


@pytest.mark.parametrize("status,detail,sleeps", [(503, "service unavailable", [20, 40]),
                                                  (403, "credentials refused", [])])
def test_firestore_failure_creates_an_outage_and_cannot_clear_it(fleet, status, detail, sleeps):
    fleet.error = fs.FirestoreError("private failure details", status)
    assert fleet.run()
    episode = fleet.github.episode
    assert episode.reason == "store" and episode.outage == "confirmed"
    assert fleet.sleeps == sleeps and detail in fleet.outbox[0][1]
    assert detail not in fleet.github.issue["body"]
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
    monitors, states, unknown = watchdog._read_store(at)
    assert unknown == set()
    assert [monitor.id for monitor in monitors] == [allu.id]
    assert list(states) == [allu.id] and gets == [(state.STATES, allu.id)]
    assert bms.tick_counts() == (0, [])


# ── the state issue: exact lookup, duplicates, concurrent edits ────────────
def other_issue(number, **extra):
    return {"number": number, "title": f"Issue {number}", "body": "", "user": {"login": "someone", "type": "User"},
            **extra}


def test_the_issue_lookup_uses_this_exact_query_with_no_server_side_creator_filter(fleet):
    assert fleet.run()
    lookup = [path for path in fleet.github.reads if path.startswith("/issues?")]
    assert lookup == ["/issues?state=all&sort=created&direction=asc&per_page=100&page=1"]
    assert all("creator" not in path for path in fleet.github.reads)


class Paged(GitHub):
    """A real-shaped listing: other issues and pull requests around the record."""

    def __init__(self, pages):
        super().__init__()
        self.pages = pages

    def __call__(self, path, *, method="GET", data=None):
        if method == "GET" and path.startswith("/issues?"):
            self.reads.append(path)
            page = int(path.rsplit("page=", 1)[1])
            items = self.pages[page - 1] if page <= len(self.pages) else []
            return [self.issue.copy() if item == "RECORD" else item for item in items]
        return super().__call__(path, method=method, data=data)


def test_the_record_is_found_past_a_full_page_and_counted_once_when_pages_shift(fleet):
    fleet.stale()
    assert fleet.run()                                         # creates the record (#7)
    noise = [other_issue(n, pull_request={}) if n % 2 else other_issue(n) for n in range(100, 200)]
    paged = Paged([noise[:99] + ["RECORD"], ["RECORD", other_issue(300)]])
    paged.issue = fleet.github.issue
    fleet.github = paged
    assert fleet.run(at=fleet.at + timedelta(minutes=30))
    assert [p.rsplit("=", 1)[1] for p in paged.reads if p.startswith("/issues?")] == ["1", "2"]
    assert len(fleet.outbox) == 1                              # the existing episode: not resent


def test_a_human_issue_or_pull_request_with_the_same_title_is_not_the_record(fleet):
    fleet.stale()
    assert fleet.run()
    record = fleet.github.issue
    impostors = [{**record, "number": 1, "user": {"login": "someone", "type": "User"}},
                 {**record, "number": 2, "pull_request": {}},
                 {**record, "number": 3, "user": {"login": ISSUE_BOT_NAME, "type": "User"}}]
    paged = Paged([impostors + ["RECORD"]])
    paged.issue = record
    fleet.github = paged
    assert fleet.run(at=fleet.at + timedelta(minutes=30)) and len(fleet.outbox) == 1


ISSUE_BOT_NAME = watchdog.ISSUE_BOT


def test_an_endless_listing_fails_closed_without_sending(fleet):
    fleet.stale()
    full = [other_issue(n) for n in range(100)]
    paged = Paged([full] * (watchdog.ISSUE_PAGES + 1))
    fleet.github = paged
    assert not fleet.run(send=lambda *a: pytest.fail("SMTP"))
    assert "page limit" in fleet.log[-1] and paged.writes == []


def test_an_edit_during_a_run_stops_it_before_anything_is_sent_or_overwritten(fleet):
    """Concurrent writers: the workflow's concurrency group serialises runs,
    and a manual edit (or any other writer) between this run's read and its
    write is detected: the run stops, nothing is sent, the edit survives."""
    fleet.stale()

    def refuse(*args):
        raise OSError("SMTP down")

    assert not fleet.run(send=refuse) and fleet.github.episode.outage == "pending"
    real = fleet.github.__call__
    edited, gets = {}, []

    def racing(path, *, method="GET", data=None):
        if method == "GET" and path == "/issues/7":
            gets.append(path)
        if len(gets) == 2 and not edited:                         # after this run's read, before its write
            edited["body"] = fleet.github.issue["body"].replace('"recovery": "pending"', '"recovery": "confirmed"')
            fleet.github.issue["body"] = edited["body"]            # someone saves an edit mid-run
        return real(path, method=method, data=data)

    fleet.github.__class__ = type("Racing", (GitHub,), {"__call__": lambda self, p, **k: racing(p, **k)})
    assert not fleet.run(send=lambda *a: pytest.fail("SMTP"))
    assert fleet.github.issue["body"] == edited["body"] and "changed during this run" in fleet.log[-1]


def test_a_manual_edit_with_browser_line_endings_reconciles_without_a_resend(fleet):
    fleet.stale()

    def uncertain(*_):
        raise DeliveryUncertain("response lost")

    assert not fleet.run(send=uncertain)
    body = fleet.github.issue["body"]
    assert '"outage": "uncertain"' in body and "docs/monitor-watchdog.md" in body
    fleet.github.issue["body"] = body.replace('"outage": "uncertain"', '"outage": "confirmed"').replace("\n", "\r\n")
    assert fleet.run(send=lambda *a: pytest.fail("must not resend"))
    assert fleet.github.episode.outage == "confirmed"
    fleet.success(fleet.at + timedelta(minutes=1))
    assert fleet.run(at=fleet.at + timedelta(minutes=2)) and fleet.github.episode.phase == "recovered"


def test_a_broken_manual_edit_fails_closed(fleet):
    fleet.stale()
    assert fleet.run()
    fleet.github.issue["body"] = fleet.github.issue["body"].replace('"outage": "confirmed"', '"outage": confirmed')
    assert not fleet.run(send=lambda *a: pytest.fail("SMTP"))
    assert "restore the JSON block" in fleet.log[-1]


# ── Firestore blips, unreadable records, worker history ────────────────────
def test_a_single_transient_read_failure_sends_nothing(fleet):
    fleet.error, fleet.error_once = fs.FirestoreError("blip", 503), True
    assert fleet.run()
    assert fleet.outbox == [] and fleet.github.writes == [] and fleet.sleeps == [20]


@pytest.mark.parametrize("error", [OSError("connection reset"), urllib.error.URLError("timeout")])
def test_network_errors_are_retried_before_an_outage(fleet, error):
    fleet.error = error
    assert fleet.run()
    assert fleet.sleeps == [20, 40] and len(fleet.outbox) == 1


def test_an_unreadable_record_does_not_silence_the_watchdog(fleet, make_monitor):
    fleet.unknown = {"broken-record-id"}
    assert fleet.run() and fleet.outbox == []
    assert "unreadable=1" in fleet.log[0] and "broken-record-id" not in "\n".join(fleet.log)
    fleet.stale()
    assert fleet.run() and len(fleet.outbox) == 1             # the readable monitor still alerts


def test_an_affected_monitor_that_becomes_unreadable_is_never_reported_recovered(fleet):
    fleet.stale()
    assert fleet.run()
    affected = fleet.monitor
    fleet.monitors, fleet.unknown = [], {affected.id}
    assert not fleet.run(at=fleet.at + timedelta(minutes=2))
    assert fleet.github.episode.phase == "active" and len(fleet.outbox) == 1
    assert "recovery cannot be confirmed" in fleet.log[-1]
    fleet.monitors, fleet.unknown = [affected], set()
    fleet.success(fleet.at + timedelta(minutes=3))
    assert fleet.run(at=fleet.at + timedelta(minutes=4))
    assert fleet.github.episode.phase == "recovered" and len(fleet.outbox) == 2


def test_an_unreadable_record_counts_as_affected_after_a_store_outage(fleet):
    fleet.error = fs.FirestoreError("down", 503)
    assert fleet.run() and len(fleet.outbox) == 1
    fleet.error = None
    fleet.unknown = {"broken-record-id"}
    fleet.success(fleet.at + timedelta(minutes=1))
    assert not fleet.run(at=fleet.at + timedelta(minutes=2))
    assert fleet.github.episode.phase == "active" and len(fleet.outbox) == 1


def test_the_real_store_read_isolates_a_malformed_record(monkeypatch, at):
    from monitor import state, worker

    good = make_watch(at)
    docs = {good.id: good.to_dict(), "brokenrecord0001": {**good.to_dict(), "injected": True},
            "brokenrecord0002": {"status": "ACTIVE"}}
    docs[good.id].pop("id", None)

    class Client:
        def query(self, *a, **k):
            return docs

        def get(self, collection, doc_id):
            return {"last_check_at": at.isoformat()}

    class Store:
        client = Client()

    monkeypatch.setattr(state, "_backend", lambda: Store())
    monkeypatch.setattr(worker, "require_worker_backend", lambda **k: "firestore")
    monitors, states, unknown = watchdog._read_store(at)
    assert [m.id for m in monitors] == [good.id] and unknown == {"brokenrecord0001", "brokenrecord0002"}


def make_watch(at):
    from tests.test_expedited_dolby_discovery import watch

    return watch(at)


@pytest.mark.parametrize("failure", ["http", "shape"])
def test_worker_history_failure_never_blocks_detection_or_notification(fleet, failure):
    fleet.stale()
    if failure == "http":
        fleet.github.fail_read = "/actions/"
    else:
        fleet.github.worker_runs = [None]
    assert fleet.run()
    assert len(fleet.outbox) == 1 and "worker=unknown" in fleet.log[0]


def test_the_public_record_holds_no_cause_detail_or_monitor_data(fleet):
    fleet.error = fs.FirestoreError("private failure details", 403)
    assert fleet.run()
    body = fleet.github.issue["body"]
    for secret in ("credentials", "refused", "private failure", fleet.monitor.id, fleet.monitor.movie.title):
        assert secret not in body
    assert set(json.loads(body.split(watchdog.STATE_MARKER, 1)[1].split("-->", 1)[0])) == {
        "affected", "outage", "phase", "reason", "recovery", "salt", "seen_comment", "started",
        "outage_attempt", "recovery_attempt", "outage_mark", "recovery_mark", "outage_token", "recovery_token"}


# ── reconciliation by comment, and the two races Codex reproduced ──────────
class Hooked(GitHub):
    """Calls ``hook(n)`` before the n-th read of the issue body (1-based)."""

    def __init__(self, base, hook):
        super().__init__()
        self.__dict__.update(base.__dict__)
        self.hook, self.body_reads = hook, 0

    def __call__(self, path, *, method="GET", data=None):
        if method == "GET" and path == "/issues/7":
            self.body_reads += 1
            self.hook(self.body_reads)
        return super().__call__(path, method=method, data=data)


def comment(gh, text, *, association="OWNER", login="owner", kind="User"):
    gh.comments.append({"id": 1000 + len(gh.comments), "body": text, "author_association": association,
                        "user": {"login": login, "type": kind}})


def cmd(episode, kind, value, attempt=None, token=None):
    """The documented command: episode code, email, delivery attempt,
    decision and, for ``pending``, the retry token published with the
    uncertainty (taken from ``episode`` as the operator would read it)."""
    attempt = getattr(episode, f"{kind}_attempt") if attempt is None else attempt
    token = getattr(episode, f"{kind}_token") if token is None else token
    suffix = f" {token}" if value == "pending" and token else ""
    return f"watchdog-reconcile {episode.code} {kind} {attempt} {value}{suffix}"


def command(fleet, kind, value):
    return cmd(fleet.github.episode, kind, value)


def uncertain_outage(fleet):
    fleet.stale()

    def ambiguous(*_):
        raise DeliveryUncertain("response lost")

    assert not fleet.run(send=ambiguous)
    assert fleet.github.episode.outage == "uncertain"


def test_a_confirmed_comment_reconciles_without_a_resend(fleet):
    uncertain_outage(fleet)
    comment(fleet.github, command(fleet, "outage", "confirmed"))
    assert fleet.run(send=lambda *a: pytest.fail("must not resend"))
    assert fleet.github.episode.outage == "confirmed" and fleet.github.episode.seen_comment == 1000
    assert fleet.run(send=lambda *a: pytest.fail("must not resend"))       # applied once


def test_a_pending_comment_resends_exactly_once(fleet):
    uncertain_outage(fleet)
    comment(fleet.github, command(fleet, "outage", "pending"))
    assert fleet.run() and len(fleet.outbox) == 1
    assert fleet.run() and len(fleet.outbox) == 1
    assert fleet.github.episode.outage == "confirmed"


@pytest.mark.parametrize("who", [dict(association="NONE"), dict(association="CONTRIBUTOR"),
                                 dict(association="OWNER", kind="Bot")])
def test_untrusted_or_bot_comments_are_ignored(fleet, who):
    uncertain_outage(fleet)
    comment(fleet.github, command(fleet, "outage", "confirmed"), **who)
    assert not fleet.run(send=lambda *a: pytest.fail("SMTP"))
    assert fleet.github.episode.outage == "uncertain"


def test_a_command_for_another_episode_or_a_confirmed_email_is_ignored(fleet):
    uncertain_outage(fleet)
    comment(fleet.github, "watchdog-reconcile 00000000 outage 1 confirmed")
    assert not fleet.run(send=lambda *a: pytest.fail("SMTP"))
    comment(fleet.github, command(fleet, "outage", "confirmed"))
    assert fleet.run()
    comment(fleet.github, command(fleet, "outage", "pending"))             # too late: it arrived
    assert fleet.run(send=lambda *a: pytest.fail("must not resend"))
    assert fleet.github.episode.outage == "confirmed" and "ignored" in "\n".join(fleet.log)


def test_race_1_a_confirmation_during_a_run_is_never_overwritten_with_uncertain(fleet):
    """A run reads ``sending`` (its predecessor was killed mid-send). While it
    works, the operator confirms the email. The run must not overwrite that
    with ``uncertain``; the next run applies the confirmation."""
    fleet.stale()

    def killed(*_):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        fleet.run(send=killed)
    assert fleet.github.episode.outage == "sending"
    episode = fleet.github.episode
    fleet.github = Hooked(fleet.github, lambda n: n == 2 and comment(
        fleet.github, cmd(episode, "outage", "confirmed")))
    assert not fleet.run(send=lambda *a: pytest.fail("SMTP"))
    assert fleet.github.episode.outage == "sending"                         # not overwritten
    assert "reconciliation comment arrived" in fleet.log[-1]
    assert fleet.run(send=lambda *a: pytest.fail("must not resend"))
    assert fleet.github.episode.outage == "confirmed"


def test_race_2_a_confirmation_after_the_send_intent_stops_the_send(fleet):
    """A run reads ``pending`` and writes its send intent; the operator then
    confirms the email (it did arrive). The run re-reads before sending and
    sends nothing; the next run applies the confirmation."""
    fleet.stale()

    def refused(*_):
        raise OSError("SMTP refused")

    assert not fleet.run(send=refused) and fleet.github.episode.outage == "pending"
    episode = fleet.github.episode
    fleet.github = Hooked(fleet.github, lambda n: n == 3 and comment(
        fleet.github, cmd(episode, "outage", "confirmed")))
    assert not fleet.run(send=lambda *a: pytest.fail("duplicate email sent"))
    # Nothing was sent, so the record is put back as it was before the intent.
    assert fleet.github.episode.outage == "pending" and fleet.github.episode.outage_attempt == 1
    assert fleet.run(send=lambda *a: pytest.fail("must not resend"))
    assert fleet.github.episode.outage == "confirmed" and fleet.outbox == []


def test_a_body_edit_after_the_send_intent_stops_the_send(fleet):
    fleet.stale()

    def refused(*_):
        raise OSError("SMTP refused")

    assert not fleet.run(send=refused)
    gh = fleet.github

    def edit(n):
        if n == 3:
            gh.issue["body"] = gh.issue["body"].replace('"outage": "sending"', '"outage": "confirmed"')

    fleet.github = Hooked(gh, edit)
    assert not fleet.run(send=lambda *a: pytest.fail("duplicate email sent"))
    assert '"outage": "confirmed"' in fleet.github.issue["body"]


def test_a_new_episode_does_not_rescan_old_comments(fleet):
    uncertain_outage(fleet)
    comment(fleet.github, command(fleet, "outage", "confirmed"))
    assert fleet.run()
    fleet.success(fleet.at + timedelta(minutes=1))
    assert fleet.run(at=fleet.at + timedelta(minutes=2))                  # recovery sent
    fleet.stale()
    assert fleet.run(at=fleet.at + timedelta(hours=2))
    assert fleet.github.episode.seen_comment == 1000 and len(fleet.outbox) == 2


# ── Codex: one malformed monitor, one malformed history response ───────────
def test_a_malformed_expiry_never_blocks_a_valid_monitor(monkeypatch, at):
    from monitor import state, worker

    good = make_watch(at)
    bad = {**good.to_dict(), "monitor_until": "bad timestamp"}
    good_doc = good.to_dict()
    for doc in (bad, good_doc):
        doc.pop("id", None)
    docs = {"badrecord000001": bad, good.id: good_doc}

    class Client:
        def query(self, *a, **k):
            return docs

        def get(self, collection, doc_id):
            assert doc_id == good.id
            return {"last_check_at": (at - timedelta(minutes=30)).isoformat(),
                    "last_success_at": (at - timedelta(minutes=30)).isoformat()}

    class Store:
        client = Client()

    monkeypatch.setattr(state, "_backend", lambda: Store())
    monkeypatch.setattr(worker, "require_worker_backend", lambda **k: "firestore")
    monitors, states, unknown = watchdog._read_store(at)
    assert [m.id for m in monitors] == [good.id] and unknown == {"badrecord000001"}
    gh, outbox, log = GitHub(), [], []
    assert watchdog.run(read=lambda: watchdog._read_store(at), api=gh, at=at,
                        send=lambda s, t: outbox.append(s), say=log.append, sleep=lambda _: None)
    assert len(outbox) == 1 and "running=1 stale=1" in log[0] and "unreadable=1" in log[0]
    assert "badrecord000001" not in "\n".join(log)


def test_a_record_that_fails_evaluation_is_isolated_not_a_global_outage(fleet, make_monitor):
    broken = make_monitor(interval=5, until=fleet.at + timedelta(days=1))
    broken.id = "brokenmonitor01"
    broken.monitor_until = "bad timestamp"                     # is_running() raises on it
    fleet.monitors.append(broken)
    assert fleet.run() and fleet.outbox == []
    assert "running=1" in fleet.log[0] and "unreadable=1" in fleet.log[0]
    fleet.stale()
    assert fleet.run() and len(fleet.outbox) == 1
    assert fleet.github.episode.reason == "stale"


@pytest.mark.parametrize("runs", [
    [{"status": "completed", "conclusion": ["success"]}],
    [{"status": ["completed"], "conclusion": None}],
    [{"status": "completed", "conclusion": {"x": 1}}],
    "not a list",
])
def test_a_malformed_worker_history_never_blocks_detection(fleet, runs):
    fleet.github.worker_runs = runs
    fleet.stale()
    assert fleet.run()
    assert len(fleet.outbox) == 1 and "worker=unknown" in fleet.log[0]


# ── adversarial review: sends, stored times, a recovery that may be out ────

def test_a_second_pending_comment_during_a_send_never_causes_a_duplicate(fleet):
    uncertain_outage(fleet)
    code = fleet.github.episode.code
    comment(fleet.github, cmd(fleet.github.episode, "outage", "pending", 1))

    def send(subject, text):
        fleet.outbox.append(subject)
        comment(fleet.github, cmd(fleet.github.episode, "outage", "pending", 1))   # impatient double post

    for _ in range(3):
        fleet.run(send=send)
    assert len(fleet.outbox) == 1, fleet.outbox        # previously 3 identical outage emails
    assert fleet.github.episode.outage == "confirmed"


def test_a_confirmation_posted_during_a_send_is_recorded_without_uncertainty(fleet):
    uncertain_outage(fleet)
    code = fleet.github.episode.code
    comment(fleet.github, cmd(fleet.github.episode, "outage", "pending", 1))

    def send(subject, text):
        fleet.outbox.append(subject)
        comment(fleet.github, cmd(fleet.github.episode, "outage", "confirmed"))

    fleet.run(send=send)
    assert fleet.github.episode.outage == "confirmed"


@pytest.mark.parametrize("state_doc", [{"last_check_at": "garbage", "last_success_at": "garbage"},
                                       {"last_check_at": 12345}, ["not", "a", "map"]])
def test_a_malformed_stored_check_time_is_unreadable_not_an_outage(monkeypatch, at, state_doc):
    from monitor import state, worker
    good = make_watch(at)
    doc = good.to_dict(); doc.pop("id", None)

    class Client:
        def query(self, *a, **k):
            return {good.id: doc}
        def get(self, collection, doc_id):
            return state_doc

    class Store:
        client = Client()

    monkeypatch.setattr(state, "_backend", lambda: Store())
    monkeypatch.setattr(worker, "require_worker_backend", lambda **k: "firestore")
    gh, outbox, log = GitHub(), [], []
    assert watchdog.run(read=lambda: watchdog._read_store(at), api=gh, at=at,
                        send=lambda s, t: outbox.append(s), say=log.append, sleep=lambda _: None)
    assert outbox == [] and "unreadable=1" in log[0]


def test_a_new_outage_after_a_possibly_delivered_recovery_is_announced(fleet):
    fleet.stale()
    assert fleet.run() and len(fleet.outbox) == 1
    fleet.success(fleet.at + timedelta(minutes=1))

    def ambiguous(s, t):
        fleet.outbox.append(s)
        raise DeliveryUncertain("lost")

    fleet.run(at=fleet.at + timedelta(minutes=2), send=ambiguous)     # recovery maybe delivered
    assert fleet.github.episode.recovery == "uncertain"
    fleet.state.last_check_at = fleet.at + timedelta(minutes=1)
    later = fleet.at + timedelta(hours=3)                                 # stops again for hours
    fleet.run(at=later)
    assert len(fleet.outbox) == 3, [s for s in fleet.outbox]


def test_a_pending_after_a_stopped_send_resends_exactly_once(fleet):
    """A run stopped mid-send leaves ``sending``. A ``pending`` posted before
    the attempt is durably ``uncertain`` is refused; one posted after it
    resends exactly once, and a repeat after delivery is refused."""
    fleet.stale()

    def killed(*_):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        fleet.run(send=killed)
    comment(fleet.github, cmd(fleet.github.episode, "outage", "pending"))     # too early
    assert not fleet.run(send=lambda *a: pytest.fail("pending posted before uncertainty"))
    assert fleet.github.episode.outage == "uncertain"
    comment(fleet.github, cmd(fleet.github.episode, "outage", "pending"))     # after uncertainty
    assert fleet.run() and len(fleet.outbox) == 1
    comment(fleet.github, cmd(fleet.github.episode, "outage", "pending", 1))
    assert fleet.run(send=lambda *a: pytest.fail("duplicate")) and fleet.github.episode.outage == "confirmed"


@pytest.mark.parametrize("field, value", [("monitor_until", "bad timestamp"), ("created_at", "garbage"),
                                          ("monitor_until", 12345), ("stopped_at", ["x"]),
                                          ("interval_minutes", "five"), ("targets", "not a list"),
                                          ("movie", None)])
def test_each_malformed_monitor_field_isolates_only_that_record(monkeypatch, at, field, value):
    from monitor import state, worker

    good = make_watch(at)
    good_doc, bad = good.to_dict(), {**good.to_dict(), field: value}
    good_doc.pop("id", None)
    bad.pop("id", None)

    class Client:
        def query(self, *a, **k):
            return {"badrecord000001": bad, good.id: good_doc}

        def get(self, collection, doc_id):
            assert doc_id == good.id
            stale = (at - timedelta(minutes=30)).isoformat()
            return {"last_check_at": stale, "last_success_at": stale}

    class Store:
        client = Client()

    monkeypatch.setattr(state, "_backend", lambda: Store())
    monkeypatch.setattr(worker, "require_worker_backend", lambda **k: "firestore")
    monitors, states, unknown = watchdog._read_store(at)
    assert [m.id for m in monitors] == [good.id] and unknown == {"badrecord000001"}


def test_a_valid_monitor_with_only_required_fields_is_evaluated(monkeypatch, at):
    from monitor import state, worker

    good = make_watch(at)
    minimal = {k: v for k, v in good.to_dict().items()
               if k in {"movie", "targets", "interval_minutes", "monitor_until", "status", "created_at"}}

    class Client:
        def query(self, *a, **k):
            return {good.id: minimal}

        def get(self, collection, doc_id):
            return None                                                  # never checked yet

    class Store:
        client = Client()

    monkeypatch.setattr(state, "_backend", lambda: Store())
    monkeypatch.setattr(worker, "require_worker_backend", lambda **k: "firestore")
    monitors, states, unknown = watchdog._read_store(at)
    assert [m.id for m in monitors] == [good.id] and unknown == set() and states == {}


@pytest.mark.parametrize("runs", [
    {"workflow_runs": [{"status": "completed"}]},                       # conclusion missing
    {"workflow_runs": [{"status": None, "conclusion": None}]},
    {"workflow_runs": [{"status": 3, "conclusion": "success"}]},
    {"workflow_runs": [None]},
    {"workflow_runs": "x"},
    {"total_count": 1},
    [],
    None,
])
def test_more_malformed_worker_history_shapes_are_diagnostic_only(fleet, runs):
    fleet.github.__class__ = type("Shaped", (GitHub,), {
        "__call__": lambda self, path, **k: runs if path.startswith("/actions/") else GitHub.__call__(self, path, **k)})
    fleet.stale()
    assert fleet.run(), fleet.log
    assert len(fleet.outbox) == 1 and "worker=" in fleet.log[0]


def test_a_command_on_a_later_comment_page_is_applied(fleet):
    uncertain_outage(fleet)
    for _ in range(100):
        comment(fleet.github, "chatter, not a command")
    comment(fleet.github, command(fleet, "outage", "confirmed"))
    assert fleet.run(send=lambda *a: pytest.fail("must not resend"))
    assert fleet.github.episode.outage == "confirmed" and fleet.github.episode.seen_comment == 1100


@pytest.mark.parametrize("reply", [None, {"message": "Not Found"}, [None]])
def test_an_unreadable_comment_list_fails_closed_without_sending(fleet, reply):
    uncertain_outage(fleet)
    base = fleet.github
    fleet.github = type("Broken", (GitHub,), {
        "__call__": lambda self, path, **k: reply if "/comments?" in path else GitHub.__call__(self, path, **k)})()
    fleet.github.__dict__.update({k: v for k, v in base.__dict__.items()})
    assert not fleet.run(send=lambda *a: pytest.fail("SMTP"))
    assert fleet.github.episode.outage == "uncertain"


def test_a_failed_issue_creation_sends_nothing(fleet):
    fleet.stale()

    def refuse(path, *, method="GET", data=None):
        if method == "POST":
            raise urllib.error.HTTPError("https://api.github.com", 403, "Resource not accessible", {}, None)
        return GitHub.__call__(fleet.github, path, method=method, data=data)

    fleet.github.__class__ = type("NoIssues", (GitHub,), {"__call__": lambda self, p, **k: refuse(p, **k)})
    assert not fleet.run(send=lambda *a: pytest.fail("SMTP without a durable record"))
    assert "403" in fleet.log[-1]


# ── Codex blockers 4–6 ─────────────────────────────────────────────────────
def test_blocker4_a_store_failure_after_an_uncertain_recovery_opens_one_new_outage(fleet):
    fleet.stale()
    assert fleet.run() and len(fleet.outbox) == 1                        # outage sent
    fleet.success(fleet.at + timedelta(minutes=1))

    def ambiguous(subject, text):
        fleet.outbox.append(subject)
        raise DeliveryUncertain("lost")

    fleet.run(at=fleet.at + timedelta(minutes=2), send=ambiguous)        # recovery: maybe delivered
    assert fleet.github.episode.recovery == "uncertain" and len(fleet.outbox) == 2
    first = fleet.github.episode
    fleet.error = fs.FirestoreError("down", 503)
    for minutes in (30, 60, 90):
        fleet.run(at=fleet.at + timedelta(minutes=minutes))
    assert len(fleet.outbox) == 3                                         # exactly one new outage
    episode = fleet.github.episode
    assert episode.salt != first.salt and episode.reason == "store" and episode.outage == "confirmed"


def test_blocker5_a_pending_posted_during_a_send_never_authorises_a_resend(fleet):
    """SMTP accepts the email; the operator posts ``pending`` while it is
    sent; the GitHub confirmation write fails. The next runs must not resend.
    A retry needs a new, attempt-specific ``pending`` posted after the
    attempt was durably marked uncertain."""
    fleet.stale()
    real_write = fleet.github.fail_write

    def accepted(subject, text):
        fleet.outbox.append(subject)
        comment(fleet.github, cmd(fleet.github.episode, "outage", "pending"))   # during the send
        fleet.github.fail_write = lambda e: e.outage == "confirmed"           # confirmation PATCH fails

    assert not fleet.run(send=accepted)
    fleet.github.fail_write = real_write
    assert fleet.github.episode.outage == "sending" and len(fleet.outbox) == 1
    for _ in range(3):
        fleet.run(send=lambda *a: pytest.fail("duplicate email from a pending posted during the send"))
    episode = fleet.github.episode
    assert episode.outage == "uncertain" and len(fleet.outbox) == 1
    # The valid procedure: after the attempt is durably uncertain, an explicit
    # pending for that attempt authorises exactly one retry.
    comment(fleet.github, cmd(episode, "outage", "pending"))
    assert fleet.run() and len(fleet.outbox) == 2
    comment(fleet.github, cmd(episode, "outage", "pending"))                  # replay of the old attempt
    assert fleet.run(send=lambda *a: pytest.fail("replayed authorisation")) and len(fleet.outbox) == 2


def test_blocker5_an_authorisation_never_carries_over_to_a_later_attempt(fleet):
    uncertain_outage(fleet)
    episode = fleet.github.episode
    comment(fleet.github, cmd(episode, "outage", "pending", episode.outage_attempt + 1))  # not yet an attempt
    assert not fleet.run(send=lambda *a: pytest.fail("SMTP"))
    assert fleet.github.episode.outage == "uncertain"


def test_blocker6_a_status_turned_unknown_never_closes_the_outage(fleet):
    fleet.stale()
    assert fleet.run() and len(fleet.outbox) == 1
    affected = fleet.monitor
    fleet.monitors = []                                       # no longer returned by the ACTIVE query
    fleet.extra_statuses = {affected.id: "UNKNOWN"}
    for minutes in (30, 60):
        assert not fleet.run(at=fleet.at + timedelta(minutes=minutes), send=lambda *a: pytest.fail("SMTP"))
        assert fleet.github.episode.phase == "active"
    assert affected.id not in "\n".join(fleet.log) + fleet.github.issue["body"]


@pytest.mark.parametrize("how", ["stopped", "expired", "deleted"])
def test_blocker6_a_genuine_stop_expiry_or_deletion_still_ends_the_outage(fleet, how):
    fleet.stale()
    assert fleet.run() and len(fleet.outbox) == 1
    affected = fleet.monitor
    fleet.monitors = []
    if how != "deleted":
        fleet.extra_statuses = {affected.id: how.upper()}
    assert fleet.run(at=fleet.at + timedelta(minutes=30))
    assert fleet.github.episode.phase == "ended" and len(fleet.outbox) == 1


def test_blocker6_an_unreadable_census_never_ends_the_outage(fleet):
    fleet.stale()
    assert fleet.run()
    fleet.monitors = []

    def broken():
        raise fs.FirestoreError("down", 503)

    fleet.census = broken
    assert not fleet.run(at=fleet.at + timedelta(minutes=30))
    assert fleet.github.episode.phase == "active"


def test_blocker6_the_real_census_reads_every_status_without_writing(monkeypatch, at):
    from monitor import state, worker

    class Client:
        def query(self, collection, *, equals=None, limit=0):
            assert collection == state.MONITORS and not equals
            return {"a": {"status": "ACTIVE"}, "b": {"status": "UNKNOWN"}, "c": None}

        def commit(self, *a, **k):
            pytest.fail("write")

        set = commit

    class Store:
        client = Client()

    monkeypatch.setattr(state, "_backend", lambda: Store())
    monkeypatch.setattr(worker, "require_worker_backend", lambda **k: "firestore")
    assert watchdog._census() == {"a": "ACTIVE", "b": "UNKNOWN", "c": None}


def test_blocker5_a_pending_posted_during_an_ambiguous_send_is_not_an_authorisation(fleet):
    """SMTP leaves acceptance unknown while the operator posts ``pending``
    for that very attempt. The comment predates the uncertainty it would be
    answering, so it authorises nothing; a later one does."""
    fleet.stale()

    def ambiguous(subject, text):
        fleet.outbox.append(subject)
        comment(fleet.github, cmd(fleet.github.episode, "outage", "pending"))
        raise DeliveryUncertain("response lost")

    assert not fleet.run(send=ambiguous)
    assert fleet.github.episode.outage == "uncertain"
    assert not fleet.run(send=lambda *a: pytest.fail("authorised by a comment posted during the send"))
    comment(fleet.github, cmd(fleet.github.episode, "outage", "pending"))
    assert fleet.run() and len(fleet.outbox) == 2


# ── final review: a retry needs the token published with the uncertainty ───
def stopped_mid_send(fleet):
    fleet.stale()

    def killed(*_):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        fleet.run(send=killed)                                   # attempt 1 left "sending"


def racing_uncertainty_patch(fleet, text_for):
    """Posts a comment immediately before the PATCH that records
    ``uncertain`` (after the mark was sampled, before the write lands)."""
    real = GitHub.__call__

    def racing(self, path, *, method="GET", data=None):
        if method == "PATCH" and '"outage": "uncertain"' in data["body"] and not getattr(self, "raced", False):
            self.raced = True
            comment(self, text_for(self.episode))
        return real(self, path, method=method, data=data)

    fleet.github.__class__ = type("Racing", (GitHub,), {"__call__": racing})


@pytest.mark.parametrize("token", ["", "0123456789abcdef"])
def test_a_pending_posted_just_before_the_uncertainty_patch_never_authorises_a_retry(fleet, token):
    """Reproduces the final review's race. Without the token the previous
    head resent the email on the next run."""
    stopped_mid_send(fleet)
    racing_uncertainty_patch(fleet, lambda e: cmd(e, "outage", "pending", 1, token=token or ""))
    assert not fleet.run(send=lambda *a: pytest.fail("SMTP"))            # records uncertain + token
    episode = fleet.github.episode
    assert episode.outage == "uncertain" and len(episode.outage_token) == 16
    assert not fleet.run(send=lambda *a: pytest.fail("resent on a comment that predates the token"))
    comment(fleet.github, cmd(fleet.github.episode, "outage", "pending"))   # quotes the published token
    assert fleet.run() and len(fleet.outbox) == 1


def test_a_failed_uncertainty_patch_publishes_no_usable_token(fleet):
    stopped_mid_send(fleet)
    lost = {}

    def fail_uncertain(e):
        if e.outage == "uncertain" and "token" not in lost:
            lost["token"] = e.outage_token
            return True
        return False

    fleet.github.fail_write = fail_uncertain
    assert not fleet.run(send=lambda *a: pytest.fail("SMTP"))
    fleet.github.fail_write = None
    assert fleet.github.episode.outage == "sending"                    # nothing durable was written
    comment(fleet.github, cmd(fleet.github.episode, "outage", "pending", 1, token=lost["token"]))
    assert not fleet.run(send=lambda *a: pytest.fail("token that was never published"))
    published = fleet.github.episode.outage_token
    assert published and published != lost["token"]
    comment(fleet.github, cmd(fleet.github.episode, "outage", "pending"))
    assert fleet.run() and len(fleet.outbox) == 1


def test_an_ambiguous_smtp_outcome_publishes_a_token_and_only_it_authorises(fleet):
    fleet.stale()

    def ambiguous(subject, text):
        fleet.outbox.append(subject)
        raise DeliveryUncertain("lost")

    assert not fleet.run(send=ambiguous)
    episode = fleet.github.episode
    assert episode.outage == "uncertain" and len(episode.outage_token) == 16
    comment(fleet.github, cmd(episode, "outage", "pending", token=""))         # no token
    comment(fleet.github, cmd(episode, "outage", "pending", token="f" * 16))   # wrong token
    assert not fleet.run(send=lambda *a: pytest.fail("SMTP"))
    comment(fleet.github, cmd(fleet.github.episode, "outage", "pending"))
    assert fleet.run() and len(fleet.outbox) == 2


def test_old_tokens_replays_other_episodes_attempts_and_authors_never_authorise(fleet):
    fleet.stale()

    def ambiguous(subject, text):
        fleet.outbox.append(subject)
        raise DeliveryUncertain("lost")

    assert not fleet.run(send=ambiguous)
    first = fleet.github.episode                                            # attempt 1, token A
    good = cmd(first, "outage", "pending")
    comment(fleet.github, good)
    assert not fleet.run(send=ambiguous)                                     # attempt 2 also uncertain
    second = fleet.github.episode
    assert second.outage_attempt == 2 and second.outage_token != first.outage_token
    sent = len(fleet.outbox)
    for text, who in [
        (good, {}),                                                          # replay of attempt 1's command
        (cmd(second, "outage", "pending", token=first.outage_token), {}),    # old token, current attempt
        (cmd(second, "outage", "pending", attempt=1), {}),                   # current token, old attempt
        (cmd(second, "outage", "pending", attempt=3), {}),                   # an attempt that does not exist
        (f"watchdog-reconcile 00000000 outage 2 pending {second.outage_token}", {}),   # another episode
        (cmd(second, "outage", "pending"), dict(association="NONE")),        # unauthorised author
        (cmd(second, "outage", "pending"), dict(association="CONTRIBUTOR")),
        (cmd(second, "outage", "pending"), dict(kind="Bot")),                # a bot
    ]:
        comment(fleet.github, text, **who)
    assert not fleet.run(send=lambda *a: pytest.fail("unauthorised retry"))
    assert fleet.github.episode.outage == "uncertain" and len(fleet.outbox) == sent
    comment(fleet.github, cmd(second, "outage", "pending"))
    assert fleet.run() and len(fleet.outbox) == sent + 1
    comment(fleet.github, cmd(second, "outage", "pending"))                  # replay after use
    assert fleet.run(send=lambda *a: pytest.fail("replayed retry")) and len(fleet.outbox) == sent + 1


def test_fresh_attempts_with_sustained_failures_alert_once_and_require_success(fleet):
    fleet.state.last_success_at = fleet.at - timedelta(minutes=25)
    fleet.state.last_check_at = fleet.at - timedelta(minutes=1)
    fleet.state.consecutive_errors = 1
    assert fleet.run() and fleet.outbox == []
    fleet.state.consecutive_errors = 3
    assert fleet.run() and len(fleet.outbox) == 1
    fleet.state.last_check_at = fleet.at + timedelta(minutes=1)
    assert fleet.run(at=fleet.at + timedelta(minutes=2)) and len(fleet.outbox) == 1
    fleet.success(fleet.at + timedelta(minutes=3))
    fleet.state.consecutive_errors = 0
    assert fleet.run(at=fleet.at + timedelta(minutes=4)) and len(fleet.outbox) == 2


def test_watchdog_alerts_when_both_worker_and_supervisor_failed_to_start(fleet):
    run = {"status": "completed", "conclusion": "startup_failure",
           "created_at": (fleet.at - timedelta(minutes=40)).isoformat()}
    fleet.github.worker_runs = [run]
    fleet.github.supervisor_runs = [run]
    fleet.stale()
    assert fleet.run() and len(fleet.outbox) == 1
    assert any("supervisor status=startup_failure" in line for line in fleet.log)
