"""The handover supervisor against a simulated GitHub and Firestore.

The clock is simulated: ``sleep`` advances it and plays the scenario's events
(a run starting, a check being recorded). No network, no real issue, no email.
The first scenario is the 7–8 Dec incident: the handover's dispatch is
accepted, the successor ends in ``startup_failure`` and no check is recorded.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from monitor import supervisor as sup

T0 = datetime(2026, 12, 7, 19, 15, 27, tzinfo=timezone.utc)      # #1182 ended (UTC, as GitHub reports)


def iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Monitor:
    def __init__(self, monitor_id="allu", interval=5, email="watcher@example.com", running=True):
        self.id, self.interval_minutes, self.notify_email = monitor_id, interval, email
        self.created_at = T0 - timedelta(days=10)
        self._running = running

    def is_running(self, at):
        return self._running


class World:
    """GitHub's run list and issues, Firestore's check times, and a clock."""

    def __init__(self, *, pred_status="completed", monitors=None, last_check=T0 - timedelta(minutes=4)):
        self.now = T0 + timedelta(seconds=20)            # the supervisor starts a little after the run ends
        self.events: list[tuple[datetime, callable]] = []
        self.next_id = 2000
        self.pred = self.add_run(number=1182, status=pred_status, conclusion="success",
                                 created=T0 - timedelta(minutes=50), updated=T0)
        self.monitors = monitors if monitors is not None else [Monitor()]
        # The seeded last check was a successful one.
        self.states = {m.id: SimpleNamespace(last_check_at=last_check, last_success_at=last_check,
                                             consecutive_errors=0) for m in self.monitors}
        self.dispatches: list[datetime] = []
        self.on_dispatch = None                          # scenario hook: what a recovery dispatch leads to
        self.issues: list[dict] = []
        self.comments: list[tuple[int, str]] = []
        self.mail: list[tuple[str, str]] = []
        self.log: list[str] = []
        self.fail_runs_api = False
        self.fail_store = False
        #: ACTIVE monitor records the store cannot interpret (the reader's "unknown").
        self.unknown: set[str] = set()
        self.fail_issues = False

    # runs and events
    def add_run(self, *, number, status, conclusion=None, created=None, updated=None, event="workflow_dispatch"):
        self.next_id += 1
        run = {"id": self.next_id, "run_number": number, "status": status, "conclusion": conclusion,
               "created_at": iso(created or self.now), "updated_at": iso(updated or created or self.now),
               "event": event}
        self.runs = [run] + getattr(self, "runs", [])
        return run

    def at(self, delay: timedelta, action):
        self.events.append((self.now + delay, action))

    def check(self, monitor_id="allu"):
        """A successful check: both times move (as apply_outcome does)."""
        self.states[monitor_id].last_check_at = self.now
        self.states[monitor_id].last_success_at = self.now
        self.states[monitor_id].consecutive_errors = 0

    def failed_check(self, monitor_id="allu"):
        """A failed check (429, timeout, partial read): only the attempt time moves."""
        self.states[monitor_id].last_check_at = self.now
        self.states[monitor_id].consecutive_errors += 1

    def sleep(self, seconds):
        self.now += timedelta(seconds=seconds)
        for event in sorted([e for e in self.events if e[0] <= self.now], key=lambda e: e[0]):
            self.events.remove(event)
            event[1]()

    # GitHub
    workflow_state = "active"

    def api(self, path, *, method="GET", data=None):
        if path.startswith("/actions/runs/"):
            run_id = int(path.rsplit("/", 1)[1])
            return dict(next(r for r in self.runs if r["id"] == run_id))
        if path.startswith("/actions/workflows/") and method == "GET":
            if self.fail_runs_api:
                raise OSError("fixture GitHub down")
            if path.endswith(sup.WORKER_WORKFLOW):
                return {"state": self.workflow_state}
            return {"workflow_runs": [dict(r) for r in self.runs]}
        if path.endswith("/dispatches"):
            assert data == {"ref": "main", "inputs": sup.DISPATCH_INPUTS}
            self.dispatches.append(self.now)
            if self.on_dispatch:
                self.on_dispatch()
            return None
        if self.fail_issues:
            raise OSError("fixture issues down")
        if path.startswith("/issues?state=open"):
            return [i for i in self.issues if i["state"] == "open"]
        if path == "/issues" and method == "POST":
            issue = {"number": 100 + len(self.issues), "title": data["title"], "body": data["body"], "state": "open",
                     "user": {"login": "github-actions[bot]", "type": "Bot"}}
            self.issues.append(issue)
            return issue
        if path.endswith("/comments"):
            self.comments.append((int(path.split("/")[2]), data["body"]))
            return {}
        if method == "PATCH":
            number = int(path.split("/")[2])
            next(i for i in self.issues if i["number"] == number)["state"] = data["state"]
            return {}
        raise AssertionError(f"unexpected call {method} {path}")

    def read(self):
        if self.fail_store:
            raise OSError("fixture Firestore down")
        return self.monitors, dict(self.states), set(self.unknown)

    def notify(self, to, subject, text):
        self.mail.append((to, subject))

    def supervise(self, after_run_id="pred"):
        run_id = self.pred["id"] if after_run_id == "pred" else after_run_id
        return sup.supervise(after_run_id=run_id, api=self.api, read=self.read, notify=self.notify,
                             operator=lambda: "operator@example.com", now=lambda: self.now,
                             sleep=self.sleep, say=self.log.append)

    # scenario building blocks
    def successor(self, *, start_after, first_check_after=None, conclusion_after=None, conclusion=None,
                  number=1183):
        """A successor created at the handover; starts, checks or ends as told."""
        run = self.add_run(number=number, status="queued", created=T0 - timedelta(seconds=9))

        def start():
            run["status"] = "in_progress"
        self.at(start_after, start)
        if first_check_after is not None:
            self.at(first_check_after, self.check)
        if conclusion_after is not None:
            def end():
                run["status"], run["conclusion"] = "completed", conclusion
            self.at(conclusion_after, end)
        return run

    def recovery_that_checks(self, start=timedelta(seconds=40), check=timedelta(minutes=2)):
        def dispatched():
            run = self.add_run(number=1184 + len(self.dispatches), status="queued")
            self.at(start, lambda: run.update(status="in_progress"))
            self.at(check, self.check)
        self.on_dispatch = dispatched


@pytest.fixture(autouse=True)
def not_the_alu_watch(monkeypatch):
    # Recipient lookup: only the test that asks treats a monitor as the ALLU release watch.
    monkeypatch.setattr("monitor.failure_alerts.watched", lambda monitor: getattr(monitor, "release", False))


# ── The 7–8 Dec incident ─────────────────────────────────────────────────
def test_the_incident_dispatch_accepted_successor_startup_failure_is_recovered():
    """#1182 hands over; #1183 is created, never starts, ends startup_failure
    three minutes later; nothing checks. The supervisor dispatches once and
    the recovery segment's first check ends the episode."""
    world = World()
    world.successor(start_after=timedelta(days=1), conclusion_after=timedelta(minutes=3),
                    conclusion="startup_failure")
    world.recovery_that_checks()
    outcome = world.supervise()
    assert outcome.verdict == "recovered" and outcome.recoveries == 1
    assert len(world.dispatches) == 1
    # Dispatched as soon as the failed successor is visible, not before it ended.
    ended = T0 + timedelta(seconds=20) + timedelta(minutes=3)
    assert ended <= world.dispatches[0] <= ended + sup.POLL
    assert world.issues == [] and world.mail == []                     # recovered in minutes: no outage noise
    assert any("recovery dispatch 1 of 2" in line for line in world.log)


def test_the_incident_without_recovery_alerts_instead_of_staying_silent():
    """Even when the recovery dispatches also fail to start, the gap is
    reported within the window — not discovered 9 h later."""
    world = World()
    world.successor(start_after=timedelta(days=1), conclusion_after=timedelta(minutes=3),
                    conclusion="startup_failure")

    def dead_on_arrival():
        run = world.add_run(number=1190 + len(world.dispatches), status="queued")
        world.at(timedelta(minutes=2), lambda: run.update(status="completed", conclusion="startup_failure"))
    world.on_dispatch = dead_on_arrival
    outcome = world.supervise()
    assert outcome.verdict == "outage"
    assert outcome.recoveries <= sup.MAX_RECOVERIES and len(world.dispatches) <= sup.MAX_RECOVERIES
    [issue] = world.issues
    assert issue["title"] == sup.OUTAGE_TITLE and issue["state"] == "open"
    assert "UNKNOWN" in issue["body"] and "#1183" in issue["body"]
    assert "allu" not in issue["body"] and "@" not in issue["body"]    # public: no IDs, no addresses
    assert [to for to, _ in world.mail] == ["operator@example.com"]
    assert world.now - T0 <= sup.WINDOW + sup.RECOVERY_WAIT * sup.MAX_RECOVERIES + timedelta(minutes=2)
    assert any("MONITORING HAS STOPPED" in line for line in world.log)


# ── Healthy and delayed handovers are left alone ─────────────────────────
def test_a_healthy_handover_is_confirmed_by_a_check_and_never_duplicated():
    world = World()
    world.successor(start_after=timedelta(seconds=30), first_check_after=timedelta(minutes=1, seconds=30))
    outcome = world.supervise()
    assert outcome.verdict == "healthy" and world.dispatches == [] and world.issues == []


def test_a_delayed_runner_is_waited_for_not_raced():
    """Queued for eight minutes (a slow runner), then checks: no dispatch."""
    world = World()
    world.successor(start_after=timedelta(minutes=8), first_check_after=timedelta(minutes=9))
    outcome = world.supervise()
    assert outcome.verdict == "healthy" and world.dispatches == []


def test_a_successor_still_queued_at_the_deadline_alerts_but_is_not_duplicated():
    world = World()
    world.successor(start_after=timedelta(hours=2))
    outcome = world.supervise()
    assert outcome.verdict == "outage" and world.dispatches == []
    assert len(world.issues) == 1


def test_the_supervisor_waits_for_the_supervised_run_to_finish():
    world = World(pred_status="in_progress")
    world.at(timedelta(minutes=1), lambda: world.pred.update(status="completed", updated_at=iso(world.now)))
    world.successor(start_after=timedelta(minutes=1, seconds=20), first_check_after=timedelta(minutes=3))
    assert world.supervise().verdict == "healthy" and world.dispatches == []


def test_a_supervised_run_that_never_finishes_is_never_raced():
    """Its commit step hangs past the wait: it still holds the queue, so no
    dispatch is made beside it; the silence is reported instead."""
    world = World(pred_status="in_progress")
    outcome = world.supervise()
    assert world.dispatches == [] and outcome.verdict == "outage"


@pytest.mark.parametrize("interval", [5, 30])
def test_a_predecessor_still_in_progress_is_never_taken_for_a_healthy_successor(interval):
    """Dispatched by the worker's final step, the supervisor still sees that
    run in_progress after PREDECESSOR_WAIT, and nothing has checked since.
    The supervised run is not a successor: it must not read as 'healthy'
    (even while no monitor is due a check), and nothing is dispatched
    beside it while it holds the queue."""
    world = World(pred_status="in_progress", monitors=[Monitor(interval=interval)],
                  last_check=T0 - timedelta(minutes=1))
    outcome = world.supervise()
    assert outcome.verdict == "outage"
    assert not any("healthy" in line for line in world.log)
    assert world.dispatches == []
    assert len(world.issues) == 1


def test_a_successor_running_beside_a_hung_predecessor_still_counts():
    """The same hung predecessor, but a real successor is in progress and
    no monitor is due yet: that successor (not the predecessor) is the
    evidence, so this is healthy."""
    world = World(pred_status="in_progress", monitors=[Monitor(interval=30)], last_check=T0 - timedelta(minutes=1))
    world.successor(start_after=timedelta(seconds=30))
    assert world.supervise().verdict == "healthy"
    assert world.dispatches == []


# ── Missing, failed and stalled successors ───────────────────────────────
def test_a_missing_successor_is_dispatched_after_the_grace_period():
    world = World()                                    # the handover dispatch never created a run
    world.recovery_that_checks()
    outcome = world.supervise()
    assert outcome.verdict == "recovered" and len(world.dispatches) == 1
    assert world.dispatches[0] - T0 >= sup.GRACE


@pytest.mark.parametrize("ending", ["failure", "cancelled", "timed_out"])
def test_a_run_that_ended_badly_without_a_successor_is_replaced_once(ending):
    """A lost runner ends as ``failure``; a cancelled or timed-out job as
    named. None started a successor. A second supervisor for the same run (the
    last step's dispatch was accepted although it looked refused) adds none."""
    world = World()
    world.pred["conclusion"] = ending
    world.recovery_that_checks()
    assert world.supervise().verdict == "recovered" and len(world.dispatches) == 1
    assert world.supervise().recoveries == 0 and len(world.dispatches) == 1
    assert world.issues == []


def test_a_successor_that_fails_before_its_first_check_is_replaced():
    world = World()
    world.successor(start_after=timedelta(seconds=30), conclusion_after=timedelta(minutes=1, seconds=30),
                    conclusion="failure")
    world.recovery_that_checks()
    outcome = world.supervise()
    assert outcome.verdict == "recovered" and len(world.dispatches) == 1


def test_a_successor_that_runs_but_never_checks_is_reported_not_duplicated():
    world = World()
    world.successor(start_after=timedelta(seconds=30))          # in progress forever, no check
    outcome = world.supervise()
    assert outcome.verdict == "outage" and world.dispatches == []


def test_recovery_attempts_are_bounded():
    world = World()
    world.on_dispatch = lambda: None                            # dispatch accepted, nothing ever appears
    outcome = world.supervise()
    assert outcome.verdict == "outage"
    assert len(world.dispatches) == sup.MAX_RECOVERIES
    gaps = [b - a for a, b in zip(world.dispatches, world.dispatches[1:])]
    assert all(gap >= sup.GRACE for gap in gaps)


def test_a_crash_loop_is_not_fed_more_dispatches():
    world = World()
    for n in range(3):
        world.add_run(number=1170 + n, status="completed", conclusion="failure",
                      created=T0 - timedelta(minutes=10 * (n + 1)))
    outcome = world.supervise()
    assert outcome.verdict == "outage" and world.dispatches == []
    assert "not dispatching into a broken workflow" in world.issues[0]["body"]


# ── Errors on the way ────────────────────────────────────────────────────
def test_a_github_outage_never_triggers_a_blind_dispatch():
    world = World()
    world.fail_runs_api = True
    outcome = world.supervise()
    assert world.dispatches == [] and outcome.verdict == "outage"


def test_an_unreadable_store_still_recovers_on_github_evidence():
    world = World()
    world.fail_store = True
    world.successor(start_after=timedelta(days=1), conclusion_after=timedelta(minutes=3),
                    conclusion="startup_failure")
    outcome = world.supervise()
    assert len(world.dispatches) >= 1                           # the missing successor is still replaced
    assert outcome.verdict == "outage"                          # but without a recorded check, it says so
    assert "could not be read" in world.issues[0]["body"]


def test_an_issue_api_failure_still_emails():
    world = World()
    world.fail_issues = True
    world.successor(start_after=timedelta(hours=2))
    assert world.supervise().verdict == "outage"
    assert [to for to, _ in world.mail] == ["operator@example.com"]


# ── Alerts: one per outage, resolved on recovery ─────────────────────────
def test_an_open_outage_is_not_emailed_twice():
    world = World()
    world.successor(start_after=timedelta(hours=5))
    world.supervise()
    first = list(world.mail)
    world.pred = world.add_run(number=1185, status="completed", conclusion="success",
                               created=world.now - timedelta(minutes=50), updated=world.now)
    world.supervise()
    assert len(world.issues) == 1 and world.mail == first


def test_recovery_closes_the_outage_issue_and_says_so_once():
    world = World()
    world.successor(start_after=timedelta(hours=5))
    world.supervise()
    world.pred = world.add_run(number=1185, status="completed", conclusion="success",
                               created=world.now - timedelta(minutes=50), updated=world.now)
    world.successor(start_after=timedelta(seconds=30), first_check_after=timedelta(minutes=2), number=1186)
    world.runs = [r for r in world.runs if r["run_number"] != 1183]
    assert world.supervise().verdict == "healthy"
    assert world.issues[0]["state"] == "closed"
    assert "checking BookMyShow again" in world.comments[0][1]
    assert [s for _, s in world.mail][-1] == "TicketRadar monitoring is checking again"


def test_the_release_watch_owner_is_emailed_with_the_operator():
    allu = Monitor()
    allu.release = True
    world = World(monitors=[allu, Monitor("other", email="someone-else@example.com")])
    world.successor(start_after=timedelta(hours=2))
    world.supervise()
    assert sorted(to for to, _ in world.mail) == ["operator@example.com", "watcher@example.com"]


# ── Nothing to supervise; monitors not yet due ───────────────────────────
def test_nothing_running_is_idle_and_quiet():
    world = World(monitors=[Monitor(running=False)])
    assert world.supervise().verdict == "idle"
    assert world.dispatches == [] and world.issues == [] and world.mail == []


def test_a_monitor_that_expires_during_supervision_is_not_an_outage():
    world = World()
    world.at(timedelta(minutes=3), lambda: setattr(world.monitors[0], "_running", False))
    assert world.supervise().verdict == "idle" and world.issues == []


def test_a_long_interval_monitor_not_yet_due_is_healthy_once_the_successor_runs():
    """A 30-minute monitor checked 2 minutes ago has nothing to record for
    28 minutes; a running successor is all the evidence there can be."""
    world = World(monitors=[Monitor(interval=30)], last_check=T0 - timedelta(minutes=2))
    world.successor(start_after=timedelta(seconds=40))
    outcome = world.supervise()
    assert outcome.verdict == "healthy" and world.dispatches == [] and world.issues == []


# ── Scheduled backstop (no supervised run) ──────────────────────────────
def test_a_scheduled_run_with_fresh_checks_exits_at_once():
    world = World(last_check=T0)
    start = world.now
    assert world.supervise(after_run_id=None).verdict == "healthy"
    assert world.now == start and world.dispatches == []


def test_a_scheduled_run_recovers_a_chain_that_died_without_its_last_step():
    world = World(last_check=T0 - timedelta(hours=3))
    world.recovery_that_checks()
    outcome = world.supervise(after_run_id=None)
    assert outcome.verdict == "recovered" and len(world.dispatches) == 1


def test_an_isolated_failed_check_is_progress_not_an_outage():
    """A failed check still records last_check_at: the worker is alive. Its
    own failure email (two in a row) is monitor.failure_alerts' business."""
    world = World()
    world.successor(start_after=timedelta(seconds=30), first_check_after=timedelta(minutes=2))
    world.states["allu"].consecutive_errors = 1
    assert world.supervise().verdict == "healthy" and world.mail == [] and world.issues == []


# ── Workflows ────────────────────────────────────────────────────────────
WF = Path(".github/workflows")


def test_every_worker_run_on_main_starts_the_supervisor_whatever_its_outcome():
    worker = yaml.safe_load((WF / "bookmyshow-monitor.yml").read_text())
    steps = worker["jobs"]["check"]["steps"]
    last = steps[-1]
    assert last["name"] == "Start the handover supervisor"
    assert last["if"] == "${{ always() && github.ref == 'refs/heads/main' }}"
    assert last["continue-on-error"] is True
    assert "monitor-supervisor.yml/dispatches" in last["run"] and "${GITHUB_RUN_ID}" in last["run"]
    assert "uses" not in last and "python" not in last["run"]          # no dependency on the job's setup
    assert steps[-2]["name"] == "Commit state"                         # after the publication step


def test_a_lost_runner_still_gets_a_supervisor():
    """The last step above never runs on a runner GitHub loses. A second job
    starts the supervisor then, and only then: skipped after a normal run.
    Seen on GitHub itself on 25 Dec with this job graph (PR #51): skipped after
    a success, a failure and a timeout, whose last step still runs."""
    jobs = yaml.safe_load((WF / "bookmyshow-monitor.yml").read_text())["jobs"]
    assert set(jobs) == {"check", "supervise-lost-run"}
    assert jobs["check"]["outputs"] == {"supervised": "${{ steps.supervise.outputs.dispatched }}"}
    last = jobs["check"]["steps"][-1]
    assert last["id"] == "supervise"
    # The output is written only after GitHub accepted the dispatch.
    assert last["run"].index("; then") < last["run"].index('dispatched=true" >> "$GITHUB_OUTPUT"')
    guard = jobs["supervise-lost-run"]
    assert guard["needs"] == "check" and "environment" not in guard and guard["permissions"] == {"actions": "write"}
    assert guard["if"] == ("${{ always() && github.ref == 'refs/heads/main' "
                           "&& needs.check.outputs.supervised != 'true' }}")
    (step,) = guard["steps"]
    assert "monitor-supervisor.yml/dispatches" in step["run"] and "${GITHUB_RUN_ID}" in step["run"]


def test_the_supervisor_workflow_is_its_own_queue_with_narrow_rights():
    wf = yaml.safe_load((WF / "monitor-supervisor.yml").read_text())
    assert wf["concurrency"] == {"group": "monitor-supervisor", "cancel-in-progress": False}
    assert wf["permissions"] == {"contents": "read", "actions": "write", "issues": "write"}
    (job,) = wf["jobs"].values()
    assert job["environment"] == "production"
    step = job["steps"][-1]
    assert step["run"] == "python -m monitor.supervisor"
    assert step["env"]["AFTER_RUN_ID"] == "${{ inputs.after_run_id }}"      # through env, never the script
    assert job["timeout-minutes"] * 60 > sup.MAX_SUPERVISE.total_seconds() + 300
    triggers = wf.get("on", wf.get(True))
    assert set(triggers) == {"workflow_dispatch", "schedule"}


def test_main_reads_the_run_id_only_when_it_is_a_number(monkeypatch):
    seen = {}
    monkeypatch.setenv("GITHUB_TOKEN", "fixture")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setattr(sup, "supervise", lambda **kw: seen.update(kw) or sup.Outcome("healthy"))
    for raw, expected in (("47890377448", 47890377448), ("", None), ("1; rm -rf /", None)):
        monkeypatch.setenv("AFTER_RUN_ID", raw)
        assert sup.main() == 0
        assert seen["after_run_id"] == expected


# ── A public repository: only the bot's own issue counts ─────────────────
def test_an_issue_anyone_opened_with_the_outage_title_does_not_silence_the_alert():
    """The repository is public. A look-alike issue must not make the
    supervisor think the outage was already announced."""
    world = World()
    world.issues.append({"number": 7, "title": sup.OUTAGE_TITLE, "body": "fake", "state": "open",
                         "user": {"login": "someone", "type": "User"}})
    world.successor(start_after=timedelta(hours=2))
    assert world.supervise().verdict == "outage"
    bot = [i for i in world.issues if i.get("user", {}).get("login") == "github-actions[bot]"]
    assert len(bot) == 1 and [to for to, _ in world.mail] == ["operator@example.com"]


def test_recovery_never_closes_someone_elses_issue():
    world = World()
    world.issues.append({"number": 7, "title": sup.OUTAGE_TITLE, "body": "fake", "state": "open",
                         "user": {"login": "someone", "type": "User"}})
    world.successor(start_after=timedelta(seconds=30), first_check_after=timedelta(minutes=2))
    assert world.supervise().verdict == "healthy"
    assert world.issues[0]["state"] == "open" and world.comments == [] and world.mail == []


# ── HIGH-1: only successful checks are progress, judged per monitor ──────
def _successor_that(world, *, every=timedelta(minutes=5), first=timedelta(minutes=1), how="check",
                    monitor_id="allu", count=12):
    """A successor that starts at once and, from ``first``, checks the monitor
    every ``every`` — successfully (``how="check"``) or not (``"failed_check"``)."""
    world.successor(start_after=timedelta(seconds=30))
    for n in range(count):
        world.at(first + every * n, lambda: getattr(world, how)(monitor_id))


def test_a_newer_check_time_from_a_failed_check_is_not_progress():
    """The audit's case: last_check_at moves (BookMyShow 429 every time) but
    nothing succeeds. Before: 'healthy' at the first failed check."""
    world = World()
    _successor_that(world, how="failed_check")
    outcome = world.supervise()
    assert outcome.verdict == "outage"
    assert not any("healthy" in line for line in world.log)
    assert world.dispatches == []                                      # the worker is running: no duplicate
    assert len(world.issues) == 1


def test_a_newer_successful_check_is_progress():
    world = World()
    _successor_that(world, how="check")
    assert world.supervise().verdict == "healthy"


def test_transient_429s_then_a_success_inside_the_window_raise_no_alert():
    world = World()
    world.successor(start_after=timedelta(seconds=30))
    world.at(timedelta(minutes=1), world.failed_check)
    world.at(timedelta(minutes=6), world.failed_check)
    world.at(timedelta(minutes=11), world.check)
    assert world.supervise().verdict == "healthy"
    assert world.issues == [] and world.mail == []


def test_one_healthy_monitor_does_not_hide_an_overdue_one():
    allu, other = Monitor("allu"), Monitor("other")
    world = World(monitors=[allu, other])
    _successor_that(world, how="check", monitor_id="allu")
    _successor_that(world, how="failed_check", monitor_id="other")
    outcome = world.supervise()
    assert outcome.verdict == "outage"
    assert "healthy" not in " ".join(world.log).split("verdict")[0] or not any(
        line.startswith("[supervisor] healthy") for line in world.log)


def test_monitors_with_different_due_times_are_each_respected():
    """A 5-minute monitor checked successfully after the handover, and a
    30-minute one checked 3 minutes before it (due in 27): healthy, without
    waiting for the 30-minute one."""
    fast, slow = Monitor("allu", interval=5), Monitor("slow", interval=30)
    world = World(monitors=[fast, slow])
    world.states["slow"].last_success_at = world.states["slow"].last_check_at = T0 - timedelta(minutes=3)
    _successor_that(world, how="check", monitor_id="allu")
    start = world.now
    assert world.supervise().verdict == "healthy"
    assert world.now - start < timedelta(minutes=5)


def test_a_slow_monitor_falling_due_must_also_succeed():
    """The 30-minute monitor falls due during supervision and only fails:
    the 5-minute monitor's successes do not make it healthy."""
    fast, slow = Monitor("allu", interval=5), Monitor("slow", interval=30)
    world = World(monitors=[fast, slow])
    # Due 30 s after the handover — before the 5-minute monitor's first success.
    world.states["slow"].last_success_at = world.states["slow"].last_check_at = \
        T0 - timedelta(minutes=29, seconds=30)
    _successor_that(world, how="check", monitor_id="allu")
    _successor_that(world, how="failed_check", monitor_id="slow", first=timedelta(seconds=40))
    assert world.supervise().verdict == "outage"


def test_a_worker_that_starts_but_never_succeeds_is_an_outage_not_a_duplicate():
    world = World()
    world.successor(start_after=timedelta(seconds=30))               # in progress, never checks
    outcome = world.supervise()
    assert outcome.verdict == "outage" and world.dispatches == []


def test_an_unreadable_store_is_never_healthy():
    world = World()
    world.fail_store = True
    _successor_that(world, how="check")
    outcome = world.supervise()
    assert outcome.verdict == "outage"
    assert "could not be read" in world.issues[0]["body"]


def test_an_expected_idle_period_is_healthy_without_a_check():
    """Nothing is due (a 30-minute monitor checked 2 minutes ago) and the
    successor is running: healthy, no false outage."""
    world = World(monitors=[Monitor(interval=30)], last_check=T0 - timedelta(minutes=2))
    world.successor(start_after=timedelta(seconds=40))
    assert world.supervise().verdict == "healthy" and world.issues == []


def test_recovery_after_a_real_success_closes_the_outage():
    world = World()
    _successor_that(world, how="failed_check", count=3)
    assert world.supervise().verdict == "outage"
    world.pred = world.add_run(number=1185, status="completed", conclusion="success",
                               created=world.now - timedelta(minutes=50), updated=world.now)
    world.runs = [r for r in world.runs if r["run_number"] != 1183]
    world.successor(start_after=timedelta(seconds=30), first_check_after=timedelta(minutes=1), number=1186)
    assert world.supervise().verdict == "healthy"
    assert world.issues[0]["state"] == "closed"
    assert [s for _, s in world.mail][-1] == "TicketRadar monitoring is checking again"


def test_a_scheduled_run_flags_a_monitor_whose_recent_checks_all_failed():
    """Scheduled backstop: last_check_at is fresh (failures) but the last
    success is an hour old — stale by its successes, not its attempts."""
    world = World(last_check=T0 - timedelta(hours=1))
    world.states["allu"].last_check_at = T0                           # a failed attempt just now
    world.successor(start_after=timedelta(seconds=1))                  # a worker is running
    assert world.supervise(after_run_id=None).verdict == "outage"
    assert world.dispatches == []


# ── Review: unreadable ACTIVE monitors are never healthy, idle or absent ─
def test_one_readable_success_does_not_vouch_for_an_unreadable_monitor():
    world = World()
    world.unknown = {"broken"}
    _successor_that(world, how="check")
    outcome = world.supervise()
    assert outcome.verdict == "degraded" and not outcome.ok
    assert world.dispatches == []
    [issue] = world.issues
    assert "could not be read" in issue["body"] and "broken" not in issue["body"]


def test_all_active_monitors_unreadable_is_degraded_not_idle_and_dispatches_nothing():
    world = World(monitors=[])
    world.unknown = {"a", "b"}
    outcome = world.supervise()
    assert outcome.verdict == "degraded" and world.dispatches == []
    assert "2 running monitor record(s) could not be read" in world.issues[0]["body"]


def test_a_monitor_becoming_unreadable_during_assessment_blocks_healthy():
    world = World()
    world.successor(start_after=timedelta(seconds=30))
    world.at(timedelta(seconds=40), lambda: world.unknown.add("went-bad"))
    world.at(timedelta(minutes=1, seconds=30), world.check)
    assert world.supervise().verdict == "degraded"


def test_an_unreadable_store_is_not_degraded_but_unknown_progress():
    world = World()
    world.fail_store = True
    world.successor(start_after=timedelta(hours=2))
    assert world.supervise().verdict == "outage"                       # never healthy, never idle


def test_scheduled_and_handover_paths_agree_on_unreadable_records():
    fresh = World(last_check=T0)
    fresh.unknown = {"broken"}
    assert fresh.supervise(after_run_id=None).verdict == "degraded"
    healthy = World(last_check=T0)
    assert healthy.supervise(after_run_id=None).verdict == "healthy"
    handover = World()
    _successor_that(handover, how="check")
    assert handover.supervise().verdict == "healthy"                   # fully readable: still healthy


def test_degraded_is_alerted_once_and_clears_when_everything_reads_again():
    world = World()
    world.unknown = {"broken"}
    _successor_that(world, how="check")
    world.supervise()
    world.pred = world.add_run(number=1185, status="completed", conclusion="success",
                               created=world.now - timedelta(minutes=50), updated=world.now)
    world.unknown = {"broken"}
    world.supervise()
    assert len([i for i in world.issues]) == 1                          # no second issue
    world.unknown = set()
    world.pred = world.add_run(number=1186, status="completed", conclusion="success",
                               created=world.now - timedelta(minutes=50), updated=world.now)
    _successor_that(world, how="check")
    assert world.supervise().verdict == "healthy"
    assert world.issues[0]["state"] == "closed"


# ── Review: the running-successor shortcut never vouches for unknown records ─
def test_a_running_successor_does_not_make_an_unreadable_monitor_healthy():
    """Codex's exact case: one ACTIVE record unreadable, the readable one not
    due yet, and a successor worker running. Not healthy, no dispatch."""
    world = World(pred_status="in_progress", monitors=[Monitor(interval=30)], last_check=T0 - timedelta(minutes=1))
    world.unknown = {"unreadable"}
    world.successor(start_after=timedelta(seconds=30))
    outcome = world.supervise()
    assert outcome.verdict == "degraded" and not outcome.ok
    assert not any("healthy" in line for line in world.log)
    assert world.dispatches == []                                   # a successor runs: never a duplicate


def test_control_a_running_successor_with_everything_readable_and_not_due_is_healthy():
    world = World(pred_status="in_progress", monitors=[Monitor(interval=30)], last_check=T0 - timedelta(minutes=1))
    world.successor(start_after=timedelta(seconds=30))
    assert world.supervise().verdict == "healthy"
    assert world.dispatches == []


def test_scheduled_and_handover_agree_when_a_successor_runs_beside_an_unknown_record():
    handover = World(pred_status="in_progress", monitors=[Monitor(interval=30)], last_check=T0 - timedelta(minutes=1))
    handover.unknown = {"x"}
    handover.successor(start_after=timedelta(seconds=30))
    scheduled = World(monitors=[Monitor(interval=30)], last_check=T0 - timedelta(minutes=1))
    scheduled.unknown = {"x"}
    scheduled.successor(start_after=timedelta(seconds=30))
    assert handover.supervise().verdict == scheduled.supervise(after_run_id=None).verdict == "degraded"


# ── Review: the shortcut's OWN guard (not the earlier degraded branch) ────
def _readable_waiting_health():
    return sup.Health(waiting=["m"], next_due=T0 + timedelta(hours=1))


def test_the_successor_shortcut_predicate_refuses_while_any_record_is_unknown():
    """Every other input says healthy; only the unknown record differs."""
    health, successors = _readable_waiting_health(), [{"id": 1, "status": "in_progress"}]
    snapshot = ([], {}, set())
    assert sup._successor_vouches(snapshot, set(), health, successors, T0) is True        # control
    assert sup._successor_vouches(snapshot, {"unreadable"}, health, successors, T0) is False
    assert sup._successor_vouches(None, set(), health, successors, T0) is False            # store unread


def test_the_supervise_loop_reaches_the_shortcut_with_an_unknown_record_and_it_refuses(monkeypatch):
    """Drives supervise() past the degraded branch into the shortcut itself:
    ``settled`` reads False when the degraded branch asks (first read of each
    assessment) and True afterwards, so the shortcut is evaluated with an
    unreadable ACTIVE record and an otherwise-healthy successor."""
    reads: dict[int, int] = {}

    def settled(self):
        reads[id(self)] = reads.get(id(self), 0) + 1
        return reads[id(self)] > 1
    monkeypatch.setattr(sup.Health, "settled", property(settled))
    calls = []
    real = sup._successor_vouches

    def spy(snapshot, unknown, health, successors, at):
        verdict = real(snapshot, unknown, health, successors, at)
        calls.append((set(unknown), bool(successors), health.settled, verdict))
        return verdict
    monkeypatch.setattr(sup, "_successor_vouches", spy)
    world = World(pred_status="in_progress", monitors=[Monitor(interval=30)], last_check=T0 - timedelta(minutes=1))
    world.unknown = {"unreadable"}
    world.successor(start_after=timedelta(seconds=30))
    outcome = world.supervise()
    reached = [c for c in calls if c[1] and c[2]]
    assert reached, "the shortcut was never evaluated with a running successor"
    assert all(u == {"unreadable"} and verdict is False for u, _, _, verdict in reached)
    assert outcome.verdict != "healthy" and not any("healthy:" in line for line in world.log)
    assert world.dispatches == []                                   # a successor runs: no duplicate


def test_the_supervise_loop_takes_the_shortcut_when_everything_is_readable(monkeypatch):
    calls = []
    real = sup._successor_vouches

    def spy(*a):
        calls.append(real(*a))
        return calls[-1]
    monkeypatch.setattr(sup, "_successor_vouches", spy)
    world = World(pred_status="in_progress", monitors=[Monitor(interval=30)], last_check=T0 - timedelta(minutes=1))
    world.successor(start_after=timedelta(seconds=30))
    assert world.supervise().verdict == "healthy" and True in calls  # decided by the shortcut
    assert world.dispatches == []
