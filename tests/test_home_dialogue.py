"""Home's cinema dialogue: what the six opening marks say, and where the
subtitle card opens so it is never cut off.

Two contracts live here.

**The lines.** The first six marks a person meets on Home — the band's
first six, left to right, which are also the phone strip's first six —
carry six Telugu lines, each naming its hero and the film, in a fixed
order. None of those six heroes appears anywhere else among the other
eighteen, which are Marvel, Hollywood and exactly two Batman lines.

**The placement.** The card is CSS: a hover and a focus reveal a child
element, with no script, no timer and no rerun. What changed is only
*which way it opens* — the band hangs above the hero at the very top of
the document, so its cards open downward, where a card opening upward was
cut off by the top of the browser window.
"""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

import pytest

from ui import crafts, home

pytestmark = pytest.mark.usefixtures("signed_in")

#: The six, exactly as they must be said, in the order they are met.
SIX: tuple[tuple[str, str, str], ...] = (
    ("direction", "Thokkukuntu povaale!", "Jr NTR · RRR"),
    ("cinematography", "vandha mandhini okesari Ramannu!", "Ram Charan · Magadheera"),
    ("screenwriting", "Please... I kindly request!", "Prabhas · Salaar"),
    ("producing", "Pushpa... Pushpa Raj... Thaggede Le!", "Allu Arjun · Pushpa: The Rise"),
    ("acting", "Okka sari commit aithe... naa maata nene vinanu!", "Mahesh Babu · Pokiri"),
    ("editing", "Naakkonchem thikka undi... kaani daaniko lekkundi!", "Pawan Kalyan · Gabbar Singh"),
)

HEROES = ("Jr NTR", "Ram Charan", "Prabhas", "Allu Arjun", "Mahesh Babu", "Pawan Kalyan")
FILMS = ("RRR", "Magadheera", "Salaar", "Pushpa", "Pokiri", "Gabbar Singh")


def _marks(markup: str) -> list[str]:
    """Each mark's line, in the order the markup draws it."""
    return re.findall(r'<span class="tr-craft[^"]*"[^>]*aria-label="([^"]+)"', markup)


def _rule(css: str, selector: str) -> str:
    """The declarations of the first rule whose selector list holds ``selector``."""
    for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", css):
        if selector in m.group(1):
            return m.group(2)
    raise AssertionError(f"no rule for {selector!r}")


# ──────────────────────────────────────────────────────────────────────────
# The six, in order
# ──────────────────────────────────────────────────────────────────────────
def test_the_first_six_marks_drawn_on_home_are_the_six_heroes_in_order():
    """Not the dictionary's order — the order the page actually renders."""
    assert home.STRIP[:6] == tuple(key for key, _q, _by in SIX)
    drawn = _marks(home.crafts_strip())
    assert len(drawn) == 24 == len(home.STRIP)
    for got, (key, quote, by) in zip(drawn, SIX):
        craft = crafts.BY_KEY[key]
        assert got == f"{craft.label} — “{quote}” — {by}", got


def test_the_six_strings_are_carried_through_exactly_as_written():
    for key, quote, by in SIX:
        assert home.LINES[key] == (quote, by, "Tollywood"), key
    body = home.crafts_strip()
    for _key, quote, by in SIX:
        assert f'<span class="q">“{quote}”</span><span class="by">— {by}</span>' in body, quote
    # transliterated, never Telugu script, and each names a hero and a film
    for _key, quote, by in SIX:
        assert quote.isascii(), quote
        hero, _, film = by.partition(" · ")
        assert hero in HEROES and film, by


# ──────────────────────────────────────────────────────────────────────────
# …and nowhere else
# ──────────────────────────────────────────────────────────────────────────
def test_none_of_the_six_heroes_speaks_again_lower_down():
    rest = {k: v for k, v in home.LINES.items() if k not in home.TELUGU_SIX}
    assert len(rest) == 18
    for key, (quote, by, house) in rest.items():
        assert house != "Tollywood", key
        for hero in HEROES:
            assert hero not in by, (key, by)
        for film in FILMS:
            assert film not in by and film not in quote, (key, by)


def test_the_houses_keep_their_balance_with_marvel_in_front():
    houses = Counter(house for _q, _by, house in home.LINES.values())
    assert sum(houses.values()) == 24 and len(home.LINES) == 24
    assert houses["Tollywood"] == 6
    assert houses["DC"] == 2
    assert houses["Marvel"] == 9 and houses.most_common(1)[0][0] == "Marvel"
    assert houses["Marvel"] > max(v for k, v in houses.items() if k != "Marvel")
    assert set(houses) == {"Marvel", "Tollywood", "DC", "Hollywood"}


def test_the_two_batman_lines_survived_the_swap():
    dc = [(q, by) for q, by, house in home.LINES.values() if house == "DC"]
    assert len(dc) == 2
    assert ("Why so serious?", "The Joker · The Dark Knight") in dc
    assert ("I'm Batman.", "Batman") in dc
    for quote, by in dc:
        assert len(quote) <= 30                                   # short and recognisable
        assert "Batman" in by or "Dark Knight" in by


# ──────────────────────────────────────────────────────────────────────────
# Placement: the card cannot be cut off
# ──────────────────────────────────────────────────────────────────────────


def test_a_mark_near_either_end_anchors_its_card_to_its_own_edge():
    assert [home._side(x) for x in (0, 21, 22, 50, 78, 79, 100)] == ["tip-r", "tip-r", "", "", "", "tip-l", "tip-l"]
    strip = home.crafts_strip()
    assert strip.count("tr-craft tip-r") == strip.count("tr-craft tip-l") == 6


def test_a_card_can_never_be_wider_than_the_window():
    """No horizontal page scroll at any width: the card is as wide as its
    longest line and no wider than the viewport, so a long quote wraps."""
    sub = _rule(home.CSS, ".tr-craft .tr-sub")
    assert "width:max-content" in sub                              # short lines stay on one line, as before
    assert "max-width:min(380px, calc(100vw - 32px))" in sub       # …and nothing reaches past the page
    assert "white-space:normal" in sub and "white-space:nowrap" not in sub
    assert "position:absolute" in sub and "pointer-events:none" in sub


def test_the_phone_card_drops_below_the_strip_and_stays_in_the_window():
    phone = home.CSS[home.CSS.index("@media (max-width: 768px)"):]
    strip = _rule(phone, ".tr-home-strip .tr-craft .tr-sub")
    assert "bottom:auto" in strip and "top:calc(100% + 8px)" in strip   # …and never off the top
    assert "max-width:min(300px, calc(100vw - 28px))" in _rule(phone, ".tr-craft .tr-sub")
    assert ".tr-home-strip { flex-wrap:nowrap;" in phone and "overflow-x:auto" in _rule(phone, ".tr-home-strip")      # one row that scrolls
    assert len(re.findall(r'<span class="tr-craft', home.crafts_strip())) == 24


# ──────────────────────────────────────────────────────────────────────────
# It stays free: CSS only, no script, no rerun, nothing new to wait for
# ──────────────────────────────────────────────────────────────────────────
def test_the_card_is_revealed_by_hover_and_focus_alone():
    css = home.CSS
    assert ".tr-craft:hover .tr-sub, .tr-craft:focus-visible .tr-sub, .tr-craft:focus .tr-sub { opacity:1;" in css
    mark = home._mark(crafts.BY_KEY["acting"], 50)
    assert 'tabindex="0"' in mark and 'role="img"' in mark         # reachable by keyboard
    assert "onmouseover" not in mark and "onclick" not in mark and "<script" not in mark
    src = Path("ui/home.py").read_text(encoding="utf-8")
    for forbidden in ("<script", "setTimeout", "setInterval", "requestAnimationFrame",
                      "time.sleep", "sleep(", "st.rerun", "import streamlit", "requests", "urlopen"):
        assert forbidden not in src.split('"""', 2)[2], forbidden


def test_the_line_is_carried_once_not_three_times():
    """Home turns the constellation's ``data-tip`` pseudo-element off, so a
    ``data-tip`` copy of the sentence would be markup nobody ever reads."""
    css = home.CSS
    assert ".tr-home-strip .tr-craft::after, .tr-home-strip .tr-craft::before { display:none; }" in css
    assert "data-tip" not in home.crafts_strip()
    # the icon's shared attributes moved to the stylesheet too
    assert ".tr-craft .tr-ic { width:17px; height:17px; fill:none; stroke:currentColor; stroke-width:1.7;" in css
    icon = home._icon(crafts.BY_KEY["acting"])
    assert icon.startswith('<svg class="tr-ic" viewBox="0 0 24 24" aria-hidden="true">')
    for attr in ("stroke-width=", "stroke-linecap=", "fill=", "width=", "height="):
        assert attr not in icon, attr
    assert crafts.BY_KEY["acting"].paths in icon                   # the drawing itself is untouched
    # Login still writes them out: it has no stylesheet of Home's
    assert 'stroke-width="1.7"' in crafts.icon(crafts.BY_KEY["acting"])
