"""The catalogue sync's schedule: four six-hour slots a day, one sync per
slot, on its own crons — independent of the ticket monitors — with the
monitor's segment chain as an optional further fallback.

GitHub's scheduler drops and delays many events, so each slot has three cron
opportunities; the due rule (``tools/catalogue_due.py``) lets the first one
delivered sync and skips the rest. A ``workflow_run`` trigger never fires for
segments dispatched with ``GITHUB_TOKEN``, so a segment ending in a slot's
first hour dispatches the workflow itself (``scheduled: true``), after its
own handover. These tests pin the workflow's shape and the worker's
dispatch, and show by simulation of GitHub's queue that dropped, late,
duplicate and overlapping events give one read per slot, with or without a
monitor running.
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
SLOTS = tuple(range(1, 24, 2))      # twelve two-hour slots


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
    (timedelta(minutes=44, seconds=59), False),
    (due.MIN_GAP, True),                            # 12:20: before the slot, 45 minutes old
    (timedelta(hours=4, minutes=59), True),         # 08:06: the previous slot's late cron run
    (timedelta(hours=6), True), (timedelta(days=3), True)])
def test_other_events_are_due_only_when_this_slot_has_not_synced(tmp_path, event, age, expected):
    f = tmp_path / "catalogue.json"
    write_sync(f, NOW - age)
    assert due.is_due(f, event, NOW)[0] is expected


@pytest.mark.parametrize("record, minutes, expected", [
    ({"outcome": "incomplete", "outcome_why": "no room"}, 26, True),       # goes on in the next worker run
    ({"outcome": "incomplete", "outcome_why": "no room"}, 24, False),
    ({"outcome": "incomplete"}, 26, False),                                # failed: the longer gap
    ({"outcome": "incomplete", "outcome_why": "no room", "rate_limited_at": "RECENT"}, 26, False),
    ({"outcome": "complete"}, 26, False)])
def test_a_sync_that_only_ran_out_of_room_goes_on_in_the_next_run(tmp_path, record, minutes, expected):
    f = tmp_path / "catalogue.json"
    if record.get("rate_limited_at"):
        record = {**record, "rate_limited_at": (NOW - timedelta(minutes=minutes)).isoformat()}
    write_sync(f, NOW - timedelta(hours=9), hyderabad={"at": (NOW - timedelta(minutes=minutes)).isoformat(), **record},
               mumbai={"at": (NOW - timedelta(hours=9)).isoformat(), "outcome": "complete"})
    assert due.is_due(f, "worker", NOW)[0] is expected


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
CRONS = ["17 1,3,5,7,9,11,13,15,17,19,21,23 * * *", "17 0,2,4,6,8,10,12,14,16,18,20,22 * * *"]


def cron_times(day: datetime) -> list[datetime]:
    """Every instant the workflow's crons name on ``day`` (UTC)."""
    out = []
    for expr in CRONS:
        minute, hours = expr.split()[:2]
        out += [day.replace(hour=int(h), minute=int(minute)) for h in hours.split(",")]
    return sorted(out)


def test_the_triggers_are_the_schedule_and_dispatch():
    wf = load("catalogue-sync.yml")
    on = wf["on"]
    assert set(on) == {"schedule", "workflow_dispatch"}                    # no workflow_run: it never fires
    assert [c["cron"] for c in on["schedule"]] == CRONS
    inputs = on["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"city", "probe", "no_detail", "scheduled"}
    assert inputs["scheduled"] == {"description": inputs["scheduled"]["description"],
                                   "type": "boolean", "default": False}   # a person's dispatch: always due
    assert wf["concurrency"] == {"group": "catalogue-sync", "cancel-in-progress": False}
    assert wf["permissions"] == {"contents": "write"}


def test_every_slot_has_two_opportunities_off_the_hour_inside_it():
    day = datetime(2026, 12, 5, tzinfo=UTC)
    times = cron_times(day)
    assert len(times) == 24 and all(t.minute != 0 for t in times)
    by_slot = {}
    for t in times:
        by_slot.setdefault(due.slot_start(t), []).append(t - due.slot_start(t))
    by_slot = {s: o for s, o in by_slot.items() if s.day == day.day}      # 00:17 belongs to yesterday's 23:00 slot
    assert sorted(s.hour for s in by_slot) == list(SLOTS)
    # The 23:00 slot's second opportunity is tomorrow's 00:17.
    assert all(offsets == [timedelta(minutes=17), timedelta(hours=1, minutes=17)][:1 if slot.hour == 23 else 2]
               for slot, offsets in by_slot.items()), by_slot
    # The hours agree everywhere: the due rule's slots and the worker's.
    assert tuple(sorted(worker.CATALOGUE_HOURS)) == due.SLOT_HOURS == SLOTS


def test_a_scheduled_dispatch_is_checked_like_the_cron_and_a_manual_one_is_not():
    [check] = [s for s in load("catalogue-sync.yml")["jobs"]["due"]["steps"] if s.get("id") == "due"]
    event = check["env"]["EVENT"]
    assert event == ("${{ (github.event_name == 'workflow_dispatch' && inputs.scheduled) && 'worker' "
                     "|| github.event_name }}")
    assert "if" not in load("catalogue-sync.yml")["jobs"]["due"]                # every trigger reaches the check
    f = Path(__file__)                                                         # any readable path; only event matters
    assert due.is_due(f, "workflow_dispatch", NOW)[0] is True


def test_the_sync_runs_only_when_due_and_is_done_by_the_gated_worker():
    """The due rule and the triggers are unchanged. The sync job now records
    a person's request and starts the worker, whose job runs the sync through
    the shared BookMyShow rate-limit gate (tools/bms_requests.py) and commits
    the catalogue; a scheduled sync needs no request (the worker applies the
    same due rule itself)."""
    jobs = load("catalogue-sync.yml")["jobs"]
    assert set(jobs) == {"due", "sync"}
    sync = jobs["sync"]
    assert sync["needs"] == "due" and sync["if"] == "${{ needs.due.outputs.due == 'true' }}"
    assert sync["permissions"] == {"contents": "write", "actions": "write"} and "environment" not in sync
    names = [s.get("name") or s.get("uses", "").split("@")[0] for s in sync["steps"]]
    assert names == ["actions/checkout", "Request the sync", "Start the worker"]
    request, start = sync["steps"][1], sync["steps"][2]
    assert request["if"] == "${{ github.event_name == 'workflow_dispatch' && !inputs.scheduled }}"
    assert request["run"] == "python3 tools/bms_requests.py request catalogue"
    assert set(request["env"]) == {"GH_TOKEN", "INPUT_CITY", "INPUT_PROBE", "INPUT_NO_DETAIL"}
    assert sync["steps"][0]["with"]["persist-credentials"] is False
    assert "actions/workflows/bookmyshow-monitor.yml/dispatches" in start["run"]
    assert '"inputs[force]=false"' in start["run"] and start["env"] == {"GH_TOKEN": "${{ github.token }}"}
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
def test_a_segment_dispatches_the_catalogue_only_in_its_slot_hours(dispatches, hour):
    for minute in (0, 29, 59):
        at = datetime(2026, 12, 3, hour, minute, tzinfo=UTC)
        assert worker.start_catalogue_sync(at) is (hour in SLOTS)
    expected = [("catalogue-sync.yml", {"scheduled": "true"}, "main")] * 3 if hour in SLOTS else []
    assert dispatches == expected


def test_the_hours_are_utc_whatever_zone_the_clock_gives(dispatches):
    ist = timezone(timedelta(hours=5, minutes=30))
    assert worker.start_catalogue_sync(datetime(2026, 12, 3, 6, 45, tzinfo=ist)) is True    # 01:15 UTC
    assert worker.start_catalogue_sync(datetime(2026, 12, 3, 1, 15, tzinfo=ist)) is True    # 19:45 UTC, 2 Dec
    assert worker.start_catalogue_sync(datetime(2026, 12, 3, 3, 30, tzinfo=ist)) is False   # 22:00 UTC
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
    synced = datetime(2026, 12, 3, 13, 5, tzinfo=UTC)
    write_sync(f, synced)
    late = datetime(2026, 12, 3, 14, 12, tzinfo=UTC)          # the 13:17 cron, delivered 55 min late
    assert due.is_due(f, "schedule", late)[0] is False
    write_sync(f, datetime(2026, 12, 3, 11, 5, tzinfo=UTC))    # no segment ran in the 13 slot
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
    ("2026-12-03T01:00:00+00:00", "2026-12-03T01:00:00+00:00"), ("2026-12-03T06:59:59+00:00", "2026-12-03T05:00:00+00:00"),
    ("2026-12-03T19:30:00+00:00", "2026-12-03T19:00:00+00:00"), ("2026-12-04T00:59:59+00:00", "2026-12-03T23:00:00+00:00"),
    ("2026-12-04T06:00:00+05:30", "2026-12-04T04:30:00+05:30"),   # an IST clock: 00:30Z → 23:00Z the day before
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


# ── the independent schedule, by simulation (no monitor needed) ────────────
# GitHub's queue, as the workflow's concurrency group makes it: one run at a
# time; while one runs, at most one waits, and a newer arrival replaces the
# waiting one (cancel-in-progress: false). Each run's due check happens when
# it starts, against what the runs before it committed.
def simulate(tmp_path, arrivals, *, sync_minutes=4, outcome=lambda at: "OK", start_record=None):
    """``arrivals``: (time, event) pairs. ``outcome(at)`` says what a sync
    starting at ``at`` leaves: "OK"/"PARTIAL" (committed, slot done),
    "ERROR" (committed failed attempt) or "CRASH" (nothing committed).
    Returns the start times of the syncs that read BookMyShow."""
    f = tmp_path / "catalogue.json"
    write_sync(f, start_record)
    pending, free_at, reads = None, None, []
    queue = sorted(arrivals)

    def run(at, event):
        nonlocal free_at
        if not due.is_due(f, event, at)[0]:
            free_at = at + timedelta(seconds=15)                  # the due job alone
            return
        reads.append(at)
        result = outcome(at)
        free_at = at + timedelta(minutes=sync_minutes)
        if result != "CRASH":
            f.write_text(json.dumps({"movies": [], "updated_at": None, "sync": {"hyderabad": {
                "status": result, "at": free_at.isoformat()}}}), encoding="utf-8")

    for at, event in queue:
        if pending is not None and free_at is not None and pending[0] <= free_at <= at:
            run(free_at, pending[1]); pending = None
        if free_at is None or at >= free_at:
            run(at, event)
        else:
            pending = (at, event)                                 # replaces any older waiting run
    if pending is not None:
        run(max(free_at, pending[0]), pending[1])
    return reads


def cron_arrivals(days, *, start=datetime(2026, 12, 5, tzinfo=UTC), drop=lambda t: False, delay=lambda t: timedelta()):
    out = []
    for d in range(days):
        for t in cron_times(start + timedelta(days=d)):
            if not drop(t):
                out.append((t + delay(t), "schedule"))
    return out


def slots_of(reads):
    return [due.slot_start(r) for r in reads]


def test_with_no_monitor_at_all_every_slot_syncs_exactly_once(tmp_path):
    """No worker, no dispatch: the crons alone give twelve syncs a day, one
    in each two-hour slot, at the slot's first opportunity."""
    reads = simulate(tmp_path, cron_arrivals(7))[1:]          # the first is yesterday's 23:00 slot, at 00:17
    assert len(reads) == 84 and len(set(slots_of(reads))) == 84
    assert {(r.hour, r.minute) for r in reads} == {(h, 17) for h in SLOTS}


def test_a_missed_first_opportunity_is_covered_by_the_second(tmp_path):
    reads = simulate(tmp_path, cron_arrivals(3, drop=lambda t: t.hour in SLOTS))
    assert len(reads) == 36 and {(r.hour % 2, r.minute) for r in reads} == {(0, 17)}


def test_a_slot_whose_opportunities_are_all_missed_is_skipped_not_doubled(tmp_path):
    lost = datetime(2026, 12, 5, 7, tzinfo=UTC)
    reads = simulate(tmp_path, cron_arrivals(1, drop=lambda t: due.slot_start(t) == lost))
    assert [s for s in slots_of(reads) if s.day == 5] == [datetime(2026, 12, 5, h, tzinfo=UTC)
                                                            for h in SLOTS if h != 7]


@pytest.mark.parametrize("seed", range(12))
def test_dropped_and_late_events_never_sync_a_slot_twice_and_never_lose_a_delivered_slot(tmp_path, seed):
    """Half the events dropped and the rest up to 5 h 50 min late (this
    workflow's own history: 14 of 28 a week delivered, median 3.7 h late):
    no slot syncs twice, no two reads are under MIN_GAP apart, and every slot
    that received any event in its own window synced — unless the read just
    before it was still under MIN_GAP old (or finished inside it) when the
    slot's last event arrived: its data is that fresh."""
    import random

    rng = random.Random(seed)
    arrivals = cron_arrivals(14, drop=lambda t: rng.random() < 0.5,
                             delay=lambda t: timedelta(minutes=rng.randint(0, 350)))
    reads = simulate(tmp_path, arrivals)
    assert len(slots_of(reads)) == len(set(slots_of(reads)))
    assert all(b - a >= due.MIN_GAP for a, b in zip(reads, reads[1:]))
    synced = set(slots_of(reads))
    assert synced <= {due.slot_start(at) for at, _ in arrivals}
    for slot in {due.slot_start(at) for at, _ in arrivals} - synced:
        done = max(r for r in reads if r < slot) + timedelta(minutes=4)
        last = max(at for at, _ in arrivals if due.slot_start(at) == slot)
        assert done >= slot or last - done < due.MIN_GAP, (slot, done, last)
    assert len(synced) >= 0.9 * len({due.slot_start(at) for at, _ in arrivals})


def test_two_events_for_the_same_slot_read_bookmyshow_once(tmp_path):
    t = datetime(2026, 12, 5, 13, 17, tzinfo=UTC)
    assert len(simulate(tmp_path, [(t, "schedule"), (t + timedelta(hours=1), "schedule")])) == 1


def test_an_event_arriving_while_a_sync_runs_waits_and_then_skips(tmp_path):
    t = datetime(2026, 12, 5, 1, 17, tzinfo=UTC)
    reads = simulate(tmp_path, [(t, "schedule"), (t + timedelta(minutes=5), "schedule"),
                                (t + timedelta(minutes=6), "worker")], sync_minutes=20)
    assert reads == [t]


def test_a_run_that_dies_before_committing_is_retried_at_the_next_opportunity(tmp_path):
    first = datetime(2026, 12, 5, 1, 17, tzinfo=UTC)
    reads = simulate(tmp_path, cron_arrivals(1), outcome=lambda at: "CRASH" if at == first else "OK")
    reads = [r for r in reads if r >= first]
    assert reads[:2] == [first, datetime(2026, 12, 5, 2, 17, tzinfo=UTC)]
    assert len({s for s in slots_of(reads) if s.day == 5}) == 12


def test_a_failed_listing_is_retried_an_hour_later_not_at_once(tmp_path):
    first = datetime(2026, 12, 5, 1, 17, tzinfo=UTC)
    reads = simulate(tmp_path, cron_arrivals(1) + [(first + timedelta(minutes=20), "worker")],
                     outcome=lambda at: "ERROR" if at == first else "OK")
    reads = [r for r in reads if r >= first]
    # Not the 01:37 dispatch (under MIN_GAP after the failed attempt): the
    # slot's second opportunity.
    assert reads[:2] == [first, datetime(2026, 12, 5, 2, 17, tzinfo=UTC)]


@pytest.mark.parametrize("status", ["ERROR", "BLOCKED"])
def test_a_failed_attempt_does_not_complete_its_slot(tmp_path, status):
    f = tmp_path / "catalogue.json"
    f.write_text(json.dumps({"sync": {"hyderabad": {"status": status, "at": "2026-12-05T01:20:00+00:00"}}}))
    assert due.is_due(f, "schedule", datetime(2026, 12, 5, 2, 0, tzinfo=UTC))[0] is False      # < 1 h
    assert due.is_due(f, "schedule", datetime(2026, 12, 5, 2, 47, tzinfo=UTC))[0] is True
    f.write_text(json.dumps({"sync": {"hyderabad": {"status": "PARTIAL", "at": "2026-12-05T01:20:00+00:00"}}}))
    assert due.is_due(f, "schedule", datetime(2026, 12, 5, 2, 47, tzinfo=UTC))[0] is False


def test_the_monitor_chain_as_well_never_adds_a_read(tmp_path):
    """Crons and a segment chain together, the chain ending a segment every
    50 min 10 s: still one read per slot."""
    start = datetime(2026, 12, 5, tzinfo=UTC)
    segs, t = [], start + timedelta(minutes=13)
    while t < start + timedelta(days=3):
        if t.hour in worker.CATALOGUE_HOURS:
            segs.append((t, "worker"))
        t += timedelta(minutes=50, seconds=10)
    reads = simulate(tmp_path, cron_arrivals(3) + segs)
    assert len(reads) == len(set(slots_of(reads)))                          # one read per slot
    assert {s for s in slots_of(reads) if s >= start} == {start + timedelta(days=d, hours=h)
                                                          for d in range(3) for h in SLOTS}


def test_the_catalogue_sync_depends_on_no_monitor_state():
    """The sync's code path reads the catalogue and BookMyShow, nothing of the
    monitors: no monitor, an expired one or a stopped chain cannot stop it."""
    forbidden = {"monitor.state", "monitor.store", "monitor.worker", "monitor.checker", "monitor.changes",
                 "monitor.dispatch", "run_monitor"}
    for path in ("sync_catalogue.py", "monitor/catalogue.py", "tools/catalogue_due.py"):
        tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
        imported = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | {
            a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        assert not imported & forbidden, (path, imported & forbidden)
    jobs = load("catalogue-sync.yml")["jobs"]
    text = (WORKFLOWS / "catalogue-sync.yml").read_text(encoding="utf-8")
    assert "needs" not in jobs["due"] and "MONITOR" not in text and "secrets." not in text


# ── an incomplete sync does not complete its slot ──────────────────────────
@pytest.mark.parametrize("record,completes", [
    ({"status": "OK", "outcome": "complete"}, True),
    ({"status": "PARTIAL", "outcome": "complete", "details_overdue": 25}, True),     # backlog only
    ({"status": "PARTIAL", "outcome": "incomplete", "details_refreshed": 3}, False),
    ({"status": "PARTIAL", "details_refreshed": 0, "details_waiting": 57}, False),   # older record, read nothing
    ({"status": "PARTIAL", "details_refreshed": 3, "details_waiting": 29}, True),    # older record, read some
    ({"status": "EMPTY"}, True),
    ({"status": "ERROR", "outcome": "complete"}, False),
])
def test_only_a_completed_attempt_completes_its_slot(tmp_path, record, completes):
    f = tmp_path / "catalogue.json"
    slot = due.slot_start(NOW)                                         # 13:00Z
    write_sync(f, None, hyderabad={**record, "at": (slot + timedelta(seconds=30)).isoformat()})
    # An hour into the same slot: a completed attempt has synced it; any
    # other attempt leaves it due (MIN_GAP has passed).
    assert due.is_due(f, "schedule", slot + timedelta(minutes=65))[0] is (not completes)


def test_no_sync_is_due_inside_the_catalogue_cooldown(tmp_path):
    f = tmp_path / "catalogue.json"
    limited = NOW - timedelta(hours=1, minutes=10)
    write_sync(f, None, hyderabad={"status": "PARTIAL", "outcome": "incomplete", "at": limited.isoformat(),
                                   "rate_limited_at": limited.isoformat()})
    assert due.is_due(f, "schedule", NOW) == (False, due.is_due(f, "schedule", NOW)[1])
    assert "cooldown" in due.is_due(f, "schedule", NOW)[1]
    assert due.is_due(f, "schedule", limited + due.RATE_LIMIT_COOLDOWN + timedelta(minutes=1))[0] is True
    assert due.is_due(f, "workflow_dispatch", NOW)[0] is True       # a person's dispatch always runs
