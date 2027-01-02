"""The pages with the Apps Script engine on, in a real browser: what production
looks like. Made-up readings (``TR_SEED_DIR``), the repository's own older
catalogue, no request to anybody. Off by default, like the rest:

    TR_BROWSER_TESTS=1 python -m pytest tests/test_engine_browser.py

``TR_BROWSER_SHOTS=folder`` keeps a picture of each page."""

from __future__ import annotations

import json
import os
from datetime import timedelta

import pytest

from config.timezone import to_iso
from monitor.models import Availability, Monitor, MovieRef, TheatreTarget, now_ist
from monitor.state import MonitorState, TargetState
from tests.test_auth_bridge_browser import ADA, RAVI as MEMBER, Server, chromium, sign_in, wait_for  # noqa: F401 - a fixture
from tests.test_layout_browser import audit, go, settled

pytestmark = pytest.mark.skipif(os.environ.get("TR_BROWSER_TESTS") != "1", reason="browser tests: set TR_BROWSER_TESTS=1")
#: width, height: phones, a phone on its side, tablets and desktops.
SIZES = ((320, 640), (360, 740), (390, 844), (412, 915), (430, 932), (844, 390), (768, 1024), (1024, 768), (1366, 768), (1440, 900), (1920, 1080))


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
    def event(kind, hours, message, m, movie=avengers.title, targets=()):
        return {"at": to_iso(now - timedelta(hours=hours)), "kind": kind, "message": message, "monitor_id": m.id, "movie": movie, "language": "English", "targets": list(targets), "owner_uid": "uid-admin"}
    history = [event("MAILED", 0, "Email accepted for delivery — ALLU Cinemas — Tickets are live: 3 Jan 9:30 AM · Screen 1, Dolby Cinema, 3D", monitors[0]),
               event("TICKETS_LIVE", 0, "ALLU Cinemas — Tickets are live: 3 Jan 9:30 AM", monitors[0], targets=["ALLU Cinemas — Tickets are live: 3 Jan 9:30 AM · Screen 1, Dolby Cinema, 3D"]),
               event("CREATED", 2, "Monitor created.", monitors[0], targets=["ALLU Cinemas · Dolby Cinema 3D"]),
               event("STOPPED", 26, "Monitoring stopped — you stopped this alert.", stopped, targets=["ALLU Cinemas · Dolby Cinema 3D"]),
               event("MAILED", 27, "Email accepted for delivery — Prasads Multiplex — New showtime: 3 Jan 7:00 PM · Screen 6, PCX, 3D", monitors[1]),
               event("NEW_SHOWTIME", 27, "Prasads Multiplex — New showtime: 3 Jan 7:00 PM", monitors[1], targets=["Prasads Multiplex — New showtime: 3 Jan 7:00 PM · Screen 6, PCX, 3D"])]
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


#: What lies over the page's own words and controls once it is scrolled: the
#: button that opens the sidebar, unless the phone's top bar is under it.
COVERED = r"""() => {
  const main = document.querySelector('[data-testid="stMain"]'), b = document.querySelector('button[data-testid="stExpandSidebarButton"]');
  if (!b || !b.getBoundingClientRect().width) return [];
  const head = getComputedStyle(document.querySelector('[data-testid="stHeader"]')), out = [], r = b.getBoundingClientRect();
  if (!/rgba\(.*, 0\)|transparent/.test(head.backgroundColor)) return [];
  for (let y = 0; y < main.scrollHeight - main.clientHeight; y += 37) {
    main.scrollTop = y;
    document.querySelectorAll('[data-testid="stMainBlockContainer"] :is(p,h1,h2,h3,button,input,.t,.s,.h,label)').forEach(e => {
      const q = e.getBoundingClientRect();
      if (q.width > 1 && q.height > 1 && q.left < r.right && q.right > r.left && q.top < r.bottom && q.bottom > r.top) out.push('under the menu button: ' + e.textContent.trim().slice(0, 30)); });
    if (out.length) break;
  }
  main.scrollTop = 0;
  return out;
}"""


#: A control that a finger cannot hit: under 40 px high or wide, or under the
#: phone's navigation bar when the page is scrolled to its end.
SMALL = r"""() => {
  const out = [], bar = document.querySelector('[class*="st-key-trbottom"]'), phone = bar && getComputedStyle(bar).display !== 'none';
  if (!phone) return out;
  const main = document.querySelector('[data-testid="stMain"]');
  main.scrollTop = main.scrollHeight;
  const top = bar.getBoundingClientRect().top;
  document.querySelectorAll('[data-testid="stMain"] .stButton button, [data-testid="stMain"] .tr-book, [data-testid="stPopoverButton"]').forEach(b => {
    const r = b.getBoundingClientRect();
    if (r.width < 2 || b.closest('[data-testid="stSidebar"]')) return;
    if (r.height < 38 || r.width < 38) out.push('small: ' + b.textContent.trim().slice(0, 30) + ' ' + Math.round(r.width) + 'x' + Math.round(r.height));
    if (!bar.contains(b) && r.bottom > top + 1 && r.top < innerHeight) out.push('under the bar at the end of the page: ' + b.textContent.trim().slice(0, 30)); });
  main.scrollTop = 0;
  return out;
}"""


def check(tab, where: str) -> list[str]:
    problems = []
    folder = os.environ.get("TR_BROWSER_SHOTS")
    for width, high in SIZES:
        tab.set_viewport_size({"width": width, "height": high})
        tab.wait_for_timeout(350)
        name = f"{where} at {width}x{high}"
        problems += audit(tab, name) + [f"{name}: {b}" for b in tab.evaluate(BROKEN) + tab.evaluate(SMALL) + tab.evaluate(COVERED)]
        bar = tab.locator('[class*="st-key-trbottom"]').first.is_visible()
        if bar != (width <= 768):
            problems.append(f"{name}: the phone's bar is {'there' if bar else 'missing'}")
        if folder and width in (390, 1440):
            height = tab.evaluate("() => Math.max(...[...document.querySelectorAll('[data-testid=\"stMainBlockContainer\"]')].map(e => e.scrollHeight), 800)")
            tab.set_viewport_size({"width": width, "height": min(int(height) + 10, 4200)})
            tab.wait_for_timeout(400)
            tab.screenshot(path=os.path.join(folder, f"{where.replace(' ', '-').lower()}-{width}.png"))
    tab.set_viewport_size({"width": 1280, "height": 900})
    tab.wait_for_timeout(300)
    return problems


@pytest.mark.parametrize("name", ["Home", "Showtime Explorer", "My Monitors", "History", "Settings"])
def test_no_page_is_broken_at_any_width(tab, name):
    go(tab, name)
    assert check(tab, name) == []


@pytest.mark.parametrize("part", ["overview", "performance", "catalogue", "theatres", "watchdog"])
def test_engine_control_is_whole_at_any_width(tab, part):
    go(tab, "Engine Control")
    press(tab, f"control_tab_{part}")
    assert check(tab, f"Control {part}") == []


def press(tab, key: str, n: int = 0) -> None:
    tab.locator(f'[class*="st-key-{key}"] button:visible').nth(n).click()      # on a phone Streamlit keeps a hidden twin of a button with a hint
    settled(tab)


def test_the_explorers_results(tab):
    go(tab, "Showtime Explorer")
    press(tab, "sxdate_", 1)
    tab.locator('[data-testid="stSelectbox"] input').first.click()
    tab.keyboard.type("Avengers")
    tab.wait_for_timeout(500)
    tab.keyboard.press("Enter")
    settled(tab)
    assert tab.get_by_text("large format").count() and tab.get_by_text("Supported cinemas, read").count()
    assert check(tab, "Explorer results") == []


def test_from_a_film_to_the_review(tab):
    """The steps a person takes, by clicking."""
    go(tab, "Home")
    press(tab, "hero_start")
    tab.get_by_text("Listings from 3 cinemas, updated").first.wait_for(timeout=15000)
    problems = check(tab, "Step 1")
    press(tab, "shelf_new")
    press(tab, "new_bookmyshow-ET00900001")
    assert tab.get_by_text("Where do you want to watch?").count()
    press(tab, "feat_ALUC")
    press(tab, "feat_AMBH")
    problems += check(tab, "Step 2")
    press(tab, "th_continue")
    press(tab, "datemode_single")
    problems += check(tab, "Step 3")
    press(tab, "dates_continue")
    for code in ("ALUC", "AMBH"):
        tab.locator(f'[class*="st-key-fmt_{code}"] label').first.click()
        settled(tab)
    problems += check(tab, "Step 4")
    press(tab, "fmt_continue")
    assert tab.get_by_text("Your monitor", exact=True).count() and tab.get_by_text("ALLU Cinemas: Any format").count()
    problems += check(tab, "Step 5")
    press(tab, "wizard_leave")
    assert tab.get_by_text("Never miss your favourite show.").count()
    assert problems == []


def test_the_phones_bar_goes_everywhere_and_the_sidebar_stays_the_administrators_way(tab):
    tab.set_viewport_size({"width": 390, "height": 844})
    tab.wait_for_timeout(500)
    for key, heading in (("explore", "Showtime Explorer"), ("monitors", "My Monitors"), ("history", "History"), ("settings", "Settings"), ("home", "Good ")):
        press(tab, f"nav_{key}")
        wait_for(tab, lambda t, h=heading: t.locator(".tr-page-head h1, .tr-hello h1").first.inner_text().startswith(h), 15, heading)
        assert tab.evaluate("() => document.querySelector('[data-testid=\"stMain\"]').scrollTop") < 5
    press(tab, "nav_settings")
    press(tab, "set_control")
    wait_for(tab, lambda t: t.locator(".tr-page-head h1").first.inner_text() == "Engine Control", 15, "Engine Control")


def test_the_keyboard_reaches_and_shows_every_way_on(tab):
    """Tab goes through the page, what has the focus can be seen, and Enter
    presses it; the arrow keys walk the navigation."""
    go(tab, "Home")
    tab.locator('[class*="st-key-hero_start"] button').focus()
    tab.keyboard.press("Tab")
    tab.keyboard.press("Shift+Tab")
    seen = tab.evaluate("() => { const e = document.activeElement, s = getComputedStyle(e); return [e.textContent, s.outlineStyle, parseFloat(s.outlineWidth)]; }")
    assert "Start monitoring" in seen[0] and seen[1] == "solid" and seen[2] >= 2, seen
    tab.keyboard.press("Enter")
    settled(tab)
    assert tab.get_by_text("New monitor", exact=True).count()
    press(tab, "wizard_leave")
    tab.locator('[data-testid="stSidebar"] [role="radiogroup"] input').first.focus()
    tab.keyboard.press("ArrowDown")
    wait_for(tab, lambda t: t.locator(".tr-page-head h1").count() and t.locator(".tr-page-head h1").first.inner_text() == "Showtime Explorer", 15, "the next page")


def test_nothing_moves_for_somebody_who_asked_for_less_motion(chromium, server):  # noqa: F811
    context = chromium.new_context(viewport={"width": 1280, "height": 900}, reduced_motion="reduce")
    page = context.new_page()
    page.viewport_name = "still"
    sign_in(page, server, ADA)
    settled(page)
    moving = page.evaluate("""() => document.getAnimations().filter(a => a.playState === 'running' && a.effect.getComputedTiming().duration > 50
        && a.effect.target && !a.effect.target.closest('[data-testid="stStatusWidget"]')).map(a => a.effect.target.className.toString().slice(0, 60))""")
    context.close()
    assert moving == []


def test_a_member_sees_the_same_site_without_engine_control(chromium, server):  # noqa: F811
    context = chromium.new_context(viewport={"width": 1280, "height": 900})
    page = context.new_page()
    page.viewport_name = "member"
    sign_in(page, server, MEMBER)
    settled(page)
    labels = page.locator('[data-testid="stSidebar"] [role="radiogroup"] label').all_inner_texts()
    page.goto(f"{server.url}?page=Engine+Control&control_tab=performance")
    wait_for(page, lambda t: "Never miss your favourite show." in t.inner_text("body"), 30, "Home")
    inside = page.inner_text("body")
    context.close()
    assert [t.strip() for t in labels] == ["Home", "Showtime Explorer", "My Monitors", "History", "Settings"]
    assert "Engine Control" not in inside and "Never miss your favourite show." in inside


def test_another_person_on_the_same_screen_finds_nothing_of_the_administrators(chromium, server):  # noqa: F811
    """Out of Engine Control, somebody else in, in the same tab: no page, no tab
    and no way to it is left over, by going back or by reloading either."""
    context = chromium.new_context(viewport={"width": 1280, "height": 900})
    page = context.new_page()
    page.viewport_name = "shared"
    sign_in(page, server, ADA)
    go(page, "Engine Control")
    press(page, "control_tab_watchdog")
    go(page, "Settings")
    press(page, "set_signout")
    wait_for(page, lambda t: t.locator("input[type=password]").count(), 30, "the login page")
    for box, text in (("input:not([type=password])", MEMBER[0]), ("input[type=password]", MEMBER[1])):
        page.locator(box).first.fill(text)
    page.locator("input[type=password]").first.press("Enter")
    wait_for(page, lambda t: "Never miss your favourite show." in t.inner_text("body"), 30, "Home, for the other person")
    page.wait_for_function("document.cookie.includes('tr_session=')", timeout=30000)
    for step in ("as it is", "reloaded", "back"):
        if step == "reloaded":
            page.reload()
        elif step == "back":
            page.evaluate("() => history.back()")
            page.wait_for_timeout(1500)
            if page.url == "about:blank":
                break
        wait_for(page, lambda t: t.locator('[data-testid="stSidebar"] [role="radiogroup"] label').count() == 5, 30, f"a member's five pages, {step}")
        body = page.inner_text("body")
        assert "Engine Control" not in body and "Administrator" not in body and "admin@" not in body, step
    context.close()


def test_a_monitor_on_a_phone_from_the_film_to_its_deletion(chromium, server):  # noqa: F811
    """Made, paused, resumed and deleted by touch-sized clicks, and the others stay."""
    context = chromium.new_context(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True)
    page = context.new_page()
    page.viewport_name = "phone"
    sign_in(page, server, ADA)
    settled(page)
    for key in ("hero_start", "shelf_new", "new_bookmyshow-ET00900001", "feat_ALUC", "feat_AMBH", "th_continue", "datemode_single", "dates_continue"):
        press(page, key)
    for code in ("ALUC", "AMBH"):
        page.locator(f'[class*="st-key-fmt_{code}"] label').first.click()
        settled(page)
    press(page, "fmt_continue")
    press(page, "interval_2")
    assert page.get_by_text("Every 2 minutes", exact=True).count()
    page.locator(".st-key-start button:visible").click()
    settled(page)
    press(page, "nav_monitors")
    card = lambda: page.locator('[class*="st-key-trcard_mon_"]').filter(has_text="A New Film With Quite A Long Title Indeed")  # noqa: E731
    wait_for(page, lambda t: card().count() == 1, 20, "the new monitor")
    inside = card().inner_text()
    assert "ALLU Cinemas" in inside and "AMB Cinemas" in inside
    card().locator("[class*=st-key-m_pause_] button:visible").click()
    settled(page)
    wait_for(page, lambda t: card().count() == 0, 20, "it gone from Active")
    press(page, "monitors_tab_paused")
    card().locator("[class*=st-key-m_resume_] button:visible").click()
    settled(page)
    press(page, "monitors_tab_active")
    wait_for(page, lambda t: card().count() == 1, 20, "it back under Active")
    assert page.locator('[class*="st-key-trcard_mon_"]').count() == 3
    card().locator("[class*=st-key-m_more_] button:visible").click()
    page.wait_for_timeout(500)
    page.locator("[class*=st-key-m_del_] button:visible").click()
    settled(page)
    card().locator("[class*=st-key-m_delok_] button:visible").click()
    settled(page)
    wait_for(page, lambda t: card().count() == 0, 20, "it deleted")
    assert page.locator('[class*="st-key-trcard_mon_"]').count() == 2
    context.close()


def test_posters_that_load_fail_or_are_missing_all_say_the_film(chromium, server):  # noqa: F811
    """No request leaves: the pictures are answered here, and every second one fails."""
    context = chromium.new_context(viewport={"width": 390, "height": 844})
    dot, asked = bytes.fromhex("47494638396101000100800000ff0000ffffff21f90400000000002c00000000010001000002024401003b"), []

    def picture(route):
        asked.append(route.request.url)
        route.abort() if len(asked) % 2 else route.fulfill(status=200, content_type="image/gif", body=dot)
    context.route("**/*bmscdn.com/**", picture)
    page = context.new_page()
    page.viewport_name = "posters"
    sign_in(page, server, ADA)
    press(page, "hero_start")
    press(page, "shelf_saved")
    page.wait_for_timeout(1000)
    found = page.evaluate("""() => [...document.querySelectorAll('.tr-poster')].filter(p => p.getBoundingClientRect().width).map(p => {
        const i = p.querySelector('img'), r = p.getBoundingClientRect();
        return {wide: Math.round(r.width), drawn: !i, failed: !!i && i.complete && !i.naturalWidth, over: i ? getComputedStyle(i, '::after').content : '', name: p.innerText.trim()}; })""")
    context.close()
    failed = [f for f in found if f["failed"]]
    assert asked and failed and len(failed) < len(found), (len(asked), found[:4])
    assert all(len(f["over"]) > 4 for f in failed) and all(f["name"] for f in found)
    assert len({f["wide"] for f in found}) == 1


#: What Streamlit's hosting lays over the page (measured on the live site on
#: 2 January 2027 at 360 and 412 px): right, top from the foot, width, height.
BADGE = """() => { for (const [right, width] of [[0, 66], [57, 80]]) { const d = document.createElement('div'); d.className = 'their-badge';
    d.style.cssText = `position:fixed;right:${right}px;bottom:0;width:${width}px;height:46px;z-index:2147483647;background:#f55`; document.body.append(d); } }"""


@pytest.mark.parametrize("size", [(320, 640), (360, 740), (412, 839), (768, 1024)])
def test_the_hostings_badge_covers_nothing_of_the_phones_bar(chromium, server, size):  # noqa: F811
    """With the style the page gets there (``design._badge``; that it gets it is in test_v33_site.py)."""
    context = chromium.new_context(viewport={"width": size[0], "height": size[1]})
    page = context.new_page()
    page.viewport_name = "hosted"
    sign_in(page, server, ADA)
    settled(page)
    page.add_style_tag(content=":root{--tr-badge:46px;}")
    page.evaluate(BADGE)
    for key, heading in (("history", "History"), ("settings", "Settings")):
        button = page.locator(f'[class*="st-key-nav_{key}"] button:visible')
        box = button.bounding_box()
        hit = page.evaluate("([x, y]) => document.elementFromPoint(x, y).className.toString()", [box["x"] + box["width"] / 2, box["y"] + box["height"] - 2])
        assert "their-badge" not in hit and box["y"] + box["height"] <= size[1] - 46, (key, box)
        button.click()
        wait_for(page, lambda t, h=heading: t.locator(".tr-page-head h1").count() and t.locator(".tr-page-head h1").first.inner_text() == h, 15, heading)
        page.evaluate(BADGE)
    main = page.locator('[data-testid="stMain"]')
    main.evaluate("e => e.scrollTo(0, e.scrollHeight)")
    last = page.locator('[class*="st-key-set_"] button:visible').last.bounding_box()
    assert last["y"] + last["height"] <= page.locator('[class*="st-key-trbottom"]').first.bounding_box()["y"] + 1
    context.close()
