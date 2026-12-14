"""Saving a new monitor when the store refuses the write.

Production, 14 Dec 2026 (Streamlit Cloud log): after the release that offers
the administrator a two-minute interval, Start Monitoring answered
``[firestore] POST :commit: HTTP 403 PERMISSION_DENIED`` and the page showed
Streamlit's error page under the "Saving your monitor" spinner. The published
Firestore rules still allow the administrator only five minutes below ten
(``firestore.rules`` in the repository allows two; rules are published by
hand). ``tests/test_monitor_save_emulator.py`` reproduces the refusal on the
Firestore emulator; this pins what the app does with it.

A refused write saves nothing (one atomic commit of this monitor alone), so
the app must say exactly that: no exception page, no "watching" message, no
check started, no history row, and the wizard kept so the person can choose
another interval and save again.
"""
from __future__ import annotations

import pytest

from config.firestore import FirestoreError
from monitor import state as state_mod
from monitor.models import ANY_FORMAT
from monitor.state import load_history, load_monitors
from tests.test_app import run
from tests.test_scheduling import dispatches, seeded  # noqa: F401 - fixtures used by name


@pytest.fixture(autouse=True)
def no_scope_left_behind():
    """The app script registers its signed-in scope with ``monitor.state``;
    clear it afterwards, as tests/test_monitor_limit.py does, so no later
    test reads the store as this session's account."""
    yield
    state_mod.set_scope_provider(None)
    state_mod.invalidate_cache()


def refuse(monkeypatch, exc: Exception) -> list:
    """The store answers the monitor's commit with ``exc``, as Firestore did."""
    attempts = []
    real = state_mod._JsonStore.save_monitors

    def save_monitors(self, monitors, *a, **k):
        attempts.append([m.interval_minutes for m in k.get("changed") or monitors])
        raise exc

    monkeypatch.setattr(state_mod._JsonStore, "save_monitors", save_monitors)
    return attempts, real


def wizard(seeded, interval: int):  # noqa: F811
    """The monitoring step, drawn twice before Start (as tests/test_scheduling.py does)."""
    app = run(step=5, location="hyderabad", movie_id=seeded, theatres=["ALLU"],
              formats={"ALLU": ["Dolby Cinema"]}, interval=interval)
    return app.run()


def errors(app) -> str:
    return " ".join(e.value for e in app.error)


PERMISSION_DENIED = FirestoreError("Missing or insufficient permissions.", 403, "PERMISSION_DENIED")


def test_a_refused_two_minute_monitor_is_reported_and_nothing_is_saved_or_started(seeded, dispatches, monkeypatch):  # noqa: F811
    attempts, _real = refuse(monkeypatch, PERMISSION_DENIED)
    app = wizard(seeded, 2)
    app.button(key="start").click().run()
    assert not app.exception, [str(e) for e in app.exception]          # no error page
    assert attempts == [[2]]                                           # the save was tried once
    assert "refused a 2-minute interval" in errors(app) and "nothing was saved" in errors(app)
    assert "publish the updated Firestore rules" in errors(app)
    assert "Watching" not in " ".join(m.value for m in app.markdown)   # never reported as started
    assert load_monitors() == [] and dispatches == [] and load_history() == []
    # The wizard is kept, so nothing has to be re-entered to choose another
    # interval and save again (a save that is not refused is the existing
    # tests' — tests/test_scheduling.py — and the emulator test's).
    assert app.session_state["step"] == 5 and app.session_state["theatres"] == ["ALLU"]


def test_a_refusal_at_another_interval_says_permission_was_denied(seeded, dispatches, monkeypatch):  # noqa: F811
    refuse(monkeypatch, PERMISSION_DENIED)
    app = wizard(seeded, 5)
    app.button(key="start").click().run()
    assert not app.exception
    assert "permission denied" in errors(app) and "refused a" not in errors(app)
    assert load_monitors() == [] and dispatches == []


@pytest.mark.parametrize("exc", [
    FirestoreError("The service is currently unavailable.", 503, "UNAVAILABLE"),
    FirestoreError("no answer", 0, ""),
    state_mod.StoreWriteError("write not confirmed"),
])
def test_any_other_write_failure_is_reported_and_nothing_is_started(seeded, dispatches, monkeypatch, exc):  # noqa: F811
    refuse(monkeypatch, exc)
    app = wizard(seeded, 10)
    app.button(key="start").click().run()
    assert not app.exception
    assert "could not be written" in errors(app) and "nothing was saved" in errors(app)
    assert load_monitors() == [] and dispatches == [] and load_history() == []


def test_the_message_never_carries_the_raw_error():
    from ui.save_errors import save_failure_message

    leaky = FirestoreError("denied at projects/p/databases/(default)/documents/monitors/abc123", 403,
                           "PERMISSION_DENIED")
    for interval in (2, 5, 10):
        message = save_failure_message(leaky, interval)
        assert "projects/" not in message and "abc123" not in message


def test_an_any_format_save_still_works_unchanged(seeded, dispatches):  # noqa: F811
    app = run(step=5, location="hyderabad", movie_id=seeded, theatres=["ALLU"], formats={"ALLU": [ANY_FORMAT]})
    app.button(key="start").click().run()
    assert not app.exception and len(load_monitors()) == 1 and not app.error
