"""The Explorer's atmosphere: twenty-four marks that explain cinema formats, in
one strip under the results, and a line of recent Indian cinema under the page's
head, one at a time by CSS alone.

Each mark explains one format (``content.format_directory``) in Home's card, on
hover, keyboard focus or a tap. The lines are ``content.explorer_dialogues``,
each with its film, year, speaker and language.
"""

from __future__ import annotations

import re
from html import escape

from content import explorer_dialogues, format_directory, home_dialogues
from tests.test_explorer_by_theatre import amb_page, ok, run  # noqa: F401 - fixture
from ui import crafts, home
from ui import explorer as ux


def main_markup(app) -> str:
    return re.sub(r"<style>.*?</style>", "", " ".join(m.value for m in app.main.markdown), flags=re.DOTALL)


def test_the_strip_holds_every_mark_once_and_explains_its_format():
    strip = ux.format_strip()
    assert strip.count('<span class="tr-craft" tabindex="0" role="img"') == 24 == len(crafts.BY_KEY)
    for key, craft in crafts.BY_KEY.items():
        assert home._icon(craft) in strip                                               # Home's icon, as is
        assert f'<span class="t">{escape(format_directory.BY_CRAFT[key].name)}</span>' in strip
    assert "data-tip" not in strip                                                      # one card, not two
    for state in (":hover", ":focus", ":focus-visible"):
        assert f".tr-sx-fxstrip .tr-craft{state} .tr-sub" in ux.AMBIENCE_CSS


def test_the_tribute_lines_are_recent_indian_and_credited():
    langs = {d.language for d in ux.LINES}
    assert {"Telugu", "Hindi", "Tamil", "Malayalam"} <= {lang.split(" ")[0] for lang in langs}
    for d in ux.LINES:
        assert d.year >= 2022 and d.film and d.speaker and d.source and d.status == "verified"
        assert d.material in {"film", "trailer", "teaser", "glimpse", "promo"}
    assert ux.LINES is explorer_dialogues.DIALOGUES
    assert not {d.line for d in ux.LINES} & {d.line for d in home_dialogues.DIALOGUES}   # never mixed
    markup = ux.lines_markup()
    assert markup.count('class="ln"') == len(ux.LINES) and 'aria-hidden="true"' in markup
    delays = [int(d) for d in re.findall(r"animation-delay:(\d+)s", markup)]
    assert delays == [i * ux.LINE_SECONDS for i in range(len(ux.LINES))]


def test_the_rotation_is_css_only_fixed_height_and_still_when_asked():
    css = ux.AMBIENCE_CSS
    assert "<script" not in css and "setInterval" not in css
    slot = re.search(r"\.tr-sx-lines \{([^}]*)\}", css).group(1)
    assert "height:38px" in slot and "overflow:hidden" in slot                           # no layout shift
    assert f"animation: tr-sx-line {len(ux.LINES) * ux.LINE_SECONDS}s linear infinite" in css
    keyframes = re.search(r"@keyframes tr-sx-line \{(.*)\}", css).group(1)
    props = {d.split(":")[0].strip() for d in re.findall(r"\{([^}]*)\}", keyframes) for d in d.split(";") if ":" in d}
    assert props <= {"opacity", "transform"}
    reduced = css[css.index("@media (prefers-reduced-motion: reduce)"):]
    assert ".tr-sx-lines .ln" in reduced and ".tr-sx-lines .ln:first-child { opacity:1; }" in reduced
    phone = css[css.index("@media (max-width: 768px)"):]
    assert ".tr-sx-lines { height:56px;" in phone                                        # wrapped lines, fixed


def test_an_open_card_is_never_clipped_by_the_strip_that_scrolls():
    phone = ux.AMBIENCE_CSS[ux.AMBIENCE_CSS.index("@media (max-width: 768px)"):]
    css = ux.AMBIENCE_CSS
    assert ".tr-sx-fxstrip { position:relative;" in css and ".tr-sx-fxstrip .tr-craft { position:static;" in css      # the card anchors to the box
    assert "top:auto; bottom:calc(100% + 6px);" in css                                   # opens upward, over the page
    assert ".tr-sx-fxstrip .tr-craft .tr-sub { left:0; right:0; width:auto; max-width:none;" in phone


def test_the_page_draws_its_atmosphere_and_keeps_its_controls(amb_page):
    app = ok(run())
    html = main_markup(app)
    assert html.count('class="tr-sx-fxstrip"') == 1 and html.count('<span class="tr-craft') == 24
    assert 'class="tr-sx-lines"' in html and "Devara: Part 1 · 2024 · Devara (Jr NTR) · Telugu" in html
    assert "<h1>Showtime Explorer</h1>" in html
    # nothing of the interface moved
    for key in ("sxmode_movie", "sxmode_theatre"):
        assert app.button(key=key) is not None
    assert app.selectbox(key="sx_movie") is not None
    assert {b.key for b in app.button if b.key and b.key.startswith("sxpre_")} == {
        "sxpre_morning", "sxpre_afternoon", "sxpre_evening", "sxpre_night", "sxpre_all_day"}


def test_every_line_and_card_is_escaped(monkeypatch):
    from content import Dialogue

    monkeypatch.setattr(ux, "LINES", (Dialogue('<b>"x"</b>', "<i>f</i>", 2024, "s", "Telugu", "src"),))
    markup = ux.lines_markup()
    assert "<b>" not in markup and "&lt;b&gt;" in markup and "&lt;i&gt;" in markup
    evil = format_directory.Format("<b>X</b>", format_directory.SOUND, format_directory.INTERNATIONAL, "<i>d</i>", "s")
    monkeypatch.setitem(format_directory.BY_CRAFT, "direction", evil)
    mark = ux.format_strip()
    assert "<b>X</b>" not in mark and "&lt;b&gt;X" in mark and "<i>d</i>" not in mark
