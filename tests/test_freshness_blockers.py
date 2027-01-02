"""PR #33 review blockers.

1. A stale AVAILABLE is never shown as live: not on the card, the target
   rows, the detail view (no booking link, no live count), the Home banner or
   the Home radar — and a recent *failed* attempt does not make an old
   successful answer current. An open Home page catches a result ageing out
   on the rail fragment's next tick.
2. A future ``last_success_at`` is never a successful check.
3. A known-expired ID token is never handed out during the refresh cooldown.

The suite's clock is pinned (``tests/conftest.py``), so ``at`` is "now".
"""

from __future__ import annotations

import time
from datetime import timedelta

import pytest

from auth import firebase, session
from auth.firebase import AuthError
from monitor.models import Availability, Monitor, MovieRef, TheatreTarget
from monitor.state import MonitorState, TargetState
from tests.test_auth import fake  # noqa: F401 - fixture
from ui import components as C
from ui import detail, home

KEY = "VEN1::Dolby Cinema"
BOOK = "https://in.bookmyshow.com/movies/hyderabad/film/buytickets/ET00000001/20260925"


def monitor(at) -> Monitor:
    m = Monitor(movie=MovieRef(platform="bookmyshow", event_code="ET00000001", title="Film",
                               region_code="HYD", region_slug="hyderabad", city="Hyderabad"),
                targets=[TheatreTarget("VEN1", "Venue", "Area", "Dolby Cinema")],
                interval_minutes=5, monitor_until=at + timedelta(days=3), notify_email="w@example.com")
    m.created_at = at - timedelta(days=1)
    return m


def available(at, *, success_ago, attempt_ago=None, errors=0) -> MonitorState:
    st = MonitorState()
    st.last_success_at = at - success_ago
    st.last_check_at = at - (attempt_ago if attempt_ago is not None else success_ago)
    st.consecutive_errors = errors
    st.check_count, st.success_count = 20, 20 - errors
    ts = TargetState(availability=Availability.AVAILABLE)
    ts.time_labels = ["07:30 PM"]
    ts.booking_url = BOOK
    ts.time_links = [["07:30 PM", BOOK]]
    st.targets[KEY] = ts
    return st


# ══════════════════════════════════════════════════════════════════════════
# Blocker 1: stale availability is never live
# ══════════════════════════════════════════════════════════════════════════
def test_a_recent_failed_attempt_does_not_make_an_old_available_current(at):
    """Codex: last success (AVAILABLE) hours ago, a failed attempt a minute ago."""
    m = monitor(at)
    st = available(at, success_ago=timedelta(hours=3), attempt_ago=timedelta(minutes=1), errors=2)
    assert C.phase_for(m, st, at=at).key == "error"                  # not "available"
    assert C.live_target_keys(m, st, at) == []


def test_a_fresh_available_is_still_live(at):
    m = monitor(at)
    st = available(at, success_ago=timedelta(minutes=2))
    assert C.phase_for(m, st, at=at).key == "available"
    assert C.live_target_keys(m, st, at) == [KEY]


@pytest.mark.parametrize("case", ["worker-quiet", "failed-since"])
def test_the_target_row_never_shows_a_stale_available_as_live(at, case):
    m = monitor(at)
    st = (available(at, success_ago=timedelta(hours=3)) if case == "worker-quiet"
          else available(at, success_ago=timedelta(hours=3), attempt_ago=timedelta(minutes=1), errors=2))
    row = C.target_row_markup(m, st, m.targets[0])
    assert "Not current" in row and "✓" not in row and "tr-rowbook" not in row
    fresh_row = C.target_row_markup(m, available(at, success_ago=timedelta(minutes=2)), m.targets[0])
    assert "tr-rowbook" in fresh_row and "tr-row ok" in fresh_row and "Not current" not in fresh_row


@pytest.mark.parametrize("case", ["worker-quiet", "failed-since"])
def test_the_detail_view_has_no_booking_link_or_live_count_for_a_stale_available(at, case):
    m = monitor(at)
    st = (available(at, success_ago=timedelta(hours=3)) if case == "worker-quiet"
          else available(at, success_ago=timedelta(hours=3), attempt_ago=timedelta(minutes=1), errors=2))
    page = detail.markup(m, st, at=at)
    assert BOOK not in page
    assert " live · " not in page
    assert "not current" in page
    fresh = detail.markup(m, available(at, success_ago=timedelta(minutes=2)), at=at)
    assert BOOK in fresh and "1 live · " in fresh                   # legitimate availability unchanged


def test_the_home_banner_and_radar_use_the_same_freshness(at):
    m = monitor(at)
    stale = {m.id: available(at, success_ago=timedelta(hours=3), attempt_ago=timedelta(minutes=1), errors=2)}
    fresh = {m.id: available(at, success_ago=timedelta(minutes=2))}
    assert home.live_status([m], stale, at=at) == ("scanning", None)
    assert home.live_status([m], fresh, at=at) == ("success", ((m.id, KEY),))
    assert home.radar_state([m], stale, at=at) != "success"


def test_an_open_home_page_reruns_when_its_live_status_ages_out(at):
    """The page drew "success" + a banner; by the fragment's next tick the
    rail monitor's last success is too old — redraw (one whole-app run)."""
    m = monitor(at)
    drew = {m.id: available(at, success_ago=timedelta(minutes=2))}
    shown = home.live_status([m], drew, at=at)
    snapshot = ("uid", ([m], drew, None, {}))
    still_fresh = {m.id: available(at, success_ago=timedelta(minutes=2))}
    assert home.status_changed(shown, "Home", snapshot, still_fresh, at=at) is False
    aged = {m.id: available(at, success_ago=timedelta(hours=1), attempt_ago=timedelta(minutes=1), errors=1)}
    assert home.status_changed(shown, "Home", snapshot, aged, at=at) is True
    # The same snapshot judged later: the result ages out by the clock alone.
    assert home.status_changed(shown, "Home", snapshot, still_fresh, at=at + timedelta(hours=1)) is True
    assert home.status_changed(shown, "My Monitors", snapshot, aged, at=at) is False


def test_the_rail_fragment_reruns_the_app_when_home_status_changes():
    """Wiring: the 30-second fragment checks, and asks for a whole-app run."""
    import inspect
    import pathlib

    src = pathlib.Path(__file__).resolve().parents[1].joinpath("app.py").read_text()
    body = src[src.index("def live_monitor_panel"):src.index("def languages_of")]
    assert "_home_status_changed(known)" in body and 'st.rerun(scope="app")' in body
    assert "st.session_state[HOME_REFRESH_KEY] = True" in body      # the rerun reads state fresh
    assert "invalidate_cache" not in body                            # the fragment never touches the cache
    load_view = src[src.index("def load_view"):src.index("def cached_github_status")]
    assert "st.session_state.pop(HOME_REFRESH_KEY, False)" in load_view
    assert "@st.fragment(run_every=live_poll.POLL_SECONDS)\ndef live_monitor_panel" in src
    del inspect


# ══════════════════════════════════════════════════════════════════════════
# Blocker 2: a future timestamp is never a successful check
# ══════════════════════════════════════════════════════════════════════════
def test_a_future_success_time_is_not_a_successful_check(at):
    m = monitor(at)
    st = available(at, success_ago=-timedelta(hours=2), attempt_ago=timedelta(minutes=1))
    assert C.last_successful_check(st, at) is None
    assert C.phase_for(m, st, at=at).key == "stale"
    assert C.live_target_keys(m, st, at) == []
    assert home.radar_state([m], {m.id: st}, at=at) != "success"
    page = detail.markup(m, st, at=at)
    assert BOOK not in page


def test_a_future_success_time_with_errors_is_error_not_live(at):
    m = monitor(at)
    st = available(at, success_ago=-timedelta(hours=2), attempt_ago=timedelta(minutes=1), errors=1)
    assert C.phase_for(m, st, at=at).key == "error"
    assert C.live_target_keys(m, st, at) == []


def test_a_future_attempt_time_is_not_believed(at):
    m = monitor(at)
    st = available(at, success_ago=timedelta(minutes=1), attempt_ago=-timedelta(hours=1))
    assert C.phase_for(m, st, at=at).key == "stale"


def test_missing_and_small_skew_timestamps(at):
    m = monitor(at)
    assert C.last_successful_check(MonitorState(), at) is None
    ahead = available(at, success_ago=-timedelta(minutes=2))          # even two minutes ahead (PR #33)
    assert C.last_successful_check(ahead, at) is None
    assert C.phase_for(m, ahead, at=at).key != "available"
    past = available(at, success_ago=timedelta(seconds=1))
    assert C.last_successful_check(past, at) == past.last_success_at


def test_the_card_never_shows_a_future_time_as_the_last_successful_check(at, monkeypatch):
    rendered = []
    monkeypatch.setattr(C, "html", lambda markup, **k: rendered.append(markup))
    m = monitor(at)
    st = available(at, success_ago=-timedelta(hours=2), attempt_ago=timedelta(minutes=1))
    C.active_monitor_card(m, st, at=at)
    from config.timezone import fmt_time

    assert fmt_time(st.last_success_at) not in "".join(rendered)


# ══════════════════════════════════════════════════════════════════════════
# Blocker 3: never a known-expired ID token
# ══════════════════════════════════════════════════════════════════════════
@pytest.fixture
def signed_in(monkeypatch):
    import streamlit as st

    state = {session.USER_KEY: session.AuthUser(uid="uid-ravi", email="ravi@example.com", id_token="old",
                                                refresh_token="refresh.uid-ravi",
                                                expires_at=time.time() + 1)}       # one second left
    monkeypatch.setattr(st, "session_state", state)
    clock = [1000.0]
    monkeypatch.setattr(session, "_now", lambda: clock[0])
    return state, clock


def _refresh_answers(monkeypatch, answers):
    """Each refresh call takes the next answer: an exception to raise, or
    ``"ok"`` for the real (fake) Firebase."""
    real = firebase.FirebaseAuth.refresh
    calls = []

    def refresh(self, token):
        answer = answers[min(len(calls), len(answers) - 1)]
        calls.append(answer)
        if isinstance(answer, Exception):
            raise answer
        return real(self, token)
    monkeypatch.setattr(firebase.FirebaseAuth, "refresh", refresh)
    return calls


def test_codex_reproduction_never_returns_the_expired_token(signed_in, monkeypatch, fake):  # noqa: F811
    """A transient failure one second before expiry, then a refresh endpoint
    that succeeds on its next call: after expiry the fresh token is returned,
    within the cooldown — never the expired one."""
    state, clock = signed_in
    calls = _refresh_answers(monkeypatch, [AuthError("down", "network", 0), "ok"])
    assert session.id_token() == "old"                               # still valid: reused
    state[session.USER_KEY].expires_at = time.time() - 1            # it has now expired
    clock[0] += 2                                                    # well inside the 30 s cooldown
    assert session.id_token() == "id.uid-ravi"                       # renewed, not the expired token
    assert len(calls) == 2
    assert session.current_user() is not None


def test_an_expired_token_that_cannot_be_renewed_is_never_sent(signed_in, monkeypatch):
    state, clock = signed_in
    calls = _refresh_answers(monkeypatch, [AuthError("down", "network", 0)])
    state[session.USER_KEY].expires_at = time.time() - 1
    with pytest.raises(session.TokenUnavailable):
        session.id_token()
    with pytest.raises(session.TokenUnavailable):                    # bounded: no second network wait
        session.id_token()
    assert len(calls) == 1
    clock[0] += session.EXPIRED_RETRY_SECONDS + 1
    with pytest.raises(session.TokenUnavailable):
        session.id_token()
    assert len(calls) == 2                                           # tried again after the wait
    assert session.current_user() is not None                        # not a sign-out


def test_a_valid_token_is_still_reused_during_the_cooldown(signed_in, monkeypatch):
    state, clock = signed_in
    state[session.USER_KEY].expires_at = time.time() + 60          # inside the margin, not expired
    calls = _refresh_answers(monkeypatch, [AuthError("down", "network", 0)])
    assert [session.id_token() for _ in range(5)] == ["old"] * 5
    assert len(calls) == 1


def test_a_definite_refusal_still_signs_out_with_an_expired_token(signed_in, monkeypatch):
    state, clock = signed_in
    state[session.USER_KEY].expires_at = time.time() - 1
    _refresh_answers(monkeypatch, [AuthError("revoked", "TOKEN_EXPIRED", 400)])
    assert session.id_token() == "" and session.current_user() is None


def test_the_seven_day_deadline_still_applies(signed_in):
    state, clock = signed_in
    state[session.SESSION_EXPIRES_KEY] = time.time() - 1
    assert session.id_token() == "" and session.current_user() is None


def test_firestore_reports_an_unavailable_token_as_a_passing_credential_failure(monkeypatch):
    from config import firestore as fs

    def token():
        raise session.TokenUnavailable()
    client = fs.FirestoreClient("proj", token, transport=lambda *a: (_ for _ in ()).throw(AssertionError("sent")))
    with pytest.raises(fs.FirestoreError) as exc:
        client._call_once("GET", "/monitors/x")
    assert exc.value.status == 0 and "credential unavailable" in str(exc.value)
