"""Every page at nine widths, and the details dialog, in a real browser.

Synthetic monitors only (``TR_SEED_DIR``, tools/fake_firebase_app.py): one
running watch and 35 finished ones, so the pages are as long as a real
account's. Off by default, like the rest of the browser suite:

    TR_BROWSER_TESTS=1 python -m pytest tests/test_layout_browser.py
"""
from __future__ import annotations

import json
import os
import re
from datetime import timedelta

import pytest

from monitor.models import Availability, Monitor, MovieRef, TheatreTarget, now_ist
from monitor.state import MonitorState, TargetState
from tests.test_auth_bridge_browser import (
    Server,
    chromium,  # noqa: F401 - a fixture
    in_app,
    on_login,
    sign_in,
    wait_for,
)
from tools.ui_audit import AUDIT_JS

pytestmark = pytest.mark.skipif(os.environ.get("TR_BROWSER_TESTS") != "1",
                                reason="browser tests: set TR_BROWSER_TESTS=1")
WIDTHS = (320, 360, 390, 412, 768, 1024, 1280, 1440, 1920)
PAGES = ("Home", "Showtime Explorer", "My Monitors", "History", "Settings")
FINISHED = 35
POSTER = "https://in.bmscdn.com/events/moviecard/synthetic.jpg"
#: The films' public pictures: the one kind of thing a page may show from there.
PUBLIC = re.compile(r"https://in\.bmscdn\.com/(events|iedb)/[\w./-]+\.(jpg|jpeg|png|webp)$")


def seed(folder) -> None:
    now = now_ist()
    monitors, states, history = [], {}, []
    for i in range(FINISHED + 1):
        running = i == FINISHED
        target = TheatreTarget("ALUC", "Allu Cinemas: Kokapet, Hyderabad", fmt="Dolby Cinema 3D")
        monitor = Monitor(MovieRef("bookmyshow", f"ET009{i:05d}", f"Synthetic Film With A Long Title {i}",
                                   "HYD", "hyderabad", language="English",
                                   poster_url=POSTER),
                          [target], interval_minutes=5, id=f"syn{i:09d}", owner_uid="uid-ravi",
                          created_at=now - timedelta(days=2),
                          monitor_until=now + timedelta(hours=9) if running else now - timedelta(hours=1 + i))
        if not running:
            monitor.expire(monitor.monitor_until)
            history.append({"at": monitor.monitor_until.isoformat(), "kind": "EXPIRED", "message": "Synthetic",
                            "monitor_id": monitor.id, "movie": monitor.movie.title, "owner_uid": "uid-ravi"})
        monitors.append(monitor)
        states[monitor.id] = MonitorState(last_check_at=now, last_success_at=now, targets={
            target.key: TargetState(availability=Availability.SHOW_NOT_AVAILABLE)})
    for name, data in (("monitors", [m.to_dict() for m in monitors]), ("history", history),
                       ("state", {k: v.to_dict() for k, v in states.items()})):
        (folder / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")


@pytest.fixture(scope="module")
def seeded(tmp_path_factory):
    folder = tmp_path_factory.mktemp("seed")
    seed(folder)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("TR_SEED_DIR", str(folder))
        server = Server()
    yield server
    server.stop()


def settled(tab) -> None:
    tab.wait_for_function("""() => document.querySelector('[data-testid="stApp"]')
        ?.getAttribute('data-test-script-state') === 'notRunning'""", timeout=30000)
    tab.wait_for_timeout(400)


def go(tab, name: str) -> None:
    link = tab.locator('[data-testid="stSidebar"] label', has_text=name).first
    side = tab.locator('[data-testid="stSidebar"]')
    if side.get_attribute("aria-expanded") == "false":
        tab.locator('[data-testid="stExpandSidebarButton"]').click()
        tab.wait_for_timeout(500)
    link.click()
    settled(tab)
    if tab.viewport_size["width"] < 768 and side.get_attribute("aria-expanded") == "true":
        tab.locator('[data-testid="stSidebarCollapseButton"] button').click()
        tab.wait_for_timeout(500)


def audit(tab, where: str) -> list[str]:
    seen = tab.evaluate(AUDIT_JS)
    problems = [f"{where}: page is {seen['docW']} px wide in {seen['vw']}"] if seen["docW"] > seen["vw"] + 1 else []
    return problems + [f"{where}: one-letter column {n['text']!r}" for n in seen["narrow"]]


def test_no_page_overflows_at_any_width(chromium, seeded):  # noqa: F811
    problems: list[str] = []
    shots = os.environ.get("TR_BROWSER_SHOTS")
    context = chromium.new_context(viewport={"width": 1280, "height": 900})
    tab = context.new_page()
    tab.viewport_name = "wide"
    sign_in(tab, seeded)
    for name in PAGES:
        tab.set_viewport_size({"width": 1280, "height": 900})
        tab.wait_for_timeout(300)
        go(tab, name)
        for width in WIDTHS:
            tab.set_viewport_size({"width": width, "height": 844 if width < 768 else 900})
            tab.wait_for_timeout(500)
            problems += audit(tab, f"{name} at {width}")
            if shots:
                tab.screenshot(path=os.path.join(shots, f"{name.replace(' ', '-').lower()}-{width}.png"))
    context.close()
    assert problems == []


def test_no_page_asks_bookmyshow_for_anything_but_a_poster(chromium, seeded):  # noqa: F811
    """Live checks are off (as in the repository). The reader's browser loads
    the monitors' own poster, a public picture, and nothing else of
    BookMyShow's. Every request there is stopped here, and seen."""
    context = chromium.new_context(viewport={"width": 1280, "height": 900})
    asked = []
    context.route(re.compile(r"https?://[^/]*(bmscdn|bookmyshow)\."), lambda route: (
        asked.append((route.request.resource_type, route.request.method, route.request.url)), route.abort()))
    tab = context.new_page()
    tab.viewport_name = "posters"
    sign_in(tab, seeded)
    for name in PAGES:
        go(tab, name)
        tab.mouse.wheel(0, 20000)                            # lazy pictures too
        tab.wait_for_timeout(500)
        assert all(kind == "image" and method == "GET" and PUBLIC.match(url) for kind, method, url in asked), name
    go(tab, "My Monitors")
    assert tab.locator(f'.tr-thumb img[src="{POSTER}"]').count() >= 1
    go(tab, "Home")
    tab.locator('[class*="st-key-detail_"] button:visible').first.click()
    wait_for(tab, lambda t: t.get_by_role("dialog").count() == 1, 15, "the details")
    settled(tab)
    context.close()
    assert ("image", "GET", POSTER) in asked and all(kind == "image" and method == "GET" and PUBLIC.match(url) for kind, method, url in asked)


@pytest.mark.parametrize("width", [390, 1280])
def test_closing_the_details_stays_signed_in_however_it_is_closed(chromium, seeded, width):  # noqa: F811
    """A person reported the login page after closing "View details". Each way
    out of the dialog, over and over, on a server without cookies (as
    deployed), leaves them in the app with no new sign-in."""
    context = chromium.new_context(viewport={"width": width, "height": 900})
    tab = context.new_page()
    tab.viewport_name = str(width)
    sign_in(tab, seeded)
    settled(tab)
    mark = seeded.mark()
    for how in ("button", "escape", "cross") * 2:
        tab.locator('[class*="st-key-detail_"] button:visible').first.click()
        wait_for(tab, lambda t: t.get_by_role("dialog").count() == 1, 15, "the details")
        settled(tab)
        if how == "button":
            tab.get_by_role("dialog").get_by_role("button", name="Close", exact=True).last.click()
        elif how == "escape":
            tab.keyboard.press("Escape")
        else:
            tab.get_by_role("dialog").get_by_role("button", name="Close", exact=True).first.click()
        wait_for(tab, lambda t: t.get_by_role("dialog").count() == 0, 15, f"the details closing by {how}")
        settled(tab)
        assert in_app(tab) and not on_login(tab), how
    log = seeded.since(mark)
    assert "renders=login" not in log and "waiting for the browser bridge" not in log
    context.close()


def test_finished_monitors_come_ten_at_a_time(chromium, seeded):  # noqa: F811
    context = chromium.new_context(viewport={"width": 1280, "height": 900})
    tab = context.new_page()
    tab.viewport_name = "desktop"
    sign_in(tab, seeded)
    go(tab, "My Monitors")
    tab.locator(".st-key-monitors_tab_completed button").click()
    settled(tab)
    titles = tab.locator("text=/^Synthetic Film With A Long Title \\d+$/")
    first = titles.count()
    tab.locator(".st-key-m_more_finished button").click()
    settled(tab)
    assert 0 < first < FINISHED
    wait_for(tab, lambda t: titles.count() == first + 10, 15, "ten more")
    context.close()


@pytest.mark.parametrize("width", [390, 1280])
def test_another_interval_is_chosen_then_confirmed(chromium, seeded, width):  # noqa: F811
    shots = os.environ.get("TR_BROWSER_SHOTS")
    context = chromium.new_context(viewport={"width": 1280, "height": 900}, device_scale_factor=2 if shots else 1)
    tab = context.new_page()
    tab.viewport_name = "wide"
    sign_in(tab, seeded)
    go(tab, "My Monitors")
    tab.set_viewport_size({"width": width, "height": 900})
    tab.wait_for_timeout(500)
    running = f"syn{FINISHED:09d}"
    tab.locator(f'[class*="st-key-m_more_{running}"] button').first.click()
    tab.locator(f".st-key-m_int_{running} button").click()
    settled(tab)
    confirm = tab.locator(f".st-key-m_intok_{running} button")
    assert confirm.is_disabled()
    tab.locator(f".st-key-m_intsel_{running} label", has_text="30 min").click()
    wait_for(tab, lambda t: confirm.is_enabled(), 20, "the choice")
    settled(tab)
    assert "every 30 minutes" in confirm.inner_text().lower()
    problems = audit(tab, f"interval at {width}")
    if shots:
        tab.locator(f".st-key-trcard_int_{running}").screenshot(path=os.path.join(shots, f"interval-{width}.png"))
        tab.locator(f".st-key-tractions_{running}").screenshot(path=os.path.join(shots, f"actions-{width}.png"))
    tab.locator(f".st-key-m_intno_{running} button").click()
    settled(tab)
    assert tab.locator(f".st-key-trcard_int_{running}").count() == 0 and problems == []
    context.close()
