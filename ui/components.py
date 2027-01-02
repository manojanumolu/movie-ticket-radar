"""HTML fragments for the TicketRadar cards.

Per DESIGN-SPEC §10, status cards are rendered as a single markdown block
rather than composed from widgets: it is both cheaper and far more faithful,
and the mint / amber / crimson variants become one class swap.

Everything user-supplied is escaped. Nothing here decides anything — the
caller passes in state that was already computed, so a card can never
disagree with the monitor it is describing. The one exception is
:func:`phase_for`, which is the single place that turns (monitor, state) into
the word the UI uses for it, so every card agrees on that word.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from html import escape
from pathlib import Path

import streamlit as st

from config.theatre_capabilities import premium_formats
from config.timezone import (
    fmt_countdown,
    fmt_date_code,
    fmt_datetime,
    fmt_time,
    now_ist,
)
from monitor import evidence
from monitor.models import Availability, Monitor, MonitorStatus, describe_date_codes
from monitor.state import HELD_PAUSED, HELD_REFUSED, HELD_STOPPED, MonitorState, check_every
from platforms import access, is_platform_url, platform_name

ASSETS = Path(__file__).parent / "assets"

# ── inline SVG glyphs, lifted from TicketRadar.dc.html ────────────────────
TICKET_GLYPH = (
    '<svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="#fff" stroke-width="1.8" '
    'stroke-linecap="round" stroke-linejoin="round"><path d="M3 8.5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2v1.2'
    'a2.3 2.3 0 0 0 0 4.6v1.2a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-1.2a2.3 2.3 0 0 0 0-4.6z"/>'
    '<path d="M13 7.5v9" stroke-dasharray="2 2.2"/></svg>'
)
FILM_GLYPH = (
    '<svg viewBox="0 0 24 24" width="{size}" height="{size}" fill="none" stroke="rgba(255,255,255,.28)" '
    'stroke-width="1.7" stroke-linecap="round"><rect x="3" y="4.5" width="18" height="15" rx="2.2"/>'
    '<path d="M7.5 4.5v15M16.5 4.5v15"/></svg>'
)
PIN_GLYPH = (
    '<svg viewBox="0 0 24 24" width="{size}" height="{size}" fill="none" stroke="{color}" stroke-width="1.8" '
    'stroke-linecap="round" stroke-linejoin="round"><path d="M12 21s6.5-5.6 6.5-10.2A6.5 6.5 0 0 0 5.5 10.8'
    'C5.5 15.4 12 21 12 21z"/><circle cx="12" cy="10.5" r="2.4"/></svg>'
)
#: One icon family for the whole UI: 24-grid line icons, round caps, 1.8px
#: stroke — the same style as the sidebar's nav icons. ``icon(name, size,
#: color)`` renders one inline; nothing in the UI uses an emoji as an icon.
ICON_PATHS = {
    "location": "<path d='M12 21s6.5-5.6 6.5-10.2A6.5 6.5 0 0 0 5.5 10.8C5.5 15.4 12 21 12 21z'/><circle cx='12' cy='10.5' r='2.4'/>",
    "movie": "<rect x='3' y='4.5' width='18' height='15' rx='2.2'/><path d='M7.5 4.5v15M16.5 4.5v15M3 9.5h4.5M3 14.5h4.5M16.5 9.5H21M16.5 14.5H21'/>",
    "theatre": "<path d='M3 20h18M5 20V9l7-4 7 4v11'/><path d='M9 20v-5h6v5'/><path d='M12 9v3'/>",
    "format": "<rect x='3' y='5' width='18' height='14' rx='2'/><path d='M8 12h8M12 9v6'/>",
    "monitor": "<circle cx='12' cy='12' r='8'/><path d='M12 8v4l2.5 2.5'/><path d='M4 4l2 2M20 4l-2 2'/>",
    "clock": "<circle cx='12' cy='12' r='8.5'/><path d='M12 7.5V12l3 2'/>",
    "calendar": "<rect x='3.5' y='5' width='17' height='15' rx='2'/><path d='M3.5 10h17M8 3v4M16 3v4'/>",
    "mail": "<rect x='3' y='5.5' width='18' height='13' rx='2'/><path d='M3.5 7l8.5 6 8.5-6'/>",
    "search": "<circle cx='11' cy='11' r='7'/><path d='M20 20l-3.5-3.5'/>",
    "check": "<path d='M5 12.5l4.5 4.5L19 7.5'/>",
    "warning": "<path d='M12 4l9 16H3z'/><path d='M12 10v4M12 17.5v.5'/>",
    "error": "<circle cx='12' cy='12' r='8.5'/><path d='M9 9l6 6M15 9l-6 6'/>",
    "external": "<path d='M14 4h6v6M20 4l-9 9'/><path d='M19 13v5a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2h5'/>",
    "play": "<path d='M7 5v14l11-7z'/>",
    "ticket": "<path d='M3 8.5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2v1.2a2.3 2.3 0 0 0 0 4.6v1.2a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-1.2a2.3 2.3 0 0 0 0-4.6z'/><path d='M13 7.5v9' stroke-dasharray='2 2.2'/>",
    "radar": "<circle cx='12' cy='12' r='8.5'/><circle cx='12' cy='12' r='4'/><path d='M12 12l6-6'/>",
    "bolt": "<path d='M13 3L5 13.5h6L10 21l8-10.5h-6z'/>",
    "catalogue": "<path d='M4 5.5A1.5 1.5 0 0 1 5.5 4H10l2 2h6.5A1.5 1.5 0 0 1 20 7.5v10a1.5 1.5 0 0 1-1.5 1.5h-13A1.5 1.5 0 0 1 4 17.5z'/>",
    "history": "<path d='M3.5 12a8.5 8.5 0 1 0 2.6-6.1'/><path d='M3.2 4.6v3.9h3.9'/><path d='M12 8v4.4l3.2 1.9'/>",
    "chevron": "<path d='M8 10l4 4 4-4'/>",
    "user": "<circle cx='12' cy='8.5' r='3.5'/><path d='M5 20a7 7 0 0 1 14 0'/>",
    # A cinema, not a building: the curved screen, then two rows of seats.
    "cinema": "<path d='M3.5 6.2c5.7-2.3 11.3-2.3 17 0v5.2c-5.7-1.9-11.3-1.9-17 0z'/><path d='M5.6 15.6h3M10.5 15.6h3M15.4 15.6h3M8 19.6h3M13 19.6h3'/>",
    "filter": "<path d='M4 7h9.5M18.5 7H20M4 17h3.5M12.5 17H20'/><circle cx='16' cy='7' r='2.3'/><circle cx='10' cy='17' r='2.3'/>",
    "language": "<path d='M4 5.5h9M8.5 3.5v2c0 3.6-1.9 6.6-4.5 8M6.3 9.2c1.3 2.2 3.3 3.8 5.5 4.4'/><path d='M12.6 20.5l3.7-9 3.7 9M13.9 17.4h4.8'/>",
}


def icon(name: str, size: int = 16, color: str = "currentColor", width: str = "1.8") -> str:
    paths = ICON_PATHS.get(name, ICON_PATHS["radar"])
    return (f'<svg class="tr-ic" viewBox="0 0 24 24" width="{size}" height="{size}" fill="none" '
            f'stroke="{color}" stroke-width="{width}" stroke-linecap="round" stroke-linejoin="round" '
            f'aria-hidden="true">{paths}</svg>')


CHECK_CIRCLE = (
    '<svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="#3ED598" stroke-width="2.2" '
    'stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M8.2 12.3l2.6 2.6 5-5.2"/></svg>'
)

# How each availability reads. (label, css class, glyph)
# Every colour is paired with a word and a glyph so status is never
# colour-only (DESIGN-SPEC.md §10, accessibility).
AVAILABILITY_UI: dict[Availability, tuple[str, str, str]] = {
    Availability.AVAILABLE: ("AVAILABLE", "ok", "✓"),
    Availability.SOLD_OUT: ("Sold out", "warn", "◍"),
    Availability.NOT_BOOKABLE: ("Not released yet", "", "◷"),
    Availability.SHOW_NOT_AVAILABLE: ("Not released yet", "", "◷"),
    Availability.THEATRE_NOT_AVAILABLE: ("Waiting for release", "", "◷"),
    Availability.NOT_FOUND: ("Movie not listed", "bad", "!"),
    Availability.UNKNOWN: ("Watching", "", "◌"),
    Availability.ERROR: ("Couldn't check", "bad", "!"),
    Availability.EXPIRED: ("Expired", "warn", "◷"),
    Availability.STOPPED: ("Stopped", "", "■"),
}

#: If the immediate first check hasn't landed after this long, stop implying
#: it is imminent and say plainly that the schedule will catch it.
FIRST_CHECK_GRACE = timedelta(minutes=8)


def html(markup: str) -> None:
    st.markdown(clean_html(markup), unsafe_allow_html=True)


def scroll_to_top(token: str) -> None:
    """Scroll the page to the top once per ``token`` (a page change).

    Streamlit keeps the scroll position across reruns, so switching to Home
    from the bottom of My Monitors used to land mid-page. One line of script
    runs in the parent document from an ``st.iframe`` whose document is the
    script and nothing else; the token in the markup is what makes it run
    again on the next change, not on every rerun.

    ``st.iframe`` replaced the deprecated ``st.components.v1.html`` here. It
    sandboxes the frame the same way (``allow-same-origin allow-scripts``),
    so the script still reaches the parent. It refuses a height of 0, so the
    frame is 1px tall inside a keyed container the theme collapses to
    nothing — the page gains no space and no gap.
    """
    with st.container(key="tr_scrolltop"):
        st.iframe(
            "<!doctype html><html><body style=\"margin:0\"><script>(function(){"
            "var d=window.parent.document;"
            "['[data-testid=\"stAppViewContainer\"]','[data-testid=\"stMain\"]','section.stMain','.stMain']"
            ".forEach(function(s){var el=d.querySelector(s); if(el){el.scrollTo({top:0});}});"
            "window.parent.scrollTo(0,0);"
            "try{"
            "var p=window.parent;"
            "if(p&&p.innerWidth<=768){"
            "var sb=d.querySelector('[data-testid=\"stSidebar\"]');"
            # Streamlit 1.66 marks an open sidebar with data-collapsed="false"
            # rather than aria-expanded; either one means "close it".
            "if(sb&&(sb.getAttribute('aria-expanded')==='true'||sb.getAttribute('data-collapsed')==='false')){"
            "var btn=d.querySelector('[data-testid=\"stSidebarCollapseButton\"] button')||"
            "d.querySelector('[data-testid=\"stSidebar\"] button[aria-label*=\"close\" i]');"
            "if(btn){btn.click();}"
            "}"
            "}"
            "}catch(err){}"
            f"}})();/* {e(token)} */</script></body></html>",
            height=1,
        )


def clean_html(markup: str) -> str:
    """Make a multi-line HTML fragment safe for ``st.markdown``.

    Streamlit runs the fragment through a Markdown parser first. A blank (or
    whitespace-only) line ends the HTML block, and any indented line after it
    is rendered as a *code block* — which is how an empty optional slot in a
    card once turned the rest of the card into visible ``</div>`` text. So:
    drop empty lines and leading indentation, and never leave a line that
    starts with four spaces.
    """
    lines = [line.strip() for line in markup.splitlines()]
    return "\n".join(line for line in lines if line)


def e(value: object) -> str:
    return escape(str(value if value is not None else ""))


@lru_cache(maxsize=16)
def asset_uri(name: str) -> str:
    """A bundled image as a data URI (st.markdown can't serve local files).

    For the odd small mark that genuinely has to ride inside the page.
    Anything the browser can cache goes through :func:`brand_url` instead —
    a data URI travels in the markup on *every* rerun, and the three
    platform logos were 50 KB of base64 in each one.
    """
    path = ASSETS / name
    try:
        return "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode("ascii")
    except OSError:
        return ""


def brand_url(key: str) -> str:
    """A brand mark in ``static/branding`` as an address the browser fetches
    once and then revalidates — the same served path the avatars and the
    Login wall use (``ui.assets_registry``). It replaced a data URI: those
    three logos were re-sent inside the page on every single rerun, which is
    every click, for bytes that never change."""
    from ui import assets_registry as art

    asset = art.brand(key)
    return art.static_url(asset) if asset else ""


# ──────────────────────────────────────────────────────────────────────────
# Chrome
# ──────────────────────────────────────────────────────────────────────────
def logo(*, css: str = "") -> None:
    """``css`` is a stylesheet fragment carried inside the logo's own markdown
    block — a separate ``st.markdown`` for it would be one more element with
    its own vertical gap under the brand."""
    html(
        (f"<style>{css}</style>" if css else "")
        + f"""<div class="tr-logo">
          <div class="tr-logo-mark">{TICKET_GLYPH}</div>
          <div><div class="tr-logo-name">Ticket<em>Radar</em></div>
          <div class="tr-logo-sub">Be first in line.</div></div>
        </div>"""
    )


def hero(title: str, lede: str, sub: str, after: str = "") -> None:
    """``after`` is markup the caller built and escaped, set under the copy."""
    html(
        f"""<div class="tr-hero"><div class="tr-hero-inner">
          <div>
            <h1>{e(title)}</h1>
            <div class="tr-hero-lede">{e(lede)}</div>
            <div class="tr-hero-sub">{e(sub)}</div>{after}
          </div>
          <div class="tr-hero-mark"><span>Some stories</span><span>are worth</span><b>the wait</b></div>
        </div></div>"""
    )


def rule(label: str) -> None:
    """A section eyebrow. ``"All theatres · 9"`` renders the count as a pill."""
    text, _, count = label.partition(" · ")
    pill = f'<span class="tr-count">{e(count)}</span>' if count else ""
    html(f'<div class="tr-rule"><span class="tr-eyebrow">{e(text)}</span>{pill}<span class="line"></span></div>')


#: The icon each numbered step carries beside its number.
STEP_ICONS = {1: "location", 2: "movie", 3: "theatre", 4: "format", 5: "monitor"}


def step_header(number: int | str, title: str, help_text: str) -> None:
    """A section head. ``number`` is 1–5 for the wizard steps (numbered badge)
    or an icon name for the other sections (clock, calendar, mail…)."""
    if isinstance(number, int):
        badge = f'<div class="tr-step-num">{number}</div>'
    else:
        badge = f'<div class="tr-step-num ic">{icon(number, 15)}</div>'
    html(
        f"""<div class="tr-step-head">
          {badge}
          <div class="tr-step-text"><div class="tr-step-title">{e(title)}</div>
          <div class="tr-step-help">{e(help_text)}</div></div>
        </div>"""
    )


def step_pip(index: int, label: str, state: str) -> None:
    """One cell of the 1–5 progress rail. ``state`` is now · done · todo.

    ``done`` cells are rendered inside a *pick* container by the flow, so the
    rail doubles as a breadcrumb: clicking a completed step goes back to it
    with everything already chosen still chosen.
    """
    mark = "✓" if state == "done" else str(index)
    html(
        f'<div class="tr-step-pip {e(state)}">'
        f'<span class="n">{mark}</span><span class="l">{e(label)}</span></div>'
    )


def step_strip(steps: list[str], current: int, furthest: int) -> None:
    """The whole rail as one block (non-interactive; the flow draws the live one)."""
    cells = []
    for index, label in enumerate(steps, start=1):
        state = "now" if index == current else ("done" if index <= furthest else "todo")
        mark = "✓" if state == "done" else str(index)
        cells.append(
            f'<div class="tr-step-pip {state}">'
            f'<span class="n">{mark}</span><span class="l">{e(label)}</span></div>'
        )
    html(
        f'<div class="tr-steps">{"".join(cells)}</div>'
        f'<div class="tr-step-mobile">Step {current} of {len(steps)} — {e(steps[current - 1])}</div>'
    )


def summary_row(number: int, label: str, value: str) -> None:
    """A collapsed, already-answered step."""
    html(
        f"""<div class="tr-summary">
          <div class="n">✓</div>
          <div class="b"><div class="k">{number} · {e(label)}</div>
          <div class="v">{e(value)}</div></div>
        </div>"""
    )


def summary_strip(items: list[tuple[int, str, str]]) -> None:
    """Everything already answered, as one row of chips: (step, label, value)."""
    if not items:
        return
    chips = "".join(
        f'<div class="i"><span class="n">✓</span><span class="k">{n} · {e(label)}</span>'
        f'<span class="v" title="{escape(value, quote=True)}">{e(value)}</span></div>'
        for n, label, value in items
    )
    html(f'<div class="tr-summary-strip">{chips}</div>')


def flash(kind: str, message: str) -> None:
    """A message in the palette's own voice (success / warning / error / info).

    ``message`` may carry ``**bold**`` markdown; nothing else is interpreted.
    """
    glyph = {"success": "✓", "warning": "◷", "error": "!"}.get(kind, "●")
    parts = e(message).split("**")
    body = "".join(f"<b>{p}</b>" if i % 2 else p for i, p in enumerate(parts))
    html(f'<div class="tr-flash {e(kind)}"><span class="g">{glyph}</span><div>{body}</div></div>')


def status_line(kind: str, text: str) -> None:
    """A one-line fact with a glyph: ok · warn · bad · wait · info."""
    name = {"ok": "check", "warn": "warning", "bad": "error", "wait": "clock", "info": "radar"}.get(kind, "radar")
    html(f'<div class="tr-status {e(kind)}"><span class="g">{icon(name, 14)}</span><span>{e(text)}</span></div>')


def platform_selector(platforms, active_slug: str, theatre_count: int, city: str,
                      listings: tuple[str, str] = ("neutral", ""), coverage: str = "") -> None:
    """The platform lockups: the platform's own logo, never redrawn type.
    ``listings``: (css, text), how old what the pickers show is
    (``ui.catalogue_health.listings_age``). A fact read from the catalogue; no
    page has a connection to BookMyShow, so none says "Connected".
    ``coverage``: what is really checked, said instead of the count of every
    theatre ever seen."""
    css, text = listings
    age = (f'<span class="tr-pill {e(css)} connected">{CHECK_CIRCLE if css == "ok" else ""}{e(text)}</span>'
           if text else "")
    cards = []
    for p in platforms:
        if p.slug == "bookmyshow":
            known = coverage or (
                f"{city} · {theatre_count} theatres tracked"
                if theatre_count
                else f"{city} · theatres appear once a movie is synced"
            )
            live = " live" if p.slug == active_slug else ""
            cards.append(
                f"""<div class="tr-platform{live}">
                  <div class="row">
                    <img src="{brand_url('bookmyshow')}" alt="BookMyShow" loading="lazy" decoding="async">
                    {age}
                  </div>
                  <div class="meta">{PIN_GLYPH.format(size=15, color='#FF3355')}{e(known)}</div>
                </div>"""
            )
        elif p.slug == "district":
            cards.append(
                f"""<div class="tr-platform">
                  <div class="lockup"><img src="{brand_url('district')}" alt="District by Zomato" loading="lazy" decoding="async"
                    style="width:34px;height:34px;border-radius:9px;"><div class="name">District</div></div>
                  <div class="soon">Coming soon</div>
                </div>"""
            )
        elif p.slug == "pvr_inox":
            cards.append(
                f"""<div class="tr-platform">
                  <div class="lockup"><img src="{brand_url('pvr')}" alt="PVR Cinemas" loading="lazy" decoding="async"
                    style="height:36px;width:auto;opacity:.88;"><div class="name">Cinemas</div></div>
                  <div class="soon">Coming soon</div>
                </div>"""
            )
        # Anything else registered but not designed for is left off the shelf.
    html(f'<div class="tr-platforms">{"".join(cards)}</div>')


# ──────────────────────────────────────────────────────────────────────────
# Selectable tiles (rendered inside a `pick_` container with an overlay button)
# ──────────────────────────────────────────────────────────────────────────
def location_tile(name: str, sub: str, selected: bool, enabled: bool = True) -> None:
    if not enabled:
        html(
            f'<div class="tr-loc disabled">{PIN_GLYPH.format(size=18, color="#6E6E7A")}'
            f'<div class="n">{e(name)}</div><div class="s">Coming soon</div></div>'
        )
        return
    check = f'<div class="tr-check">{icon("check", 12, "#fff", "2.4")}</div>' if selected else ""
    pin = f'<div class="pin">{icon("location", 18, "#FF3355" if selected else "#8E8E98")}</div>'
    html(
        f'<div class="tr-loc{" selected" if selected else ""}">{check}{pin}'
        f'<div class="n">{e(name)}</div><div class="s">{e(sub)}</div></div>'
    )


def theatre_row(name: str, area: str, formats: list[str], selected: bool, abbr: str,
                featured: bool = False, coming: bool = False, unsure: bool = False) -> None:
    """The design's checkbox row: box · abbreviation tile · name / area · formats.

    Long names ("Sai Ranga70MM 4KLaser Dolby7.1 AirCooled") wrap; format
    badges sit on their own line and wrap too, so nothing leaves the card.
    ``coming`` marks a theatre being watched for release: its formats are the
    ones it is known to run, and the row says so.
    """
    shown = formats[:3]
    chips = "".join(f'<span class="tr-badge">{e(f)}</span>' for f in shown)
    if len(formats) > 3:
        chips += f'<span class="tr-badge muted">+{len(formats) - 3} more</span>'
    if not formats:
        chips = '<span class="tr-badge muted">formats not published yet</span>'
    if coming:
        chips = f'<span class="tr-badge soon">{UNCONFIRMED if unsure else "Coming soon"}</span>' + chips
    star = '<span class="tr-star" title="Featured theatre">★</span>' if featured else ""
    html(
        f"""<div class="tr-throw{' selected' if selected else ''}{' coming' if coming else ''}">
          <div class="box">{'✓' if selected else ''}</div>
          <div class="ab">{e(abbr)}</div>
          <div class="body">
            <div class="n">{e(name)}{star}</div>
            <div class="a">{e(area or 'Hyderabad')}</div>
            <div class="fmts">{chips}</div>
          </div>
        </div>"""
    )


#: A theatre the film was not seen at, while part of the film's listing is unread.
UNCONFIRMED = "Not confirmed yet"


def featured_tile(name: str, area: str, venue, selected: bool, *, released: bool, unsure: bool = False) -> None:
    """A premium quick-pick, in one of three states.

    *Released* — the movie is listed here now: green badge, its formats.
    *Coming soon* — ``venue`` is the theatre as the catalogue knows it from
    other films, but it hasn't listed this movie yet: grey badge, the formats
    it is known to run, and still selectable — picking it watches the theatre
    until BookMyShow releases tickets there. ``unsure``: part of this
    movie's listing has not been read, so the theatre may already have it —
    the tile says that instead of "coming soon".
    *Unknown* — ``venue`` is None: the catalogue has never seen the theatre,
    so there is nothing to watch; the tile says so and cannot be picked.
    """
    if venue is None:
        html(
            f"""<div class="tr-feat off">
              <div class="k"><span class="tr-badge muted">Not in catalogue</span></div>
              <div class="n">{e(name)}</div>
              <div class="a">{e(area)}</div>
              <div class="s">Not seen on BookMyShow {e(area and 'for any film yet')}</div>
            </div>"""
        )
        return
    check = f'<div class="tr-check">{icon("check", 12, "#fff", "2.4")}</div>' if selected else ""
    # Listed: the movie's own formats here. Not yet: the theatre's verified
    # premium screens — its capability — never BookMyShow's strings for other films.
    formats = list(venue.formats) if released else list(premium_formats(venue.code))
    if released:
        badge = '<span class="tr-badge live">Now listed</span>'
        sub = (" · ".join(formats[:2]) + (f" +{len(formats) - 2}" if len(formats) > 2 else "")
               if formats else "formats not published yet")
        note = ""
    else:
        badge = f'<span class="tr-badge soon">{UNCONFIRMED if unsure else "Coming soon"}</span>'
        sub = ("Premium screens: " + " · ".join(formats[:2]) + (f" +{len(formats) - 2}" if len(formats) > 2 else "")
               if formats else "Every format, as the theatre lists it")
        note = ('<div class="w">Not all of this movie\'s listing has been read, so it may already be on sale here. '
                'Watching works either way.</div>' if unsure else
                '<div class="w">We\'ll watch this theatre until BookMyShow releases tickets.</div>')
    html(
        f"""<div class="tr-feat{' selected' if selected else ''}{'' if released else ' soon'}">{check}
          <div class="k">{badge}</div>
          <div class="n" title="{escape(venue.name, quote=True)}">{e(name)}</div>
          <div class="a">{e(area or venue.area)}</div>
          <div class="s" title="{escape(sub, quote=True)}">{e(sub)}</div>
          {note}
        </div>"""
    )


def format_panel_head(name: str, area: str, badge: str = "", coming: bool = False,
                      expected: tuple[str, ...] | list[str] = (), when: str = "",
                      premium: tuple[str, ...] | list[str] = (), unsure: bool = False,
                      unknown: bool = False) -> None:
    """Two different facts, said apart. ``premium`` names the theatre's
    verified premium screens (its capability) for a theatre that has not
    listed the movie — offered to wait for. ``expected`` names the premium
    screens a listed theatre has that this movie is *not* listed in here —
    said, never offered. ``when`` is the dates the movie is listed here, or
    the date it is not, in words. ``unknown``: the movie is known to be here
    but its formats are not; ``unsure``: part of the movie's listing is
    unread, so "not listed" cannot be said."""
    badges = (f'<span class="tr-badge soon">{UNCONFIRMED if unsure else "Coming soon"}</span>' if coming else "") + (
        '<span class="tr-badge soon">Formats not read yet</span>' if unknown else "") + (
        f'<span class="tr-badge">{e(badge)}</span>' if badge else "")
    badge_html = f'<div class="b">{badges}</div>' if badges else ""
    lines = []
    if unknown:
        lines.append("This movie is listed here, but its formats haven't been read yet — "
                     + ("pick a screen to watch, or watch every format." if premium else "watching every format."))
        if premium:
            lines.append(f"Premium screens here: {' · '.join(premium)}.")
    elif coming:
        lines.append((f"Not confirmed for this movie{(' on ' + when) if when else ''}: part of its listing hasn't "
                      "been read — " if unsure else
                      f"Not listed for this movie{(' on ' + when) if when else ''} yet — ")
                     + ("pick a premium screen to wait for, or watch every format until it opens here."
                        if premium else "watching every format until it opens here."))
        if premium:
            lines.append(f"Premium screens here: {' · '.join(premium)}.")
    elif when:
        lines.append(f"Listed for this movie here {when}.")
    if expected:
        lines.append(f"Premium screens here: {' · '.join(expected)} — not yet listed for this movie here"
                     + (f" {when}" if when else "") + "; pick to watch.")
    note = "".join(f'<div class="w">{e(line)}</div>' for line in lines)
    html(
        f'<div class="tr-fmt-head"><div class="n">{e(name)}</div>'
        f'<div class="a">{e(area or "Hyderabad")}</div>{badge_html}{note}</div>'
    )


def choice_tile(label: str, sub: str, selected: bool) -> None:
    html(
        f'<div class="tr-interval choice{" selected" if selected else ""}">'
        f'<div class="lbl">{e(label)}</div><div class="unit">{e(sub)}</div></div>'
    )


def interval_tile(minutes: int, selected: bool) -> None:
    html(
        f'<div class="tr-interval{" selected" if selected else ""}">'
        f'<div class="num">{int(minutes)}</div><div class="unit">minute{"s" if int(minutes) != 1 else ""}</div></div>'
    )


def _poster(url: str, glyph: int, lazy: bool = True, title: str = "") -> str:
    """A film's poster, or the drawn placeholder when there is none or it may
    not be asked for (``platforms.access.image_url``). ``title``: what the
    theme writes over a poster that does not load."""
    if not (url := access.image_url(url)):
        return FILM_GLYPH.format(size=glyph)
    return f'<img src="{escape(url, quote=True)}" alt=""{" loading=\"lazy\" decoding=\"async\"" if lazy else ""}{f" data-t=\"{escape(title, quote=True)}\"" if title else ""}>'


def selected_movie_card(title: str, meta: str, poster_url: str = "") -> None:
    """A prominent card for the selected movie showing complete unclipped title."""
    art = _poster(poster_url, 28)
    meta_parts = meta.split(" · ") if meta else []
    chips = "".join(f'<span class="tr-badge">{e(m)}</span>' for m in meta_parts)
    html(
        f"""<div class="tr-selected-card">
          <div class="art">{art}</div>
          <div class="body">
            <div class="k"><span class="tr-pill ok">✓ Selected:</span></div>
            <div class="title">{e(title)}</div>
            <div class="meta">{chips}</div>
          </div>
        </div>"""
    )


def poster_tile(title: str, meta: str, selected: bool, poster_url: str = "",
                compact: bool = False, new: bool = False, language: str = "", upcoming: bool = False) -> None:
    """A film's tile. Without a poster it is a drawn card with the title and the
    language; a poster that does not load is covered by the same card."""
    art = _poster(poster_url, 22, title=title)
    drawn = art == FILM_GLYPH.format(size=22)
    shade = sum(map(ord, title)) % 5                        # the same film, the same colours
    art = (f'<div class="card" aria-hidden="true">{icon("movie", 20, "currentColor", "1.6")}<b>{e(title)}</b>'
           f'{f"<i>{e(language)}</i>" if language else ""}</div>') if drawn else art
    if new or upcoming:
        art += f'<span class="new{"" if new else " soon"}">{"NEW" if new else "UPCOMING"}</span>'
    check = f'<div class="tr-check">{icon("check", 12, "#fff", "2.4")}</div>' if selected else ""
    html(
        f"""<div class="tr-poster{' selected' if selected else ''}{' compact' if compact else ''}">
          <div class="art c{shade}">{art}{check}</div>
          <div class="body"><div class="t" title="{escape(title, quote=True)}">{e(title)}</div>
          <div class="m">{"".join(f"<span>{e(part)}</span>" for part in meta.split(" · "))}</div></div>
        </div>"""
    )


def catalogue_banner(status, message: str, when: str, count: int) -> None:
    """Say exactly why the movie grid looks the way it does.

    An empty grid and a refused request are different facts, and the user is
    told which one they are looking at — never "no movies" for a block.
    """
    kinds = {
        "OK": ("ok", "✓", "Catalogue loaded",
               f"{count} movie(s) from BookMyShow · catalogue last synced {when}"),
        "PARTIAL": ("warn", "!", "Catalogue details incomplete",
                    f"{count} movie(s) from BookMyShow. Last sync run {when}."),
        "EMPTY": ("warn", "◎", "No movies listed right now",
                  f"BookMyShow answered, and had nothing on for this city · checked {when}"),
        "BLOCKED": ("bad", "!", "Blocked: BookMyShow refuses our requests",
                    f"{count} saved movie(s). No catalogue sync and no monitor can check BookMyShow until the "
                    "owner allows requests again. This is <strong>not</strong> a &ldquo;no movies&rdquo; answer."),
        "PAUSED": ("warn", "◷", "Paused: BookMyShow asked us to wait",
                   f"{count} saved movie(s). Nothing is requested during the wait, by the sync or by monitors."),
        "ERROR": ("bad", "!", "Failed: the last catalogue sync did not work",
                  f"{count} saved movie(s). A network problem or an unreadable answer, not a 'no movies' answer."),
        "NEVER": ("", "◷", "Catalogue not built yet",
                  "The background sync hasn't run for this city yet."),
    }
    cls, glyph, title, default_sub = kinds.get(str(status), kinds["NEVER"])
    # `title` and `default_sub` are our own copy and are written as HTML;
    # `message` comes from an exception, so only that gets escaped.
    sub = f"{default_sub} {e(message)}" if (message and str(status) in ("PARTIAL", "BLOCKED", "PAUSED", "ERROR")) \
        else default_sub
    html(
        f"""<div class="tr-banner {cls}">
          <div class="g">{glyph}</div>
          <div><div class="t">{title}</div><div class="s">{sub}</div></div>
        </div>"""
    )


def notice(tone: str, title: str, text: str) -> None:
    """The catalogue banner's box with words of its own: ok · warn · bad · info."""
    glyph = {"ok": "✓", "warn": "!", "bad": "!"}.get(tone, "◷")
    html(f'<div class="tr-banner {tone if tone in ("ok", "warn", "bad") else ""}"><div class="g">{glyph}</div>'
         f'<div><div class="t">{e(title)}</div><div class="s">{e(text)}</div></div></div>')


# ──────────────────────────────────────────────────────────────────────────
# Phase — the one word the UI uses for a monitor
# ──────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Phase:
    key: str      # waiting · checking · available · not_released · sold_out · error · blocked · stale · stopped · expired
    label: str    # what the pill says
    css: str      # ok · warn · bad · neutral
    live: bool    # pulsing dot / spinner


#: A timestamp this far ahead of the clock is not believed (a clock or data
#: fault): it never stands for a fresh check.
FUTURE_TOLERANCE = timedelta(minutes=5)


def _believable(when: datetime | None, at: datetime) -> datetime | None:
    """A *success* time, or None when it is missing or in the future at all:
    a success that has not happened yet never stands for a check."""
    if when is None or when > at:
        return None
    return when


def last_successful_check(state: MonitorState, at: datetime | None = None) -> datetime | None:
    """When the worker last checked successfully — None when unknown, or when
    the recorded time is in the future. Records written before
    ``last_success_at`` existed only have ``last_check_at``, which was a
    success exactly when no failure has been counted since."""
    at = at or now_ist()
    if state.last_success_at is not None:
        return _believable(state.last_success_at, at)
    return _believable(state.last_check_at, at) if not state.consecutive_errors else None


def results_fresh(monitor: Monitor, state: MonitorState, at: datetime) -> bool:
    """Is the last *successful* answer recent enough to show as current?
    Within the watchdog's own limit (``monitor.watchdog.stale_after``). A
    recent failed attempt does not refresh an old successful answer."""
    from monitor.watchdog import stale_after

    success = last_successful_check(state, at)
    return success is not None and at - success <= stale_after(check_every(monitor, state))


def live_target_keys(monitor: Monitor, state: MonitorState, at: datetime | None = None) -> list[str]:
    """The targets whose tickets are on sale *now*, as far as is known: AVAILABLE
    on a running monitor whose last successful check is current. An old
    AVAILABLE is never live — no live count, banner or booking button."""
    at = at or now_ist()
    # The one decision: the same phase the card shows. Stopped, expired,
    # stale (any invalid or future time included) and failing monitors are
    # never "available", so nothing anywhere advertises their tickets.
    if phase_for(monitor, state, at=at).key != "available":
        return []
    return [key for key, ts in state.targets.items() if _on_sale(monitor, state, ts, at)]


def _on_sale(monitor: Monitor, state: MonitorState, ts, at: datetime) -> bool:
    """Tickets, said for this very screen by the last check, and recently.
    When a later check failed or could not say, they were on sale and may be
    gone: that is shown as last seen, not as on sale."""
    key = next((k for k, held in state.targets.items() if held is ts), "")
    return ts.availability is Availability.AVAILABLE and evidence.answer(monitor, state, key, at).on_sale_now


def _clock(moment: datetime | None, at: datetime) -> str:
    return "" if moment is None else fmt_time(moment) if at - moment < timedelta(hours=12) else fmt_datetime(moment)


def answer_note(monitor: Monitor, state: MonitorState, key: str, at: datetime | None = None) -> str:
    """What a screen's answer is worth, and how old it is, in a few words."""
    at = at or now_ist()
    known = evidence.answer(monitor, state, key, at)
    held = state.targets.get(key)
    listed = held is not None and held.availability in (Availability.SOLD_OUT, Availability.NOT_BOOKABLE)
    seen, read = _clock(known.seen_at, at), _clock(known.read_at, at)
    return {
        evidence.Answer.LIVE: f"as of {seen}",
        evidence.Answer.EMPTY: f"confirmed at {seen}: not listed in any version",
        evidence.Answer.CACHED: f"{'as' if listed else 'not seen as'} of {seen}" + (
            f"; the film's other versions were read since {read}" if known.seen_at != known.read_at else "") + (
            "" if not known.old_list else f"; versions listed at {_clock(known.listed_at, at)}, a newer one may exist"
            if known.listed_at else "; a newer version may exist"),
        evidence.Answer.PARTIAL: f"last answer {seen}; the checks since were partial" if seen else
                                 "not known yet: only part was read",
        evidence.Answer.FAILED: f"last answer {seen}; the last check failed" if seen else
                                "not known: no check got an answer yet",
        evidence.Answer.STALE: f"out of date: last answer {seen}",
        evidence.Answer.UNKNOWN: "not known yet",
    }[known.kind]


def checks_overdue(monitor: Monitor, state: MonitorState, at: datetime) -> bool:
    """Has the worker gone quiet on this running monitor?

    True when there has been a check but none — successful or not — within
    the watchdog's own limit (``monitor.watchdog.stale_after``: the larger of
    20 minutes and three intervals, the same rule the watchdog and the
    handover supervisor alert on); when a check time is in the future; or,
    with no failures to explain it, when the last successful check is
    missing, in the future or that old. A monitor never checked is
    "waiting", not overdue; failing checks are ERROR / BLOCKED (the worker is
    still running and saying why)."""
    from monitor.watchdog import stale_after

    if state.last_check_at is None:
        return False
    if state.last_check_at - at > FUTURE_TOLERANCE:
        return True                                        # not a real check time
    if at - state.last_check_at > stale_after(check_every(monitor, state)):
        return True                                        # the worker stopped reporting
    if state.consecutive_errors:
        return False                                       # checks run and fail: ERROR says so
    return not results_fresh(monitor, state, at)


def phase_for(monitor: Monitor, state: MonitorState, *, at: datetime | None = None) -> Phase:
    """Single decision point for a monitor's current phase."""
    at = at or now_ist()
    if monitor.is_paused:
        return Phase("paused", "PAUSED", "neutral", False)
    if monitor.status is MonitorStatus.STOPPED:
        return Phase("stopped", "STOPPED", "neutral", False)
    if monitor.status is MonitorStatus.EXPIRED or monitor.is_expired(at):
        return Phase("expired", "EXPIRED", "warn", False)
    if monitor.on_engine:
        if state.engine.get("state") == "rejected":
            return Phase("problem", "NOT MONITORED", "bad", False)
        if state.engine.get("online") is False:
            # Whatever was last seen: nothing looks now, and that comes first.
            return Phase("offline", "ENGINE OFFLINE", "bad", False)
    held = state.held_at(at)
    if held and not (results_fresh(monitor, state, at)
                     and any(_on_sale(monitor, state, ts, at) for ts in state.targets.values())):
        # Due and not asked: neither waiting for a worker nor delayed by one.
        return Phase("blocked", "BLOCKED", "bad", True) if held == HELD_REFUSED else Phase(
            "held", "PAUSED" if held == HELD_PAUSED else "ON HOLD", "warn", True)
    if checks_overdue(monitor, state, at):
        # Whatever the last check said — even tickets on sale — is old news
        # now: it must not read as a live, healthy watch.
        return Phase("stale", "CHECKS DELAYED", "warn", False)
    availabilities = [ts.availability for ts in state.targets.values()]
    fresh = results_fresh(monitor, state, at)
    if fresh and any(_on_sale(monitor, state, ts, at) for ts in state.targets.values()):
        return Phase("available", "TICKETS AVAILABLE", "ok", True)
    if state.consecutive_errors:
        if state.is_blocked:
            return Phase("blocked", "BLOCKED", "bad", True)
        if state.is_partial:
            return Phase("partial", "PARTLY CHECKED", "warn", True)
        return Phase("error", "ERROR", "bad", True)
    if state.last_check_at is None:
        if monitor.problem:
            return Phase("problem", "PROBLEM OCCURRED", "bad", False)
        return Phase("waiting", "WAITING FOR FIRST CHECK", "warn", True)
    if fresh and availabilities and all(a is Availability.SOLD_OUT for a in availabilities):
        # The engine's source says "unavailable", which may also be "not opened".
        return Phase("sold_out", "TICKETS UNAVAILABLE" if monitor.on_engine else "SOLD OUT", "warn", True)
    if monitor.on_engine and fresh and availabilities and all(
            a in (Availability.SHOW_NOT_AVAILABLE, Availability.THEATRE_NOT_AVAILABLE) for a in availabilities):
        return Phase("not_found", "SHOW NOT FOUND", "neutral", True)
    return Phase("not_released", "MONITORING ACTIVE", "ok", True)


def hold_text(monitor: Monitor, state: MonitorState, at: datetime) -> tuple[str, str] | None:
    """(title, why) while requests are held and this monitor is not checked."""
    held = state.held_at(at)
    if not held:
        return None
    name = _pname(monitor)
    since = f" since {fmt_datetime(state.held_since)}" if state.held_since else ""
    checked = "No check has run yet" if state.last_check_at is None else (
        f"Last check {fmt_datetime(state.last_check_at)}")
    unknown = "This is not a \"no tickets\" answer: availability is unknown."
    if held == HELD_REFUSED:
        return (f"{name} refuses TicketRadar's requests",
                f"Checks have stopped{since}, so no ticket email can come either. {checked}. {unknown}")
    if held == HELD_PAUSED:
        return (f"{name} asked TicketRadar to wait",
                f"Checks go on after {fmt_datetime(state.held_until)}. {checked}. {unknown}")
    return (f"Requests to {name} are on hold",
            f"Checks have stopped{since}, until the owner has looked at why. {checked}. {unknown}")


def _pname(monitor: Monitor) -> str:
    """The platform a monitor watches, by name — 'BookMyShow' for every
    monitor created so far."""
    return platform_name(monitor.movie.platform)


def status_for(monitor: Monitor, state: MonitorState) -> str:
    """Which card the monitor should render as."""
    key = phase_for(monitor, state).key
    if key in ("stopped", "expired"):
        return key
    if key == "paused":
        return "stopped"
    if key == "available":
        return "live"
    if key in ("error", "blocked"):
        return "error"
    return "active"


def problems_for(monitor: Monitor, state: MonitorState, *, at: datetime | None = None) -> list[tuple[str, str]]:
    """Every genuine failure the system knows about, as (title, cause).

    Empty means nothing is wrong. This is the single source for the red
    PROBLEM OCCURRED state, so the rail, My Monitors and the pill agree.
    """
    at = at or now_ist()
    out: list[tuple[str, str]] = []
    if not monitor.is_running(at):
        return out
    if monitor.problem and state.check_count == 0:
        title = {
            "FIRST_CHECK_NOT_STARTED": "The first check could not be started",
            "RETRY_FAILED": "Retry could not be started",
        }.get(str(monitor.problem.get("kind", "")), "Monitoring problem")
        when = fmt_time(_parse(monitor.problem.get("at")))
        out.append((title, f"{monitor.problem.get('message', '')} (at {when})"))
    elif monitor.on_engine and state.engine.get("state") == "rejected":
        out.append(("The engine does not check this monitor", state.last_error or "Its settings are not usable."))
        return out
    elif monitor.on_engine and state.engine.get("online") is False:
        out.append(("The monitoring engine is offline",
                    "It has stopped reporting, so nothing is checked. The monitor is saved and goes on when the engine does."))
    elif (state.last_check_at is None and not state.held_at(at) and monitor.first_check_requested_at
          and monitor.on_engine and at - monitor.first_check_requested_at > FIRST_CHECK_GRACE):
        out.append(("No first check yet", f"It was asked for at {fmt_time(monitor.first_check_requested_at)}. The engine looks "
                    "for new monitors every two or three minutes; see Settings, Monitoring engine."))
    elif (state.last_check_at is None and not state.held_at(at) and monitor.first_check_requested_at
          and at - monitor.first_check_requested_at > FIRST_CHECK_GRACE):
        out.append(("The worker hasn't picked this monitor up",
                    f"A check was requested at {fmt_time(monitor.first_check_requested_at)} but no run "
                    "has reported back. GitHub may be queueing the run; if this persists, the "
                    "workflow itself failed — open the repository's Actions tab."))
    if state.held_at(at) in (HELD_REFUSED, HELD_STOPPED):
        out.append(hold_text(monitor, state, at))
    elif state.consecutive_errors and not state.is_partial:          # read in part: the card says so itself
        if state.is_blocked:
            out.append((f"{_pname(monitor)} blocked the request",
                        f"{state.last_error or 'Bot check refused the request.'} — "
                        f"{state.consecutive_errors} failed attempt(s); last good check "
                        f"{fmt_time(last_successful_check(state, at))}. Not a 'no tickets' answer."))
        else:
            out.append((f"Couldn't reach {_pname(monitor)}",
                        f"{state.last_error or 'Network error.'} — {state.consecutive_errors} failed "
                        f"attempt(s); last good check {fmt_time(last_successful_check(state, at))}."))
    if state.last_email_error:
        out.append(("Email could not be sent",
                    f"{state.last_email_error} — the alert is retried on every check until it goes out."))
    if not monitor.targets:
        out.append(("Invalid monitor configuration", "This monitor has no theatre/format to watch."))
    return out


def _parse(value):
    from config.timezone import parse_iso

    return parse_iso(value) if isinstance(value, str) else value


def problem_card(problems: list[tuple[str, str]]) -> None:
    """The readable explanation behind PROBLEM OCCURRED."""
    items = "".join(
        f'<div class="box" style="margin-top:10px;"><div style="color:#fff;font-weight:600;font-size:13px;">{e(title)}</div>'
        f'<div style="margin-top:4px;">{e(cause)}</div></div>'
        for title, cause in problems
    )
    html(
        f"""<div class="tr-state error" style="padding:18px;">
          <div class="icon">!</div>
          <div class="h" style="font-size:16px;margin-top:12px;">Problem occurred</div>
          <div class="p">What actually went wrong, most recent first.</div>
          {items}
          <div style="font-size:11.5px;color:#8E8E98;margin-top:14px;">
            Fix the cause, then press Retry now. The monitor itself is saved and is not lost.</div>
        </div>"""
    )


def next_check_text(monitor: Monitor, state: MonitorState, at: datetime) -> tuple[str, str]:
    """(value, css) for the "Next check" metric. Never pretends to be exact."""
    if held := state.held_at(at):
        return (f"after {fmt_time(state.held_until)}", "amber") if held == HELD_PAUSED else ("stopped", "bad")
    if state.is_blocked:
        return "stopped", "bad"
    if monitor.on_engine and state.engine.get("online") is False:
        return "when the engine is back", "amber"           # no countdown to a check nobody will make
    next_at = state.next_check_at(check_every(monitor, state))
    if monitor.on_engine and next_at is not None:
        return _engine_due(monitor, state, at, next_at)
    if next_at is None:
        requested = monitor.first_check_requested_at
        if monitor.problem:
            return "not started", "bad"
        if requested is None:
            return "on next scheduled run", "soft"
        if at - requested > FIRST_CHECK_GRACE:
            return "waiting on schedule", "amber"
        return "any moment now", "amber"
    if checks_overdue(monitor, state, at):
        return "overdue", "amber"
    if max(next_at, at) >= monitor.monitor_until:
        return "none — it ends first", "soft"
    remaining = (next_at - at).total_seconds()
    if remaining > 0:
        return fmt_countdown(remaining), "mono"
    return "any moment now", "mono"


def _engine_due(monitor: Monitor, state: MonitorState, at: datetime, counted: datetime) -> tuple[str, str]:
    """When the engine asks next: a time it says itself, not a countdown to
    one this page worked out. A check that is late is said to be late."""
    from monitor import engine

    due = _parse(state.engine.get("next_at")) or counted
    if max(due, at) >= monitor.monitor_until:
        return "none — it ends first", "soft"
    if due > at:
        return f"about {fmt_time(due)}", ""
    return ("due now", "") if at - due <= engine.DUE_GRACE else ("due, waiting for the engine", "amber")


def pace_metrics(monitor: Monitor, state: MonitorState, *, wide: bool = True) -> str:
    """"Requested interval" and "Current interval", always both for a monitor
    of the engine, and the reason while they differ."""
    from monitor import engine

    p = engine.pace(monitor, state)
    why = ". ".join(x for x in (p.why, p.more) if x)
    line = (f'<div class="tr-metric {"wide" if wide else "span2"}"><div class="k">{"Reason" if p.why else "Note"}</div>'
            f'<div class="v soft{" amber" if p.tone == "amber" else ""}">{e(why)}</div></div>') if why else ""
    return (f'<div class="tr-metric pace" title="What you chose"><div class="k">Requested interval</div><div class="v">{e(engine.minutes(p.chosen))}</div></div>'
            f'<div class="tr-metric next" title="What the engine does now"><div class="k">Current interval</div>'
            f'<div class="v {p.tone}">{e(engine.minutes(p.now))}</div></div>{line}')


# ──────────────────────────────────────────────────────────────────────────
# Monitor cards
# ──────────────────────────────────────────────────────────────────────────
def thumb(poster_url: str, small: bool = False) -> str:
    return f'<div class="tr-thumb{" sm" if small else ""}">{_poster(poster_url, 13, lazy=False)}</div>'


def still_watching(monitor: Monitor, state: MonitorState) -> str:
    """What a monitor that found tickets goes on doing, named only from what
    it watches: other theatres when it has some without tickets yet, other
    formats when only those are left, else new showtimes at the same place."""
    live = {k for k, ts in state.targets.items() if ts.availability is Availability.AVAILABLE}
    here = {t.venue_code for t in monitor.targets if t.key in live}
    waiting = [t for t in monitor.targets if t.key not in live]
    theatres = {t.venue_code for t in waiting} - here
    if theatres:
        return f"Still watching your other theatre{'s' if len(theatres) != 1 else ''}"
    if waiting:
        return f"Still watching your other format{'s' if len(waiting) != 1 else ''}"
    return "Still checking for new showtimes"


def _note(monitor: Monitor, state: MonitorState, phase: Phase, at: datetime) -> str:
    checks = f"checked {state.success_count} time{'s' if state.success_count != 1 else ''}"
    if phase.key in ("blocked", "held") and (held := hold_text(monitor, state, at)):
        return (f'<div class="tr-note {phase.css}"><span style="color:{"#FF6B85" if phase.css == "bad" else "#FFB020"};'
                f'font-size:14px;">!</span><div><div class="t">{e(held[0])}</div>'
                f'<div class="s">{e(held[1])}</div></div></div>')
    if monitor.on_engine and phase.key in ("problem", "offline"):
        title, cause = (problems_for(monitor, state, at=at) or [(phase.label.capitalize(), "")])[0]
        return ('<div class="tr-note bad"><span style="color:#FF6B85;font-size:14px;">!</span>'
                f'<div><div class="t">{e(title)}</div><div class="s">{e(cause)}</div></div></div>')
    if monitor.on_engine and phase.key == "not_found":
        return ('<div class="tr-note"><span class="tr-spin"></span>'
                '<div><div class="t">Show not found yet</div>'
                f'<div class="s">The theatre lists no show like the one you watch. You\'ll be emailed when it does · {e(checks)}</div></div></div>')
    if monitor.on_engine and phase.key == "sold_out":
        return ('<div class="tr-note warn"><span class="tr-spin amber"></span>'
                '<div><div class="t">Tickets unavailable — watching for them to open</div>'
                f'<div class="s">You\'ll be emailed when a seat category can be booked · {e(checks)}</div></div></div>')
    if phase.key == "problem":
        return ('<div class="tr-note bad"><span style="color:#FF6B85;font-size:14px;">!</span>'
                '<div><div class="t">The first check never started</div>'
                '<div class="s">Open PROBLEM OCCURRED below for the reason, then Retry.</div></div></div>')
    if phase.key == "waiting":
        requested = monitor.first_check_requested_at
        if requested is None:
            sub = "It'll be picked up on the next scheduled run."
        elif at - requested > FIRST_CHECK_GRACE:
            sub = (f"Requested at {fmt_time(requested)} — not picked up yet; the scheduled "
                   "worker will catch it.")
        else:
            sub = f"First check requested at {fmt_time(requested)}."
        return (f'<div class="tr-note warn"><span class="tr-spin amber"></span>'
                f'<div><div class="t">Waiting for first check…</div><div class="s">{e(sub)}</div></div></div>')
    if phase.key == "stale":
        last = last_successful_check(state, at)
        return ('<div class="tr-note warn"><span style="color:#FFB020;font-size:14px;">!</span>'
                '<div><div class="t">Checks are delayed</div>'
                f'<div class="s">No check has reported in on schedule · last successful check '
                f"{e(fmt_datetime(last) if last else 'none yet')}</div></div></div>")
    if phase.key == "blocked":
        return ('<div class="tr-note bad"><span style="color:#FF6B85;font-size:14px;">!</span>'
                f'<div><div class="t">{e(_pname(monitor))} refused the check</div>'
                f'<div class="s">Bot check, not a "no tickets" answer · last good check '
                f"{e(fmt_time(last_successful_check(state, at)))} · not asked again for now</div></div></div>")
    if phase.key == "partial":
        return ('<div class="tr-note warn"><span class="tr-spin amber"></span>'
                f'<div><div class="t">{e(_pname(monitor))} answered in part</div>'
                f'<div class="s">No tickets in the part that was read; the film\'s other listings are read as the request '
                f'limit allows, so this is not a "no tickets" answer · last complete check '
                f"{e(fmt_time(last_successful_check(state, at)))}</div></div></div>")
    if phase.key == "error":
        return ('<div class="tr-note bad"><span style="color:#FF6B85;font-size:14px;">!</span>'
                f'<div><div class="t">Couldn\'t check {e(_pname(monitor))}</div>'
                f'<div class="s">Connection problem, not a "no tickets" answer · last good check '
                f"{e(fmt_time(last_successful_check(state, at)))}</div></div></div>")
    if phase.key == "available":
        return ('<div class="tr-note ok"><span class="tr-dot ok live"></span>'
                '<div><div class="t">Tickets found</div>'
                f'<div class="s">{e(still_watching(monitor, state))} · {e(checks)}</div></div></div>')
    if phase.key == "sold_out":
        return ('<div class="tr-note warn"><span class="tr-spin amber"></span>'
                '<div><div class="t">Sold out — watching for a reopen</div>'
                f'<div class="s">You\'ll be emailed if seats come back · {e(checks)}</div></div></div>')
    return ('<div class="tr-note"><span class="tr-spin"></span>'
            '<div><div class="t">Checking for tickets…</div>'
            f'<div class="s">None seen so far · {e(checks)}</div></div></div>')


def active_monitor_card(monitor: Monitor, state: MonitorState, *, at: datetime | None = None,
                        pace: int | None = None) -> None:
    """The rail's status card.

    Shows the configured interval, the last *successful* check, the next
    expected one and the current phase as separate facts. They are not the
    same thing, and conflating them is how a UI ends up implying a check
    happened when the backend never ran.
    """
    at = at or now_ist()
    phase = phase_for(monitor, state, at=at)
    next_value, next_class = next_check_text(monitor, state, at)
    card_class = {"waiting": " waiting", "stale": " waiting", "held": " waiting", "error": " bad", "blocked": " bad",
                  "problem": " bad", "offline": " bad"}.get(phase.key, "")
    dates = monitor.date_range_label
    every = (pace_metrics(monitor, state) if monitor.on_engine else
             f'<div class="tr-metric pace"{chr(32) + "title=" + chr(34) + f"You chose every {monitor.interval_minutes} minutes. BookMyShow limits requests." + chr(34) if pace else ""}>'
             f'<div class="k">{"About every" if pace else "Every"}</div><div class="v{" amber" if pace else ""}">'
             f'{(shown := pace or check_every(monitor, state))} minute{"s" if shown != 1 else ""}</div></div>')
    dates_metric = (
        f'<div class="tr-metric wide dates"><div class="k">Show dates</div><div class="v">{e(dates)}</div></div>'
        if dates else ""
    )
    checked = (
        f"{state.success_count} of {state.check_count}" if state.check_count != state.success_count
        else str(state.check_count)
    )

    html(
        f"""<div class="tr-monitor{card_class}">
          <div class="head">
            {thumb(monitor.movie.poster_url)}
            <div style="min-width:0;">
              <div class="title">{e(monitor.movie.title)}</div>
              {language_line(monitor.movie.language)}
              <div class="where">{e(_pname(monitor))} · {e(monitor.movie.city)}</div>
              <div style="margin-top:10px;"><span class="tr-pill {phase.css}">{e(phase.label)}</span></div>
            </div>
          </div>
          <div class="tr-metrics">
            <div class="tr-metric" title="When a check last had a valid answer"><div class="k">Last successful check</div>
              <div class="v{' amber' if phase.key == 'stale' else ''}">{e(fmt_time(last_successful_check(state, at)))}</div></div>
            <div class="tr-metric next"><div class="k">Next check</div>
              <div class="v {next_class}">{e(next_value)}</div></div>
            {every}
            <div class="tr-metric done" title="One for each theatre and date that was asked"><div class="k">{"Cinema checks" if monitor.on_engine else "Checks run"}</div>
              <div class="v">{e(checked)}</div></div>
            <div class="tr-metric wide until"><div class="k">Monitoring until</div>
              <div class="v">{e(fmt_datetime(monitor.monitor_until))}</div></div>
            {dates_metric}
          </div>
          {_note(monitor, state, phase, at)}
        </div>"""
    )


#: What the engine's source really says, where its word is not the usual one.
ENGINE_WORDS = {Availability.SOLD_OUT: "Unavailable", Availability.SHOW_NOT_AVAILABLE: "Show not found"}


def target_row_markup(monitor: Monitor, state: MonitorState, target, finished: str = "") -> str:
    """One theatre/format row. ``finished`` is 'stopped' / 'expired' / ''."""
    ts = state.targets.get(target.key)
    availability = ts.availability if ts else Availability.UNKNOWN
    label, cls, glyph = AVAILABILITY_UI.get(availability, ("Watching", "", "◌"))
    if monitor.on_engine:
        label = ENGINE_WORDS.get(availability, label)
    stale_live = (not finished and availability is Availability.AVAILABLE
                  and target.key not in live_target_keys(monitor, state))

    if finished:
        # A stopped or expired monitor is not watching anything — and does not
        # advertise tickets, whatever its last answer was.
        word = {"expired": "Expired", "paused": "Paused"}.get(finished, "Stopped")
        last = label.lower() if ts else "never checked"
        sub = f"{target.fmt} · last answer {last}" if availability is Availability.AVAILABLE \
            else f"{target.fmt} · {last}"
        right = (f'<div class="r warn">◷ {word}</div>' if finished == "expired"
                 else f'<div class="r">■ {word}</div>')
        row_cls = ""
    elif stale_live:
        # Tickets were seen, but not by a check recent enough to stand now.
        last = evidence.seen_at(state, ts)
        sub = f"{target.fmt} · last seen available {fmt_time(last) if last else '—'} · not current"
        right = '<div class="r warn">◷ Not current</div>'
        row_cls = ""
    elif availability is Availability.AVAILABLE:
        times = ts.time_labels if ts else []
        sub = f"{target.fmt} · {len(times)} showtime{'s' if len(times) != 1 else ''}"
        right = f'<div class="r ok">✓ {e(label)}</div>'
        row_cls = " ok"
    elif availability is Availability.UNKNOWN:
        sub = f"{target.fmt} · {'not checked yet' if state.held_at(now_ist()) else 'waiting for first check'}" \
            if state.last_check_at is None \
            else f"{target.fmt} · {answer_note(monitor, state, target.key)}"
        right = '<div class="r"><span class="tr-spin grey"></span>Watching</div>'
        row_cls = ""
    elif availability is Availability.THEATRE_NOT_AVAILABLE:
        sub = f"{target.fmt} · {answer_note(monitor, state, target.key)}"
        right = '<div class="r"><span class="tr-spin grey"></span>Watching</div>'
        row_cls = ""
    elif availability in (Availability.SHOW_NOT_AVAILABLE, Availability.NOT_BOOKABLE):
        sub = f"{target.fmt} · {label.lower()} · {answer_note(monitor, state, target.key)}"
        right = '<div class="r"><span class="tr-spin grey"></span>Watching</div>'
        row_cls = ""
    else:
        sub = f"{target.fmt} · {label.lower()} · {answer_note(monitor, state, target.key)}"
        right = f'<div class="r {cls}">{e(glyph)} {e(label)}</div>'
        row_cls = f" {cls}" if cls else ""
    if "tr-spin" in right and state.held_at(now_ist()):
        right = '<div class="r">■ Not checked now</div>'      # nothing is being watched while requests are held

    if monitor.on_engine and not finished and len({t.venue_code for t in monitor.targets}) > 1 and "heard" in state.engine:
        heard = _parse((state.engine["heard"] or {}).get(target.venue_code) or None)      # this theatre's own last answer
        sub += f" · answered {fmt_time(heard)}" if heard else " · no answer yet"
    return (
        f'<div class="tr-row{row_cls}">'
        f'<div class="body"><div class="n">{e(target.venue_name)}</div><div class="s">{e(sub)}</div></div>'
        f'{right}</div>'
    )


def target_rows(monitor: Monitor, state: MonitorState) -> None:
    """Per-theatre status. One theatre going live never mutes the others."""
    html(f'<div class="tr-eyebrow" style="margin-bottom:9px;">Theatres ({len(monitor.targets)})</div>')
    finished = phase_for(monitor, state).key if not monitor.is_running() else ""
    for target in monitor.targets:
        html(target_row_markup(monitor, state, target, finished))


#: The short word the My Monitors pills use for each phase.
PILL_LABEL = {
    "paused": "PAUSED", "offline": "ENGINE OFFLINE", "not_found": "SHOW NOT FOUND",
    "available": "AVAILABLE", "sold_out": "SOLD OUT", "stopped": "STOPPED", "expired": "EXPIRED",
    "problem": "PROBLEM", "blocked": "BLOCKED", "error": "ERROR", "waiting": "WAITING",
    "not_released": "ACTIVE", "stale": "DELAYED", "partial": "PARTLY CHECKED", "held": "ON HOLD",
}
#: One plain sentence per status, shown on hover of the pill and the Status
#: cell. Beginner-friendly; nothing about how the check is made.
PILL_HELP = {
    "paused": "You paused this monitor. Resume it to go on with what it already knows.",
    "offline": "The monitoring engine has stopped reporting. Nothing is checked until it is back.",
    "not_found": "The theatre answered, and lists no show like the one you watch. You are emailed when it does.",
    "available": "Tickets are on sale at one or more of your targets. You have been emailed.",
    "sold_out": "Shows are listed but every seat is taken. We keep checking.",
    "stopped": "You stopped this monitor. Extend it to start checking again.",
    "expired": "The end time you set has passed. Extend it to keep watching.",
    "problem": "Something needs your attention — open PROBLEM OCCURRED on the card.",
    "blocked": "BookMyShow refuses the checks. TicketRadar does not ask again for now.",
    "held": "Checks are on hold for now. Availability is unknown until they go on.",
    "error": "The last check failed. We retry automatically.",
    "partial": "The last check read part of this film's listings. The rest is asked for again at the next check.",
    "waiting": "Saved. The first check runs within a minute or two.",
    "not_released": "Being checked on schedule. You are emailed the moment tickets open.",
    "stale": "No check has reported in on schedule. The last result may be out of date.",
}


def pill_text(monitor: Monitor, phase: Phase) -> str:
    """The pill's word. The engine's source says "unavailable", never why."""
    if monitor.on_engine and phase.key == "sold_out":
        return "UNAVAILABLE"
    if phase.key == "problem":
        return phase.label if monitor.on_engine else PILL_LABEL["problem"]
    return PILL_LABEL.get(phase.key, phase.label)


def category_pill(monitor: Monitor) -> str:
    """The category watch's pill — which seat categories, and at which show
    when one was chosen. Empty for an ordinary monitor."""
    if not monitor.is_category_watch:
        return ""
    label = monitor.category_label + (f" · {monitor.show_time}" if monitor.show_time else "")
    return (f'<span class="tr-pill warn" title="Category watch: emailed when one of these seat categories '
            f'opens up">{e(label.upper())}</span>')


#: Checks this much further apart than the interval are said to be.
PACE_SLACK = 1.2


def pace_pill(monitor: Monitor, pace: int | None = None) -> str:
    """How often it is checked: the chosen interval, or ``pace`` when the
    checks really were further apart."""
    if pace:
        return (f'<span class="tr-pill warn" title="You chose every {monitor.interval_minutes} minutes. The checks so far '
                f'were about {pace} minutes apart.">ABOUT EVERY {pace} MIN</span>')
    return (f'<span class="tr-pill neutral" title="How often this monitor checks {e(_pname(monitor))}, '
            f'as long as BookMyShow answers">EVERY {monitor.interval_minutes} MIN</span>')


def monitor_card(monitor: Monitor, state: MonitorState, *, at: datetime | None = None, pace: int | None = None) -> None:
    """One monitor as a single scannable card, for My Monitors.

    Everything the user asked to know is here as a labelled fact, and every
    timestamp comes from the worker's state — the card never implies a check
    happened that the worker did not report.
    """
    at = at or now_ist()
    phase = phase_for(monitor, state, at=at)
    finished = phase.key if not monitor.is_running(at) else ""
    tone = {"available": "ok", "sold_out": "warn", "waiting": "warn", "expired": "warn", "held": "warn",
            "problem": "bad", "blocked": "bad", "error": "bad", "partial": "warn", "stopped": "muted",
            "paused": "muted", "offline": "bad"}.get(phase.key, "ok")
    next_value, next_class = next_check_text(monitor, state, at) if not finished else ("—", "soft")

    venues = dedupe_names([t.venue_name for t in monitor.targets])
    formats = dedupe_names([t.fmt for t in monitor.targets])
    dates = monitor.date_range_label or "Any date on sale"
    checked = (
        f"{state.success_count} of {state.check_count}" if state.check_count != state.success_count
        else str(state.check_count)
    )
    rows = "".join(target_row_markup(monitor, state, t, finished) for t in monitor.targets)

    if finished == "paused":
        note = ('<div class="tr-note"><span style="color:#C9C9D2;">❚❚</span>'
                f'<div><div class="t">Paused</div><div class="s">Since {e(fmt_datetime(monitor.paused_at))}. Nothing is checked '
                'and nothing is mailed. What opened meanwhile is mailed after you resume.</div></div></div>')
    elif finished == "stopped":
        note = ('<div class="tr-note"><span style="color:#C9C9D2;">■</span>'
                f'<div><div class="t">Monitoring stopped</div><div class="s">You stopped this alert at '
                f'{e(fmt_time(monitor.stopped_at))}. We are no longer checking {e(_pname(monitor))}.</div></div></div>')
    elif finished == "expired":
        note = ('<div class="tr-note warn"><span style="color:#E8B25C;">◷</span>'
                '<div><div class="t">Monitoring expired</div><div class="s">This alert stopped on its own '
                'at the end time you set. Nothing went wrong.</div></div></div>')
    else:
        note = _note(monitor, state, phase, at)

    html(
        f"""<div class="tr-mcard {tone}">
          <div class="top">
            {thumb(monitor.movie.poster_url)}
            <div class="info">
              <div class="pills"><span class="tr-pill {phase.css} lg" title="{e(PILL_HELP.get(phase.key, ''))}">{'<span class="tr-dot ok live"></span>' if phase.key == 'available' else ''}{e(pill_text(monitor, phase))}</span>
                {pace_pill(monitor, None if finished else pace) if not monitor.on_engine else engine_pace_pill(monitor, state, bool(finished))}
                <span class="tr-pill neutral" title="Each theatre × format is watched on its own">{len(monitor.targets)} TARGET{'S' if len(monitor.targets) != 1 else ''}</span>{category_pill(monitor)}</div>
              <div class="title">{e(monitor.movie.title)}</div>
              {language_line(monitor.movie.language)}
              <div class="where">{e(_pname(monitor))} · {e(monitor.movie.city)}
                · created {e(fmt_datetime(monitor.created_at))}</div>
            </div>
          </div>
          <div class="grid">
            <div class="tr-metric span2"><div class="k">Theatre{'s' if len(venues) != 1 else ''}</div>
              <div class="v soft">{e(', '.join(venues))}</div></div>
            <div class="tr-metric span2"><div class="k">Format{'s' if len(formats) != 1 else ''}</div>
              <div class="v soft">{e(' · '.join(formats))}</div></div>
            <div class="tr-metric"><div class="k">Show dates</div><div class="v soft">{e(dates)}</div></div>
            <div class="tr-metric" title="The monitor stops itself after this time"><div class="k">Monitoring until</div>
              <div class="v soft">{e(fmt_datetime(monitor.monitor_until))}</div></div>
            <div class="tr-metric" title="When a check last had a valid answer"><div class="k">Last successful check</div>
              <div class="v{' amber' if phase.key == 'stale' else ''}">{e(fmt_time(last_successful_check(state, at)))}</div></div>
            <div class="tr-metric" title="When the next check is due"><div class="k">Next check</div>
              <div class="v {next_class}">{e(next_value)}</div></div>
            {pace_metrics(monitor, state, wide=False) if monitor.on_engine and not finished else ""}
            <div class="tr-metric" title="Successful checks of all checks so far, one for each theatre and date"><div class="k">{"Cinema checks" if monitor.on_engine else "Checks run"}</div><div class="v">{e(checked)}</div></div>
            <div class="tr-metric" title="{e(PILL_HELP.get(phase.key, ''))}"><div class="k">Status</div>
              <div class="v soft">{e(phase.label.capitalize())}</div></div>
          </div>
          <div class="targets">{rows}</div>
          {note}
        </div>"""
    )


def language_line(language: str) -> str:
    """The language row of the film a monitor watches — "English", "Telugu".

    BookMyShow lists a film once per language, each with its own events and
    theatres, so which row is being watched is part of the monitor's
    identity. Shown under the title, from the stored ``MovieRef.language``;
    an empty language renders nothing rather than a guess.
    """
    if not language:
        return ""
    return f'<div class="lang">{icon("movie", 12)}<span>{e(language)}</span></div>'


def dedupe_names(values: list[str]) -> list[str]:
    seen: list[str] = []
    for v in values:
        if v and v not in seen:
            seen.append(v)
    return seen


def safe_href(url: str, platform: str) -> str:
    """``url`` when it is the platform's own https page, else "". Every link
    the cards draw goes through here, as every link in an email already does
    (``notifications.email._safe_url``): a stored value that is not one —
    ``javascript:``, another site — is drawn as plain text (audit SEC-08c)."""
    return url if url and is_platform_url(url, platform) else ""


def _chip(label: str, url: str) -> str:
    if url:
        return (f'<a class="tr-chip" href="{escape(url, quote=True)}" target="_blank" '
                f'rel="noopener">{e(label)} ↗</a>')
    return f'<span class="tr-chip">{e(label)}</span>'


def engine_pace_pill(monitor: Monitor, state: MonitorState, finished: bool) -> str:
    """How often the engine really checks it, and why that is not what was
    chosen: its high-priority window, or a quota."""
    from monitor.engine import chosen as asked_for, slower_because

    real, chosen = check_every(monitor, state), asked_for(monitor, state)
    if finished or real == chosen:
        return f'<span class="tr-pill neutral" title="How often the engine checks this monitor">EVERY {chosen} MIN</span>'
    if why := slower_because(monitor, state):
        return (f'<span class="tr-pill warn" title="You chose every {chosen} minutes. Slowed down to stay within the {e(why)}.">'
                f'{chosen} MIN CHOSEN · {real} MIN NOW</span>')
    if state.engine.get("high_priority"):
        return (f'<span class="tr-pill ok" title="You chose every {chosen} minutes. In the hours before a chosen show it is checked more often.">'
                f'{chosen} MIN CHOSEN · {real} MIN BEFORE THE SHOW</span>')
    return f'<span class="tr-pill neutral" title="Another monitor of the same theatre and date shares its checks">EVERY {real} MIN</span>'


def email_status(monitor: Monitor, state: MonitorState, ts) -> tuple[str, str]:
    """What happened to the alert for a live target: (label, colour).

    Sent, failed and being retried, or pending — read from the state the
    worker wrote."""
    if monitor.on_engine:
        mail = state.engine.get("mail") if isinstance(state.engine.get("mail"), dict) else {}
        when = fmt_time(_parse(mail.get("at"))) if mail.get("at") else ""
        return {"accepted": (f"✓ Email accepted for delivery · {when}", "#3ED598"),
                "retry": ("◷ Email delayed · tried again by itself", "#E8B25C"),
                "failed": ("✗ Email failed", "#FF8A8A"),
                "uncertain": ("? Email not confirmed · look in your inbox", "#E8B25C")}.get(
                    str(mail.get("status") or ""), ("◷ Email pending", "#E8B25C"))
    if ts is not None and ts.notified_at:
        return f"✓ Email sent · {fmt_time(ts.notified_at)}", "#3ED598"
    if state.last_email_error:
        return "✗ Email failed · retried on the next check", "#FF8A8A"
    return "◷ Email pending", "#E8B25C"


def live_card(monitor: Monitor, state: MonitorState, target_key: str) -> None:
    """The loudest thing on screen when a theatre goes bookable."""
    target = monitor.target(target_key)
    ts = state.targets.get(target_key)
    if target is None or ts is None:
        return

    platform = monitor.movie.platform
    links = {label: safe_href(url, platform) for label, url in ts.time_links}
    booking_url = safe_href(ts.booking_url, platform)
    chips = "".join(_chip(t, links.get(t, booking_url)) for t in ts.time_labels) or (
        f'<span class="tr-chip" style="font-weight:400;color:#8E8E98;">See {e(_pname(monitor))} for times</span>'
    )
    booked = (
        f'<a class="tr-book" href="{escape(booking_url, quote=True)}" target="_blank" '
        f'rel="noopener">BOOK ON {e(_pname(monitor).upper())} ↗</a>'
        if booking_url
        else f'<span class="tr-chip" style="text-align:center;">Open {e(_pname(monitor))} to book</span>'
    )
    dates = list(ts.date_codes) or ([ts.date_code] if ts.date_code else [])
    date_block = (
        f'<div><div class="tr-eyebrow">{"Dates" if len(dates) > 1 else "Date"}</div>'
        f'<div class="date">{e(describe_date_codes(dates) if len(dates) > 1 else fmt_date_code(dates[0]))}</div></div>'
        if dates
        else ""
    )
    others = sum(1 for t in monitor.targets if t.key != target_key)
    keep = (
        f'<span class="tr-chip" style="font-weight:600;color:#C9C9D2;padding:18px 22px;border-radius:13px;">'
        f'Keep monitoring {others} other{"s" if others != 1 else ""}</span>'
        if others and monitor.is_running() else ""
    )

    mail_label, mail_colour = email_status(monitor, state, ts)
    html(
        f"""<div class="tr-live">
          <div class="top">
            <div>
              <span class="tr-pill ok" style="font-family:'JetBrains Mono',monospace;letter-spacing:.2em;padding:6px 12px;">
                <span class="tr-dot ok live"></span>{e(monitor.category_label.upper() + " AVAILABLE") if monitor.is_category_watch else "TICKETS ARE LIVE"}</span>
              <h2>{e(monitor.movie.title)}</h2>
              <div class="where">{e(target.venue_name)} · {e(target.fmt)} · {e(target.area or monitor.movie.city)}</div>
            </div>
            <div class="detected">
              <div class="tr-eyebrow">Detected at</div>
              <div class="v">{e(fmt_time(ts.since))}</div>
              <div style="font-size:12px;color:{mail_colour};margin-top:6px;">{e(mail_label)}</div>
            </div>
          </div>
          <div class="split">
            {date_block}
            <div><div class="tr-eyebrow">Showtimes found</div>
              <div class="tr-chips">{chips}</div></div>
          </div>
          <div class="actions">{booked}{keep}</div>
          <div class="foot">
            <span>Found on check #{state.success_count}</span>
            <span>Chosen interval: {monitor.interval_minutes} min</span>
            <span>Monitor live until {e(fmt_datetime(monitor.monitor_until))}</span>
          </div>
        </div>"""
    )


# ──────────────────────────────────────────────────────────────────────────
# The four resting states
# ──────────────────────────────────────────────────────────────────────────
def stopped_card(monitor: Monitor, state: MonitorState) -> None:
    html(
        f"""<div class="tr-state stopped">
          <div class="icon">■</div>
          <div class="h">Monitoring stopped</div>
          <div class="p">You stopped this alert at {e(fmt_time(monitor.stopped_at))}.
            We are no longer checking {e(_pname(monitor))}.</div>
          <div class="box">{e(monitor.movie.title)}<br>
            {len(monitor.targets)} theatre{'s' if len(monitor.targets) != 1 else ''} ·
            {state.success_count} check{'s' if state.success_count != 1 else ''} run</div>
        </div>"""
    )


def expired_card(monitor: Monitor, state: MonitorState) -> None:
    found = any(ts.availability is Availability.AVAILABLE for ts in state.targets.values())
    html(
        f"""<div class="tr-state expired">
          <div class="icon">◷</div>
          <div class="h">Monitoring expired</div>
          <div class="p">This alert stopped on its own at the end time you set. Nothing went wrong.</div>
          <div class="box">Ended {e(fmt_datetime(monitor.monitor_until))}<br>
            {'Tickets were detected before it ended' if found else 'No release detected'}</div>
        </div>"""
    )


def error_card(state: MonitorState, interval_minutes: int) -> None:
    """The one card that must never read as 'no tickets'."""
    next_at = state.next_check_at(interval_minutes)
    attempts = state.consecutive_errors
    again = e(fmt_time(next_at)) if next_at else "the next scheduled run"
    after = ("The monitor is kept. BookMyShow is not asked again for now."
             if state.is_blocked else "The monitor keeps running. We retry automatically.")
    title = "BookMyShow refused the check" if state.is_blocked else "Couldn't check BookMyShow"
    why = (
        "BookMyShow's bot check turned the request away — not a “no tickets” answer."
        if state.is_blocked
        else "This is a connection problem on our side — not a “no tickets” answer."
    )
    html(
        f"""<div class="tr-state error">
          <div class="icon">!</div>
          <div class="h">{e(title)}</div>
          <div class="p">{e(why)}</div>
          <div class="box">Last successful check<br>
            <span style="color:#fff;font-weight:600;font-size:13px;">
              {e(fmt_time(last_successful_check(state))) if last_successful_check(state) else 'none yet'}</span><br>
            {attempts} failed attempt{'s' if attempts != 1 else ''}{'' if state.is_blocked else f" · retrying around {again}"}</div>
          <div style="font-size:11.5px;color:#8E8E98;margin-top:14px;">
            {after}</div>
        </div>"""
    )


def empty_card(message: str = "Set an alert and we'll watch BookMyShow for you — quietly, in the background.",
               title: str = "No active monitors") -> None:
    html(
        f"""<div class="tr-state empty">
          <div class="ring">◎</div>
          <div class="h">{e(title)}</div>
          <div class="p">{e(message)}</div>
        </div>"""
    )


def history_rows(history: list[dict], limit: int = 3,
                 languages: dict[str, str] | None = None) -> None:
    """``languages`` maps monitor id -> language, for records written before
    history stored one. A record with neither shows the title alone."""
    kind_style = {
        "TICKETS_LIVE": ("ok", "Tickets found"),
        "NEW_SHOWTIME": ("ok", "New showtime"),
        "STOPPED": ("neutral", "Stopped manually"),
        "EXPIRED": ("warn", "Expired"),
        "ERROR": ("bad", "Check failed"),
        "CREATED": ("neutral", "Monitor created"),
        "EMAIL": ("warn", "Email not confirmed"),
        "MAILED": ("ok", "Email accepted"),
        "PAUSED": ("neutral", "Paused"),
        "RESUMED": ("neutral", "Resumed"),
        "EDITED": ("neutral", "Edited"),
        "MOVED": ("neutral", "Moved to the engine"),
    }
    for item in history[:limit]:
        css, label = kind_style.get(item.get("kind", ""), ("neutral", item.get("kind", "")))
        when = item.get("at", "")
        stamp = ""
        try:
            stamp = datetime.fromisoformat(when).strftime("%d %b · %I:%M %p").lstrip("0") if when else ""
        except ValueError:
            stamp = ""
        targets = (item.get("message", "") if item.get("kind") in ("EMAIL", "MAILED") else
                   " · ".join(item.get("targets", [])[:2]) or item.get("message", ""))
        language = item.get("language") or (languages or {}).get(item.get("monitor_id", ""), "")
        title = e(item.get("movie", "Monitor")) + (f' <span class="lang">· {e(language)}</span>' if language else "")
        html(
            f"""<div class="tr-history {css}">
              {thumb(item.get('poster_url', ''), small=True)}
              <div class="body">
                <div class="t">{title}</div>
                <div class="s">{e(targets)}</div>
                <div class="k"><span class="tr-pill {css}">{e(label)}</span><span class="when">{e(stamp)}</span></div>
              </div>
            </div>"""
        )


__all__ = [
    "AVAILABILITY_UI",
    "FIRST_CHECK_GRACE",
    "describe_date_codes",
    "Phase",
    "active_monitor_card",
    "asset_uri",
    "brand_url",
    "catalogue_banner",
    "choice_tile",
    "clean_html",
    "e",
    "empty_card",
    "error_card",
    "expired_card",
    "featured_tile",
    "flash",
    "format_panel_head",
    "hero",
    "history_rows",
    "html",
    "icon",
    "interval_tile",
    "language_line",
    "live_card",
    "location_tile",
    "logo",
    "monitor_card",
    "next_check_text",
    "phase_for",
    "problem_card",
    "problems_for",
    "platform_selector",
    "poster_tile",
    "rule",
    "scroll_to_top",
    "status_for",
    "status_line",
    "step_header",
    "step_pip",
    "step_strip",
    "stopped_card",
    "summary_row",
    "summary_strip",
    "target_row_markup",
    "target_rows",
    "theatre_row",
    "thumb",
]
