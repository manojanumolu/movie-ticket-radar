"""The monitoring watchdog (monitor/watchdog.py, monitor-watchdog.yml).

Offline: Firestore reads and the GitHub API are fakes, SMTP is a list. The
watchdog's run history — where "an outage alert is out" lives — is a fake
GitHub that records each run's marker step, so dedupe and recovery are
exercised across consecutive runs exactly as the workflow chains them.
"""

from __future__ import annotations

import ast
from datetime import timedelta
from pathlib import Path

import pytest
import yaml

from config import firestore as fs
from monitor import watchdog
from monitor.models import MonitorStatus
from monitor.state import MonitorState

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def no_real_email(monkeypatch):
    import notifications.email as email

    monkeypatch.setattr(email, "send_email", lambda *a, **k: (_ for _ in ()).throw(AssertionError("real email")))


class GitHub:
    """Worker runs and the watchdog's own completed runs, newest first."""

    def __init__(self, worker=None):
        self.worker = worker if worker is not None else [
            {"status": "in_progress", "created_at": "2026-12-06T10:00:00Z"}]
        self.watchdog: list[dict] = []          # {"id", "conclusion", "marker"}
        self.down = False

    def __call__(self, path):
        if self.down:
            raise OSError("GitHub unreachable")
        if "bookmyshow-monitor.yml/runs" in path:
            return {"workflow_runs": self.worker}
        if "monitor-watchdog.yml/runs" in path:
            return {"workflow_runs": [{"id": r["id"], "conclusion": r["conclusion"]} for r in self.watchdog]}
        run_id = path.split("/runs/")[1].split("/")[0]
        run = next(r for r in self.watchdog if str(r["id"]) == run_id)
        return {"jobs": [{"steps": [{"name": "Check that monitoring is progressing", "conclusion": "success"},
                                    {"name": watchdog.MARKER_STEP,
                                     "conclusion": "success" if run["marker"] else "skipped"}]}]}


class Fleet:
    def __init__(self, make_monitor, at):
        self.at = at
        self.monitor = make_monitor(interval=5, until=at + timedelta(days=4))
        self.monitor.created_at = at - timedelta(days=2)
        self.state = MonitorState(last_check_at=at - timedelta(minutes=2), last_success_at=at - timedelta(minutes=2))
        self.error: Exception | None = None

    def read(self):
        if self.error is not None:
            raise self.error
        return [self.monitor], {self.monitor.id: self.state}


@pytest.fixture
def fleet(make_monitor, at):
    return Fleet(make_monitor, at)


def one_run(fleet, gh, outbox, *, at=None, run_id=None):
    """One scheduled watchdog run, recorded in the fake history as the workflow would."""
    run_id = run_id or str(100 + len(gh.watchdog))
    alert = watchdog.run(read=fleet.read, api=gh, run_id=run_id, at=at or fleet.at,
                         send=lambda subject, text: outbox.append((subject, text)), say=lambda _l: None)
    gh.watchdog.insert(0, {"id": run_id, "conclusion": "success", "marker": alert})
    return alert


# ── 1–3: normal, no successor, delayed successor ───────────────────────────
def test_1_normal_activity_is_quiet(fleet):
    gh, outbox = GitHub(), []
    assert one_run(fleet, gh, outbox) is False and outbox == []


def test_2_a_worker_that_stopped_without_a_successor_is_one_alert_naming_it(fleet):
    gh = GitHub(worker=[{"status": "completed", "conclusion": "success", "updated_at": "2026-12-06T09:00:00Z"}])
    fleet.state.last_check_at = fleet.at - timedelta(minutes=35)
    outbox = []
    assert one_run(fleet, gh, outbox) is True
    [(subject, text)] = outbox
    assert "stopped checking" in subject and "no successor" in text and "UNKNOWN" in text
    assert "not a 'no tickets' result" in text


@pytest.mark.parametrize("minutes,outage", [(12, False), (19, False), (21, True)])
def test_3_a_delayed_successor_is_tolerated_up_to_the_limit(fleet, minutes, outage):
    gh = GitHub(worker=[{"status": "queued", "created_at": "2026-12-06T09:59:00Z"}])
    fleet.state.last_check_at = fleet.at - timedelta(minutes=minutes)
    outbox = []
    one_run(fleet, gh, outbox)
    assert bool(outbox) is outage
    if outage:
        assert "queued" in outbox[0][1]


def test_4_repeated_handover_failures_show_as_no_successor(fleet):
    """A segment whose three dispatch attempts failed ends; nothing runs or waits."""
    gh = GitHub(worker=[{"status": "completed", "conclusion": "success", "updated_at": "2026-12-06T08:00:00Z"},
                        {"status": "completed", "conclusion": "success"}])
    fleet.state.last_check_at = fleet.at - timedelta(hours=2)
    outbox = []
    one_run(fleet, gh, outbox)
    assert "no worker run is running or queued" in outbox[0][1]


# ── 5–6: the store ─────────────────────────────────────────────────────────
@pytest.mark.parametrize("error,words", [
    (fs.FirestoreError("unavailable", 503, "UNAVAILABLE"), "Firestore could not be read"),
    (fs.FirestoreError("denied", 403, "PERMISSION_DENIED"), "credentials were refused"),
    (fs.FirestoreError("unauthenticated", 401, "UNAUTHENTICATED"), "credentials were refused"),
    (RuntimeError("the worker selected the json store inside GitHub Actions"), "Firestore could not be read"),
])
def test_5_6_firestore_unavailable_or_credentials_refused_is_an_outage(fleet, error, words):
    fleet.error = error
    gh, outbox = GitHub(), []
    assert one_run(fleet, gh, outbox) is True
    assert words in outbox[0][1]


# ── 7–10: what is and is not an outage ─────────────────────────────────────
def test_7_a_running_monitor_never_checked_since_creation_is_stale(fleet):
    fleet.state = None
    fleet.read = lambda: ([fleet.monitor], {})
    gh, outbox = GitHub(), []
    one_run(fleet, gh, outbox)
    assert "never checked" in outbox[0][1]


def test_8_a_deliberately_stopped_monitor_is_not_an_outage(fleet):
    fleet.monitor.status = MonitorStatus.STOPPED
    fleet.state.last_check_at = fleet.at - timedelta(days=1)
    gh, outbox = GitHub(worker=[]), []
    assert one_run(fleet, gh, outbox) is False and outbox == []


def test_9_an_expired_monitor_is_not_an_outage(fleet):
    fleet.monitor.monitor_until = fleet.at - timedelta(minutes=1)          # 10 Dec 23:59 has passed
    fleet.state.last_check_at = fleet.at - timedelta(hours=3)
    gh, outbox = GitHub(worker=[]), []
    assert one_run(fleet, gh, outbox) is False and outbox == []


def test_10_bookmyshow_refusals_with_a_healthy_chain_are_not_a_system_outage(fleet):
    fleet.state.consecutive_errors = 6
    fleet.state.last_error = "Could not reach BookMyShow after 3 attempts — HTTP 429 (rate limited)."
    gh, outbox = GitHub(), []
    lines: list[str] = []
    alert = watchdog.run(read=fleet.read, api=gh, run_id="1", at=fleet.at, send=lambda s, t: outbox.append(s),
                         say=lines.append)
    assert alert is False and outbox == []
    assert any("note:" in line and "BookMyShow" in line for line in lines)


def test_a_healthy_check_that_found_no_tickets_is_silent(fleet):
    """SHOW_NOT_AVAILABLE is an answer, not an outage."""
    fleet.state.last_check_at = fleet.at - timedelta(minutes=4)
    assert watchdog.assess([fleet.monitor], {fleet.monitor.id: fleet.state}, fleet.at, []).outage is False


# ── 11–13: one alert, no repeats, one recovery ─────────────────────────────
def test_11_12_13_one_alert_per_outage_then_one_recovery(fleet):
    gh = GitHub(worker=[{"status": "completed", "conclusion": "success", "updated_at": "x"}])
    outbox: list = []
    fleet.state.last_check_at = fleet.at - timedelta(hours=1)
    for i in range(5):                                                   # five runs while it lasts
        one_run(fleet, gh, outbox, at=fleet.at + timedelta(minutes=30 * i))
    assert [s for s, _ in outbox] == ["TicketRadar monitoring has stopped checking"]
    for i in range(3):                                                   # checks resume
        when = fleet.at + timedelta(minutes=152 + 30 * i)
        fleet.state.last_check_at = when - timedelta(minutes=2)
        one_run(fleet, gh, outbox, at=when)
    assert [s for s, _ in outbox] == ["TicketRadar monitoring has stopped checking",
                                      "TicketRadar monitoring is checking again"]
    fleet.state.last_check_at = fleet.at + timedelta(minutes=200)          # a new outage later
    one_run(fleet, gh, outbox, at=fleet.at + timedelta(minutes=300))
    assert outbox[-1][0] == "TicketRadar monitoring has stopped checking" and len(outbox) == 3


def test_a_cancelled_run_never_hides_the_alert_marker(fleet):
    gh, outbox = GitHub(worker=[{"status": "completed", "conclusion": "success", "updated_at": "x"}]), []
    fleet.state.last_check_at = fleet.at - timedelta(hours=1)
    one_run(fleet, gh, outbox)
    gh.watchdog.insert(0, {"id": "999", "conclusion": "cancelled", "marker": False})
    one_run(fleet, gh, outbox, at=fleet.at + timedelta(minutes=30))
    assert len(outbox) == 1


def test_a_failed_outage_email_is_retried_and_a_failed_recovery_too(fleet):
    gh = GitHub(worker=[])
    fleet.state.last_check_at = fleet.at - timedelta(hours=1)
    calls = []

    def flaky(subject, text):
        calls.append(subject)
        if len(calls) in (1, 3):
            raise OSError("smtp down")

    for i in range(2):
        alert = watchdog.run(read=fleet.read, api=gh, run_id=str(i), at=fleet.at, send=flaky, say=lambda _l: None)
        gh.watchdog.insert(0, {"id": str(i), "conclusion": "success", "marker": alert})
    assert calls == ["TicketRadar monitoring has stopped checking"] * 2 and gh.watchdog[0]["marker"] is True
    fleet.state.last_check_at = fleet.at + timedelta(minutes=5)
    for i in range(2, 4):
        alert = watchdog.run(read=fleet.read, api=gh, run_id=str(i), at=fleet.at + timedelta(minutes=6),
                             send=flaky, say=lambda _l: None)
        gh.watchdog.insert(0, {"id": str(i), "conclusion": "success", "marker": alert})
    assert calls[2:] == ["TicketRadar monitoring is checking again"] * 2 and gh.watchdog[0]["marker"] is False


def test_when_github_cannot_be_read_an_outage_is_still_sent(fleet):
    gh = GitHub()
    gh.down = True
    fleet.state.last_check_at = fleet.at - timedelta(hours=1)
    outbox = []
    assert watchdog.run(read=fleet.read, api=gh, run_id="1", at=fleet.at,
                        send=lambda s, t: outbox.append(s), say=lambda _l: None) is True
    assert len(outbox) == 1 and "could not be read from GitHub" in "".join(watchdog.worker_status(None))


@pytest.mark.parametrize("interval,minutes", [(5, 20), (10, 30), (15, 45), (30, 90)])
def test_the_limit_is_three_intervals_and_never_under_twenty_minutes(interval, minutes):
    assert watchdog.stale_after(interval) == timedelta(minutes=minutes)


# ── the workflow and the module's reach ────────────────────────────────────
def test_the_watchdog_is_independent_of_the_worker_chain_and_cheap():
    doc = yaml.safe_load((ROOT / ".github/workflows/monitor-watchdog.yml").read_text(encoding="utf-8"))
    on = doc.pop(True, doc.get("on"))
    assert set(on) == {"schedule", "workflow_dispatch"} and [c["cron"] for c in on["schedule"]] == ["11,41 * * * *"]
    assert doc["concurrency"] == {"group": "monitor-watchdog", "cancel-in-progress": False}   # not the worker's
    assert doc["permissions"] == {"contents": "read", "actions": "read"}                      # no dispatch, no push
    [job] = doc["jobs"].values()
    assert job["timeout-minutes"] == 5 and job["environment"] == "production"
    names = [s.get("name") for s in job["steps"]]
    assert names[-2:] == ["Check that monitoring is progressing", watchdog.MARKER_STEP]
    assert job["steps"][-1]["if"] == "${{ steps.watch.outputs.alert == 'active' }}"
    worker = (ROOT / ".github/workflows/bookmyshow-monitor.yml").read_text(encoding="utf-8")
    assert "monitor-watchdog" not in worker                                                  # the chain never starts it


def test_the_watchdog_never_reads_bookmyshow_or_writes_anything():
    tree = ast.parse((ROOT / "monitor/watchdog.py").read_text(encoding="utf-8"))
    imported = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | {
        a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert not any(m and m.startswith(("platforms", "monitor.checker", "monitor.discovery")) for m in imported)
    source = (ROOT / "monitor/watchdog.py").read_text(encoding="utf-8")
    for write in ("save_state", "save_monitors", ".patch(", ".set(", "update_fields", "dispatch_workflow"):
        assert write not in source


def test_the_real_read_path_against_the_worker_store(monkeypatch, at):
    """monitor.watchdog._read_store over the worker's Firestore store (the
    suite's versioned fake): only ACTIVE monitors, one state read each."""
    from monitor import state as state_mod
    from monitor import worker
    from tests.test_expedited_dolby_discovery import BookMyShow, VersionedFirestore, tick, watch

    service = VersionedFirestore()
    client = fs.FirestoreClient("p", lambda: "worker-token", transport=service)
    store = state_mod._FirestoreStore(client, uid=None)
    monkeypatch.setattr(state_mod, "_backend", lambda: store)
    monkeypatch.setattr(fs, "_sleep", lambda _s: None)
    monkeypatch.setattr(worker, "require_worker_backend", lambda **k: "firestore")
    BookMyShow(monkeypatch)
    allu = watch(at)
    stopped = watch(at, interval=10)
    stopped.status = MonitorStatus.STOPPED
    store.save_monitors([allu, stopped], mirror=False)
    tick(at)                                                       # a real worker check writes the state
    gets = []
    real_get = client.get
    monkeypatch.setattr(client, "get", lambda *a, **k: (gets.append(a), real_get(*a, **k))[1])
    monitors, states = watchdog._read_store()
    assert [m.id for m in monitors] == [allu.id] and set(states) == {allu.id}
    assert gets == [("monitor_state", allu.id)]                    # one state read, the running one
    assert watchdog.assess(monitors, states, at + timedelta(minutes=4), []).outage is False
    assert watchdog.assess(monitors, states, at + timedelta(minutes=25), []).outage is True
