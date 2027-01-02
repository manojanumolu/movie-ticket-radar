"""Engine Control: how the monitoring engine is, and what only its owner does.

The administrator's page, and nobody else's. ``app.main`` draws it only for an
account whose Firebase record carries the ``admin`` claim; ``page`` asks again
before it reads anything; and every action behind it is refused to anybody
else by the store or the dispatcher that carries it out, whatever a browser
sends. Nothing here starts a stopped engine, clears a refusal or goes round a
quota, and no key, address or person is shown.
"""

from __future__ import annotations

from typing import Any

import streamlit as st

from config.timezone import now_ist
from monitor import engine
from monitor import state as state_store
from monitor.models import describe_date_codes
from ui import catalogue_view as cv
from ui import components as C
from ui import design, engine_panel as panel

TAB_KEY = "control_tab"
TABS = {"overview": "Overview", "performance": "Performance", "catalogue": "Catalogue", "theatres": "Theatres", "watchdog": "Watchdog and diagnostics"}


def wants_history() -> bool:
    """The theatres' tab says which cinema an email was about: that is in the
    account's history."""
    return st.session_state.get(TAB_KEY) == "theatres"


def page(monitors: list, states: dict[str, Any], history: list[dict] | None, settings: dict[str, Any], *, admin: bool, mirror: bool, notify, older) -> None:
    """``older`` draws the card of the job before the engine, for a website
    without one."""
    if not admin:
        return
    design.page_head("Engine Control", "How the monitoring engine is doing, and what only you can change.")
    if not engine.enabled():
        older()
        return
    status, slug = st.session_state.get(cv.STATUS_KEY), st.session_state.get("location") or "hyderabad"
    chosen = design.tabs(TAB_KEY, TABS, "overview", fresh=True)
    if chosen == "overview":
        overview(status, monitors)
    elif chosen == "performance":
        performance(status, monitors)
    elif chosen == "catalogue":
        panel.catalogue_card(status, settings, slug=slug, is_admin=True, notify=notify, mirror=mirror)
    elif chosen == "theatres":
        panel.theatres(status, monitors, states, history or [], slug=slug, is_admin=True, notify=notify)
    else:
        watchdog(status)


def overview(status, monitors: list) -> None:
    at = now_ist()
    with st.container(border=True, key="trcard_engine"):
        C.html(panel.markup(status, monitors, at, panel.health(status)))
        if status is not None:
            failed = status.raw.get("last_failure") if isinstance(status.raw.get("last_failure"), dict) else {}
            if failed:
                C.status_line("info", f"Last failed request, {panel._when(failed.get('at'))}: {failed.get('venue')} "
                              f"{describe_date_codes([str(failed.get('date') or '')])}, {failed.get('why')}")
            if status.raw.get("failing"):
                C.status_line("bad", f"Runs are failing now: {str(status.raw['failing'])[:160]}")
    with st.container(border=True, key="trcard_mail"):
        C.step_header("mail", "Your alert emails on their way", "Empty is good: every alert so far has been handed to Google.")
        try:
            waiting = state_store.load_open_mail()
        except Exception as exc:  # noqa: BLE001 - an extra line, never a broken page
            print(f"[engine] open emails not read ({type(exc).__name__})", flush=True)
            C.status_line("info", "The waiting emails could not be read just now.")
        else:
            if not waiting:
                C.status_line("ok", "None is waiting.")
            for mail in waiting:
                C.status_line("wait", f"Email {'being sent' if mail.get('status') == 'sending' else 'not sent yet'}: {mail.get('line') or 'an alert'}"
                              + (f" ({mail.get('error')})" if mail.get("error") else ""))
    with st.expander("What these words mean", icon=":material/info:"):
        C.html('<div class="tr-diag">' + "".join(f"<div><span>{C.e(k)}</span><b>{C.e(v)}</b></div>" for k, v in panel.MEANINGS) + "</div>")


def performance(status, monitors: list) -> None:
    if status is None:
        design.nothing("radar", "Nothing measured yet", "The engine has not reported so far.")
        return
    with st.container(border=True, key="trcard_pace"):
        C.step_header("clock", "Pace", "What was chosen, what is kept now, and why.")
        kind, sentence = panel.why_pace(status)
        if sentence:
            C.status_line(kind, sentence)
        C.html(f'{panel.CSS}<div class="tr-eng"><div class="facts" style="margin-top:0">{panel.meters(status)}</div></div>')
        if status.groups:
            panel.pace_table(status)
            st.caption("One request answers every monitor of the same theatre and date.")
    with st.container(border=True, key="trcard_cost"):
        C.step_header("radar", "Budget and forecast", "Measured apart from estimated.")
        C.html(panel.CSS + "".join(panel._diag(title, rows) for title, rows in panel.diagnostic_rows(status)[1:]))


def watchdog(status) -> None:
    with st.container(border=True, key="trcard_watchdog"):
        C.step_header("monitor", "Watchdog", "A GitHub job looks at the engine's health from outside. It asks no cinema anything.")
        panel.watchdog_card(status)
    with st.container(border=True, key="trcard_diag"):
        C.step_header("radar", "Diagnostics", "The engine's own numbers, as it last wrote them.")
        panel.diagnostics(status)
    with st.expander("When something is wrong", icon=":material/help:"):
        C.html('<div class="tr-diag">' + "".join(f"<div><span>{C.e(k)}</span><b>{C.e(v)}</b></div>" for k, v in TROUBLE) + "</div>")


TROUBLE = (
    ("No heartbeat for minutes", "The engine's trigger in Apps Script has stopped or its daily time is used up. The watchdog mails you once, and once more when it is back."),
    ("Heartbeat, but no answers", "The engine runs and the cinemas don't answer. It tries again by itself, with longer and longer waits."),
    ("BookMyShow refuses requests", "Every check has stopped and stays stopped until you decide. Nothing on this website goes round it."),
    ("Slower than chosen", "The day's budget is being shared out. Fewer days or a longer interval give the chosen pace back."),
    ("Email not confirmed", "Google did not say whether it took the email. What was found is in History and on the monitor."),
)

__all__ = ["TABS", "TAB_KEY", "page", "wants_history"]
