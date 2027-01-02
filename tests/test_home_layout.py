"""Home as 3.3 draws it (``ui/home.py`` + ``app.page_home``): who and where,
what TicketRadar is for, the tickets that were found, what is being watched, and
the films. Drawn in reading order in keyed containers, with no ``st.columns``, so
the monitors are never a squeezed column.
"""

from __future__ import annotations

import inspect
import re
from pathlib import Path

import pytest

from monitor.models import Availability
from monitor.state import MonitorState, save_state, upsert_monitor
from tests.test_app import run, seeded, text  # noqa: F401 - seeded is a fixture
from ui import components as C
from ui import crafts, home

pytestmark = pytest.mark.usefixtures("signed_in")


def _live_state(at):
    state = MonitorState(last_check_at=at, last_success_at=at, check_count=4, success_count=4)
    live = state.target("ALLU::Dolby Cinema")
    live.availability = Availability.AVAILABLE
    live.since = at
    live.booking_url = "https://in.bookmyshow.com/x"
    live.time_labels = ["07:30 PM"]
    return state


def _markup(app) -> str:
    """Home's markup with every ``<style>`` block removed, so a class name
    inside a stylesheet is never mistaken for the element that carries it."""
    return re.sub(r"<style>.*?</style>", "", text(app), flags=re.S)


def _order(body: str, *needles: str) -> list[int]:
    positions = [body.find(n) for n in needles]
    assert all(p >= 0 for p in positions), dict(zip(needles, positions))
    return positions


# ──────────────────────────────────────────────────────────────────────────
# What is on it
# ──────────────────────────────────────────────────────────────────────────
def test_everything_is_in_reading_order_with_tickets_on_sale(make_monitor, at):
    monitor = make_monitor()
    upsert_monitor(monitor, mirror=False)
    save_state({monitor.id: _live_state(at)}, mirror=False)

    app = run()
    assert not app.exception, [str(e) for e in app.exception]
    body = _markup(app)
    hello, hero, live, rail, films = _order(body, '<div class="tr-hello">', "Never miss your favourite show.", '<div class="tr-live">', "Active monitors", "Choose a movie")
    assert hello < hero < live < rail < films
    assert body.count("Never miss your favourite show.") == 1 and body.count('<div class="tr-live">') == 1
    assert "Get notified when the tickets you want become available." in body and "Still checking AMB Cinemas" in body
    keys = {b.key for b in app.button}
    assert {"hero_start", "hero_explore", f"detail_{monitor.id}", f"stop_{monitor.id}"} <= keys
    # the workings are not Home's, whoever looks
    for gone in ("heartbeat", "Platform", "uota", "Runtime", "Cinema-dates", "atchdog"):
        assert gone not in body, gone


def test_the_monitors_on_home_keep_their_actions_and_their_live_reading(make_monitor):
    import app

    monitors = [make_monitor() for _ in range(5)]
    for m in monitors:
        upsert_monitor(m, mirror=False)
    a = run()
    assert not a.exception
    shown = [b.key for b in a.button if (b.key or "").startswith("stop_")]
    assert len(shown) == app_module_limit() and a.button(key="home_all_monitors").label == "All 5 monitors"
    first = shown[0].removeprefix("stop_")
    assert a.button(key=f"detail_{first}").label == "Details" and a.button(key=f"stop_{first}").label == "Stop"
    assert 'class="tr-tl' not in _markup(a)                                  # what happened is on History

    panel = inspect.getsource(app.live_monitor_panel)
    assert "state_store.load_states_for(asked)" in panel and 'key=f"live_refresh_{monitor.id}"' in panel
    small = inspect.getsource(app.mini_monitor)
    assert "on_click=detail.open_detail" in small and "on_click=do_stop_monitor_from_rail" in small and "on_click=do_pause_from_rail" in small
    a.button(key="home_all_monitors").click().run()
    assert a.session_state["page"] == "My Monitors"


def app_module_limit() -> int:
    import app

    return app.HOME_MONITORS


def test_the_page_is_keyed_containers_in_reading_order_and_no_columns():
    import app

    src = inspect.getsource(app.page_home)
    keys = re.findall(r'st\.container\(key="(tr\w+)"', src)
    assert keys == ["trhome", "trstatus", "trhero", "trrow_hero", "trlive", "trrail", "trwizard", "trfoot"]
    assert "st.columns(" not in src
    for call in ("detail.dialog(monitors, states)", "user_notice(monitors, states)", "rail(monitors, states)", "wizard(monitors, settings=settings, making=making)"):
        assert call in src, call
    assert "flow.request_reset()\n    st.rerun()" in inspect.getsource(app.start_monitor)


# ──────────────────────────────────────────────────────────────────────────
# What is drawn around it
# ──────────────────────────────────────────────────────────────────────────
def test_all_twenty_four_crafts_are_at_the_foot_of_home_each_with_a_line():
    body = _markup(run())
    # the line rides the mark's aria-label — Home draws no data-tip, because
    # it turns the constellation's tooltip pseudo-element off
    tips = re.findall(r'class="tr-craft[^"]*"[^>]*aria-label="([^"]+)"', body)
    assert len(tips) == 24 and {t.split(" — ")[0] for t in tips} == {c.label for c in crafts.CRAFTS}
    assert set(home.LINES) == set(crafts.BY_KEY)
    assert "Thokkukuntu povaale!" in body and "I am Iron Man." in body and "Why so serious?" in body
    assert 'tabindex="0"' in body                                          # reachable by keyboard
    assert body.index("Choose a movie") < body.index('class="tr-home-strip"')


def test_the_radar_sits_in_the_hero_and_follows_the_truth(make_monitor, at, monkeypatch):
    drawn = []
    monkeypatch.setattr(C, "html", drawn.append)
    monitor, stopped = make_monitor(), make_monitor()
    stopped.stop()
    for monitors, states, mood in (([monitor], {monitor.id: _live_state(at)}, "success"), ([monitor], {}, "scanning"), ([stopped], {}, "idle")):
        drawn.clear()
        home.hero(monitors, states)
        assert f'<div class="rd" data-state="{mood}" aria-hidden="true">' in drawn[0] and 'class="tr-radar home"' in drawn[0]
    assert "pointer-events:none" in home.CSS.split(".tr-promise .rd {")[1].split("}")[0]


def test_homes_stylesheet_lays_the_page_out_and_loads_nothing():
    css = home.CSS
    assert css.startswith("<style>") and len(css) < 20000                 # it was 30,000 before 3.3
    desktop = css[css.index("@media (min-width: 1150px)"):]
    assert ':has([class*="st-key-trrail"]) { display:grid !important;' in desktop
    assert f"minmax({home.RAIL_MIN}px, 372px)" in desktop and home.RAIL_MIN >= 320
    assert ':has(> [class*="st-key-trrail"]) { grid-column: 2; grid-row: 2 / span 2; margin-bottom:0; }' in desktop
    assert ':has(> [class*="st-key-trstatus"]) { grid-column: 1 / -1; grid-row: 1; }' in desktop
    assert "@media (prefers-reduced-motion: reduce)" in css
    assert "http" not in css.replace("http://www.w3.org", "").replace("http%3A%2F%2Fwww.w3.org", "")   # no external assets
    assert "base64" not in css and "blur(18px)" not in css


def test_the_layer_adds_no_reads_no_fragments_no_widgets():
    import app

    home_src = Path("ui/home.py").read_text(encoding="utf-8")
    code = home_src.split('"""', 2)[2]
    assert "load_" not in code and "state_store" not in code and "st.rerun" not in code
    assert "st.button(" not in code and "flow.pick(" not in code and "import streamlit" not in code
    page = inspect.getsource(app.page_home) + inspect.getsource(app.wizard)
    assert "load_" not in page and "st.rerun()" not in page
    assert Path("app.py").read_text(encoding="utf-8").count("@st.fragment") == 1


def test_with_nothing_running_the_page_says_how_to_begin(seeded):  # noqa: F811
    app = run()
    assert not app.exception
    body = _markup(app)
    assert "Never miss your favourite show." in body and "Nothing is being watched yet" in body
    assert 'data-state="idle"' in body                                       # the radar rests
    assert any((b.key or "").startswith("movie_") for b in app.button)
