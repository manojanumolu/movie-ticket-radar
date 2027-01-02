"""PR #33 authentication blockers, on the real signed-in dashboard path.

A. ``TokenUnavailable`` (an ID token that expired and could not be renewed
   just now) must become the controlled "sign-in is being renewed" warning on
   the page — through the parallel page read, which asks the token provider
   directly — never a generic Streamlit error, never an empty account, never
   a sign-out, and never an expired token sent to Firestore.
B. A missing refresh token must not bypass the expiry check.

The dashboard tests run ``app.py`` with Streamlit's AppTest against the
rule-enforcing in-memory Firestore, signed in through the app's own token
provider (``auth.session.id_token``).
"""

from __future__ import annotations

import time

import pytest

from auth import firebase, session
from auth.firebase import AuthError
from monitor import state as state_mod
from tests.test_isolation import PROJECT, MemoryFirestore

AppTest = pytest.importorskip("streamlit.testing.v1").AppTest
UID = "uid-renew"
TOKEN = f"id.{UID}"              # what the in-memory Firestore accepts for this account


class Clock:
    def __init__(self):
        self.now = time.time()

    def time(self):
        return self.now


@pytest.fixture
def cloud(monkeypatch):
    """The app on Firestore (in memory, rules enforced), its token provider
    on a controllable clock, and a signed-in account whose ID token has one
    second left. Each test chooses what the refresh endpoint does."""
    store = MemoryFirestore()
    monkeypatch.setattr(state_mod, "_transport", store)
    monkeypatch.setattr(state_mod, "_admin", None)
    monkeypatch.setattr(state_mod, "_owner_of", {})
    monkeypatch.setenv("FIREBASE_PROJECT_ID", PROJECT)
    monkeypatch.setenv("TICKETRADAR_FIRESTORE_ENABLED", "true")
    clock = Clock()
    monkeypatch.setattr(session, "time", clock)
    monkeypatch.setattr(session, "_now", clock.time)
    started = clock.now

    def restore():
        import streamlit as st

        if st.session_state.get("auth_restore_tried"):
            return None
        st.session_state["auth_restore_tried"] = True
        user = session.AuthUser(uid=UID, email="renew@example.com", display_name="Renew Person",
                                id_token=TOKEN, refresh_token="refresh.renew",
                                expires_at=clock.now + 1, admin=True)       # one second left
        st.session_state[session.USER_KEY] = user
        st.session_state[session.SESSION_STARTED_KEY] = started
        st.session_state[session.SESSION_EXPIRES_KEY] = started + session.SESSION_SECONDS
        return user
    monkeypatch.setattr(session, "restore", restore)

    class Cloud:
        calls = store.calls
        tokens_sent: list[str] = []

    real_call = store.__call__

    def recording(method, url, token, body):
        Cloud.tokens_sent.append(token)
        return real_call(method, url, token, body)
    monkeypatch.setattr(state_mod, "_transport", recording)
    Cloud.clock = clock
    yield Cloud
    state_mod.set_scope_provider(None)


def _refresh(monkeypatch, clock, answers):
    calls = []

    def refresh(self, token):
        answer = answers[min(len(calls), len(answers) - 1)]
        calls.append(answer)
        if answer == "timeout":
            clock.now += 12                                  # the request times out 12 s later
            raise AuthError("Google could not be reached", "network", 0)
        if isinstance(answer, AuthError):
            raise answer
        return firebase.Credentials(uid=UID, email="renew@example.com", display_name="", id_token="id." + UID,
                                    refresh_token="refresh.renew", expires_in=3600)
    monkeypatch.setattr(firebase.FirebaseAuth, "refresh", refresh)
    return calls


def _run(page="Home"):
    from tests.conftest import APP_SCRIPT

    app = AppTest.from_file(APP_SCRIPT, default_timeout=60)
    app.session_state["page"] = page
    return app.run()


def _body(app) -> str:
    return " ".join([m.value for m in app.markdown] + [w.value for w in app.warning]
                    + [c.value for c in app.caption] + [e.value for e in app.error])


# ── A. The exact Codex sequence, on the real dashboard path ──────────────
@pytest.mark.parametrize("page", ["Home", "My Monitors", "Settings"])
def test_a_refresh_timing_out_after_expiry_shows_the_renewal_warning(cloud, monkeypatch, page):
    """ID token one second from expiry; refresh begins; it times out 12 s
    later. The page shows the renewal warning — not a generic app error —
    with nothing sent to Firestore under the expired token, no empty account
    and no sign-out."""
    calls = _refresh(monkeypatch, cloud.clock, ["timeout"])
    app = _run(page)
    assert not app.exception, [e.value for e in app.exception]          # no generic Streamlit error
    assert any("sign-in is being renewed" in w.value.lower() for w in app.warning)
    assert calls == ["timeout"]
    assert cloud.tokens_sent == []                                       # nothing reached Firestore: not the expired token, not anything
    body = _body(app)
    assert "Active monitor" not in body and "Nothing is being watched yet" not in body   # not drawn as an empty account
    assert app.session_state[session.USER_KEY] is not None              # not signed out


def test_the_next_run_renews_and_loads_the_dashboard(cloud, monkeypatch):
    """Recovery: once Google answers again, the same session loads normally."""
    _refresh(monkeypatch, cloud.clock, ["timeout", "ok"])
    app = _run("My Monitors")
    assert any("renewed" in w.value.lower() for w in app.warning)
    cloud.clock.now += session.EXPIRED_RETRY_SECONDS + 1
    app.run()
    assert not app.exception and not any("renewed" in w.value.lower() for w in app.warning)


def test_a_genuine_firestore_error_is_not_mistaken_for_renewal(cloud, monkeypatch):
    """Only the renewal condition is softened: another credential failure
    still surfaces as an error."""
    from config import firestore as fs

    def broken(method, url, token, body):
        raise fs.FirestoreError("Firestore credential unavailable (RefreshError)", 401)
    monkeypatch.setattr(state_mod, "_transport", broken)
    monkeypatch.setattr(firebase.FirebaseAuth, "refresh",
                        lambda self, token: firebase.Credentials(uid=UID, email="", display_name="",
                                                                 id_token=TOKEN, refresh_token="r",
                                                                 expires_in=3600))
    app = _run("My Monitors")
    assert app.exception or app.error                                    # surfaced, not a renewal warning
    assert not any("renewed" in w.value.lower() for w in app.warning)


# ── B and the id_token() contract, case by case ──────────────────────────
@pytest.fixture
def bare(monkeypatch):
    import streamlit as st

    clock = Clock()
    monkeypatch.setattr(session, "time", clock)
    monkeypatch.setattr(session, "_now", clock.time)
    state: dict = {}
    monkeypatch.setattr(st, "session_state", state)

    def signed_in(*, expires_in, refresh="refresh.renew"):
        state[session.USER_KEY] = session.AuthUser(uid=UID, email="r@example.com", id_token=TOKEN,
                                                    refresh_token=refresh, expires_at=clock.now + expires_in)
        state[session.SESSION_EXPIRES_KEY] = clock.now + session.SESSION_SECONDS
    return state, clock, signed_in


def test_expired_token_with_no_refresh_token_is_never_returned(bare, monkeypatch):
    state, clock, signed_in = bare
    signed_in(expires_in=-1, refresh="")
    monkeypatch.setattr(firebase.FirebaseAuth, "refresh",
                        lambda *a: (_ for _ in ()).throw(AssertionError("nothing to refresh with")))
    with pytest.raises(session.TokenUnavailable):
        session.id_token()
    assert session.current_user() is None                               # it can never be renewed: session ends


def test_valid_token_with_no_refresh_token_is_still_used(bare):
    state, clock, signed_in = bare
    signed_in(expires_in=60, refresh="")                                 # inside the margin, still valid
    assert session.id_token() == TOKEN
    signed_in(expires_in=3600, refresh="")
    assert session.id_token() == TOKEN


def test_expired_token_with_a_refresh_token_is_renewed(bare, monkeypatch):
    state, clock, signed_in = bare
    signed_in(expires_in=-1)
    _refresh(monkeypatch, clock, ["ok"])
    assert session.id_token() == "id." + UID and state[session.USER_KEY].expires_at > clock.now


def test_refresh_starting_before_expiry_and_timing_out_after_it(bare, monkeypatch):
    state, clock, signed_in = bare
    signed_in(expires_in=1)
    _refresh(monkeypatch, clock, ["timeout"])
    with pytest.raises(session.TokenUnavailable):
        session.id_token()
    assert session.current_user() is not None


def test_a_transient_failure_during_the_cooldown(bare, monkeypatch):
    state, clock, signed_in = bare
    signed_in(expires_in=60)                                             # valid: cooldown reuse
    calls = _refresh(monkeypatch, clock, [AuthError("down", "network", 0)])
    assert [session.id_token() for _ in range(3)] == [TOKEN] * 3 and len(calls) == 1
    clock.now += 61                                                      # expired inside the cooldown
    with pytest.raises(session.TokenUnavailable):
        session.id_token()                                               # renewal tried, fails: never the token
    assert len(calls) == 2
    with pytest.raises(session.TokenUnavailable):
        session.id_token()                                               # bounded: no further wait
    assert len(calls) == 2


def test_a_definite_refusal_signs_out(bare, monkeypatch):
    state, clock, signed_in = bare
    signed_in(expires_in=1)
    _refresh(monkeypatch, clock, [AuthError("revoked", "TOKEN_EXPIRED", 400)])
    assert session.id_token() == "" and session.current_user() is None


def test_the_seven_day_deadline_ends_the_session(bare):
    state, clock, signed_in = bare
    signed_in(expires_in=3600)
    state[session.SESSION_EXPIRES_KEY] = clock.now - 1
    assert session.id_token() == "" and session.current_user() is None
