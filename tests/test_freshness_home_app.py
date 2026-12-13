"""PR #33 blocker 1, through the real app: Home shows no live banner, no
booking button and no "success" radar for an AVAILABLE whose last successful
check is too old — even when a failed attempt landed a minute ago — and
still shows them for a current one. (Seeded exactly as tests/test_app.py.)"""

from __future__ import annotations

from datetime import timedelta

import pytest

from monitor.models import Availability
from monitor.state import MonitorState, save_state, upsert_monitor
from tests.test_app import run, text

AppTest = pytest.importorskip("streamlit.testing.v1").AppTest
BOOK = "https://in.bookmyshow.com/movies/hyderabad/x/buytickets/ET00478890/20260925"


def _seed(make_monitor, *, success_at, attempt_at, errors):
    monitor = make_monitor()
    upsert_monitor(monitor, mirror=False)
    state = MonitorState(last_check_at=attempt_at, last_success_at=success_at, consecutive_errors=errors,
                         check_count=14, success_count=14 - errors)
    live = state.target(monitor.targets[0].key)
    live.availability = Availability.AVAILABLE
    live.since = success_at
    live.time_labels = ["07:30 PM"]
    live.date_code = "20260925"
    live.booking_url = BOOK
    live.notified_at = success_at
    save_state({monitor.id: state}, mirror=False)
    return monitor


def test_a_stale_available_is_not_live_on_home(make_monitor, at):
    _seed(make_monitor, success_at=at - timedelta(hours=3), attempt_at=at - timedelta(minutes=1), errors=2)
    app = run()
    assert not app.exception
    body = text(app)
    assert "TICKETS ARE LIVE" not in body and "BOOK ON BOOKMYSHOW" not in body
    assert 'tr-hero-radar" data-state="success"' not in body


def test_a_current_available_is_still_live_on_home(make_monitor, at):
    _seed(make_monitor, success_at=at - timedelta(minutes=2), attempt_at=at - timedelta(minutes=2), errors=0)
    app = run()
    assert not app.exception
    body = text(app)
    assert "TICKETS ARE LIVE" in body and "BOOK ON BOOKMYSHOW" in body and BOOK in body
    assert 'tr-hero-radar" data-state="success"' in body
