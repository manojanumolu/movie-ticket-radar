"""The Movie catalogue card's "Next catalogue sync" lines (display only).

They are derived from the workflow's own crons and its due rule
(``tools/catalogue_due.py``) applied to the catalogue's sync records: the
time shown is the first opportunity that would actually sync.
"""

from __future__ import annotations

import json
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ui import catalogue_schedule as s

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import catalogue_due as due  # noqa: E402

UTC = timezone.utc
#: The display's logic is tested on the six-hour schedule it was written
#: against (three opportunities a slot); ``six_hour_rule`` gives the due rule
#: those slots. The workflow's current two-hour schedule is pinned below.
CRONS = ((17, (1, 7, 13, 19)), (47, (2, 8, 14, 20)), (37, (4, 10, 16, 22)))
TWO_HOUR = ((17, tuple(range(1, 24, 2))), (17, tuple(range(0, 24, 2))))


@pytest.fixture(autouse=True)
def six_hour_rule(request, monkeypatch):
    if any(k in request.node.name for k in ("two_hour", "merged_workflow", "agrees_with_the_due_rule")):
        return
    rule = s.due_rule()
    monkeypatch.setattr(rule, "SLOT_HOURS", (1, 7, 13, 19))
    monkeypatch.setattr(rule, "MIN_GAP", timedelta(hours=1))


def at(text: str) -> datetime:
    return datetime.fromisoformat(text)


def rec(when: str | None, status: str = "PARTIAL") -> dict:
    return {"hyderabad": {"status": status, "at": when}} if when else {}


def text(info, now) -> str:
    return "\n".join(t for _, t in s.lines(info, now))


# ── the schedule is the workflow's ─────────────────────────────────────────
def test_the_crons_are_read_from_the_merged_workflow():
    assert s.workflow_crons() == TWO_HOUR
    assert s.due_rule().SLOT_HOURS == tuple(range(1, 24, 2))


def test_the_two_hour_schedule_shows_the_next_slot_and_its_recovery():
    now = at("2026-12-04T08:00:00+00:00")
    info = s.next_sync(rec("2026-12-04T07:20:00+00:00"), now, TWO_HOUR)      # the 07 slot synced
    assert info.at == at("2026-12-04T09:17:00+00:00") and info.recovery is False
    assert info.recovery_next == (at("2026-12-04T10:17:00+00:00"),)
    missed = s.next_sync(rec("2026-12-04T05:20:00+00:00"), at("2026-12-04T07:30:00+00:00"), TWO_HOUR)
    assert missed.at == at("2026-12-04T08:17:00+00:00") and missed.recovery is True


def test_an_unreadable_schedule_says_so_instead_of_guessing():
    assert s.next_sync(rec(None), at("2026-12-04T07:28:00+00:00"), crons=()) is None
    assert s.lines(None, at("2026-12-04T07:28:00+00:00"))[0][1].startswith("Next catalogue sync: not available")


# ── IST and the date ───────────────────────────────────────────────────────
@pytest.mark.parametrize("utc,expected", [
    ("2026-12-04T13:17:00+00:00", "6:47 PM IST"), ("2026-12-04T07:17:00+00:00", "12:47 PM IST"),
    ("2026-12-04T01:17:00+00:00", "6:47 AM IST"), ("2026-12-04T04:37:00+00:00", "10:07 AM IST"),
])
def test_utc_opportunities_are_shown_in_ist(utc, expected):
    assert s.clock(at(utc), at("2026-12-04T00:40:00+00:00")) == expected


def test_after_midnight_in_india_the_date_is_shown():
    now = at("2026-12-04T17:30:00+00:00")                     # 11:00 PM IST, Fri 4 Dec
    info = s.next_sync(rec("2026-12-04T13:20:00+00:00"), now, CRONS)
    assert info.at == at("2026-12-04T19:17:00+00:00")
    assert s.clock(info.at, now) == "12:47 AM IST, Sat 5 Dec"
    assert "Next catalogue sync: 12:47 AM IST, Sat 5 Dec" in text(info, now)
    assert "2:17 AM IST, Sat 5 Dec" in text(info, now)        # its recoveries carry the date too


def test_the_same_day_in_india_but_a_different_utc_day_has_no_date():
    now = at("2026-12-04T19:00:00+00:00")                     # 12:30 AM IST, Sat 5 Dec
    info = s.next_sync(rec("2026-12-04T13:20:00+00:00"), now, CRONS)
    assert s.clock(info.at, now) == "12:47 AM IST"


# ── which opportunity is next ──────────────────────────────────────────────
def test_a_slot_already_synced_is_never_shown_as_next():
    """Production, 4 Dec: run #241 synced at 07:50:47Z (1:20 PM IST) in the
    07 slot. Its recoveries at 2:17 and 4:07 PM would skip, so the next sync
    is the 13 slot's 6:47 PM."""
    now = at("2026-12-04T08:00:00+00:00")
    info = s.next_sync(rec("2026-12-04T13:20:47+05:30"), now, CRONS)
    assert info.at == at("2026-12-04T13:17:00+00:00") and info.recovery is False
    assert info.recovery_next == (at("2026-12-04T14:47:00+00:00"), at("2026-12-04T16:37:00+00:00"))
    lines = text(info, now)
    assert lines.splitlines()[0] == "Next catalogue sync: 6:47 PM IST"
    assert "Next scheduled opportunity: 6:47 PM IST · recovery if GitHub misses it: 8:17 PM, 10:07 PM." in lines
    assert "Last successful catalogue sync: 1:20 PM IST" in lines
    assert "2:17 PM" not in lines and "4:07 PM" not in lines


def test_a_missed_first_opportunity_shows_the_recovery():
    """Production, 4 Dec 07:28Z: GitHub never created the 07:17 run; the last
    sync was #239 at 20:12Z the day before."""
    now = at("2026-12-04T07:28:00+00:00")
    info = s.next_sync(rec("2026-12-03T20:12:09+00:00"), now, CRONS)
    assert info.at == at("2026-12-04T08:47:00+00:00") and info.recovery is True
    assert info.missed == (at("2026-12-04T07:17:00+00:00"),)
    assert info.scheduled == at("2026-12-04T13:17:00+00:00")
    lines = text(info, now)
    assert lines.splitlines()[0] == "Next catalogue sync: 2:17 PM IST"
    assert "Next recovery opportunity: 2:17 PM IST — this slot's scheduled run (12:47 PM) has not synced; " \
           "another recovery at 4:07 PM." in lines
    assert "Next scheduled opportunity: 6:47 PM IST (the following slot)." in lines
    assert "Last successful catalogue sync: 1:42 AM IST" in lines


def test_after_every_opportunity_of_a_slot_is_missed_the_next_slot_is_next():
    now = at("2026-12-04T11:00:00+00:00")
    info = s.next_sync(rec("2026-12-03T20:12:09+00:00"), now, CRONS)
    assert info.at == at("2026-12-04T13:17:00+00:00") and info.recovery is False


@pytest.mark.parametrize("failed_at,expected", [
    ("2026-12-04T07:20:00+00:00", "2026-12-04T08:47:00+00:00"),   # 1 h 27 min later: retried
    ("2026-12-04T08:00:00+00:00", "2026-12-04T10:37:00+00:00"),   # 47 min later: too soon, the next one
])
@pytest.mark.parametrize("status", ["ERROR", "BLOCKED"])
def test_a_failed_attempt_is_retried_no_sooner_than_the_due_rule_allows(failed_at, expected, status):
    info = s.next_sync(rec(failed_at, status), at("2026-12-04T08:10:00+00:00"), CRONS)
    assert info.at == at(expected) and info.recovery is True
    assert "Last successful catalogue sync: none recorded yet." in text(info, at("2026-12-04T08:10:00+00:00"))


def test_no_record_at_all_means_the_next_opportunity():
    info = s.next_sync({}, at("2026-12-04T06:00:00+00:00"), CRONS)
    assert info.at == at("2026-12-04T07:17:00+00:00") and info.last_success is None


# ── the worker's dispatch, without a promised time ─────────────────────────
def test_the_worker_window_is_the_slot_s_first_hour_and_never_a_promise():
    now = at("2026-12-04T12:00:00+00:00")
    info = s.next_sync(rec("2026-12-04T07:50:47+00:00"), now, CRONS)
    assert info.worker_window == (at("2026-12-04T13:00:00+00:00"), at("2026-12-04T14:00:00+00:00"))
    line = [t for _, t in s.lines(info, now) if "worker" in t][0]
    assert "between 6:30 PM and 7:30 PM" in line and "isn't fixed" in line and "While a ticket monitor" in line
    later = s.next_sync(rec("2026-12-03T20:12:09+00:00"), at("2026-12-04T08:10:00+00:00"), CRONS)
    assert later.worker_window is None                        # the 07 slot's first hour is over


def test_catalogue_and_monitor_intervals_are_not_confused():
    now = at("2026-12-04T08:00:00+00:00")
    lines = text(s.next_sync(rec("2026-12-04T07:50:47+00:00"), now, CRONS), now)
    assert "separate from ticket-monitor checks" in lines
    assert "5 min" not in lines and "10 min" not in lines


# ── the display agrees with the workflow's own due rule ────────────────────
def test_would_sync_agrees_with_the_due_rule_everywhere(tmp_path):
    rng = random.Random(7)
    f = tmp_path / "catalogue.json"
    base = at("2026-12-04T00:00:00+00:00")
    for _ in range(600):
        when = base + timedelta(minutes=rng.randint(-600, 2000))
        status = rng.choice(["OK", "PARTIAL", "EMPTY", "ERROR", "BLOCKED"])
        records = rec(when.isoformat(), status)
        f.write_text(json.dumps({"sync": records}), encoding="utf-8")
        t = base + timedelta(minutes=rng.randint(0, 2400))
        done, tried = s.sync_times(records)
        assert s.would_sync(t, done, tried) == due.is_due(f, "schedule", t)[0], (when, status, t)


# ── where it appears ───────────────────────────────────────────────────────
def test_the_lines_sit_under_the_catalogue_banner_in_the_movie_catalogue_card():
    source = (ROOT / "app.py").read_text(encoding="utf-8")
    card = source[source.index('"Movie catalogue", "What the movie and theatre pickers read."'):]
    banner = card.index("C.catalogue_banner(")
    lines = card.index("schedule.next_sync(")
    caption = card.index("The movie list, the theatres each movie plays at")
    buttons = card.index('"Refresh catalogue"')
    assert banner < lines < caption < buttons
    assert "except Exception" in card[lines:caption]          # a display aid never breaks the page
