"""Home: what TicketRadar is for, what it found, what it watches, and the
way to the next monitor.

The pieces are drawn in reading order in keyed containers (a phone reads top
to bottom); from ``DESKTOP_MIN`` the Home root is a grid with the monitors
beside the rest, at least ``RAIL_MIN`` wide. Nothing here reads anything: it
is CSS, inline SVG and markup over what ``app.page_home`` already holds.
"""

from __future__ import annotations

import math
from datetime import datetime
from html import escape

from monitor.models import Monitor
from monitor.state import MonitorState
from ui import components as C
from content import home_dialogues
from ui import crafts
from ui import radar
from ui.theme import sheet

#: The rail's column never goes below this on a desktop.
RAIL_MIN = 320
#: Where Home stops being a single column and becomes the dashboard grid.
DESKTOP_MIN = 1150

#: One line of cinema per craft — a short, famous fragment, who said it,
#: and which house it comes from — shown as a subtitle card when a mark is
#: hovered or focused. Home only: the Login constellation keeps the crafts'
#: own names and blurbs (``Craft.tip``). Telugu lines are transliterated.
#: Deterministic: the same mark always says the same thing.
#:
#: The six Telugu lines open the page: they belong to the first six marks
#: of :data:`HOME_LAYOUT`'s ``band``, which is the first zone drawn and
#: reads left to right, and to the first six of the phone's :data:`STRIP`,
#: so the order is the same at every width. Each names its hero *and* the
#: film, and none of those six heroes says anything anywhere else — the
#: other eighteen are Marvel, Hollywood and two Batman lines.
LINES: dict[str, tuple[str, str, str]] = {
    # ── the band: the six heroes, in order ──────────────────────────────
    "direction": ("Thokkukuntu povaale!", "Jr NTR · RRR", "Tollywood"),
    "cinematography": ("vandha mandhini okesari Ramannu!", "Ram Charan · Magadheera", "Tollywood"),
    "screenwriting": ("Please... I kindly request!", "Prabhas · Salaar", "Tollywood"),
    "producing": ("Pushpa... Pushpa Raj... Thaggede Le!", "Allu Arjun · Pushpa: The Rise", "Tollywood"),
    "acting": ("Okka sari commit aithe... naa maata nene vinanu!", "Mahesh Babu · Pokiri", "Tollywood"),
    "editing": ("Naakkonchem thikka undi... kaani daaniko lekkundi!", "Pawan Kalyan · Gabbar Singh", "Tollywood"),
    "projection": ("To infinity and beyond!", "Toy Story", "Hollywood"),
    "distribution": ("There's no place like home.", "The Wizard of Oz", "Hollywood"),
    # ── the rail ────────────────────────────────────────────────────────
    "production_design": ("Wakanda forever.", "Black Panther", "Marvel"),
    "art_direction": ("Why so serious?", "The Joker · The Dark Knight", "DC"),
    "costume_design": ("Bond. James Bond.", "Dr. No", "Hollywood"),
    "makeup": ("I am Iron Man.", "Tony Stark", "Marvel"),
    "hair": ("That's my secret, Cap. I'm always angry.", "Bruce Banner · The Avengers", "Marvel"),
    "set_design": ("On your left.", "Captain America · The Winter Soldier", "Marvel"),
    "casting": ("You're gonna need a bigger boat.", "Jaws", "Hollywood"),
    "color_grading": ("I love you 3000.", "Iron Man", "Marvel"),
    # ── the foot ────────────────────────────────────────────────────────
    "sound": ("I am Groot.", "Groot", "Marvel"),
    "music": ("May the Force be with you.", "Star Wars", "Hollywood"),
    "sound_mixing": ("Hulk smash!", "Hulk", "Marvel"),
    "lighting": ("I'm Batman.", "Batman", "DC"),
    "visual_effects": ("I'll be back.", "The Terminator", "Hollywood"),
    "special_effects": ("Houston, we have a problem.", "Apollo 13", "Hollywood"),
    "choreography": ("Dread it. Run from it. Destiny arrives.", "Thanos · Infinity War", "Marvel"),
    "stunts": ("With great power comes great responsibility.", "Spider-Man", "Marvel"),
}

#: The six marks that carry the Telugu lines, in the order they are drawn.
TELUGU_SIX: tuple[str, ...] = ("direction", "cinematography", "screenwriting",
                               "producing", "acting", "editing")

#: The hero's rotating line: famous cinema from around the world, one line at
#: a time — the original words in Roman letters, then film, year, speaker
#: and language. No translations. The collection lives in
#: ``content.home_dialogues``, apart from the 24 marks' own lines
#: (:data:`LINES`), which this does not read or change.
HERO_LINES = home_dialogues.DIALOGUES
#: How long each line holds the hero, in seconds.
HERO_LINE_SECONDS = 5


def hero_lines() -> str:
    """Every line stacked in one fixed slot, each shown in turn by its own CSS
    delay — no script, no rerun, the slot never changes size. Hidden from
    assistive technology: a sentence that changes every few seconds is noise
    to a screen reader, and the marks carry their lines in their own labels."""
    spans = "".join(
        f'<span class="ln" style="animation-delay:{i * HERO_LINE_SECONDS}s">'
        f'<span class="q">“{escape(d.line)}”</span>'
        f'<span class="by">{escape(d.credit)}</span></span>'
        for i, d in enumerate(HERO_LINES))
    return f'<div class="tr-hero-lines" aria-hidden="true">{spans}</div>'


def _hero_lines_css() -> str:
    n = len(HERO_LINES)
    shown = 100 / n
    fade = 1.2 / (n * HERO_LINE_SECONDS) * 100
    return (f"@keyframes tr-hero-line {{ 0% {{ opacity:0; transform:translateY(3px); }} "
            f"{fade:.2f}% {{ opacity:1; transform:none; }} {shown - fade:.2f}% {{ opacity:1; transform:none; }} "
            f"{shown:.2f}%, 100% {{ opacity:0; transform:translateY(-3px); }} }}\n"
            f".tr-hero-lines .ln {{ animation: tr-hero-line {n * HERO_LINE_SECONDS}s linear infinite; }}")


STRIP = tuple(c.key for c in crafts.CRAFTS)
assert STRIP[:6] == TELUGU_SIX, "the strip opens with the six"
assert len(STRIP) == 24, "all 24 crafts are in the strip"


def _icon(craft: crafts.Craft) -> str:
    """The craft's mark for Home. The six presentation attributes that are
    identical on all thirty-two marks live in the stylesheet instead
    (``.tr-craft .tr-ic``), so each rerun carries the paths and nothing
    else; ``ui.crafts.icon`` still writes them out for the Login page,
    which has no stylesheet of Home's."""
    return f'<svg class="tr-ic" viewBox="0 0 24 24" aria-hidden="true">{craft.paths}</svg>'


def _side(x: float) -> str:
    """Which way a mark's card opens, so that it is never cut off at an edge."""
    return "tip-l" if x > 78 else "tip-r" if x < 22 else ""


def _mark(craft: crafts.Craft, x: float) -> str:
    """One craft mark carrying its subtitle card: the line, then who said it.
    The line is carried once, by ``aria-label``."""
    quote, by, _house = LINES.get(craft.key, (craft.blurb, craft.label, ""))
    tip = f"{craft.label} — “{quote}” — {by}"
    return (f'<span class="{f"tr-craft {_side(x)}".strip()}" tabindex="0" role="img" '
            f'aria-label="{escape(tip)}">{_icon(craft)}'
            f'<span class="tr-sub" aria-hidden="true"><span class="q">“{escape(quote)}”</span>'
            f'<span class="by">— {escape(by)}</span></span></span>')


def crafts_strip(keys: tuple[str, ...] = STRIP) -> str:
    """The twenty-four crafts of filmmaking in one quiet row at the foot of
    Home, each with its line."""
    n = len(keys)
    marks = "".join(_mark(crafts.BY_KEY[k], (i / (n - 1) * 100) if n > 1 else 0) for i, k in enumerate(keys))
    return f'<div class="tr-home-strip" role="group" aria-label="The crafts of filmmaking">{marks}</div>'


def radar_state(monitors: list[Monitor], states: dict[str, MonitorState], *, at=None) -> str:
    """The hero radar's mood, from the same phases the cards show: it glows
    only for a current "tickets available", and does not sweep for monitors
    whose checks have stopped reporting (``phase_for`` → stale)."""
    phases = [C.phase_for(m, states.get(m.id, MonitorState()), at=at).key
              for m in monitors if m.is_running(at)]
    if "available" in phases:
        return "success"
    return "scanning" if any(p not in ("stale", "offline") for p in phases) else "idle"


def live_status(monitors: list[Monitor], states: dict[str, MonitorState], *, at=None) -> tuple:
    """(radar state, every (monitor id, target key) with tickets on sale now),
    from the same freshness-aware phases the cards show: an AVAILABLE whose
    last successful check is too old is neither a glow nor a ticket card."""
    live = tuple((m.id, key) for m in monitors for key in C.live_target_keys(m, states.get(m.id, MonitorState()), at))
    return radar_state(monitors, states, at=at), live or None


def banner_sources(snapshot) -> list[str]:
    """Every monitor that can supply Home's radar or live banner: each running
    monitor in the page's snapshot — not only the rail's first one."""
    if not isinstance(snapshot, tuple):
        return []
    return [m.id for m in snapshot[1][0] if m.is_running()]


def status_changed(shown, page, snapshot, fresh_states: dict[str, MonitorState], *, at=None) -> bool:
    """Would Home's radar or live banner read differently now? Judged at this
    moment with ``fresh_states`` — the current state of *every* banner
    source (``banner_sources``) — over the page's own snapshot
    (``(uid, (monitors, states, history, settings))``). A result that has aged
    past current, a target that went live, or the banner's own monitor going
    SOLD OUT on any of them is caught; nothing else causes a redraw. Only
    Home's own status."""
    if shown is None or page != "Home" or not isinstance(snapshot, tuple):
        return False
    monitors, states = snapshot[1][0], snapshot[1][1]
    return live_status(monitors, {**states, **fresh_states}, at=at) != shown


def greeting(at: datetime) -> str:
    return "Good morning" if 4 <= at.hour < 12 else "Good afternoon" if 12 <= at.hour < 17 else "Good evening"


def header(name: str, city: str, face: str, at: datetime) -> None:
    """The page's first line: who, and where. ``face`` is the avatar's own markup."""
    C.html(f'<div class="tr-hello"><div class="w"><h1>{greeting(at)}, {C.e(name)}</h1>'
           f'<div class="p">{C.icon("location", 14)}<span>{C.e(city)}</span></div></div>{face}</div>')


def hero(monitors: list[Monitor], states: dict[str, MonitorState], *, mood: str | None = None) -> None:
    """What this is for, in one line, with the radar: it glows only for tickets
    that are on sale now (``radar_state``). The two buttons are the page's."""
    state = mood if mood is not None else radar_state(monitors, states)
    C.html('<div class="tr-promise"><h2>Never miss your favourite show.</h2>'
           '<p>Get notified when the tickets you want become available.</p>'
           f'{hero_lines()}<div class="rd" data-state="{state}" aria-hidden="true">'
           f'{radar.svg(size=150, state=state, label="", cls="home")}</div></div>')


def reel_svg(cls: str) -> str:
    """A cinema film reel as geometry: the rim, the inner ring, six
    perforations, the hub. Stroke only."""
    holes = "".join(f'<circle cx="{200 + 118 * math.cos(k * math.pi / 3):.1f}" '
                    f'cy="{200 + 118 * math.sin(k * math.pi / 3):.1f}" r="34"/>' for k in range(6))
    return (f'<svg class="tr-reel {cls}" viewBox="0 0 400 400" fill="none" stroke="currentColor" aria-hidden="true">'
            '<circle class="rim" cx="200" cy="200" r="190" stroke-width="14"/>'
            '<circle class="ring" cx="200" cy="200" r="160" stroke-width="1.5"/>'
            f'<g class="holes" stroke-width="10">{holes}</g>'
            '<circle class="hub" cx="200" cy="200" r="30" stroke-width="12"/></svg>')


# ── drawing ──────────────────────────────────────────────────────────────
def ambience() -> None:
    """Home's stylesheet and the one reel behind it, drawn first."""
    C.html(sheet(CSS) + f'<div class="tr-home-ambience" aria-hidden="true">{reel_svg("big")}</div>')


def busy(text: str) -> None:
    """The wait, for a genuinely slow operation only (saving a monitor and
    asking the worker to start, a retry): the radar and a line over a
    blurred page. Its CSS holds it invisible for 600 ms, so a quick answer
    never shows it; the rerun that ends the operation removes it."""
    C.html(f'<div class="tr-home-veil" role="status" aria-live="polite"><div class="box">'
           f'{radar.svg(size=110, state="detecting", cls="veil", label="")}'
           f'<div class="msg">{C.e(text)}</div><div class="sub">ONE MOMENT</div></div></div>')


def foot() -> None:
    C.html(crafts_strip())


#: Home's stylesheet. It rides inside the first markdown of the page, so only
#: Home pays for it.
CSS = "<style>" + radar.CSS + crafts.CSS + f"""
/* ── the room: one reel, far behind everything ───────────────────────── */
[class*="st-key-trhome"] {{ position:relative; isolation:isolate; }}
[class*="st-key-trhome"] > [data-testid="stLayoutWrapper"], [class*="st-key-trhome"] > [data-testid="stElementContainer"] {{ position:relative; z-index:1; }}
[class*="st-key-trhome"] > [data-testid="stElementContainer"]:has(> .stMarkdown .tr-home-ambience) {{ position:absolute; inset:0; width:100%; height:100%; margin:0; z-index:0; pointer-events:none; }}
.tr-home-ambience {{ position:absolute; left:-60px; right:-60px; top:-140px; bottom:-120px; z-index:0; pointer-events:none; overflow:hidden; }}
@keyframes tr-home-reel {{ to {{ transform:rotate(360deg); }} }}
.tr-home-ambience .tr-reel {{ position:absolute; right:-9%; bottom:-180px; width:min(52vw, 640px); color:#FF8CA0; opacity:.055; animation: tr-home-reel 120s linear infinite; }}
/* ── who and where ────────────────────────────────────────────────────── */
.tr-hello {{ display:flex; align-items:center; justify-content:space-between; gap:16px; min-width:0; }}
.tr-hello .w {{ min-width:0; }}
.tr-hello h1 {{ font-size:28px; font-weight:800; line-height:1.15; margin:0; padding:0; overflow-wrap:anywhere; }}
.tr-hello .p {{ display:flex; align-items:center; gap:6px; margin-top:5px; font-size:14px; color:var(--tr-text-3); }}
.tr-hello .p svg {{ color:var(--tr-accent-soft); }}
.tr-hello .av {{ width:46px; height:46px; flex:none; border-radius:50%; overflow:hidden; display:flex; align-items:center; justify-content:center; font-size:17px; font-weight:700; color:#fff; background:#B3203F; border:1px solid rgba(255,255,255,.14); }}
.tr-hello .av img {{ width:100%; height:100%; object-fit:cover; display:block; }}
/* ── the hero: one line, two ways on, the radar ───────────────────────── */
[class*="st-key-trhero"] {{ position:relative; overflow:hidden; border-radius:20px; padding:30px 32px 28px; border:1px solid rgba(255,255,255,.09);
  background: radial-gradient(460px 300px at 90% 20%, rgba(255,51,85,.20), transparent 72%), linear-gradient(112deg,#17161D 0%,#1B1018 62%,#2A0E1A 100%); box-shadow:var(--tr-shadow); }}
[class*="st-key-trhero"] > [data-testid="stLayoutWrapper"] {{ position:relative; z-index:2; max-width:460px; }}
.tr-promise {{ padding-right:190px; }}
.tr-promise h2 {{ font-size:34px; font-weight:800; letter-spacing:-.035em; line-height:1.1; margin:0; padding:0; color:#fff; }}
.tr-promise p {{ font-size:16px; color:#D4D4DC; margin:9px 0 0 !important; line-height:1.45; }}
.tr-promise .rd {{ position:absolute; right:38px; top:26px; pointer-events:none; }}
.tr-promise .rd[data-state="success"] {{ filter:drop-shadow(0 0 18px rgba(62,213,152,.4)); }}
.tr-radar.home .ring {{ stroke-width:1.6; }} .tr-radar.home .r4 {{ opacity:.34; }} .tr-radar.home .r3 {{ opacity:.42; }} .tr-radar.home .axis {{ opacity:.22; }}
/* ── the crafts, at the foot ──────────────────────────────────────────── */
.tr-home-strip {{ display:flex; flex-wrap:wrap; justify-content:space-between; gap:4px; margin-top:26px; padding-top:18px; border-top:1px solid rgba(255,255,255,.06); }}
.tr-home-strip .tr-craft {{ position:relative; flex:none; margin:0; width:34px; height:34px; opacity:.5; }}
/* ── the subtitle card: the crafts' line, then who said it ─────────────── */
.tr-home-strip .tr-craft::after, .tr-home-strip .tr-craft::before {{ display:none; }}
/* the six attributes every mark's icon shares, written once instead of thirty-two times */
.tr-craft .tr-ic {{ width:17px; height:17px; fill:none; stroke:currentColor; stroke-width:1.7; stroke-linecap:round; stroke-linejoin:round; }}
/* max-content keeps a short line on one line, as it always was; the cap is
   what makes a long one wrap rather than reach past the edge of the page */
.tr-craft .tr-sub {{ position:absolute; bottom:calc(100% + 12px); left:50%; transform:translate(-50%, 4px); z-index:6; display:flex; flex-direction:column; gap:4px;
  padding:10px 14px 9px; border-radius:11px; white-space:normal; width:max-content; max-width:min(380px, calc(100vw - 32px)); text-align:left; pointer-events:none; opacity:0; visibility:hidden;
  background: linear-gradient(168deg, rgba(23,19,26,.98), rgba(15,13,18,.99)); border:1px solid rgba(255,255,255,.12);
  box-shadow: 0 18px 40px -16px rgba(0,0,0,1), 0 0 0 1px rgba(255,51,85,.10), 0 10px 30px -18px rgba(255,51,85,.6);
  transition: opacity .18s var(--tr-ease), transform .18s var(--tr-ease), visibility .18s; }}
.tr-craft .tr-sub .q {{ font-family:var(--tr-sans); font-size:13.5px; font-weight:600; letter-spacing:0; line-height:1.35; color:#F2F2F4; text-transform:none; }}
.tr-craft .tr-sub .by {{ font-family:var(--tr-mono); font-size:9.5px; letter-spacing:.2em; text-transform:uppercase; color:#FF8CA0; }}
.tr-craft:hover .tr-sub, .tr-craft:focus-visible .tr-sub, .tr-craft:focus .tr-sub {{ opacity:1; visibility:visible; transform:translate(-50%, 0); }}
.tr-craft.tip-r .tr-sub {{ left:-4px; transform:translate(0, 4px); }}
.tr-craft.tip-r:hover .tr-sub, .tr-craft.tip-r:focus .tr-sub, .tr-craft.tip-r:focus-visible .tr-sub {{ transform:translate(0, 0); }}
.tr-craft.tip-l .tr-sub {{ left:auto; right:-4px; transform:translate(0, 4px); }}
.tr-craft.tip-l:hover .tr-sub, .tr-craft.tip-l:focus .tr-sub, .tr-craft.tip-l:focus-visible .tr-sub {{ transform:translate(0, 0); }}
/* ── the wait, for a slow operation only ─────────────────────────────── */
.tr-home-veil {{ position:fixed; inset:0; z-index:100000; display:flex; align-items:center; justify-content:center; pointer-events:none;
  background: radial-gradient(900px 600px at 50% 50%, rgba(20,10,14,.55), rgba(6,6,9,.78)); backdrop-filter: blur(10px); -webkit-backdrop-filter: blur(10px);
  opacity:0; animation: tr-home-fadein .35s .6s var(--tr-ease) forwards; }}
@keyframes tr-home-fadein {{ to {{ opacity:1; }} }}
.tr-home-veil .box {{ display:flex; flex-direction:column; align-items:center; gap:18px; padding:34px 44px 30px; border-radius:24px;
  background: linear-gradient(168deg, rgba(23,19,26,.96), rgba(15,13,18,.98)); border:1px solid rgba(255,255,255,.10);
  box-shadow: inset 0 1px 0 rgba(255,255,255,.08), 0 50px 100px -40px rgba(0,0,0,1), 0 30px 90px -50px rgba(255,51,85,.6); }}
.tr-home-veil .msg {{ font-family:var(--tr-mono); font-size:12.5px; letter-spacing:.3em; color:#FF8CA0; text-align:center; }}
.tr-home-veil .sub {{ font-family:var(--tr-mono); font-size:10px; letter-spacing:.3em; color:var(--tr-text-4); }}
/* ── desktop: what there is to do on the left, what is watched on the right ─
   Rows placed by hand, gaps as margins: a row with nothing in it costs nothing. */
@media (min-width: {DESKTOP_MIN}px) {{
  [class*="st-key-trhome"]:has([class*="st-key-trrail"]) {{ display:grid !important; grid-template-columns: minmax(0, 1fr) minmax({RAIL_MIN}px, 372px); grid-template-rows: auto auto 1fr auto; gap: 0 28px; align-items:start; }}
  [class*="st-key-trhome"] > [data-testid="stLayoutWrapper"] {{ min-width:0; margin-bottom:22px; }}
  [class*="st-key-trhome"] > [data-testid="stLayoutWrapper"]:has(> [class*="st-key-trstatus"]) {{ grid-column: 1 / -1; grid-row: 1; }}
  [class*="st-key-trhome"] > [data-testid="stLayoutWrapper"]:has(> [class*="st-key-trrail"]) {{ grid-column: 2; grid-row: 2 / span 2; margin-bottom:0; }}
  [class*="st-key-trhome"] > [data-testid="stLayoutWrapper"]:has(> [class*="st-key-trlive"]) {{ grid-column: 1; grid-row: 2; }}
  [class*="st-key-trhome"] > [data-testid="stLayoutWrapper"]:has(> [class*="st-key-trwizard"]) {{ grid-column: 1; grid-row: 3; }}
  [class*="st-key-trhome"] > [data-testid="stLayoutWrapper"]:has(> [class*="st-key-trfoot"]) {{ grid-column: 1 / -1; grid-row: 4; margin-bottom:0; }}
}}
@media (max-width: 768px) {{
  .tr-hello h1 {{ font-size:22px; }} .tr-hello .av {{ width:42px; height:42px; }}
  [class*="st-key-trhero"] {{ padding:20px 18px 18px; border-radius:18px; }}
  .tr-promise {{ padding-right:0; }} .tr-promise h2 {{ font-size:25px; padding-right:72px; }} .tr-promise p {{ font-size:15px; }}
  .tr-promise .rd {{ right:14px; top:14px; }} .tr-promise .rd .tr-radar {{ width:66px !important; height:66px !important; }}
  .tr-home-ambience .tr-reel {{ width:320px; right:-160px; }}
  .tr-craft .tr-sub {{ max-width:min(300px, calc(100vw - 28px)); }}
  /* one row that scrolls; its cards open below it, where the row has room */
  .tr-home-strip {{ flex-wrap:nowrap; justify-content:flex-start; gap:8px; padding:12px 4px 72px; margin-bottom:-60px; overflow-x:auto; scrollbar-width:none; }}
  .tr-home-strip::-webkit-scrollbar {{ display:none; }}
  .tr-home-strip .tr-craft .tr-sub {{ bottom:auto; top:calc(100% + 8px); max-width:min(260px, calc(100vw - 28px)); }}
}}
/* ── the hero's rotating line: one fixed slot under the copy ──────────── */
.tr-hero-lines {{ position:relative; height:52px; margin-top:16px; overflow:hidden; pointer-events:none; }}
.tr-hero-lines .ln {{ position:absolute; left:0; right:0; top:0; display:flex; flex-direction:column; gap:2px; opacity:0; }}
.tr-hero-lines .q {{ font-size:13.5px; line-height:18px; font-style:italic; font-weight:600; color:var(--tr-text-2); }}
.tr-hero-lines .by {{ font-size:12px; line-height:16px; font-weight:600; color:var(--tr-accent-soft); }}
{_hero_lines_css()}
@media (max-width: 768px) {{
  .tr-hero-lines {{ height:76px; }}
}}
@media (prefers-reduced-motion: reduce) {{
  .tr-hero-lines .ln {{ animation:none; }}
  .tr-hero-lines .ln:first-child {{ opacity:1; }}
}}
@media (prefers-reduced-motion: reduce) {{
  .tr-home-ambience .tr-reel {{ animation:none; }}
  .tr-home-veil {{ animation:none; opacity:1; }}
  .tr-craft .tr-sub {{ transition:none; }}
}}
</style>"""

__all__ = ["CSS", "DESKTOP_MIN", "HERO_LINES", "LINES", "RAIL_MIN", "STRIP", "TELUGU_SIX", "ambience", "banner_sources", "busy", "crafts_strip", "foot", "greeting",
           "header", "hero", "hero_lines", "live_status", "radar_state", "reel_svg", "status_changed"]
