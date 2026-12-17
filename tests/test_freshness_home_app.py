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


def test_two_monitors_the_second_supplies_the_banner_then_sells_out(make_monitor, at, monkeypatch):
    """Two running monitors: the rail shows the first, the *second* supplies
    the banner. The rail fragment's read must cover the banner's monitor, and
    its SOLD OUT must take the banner and the radar's glow away."""
    from monitor import state as state_mod

    banner = _seed(make_monitor, success_at=at - timedelta(minutes=2), attempt_at=at - timedelta(minutes=2),
                   errors=0)
    rail = make_monitor()                                    # newer: first in the list, the rail's monitor
    upsert_monitor(rail, mirror=False)
    from monitor.state import load_state

    states = load_state()                                    # the JSON store writes its file whole: keep both
    states[rail.id] = MonitorState(last_check_at=at - timedelta(minutes=1),
                                   last_success_at=at - timedelta(minutes=1), check_count=3, success_count=3)
    save_state(states, mirror=False)
    asked = []
    real = state_mod.load_states_for

    def recording(ids):
        asked.append(list(ids))
        return real(ids)
    monkeypatch.setattr(state_mod, "load_states_for", recording)

    app = run()
    assert not app.exception
    assert state_mod.load_monitors()[0].id == rail.id                   # the rail is the first monitor
    body = text(app)
    assert "TICKETS ARE LIVE" in body and BOOK in body                  # supplied by the second one
    assert 'tr-hero-radar" data-state="success"' in body
    # The page's own load read both; the panel reads again only what comes
    # due (ui.live_poll) — or everything, on "Refresh status".
    app.button(key=f"live_refresh_{rail.id}").click().run()
    assert any(rail.id in ids and banner.id in ids for ids in asked)    # the fragment watches both

    sold = MonitorState(last_check_at=at, last_success_at=at,              # a later check wrote it
                        check_count=15, success_count=15)
    sold.target(banner.targets[0].key).availability = Availability.SOLD_OUT
    states = load_state()
    states[banner.id] = sold
    save_state(states, mirror=False)
    state_mod.invalidate_cache()
    app.button(key=f"live_refresh_{rail.id}").click().run()
    assert not app.exception
    body = text(app)
    assert "TICKETS ARE LIVE" not in body and BOOK not in body
    assert 'tr-hero-radar" data-state="success"' not in body


def test_one_required_rerun_then_none_on_unchanged_state(make_monitor, at, monkeypatch):
    """The second monitor supplies the banner and sells out: exactly one
    "changed" verdict (one whole-app rerun), after which the same state gives
    only "unchanged" — no further reruns, no cached-state loop."""
    from monitor import state as state_mod
    from monitor.state import load_state
    from ui import home

    banner = _seed(make_monitor, success_at=at - timedelta(minutes=2), attempt_at=at - timedelta(minutes=2),
                   errors=0)
    rail = make_monitor()
    upsert_monitor(rail, mirror=False)
    states = load_state()
    states[rail.id] = MonitorState(last_check_at=at - timedelta(minutes=1),
                                   last_success_at=at - timedelta(minutes=1), check_count=3, success_count=3)
    save_state(states, mirror=False)
    verdicts = []
    real = home.status_changed

    def recording(*a, **k):
        verdicts.append(real(*a, **k))
        return verdicts[-1]
    monkeypatch.setattr(home, "status_changed", recording)

    app = run()
    assert not app.exception and verdicts and not any(verdicts)            # first paint: nothing to redraw
    verdicts.clear()
    sold = MonitorState(last_check_at=at, last_success_at=at,              # a later check wrote it
                        check_count=15, success_count=15)
    sold.target(banner.targets[0].key).availability = Availability.SOLD_OUT
    states = load_state()
    states[banner.id] = sold
    save_state(states, mirror=False)
    # The page draws its cached view; the panel's read (here the manual
    # refresh — the same read a due check triggers) sees SOLD OUT.
    app.button(key=f"live_refresh_{rail.id}").click().run()
    assert not app.exception
    assert verdicts.count(True) == 1 and verdicts[-1] is False             # one rerun, then it agrees with itself
    assert "TICKETS ARE LIVE" not in text(app)
    verdicts.clear()
    app.run()                                                              # nothing changed since
    assert not app.exception and verdicts and not any(verdicts)            # zero unnecessary reruns
