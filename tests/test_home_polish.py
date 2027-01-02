"""The polish pass over the original Home and the Monitor Details dialog.

The film reel and strip behind the interface, the premium-format motif in
the dark, the crafts' subtitle cards, the green scan over an active
monitor, the wizard's icons, the dialog's living states and the wait for
a genuinely slow operation — all of it layered over the same components,
none of it changing what they say.
"""

from __future__ import annotations

import inspect
import re
from pathlib import Path

import pytest

from monitor.models import Availability
from monitor.state import MonitorState
from ui import crafts, detail, home

pytestmark = pytest.mark.usefixtures("signed_in")


# ──────────────────────────────────────────────────────────────────────────
# The reel, the strip, the formats — behind everything
# ──────────────────────────────────────────────────────────────────────────
def test_the_reel_is_geometry_far_behind_the_page():
    reel = home.reel_svg("big")
    assert reel.startswith('<svg class="tr-reel big"') and 'aria-hidden="true"' in reel
    assert reel.count("<circle") == 6 + 3                                    # six perforations, rim, ring, hub
    assert "<image" not in reel and "href" not in reel and "<text" not in reel   # drawn, not loaded, and it says nothing
    css = home.CSS
    assert ".tr-home-ambience { position:absolute;" in css and "z-index:0; pointer-events:none; overflow:hidden;" in css
    rule = re.search(r"\.tr-home-ambience \.tr-reel \{([^}]*)\}", css).group(1)
    assert float(re.search(r"opacity:([.\d]+)", rule).group(1)) <= 0.08 and "tr-home-reel 120s linear infinite" in rule
    reduced = css[css.index("@media (prefers-reduced-motion: reduce)"):]
    assert ".tr-home-ambience .tr-reel { animation:none; }" in css and "animation:none" in reduced


# ──────────────────────────────────────────────────────────────────────────
# The crafts' subtitle cards — Home only
# ──────────────────────────────────────────────────────────────────────────
def test_every_craft_has_a_short_line_with_an_attribution_and_login_keeps_its_names():
    from collections import Counter

    assert set(home.LINES) == set(crafts.BY_KEY)
    for key, (quote, by, house) in home.LINES.items():
        assert 3 <= len(quote) <= 60 and by and house, key                          # a fragment, never a passage
    houses = Counter(house for _, _, house in home.LINES.values())
    assert set(houses) == {"Marvel", "Tollywood", "DC", "Hollywood"}                 # four houses
    assert houses.most_common(1)[0][0] == "Marvel" and houses["Marvel"] >= 8          # Marvel leads
    assert houses["Tollywood"] == 6 and houses["DC"] == 2
    assert home.LINES["acting"][:2] == ("Okka sari commit aithe... naa maata nene vinanu!", "Mahesh Babu · Pokiri")
    assert home.LINES["makeup"][0] == "I am Iron Man." and home.LINES["stunts"][0] == "With great power comes great responsibility."
    assert home.LINES["direction"] == ("Thokkukuntu povaale!", "Jr NTR · RRR", "Tollywood")
    telugu = [q for q, _, h in home.LINES.values() if h == "Tollywood"]
    assert all(q.isascii() for q in telugu)                                          # transliterated, not Telugu script
    batman = [(q, by) for q, by, h in home.LINES.values() if h == "DC"]
    assert all("Batman" in by or "Dark Knight" in by for _, by in batman)            # both clearly Batman
    assert home.STRIP[:6] == home.TELUGU_SIX                                          # the Telugu lines come first
    mark = home._mark(crafts.BY_KEY["acting"], 50)
    assert ('<span class="tr-sub" aria-hidden="true"><span class="q">“Okka sari commit aithe... naa maata nene vinanu!”</span>'
            '<span class="by">— Mahesh Babu · Pokiri</span></span>') in mark
    assert 'tabindex="0"' in mark
    assert 'aria-label="Acting — “Okka sari commit aithe... naa maata nene vinanu!” — Mahesh Babu · Pokiri"' in mark
    # the Login constellation is untouched: the crafts' own tips, no subtitle cards
    login = crafts.constellation()
    assert "tr-sub" not in login and 'data-tip="Acting — The people you believe in for two hours."' in login
    assert "Okka sari commit" not in login and "Thokkukuntu" not in login
    assert crafts.BY_KEY["acting"].tip == "Acting — The people you believe in for two hours."
    css = home.CSS
    assert ".tr-craft:hover .tr-sub, .tr-craft:focus-visible .tr-sub, .tr-craft:focus .tr-sub { opacity:1; visibility:visible;" in css
    assert ".tr-home-strip .tr-craft::after, .tr-home-strip .tr-craft::before { display:none; }" in css
    assert ".tr-craft .tr-sub .q { font-family:var(--tr-sans);" in css and ".tr-craft .tr-sub .by { font-family:var(--tr-mono);" in css
    assert "transition:none" in css[css.index("@media (prefers-reduced-motion: reduce)"):]


# ──────────────────────────────────────────────────────────────────────────
# The green scan over an active monitor
# ──────────────────────────────────────────────────────────────────────────


# ──────────────────────────────────────────────────────────────────────────
# Icons beside the words — words and callbacks untouched
# ──────────────────────────────────────────────────────────────────────────


# ──────────────────────────────────────────────────────────────────────────
# The dialog, alive
# ──────────────────────────────────────────────────────────────────────────
def _live_state(at):
    state = MonitorState(last_check_at=at, last_success_at=at, check_count=14, success_count=13)
    live = state.target("ALLU::Dolby Cinema")
    live.availability = Availability.AVAILABLE
    live.since = at
    live.booking_url = "https://in.bookmyshow.com/movies/hyderabad/x/buytickets/ET00478890/20260925"
    live.time_labels = ["07:30 PM"]
    state.target("AMB::Any format").availability = Availability.NOT_BOOKABLE
    return state


def test_the_dialog_keeps_every_fact(make_monitor, at):
    monitor = make_monitor(interval=15)
    watching = MonitorState(last_check_at=at, last_success_at=at, check_count=14, success_count=13)
    body = detail.markup(monitor, watching, at=at)
    for fact in ("Title", "Language", "Show dates", "Status", "Check interval", "Checks completed",
                 "Last successful check", "Next check", "Monitoring until", "Allu Cinemas", "AMB Cinemas", "Every 15 min", "13 of 14"):
        assert fact in body, fact
    assert 'data-phase="not_released" data-running="1"' in body
    assert "tr-reel" not in body and "SCAN" not in body                       # facts, and nothing that plays at being a radar room
    assert body.count('class="tr-radar watch"') == 2                          # both targets still being watched
    assert body.count("Book on BookMyShow") == 0

    live = detail.markup(monitor, _live_state(at), at=at)
    assert 'data-phase="available"' in live and ">Tickets available</span>" in live
    assert live.count('class="tr-radar watch"') == 1                          # the live one is found, not watched
    assert live.count("Book on BookMyShow") == 1                              # the link exactly as before

    stopped = make_monitor()
    stopped.stop(at)
    ended = detail.markup(stopped, watching, at=at)
    assert 'data-running="0"' in ended and ">Stopped</span>" in ended and "tr-radar watch" not in ended


def test_the_close_control_belongs_to_the_room_and_stays_reachable():
    css = detail.CSS
    close = css[css.index('[class*="st-key-close_detail"] .stButton button {'):].split("}")[0]
    assert "border-radius:999px" in close and "font-family:var(--tr-sans)" in close and "text-transform:none" in close
    assert "linear-gradient(168deg,#17131A,#0F0D12)" in close and "rgba(255,51,85,.06)" in close       # the room's charcoal and a trace of red
    assert "min-width:150px" in close and "min-height:42px" in close and "width:auto !important" in close   # compact, not huge
    assert '[class*="st-key-close_detail"] .stButton { display:flex; justify-content:flex-end; }' in css
    assert '[class*="st-key-close_detail"] .stButton button:focus-visible { outline:2px solid var(--tr-accent);' in css
    assert '[class*="st-key-close_detail"] .stButton button:hover {' in css
    phone = css[css.index("@media (max-width: 768px)"):]
    assert '[class*="st-key-close_detail"] .stButton button { width:100% !important; min-height:46px; }' in phone
    assert 'st.button("Close", key="close_detail", use_container_width=True)' in inspect.getsource(detail.dialog)   # the control itself unchanged


def test_the_dialog_is_still_for_somebody_who_asked_for_it():
    reduced = detail.CSS[detail.CSS.index("@media (prefers-reduced-motion: reduce)"):]
    assert ".tr-det .tr-radar * { animation:none !important; }" in reduced
    assert '<div class="tr-eyebrow">' in detail._eyebrow("movie", "Movie") and "<svg" in detail._eyebrow("movie", "Movie")


# ──────────────────────────────────────────────────────────────────────────
# The wait, only where the wait is real
# ──────────────────────────────────────────────────────────────────────────
def test_the_veil_appears_only_around_the_two_slow_operations():
    import app

    src = Path("app.py").read_text(encoding="utf-8")
    assert src.count("home.busy(") == 2
    assert "home.busy(" in inspect.getsource(app.start_monitor) and "home.busy(" in inspect.getsource(app.retry_check)
    assert "home.busy(" not in inspect.getsource(app.page_home) and "home.busy(" not in inspect.getsource(app.live_monitor_panel)
    veil = home.CSS[home.CSS.index(".tr-home-veil {"):].split("}")[0]
    assert "position:fixed" in veil and "pointer-events:none" in veil and "backdrop-filter: blur(10px)" in veil
    assert "animation: tr-home-fadein .35s .6s" in veil                     # held invisible for 600 ms: a quick answer never shows it
    assert "time.sleep" not in src and "sleep(" not in Path("ui/home.py").read_text(encoding="utf-8")
    markup = home.busy("Saving your monitor")
    assert markup is None                                                    # it draws; the rerun at the end of the operation removes it


def test_the_polish_adds_no_reads_no_fragments_no_widgets():
    import app

    code = Path("ui/home.py").read_text(encoding="utf-8").split('"""', 2)[2]
    assert "load_" not in code and "state_store" not in code and "import streamlit" not in code and "st.button(" not in code
    dcode = Path("ui/detail.py").read_text(encoding="utf-8").split('"""', 2)[2]
    assert "load_" not in dcode and "state_store" not in dcode
    assert Path("app.py").read_text(encoding="utf-8").count("@st.fragment") == 1
    assert "load_" not in inspect.getsource(app.page_home)
