"""A monitor whose worker has gone quiet must not read as MONITORING ACTIVE.

``phase_for`` judges freshness with the watchdog's own limit
(``monitor.watchdog.stale_after``: max(20 min, 3 × interval)), so the
dashboard, the watchdog and the handover supervisor agree on "overdue".
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from config.timezone import now_ist
from monitor.models import Availability, Monitor, MonitorStatus, MovieRef, TheatreTarget
from monitor.state import MonitorState, TargetState
from monitor.watchdog import stale_after
from ui import components as C
from ui import detail

AT = now_ist().replace(microsecond=0)


def monitor(interval=5, *, status=MonitorStatus.ACTIVE, until=timedelta(days=3)) -> Monitor:
    m = Monitor(movie=MovieRef(platform="bookmyshow", event_code="ET00000001", title="Film",
                               region_code="HYD", region_slug="hyderabad"),
                targets=[TheatreTarget("VEN1", "Venue", "Area", "Dolby Cinema")],
                interval_minutes=interval, monitor_until=AT + until, notify_email="w@example.com")
    m.status = status
    m.created_at = AT - timedelta(days=1)
    return m


def checked(ago: timedelta | None, *, success_ago: timedelta | None = "same", errors=0, avail=None) -> MonitorState:
    st = MonitorState()
    if ago is not None:
        st.last_check_at = AT - ago
        st.last_success_at = st.last_check_at if success_ago == "same" else (
            None if success_ago is None else AT - success_ago)
        st.check_count = st.success_count = 10
    st.consecutive_errors = errors
    if avail is not None:
        st.targets["k"] = TargetState(availability=avail)
    return st


# ── Fresh vs stale ───────────────────────────────────────────────────────
def test_a_fresh_check_is_monitoring_active():
    phase = C.phase_for(monitor(), checked(timedelta(minutes=3)), at=AT)
    assert phase.key == "not_released" and phase.label == "MONITORING ACTIVE"


@pytest.mark.parametrize("interval", [5, 10, 15, 30])
def test_the_limit_is_the_watchdogs(interval):
    limit = stale_after(interval)
    just_inside = C.phase_for(monitor(interval), checked(limit - timedelta(seconds=1)), at=AT)
    just_over = C.phase_for(monitor(interval), checked(limit + timedelta(seconds=1)), at=AT)
    assert just_inside.key == "not_released"
    assert just_over.key == "stale" and just_over.label == "CHECKS DELAYED" and just_over.css == "warn"


def test_a_worker_that_stopped_reporting_is_stale_not_active():
    """The audit's case: the last check was hours ago, nothing since."""
    phase = C.phase_for(monitor(), checked(timedelta(hours=3)), at=AT)
    assert phase.key == "stale" and phase.label != "MONITORING ACTIVE"
    assert C.status_for(monitor(), checked(timedelta(hours=3))) == "active"      # still a running card


def test_stale_beats_an_old_tickets_available_answer():
    """Tickets seen three hours ago are not a live answer now."""
    phase = C.phase_for(monitor(), checked(timedelta(hours=3), avail=Availability.AVAILABLE), at=AT)
    assert phase.key == "stale"
    fresh = C.phase_for(monitor(), checked(timedelta(minutes=2), avail=Availability.AVAILABLE), at=AT)
    assert fresh.key == "available"


def test_recent_failing_checks_stay_error_not_stale():
    """The worker is running and saying why: ERROR, with the last good check."""
    state = checked(timedelta(minutes=2), success_ago=timedelta(hours=2), errors=4)
    assert C.phase_for(monitor(), state, at=AT).key == "error"


def test_failing_checks_that_then_stop_are_stale():
    state = checked(timedelta(hours=2), success_ago=timedelta(hours=3), errors=4)
    assert C.phase_for(monitor(), state, at=AT).key == "stale"


# ── Missing and invalid timestamps never read as healthy ─────────────────
def test_never_checked_is_waiting_not_active():
    assert C.phase_for(monitor(), checked(None), at=AT).key == "waiting"


def test_a_check_with_no_success_record_and_no_errors_uses_the_check_time():
    """Records written before last_success_at existed."""
    fresh = checked(timedelta(minutes=3), success_ago=None)
    old = checked(timedelta(hours=2), success_ago=None)
    assert C.phase_for(monitor(), fresh, at=AT).key == "not_released"
    assert C.phase_for(monitor(), old, at=AT).key == "stale"


def test_an_old_success_with_a_recent_errorless_check_is_stale():
    state = checked(timedelta(minutes=1), success_ago=timedelta(hours=5))
    assert C.phase_for(monitor(), state, at=AT).key == "stale"


def test_a_check_time_in_the_future_is_not_believed():
    state = checked(-timedelta(hours=1))
    assert C.phase_for(monitor(), state, at=AT).key == "stale"
    slight = checked(-timedelta(minutes=2))                    # a success not yet happened: not believed (PR #33)
    assert C.phase_for(monitor(), slight, at=AT).key == "stale"


# ── Expired and stopped stay distinguishable ─────────────────────────────
def test_a_stopped_monitor_is_stopped_however_old_its_checks():
    m = monitor(status=MonitorStatus.STOPPED)
    assert C.phase_for(m, checked(timedelta(days=2)), at=AT).key == "stopped"


def test_an_expired_monitor_is_expired_however_old_its_checks():
    assert C.phase_for(monitor(status=MonitorStatus.EXPIRED), checked(timedelta(days=2)), at=AT).key == "expired"
    past_end = monitor(until=-timedelta(hours=1))
    assert C.phase_for(past_end, checked(timedelta(days=2)), at=AT).key == "expired"


# ── What the person sees ─────────────────────────────────────────────────
def test_the_card_shows_delayed_and_the_last_successful_check(monkeypatch):
    rendered = []
    monkeypatch.setattr(C, "html", lambda markup, **k: rendered.append(markup))
    monkeypatch.setattr(C, "now_ist", lambda: AT)
    state = checked(timedelta(hours=3))
    C.active_monitor_card(monitor(), state, at=AT)
    page = "".join(rendered)
    assert "Checks are delayed" in page and ">Checks delayed</span>" in page
    assert "last successful check" in page
    assert "Monitoring active" not in page
    value, css = C.next_check_text(monitor(), state, AT)
    assert (value, css) == ("overdue", "amber")


def test_the_detail_view_shows_the_last_successful_check():
    state = checked(timedelta(minutes=40), success_ago=timedelta(hours=2), errors=3)
    page = detail.markup(monitor(), state, at=AT)
    assert "Last successful check" in page
    assert "Last checked" not in page


def test_a_fresh_card_is_unchanged_in_meaning(monkeypatch):
    rendered = []
    monkeypatch.setattr(C, "html", lambda markup, **k: rendered.append(markup))
    C.active_monitor_card(monitor(), checked(timedelta(minutes=2)), at=AT)
    page = "".join(rendered)
    assert ">Monitoring active</span>" in page and "Checks are delayed" not in page


# ── The Home hero radar agrees with the cards ────────────────────────────
def test_the_hero_radar_does_not_glow_or_sweep_on_stale_checks():
    from ui import home

    stale_live = checked(timedelta(hours=3), avail=Availability.AVAILABLE)
    fresh_live = checked(timedelta(minutes=2), avail=Availability.AVAILABLE)
    fresh = checked(timedelta(minutes=2))
    m = monitor()
    assert home.radar_state([m], {m.id: fresh_live}, at=AT) == "success"
    assert home.radar_state([m], {m.id: fresh}, at=AT) == "scanning"
    assert home.radar_state([m], {m.id: stale_live}, at=AT) == "idle"        # not "tickets live" from old news
    assert home.radar_state([], {}, at=AT) == "idle"
