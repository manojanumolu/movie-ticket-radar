"""How the monitoring engine is, on the page (``monitor.engine``).

Two sizes of one truth: a strip on Home, and the whole of it in Settings.
"Alive" and "getting answers" are two lines, because they are two things: an
engine that runs every minute and checks nothing is not monitoring.
Nothing is drawn while the engine is not switched on.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import streamlit as st

from config.timezone import fmt_datetime, fmt_time, now_ist, parse_iso
from monitor import engine, policy
from monitor import state as state_store
from monitor.engine import EngineStatus
from monitor.models import Monitor, describe_date_codes
from ui import components as C

CSS = """<style>
.tr-eng{border:1px solid rgba(255,255,255,.08);border-radius:16px;padding:16px 18px;background:rgba(255,255,255,.02);margin:2px 0 14px;}
.tr-eng .top{display:flex;gap:12px;align-items:flex-start;flex-wrap:wrap;}
.tr-eng .top .txt{flex:1;min-width:200px;}
.tr-eng .h{font-weight:700;color:#F2F2F4;font-size:15px;}
.tr-eng .s{color:#B0B0BA;font-size:13px;line-height:1.5;margin-top:3px;}
.tr-eng .facts{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px 18px;margin-top:14px;}
.tr-eng .k{font-size:11px;letter-spacing:.06em;text-transform:uppercase;color:#8E8E98;}
.tr-eng .v{font-size:14px;color:#F2F2F4;margin-top:3px;}
.tr-eng .v.amber{color:#FFB020;}
.tr-eng .bar{height:5px;border-radius:5px;background:rgba(255,255,255,.08);margin-top:7px;overflow:hidden;}
.tr-eng .bar i{display:block;height:100%;border-radius:5px;background:#3ED598;}
.tr-eng .bar i.amber{background:#FFB020;} .tr-eng .bar i.bad{background:#FF6B85;}
.tr-eng table{width:100%;border-collapse:collapse;font-size:13px;}
.tr-eng th{text-align:left;color:#8E8E98;font-weight:500;padding:6px 10px 6px 0;}
.tr-eng td{padding:7px 10px 7px 0;color:#D8D8DE;border-top:1px solid rgba(255,255,255,.06);vertical-align:top;}
.tr-eng .scroll{overflow-x:auto;}
</style>"""
_CSS = {"ok": "ok", "warn": "warn", "bad": "bad", "info": "neutral"}


def _when(value: Any) -> str:
    moment = parse_iso(value) if isinstance(value, str) else value
    if not isinstance(moment, datetime):
        return "never"
    return fmt_time(moment) if (now_ist() - moment).total_seconds() < 12 * 3600 else fmt_datetime(moment)


def _number(quota: dict[str, Any], key: str) -> float:
    value = quota.get(key)
    return float(value) if type(value) in (int, float) and value >= 0 else 0.0


def _meter(label: str, used: float, target: float, text: str) -> str:
    share = min(1.0, used / target) if target else 0.0
    css = "bad" if share >= 1 else "amber" if share >= 0.8 else ""
    return (f'<div><div class="k">{C.e(label)}</div><div class="v">{C.e(text)}</div>'
            f'<div class="bar"><i class="{css}" style="width:{share * 100:.0f}%"></i></div></div>')


def meters(status: EngineStatus) -> str:
    """The last 24 hours against what the engine lets itself use."""
    q = status.quota
    fetches, runtime = _number(q, "fetches"), _number(q, "runtime_s")
    limit, left = _number(q, "mail_limit"), _number(q, "mail_left")
    return "".join([
        _meter("Requests, 24 h", fetches, _number(q, "fetch_target"), f"{fetches:,.0f} of {_number(q, 'fetch_target'):,.0f}"),
        _meter("Runtime, 24 h", runtime, _number(q, "runtime_target_s"), f"{runtime / 60:.0f} of {_number(q, 'runtime_target_s') / 60:.0f} min"),
        _meter("Emails today", max(0.0, limit - left), max(1.0, limit - _number(q, "mail_reserve")),
               f"{left:.0f} left, {_number(q, 'mail_reserve'):.0f} kept for warnings")])


def markup(status: EngineStatus | None, monitors: list[Monitor], at: datetime) -> str:
    mine = [m for m in monitors if m.on_engine and m.is_running(at)]
    tone, title, text = engine.headline(status, len(mine), at)
    facts = ""
    if status is not None:
        rows = [("Last heartbeat", _when(status.heartbeat), not status.online(at)),
                ("Last valid answer", _when(status.last_ok_check), bool(mine) and tone != "ok"),
                ("Running monitors", str(len(mine)), False)]
        facts = '<div class="facts">' + "".join(
            f'<div><div class="k">{C.e(k)}</div><div class="v{" amber" if warn else ""}">{C.e(v)}</div></div>'
            for k, v, warn in rows) + meters(status) + "</div>"
    pill = {"ok": "ONLINE", "info": "ONLINE", "warn": "ATTENTION", "bad": "NOT CHECKING"}[tone]
    return (f'{CSS}<div class="tr-eng" data-tone="{tone}"><div class="top"><div class="txt"><div class="h">{C.e(title)}</div>'
            f'<div class="s">{C.e(text)}</div></div><span class="tr-pill {_CSS[tone]}">{pill}</span></div>{facts}</div>')


def strip(status: EngineStatus | None, monitors: list[Monitor]) -> None:
    if engine.enabled():
        C.rule("Monitoring engine")
        C.html(markup(status, monitors, now_ist()))


def _table(head: list[str], rows: list[list[str]]) -> None:
    C.html(f'{CSS}<div class="tr-eng scroll"><table><tr>{"".join(f"<th>{C.e(h)}</th>" for h in head)}</tr>'
           + "".join("<tr>" + "".join(f"<td>{C.e(c)}</td>" for c in row) + "</tr>" for row in rows) + "</table></div>")


GROUP_STATE = {"ok": "Answering", "waiting": "Waiting for the first check", "unavailable": "Not answering", "unreadable": "Answer cannot be read",
               "refused": "Refused", "rate_limited": "Asked to wait", "not_authorised": "Not asked yet", "unverified": "Not asked yet"}
CATALOGUE_STATE = {"complete": "complete", "partial": "partly read", "failed": "failed; the last good one is kept",
                   "running": "running now", "never": "not run yet", "off": "switched off"}


def details(status: EngineStatus | None, monitors: list[Monitor], *, is_admin: bool, notify) -> None:
    """The Settings card."""
    if not engine.enabled():
        return
    at = now_ist()
    with st.container(border=True, key="trcard_engine"):
        C.step_header("radar", "Monitoring engine", "What checks your monitors, and how it is doing.")
        C.html(markup(status, monitors, at))
        if status is not None:
            q = status.quota
            if _number(q, "step") > 0:
                C.status_line("wait", "Checks are slowed down to stay within the daily "
                              + ("request" if q.get("reason") == "requests" else "runtime")
                              + " budget. Monitors in their high-priority hours are slowed down last.")
            if status.groups:
                _table(["Theatre and date", "Last answer", "Every", "State"], [
                    [f"{(status.venues.get(str(g.get('venue'))) or {}).get('name') or g.get('venue')} · {describe_date_codes([str(g.get('date') or '')])}",
                     _when(g.get("last_ok")),
                     f"{g.get('effective_minutes')} min" + (" (high priority)" if g.get("high_priority") else "")
                     + (f", wanted {g.get('wanted_minutes')}" if g.get("effective_minutes") != g.get("wanted_minutes") else ""),
                     GROUP_STATE.get(str(g.get("state")), str(g.get("state"))) + (f": {g.get('why')}" if g.get("why") else "")]
                    for g in sorted(status.groups.values(), key=lambda g: (str(g.get("date")), str(g.get("venue"))))])
                st.caption("One request answers every monitor of the same theatre and date.")
            cat = status.catalogue
            C.status_line("ok" if cat.get("state") == "complete" else "wait",
                          f"Catalogue of the supported theatres: {CATALOGUE_STATE.get(str(cat.get('state')), 'unknown')}"
                          f" ({cat.get('read') or 0} of {cat.get('wanted') or 0} read) · last complete {_when(cat.get('complete_at'))}. "
                          "Runs at 12 AM, 6 AM, 12 PM and 6 PM. It is not a list of every film in the city.")
            if not status.raw.get("alarm"):
                C.status_line("wait", "No outside alarm is set up. If the engine stops altogether, nobody is told.")
        try:
            waiting = state_store.load_open_mail()
        except Exception as exc:  # noqa: BLE001 - an extra line, never a broken page
            print(f"[engine] open emails not read ({type(exc).__name__})", flush=True)
            waiting = []
        for mail in waiting:
            C.status_line("wait", f"Email {'being sent' if mail.get('status') == 'sending' else 'not sent yet'}: {mail.get('line') or 'an alert'}"
                          + (f" ({mail.get('error')})" if mail.get("error") else ""))
        theatres(status, is_admin=is_admin, notify=notify)


def theatres(status: EngineStatus | None, *, is_admin: bool, notify) -> None:
    added = added_venues()
    known = engine.venues(added)
    with st.expander(f"Theatres the engine can check ({len(known)})", icon=":material/monitoring:"):
        _table(["Theatre", "Codes", "Status"], [[str(v.get("name") or code), f"{code} / {v.get('company_code')}",
                                                 engine.VENUE_STATES[engine.venue_state(code, status, added)]] for code, v in sorted(known.items())])
        st.caption("Other theatres need BookMyShow's company code, which only that theatre's own booking page shows. It is never guessed: "
                   "a wrong one gives empty answers that look like “no shows”.")
        if not is_admin:
            return
        with st.form("engine_add_theatre", border=False, clear_on_submit=True):
            a, b = st.columns(2, gap="small")
            code = a.text_input("Venue code", key="eng_venue", max_chars=6, help="As in BookMyShow's address, for example ALUC")
            company = b.text_input("Company code", key="eng_company", max_chars=6, help="From the theatre's own booking page, for example ALCC")
            name = a.text_input("Name", key="eng_name", max_chars=80)
            slug = b.text_input("Name in BookMyShow's address (optional)", key="eng_slug", max_chars=80, help="For the booking link, for example allu-cinemas-kokapet")
            if st.form_submit_button("Add theatre", use_container_width=True, icon=":material/add:"):
                notify(*add_theatre(code, company, name, slug))
                st.rerun()


def add_theatre(code: str, company: str, name: str, slug: str) -> tuple[str, str]:
    code, company, name, slug = code.strip().upper(), company.strip().upper(), name.strip(), slug.strip().lower()
    if not engine.VENUE_CODE.match(code) or not engine.VENUE_CODE.match(company):
        return "error", "Both codes are 3 to 6 capital letters or digits."
    if not name or (slug and not engine.SLUG.match(slug)):
        return "error", "Give the theatre's name; the address part may only have small letters, digits and dashes."
    try:
        state_store.save_engine_venue(code, {"company_code": company, "name": name, "slug": slug, "enabled": True,
                                             "added_at": now_ist().isoformat(timespec="seconds")})
    except policy.MonitorNotAllowed as exc:
        return "error", str(exc)
    except Exception as exc:  # noqa: BLE001 - said, not shown raw: it can hold a path
        print(f"[engine] theatre not saved ({type(exc).__name__})", flush=True)
        return "error", "Not saved. Check that the engine's Firestore rules are published, then try again."
    _venues.clear()
    return "success", f"{name} is added. It counts as verified once it has answered with shows."


@st.cache_data(ttl=600, show_spinner=False)
def _venues(uid: str) -> dict[str, dict[str, Any]]:
    return state_store.load_engine_venues()


def added_venues() -> dict[str, dict[str, Any]]:
    """The theatres the administrator added; {} when they cannot be read."""
    if not engine.enabled():
        return {}
    scope = state_store._signed_in_scope()
    try:
        return _venues(scope.uid if scope else "")
    except Exception as exc:  # noqa: BLE001 - the built-in ones still stand
        print(f"[engine] added theatres not read ({type(exc).__name__})", flush=True)
        return {}


__all__ = ["add_theatre", "added_venues", "details", "markup", "strip"]
