"""History as a person reads it: a day, what happened on it, and to which film.

Everything is drawn from the records already stored; none is changed or left
out. Two things only are put together: the alert and the email that carried it
stay two events, but the same event of one monitor repeated on one day is one
line that says how often, with each time under it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import streamlit as st

from config.timezone import fmt_time, now_ist, parse_iso
from ui import components as C
from ui import design

#: kind -> (filters it belongs to, colour, icon, what happened)
KINDS: dict[str, tuple[tuple[str, ...], str, str, str]] = {
    "TICKETS_LIVE": (("tickets",), "ok", "ticket", "Tickets found"),
    "NEW_SHOWTIME": (("new",), "ok", "clock", "New showtime"),
    "MAILED": (("email",), "ok", "mail", "Email sent"),
    "EMAIL": (("email", "errors"), "warn", "mail", "Email not confirmed"),
    "CREATED": (("started",), "accent", "radar", "Monitoring started"),
    "RESUMED": (("started",), "accent", "radar", "Monitoring resumed"),
    "PAUSED": (("stopped",), "", "clock", "Monitoring paused"),
    "STOPPED": (("stopped",), "", "check", "Monitoring stopped"),
    "EXPIRED": (("stopped",), "", "calendar", "Monitoring ended"),
    "EDITED": ((), "", "filter", "Monitor changed"),
    "MOVED": ((), "", "radar", "Monitor changed"),
    "ERROR": (("errors",), "bad", "warning", "A check failed"),
}
REOPENED = (("reopened", "tickets"), "ok", "ticket", "Back on sale")
FILTERS = {"all": "All", "tickets": "Tickets detected", "new": "New showtimes", "reopened": "Reopened", "email": "Email sent",
           "started": "Monitoring started", "stopped": "Monitoring stopped", "errors": "Errors"}
FILTER_KEY = "history_filter"
SHOWN_KEY, PAGE = "history_shown", 20
ACCEPTED = "Email accepted for delivery"


@dataclass
class Event:
    at: datetime | None
    kind: tuple[tuple[str, ...], str, str, str]
    movie: str
    language: str
    poster_url: str
    text: str
    times: list[datetime] = field(default_factory=list)


def _text(item: dict[str, Any]) -> str:
    """The cinema and what was found there, without what the line says already."""
    kind, message = str(item.get("kind") or ""), " ".join(str(item.get("message") or "").split())
    targets = [str(t) for t in item.get("targets") or [] if str(t).strip()]
    if kind in ("MAILED", "EMAIL"):
        return message.removeprefix(ACCEPTED).lstrip(" —-.") or " · ".join(targets[:2])
    if kind in ("TICKETS_LIVE", "NEW_SHOWTIME", "ERROR"):
        return " · ".join(targets[:3]) or message
    if kind in ("EDITED", "MOVED"):
        return message
    return " · ".join(targets[:3]) + (f" and {len(targets) - 3} more" if len(targets) > 3 else "")


def events(history: list[dict[str, Any]], languages: dict[str, str] | None = None, posters: dict[str, str] | None = None) -> list[Event]:
    """Newest first. The same event of one monitor on one day is one event."""
    out: list[Event] = []
    known: dict[tuple, Event] = {}
    for item in history:
        kind = str(item.get("kind") or "")
        about = REOPENED if kind == "TICKETS_LIVE" and "back on sale" in str(item.get("message") or "").lower() else KINDS.get(
            kind, ((), "", "radar", kind.replace("_", " ").capitalize() or "Event"))
        at, text = parse_iso(item.get("at")) if isinstance(item.get("at"), str) else None, _text(item)
        same = (item.get("monitor_id"), about[3], text, at.date() if at else None)
        if same in known and at is not None:
            known[same].times.append(at)
            continue
        event = Event(at, about, str(item.get("movie") or "Monitor"), str(item.get("language") or (languages or {}).get(str(item.get("monitor_id") or ""), "")),
                      str(item.get("poster_url") or (posters or {}).get(str(item.get("monitor_id") or "")) or ""), text, [at] if at else [])
        known[same] = event
        out.append(event)
    return sorted(out, key=lambda ev: ev.at.timestamp() if ev.at else 0.0, reverse=True)


def day_name(at: datetime | None, now: datetime) -> tuple[str, str]:
    if at is None:
        return "Date not known", ""
    days = (now.date() - at.date()).days
    full = f"{at:%A}, {at.day} {at:%B}" + (f" {at.year}" if at.year != now.year else "")
    return ("Today", full) if days == 0 else ("Yesterday", full) if days == 1 else (full, "")


def markup(found: list[Event], now: datetime) -> str:
    out, day = "", None
    for ev in found:
        head = day_name(ev.at, now)
        if head != day:
            out += ("</div>" if day is not None else "") + f'<div class="tr-tl-day">{C.e(head[0])}{f"<span>{C.e(head[1])}</span>" if head[1] else ""}</div><div class="tr-tl">'
            day = head
        _, tone, glyph, what = ev.kind
        more = ""
        if len(ev.times) > 1:
            more = (f'<details><summary>{len(ev.times)} times this day</summary>'
                    + "".join(f"<div>{C.e(fmt_time(t))}</div>" for t in ev.times) + "</details>")
        title = C.e(ev.movie) + (f' <span class="lang">· {C.e(ev.language)}</span>' if ev.language else "")
        out += (f'<div class="ev {tone}"><div class="ic">{C.icon(glyph, 18)}</div>{C.thumb(ev.poster_url, small=True)}'
                f'<div class="b"><div class="w">{C.e(what)}</div><div class="t">{title}</div>{f"""<div class="d">{C.e(ev.text)}</div>""" if ev.text else ""}{more}</div>'
                f'<div class="at">{C.e(fmt_time(ev.at) if ev.at else "")}</div></div>')
    return out + ("</div>" if day is not None else "")


def _more() -> None:
    st.session_state[SHOWN_KEY] = int(st.session_state.get(SHOWN_KEY) or PAGE) + PAGE


def draw(history: list[dict[str, Any]], languages: dict[str, str], posters: dict[str, str] | None = None) -> None:
    found = events(history, languages, posters)
    counts = {name: sum(1 for ev in found if name in ev.kind[0]) for name in FILTERS if name != "all"}
    chosen = design.tabs(FILTER_KEY, FILTERS, "all", counts=counts)
    some = [ev for ev in found if chosen == "all" or chosen in ev.kind[0]]
    if not some:
        design.nothing("clock", "Nothing of this kind yet", "Other events are under All.")
        return
    shown = max(PAGE, int(st.session_state.get(SHOWN_KEY) or 0))
    C.html(markup(some[:shown], now_ist()))
    if len(some) > shown:
        st.button(f"Show {min(PAGE, len(some) - shown)} more", key="history_more", use_container_width=True, icon=":material/expand_more:", on_click=_more)


__all__ = ["FILTERS", "FILTER_KEY", "Event", "day_name", "draw", "events", "markup"]
