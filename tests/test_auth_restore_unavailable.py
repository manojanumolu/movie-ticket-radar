"""A restore Google cannot answer is not a sign-out.

The reported symptom: a TicketRadar tab left open shows the login page when
the person comes back, and a reload brings the account straight back.

Root cause (reproduced in a real browser, ``tests/test_auth_bridge_browser.py``):
every time an open tab gets a new Streamlit session — the server rebooted or
redeployed, the websocket was away longer than Streamlit keeps a disconnected
session, Chrome discarded the tab — the session is restored by one server-side
exchange of the cookie's refresh token with Google. ``restore()`` treated *any*
failure of that exchange as a refusal: a timeout, a connection reset or a 503
drew the login page as if the person were signed out, and queued the session
cookie's deletion. Because the deletion only reaches the browser on the next
run, a reload made straight away still found the cookie and restored — the
alternation. Interacting with the login page first deleted the cookie for good.

These run the real gate, the real ``restore()`` and the suite's fake Firebase,
with Google made unreachable (or overloaded) for a set number of calls.
"""

from __future__ import annotations

import time

import pytest
import requests

from auth import firebase, session
from tests.test_auth import on_login_page, in_the_app, run
from tests.test_auth_bridge_recovery import (  # noqa: F401 - fixtures and helpers
    World,
    nobody_is_signed_in,
    text,
    waiting,
    world,
)
from ui import restoring

#: How Google fails to answer: the transport (``network``) or an HTTP status.
FAILURES = {
    "network": None,
    "503": (503, {"error": {"code": 503, "message": "UNAVAILABLE", "status": "UNAVAILABLE"}}),
    "500": (500, {"error": {"code": 500, "message": "INTERNAL", "status": "INTERNAL"}}),
    "429": (429, {"error": {"code": 429, "message": "RESOURCE_EXHAUSTED", "status": "RESOURCE_EXHAUSTED"}}),
    "too-many": (400, {"error": {"code": 400, "message": "TOO_MANY_ATTEMPTS_TRY_LATER : later"}}),
}


class Unreachable:
    """``firebase._post`` that fails the next ``n`` calls to ``action``."""

    def __init__(self, fb, how: str = "network"):
        self.fb, self.how = fb, how
        self.left: dict[str, int] = {}
        self.failed = 0

    def fail(self, action: str, n: int) -> None:
        self.left[action] = n

    def __call__(self, url, params, payload):
        action = url.rsplit(":", 1)[-1] if "accounts:" in url else "token"
        if self.left.get(action, 0) > 0:
            self.left[action] -= 1
            self.failed += 1
            if FAILURES[self.how] is None:
                raise requests.ConnectionError("Google unreachable")
            return FAILURES[self.how]
        return self.fb(url, params, payload)


@pytest.fixture
def google(world, monkeypatch):  # noqa: F811
    flaky = Unreachable(world.fb)
    monkeypatch.setattr(firebase, "_post", flaky)
    return flaky


def unavailable(app) -> bool:
    return restoring.UNAVAILABLE_TITLE in text(app)


def cookie_cleared(world: World) -> bool:
    return any(op["name"] == session.COOKIE and op["max_age"] == 0
               for render in world.frame.renders for op in render["ops"])


def due(world: World, app):
    """Move the clock past the next retry's deadline and run, as the watchdog does."""
    record = app.session_state[session.RESTORE_FAIL_KEY]
    world.now = record["at"] + session.RESTORE_RETRY_SECONDS[min(
        record["step"], len(session.RESTORE_RETRY_SECONDS) - 1)] + 0.1
    return app.run()


def scheduled(app) -> bool:
    """Is another automatic retry scheduled? (``restore_deadline`` from the
    session the app is running.)"""
    record = app.session_state[session.RESTORE_FAIL_KEY] if session.RESTORE_FAIL_KEY in app.session_state else None
    return isinstance(record, dict) and record["step"] < len(session.RESTORE_RETRY_SECONDS)


def restored(app) -> bool:
    user = app.session_state[session.USER_KEY] if session.USER_KEY in app.session_state else None
    return user is not None and user.uid == "uid-ravi"


# ──────────────────────────────────────────────────────────────────────────
# The reported symptom
# ──────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("how", list(FAILURES))
def test_google_not_answering_is_not_the_login_page_and_the_cookie_stays(world, google, how):  # noqa: F811
    google.how = how
    google.fail("token", 1)
    world.answer()
    app = run()
    assert not on_login_page(app), "a signed-in person must not be shown the sign-in form"
    assert not in_the_app(app) and nobody_is_signed_in(app)
    assert waiting(app)
    app = app.run()                                      # the run that would have deleted it
    assert not cookie_cleared(world)


def test_a_lookup_that_fails_after_a_good_refresh_is_also_transient(world, google):  # noqa: F811
    google.how = "503"
    google.fail("lookup", 1)
    world.answer()
    app = run()
    assert not on_login_page(app) and nobody_is_signed_in(app)
    app = due(world, app)
    assert restored(app) and in_the_app(app)


def test_the_session_comes_back_by_itself_when_google_answers_again(world, google):  # noqa: F811
    google.fail("token", 1)
    world.answer()
    app = run()
    assert not restored(app)
    app = due(world, app)
    assert restored(app) and in_the_app(app)
    assert not cookie_cleared(world)
    assert session.RESTORE_FAIL_KEY not in app.session_state


def test_nothing_is_retried_before_its_deadline(world, google):  # noqa: F811
    google.fail("token", 1)
    world.answer()
    app = run()
    calls = google.failed + world.calls("token")
    for _ in range(3):
        app = app.run()                                  # the watchdog ticking, clock unchanged
    assert google.failed + world.calls("token") == calls and not restored(app)


def test_retries_are_a_fixed_number_then_the_page_goes_quiet(world, google):  # noqa: F811
    google.fail("token", 999)
    world.answer()
    app = run()
    for _ in range(len(session.RESTORE_RETRY_SECONDS) + 3):
        app = due(world, app) if scheduled(app) else app.run()
    assert google.failed == 1 + len(session.RESTORE_RETRY_SECONDS)
    assert not scheduled(app)
    assert unavailable(app) and restoring.RECOVERY_RETRYING not in text(app)
    assert not on_login_page(app) and nobody_is_signed_in(app) and not in_the_app(app)
    assert not cookie_cleared(world)


def test_the_screen_says_what_happened_after_a_second_failure(world, google):  # noqa: F811
    google.fail("token", 2)
    world.answer()
    app = run()
    assert waiting(app) and not unavailable(app)         # one blip: still the beat
    app = due(world, app)
    assert unavailable(app) and restoring.RECOVERY_RETRYING in text(app)
    assert "You haven't been signed out" in text(app)


def test_try_again_after_the_schedule_restores(world, google):  # noqa: F811
    google.fail("token", 1 + len(session.RESTORE_RETRY_SECONDS))
    world.answer()
    app = run()
    while scheduled(app):
        app = due(world, app)
    assert unavailable(app) and not restored(app)
    app.button(key="tr_boot_retry").click().run()
    assert restored(app) and in_the_app(app)


def test_go_to_sign_in_shows_the_login_page_and_keeps_the_cookie(world, google):  # noqa: F811
    google.fail("token", 999)
    world.answer()
    app = run()
    app = due(world, app)
    app.button(key="tr_boot_sign_in").click().run()
    assert on_login_page(app) and nobody_is_signed_in(app)
    app = app.run()
    assert not cookie_cleared(world)


def test_a_refusal_on_a_retry_is_still_a_sign_out(world, google):  # noqa: F811
    google.fail("token", 1)
    world.frame.value = {"seen": 1, session.COOKIE: "refresh.revoked",
                         session.SESSION_STARTED_COOKIE: str(time.time() - 3600)}
    app = run()
    assert not on_login_page(app)
    app = due(world, app)                                # Google answers now: INVALID_REFRESH_TOKEN
    assert on_login_page(app) and nobody_is_signed_in(app)
    app = app.run()
    assert cookie_cleared(world)


def test_an_invalid_token_is_still_the_login_page_at_once(world, google):  # noqa: F811
    world.frame.value = {"seen": 1, session.COOKIE: "refresh.not-a-real-token",
                         session.SESSION_STARTED_COOKIE: str(time.time() - 3600)}
    app = run()
    assert on_login_page(app) and google.failed == 0
    app = app.run()
    assert cookie_cleared(world)


def test_a_signed_in_session_never_calls_google_again(world, google):  # noqa: F811
    world.answer()
    app = run()
    calls = world.calls("token")
    for _ in range(5):
        app = app.run()
    assert restored(app) and world.calls("token") == calls


@pytest.mark.parametrize(("code", "status", "refused"), [
    ("INVALID_REFRESH_TOKEN", 400, True), ("TOKEN_EXPIRED", 400, True), ("USER_DISABLED", 400, True),
    ("USER_NOT_FOUND", 400, True), ("INVALID_ID_TOKEN", 400, True), ("PROJECT_NUMBER_MISMATCH", 400, True),
    ("API_KEY_INVALID", 400, True), ("SOMETHING_NEW", 403, True),
    ("network", 0, False), ("malformed", 0, False), ("UNAVAILABLE", 503, False), ("HTTP_502", 502, False),
    ("RESOURCE_EXHAUSTED", 429, False), ("TOO_MANY_ATTEMPTS_TRY_LATER", 400, False), ("HTTP_408", 408, False),
])
def test_what_counts_as_a_refusal(code, status, refused):
    assert session.restore_refused(firebase.AuthError("x", code, status)) is refused
