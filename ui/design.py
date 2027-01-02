"""The pieces the pages share: tabs, page heads, notices, empty states, the
phone's navigation bar and the cards built on ``ui.theme``'s tokens.

``ui.theme`` owns the tokens, Streamlit's own widgets and the sidebar; a page
keeps only what is its own. Nothing here reads anything.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

import streamlit as st

from ui import components as C
from ui.theme import sheet

CSS = """<style>
/* Streamlit's "link to this heading" on headings that are not places to link to */
.stApp [data-testid="stMarkdownContainer"] [data-testid="stHeaderActionElements"] { display:none; }
/* ── page head ────────────────────────────────────────────────────── */
.tr-page-head { margin:2px 0 6px; min-width:0; }
.tr-mcard .where { font-size:13px; }
.tr-page-head h1 { font-size:30px; font-weight:800; letter-spacing:-.035em; line-height:1.15; margin:0; padding:0; overflow-wrap:anywhere; }
.tr-page-head p { font-size:15px; color:var(--tr-text-2); margin:6px 0 0 !important; line-height:1.5; max-width:68ch; }
/* ── tabs: a row of equal buttons, one chosen; on a phone it scrolls ── */
[class*="st-key-trtabs_"] { gap:6px !important; flex-wrap:nowrap !important; overflow-x:auto; scrollbar-width:none; padding:4px; margin:0 -4px; }
[class*="st-key-trtabs_"]::-webkit-scrollbar { display:none; }
[class*="st-key-trtabs_"] > * { flex:none !important; width:auto !important; }
[class*="st-key-trtabs_"] .stButton button { width:auto; min-height:44px; padding:.35rem 1rem; border-radius:999px; background:transparent; border-color:rgba(255,255,255,.10); color:var(--tr-text-2); box-shadow:none; }
[class*="st-key-trtabs_"] .stButton button:hover { color:#fff; background:rgba(255,255,255,.07); }
[class*="st-key-trtabs_"] .stButton button[kind="primary"] { background:rgba(255,51,85,.16); border-color:rgba(255,107,133,.5); color:#fff; }
[class*="st-key-trtabs_"] .stButton button p { white-space:nowrap; font-size:14px; }
[class*="st-key-trfound"] { justify-content:space-between; gap:10px !important; flex-wrap:nowrap !important; } [class*="st-key-trfound"] > *:first-child { flex:1 1 0 !important; min-width:0 !important; } [class*="st-key-trfound"] > *:last-child { flex:none !important; width:auto !important; }
[class*="st-key-trfound"] .stButton button { min-height:40px; width:auto; padding:.3rem .8rem; } [class*="st-key-trfound"] .stButton button p { white-space:nowrap; font-size:13px; }
/* ── a notice: what it means for the person, and what to do ─────────── */
.tr-alertbar { display:flex; gap:13px; align-items:flex-start; padding:14px 16px; border-radius:var(--tr-r-m); border:1px solid rgba(232,178,92,.30); background:#1B1710; min-width:0; }
.tr-alertbar svg { flex:none; margin-top:1px; color:var(--tr-warning); }
.tr-alertbar .t { font-size:14.5px; font-weight:800; color:#F6E7CB; } .tr-alertbar .s { font-size:13.5px; color:#D3C6AE; margin-top:2px; line-height:1.5; overflow-wrap:anywhere; }
.tr-alertbar.bad { border-color:rgba(255,92,92,.34); background:#1C1113; } .tr-alertbar.bad svg { color:var(--tr-danger); }
.tr-alertbar.bad .t { color:#FFD9D9; } .tr-alertbar.bad .s { color:#D9BEC1; }
.tr-alertbar.info, .tr-alertbar.ok { border-color:rgba(255,255,255,.10); background:var(--tr-surface); } .tr-alertbar.info svg { color:var(--tr-text-3); } .tr-alertbar.ok svg { color:var(--tr-success); }
.tr-alertbar.info .t, .tr-alertbar.ok .t { color:var(--tr-text); } .tr-alertbar.info .s, .tr-alertbar.ok .s { color:var(--tr-text-2); }
/* ── nothing here yet ─────────────────────────────────────────────── */
.tr-nothing { display:flex; flex-direction:column; align-items:center; text-align:center; gap:6px; padding:34px 20px 30px; border-radius:var(--tr-r-l); border:1px solid var(--tr-border); background:var(--tr-surface); }
.tr-nothing .ic { width:54px; height:54px; border-radius:50%; display:flex; align-items:center; justify-content:center; color:var(--tr-accent-soft); background:rgba(255,51,85,.10); margin-bottom:6px; }
.tr-nothing .t { font-size:18px; font-weight:800; letter-spacing:-.02em; } .tr-nothing .s { font-size:14px; color:var(--tr-text-2); max-width:44ch; line-height:1.5; }
/* ── a monitor, small: Home ───────────────────────────────────────── */
[class*="st-key-trmini_"] { background:var(--tr-surface); border:1px solid var(--tr-border); border-radius:var(--tr-r-l); padding:14px !important; gap:12px !important; }
[class*="st-key-trmini_"] .tr-monitor { border:0; background:none; box-shadow:none; padding:0; border-radius:0; }
.tr-pace { margin-top:10px; font-size:13px; color:#D9C39A; line-height:1.45; }
.tr-monitor .tr-metrics { grid-template-columns:repeat(3, minmax(0,1fr)); gap:10px 12px; margin-top:12px; padding-top:12px; }
[class*="st-key-trrow_"] { gap:8px !important; flex-wrap:nowrap !important; } [class*="st-key-trrow_"] > * { flex:1 1 0 !important; min-width:0 !important; width:auto !important; }
[class*="st-key-trrow_"] .stButton button { padding:.4rem .5rem; } [class*="st-key-trrow_"] .stButton button p { white-space:nowrap; }
/* ── tickets that are on sale ─────────────────────────────────────── */
.tr-live .shows { margin-top:18px; display:flex; flex-direction:column; gap:10px; }
.tr-live .show { display:grid; grid-template-columns:minmax(0,1fr) auto; gap:10px 18px; align-items:center; padding:16px; border-radius:var(--tr-r-m); background:rgba(8,14,12,.55); border:1px solid rgba(62,213,152,.20); min-width:0; }
.tr-live .show .n { font-size:16px; font-weight:800; overflow-wrap:anywhere; } .tr-live .show .r { font-size:13.5px; color:var(--tr-text-2); margin-top:3px; line-height:1.5; overflow-wrap:anywhere; }
.tr-live .show .tr-book { padding:13px 20px; font-size:15px; letter-spacing:0; white-space:nowrap; }
.tr-live .rest { margin-top:14px; font-size:13.5px; color:#C6D6CE; line-height:1.5; }
@media (max-width:640px) { .tr-live .show { grid-template-columns:minmax(0,1fr); } .tr-live .show .tr-book { width:auto; } }
/* ── My Monitors ──────────────────────────────────────────────────── */
.tr-mcard .title { margin-top:0; } .tr-mcard .pills { margin-top:9px; }
.tr-mcard .grid { grid-template-columns:repeat(4, minmax(0,1fr)); }
@media (max-width:1000px) { .tr-mcard .grid { grid-template-columns:repeat(2, minmax(0,1fr)); } }
[class*="st-key-tractions_"] [class*="st-key-tracts_"] { gap:8px !important; flex-wrap:wrap !important; }
[class*="st-key-tracts_"] > * { flex:1 1 128px !important; width:auto !important; min-width:0 !important; }
.tr-rowbook { flex:none; display:inline-flex; align-items:center; min-height:40px; padding:0 15px; border-radius:var(--tr-r-s); background:#2FBF86; color:#04120C !important; font-size:14px; font-weight:800; text-decoration:none !important; white-space:nowrap; } .tr-rowbook:hover { background:#3ED598; }
/* ── History: a day, then what happened on it ─────────────────────── */
.tr-tl-day { font-size:15px; font-weight:800; margin:20px 0 8px; display:flex; align-items:baseline; gap:10px; } .tr-tl-day span { font-size:13px; font-weight:600; color:var(--tr-text-3); }
.tr-tl { position:relative; display:flex; flex-direction:column; gap:8px; }
.tr-tl .ev { display:grid; grid-template-columns:36px 44px minmax(0,1fr) auto; gap:4px 14px; align-items:center; padding:12px 16px 12px 12px; border-radius:var(--tr-r-m); background:var(--tr-surface); border:1px solid var(--tr-border); min-width:0; }
.tr-tl .ic { width:36px; height:36px; border-radius:50%; display:flex; align-items:center; justify-content:center; background:rgba(255,255,255,.06); color:var(--tr-text-2); }
.tr-tl .ok .ic { background:rgba(62,213,152,.13); color:var(--tr-success); } .tr-tl .warn .ic { background:rgba(232,178,92,.13); color:var(--tr-warning); } .tr-tl .bad .ic { background:rgba(255,92,92,.13); color:var(--tr-danger); } .tr-tl .accent .ic { background:rgba(255,51,85,.13); color:var(--tr-accent-soft); }
.tr-tl .tr-thumb { width:40px; height:58px; }
.tr-tl .b { min-width:0; } .tr-tl .w { font-size:12.5px; font-weight:700; color:var(--tr-text-2); } .tr-tl .ok .w { color:var(--tr-success); } .tr-tl .warn .w { color:var(--tr-warning); } .tr-tl .bad .w { color:#FF8F8F; }
.tr-tl .t { font-size:15px; font-weight:800; margin-top:1px; overflow-wrap:anywhere; } .tr-tl .t .lang { color:var(--tr-text-3); font-weight:600; } .tr-tl .d { font-size:13.5px; color:var(--tr-text-2); margin-top:2px; line-height:1.45; overflow-wrap:anywhere; }
.tr-tl .at { font-size:13px; font-weight:600; color:var(--tr-text-3); white-space:nowrap; align-self:start; padding-top:3px; font-variant-numeric:tabular-nums; }
.tr-tl details { margin-top:4px; } .tr-tl summary { cursor:pointer; font-size:13px; font-weight:700; color:var(--tr-text-3); min-height:28px; display:flex; align-items:center; } .tr-tl details div { font-size:13px; color:var(--tr-text-2); padding:3px 0; }
@media (max-width:600px) { .tr-tl .ev { grid-template-columns:40px minmax(0,1fr) auto; } .tr-tl .ic { display:none; } .tr-tl .at { font-size:12.5px; } }
/* ── the review before a monitor starts ───────────────────────────── */
.tr-review { display:flex; flex-direction:column; } .tr-review .r { display:grid; grid-template-columns:132px minmax(0,1fr); gap:12px; padding:10px 0; border-bottom:1px solid var(--tr-border); font-size:14px; line-height:1.45; }
.tr-review .r:last-child { border-bottom:0; } .tr-review .r span { color:var(--tr-text-3); } .tr-review .r b { font-weight:700; overflow-wrap:anywhere; }
@media (max-width:480px) { .tr-review .r { grid-template-columns:104px minmax(0,1fr); gap:10px; } }
/* ── the account on Settings ──────────────────────────────────────── */
.tr-me { display:flex; align-items:center; gap:14px; min-width:0; margin-bottom:4px; } .tr-me .av { width:64px; height:64px; flex:none; border-radius:50%; overflow:hidden; display:flex; align-items:center; justify-content:center; font-size:24px; font-weight:700; color:#fff; background:#B3203F; } .tr-me .av img { width:100%; height:100%; object-fit:cover; }
.tr-me .n { font-size:18px; font-weight:800; overflow-wrap:anywhere; } .tr-me .m { font-size:13.5px; color:var(--tr-text-2); overflow-wrap:anywhere; }
/* ── the phone's navigation bar ───────────────────────────────────── */
[class*="st-key-trbottom"] { display:none !important; }
@media (max-width:768px) {
  /* a bar at the top with the button that opens the sidebar and the page's name; the page scrolls under it */
  .stApp [data-testid="stHeader"] { background:#101015 !important; border-bottom:1px solid rgba(255,255,255,.10); height:56px !important; min-height:0 !important; box-sizing:border-box; }
  .stApp [data-testid="stHeader"]::after { content:var(--tr-page, "TicketRadar"); position:absolute; left:68px; right:16px; top:0; height:55px; line-height:55px; font-size:19px; font-weight:800; letter-spacing:-.025em; color:var(--tr-text); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; pointer-events:none; }
  .stApp [data-testid="stMainBlockContainer"] { padding-top:8px !important; }
  .stApp .tr-page-head h1 { position:absolute; width:1px; height:1px; overflow:hidden; clip-path:inset(50%); white-space:nowrap; }
  .tr-page-head p { font-size:14.5px; margin-top:0 !important; }
  [class*="st-key-trbottom"] { display:flex !important; position:fixed !important; left:0; right:0; bottom:0; z-index:900; gap:0 !important; flex-wrap:nowrap !important; width:100% !important; box-sizing:border-box;
    padding:6px max(6px, env(safe-area-inset-left)) calc(6px + env(safe-area-inset-bottom) + var(--tr-badge, 0px)) max(6px, env(safe-area-inset-right)); background:#101015; border-top:1px solid rgba(255,255,255,.10); }
  [class*="st-key-trbottom"] > * { flex:1 1 0 !important; min-width:0 !important; width:auto !important; }
  [class*="st-key-trbottom"] .stButton button { min-height:52px; padding:4px 2px; border:0; border-radius:12px; background:transparent; box-shadow:none; color:var(--tr-text-3); }
  [class*="st-key-trbottom"] .stButton button > div, [class*="st-key-trbottom"] .stButton button > div > span { flex-direction:column; gap:2px; align-items:center; justify-content:center; }
  [class*="st-key-trbottom"] .stButton button [data-testid="stIconMaterial"] { font-size:23px; margin:0; }
  [class*="st-key-trbottom"] .stButton button p { font-size:12px; font-weight:700; white-space:nowrap; }
  [class*="st-key-trbottom"] .stButton button[kind="primary"] { color:#FF8CA0; background:rgba(255,51,85,.11); }
  [class*="st-key-nav_monitors"] { position:relative; }
  [class*="st-key-nav_monitors"]::after { content:var(--tr-nav-count, none); position:absolute; top:3px; left:calc(50% + 9px); min-width:17px; height:17px; padding:0 4px; box-sizing:border-box; border-radius:9px; background:#D91E45; color:#fff; font-size:11px; font-weight:800; line-height:17px; text-align:center; pointer-events:none; }
  .block-container { padding-bottom:calc(104px + env(safe-area-inset-bottom) + var(--tr-badge, 0px)) !important; }
}
/* a window whose sidebar is folded away: the button to open it has a column of its own */
@media (min-width:769px) { .stApp:has(button[data-testid="stExpandSidebarButton"]) .block-container { padding-left:76px !important; } }
/* a table too wide for a phone is a list there */
@media (max-width:640px) {
  .stApp .tr-stack { overflow:visible; max-height:none; } .stApp .tr-stack table, .stApp .tr-stack tbody, .stApp .tr-stack tr { display:block; width:100%; min-width:0; } .stApp .tr-stack tr:first-child { display:none; }
  .stApp .tr-stack tr { padding:10px 0; border-bottom:1px solid var(--tr-border); } .stApp .tr-stack td { display:flex; justify-content:space-between; gap:14px; padding:4px 0; border:0; text-align:right; white-space:normal; overflow-wrap:anywhere; } .stApp .tr-stack td:empty { display:none; }
  .stApp .tr-stack td::before { content:attr(data-l); color:var(--tr-text-3); text-align:left; flex:none; } .stApp .tr-stack td:first-child { font-weight:700; } .stApp .tr-stack td:first-child::before { content:none; }
}
/* a phone on its side has no height to give away */
@media (max-width:950px) and (max-height:480px) and (orientation:landscape) { [class*="st-key-trbottom"] .stButton button { min-height:44px; } [class*="st-key-trbottom"] .stButton button > div, [class*="st-key-trbottom"] .stButton button > div > span { flex-direction:row; gap:6px; } }
/* ── asked for stillness ──────────────────────────────────────────── */
@media (prefers-reduced-motion: reduce) { .stApp *, .stApp *::before, .stApp *::after { animation-duration:.01ms !important; animation-iteration-count:1 !important; transition-duration:.01ms !important; scroll-behavior:auto !important; } }
</style>"""

#: What a person's own preferences change (``ui.prefs``).
STILL = ".stApp .tr-reel, .stApp .tr-hero-lines .ln, .stApp .tr-radar *, .stApp .tr-dot.live { animation:none !important; } .stApp .tr-hero-lines .ln:first-child { opacity:1; }"
COMPACT = """.stApp [class*="st-key-trcard"] { padding:14px !important; } .stApp [class*="st-key-trcard_mon_"] { padding:12px 14px !important; } .stApp [class*="st-key-trmini_"] { padding:11px !important; }
.stApp .tr-tl .ev { padding:7px 12px; } .stApp .tr-tl .tr-thumb { width:28px; height:40px; } .stApp .tr-mcard .grid { gap:8px 14px; margin-top:10px; padding-top:10px; } .stApp .tr-mcard .targets { margin-top:10px; }"""


def hosted(url: str | None) -> bool:
    """Whether Streamlit's own hosting serves the page, whatever the address says after the host."""
    return (urlsplit(url or "").hostname or "").endswith(".streamlit.app")


def _badge() -> str:
    """Streamlit's free hosting lays its badge over the lowest 46 px at the
    right, outside this page and over its links: "Settings" in the phone's bar
    opened streamlit.io. There the bar stands above it."""
    try:
        there = hosted(st.context.url)
    except Exception:  # noqa: BLE001 - not known: the bar stays at the foot
        there = False
    return ":root{--tr-badge:46px;}" if there else ""


def inject(extra: str = "") -> None:
    extra = _badge() + extra
    C.html(sheet(CSS) + (f"<style>{extra}</style>" if extra else ""))


def bar_title(title: str) -> str:
    """The words of the phone's top bar, which CSS writes: the page's name
    stays in sight there, and what scrolls passes under it."""
    said = "".join(c for c in title if c.isalnum() or c in " -&")
    return f'<style>:root{{--tr-page:"{said}";}}</style>'


def page_head(title: str, text: str = "") -> None:
    C.html(f'{bar_title(title)}<div class="tr-page-head"><h1>{C.e(title)}</h1>{f"<p>{C.e(text)}</p>" if text else ""}</div>')


def notice(tone: str, title: str, text: str) -> None:
    """Something the person should know: ``warn`` · ``bad`` · ``info`` · ``ok``."""
    glyph = {"ok": "check", "info": "radar"}.get(tone, "warning")
    C.html(f'<div class="tr-alertbar {C.e(tone)}" role="{"alert" if tone == "bad" else "status"}">{C.icon(glyph, 20)}'
           f'<div><div class="t">{C.e(title)}</div><div class="s">{C.e(text)}</div></div></div>')


def nothing(glyph: str, title: str, text: str) -> None:
    C.html(f'<div class="tr-nothing"><div class="ic">{C.icon(glyph, 24)}</div><div class="t">{C.e(title)}</div><div class="s">{C.e(text)}</div></div>')


def _choose(key: str, value: str, then: Callable[[], Any] | None, fresh: bool) -> None:
    st.session_state[key] = value
    if not fresh:
        from ui import flow

        flow.mark_ui_only()                    # another tab shows what was read already
    if then is not None:
        then()


def tabs(key: str, options: dict[str, str], default: str, *, counts: dict[str, int] | None = None, then: Callable[[], Any] | None = None,
         fresh: bool = False) -> str:
    """One row of choices; returns the open one. Only what it names is drawn
    by the page, and nothing is read for the others. ``key`` holds the choice.
    ``fresh``: the account's records are read again with every choice."""
    current = st.session_state.get(key)
    if current not in options:
        current = default
    with st.container(key=f"trtabs_{key}", horizontal=True):
        for value, label in options.items():
            number = (counts or {}).get(value)
            st.button(f"{label} ({number})" if number else label, key=f"{key}_{value}", type="primary" if value == current else "secondary",
                      on_click=_choose, args=(key, value, then, fresh))
    return current


__all__ = ["COMPACT", "CSS", "STILL", "inject", "nothing", "notice", "page_head", "tabs"]
