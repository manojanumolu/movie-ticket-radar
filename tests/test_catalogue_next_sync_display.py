"""The Movie catalogue card's "Next full catalogue sync" lines (display only),
derived from the workflow's own crons and the catalogue's sync records."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ui import catalogue_schedule as s

ROOT = Path(__file__).resolve().parents[1]
UTC = timezone.utc


def at(text: str) -> datetime:
    return datetime.fromisoformat(text)


def text(info, now) -> str:
    return "\n".join(t for _, t in s.lines(info, now))


def test_the_crons_are_read_from_the_workflow():
    assert s.workflow_crons() == ((0, (1, 7, 13, 19)),)


@pytest.mark.parametrize("utc, expected", [
    ("2026-12-04T00:30:00+00:00", "6:30 AM IST"), ("2026-12-04T01:00:00+00:00", "12:30 PM IST"),
    ("2026-12-04T12:59:59+00:00", "6:30 PM IST"), ("2026-12-04T15:00:00+00:00", "12:30 AM IST, Sat 5 Dec"),
    ("2026-12-04T18:29:00+00:00", "12:30 AM IST, Sat 5 Dec"), ("2026-12-04T18:31:00+00:00", "12:30 AM IST")])
def test_the_next_run_is_shown_in_ist(utc, expected):
    now = at(utc)
    assert f"Next full catalogue sync: {expected}\n" in text(s.next_sync({}, now), now)


def test_a_day_has_four_full_syncs_six_hours_apart():
    now, seen = datetime(2026, 12, 4, tzinfo=UTC), []
    for _ in range(4):
        now = s.next_sync({}, now).at
        seen.append(now)
    assert [b - a for a, b in zip(seen, seen[1:])] == [timedelta(hours=6)] * 3


def test_only_a_complete_sync_is_called_one():
    now = at("2026-12-04T08:00:00+00:00")
    begun = {"status": "PARTIAL", "outcome": "incomplete", "at": "2026-12-04T12:31:00+05:30"}
    assert "Last complete catalogue sync: none recorded yet." in text(s.next_sync({"hyderabad": begun}, now), now)
    kept = {**begun, "completed_at": "2026-12-04T06:40:00+05:30"}
    assert "Last complete catalogue sync: 6:40 AM IST" in text(s.next_sync({"hyderabad": kept}, now), now)
    older = {"status": "OK", "at": "2026-11-27T15:09:07+05:30"}                # from before full syncs were marked: a batch
    assert "none recorded yet" in text(s.next_sync({"hyderabad": older}, now), now)
    assert s.last_complete({"a": None, "b": {"status": "OK", "at": "soon"}}) is None


def test_an_unreadable_schedule_says_so_instead_of_guessing():
    now = at("2026-12-04T08:00:00+00:00")
    assert s.next_sync({}, now, crons=()) is None and "not available" in text(None, now)


def test_catalogue_and_monitor_intervals_are_not_confused():
    now = at("2026-12-04T08:00:00+00:00")
    assert "separate from ticket-monitor checks" in text(s.next_sync({}, now), now)


def test_the_lines_sit_under_the_catalogue_banner_in_the_movie_catalogue_card():
    src = (ROOT / "app.py").read_text(encoding="utf-8")
    assert src.index('"Movie catalogue"') < src.index("C.catalogue_banner(") < src.index("schedule.next_sync(")
