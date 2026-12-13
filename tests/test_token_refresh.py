"""A token refresh Google cannot answer is not retried on every request.

Every Firestore request — each retry attempt included — asks
``auth.session.id_token()`` for a token, and one refresh can wait out a
12-second timeout. After a failure that is not Google refusing the session,
the current token is used for a short while instead of a fresh attempt per
request. Session-ending answers still sign out at once; nothing here signs
anybody in or extends anything.
"""

from __future__ import annotations

import time

import pytest

from auth import firebase, session
from auth.firebase import AuthError
from tests.test_auth import fake  # noqa: F401 - fixture


@pytest.fixture
def signed_in(monkeypatch):
    import streamlit as st

    state = {session.USER_KEY: session.AuthUser(uid="uid-ravi", email="ravi@example.com", id_token="old",
                                                refresh_token="refresh.uid-ravi",
                                                expires_at=time.time() + 30)}       # inside the refresh margin
    monkeypatch.setattr(st, "session_state", state)
    clock = [1000.0]
    monkeypatch.setattr(session, "_now", lambda: clock[0])
    return state, clock


def outage(monkeypatch, code="network", status=0):
    calls = []

    def refresh(self, token):
        calls.append(token)
        raise AuthError("Google could not be reached", code, status=status)
    monkeypatch.setattr(firebase.FirebaseAuth, "refresh", refresh)
    return calls


def test_a_transient_failure_is_not_retried_on_every_request(signed_in, monkeypatch):
    state, clock = signed_in
    calls = outage(monkeypatch)
    tokens = [session.id_token() for _ in range(8)]                 # eight requests in one page run
    assert tokens == ["old"] * 8                                     # the current token, as before
    assert len(calls) == 1                                           # one attempt, not eight
    assert session.current_user() is not None                        # still signed in


def test_the_refresh_is_tried_again_after_the_wait(signed_in, monkeypatch, fake):  # noqa: F811
    state, clock = signed_in
    calls = outage(monkeypatch)
    session.id_token()
    clock[0] += session.REFRESH_RETRY_SECONDS - 1
    session.id_token()
    assert len(calls) == 1
    monkeypatch.undo()                                               # Google answers again
    import streamlit as st

    monkeypatch.setattr(st, "session_state", state)
    monkeypatch.setattr(session, "_now", lambda: clock[0])
    monkeypatch.setenv("FIREBASE_WEB_API_KEY", "test-web-api-key")
    monkeypatch.setattr(firebase, "_post", fake)
    clock[0] += 2
    assert session.id_token() == "id.uid-ravi"                       # refreshed
    assert session.REFRESH_FAILED_KEY not in state                   # the wait is over


def test_a_session_ending_answer_still_signs_out_at_once(signed_in, monkeypatch):
    state, clock = signed_in
    outage(monkeypatch, code="TOKEN_EXPIRED", status=400)
    assert session.id_token() == ""
    assert session.current_user() is None


def test_a_session_ending_answer_after_a_transient_one_still_signs_out(signed_in, monkeypatch):
    state, clock = signed_in
    outage(monkeypatch)
    session.id_token()
    clock[0] += session.REFRESH_RETRY_SECONDS + 1
    outage(monkeypatch, code="USER_DISABLED", status=400)
    assert session.id_token() == "" and session.current_user() is None


def test_a_token_far_from_expiry_never_calls_google(signed_in, monkeypatch):
    state, clock = signed_in
    calls = outage(monkeypatch)
    state[session.USER_KEY].expires_at = time.time() + 3600
    assert session.id_token() == "old" and calls == []


def test_the_seven_day_deadline_still_ends_the_session(signed_in, monkeypatch):
    state, clock = signed_in
    state[session.SESSION_EXPIRES_KEY] = time.time() - 1
    assert session.id_token() == "" and session.current_user() is None
