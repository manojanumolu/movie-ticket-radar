"""The catalogue's hourly heartbeat: a clock independent of GitHub's
scheduler and of the ticket monitors.

Production, 4 Dec 2026: GitHub created none of the 07 UTC slot's three
scheduled runs (07:17, 08:47, 10:37); that slot synced only through the
monitor worker's dispatch (run #241), which stops when the monitors expire.
The 13:17 run came 16 min late (run #242). Since 1 Dec GitHub has created
about two scheduled runs a day across the whole repository, against ~300 the
crons name.
"""

from __future__ import annotations

import ast
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"
sys.path.insert(0, str(ROOT / "tools"))
import catalogue_due as due  # noqa: E402
import catalogue_heartbeat as hb  # noqa: E402
from tests.test_catalogue_schedule import simulate, slots_of  # noqa: E402

UTC = timezone.utc
NOW = datetime(2026, 12, 4, 14, 0, tzinfo=UTC)


def load(name):
    doc = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    doc["on"] = doc.pop(True, doc.get("on"))
    return doc


class FakeApi:
    def __init__(self, created=None, alive=(), status=200, dispatch_status=204):
        self.created, self.alive, self.status, self.dispatch_status = created, set(alive), status, dispatch_status
        self.calls: list[tuple[str, str, dict | None]] = []

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        if method == "POST":
            return self.dispatch_status, None
        if path.startswith("/actions/runs/"):
            return (200, {"created_at": self.created}) if self.created else (404, None)
        state = path.split("status=")[1].split("&")[0]
        return self.status, {"total_count": int(state in self.alive)}

    def dispatched(self):
        return [(p.split("/")[3], (b or {}).get("inputs")) for m, p, b in self.calls if m == "POST"]


# ── tick ───────────────────────────────────────────────────────────────────
def test_after_the_hour_a_tick_starts_the_due_check_and_the_next_heartbeat():
    api = FakeApi(created=(NOW - timedelta(minutes=61)).isoformat().replace("+00:00", "Z"))
    said = hb.tick(api, "123", NOW)
    assert api.dispatched() == [("catalogue-sync.yml", {"scheduled": "true"}), ("catalogue-heartbeat.yml", None)]
    assert all(b["ref"] == "main" for m, _, b in api.calls if m == "POST")
    assert "dispatched" in said


@pytest.mark.parametrize("waited", [timedelta(seconds=8), timedelta(minutes=49, seconds=59)])
def test_without_the_wait_timer_the_chain_stops_instead_of_looping(waited):
    api = FakeApi(created=(NOW - waited).isoformat())
    said = hb.tick(api, "123", NOW)
    assert api.dispatched() == [] and said.startswith("stopped") and "wait timer" in said


def test_an_unreadable_run_stops_the_chain_without_dispatching():
    api = FakeApi(created=None)
    assert hb.tick(api, "123", NOW).startswith("stopped") and api.dispatched() == []


def test_a_failed_dispatch_is_reported_not_raised():
    api = FakeApi(created=(NOW - timedelta(hours=1)).isoformat(), dispatch_status=422)
    said = hb.tick(api, "123", NOW)
    assert "NOT dispatched" in said


# ── seed ───────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("state", hb.ALIVE)
def test_seed_leaves_a_live_chain_alone(state):
    api = FakeApi(alive={state})
    assert hb.seed(api).startswith("alive") and api.dispatched() == []


def test_seed_restarts_a_stopped_chain():
    api = FakeApi()
    assert hb.seed(api) == "started" and api.dispatched() == [("catalogue-heartbeat.yml", None)]


def test_seed_does_nothing_when_it_cannot_see():
    api = FakeApi(status=403)
    assert hb.seed(api).startswith("not checked") and api.dispatched() == []


def test_the_command_never_fails_its_job_and_acts_only_on_main(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_REF_NAME", "feature")
    assert hb.main(["x", "tick"]) == 0 and "not on main" in capsys.readouterr().out
    monkeypatch.setenv("GITHUB_REF_NAME", "main")
    monkeypatch.setattr(hb, "github", lambda token, repo: (_ for _ in ()).throw(RuntimeError("boom")))
    assert hb.main(["x", "seed"]) == 0
    monkeypatch.setattr(hb, "github", lambda token, repo: (lambda *a: (_ for _ in ()).throw(OSError("net"))))
    assert hb.main(["x", "tick"]) == 0
    assert capsys.readouterr().out.count("::warning::") == 2


def test_standard_library_only():
    tree = ast.parse((ROOT / "tools/catalogue_heartbeat.py").read_text(encoding="utf-8"))
    imported = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | {
        a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert imported <= {"__future__", "json", "os", "sys", "urllib.error", "urllib.request", "datetime", "typing"}


# ── the workflows ──────────────────────────────────────────────────────────
def test_the_heartbeat_workflow_waits_in_its_environment_and_has_no_schedule():
    wf = load("catalogue-heartbeat.yml")
    assert set(wf["on"]) == {"workflow_dispatch"}
    assert wf["concurrency"] == {"group": "catalogue-heartbeat", "cancel-in-progress": False}
    assert wf["permissions"] == {"actions": "write"}
    [job] = wf["jobs"].values()
    assert job["environment"] == "catalogue-heartbeat" and job["timeout-minutes"] == 5
    assert job["steps"][-1]["run"] == "python3 tools/catalogue_heartbeat.py tick"
    assert "secrets." not in (WORKFLOWS / "catalogue-heartbeat.yml").read_text(encoding="utf-8")


def test_every_catalogue_run_restarts_a_stopped_heartbeat_without_risking_its_due_check():
    job = load("catalogue-sync.yml")["jobs"]["due"]
    assert job["permissions"] == {"contents": "read", "actions": "write"}
    names = [s.get("id") or s.get("name") or s.get("uses", "") for s in job["steps"]]
    assert names[-2:] == ["due", "Keep the catalogue heartbeat going"]        # after the due output is written
    seed_step = job["steps"][-1]
    assert seed_step["continue-on-error"] is True and seed_step["run"] == "python3 tools/catalogue_heartbeat.py seed"


# ── by simulation: the heartbeat alone keeps every slot ────────────────────
def test_with_no_scheduled_run_and_no_monitor_the_heartbeat_syncs_every_slot_once(tmp_path):
    """4 Dec as it happened — no cron delivered, and the monitors gone (after
    10 Dec): an hourly heartbeat, at any phase, still syncs each slot once,
    within its first hour."""
    for phase in (0, 13, 41, 59):
        start = datetime(2026, 12, 5, 1, tzinfo=UTC) + timedelta(minutes=phase, seconds=7)
        ticks = [(start + timedelta(hours=h, seconds=12 * h), "worker") for h in range(70)]
        reads = simulate(tmp_path, ticks)
        assert len(reads) == 12 and len(set(slots_of(reads))) == 12
        assert all(r - due.slot_start(r) < timedelta(hours=1) for r in reads)


def test_the_hour_is_the_wait_timer_s_and_the_guard_sits_below_it():
    assert hb.MIN_WAIT == timedelta(minutes=50) < timedelta(hours=1)
