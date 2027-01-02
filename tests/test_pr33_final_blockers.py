"""PR #33 — the four blockers from the review of 0e5a693.

1. One authoritative "live" decision (``phase_for`` → "available") for cards,
   theatre rows, the Home banner and radar, detail counts and booking links;
   stopped, expired, stale, invalid or future-dated monitors never advertise
   tickets.
2. Home's 30-second check watches every monitor that can supply the banner or
   radar, not only the rail's first one.
3. A success time in the future at all is never a successful check — not even
   two minutes ahead — and never appears as "last good check".
4. Token expiry is judged again after a failed refresh: a refresh that starts
   before expiry and fails after it never yields the expired token, and
   Firestore never receives it.

The suite's clock is pinned (tests/conftest.py): ``at`` is "now".
"""

from __future__ import annotations

import time
from datetime import timedelta

import pytest

from auth import firebase, session
from auth.firebase import AuthError
from monitor.models import Availability, Monitor, MonitorStatus, MovieRef, TheatreTarget
from monitor.state import MonitorState, TargetState
from ui import components as C
from ui import detail, home

BOOK = "https://in.bookmyshow.com/movies/hyderabad/film/buytickets/ET00000001/20260925"


def monitor(at, *, mid="mon-1", status=MonitorStatus.ACTIVE, until=timedelta(days=3)) -> Monitor:
    m = Monitor(movie=MovieRef(platform="bookmyshow", event_code="ET00000001", title="Film",
                               region_code="HYD", region_slug="hyderabad", city="Hyderabad"),
                targets=[TheatreTarget("VEN1", "Venue", "Area", "Dolby Cinema")],
                interval_minutes=5, monitor_until=at + until, notify_email="w@example.com")
    m.id = mid
    m.status = status
    m.created_at = at - timedelta(days=1)
    return m


def state(at, *, availability=Availability.AVAILABLE, success_ago=timedelta(minutes=2),
          attempt_ago=None, errors=0, key="VEN1::Dolby Cinema") -> MonitorState:
    st = MonitorState()
    st.last_success_at = at - success_ago if success_ago is not None else None
    st.last_check_at = at - (attempt_ago if attempt_ago is not None else success_ago)
    st.consecutive_errors = errors
    st.check_count, st.success_count = 20, 20 - errors
    ts = TargetState(availability=availability)
    ts.time_labels = ["07:30 PM"]
    ts.booking_url = BOOK
    ts.time_links = [["07:30 PM", BOOK]]
    st.targets[key] = ts
    return st


def everything_live(m, st, at) -> dict:
    """Every place that could advertise live tickets, judged the same way."""
    page = detail.markup(m, st, at=at)
    finished = C.phase_for(m, st, at=at).key if not m.is_running(at) else ""
    row = C.target_row_markup(m, st, m.targets[0], finished)
    return {
        "phase": C.phase_for(m, st, at=at).key == "available",
        "keys": bool(C.live_target_keys(m, st, at)),
        "row_green": '<div class="tr-row ok">' in row,
        "detail_link": BOOK in page,
        "detail_count": " live · " in page,
        "banner": home.live_status([m], {m.id: st}, at=at)[1] is not None,
        "radar": home.radar_state([m], {m.id: st}, at=at) == "success",
    }


# ══════════════════════════════════════════════════════════════════════════
# 1. One authoritative decision
# ══════════════════════════════════════════════════════════════════════════
def test_fresh_availability_is_live_everywhere(at):
    m = monitor(at)
    assert set(everything_live(m, state(at), at).values()) == {True}


def test_a_future_attempt_time_is_delayed_everywhere_not_live_anywhere(at):
    """Codex: recent successful AVAILABLE + an invalid future attempt time made
    a delayed card but a live banner and booking link."""
    m = monitor(at)
    st = state(at, success_ago=timedelta(minutes=2), attempt_ago=-timedelta(hours=1))
    assert C.phase_for(m, st, at=at).key == "stale"
    assert set(everything_live(m, st, at).values()) == {False}


@pytest.mark.parametrize("how", ["stopped", "expired-status", "past-end"])
def test_finished_monitors_never_advertise_tickets(at, how):
    if how == "stopped":
        m = monitor(at, status=MonitorStatus.STOPPED)
    elif how == "expired-status":
        m = monitor(at, status=MonitorStatus.EXPIRED)
    else:
        m = monitor(at, until=-timedelta(hours=1))
    st = state(at)                                                   # a fresh AVAILABLE answer
    live = everything_live(m, st, at)
    assert set(live.values()) == {False}, live
    rows = []
    import ui.components as comp

    real = comp.html
    comp.html = lambda markup, **k: rows.append(markup)
    try:
        C.monitor_card(m, st)                                         # the real call path
    finally:
        comp.html = real
    assert 'tr-row ok' not in "".join(rows) and "tr-rowbook" not in "".join(rows) and ("Stopped" in "".join(rows) or "Expired" in "".join(rows))


@pytest.mark.parametrize("case", ["failed-latest", "worker-quiet"])
def test_old_availability_is_not_live_anywhere(at, case):
    m = monitor(at)
    st = (state(at, success_ago=timedelta(hours=2), attempt_ago=timedelta(minutes=1), errors=2)
          if case == "failed-latest" else state(at, success_ago=timedelta(hours=2)))
    assert set(everything_live(m, st, at).values()) == {False}


# ══════════════════════════════════════════════════════════════════════════
# 2. Home's check watches every banner source
# ══════════════════════════════════════════════════════════════════════════
def test_the_second_monitor_supplying_the_banner_going_sold_out_is_detected(at):
    rail = monitor(at, mid="mon-rail")
    banner = monitor(at, mid="mon-banner")
    states = {rail.id: state(at, availability=Availability.SHOW_NOT_AVAILABLE),
              banner.id: state(at)}
    shown = home.live_status([rail, banner], states, at=at)
    assert shown == ("success", ((banner.id, "VEN1::Dolby Cinema"),))   # the 2nd monitor supplies it
    snapshot = ("uid", ([rail, banner], states, None, {}))
    assert home.banner_sources(snapshot) == [rail.id, banner.id]      # both are watched
    unchanged = {rail.id: states[rail.id], banner.id: states[banner.id]}
    assert home.status_changed(shown, "Home", snapshot, unchanged, at=at) is False   # no needless rerun
    sold = {rail.id: states[rail.id], banner.id: state(at, availability=Availability.SOLD_OUT)}
    assert home.status_changed(shown, "Home", snapshot, sold, at=at) is True
    assert home.live_status([rail, banner], {**states, **sold}, at=at) == ("scanning", None)


def test_a_finished_monitor_is_not_a_banner_source(at):
    running = monitor(at, mid="mon-run")
    stopped = monitor(at, mid="mon-stop", status=MonitorStatus.STOPPED)
    assert home.banner_sources(("uid", ([running, stopped], {}, None, {}))) == [running.id]


# ══════════════════════════════════════════════════════════════════════════
# 3. No future success time, not even a little
# ══════════════════════════════════════════════════════════════════════════
@pytest.mark.parametrize("ahead", [timedelta(minutes=2), timedelta(hours=1)])
def test_a_future_success_time_is_never_valid_fresh_or_live(at, ahead):
    m = monitor(at)
    st = state(at, success_ago=-ahead, attempt_ago=timedelta(minutes=1))
    assert C.last_successful_check(st, at) is None
    assert not C.results_fresh(m, st, at)
    assert set(everything_live(m, st, at).values()) == {False}


@pytest.mark.parametrize("ahead", [timedelta(minutes=2), timedelta(hours=1)])
def test_a_future_success_time_never_appears_as_the_last_good_check(at, ahead, monkeypatch):
    from config.timezone import fmt_time

    m = monitor(at)
    st = state(at, success_ago=-ahead, attempt_ago=timedelta(minutes=1), errors=3)
    st.last_error = "Network error."
    future = fmt_time(st.last_success_at)
    problems = " ".join(cause for _, cause in C.problems_for(m, st, at=at))
    assert "last good check" in problems and future not in problems
    rendered = []
    monkeypatch.setattr(C, "html", lambda markup, **k: rendered.append(markup))
    C.active_monitor_card(m, st, at=at)
    assert future not in "".join(rendered)
    assert future not in detail.markup(m, st, at=at)


def test_valid_past_and_missing_success_times_are_unchanged(at):
    m = monitor(at)
    past = state(at, success_ago=timedelta(minutes=3))
    assert C.last_successful_check(past, at) == past.last_success_at
    assert C.phase_for(m, past, at=at).key == "available"
    none = state(at, success_ago=None, attempt_ago=timedelta(minutes=1), errors=1)
    assert C.last_successful_check(none, at) is None
    assert C.phase_for(m, none, at=at).key == "error"


# ══════════════════════════════════════════════════════════════════════════
# 4. Expiry re-judged after a failed refresh
# ══════════════════════════════════════════════════════════════════════════
class Clock:
    def __init__(self, now):
        self.now = now

    def time(self):
        return self.now


@pytest.fixture
def one_second_left(monkeypatch):
    import streamlit as st

    clock = Clock(time.time())
    monkeypatch.setattr(session, "time", clock)                     # the module's wall clock
    monkeypatch.setattr(session, "_now", clock.time)
    state = {session.USER_KEY: session.AuthUser(uid="uid-ravi", email="ravi@example.com", id_token="old",
                                                refresh_token="refresh.uid-ravi",
                                                expires_at=clock.now + 1),   # refresh starts 1 s before expiry
             session.SESSION_EXPIRES_KEY: clock.now + session.SESSION_SECONDS}
    monkeypatch.setattr(st, "session_state", state)

    def slow_timeout(self, token):
        clock.now += 12                                              # times out 12 s later: now expired
        raise AuthError("timed out", "network", 0)
    monkeypatch.setattr(firebase.FirebaseAuth, "refresh", slow_timeout)
    return state, clock


def test_a_refresh_that_fails_after_expiry_never_returns_the_expired_token(one_second_left):
    state, clock = one_second_left
    with pytest.raises(session.TokenUnavailable):
        session.id_token()
    assert session.current_user() is not None                       # not a sign-out


def test_firestore_never_receives_the_expired_token(one_second_left):
    from config import firestore as fs

    sent = []

    def transport(method, url, token, body):
        sent.append(token)
        return 200, {}
    client = fs.FirestoreClient("proj", session.id_token, transport=transport)
    with pytest.raises(fs.FirestoreError) as exc:
        client._call_once("GET", "/monitors/x")
    assert exc.value.status == 0 and "credential unavailable" in str(exc.value)
    assert "old" not in sent and sent == []


def test_a_refresh_failing_while_the_token_is_still_valid_keeps_it(monkeypatch):
    import streamlit as st

    clock = Clock(time.time())
    monkeypatch.setattr(session, "time", clock)
    monkeypatch.setattr(session, "_now", clock.time)
    state = {session.USER_KEY: session.AuthUser(uid="uid-ravi", email="ravi@example.com", id_token="old",
                                                refresh_token="refresh.uid-ravi", expires_at=clock.now + 60)}
    monkeypatch.setattr(st, "session_state", state)
    calls = []

    def quick_fail(self, token):
        calls.append(1)
        clock.now += 1                                               # still valid afterwards
        raise AuthError("down", "network", 0)
    monkeypatch.setattr(firebase.FirebaseAuth, "refresh", quick_fail)
    assert session.id_token() == "old" and session.id_token() == "old"
    assert len(calls) == 1                                           # cooldown still bounds retries


def test_refusal_and_the_seven_day_deadline_are_unchanged(one_second_left, monkeypatch):
    state, clock = one_second_left
    monkeypatch.setattr(firebase.FirebaseAuth, "refresh",
                        lambda self, token: (_ for _ in ()).throw(AuthError("gone", "USER_DISABLED", 400)))
    assert session.id_token() == "" and session.current_user() is None
