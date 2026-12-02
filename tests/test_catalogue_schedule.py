"""The catalogue sync's trigger: the monitor's segment chain, four slots a
day, one sync per slot, with the cron as the fallback.

GitHub's scheduler creates few of this repository's scheduled runs, so the
segments of "BookMyShow monitor" (each dispatches the next, every ~50
minutes) are the clock. These tests pin the workflow's shape and show, by
simulation, that a 50-minute segment chain gives exactly one sync in each of
the 01, 07, 13 and 19 UTC hours, and that a late cron run never adds a
second sync to a slot.
"""

from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"
sys.path.insert(0, str(ROOT / "tools"))
import catalogue_due as due  # noqa: E402

UTC = timezone.utc
SLOTS = (1, 7, 13, 19)


def load(name):
    doc = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    doc["on"] = doc.pop(True, doc.get("on"))      # YAML 1.1 reads `on:` as True
    return doc


def write_sync(path: Path, at: datetime | None, **extra) -> None:
    sync = {"hyderabad": {"status": "OK", "at": at.isoformat()}} if at else {}
    sync.update(extra)
    path.write_text(json.dumps({"movies": [], "updated_at": None, "sync": sync}), encoding="utf-8")


# ── the due check ──────────────────────────────────────────────────────────
NOW = datetime(2026, 12, 2, 13, 5, tzinfo=UTC)


def test_a_manual_dispatch_is_always_due(tmp_path):
    f = tmp_path / "catalogue.json"
    write_sync(f, NOW - timedelta(minutes=1))
    assert due.is_due(f, "workflow_dispatch", NOW)[0] is True


@pytest.mark.parametrize("event", ["workflow_run", "schedule"])
@pytest.mark.parametrize("age,expected", [(timedelta(minutes=1), False), (timedelta(hours=4, minutes=59), False),
                                          (due.MIN_GAP, True), (timedelta(hours=6), True), (timedelta(days=3), True)])
def test_other_events_are_due_only_when_the_last_sync_is_old_enough(tmp_path, event, age, expected):
    f = tmp_path / "catalogue.json"
    write_sync(f, NOW - age)
    assert due.is_due(f, event, NOW)[0] is expected


def test_the_newest_city_sync_counts_and_unreadable_ones_are_ignored(tmp_path):
    f = tmp_path / "catalogue.json"
    write_sync(f, NOW - timedelta(hours=9), mumbai={"at": (NOW - timedelta(hours=1)).isoformat()},
               broken={"at": 0}, naive={"at": "2026-12-02T13:00:00"}, missing={})
    assert due.is_due(f, "workflow_run", NOW)[0] is False            # mumbai synced an hour ago


@pytest.mark.parametrize("content", [None, "", "not json", "[]", '{"sync": null}', '{"sync": {}}'])
def test_no_readable_previous_sync_never_blocks_the_sync(tmp_path, content):
    f = tmp_path / "catalogue.json"
    if content is not None:
        f.write_text(content, encoding="utf-8")
    assert due.is_due(f, "workflow_run", NOW)[0] is True


def test_the_script_prints_a_step_output_and_uses_only_the_standard_library(tmp_path):
    f = tmp_path / "catalogue.json"
    write_sync(f, datetime.now(UTC) - timedelta(minutes=5))
    out = subprocess.run([sys.executable, str(ROOT / "tools/catalogue_due.py"), str(f), "workflow_run"],
                         capture_output=True, text=True, check=True)
    assert out.stdout == "due=false\n" and "not due" in out.stderr
    tree = ast.parse((ROOT / "tools/catalogue_due.py").read_text(encoding="utf-8"))
    imported = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | {
        a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert imported <= {"__future__", "json", "sys", "datetime", "pathlib"}


# ── the workflow ───────────────────────────────────────────────────────────
def test_the_triggers_are_the_segment_chain_the_fallback_cron_and_dispatch():
    wf = load("catalogue-sync.yml")
    on = wf["on"]
    assert set(on) == {"schedule", "workflow_run", "workflow_dispatch"}
    assert [c["cron"] for c in on["schedule"]] == ["17 1,7,13,19 * * *"]   # same four slots, off the hour
    assert on["workflow_run"] == {"workflows": [load("bookmyshow-monitor.yml")["name"]], "types": ["completed"]}
    assert set(on["workflow_dispatch"]["inputs"]) == {"city", "probe", "no_detail"}
    assert wf["concurrency"] == {"group": "catalogue-sync", "cancel-in-progress": False}
    assert wf["permissions"] == {"contents": "write"}


def test_a_segment_outside_the_four_hours_starts_no_runner_and_others_pass_the_gate():
    gate = load("catalogue-sync.yml")["jobs"]["due"]["if"]
    assert "github.event_name != 'workflow_run'" in gate
    assert sorted(re.findall(r"'T(\d\d):'", gate)) == [f"{h:02d}" for h in SLOTS]
    assert set(re.findall(r"github\.event\.workflow_run\.(\w+)", gate)) == {"updated_at"}


def test_the_sync_runs_only_when_due_and_its_steps_are_unchanged():
    jobs = load("catalogue-sync.yml")["jobs"]
    assert set(jobs) == {"due", "sync"}
    sync = jobs["sync"]
    assert sync["needs"] == "due" and sync["if"] == "${{ needs.due.outputs.due == 'true' }}"
    assert sync["timeout-minutes"] == 25
    names = [s.get("name") or s.get("uses", "").split("@")[0] or s.get("run", "")[:30] for s in sync["steps"]]
    assert names == ["actions/checkout", "actions/setup-python", "pip install --require-hashes -",
                     "Probe listing strategies", "Sync catalogue", "Commit catalogue"]
    [check] = [s for s in jobs["due"]["steps"] if s.get("id") == "due"]
    assert "tools/catalogue_due.py data/catalogue.json" in check["run"] and ">> \"$GITHUB_OUTPUT\"" in check["run"]
    checkout = jobs["due"]["steps"][0]["with"]["sparse-checkout"].split()
    assert checkout == ["data/catalogue.json", "tools/catalogue_due.py"]


def test_the_monitor_workflow_knows_nothing_of_the_catalogue():
    text = (WORKFLOWS / "bookmyshow-monitor.yml").read_text(encoding="utf-8")
    assert "catalogue" not in text.lower()


# ── by simulation: one sync per slot ───────────────────────────────────────
def gate_passes(completed: datetime) -> bool:
    """The ``due`` job's ``if`` for a workflow_run event, on the run's
    ``updated_at`` (which GitHub gives as ``YYYY-MM-DDTHH:MM:SSZ``)."""
    stamp = completed.strftime("%Y-%m-%dT%H:%M:%SZ")
    return any(f"T{h:02d}:" in stamp for h in SLOTS)


@pytest.mark.parametrize("offset_min", [0, 7, 23, 41, 49])
@pytest.mark.parametrize("period", [timedelta(minutes=50, seconds=5), timedelta(minutes=50, seconds=40)])
def test_a_segment_chain_syncs_once_in_each_slot(tmp_path, offset_min, period):
    f = tmp_path / "catalogue.json"
    write_sync(f, None)
    start = datetime(2026, 12, 3, tzinfo=UTC) + timedelta(minutes=offset_min)
    syncs = []
    t = start
    while t < start + timedelta(days=3):
        if gate_passes(t) and due.is_due(f, "workflow_run", t)[0]:
            synced = t + timedelta(minutes=10)                  # the sync records its time when it ends
            write_sync(f, synced)
            syncs.append(t)
        t += period
    per_day = {}
    for s in syncs:
        per_day.setdefault(s.date(), []).append(s.hour)
    assert all(hours == list(SLOTS) for hours in per_day.values()), per_day


def test_a_late_cron_run_does_not_sync_a_slot_twice_but_covers_a_slot_nobody_synced(tmp_path):
    f = tmp_path / "catalogue.json"
    synced = datetime(2026, 12, 3, 13, 12, tzinfo=UTC)
    write_sync(f, synced)
    late = datetime(2026, 12, 3, 16, 40, tzinfo=UTC)          # the 13:17 cron, delivered 3 h late
    assert due.is_due(f, "schedule", late)[0] is False
    write_sync(f, datetime(2026, 12, 3, 7, 5, tzinfo=UTC))     # no segment ran in the 13 slot
    assert due.is_due(f, "schedule", late)[0] is True
