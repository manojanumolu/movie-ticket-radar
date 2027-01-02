"""The pages with the Apps Script engine on, in a real browser: what production
looks like. Made-up readings (``TR_SEED_DIR``), the repository's own older
catalogue, no request to anybody. Off by default, like the rest:

    TR_BROWSER_TESTS=1 python -m pytest tests/test_engine_browser.py

``TR_BROWSER_SHOTS=folder`` keeps a picture of each page."""

from __future__ import annotations

import json
import os
import re
from datetime import timedelta

import pytest

from config.timezone import to_iso
from monitor.models import Availability, Monitor, MovieRef, TheatreTarget, now_ist
from monitor.state import MonitorState, TargetState
from tests.test_auth_bridge_browser import ADA, Server, chromium, sign_in  # noqa: F401 - a fixture
from tests.test_layout_browser import audit, go, settled

pytestmark = pytest.mark.skipif(os.environ.get("TR_BROWSER_TESTS") != "1", reason="browser tests: set TR_BROWSER_TESTS=1")
WIDTHS = (320, 390, 768, 1024, 1280, 1920)


def film(title, language, code, formats, screens, times, cats):
    return {"title": title, "name": f"{title} ({language})", "code": code, "language": "", "formats": formats, "screens": screens, "times": times,
            "categories": [{"area": a, "name": n, "price": p, "screen": screens[0]} for a, n, p in cats],
            "shows": [{"time": t, "screen": screens[0], "dimension": formats[0], "labels": list(formats[1:])} for t in times]}


def seed(folder) -> None:
    now = now_ist()
    days = [(now + timedelta(days=i)).strftime("%Y%m%d") for i in range(5)]
    golds = [("0000000002", "3D PLATINUM", 450), ("0000000003", "3D GOLD", 395), ("0000000004", "3D DIRECTOR CHOICE", 450), ("0000000005", "3D GOLD.", 395)]
    gold = [("0000000001", "GOLD", 295)]
    allu = [film("Avengers: Doomsday", "English", "ET00439706", ["DOLBY CINEMA 3D"], ["SCREEN 1"], ["0930", "1920"], golds),
            film("A New Film With Quite A Long Title Indeed", "Telugu", "ET00900001", ["Dolby Cinema 2D"], ["SCREEN 1"], ["1400", "2100"], golds[:2]),
            film("King", "Hindi", "ET00455480", ["2D"], ["SCREEN 4"], ["1700"], gold)]
    amb = [film("A New Film With Quite A Long Title Indeed", "Telugu", "ET00900001", ["2D"], ["SCREEN 1"], ["1000", "1330", "1830"], gold),
           film("Dune: Part Three", "English", "ET00491771", ["2D", "HDR BY BARCO"], ["SCREEN 1"], ["2145"], gold)]
    later = film("Opening In Some Days", "English", "ET00900002", ["2D"], ["SCREEN 3"], ["1800"], gold)
    prasads = [film("Avengers: Doomsday", "English", "ET00439706", ["3D", "PCX SCREEN"], ["SCREEN 6"], ["1015", "1900"], [("0000000001", "RECLINER", 500)])]
    stored = {f"{v}-{d}": {"kind": "day", "venue": v, "date": d, "films": films + ([later] if v == "AMBH" and i > 1 else []), "read_at": to_iso(now)}
              for v, films in (("ALUC", allu), ("AMBH", amb), ("PRHN", prasads)) for i, d in enumerate(days)}
    avengers = MovieRef("bookmyshow", "ET00439706", "Avengers: Doomsday", "HYD", "hyderabad", language="English")

    def monitor(letter, code, name, fmt, every):
        return Monitor(avengers, [TheatreTarget(code, name, "Hyderabad", fmt)], interval_minutes=every, id=letter * 12, owner_uid="uid-admin", created_at=now - timedelta(hours=2),
                       monitor_until=now + timedelta(days=2), date_codes=[days[1]], engine="v3", watch={"high_priority": True})
    monitors = [monitor("a", "ALUC", "ALLU Cinemas", "Dolby Cinema 3D", 2), monitor("b", "PRHN", "Prasads Multiplex", "PCX", 5)]
    stopped = monitor("c", "ALUC", "ALLU Cinemas", "Dolby Cinema 3D", 2)
    stopped.stop()

    def state(m, availability, mail=None):
        return MonitorState(last_check_at=now, last_success_at=now, check_count=41, success_count=41, targets={m.targets[0].key: TargetState(
            availability=availability, since=now, seen_at=now, time_labels=["09:30 AM", "07:20 PM"], date_code=days[1], date_codes=[days[1]], booking_url="https://in.bookmyshow.com/x")},
            engine={"groups": [f"{m.targets[0].venue_code}-X-{days[1]}"], "effective_minutes": m.interval_minutes, "wanted_minutes": m.interval_minutes, "chosen_minutes": m.interval_minutes, "reason": "daily runtime budget", **({"mail": mail} if mail else {})}).to_dict()
    mail = {"status": "accepted", "at": to_iso(now)}
    group = lambda v, want, real: {"venue": v, "date": days[1], "last_try": to_iso(now), "last_ok": to_iso(now), "state": "ok", "wanted_minutes": want, "effective_minutes": real, "chosen_minutes": want, "monitors": 1, "next_at": to_iso(now + timedelta(minutes=real))}      # noqa: E731
    status = {"version": "3.2.0", "heartbeat_at": to_iso(now + timedelta(minutes=4)), "mode": "ok", "healthy": True, "active_monitors": 2, "last_ok_check_at": to_iso(now), "source": {"state": "ok", "allowed_until": to_iso(now)},
              "groups": {f"ALUC-X-{days[1]}": group("ALUC", 2, 2), f"PRHN-X-{days[1]}": group("PRHN", 5, 6)},
              "venues": {c: {"name": n, "state": "verified", "verified_at": to_iso(now)} for c, n in (("ALUC", "ALLU Cinemas"), ("AMBH", "AMB Cinemas"), ("PRHN", "Prasads Multiplex"))},
              "quota": {"fetches": 2230, "fetch_target": 16000, "runtime_s": 1110, "runtime_target_s": 4320, "mail_left": 97, "mail_reserve": 10, "mail_limit": 100, "step": 1, "reason": "runtime", "slowed": "chosen", "floor": [6, 3], "forecast_runtime_s": 4210, "forecast_fetches": 5100, "runtime_limit_s": 5400, "checks": 420},
              "pace": {"rest_s": 0.4, "idle_s": 1.6, "ask_s": 3.1, "per_date_s": 0.3, "extra_s": 0.2, "startup_s": 0.4, "runs": {"rest": 310, "idle": 90, "ask": 210}, "recent_s": [3.2, 3.0, 4.1, 3.3, 3.1]},
              "last_failure": {"at": to_iso(now - timedelta(hours=2)), "venue": "AMBH", "date": days[1], "why": "HTTP 502"},
              "catalogue": {"slot": f"{now:%Y%m%d}{now.hour // 6 * 6:02d}", "state": "complete", "read": 15, "wanted": 15, "complete_at": to_iso(now)}}
    history = [{"at": to_iso(now), "kind": "MAILED", "message": "Email accepted for delivery", "monitor_id": stopped.id, "movie": avengers.title, "owner_uid": "uid-admin"}]
    for name, data in (("engine_catalogue.local", stored), ("engine_status.local", status), ("monitors", [m.to_dict() for m in (*monitors, stopped)]), ("history", history),
                       ("state", {monitors[0].id: state(monitors[0], Availability.AVAILABLE, mail), monitors[1].id: state(monitors[1], Availability.SHOW_NOT_AVAILABLE), stopped.id: state(stopped, Availability.AVAILABLE, mail)})):
        (folder / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    folder = tmp_path_factory.mktemp("engine-seed")
    seed(folder)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("TR_SEED_DIR", str(folder))
        patch.setenv("TICKETRADAR_ENGINE_ENABLED", "1")
        running = Server()
    yield running
    running.stop()


@pytest.fixture
def tab(chromium, server):  # noqa: F811
    context = chromium.new_context(viewport={"width": 1280, "height": 900}, device_scale_factor=2 if os.environ.get("TR_BROWSER_SHOTS") else 1)
    page = context.new_page()
    page.viewport_name = "wide"
    sign_in(page, server, ADA)
    yield page
    context.close()


#: Text that does not fit its button, an icon whose name is drawn as text, and
#: an expander's icon lying over its heading.
BROKEN = r"""() => {
  const out = [], seen = e => { const r = e.getBoundingClientRect(); return r.width > 1 && r.height > 1; };
  document.querySelectorAll('[data-testid="stIconMaterial"],[data-testid="stExpanderIcon"],.material-symbols-rounded').forEach(e => {
    if (seen(e) && !/Material Symbols/.test(getComputedStyle(e).fontFamily)) out.push('icon drawn as text: ' + e.textContent); });
  document.querySelectorAll('[data-testid="stMain"] .stButton button p').forEach(p => {
    if (seen(p) && p.scrollWidth > p.clientWidth + 1 && getComputedStyle(p).overflow !== 'visible') out.push('cut off: ' + p.textContent); });
  document.querySelectorAll('[data-testid="stExpander"] summary').forEach(s => {
    const i = s.querySelector('[data-testid="stExpanderIcon"]'), t = s.querySelector('p');
    if (i && t && seen(t) && i.getBoundingClientRect().right > t.getBoundingClientRect().left + 1) out.push('icon over heading: ' + t.textContent); });
  return out;
}"""


def check(tab, where: str) -> list[str]:
    problems = []
    folder = os.environ.get("TR_BROWSER_SHOTS")
    for width in WIDTHS:
        tab.set_viewport_size({"width": width, "height": 844 if width < 768 else 1000})
        tab.wait_for_timeout(450)
        problems += audit(tab, f"{where} at {width}") + [f"{where} at {width}: {b}" for b in tab.evaluate(BROKEN)]
        if folder and width in (390, 1280):
            height = tab.evaluate("() => Math.max(...[...document.querySelectorAll('[data-testid=\"stMainBlockContainer\"]')].map(e => e.scrollHeight), 900)")
            tab.set_viewport_size({"width": width, "height": min(int(height) + 40, 4200)})
            tab.wait_for_timeout(500)
            tab.screenshot(path=os.path.join(folder, f"{where.replace(' ', '-').lower()}-{width}.png"))
    tab.set_viewport_size({"width": 1280, "height": 900})
    tab.wait_for_timeout(300)
    return problems


@pytest.mark.parametrize("name", ["Home", "Showtime Explorer", "My Monitors", "History", "Settings"])
def test_no_page_is_broken_at_any_width(tab, name):
    go(tab, name)
    assert check(tab, name) == []


def test_the_explorers_results_and_the_open_diagnostics(tab):
    go(tab, "Showtime Explorer")
    tab.locator('[class*="st-key-sxdate_"] button').nth(1).click()
    settled(tab)
    tab.locator('[data-testid="stSelectbox"] input').first.click()
    tab.keyboard.type("Avengers")
    tab.wait_for_timeout(500)
    tab.keyboard.press("Enter")
    settled(tab)
    assert tab.get_by_text("large format").count() and tab.get_by_text("Supported cinemas, read").count()
    problems = check(tab, "Explorer results")
    go(tab, "Settings")
    tab.get_by_text("Engine diagnostics").first.click()
    settled(tab)
    assert tab.get_by_text("Forecast of the fullest 24 hours, estimated").count()
    assert problems + check(tab, "Diagnostics") == []


def test_from_a_new_film_to_the_formats(tab):
    """The steps a person takes, by clicking."""
    go(tab, "Home")
    tab.locator('[class*="st-key-pick_loc_hyderabad"] button, [class*="st-key-loc_hyderabad"] button').first.click()
    settled(tab)
    tab.get_by_text("Supported cinemas updated at").first.wait_for(timeout=15000)
    assert tab.get_by_text("Supported cinemas updated at").count() and not tab.get_by_text("Listings from 25 Dec").count()
    problems = check(tab, "Select movie")
    tab.locator('[class*="st-key-shelf_new"] button').click()
    settled(tab)
    tab.locator('[class*="st-key-new_bookmyshow-ET00900001"] button').first.click()
    settled(tab)
    assert tab.get_by_text("Where do you want to watch?").count()
    problems += check(tab, "Theatres")
    tab.locator('[class*="st-key-feat_ALUC"] button').first.click()
    settled(tab)
    tab.locator('[class*="st-key-th_continue"] button').first.click()
    settled(tab)
    problems += check(tab, "Formats")
    assert problems == [] and re.search("Dolby Cinema", tab.content())
