"""The catalogue sync's trigger: the monitor's segment chain, four slots a
day, one sync per slot, with the cron as the fallback.

GitHub's scheduler creates few of this repository's scheduled runs, and a
``workflow_run`` trigger never fires for segments dispatched with
``GITHUB_TOKEN``. So a segment ending in one of the 01, 07, 13 and 19 UTC
hours dispatches the catalogue workflow itself (``scheduled: true``), after
its own handover. These tests pin the workflow's shape, the worker's
dispatch, and show by simulation that a 50-minute segment chain gives
exactly one sync in each slot, and that a late cron run never adds a second.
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
from monitor import worker  # noqa: E402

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


@pytest.mark.parametrize("event", ["worker", "schedule"])
@pytest.mark.parametrize("age,expected", [
    (timedelta(minutes=1), False),                  # 13:04: this slot (13:00) already synced
    (timedelta(minutes=5), False),                  # 13:00:00 exactly: inside the slot
    (timedelta(minutes=5, seconds=1), False),       # 12:59:59: before the slot, but under MIN_GAP
    (timedelta(minutes=59, seconds=59), False),
    (due.MIN_GAP, True),                            # 12:05: before the slot, an hour old
    (timedelta(hours=4, minutes=59), True),         # 08:06: the previous slot's late cron run
    (timedelta(hours=6), True), (timedelta(days=3), True)])
def test_other_events_are_due_only_when_this_slot_has_not_synced(tmp_path, event, age, expected):
    f = tmp_path / "catalogue.json"
    write_sync(f, NOW - age)
    assert due.is_due(f, event, NOW)[0] is expected


def test_the_newest_city_sync_counts_and_unreadable_ones_are_ignored(tmp_path):
    f = tmp_path / "catalogue.json"
    write_sync(f, NOW - timedelta(hours=9), mumbai={"at": (NOW - timedelta(minutes=4)).isoformat()},
               broken={"at": 0}, naive={"at": "2026-12-02T13:00:00"}, missing={})
    assert due.is_due(f, "schedule", NOW)[0] is False                # mumbai synced in this slot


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
def test_the_triggers_are_the_fallback_cron_and_dispatch():
    wf = load("catalogue-sync.yml")
    on = wf["on"]
    assert set(on) == {"schedule", "workflow_dispatch"}                    # no workflow_run: it never fires
    assert [c["cron"] for c in on["schedule"]] == ["17 1,7,13,19 * * *"]   # same four slots, off the hour
    inputs = on["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"city", "probe", "no_detail", "scheduled"}
    assert inputs["scheduled"] == {"description": inputs["scheduled"]["description"],
                                   "type": "boolean", "default": False}   # a person's dispatch: always due
    assert wf["concurrency"] == {"group": "catalogue-sync", "cancel-in-progress": False}
    assert wf["permissions"] == {"contents": "write"}


def test_a_scheduled_dispatch_is_checked_like_the_cron_and_a_manual_one_is_not():
    [check] = [s for s in load("catalogue-sync.yml")["jobs"]["due"]["steps"] if s.get("id") == "due"]
    event = check["env"]["EVENT"]
    assert event == ("${{ (github.event_name == 'workflow_dispatch' && inputs.scheduled) && 'worker' "
                     "|| github.event_name }}")
    assert "if" not in load("catalogue-sync.yml")["jobs"]["due"]                # every trigger reaches the check
    f = Path(__file__)                                                         # any readable path; only event matters
    assert due.is_due(f, "workflow_dispatch", NOW)[0] is True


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


# ── the worker's dispatch ──────────────────────────────────────────────────
@pytest.fixture
def dispatches(monkeypatch):
    calls = []
    monkeypatch.setattr(worker, "dispatch_workflow",
                        lambda wf, inputs=None, ref="": (calls.append((wf, inputs, ref)), (True, "ok"))[1])
    monkeypatch.delenv("GITHUB_REF_NAME", raising=False)
    return calls


@pytest.mark.parametrize("hour", range(24))
def test_a_segment_dispatches_the_catalogue_only_in_its_four_hours(dispatches, hour):
    for minute in (0, 29, 59):
        at = datetime(2026, 12, 3, hour, minute, tzinfo=UTC)
        assert worker.start_catalogue_sync(at) is (hour in SLOTS)
    expected = [("catalogue-sync.yml", {"scheduled": "true"}, "main")] * 3 if hour in SLOTS else []
    assert dispatches == expected


def test_the_hours_are_utc_whatever_zone_the_clock_gives(dispatches):
    ist = timezone(timedelta(hours=5, minutes=30))
    assert worker.start_catalogue_sync(datetime(2026, 12, 3, 6, 45, tzinfo=ist)) is True    # 01:15 UTC
    assert worker.start_catalogue_sync(datetime(2026, 12, 3, 1, 15, tzinfo=ist)) is True    # 19:45 UTC, 2 Dec
    assert worker.start_catalogue_sync(datetime(2026, 12, 3, 2, 30, tzinfo=ist)) is False   # 21:00 UTC
    assert worker.start_catalogue_sync(datetime(2026, 12, 3, 12, 0, tzinfo=ist)) is False   # 06:30 UTC


def test_a_segment_of_another_branch_starts_no_catalogue_sync(dispatches, monkeypatch):
    monkeypatch.setenv("GITHUB_REF_NAME", "feature")
    assert worker.start_catalogue_sync(datetime(2026, 12, 3, 7, 5, tzinfo=UTC)) is False and dispatches == []


@pytest.mark.parametrize("failure", ["refused", "raises"])
def test_a_failed_catalogue_dispatch_is_contained_and_tried_once(monkeypatch, capsys, failure):
    calls = []

    def dispatch(wf, inputs=None, ref=""):
        calls.append(wf)
        if failure == "raises":
            raise RuntimeError("boom")
        return False, "GitHub refused the dispatch."

    monkeypatch.setattr(worker, "dispatch_workflow", dispatch)
    monkeypatch.delenv("GITHUB_REF_NAME", raising=False)
    assert worker.start_catalogue_sync(datetime(2026, 12, 3, 13, 4, tzinfo=UTC)) is False
    assert calls == ["catalogue-sync.yml"]                                    # one attempt, no retry wait
    assert "::warning::catalogue sync not dispatched" in capsys.readouterr().out


# ── by simulation: one sync per slot ───────────────────────────────────────
@pytest.mark.parametrize("duration", [2, 10, 25])
@pytest.mark.parametrize("offset_min", [0, 7, 23, 41, 49])
@pytest.mark.parametrize("period", [timedelta(minutes=50, seconds=5), timedelta(minutes=50, seconds=40)])
def test_a_segment_chain_syncs_once_in_each_slot(tmp_path, offset_min, period, duration, monkeypatch):
    """Every segment end goes through the worker's own hour check and the
    workflow's due check ("worker" event); a sync records its time when it
    ends, up to the job's 25-minute limit."""
    f = tmp_path / "catalogue.json"
    write_sync(f, None)
    started = []
    monkeypatch.setattr(worker, "dispatch_workflow",
                        lambda wf, inputs=None, ref="": (started.append(1), (True, "ok"))[1])
    monkeypatch.delenv("GITHUB_REF_NAME", raising=False)
    syncs = []
    t = datetime(2026, 12, 3, tzinfo=UTC) + timedelta(minutes=offset_min)
    end = t + timedelta(days=3)
    while t < end:
        if worker.start_catalogue_sync(t) and due.is_due(f, "worker", t)[0]:
            write_sync(f, t + timedelta(minutes=duration))
            syncs.append(t)
        t += period
    per_day = {}
    for s in syncs:
        per_day.setdefault(s.date(), []).append(s.hour)
    assert per_day and all(hours == list(SLOTS) for hours in per_day.values()), per_day
    assert len(started) >= len(syncs)                                          # extra dispatches are absorbed


def test_two_segments_in_one_hour_sync_once(tmp_path):
    f = tmp_path / "catalogue.json"
    write_sync(f, datetime(2026, 12, 3, 1, 5, tzinfo=UTC))
    first, second = datetime(2026, 12, 3, 7, 2, tzinfo=UTC), datetime(2026, 12, 3, 7, 52, tzinfo=UTC)
    assert due.is_due(f, "worker", first)[0] is True
    write_sync(f, first + timedelta(minutes=12))
    assert due.is_due(f, "worker", second)[0] is False


def test_a_late_cron_run_does_not_sync_a_slot_twice_but_covers_a_slot_nobody_synced(tmp_path):
    f = tmp_path / "catalogue.json"
    synced = datetime(2026, 12, 3, 13, 12, tzinfo=UTC)
    write_sync(f, synced)
    late = datetime(2026, 12, 3, 16, 40, tzinfo=UTC)          # the 13:17 cron, delivered 3 h late
    assert due.is_due(f, "schedule", late)[0] is False
    write_sync(f, datetime(2026, 12, 3, 7, 5, tzinfo=UTC))     # no segment ran in the 13 slot
    assert due.is_due(f, "schedule", late)[0] is True


# Production, 2 Dec and 3–4 Dec: the cron run GitHub delivered late for one
# slot recorded its sync a few hours into the gap; the next slot's segment
# ends must still sync. A plain "five hours since the last sync" rule refused
# both of these.
@pytest.mark.parametrize("synced,segment_end", [
    ("2026-12-02T04:22:29+00:00", "2026-12-02T07:23:41+00:00"),   # run #237 (01:00 slot, 3 h late) → 07 slot
    ("2026-12-03T20:12:09+00:00", "2026-12-04T01:09:37+00:00"),   # run #239 (19:17 cron, 54 min late) → 01 slot
])
def test_a_late_cron_run_never_takes_the_next_slot_s_sync_away(tmp_path, synced, segment_end):
    f = tmp_path / "catalogue.json"
    write_sync(f, datetime.fromisoformat(synced))
    ok, why = due.is_due(f, "worker", datetime.fromisoformat(segment_end))
    assert ok is True, why


@pytest.mark.parametrize("late_hours", [0.5, 1.5, 3, 4.75, 5.5])
@pytest.mark.parametrize("offset_min", [0, 23, 49])
def test_a_chain_with_late_cron_runs_still_syncs_every_slot_once(tmp_path, monkeypatch, late_hours, offset_min):
    """The segment chain plus every slot's cron run delivered ``late_hours``
    late: each slot gets exactly one sync from the chain — the late cron run
    adds none and takes none away — except where the late run lands inside
    the next slot before that slot's first segment end, when it *is* that
    slot's sync."""
    f = tmp_path / "catalogue.json"
    write_sync(f, None)
    monkeypatch.setattr(worker, "dispatch_workflow", lambda wf, inputs=None, ref="": (True, "ok"))
    monkeypatch.delenv("GITHUB_REF_NAME", raising=False)
    start = datetime(2026, 12, 3, tzinfo=UTC)
    events = []
    t = start + timedelta(minutes=offset_min)
    while t < start + timedelta(days=3):
        if worker.start_catalogue_sync(t):
            events.append((t, "worker"))
        t += timedelta(minutes=50, seconds=10)
    for day in range(3):
        for h in SLOTS:
            events.append((start + timedelta(days=day, hours=h, minutes=17) + timedelta(hours=late_hours), "schedule"))
    synced = []
    for at, event in sorted(events):
        if due.is_due(f, event, at)[0]:
            write_sync(f, at + timedelta(minutes=2))
            synced.append(due.slot_start(at))
    assert len(synced) == len(set(synced)), synced                          # never twice in a slot
    first_slot = due.slot_start(start + timedelta(hours=1, minutes=offset_min) + timedelta(minutes=51))
    expected = {start + timedelta(days=d, hours=h) for d in range(3) for h in SLOTS}
    assert {s for s in expected if s >= first_slot} <= set(synced)          # every slot synced


@pytest.mark.parametrize("stamp,start", [
    ("2026-12-03T01:00:00+00:00", "2026-12-03T01:00:00+00:00"), ("2026-12-03T06:59:59+00:00", "2026-12-03T01:00:00+00:00"),
    ("2026-12-03T19:30:00+00:00", "2026-12-03T19:00:00+00:00"), ("2026-12-04T00:59:59+00:00", "2026-12-03T19:00:00+00:00"),
    ("2026-12-04T06:00:00+05:30", "2026-12-04T00:30:00+05:30"),   # an IST clock: 00:30Z → 19:00Z the day before
])
def test_the_slot_start_is_the_latest_slot_hour_in_utc(stamp, start):
    assert due.slot_start(datetime.fromisoformat(stamp)) == datetime.fromisoformat(start)


# ── slot boundaries, a slow GitHub, and searchable logs (PR #18 completion) ──
@pytest.mark.parametrize("stamp,expected", [
    ("00:59:59", False), ("01:00:00", True), ("01:59:59", True), ("02:00:00", False),
    ("06:59:59", False), ("07:00:00", True), ("07:59:59", True), ("08:00:00", False),
    ("12:59:59", False), ("13:00:00", True), ("13:59:59", True), ("14:00:00", False),
    ("18:59:59", False), ("19:00:00", True), ("19:59:59", True), ("20:00:00", False),
])
def test_the_slot_boundaries_are_whole_utc_hours(dispatches, stamp, expected):
    h, m, s = map(int, stamp.split(":"))
    assert worker.start_catalogue_sync(datetime(2026, 12, 3, h, m, s, tzinfo=UTC)) is expected
    assert len(dispatches) == int(expected)


def test_a_slow_github_holds_the_ending_segment_no_longer_than_the_budget(monkeypatch, capsys):
    """PyGithub's own timeout (15 s) and retries (10) could hold the run for
    minutes; the queued next segment starts only when this run ends."""
    import threading
    import time as _time

    release = threading.Event()
    monkeypatch.setattr(worker, "dispatch_workflow",
                        lambda wf, inputs=None, ref="": (release.wait(5), (True, "ok"))[1])
    monkeypatch.delenv("GITHUB_REF_NAME", raising=False)
    began = _time.monotonic()
    assert worker.start_catalogue_sync(datetime(2026, 12, 3, 7, 1, tzinfo=UTC), budget=0.2) is False
    assert _time.monotonic() - began < 1.5
    release.set()
    out = capsys.readouterr().out
    assert "::warning::catalogue sync not dispatched — no answer from GitHub within 0.2s" in out
    assert worker.CATALOGUE_DISPATCH_SECONDS <= 30


def test_the_logs_are_searchable(dispatches, capsys):
    worker.start_catalogue_sync(datetime(2026, 12, 3, 19, 4, tzinfo=UTC))
    assert "[worker] catalogue sync: dispatched" in capsys.readouterr().out


def test_the_ui_s_manual_dispatch_never_sets_scheduled():
    """The app's "Refresh catalogue" sends only a city: a person's dispatch
    is always due, never checked against the slot guard."""
    import inspect

    from monitor import dispatch as ui_dispatch

    source = inspect.getsource(ui_dispatch)
    assert "scheduled" not in source and ui_dispatch.CATALOGUE_WORKFLOW == "catalogue-sync.yml"
