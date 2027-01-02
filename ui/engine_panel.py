"""The parts of Engine Control (``ui.control``): how the monitoring engine is
(``monitor.engine``), its catalogue and its theatres.

"Alive" and "getting answers" are two lines, because they are two things: an
engine that runs every minute and checks nothing is not monitoring.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import streamlit as st

from config.timezone import fmt_datetime, fmt_time, now_ist, parse_iso
from config.version import VERSION
from monitor import dispatch, engine, engine_catalogue, policy
from monitor import state as state_store
from monitor.engine import EngineStatus
from monitor.models import Monitor, describe_date_codes
from ui import catalogue_health
from ui import components as C
from ui import watchdog_runs

CSS = """<style>
.tr-eng{margin:2px 0 10px;} .tr-eng.scroll{border-top:1px solid rgba(255,255,255,.08);}
.tr-eng .top{display:flex;gap:12px;align-items:flex-start;flex-wrap:wrap;}
.tr-eng .top .txt{flex:1;min-width:200px;}
.tr-eng .h{font-weight:700;color:#F2F2F4;font-size:15px;}
.tr-eng .s{color:#B0B0BA;font-size:13px;line-height:1.5;margin-top:3px;}
.tr-eng .facts{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px 18px;margin-top:14px;}
.tr-eng .k{font-size:12.5px;color:#969BA8;}
.tr-eng .v{font-size:14px;color:#F2F2F4;margin-top:3px;}
.tr-eng .v.amber{color:#FFB020;}
.tr-eng .bar{height:5px;border-radius:5px;background:rgba(255,255,255,.08);margin-top:7px;overflow:hidden;}
.tr-eng .bar i{display:block;height:100%;border-radius:5px;background:#3ED598;}
.tr-eng .bar i.amber{background:#FFB020;} .tr-eng .bar i.bad{background:#FF6B85;}
.tr-eng table{width:100%;border-collapse:collapse;font-size:13px;}
.tr-eng table,.tr-eng th,.tr-eng td{border:0;} .tr-eng th{white-space:nowrap;text-align:left;color:#8E8E98;font-weight:500;padding:6px 10px 6px 0;}
.tr-eng td{padding:7px 10px 7px 0;color:#D8D8DE;border-top:1px solid rgba(255,255,255,.06);vertical-align:top;}
.tr-diag-h{font-size:13.5px;font-weight:800;color:#F2F2F4;margin:20px 0 2px;} .tr-diag-h:first-of-type{margin-top:4px;}
.tr-eng.scroll{overflow-x:auto;max-height:340px;overflow-y:auto;}
.tr-ths{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:12px;margin:2px 0 10px;}
.tr-ths .th{border:1px solid rgba(255,255,255,.08);border-radius:14px;padding:14px 16px;background:rgba(255,255,255,.02);min-width:0;}
.tr-ths .n{font-weight:700;color:#F2F2F4;font-size:14.5px;display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap;}
.tr-ths .n i{font-style:normal;font-weight:500;font-size:11px;color:#8E8E98;letter-spacing:.04em;}
.tr-ths .lv{display:flex;flex-wrap:wrap;gap:6px;margin-top:10px;}
.tr-ths .lv span{font-size:11.5px;color:#8E8E98;border:1px solid rgba(255,255,255,.1);border-radius:999px;padding:3px 9px;white-space:nowrap;}
.tr-ths .lv .on{color:#3ED598;border-color:rgba(62,213,152,.35);}
.tr-ths .f{font-size:12.5px;color:#B0B0BA;line-height:1.55;margin-top:10px;} .tr-ths .p{font-size:12.5px;color:#FFB020;margin-top:6px;}
</style>"""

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
               f"{left:.0f} of {limit:.0f} left")])


PILLS = {"ONLINE": "ok", "CHECKING": "ok", "IDLE": "ok", "DELAYED": "warn", "STOPPED": "neutral", "OFFLINE": "bad"}


def _chosen(group: dict[str, Any]) -> int:
    """What was chosen for a theatre and date: said by the engine from 3.2 on;
    before that, what it wanted, which before a show was the faster pace."""
    said = group.get("chosen_minutes", group.get("wanted_minutes"))
    return said if type(said) is int else 0


def _slowed(status: EngineStatus) -> bool:
    return any(type(g.get("effective_minutes")) is int and 0 < _chosen(g) < g["effective_minutes"] for g in status.groups.values())


def _pace(mine: list[Monitor], status: EngineStatus) -> list[tuple[str, str, bool]]:
    """Chosen and real interval, over the running monitors."""
    chosen = sorted({m.interval_minutes for m in mine})
    real = sorted({int(g["effective_minutes"]) for g in status.groups.values() if type(g.get("effective_minutes")) is int})
    if not chosen or not real:
        return []
    span = lambda v: (f"{v[0]}" if len(v) == 1 else f"{v[0]} to {v[-1]}") + " min"          # noqa: E731
    return [("Requested interval", span(chosen), False), ("Current interval", span(real), _slowed(status))]


def why_pace(status: EngineStatus | None) -> tuple[str, str]:
    """(kind, sentence) for everybody: is anything slower than it was chosen,
    and what happens then. ("", "") when there is nothing to say."""
    if status is None or not status.groups:
        return "", ""
    q = status.quota
    budget = "daily request budget" if q.get("reason") == "requests" else "daily runtime budget"
    if _slowed(status):
        return "wait", (f"Checks are slower than chosen to stay within the {budget}, so that none has to stop later today. "
                        "This is worked out again every few minutes and goes back by itself. The hours before a show are slowed down last.")
    if q.get("slowed") == "preshow" or any(g.get("high_priority") and type(g.get("wanted_minutes")) is int and type(g.get("effective_minutes")) is int
                                           and g["effective_minutes"] > g["wanted_minutes"] for g in status.groups.values()):
        return "info", f"Every chosen interval is kept. The extra checks before a show come less often for now: the {budget} has no room for more."
    if any(g.get("high_priority") for g in status.groups.values()):
        return "info", "A chosen show begins within hours, so its cinema is asked more often than chosen."
    return "ok", "Every chosen interval is kept."


def markup(status: EngineStatus | None, monitors: list[Monitor], at: datetime, catalogue: Any = None) -> str:
    mine = [m for m in monitors if m.on_engine and m.is_running(at)]
    tone, title, text = engine.headline(status, len(mine), at)
    facts = ""
    if status is not None:
        due = engine.next_check(status)
        rows = [("Last heartbeat", _when(status.heartbeat), not status.online(at) and status.mode != "stopped"),
                ("Last ticket check", _when(status.last_ok_check), bool(mine) and tone != "ok"),
                ("Active monitors", str(len(mine)), False),
                ("Cinema-dates checked", str(len(status.groups)), False),
                ("Next ticket check", "none while it is off" if not status.online(at) else _when(due) if due and due > at else "due now" if due else "nothing due", False)]
        rows += _pace(mine, status)
        if catalogue is not None:
            rows += [("Cinemas last read", _when(catalogue.complete_at), catalogue.tone in ("warn", "bad")),
                     ("Next cinema round", _when(catalogue.next_at) if catalogue.next_at else "none expected", False)]
        facts = '<div class="facts">' + "".join(
            f'<div><div class="k">{C.e(k)}</div><div class="v{" amber" if warn else ""}">{C.e(v)}</div></div>'
            for k, v, warn in rows) + meters(status) + "</div>"
    pill = engine.activity(status, len(mine), at)
    return (f'{CSS}<div class="tr-eng" data-tone="{tone}"><div class="top"><div class="txt"><div class="h">{C.e(title)}</div>'
            f'<div class="s">{C.e(text)}</div></div><span class="tr-pill {PILLS[pill]}">{C.said(pill)}</span></div>{facts}</div>')


def health(status: EngineStatus | None):
    """How the catalogue of the engine's theatres stands (ui/catalogue_health.py)."""
    return catalogue_health.engine_catalogue(status, len(engine.venues(added_venues())))


def _table(head: list[str], rows: list[list[str]]) -> None:
    C.html(f'{CSS}<div class="tr-eng scroll"><table><tr>{"".join(f"<th>{C.e(h)}</th>" for h in head)}</tr>'
           + "".join("<tr>" + "".join(f"<td>{C.e(c)}</td>" for c in row) + "</tr>" for row in rows) + "</table></div>")


GROUP_STATE = {"ok": "Answering", "waiting": "Waiting for the first check", "unavailable": "Not answering", "unreadable": "Answer cannot be read",
               "refused": "Refused", "rate_limited": "Asked to wait", "not_authorised": "Not asked yet", "unverified": "Not asked yet"}
#: What the words on this page mean, said once.
MEANINGS = (
    ("Online with no monitor", "Healthy and idle: there is nothing to check, so nothing is asked."),
    ("Heartbeat", "The engine is alive. It does not prove that a cinema answered: that is “Last ticket check”."),
    ("Stopped", "Somebody stopped it on purpose. Nothing on this page starts it again."),
    ("Show not found", "The cinema doesn't list the show. That is not the same as sold out."),
    ("Email accepted", "Google took the email. Whether it reached the inbox is not something Google says."),
)


def pace_table(status: EngineStatus) -> None:
    _table(["Theatre and date", "Last answer", "Next, about", "Requested", "Now", "State"], [
        [f"{(status.venues.get(str(g.get('venue'))) or {}).get('name') or g.get('venue')} · {describe_date_codes([str(g.get('date') or '')])}",
         _when(g.get("last_ok")),
         _when(engine.due_at(g)), f"{_chosen(g)} min" if _chosen(g) else "", f"{g.get('effective_minutes')} min" + (" (pre-show)" if g.get("high_priority") else ""),
         GROUP_STATE.get(str(g.get("state")), str(g.get("state"))) + (f": {g.get('why')}" if g.get("why") else "")]
        for g in sorted(status.groups.values(), key=lambda g: (str(g.get("date")), str(g.get("venue"))))])


# ── For the administrator: what is behind it ──────────────────────────────
def watchdog_line(runs: list[dict[str, Any]] | None, at: datetime) -> tuple[str, str]:
    """(kind, text). Who started a run is said: one by hand proves nothing of
    GitHub's schedule."""
    if runs is None:
        return "info", "Watchdog: GitHub's list of its runs could not be read just now."
    def by(r: dict[str, Any]) -> str:
        if r.get("event") == "schedule":
            return "GitHub's schedule"
        said = str(r.get("display_title") or "").rpartition("started by ")[2]
        return {"website": "this website, when a monitor began", "watchdog": "the run before it", "hand": "hand"}.get(said, "hand, or by TicketRadar itself")

    live = next((r for r in runs if r.get("status") == "in_progress"), None)
    if live:
        return "ok", f"Watchdog: watching now, since {_when(live.get('created_at'))}. Started by {by(live)}."
    done = next((r for r in runs if r.get("status") == "completed" and r.get("conclusion") not in ("skipped", "cancelled")), None)
    if done is None:
        return "wait", "Watchdog: no run has looked yet. GitHub starts one within some hours, TicketRadar with the next monitor."
    good, when = done.get("conclusion") == "success", parse_iso(str(done.get("updated_at")))
    old = when is None or (at - when).total_seconds() > 14 * 3600
    return ("ok" if good and not old else "warn"), (
        f"Watchdog: last looked {_when(done.get('updated_at'))}, started by {by(done)}" + ("" if good else f", and ended with “{done.get('conclusion')}”")
        + (". That is long ago." if old else ". It stays only while a monitor is active."))


def _diag(title: str, rows: list[tuple[str, str]]) -> str:
    return (f'<div class="tr-diag-h">{C.e(title)}</div><div class="tr-diag">'
            + "".join(f"<div><span>{C.e(k)}</span><b>{C.e(v)}</b></div>" for k, v in rows if v) + "</div>")


def _minutes(seconds: float) -> str:
    return f"{seconds / 60:.0f} min"


def _seconds(value: Any) -> str:
    return f"{value:.1f} s" if type(value) in (int, float) else ""


def diagnostic_rows(status: EngineStatus | None) -> list[tuple[str, list[tuple[str, str]]]]:
    """What is behind the pace, in groups: measured apart from estimated.
    Theatres, dates and numbers only: no person, no key, no address."""
    if status is None:
        return [("Engine", [("Engine version", "unknown"), ("Website version", VERSION)])]
    raw, q, source = status.raw, status.quota, status.source
    groups = list(status.groups.values())
    real = sorted({g["effective_minutes"] for g in groups if type(g.get("effective_minutes")) is int})
    chosen = sorted({c for g in groups if (c := _chosen(g))})
    watchers = sum(g["monitors"] for g in groups if type(g.get("monitors")) is int)
    parts = raw.get("pace") if isinstance(raw.get("pace"), dict) else {}
    runs = parts.get("runs") if isinstance(parts.get("runs"), dict) else {}
    recent = [x for x in parts.get("recent_s") or [] if type(x) in (int, float)]
    failed = raw.get("last_failure") if isinstance(raw.get("last_failure"), dict) else {}
    told = f"{_when(failed.get('at'))}: {failed.get('venue')} {describe_date_codes([str(failed.get('date') or '')])}, {failed.get('why')}" if failed else "none kept"
    floor = q.get("floor") if isinstance(q.get("floor"), list) and len(q.get("floor")) == 2 else None
    out = [
        ("Engine", [
            ("Engine version", str(raw.get("version") or "unknown")), ("Website version", VERSION),
            ("Started, and allowed by its owner", "yes" if status.mode != "stopped" and source.get("allowed_until") else "no"),
            ("Last heartbeat", _when(status.heartbeat)), ("Last request to a cinema", _when(raw.get("last_check_at"))), ("Last valid answer", _when(status.last_ok_check)),
            ("Last failed request", told[:200]), ("Runs failing now", str(raw.get("failing") or "no")[:160]), ("Runs that did not end", str(raw.get("crashed_runs") or 0))]),
        ("Pace", [
            ("Requested interval", ", ".join(f"{c} min" for c in chosen) or "nothing watched"), ("Current interval", ", ".join(f"{r} min" for r in real) or "nothing watched"),
            ("Hours before a show", "yes, at some cinema" if any(g.get("high_priority") for g in groups) else "no"),
            ("Slowed down", {"": "no", "preshow": "only the extra checks before a show", "chosen": "yes, below what was chosen"}.get(str(q.get("slowed") or ""), "yes")
             if "slowed" in q else "yes" if _number(q, "step") > 0 else "no"),
            ("Why", "daily request budget" if q.get("reason") == "requests" else "daily runtime budget" if q.get("reason") else "nothing to slow down for"),
            ("Shortest interval allowed now", f"{floor[0]} min, {floor[1]} min before a show" if floor else f"step {_number(q, 'step'):.0f}"),
            ("Cinema and date pairs", str(len(groups))), ("Requests saved by sharing", f"{max(0, watchers - len(groups))} of {watchers} watches share a request" if groups else "nothing watched")]),
        ("Used in the last 24 hours, measured", [
            ("Runtime", f"{_minutes(_number(q, 'runtime_s'))} of a target of {_minutes(_number(q, 'runtime_target_s'))} (Google's limit: {_minutes(_number(q, 'runtime_limit_s') or 5400)})"),
            ("Requests", f"{_number(q, 'fetches'):,.0f} of a target of {_number(q, 'fetch_target'):,.0f}"), ("Checks", f"{_number(q, 'checks'):,.0f}"),
            ("Emails left today", f"{_number(q, 'mail_left'):.0f}, of which {_number(q, 'mail_reserve'):.0f} are kept for warnings"),
            ("Last checks took", ", ".join(_seconds(x) for x in recent[-5:]))]),
        ("Forecast of the fullest 24 hours, estimated", [
            ("Runtime", _minutes(_number(q, "forecast_runtime_s"))), ("Requests", f"{_number(q, 'forecast_fetches'):,.0f}")]),
    ]
    if parts:
        n = lambda k: f" (from {runs.get(k) or 0} runs)"      # noqa: E731
        out.append(("What the forecast is made of, averages of measured runs", [
            ("A minute with nothing due", _seconds(parts.get("rest_s")) + n("rest")), ("A look at the settings", _seconds(parts.get("idle_s")) + n("idle")),
            ("A check", _seconds(parts.get("ask_s")) + n("ask")), ("Each cinema and date in it", _seconds(parts.get("per_date_s"))),
            ("Other work, a minute", _seconds(parts.get("extra_s"))), ("Added for Google's start of a run, assumed", _seconds(parts.get("startup_s")))]))
    return out


def diagnostics(status: EngineStatus | None) -> None:
    """The engine's own state and what this website read of its catalogue."""
    from ui import catalogue_view as cv

    found, c = cv.engine_readings(), status.catalogue if status else {}
    rows = [("Last round", f"{c.get('state')}, {c.get('read')} of {c.get('wanted')}" if c.get("state") else "never"), ("Complete", _when(c.get("complete_at"))),
            ("Cinema days stored, from today on", str(len(found.days)) if found else "0"),
            ("Films in them", str(len({(f.get("code"), f.get("title")) for d in found.days for f in d["films"] if isinstance(f, dict)})) if found else "0"),
            ("This page read them", (_when(found.read_at) + (f", now failing: {found.problem}" if found.problem else "")) if found and found.read_at
             else f"not yet ({found.problem})" if found and found.problem else "not yet")]
    C.html(CSS + "".join(_diag(title, r) for title, r in [diagnostic_rows(status)[0], ("Catalogue", rows)]))


def watchdog_card(status: EngineStatus | None) -> None:
    try:
        runs = watchdog_runs.recent()
    except Exception as exc:  # noqa: BLE001 - an extra line, never a broken page
        print(f"[engine] watchdog runs not read ({type(exc).__name__})", flush=True)
        runs = None
    at = now_ist()
    C.status_line(*watchdog_line(runs, at))
    bad = next((r for r in runs or [] if r.get("status") == "completed" and r.get("conclusion") not in ("success", "skipped", "cancelled")), None)
    if bad is not None:
        good = next((r for r in runs or [] if r.get("conclusion") == "success" and str(r.get("updated_at")) > str(bad.get("updated_at"))), None)
        C.status_line("info" if good else "warn", f"Last run that failed: {_when(bad.get('updated_at'))}, “{bad.get('conclusion')}”."
                      + (f" It has run well again since, last at {_when(good.get('updated_at'))}." if good else " None has ended well since."))
    elif runs:
        C.status_line("ok", "None of the recent runs failed.")
    st.caption("It reads the engine's health in Firestore, mails you once when the engine falls silent and once when it is back. It runs while a monitor is active.")
    if status is not None and status.raw.get("active_monitors") and runs is not None and not any(r.get("status") in ("in_progress", "queued", "pending") for r in runs):
        # A run that GitHub broke off leaves nobody watching until the schedule.
        if st.button("Start the watchdog now", key="eng_watchdog", icon=":material/visibility:", help="Starts the GitHub check of the engine's health. It asks no cinema anything."):
            started = dispatch.watch_engine()
            watchdog_runs.recent.clear()
            C.status_line("ok" if started else "wait", "Asked. It shows here within some minutes." if started else
                          "Not started: it was asked for a moment ago, or this website has no GitHub token.")


# ── The catalogue the pickers show ────────────────────────────────────────
def catalogue_card(status: EngineStatus | None, settings: dict[str, Any], *, slug: str, is_admin: bool, notify, mirror: bool) -> None:
    from ui import catalogue_view as cv

    known, at = health(status), now_ist()
    with st.container(border=True, key="trcard_storage"):
        C.step_header("catalogue", "Movie catalogue", "What the movie and theatre pickers read.")
        C.notice(known.tone, known.title, " · ".join(known.lines))
        C.status_line("wait" if known.next_at else "info", f"Next round: {catalogue_health.said(known.next_at, at)}. Rounds begin at 12 AM, 6 AM, 12 PM and 6 PM."
                      if known.next_at else "No round is expected until the engine may go on.")
        if st.button("Refresh displayed catalogue", use_container_width=True, key="cat_reload", icon=":material/refresh:",
                    help="Reads the stored catalogue again. No cinema is asked anything."):
            cv.refresh_engine()
            found = cv.engine_readings()
            notify(*(("warning", "The stored catalogue could not be read just now. What was read before is shown.") if found is None or found.problem else
                     ("success", f"Read again: {len(found.days)} cinema day{'s' if len(found.days) != 1 else ''} from today on.")))
            st.rerun()
        if is_admin:
            able = engine.can_sync(status)
            if st.button("Ask the cinemas for a new round", use_container_width=True, key="cat_ask", icon=":material/sync:", disabled=not able,
                        help="One more round, sent to the supported cinemas behind the ticket checks. At most once in half an hour." if able else
                             "Needs the 3.1 update of the Apps Script engine. The four rounds a day run by themselves."):
                try:
                    ok, msg = dispatch.sync_engine_catalogue()
                except dispatch.DispatchNotAllowed as exc:
                    ok, msg = False, str(exc)
                notify("success" if ok else "warning", msg)
                st.rerun()
        view = cv.view(slug)
        C.status_line("info", catalogue_health.older_catalogue(view, catalogue_health.health(view)))
        add_film(settings, is_admin=is_admin, notify=notify, mirror=mirror)
        with st.expander("About the historical catalogue", icon=":material/history:"):
            state = view.sync
            st.caption(f"{view.theatre_count} Hyderabad theatres have been seen in it. An older job on GitHub read it from BookMyShow's main site. "
                       "It gives posters, languages and theatre names; the supported cinemas' dates, formats and seats come from the engine.")
            if catalogue_health.held(state) == "BLOCKED":
                C.status_line("warn", "That older job was refused by BookMyShow" + (f" ({fmt_datetime(state['at'])})" if state.get("at") else "")
                              + ", and its refusal stands. The engine asks another BookMyShow address and says above how it is doing.")
            elif state.get("message"):
                C.status_line("info", str(state["message"])[:200])


LANGUAGES = ("Telugu", "Hindi", "English", "Tamil", "Malayalam", "Kannada", "Bengali", "Marathi")
ADDED_FILMS = "added_films"


def add_film(settings: dict[str, Any], *, is_admin: bool, notify, mirror: bool) -> None:
    """A film the cinemas don't list yet, by its link. Nobody is asked: the
    link holds the event code a monitor needs."""
    from platforms.base import PlatformError

    if not is_admin:
        return
    added = [f for f in settings.get(ADDED_FILMS) or [] if isinstance(f, dict)]
    with st.expander("Add a film by its BookMyShow link", icon=":material/add_link:"):
        st.caption("For a film no supported cinema lists yet. Films they do list appear by themselves.")
        with st.form("add_film", border=False, clear_on_submit=True):
            link = st.text_input("BookMyShow link", key="add_film_link", max_chars=300, placeholder="https://in.bookmyshow.com/movies/hyderabad/…/ET00…")
            a, b = st.columns(2, gap="small")
            title = a.text_input("Title (empty: as in the link)", key="add_film_title", max_chars=120)
            spoken = b.selectbox("Language", ["", *LANGUAGES], key="add_film_language", format_func=lambda v: v or "Not sure")
            if st.form_submit_button("Add film", use_container_width=True, icon=":material/add:"):
                try:
                    film = engine_catalogue.link_film(link, title, spoken)
                    if not film["title"]:
                        raise PlatformError("This link has no title in it. Type the film's title too.")
                    state_store.save_settings({**settings, ADDED_FILMS: [film, *(f for f in added if f.get("code") != film["code"])][:20]}, mirror=mirror)
                    notify("success", f"{film['title']} is added. It is under Saved among the movies.")
                except PlatformError as exc:
                    notify("error", str(exc))
                except Exception as exc:  # noqa: BLE001 - never claimed as saved
                    print(f"[engine] film not saved ({type(exc).__name__})", flush=True)
                    notify("error", "Not saved just now. Try again in a moment.")
                st.rerun()
        for film in added:
            left, right = st.columns([4, 1], vertical_alignment="center")
            left.caption(" · ".join(p for p in (str(film.get("title")), str(film.get("language") or "")) if p))
            if right.button("Remove", key=f"film_off_{film.get('code')}", use_container_width=True):
                state_store.save_settings({**settings, ADDED_FILMS: [f for f in added if f is not film]}, mirror=mirror)
                st.rerun()


# ── Theatres ──────────────────────────────────────────────────────────────
#: The four steps a theatre goes through. Each says only what was seen.
LEVELS = ("Configured", "Answers", "Lists films", "Email accepted")


ACCEPTED = "Email accepted for delivery — "


def _cinema_of(line: str, names: dict[str, str]) -> str:
    """The venue code an alert's own line names: it begins with the cinema,
    "AMB Cinemas — Tickets are live: …" (the engine's ``alertLine``)."""
    said = line.removeprefix(ACCEPTED).strip()
    return next((names[n] for n in sorted(names, key=len, reverse=True) if said == n or said.startswith(f"{n} — ")), "")


def alerted(monitors: list[Monitor], states: dict[str, Any], history: list[dict[str, Any]] = (), known: dict[str, dict[str, Any]] | None = None) -> dict[str, str]:
    """{venue code: when}: theatres for which an alert of this account's was
    accepted for delivery.

    Two records say so. The history has one line for every email that was
    accepted, and the line names its cinema: that is the record for a monitor
    of several cinemas, and it outlives the monitor. A monitor's own state
    keeps only its last email, whichever cinema that was about; its line names
    the cinema too. Where no line names one, a monitor of one cinema can only
    mean that one, and of a monitor of several nothing is claimed."""
    names = {str(v.get("name")): c for c, v in (known or {}).items() if v.get("name")}
    names.update({t.venue_name: t.venue_code for m in monitors for t in m.targets if t.venue_name})
    out: dict[str, str] = {}

    def note(code: str, at: Any) -> None:
        if code and (moment := parse_iso(at) if isinstance(at, str) else None) is not None:
            if code not in out or parse_iso(out[code]) < moment:
                out[code] = at

    for item in history or ():
        if item.get("kind") == "MAILED":
            note(_cinema_of(str(item.get("message") or ""), names), item.get("at"))
    for m in monitors:
        codes = {t.venue_code for t in m.targets}
        state = states.get(m.id)
        mail = (state.engine.get("mail") if state is not None else None) or {}
        if m.on_engine and mail.get("status") == "accepted":
            note(_cinema_of(str(mail.get("line") or ""), names) or (next(iter(codes)) if len(codes) == 1 else ""), mail.get("at"))
    return out


def theatre_rows(status: EngineStatus | None, known: dict[str, dict[str, Any]], days: list[dict[str, Any]], told: dict[str, str],
                 added: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for code, venue in sorted(known.items(), key=lambda kv: str(kv[1].get("name") or kv[0]).lower()):
        state = engine.venue_state(code, status, added)
        seen = (status.venues.get(code) or {}).get("verified_at") if status else None
        films = {(f.get("code"), f.get("title")) for d in days if d["venue"] == code for f in d["films"] if isinstance(f, dict)}
        rows.append({"code": code, "name": str(venue.get("name") or code), "company": str(venue.get("company_code") or ""), "added": code in added, "state": state,
                     "levels": (True, bool(seen) or bool(films), bool(films), code in told), "seen": seen, "films": len(films), "told": told.get(code, "")})
    return rows


def theatres(status: EngineStatus | None, monitors: list[Monitor], states: dict[str, Any], history: list[dict[str, Any]], *, slug: str, is_admin: bool, notify) -> None:
    from ui import catalogue_view as cv

    if not engine.enabled():
        return
    added = added_venues()
    known = engine.venues(added)
    found = cv.engine_readings()
    rows = theatre_rows(status, known, found.days if found else [], alerted(monitors, states, history, known), added)
    older = [v for c, v in cv.view(slug).directory.items() if c not in known]
    with st.container(border=True, key="trcard_theatres"):
        C.step_header("theatre", "Theatres", "Which cinemas can be checked, and what has been seen of each.")
        cards = ""
        for row in rows:
            steps = "".join(f'<span class="{"on" if on else ""}">{"✓" if on else "○"} {C.e(name)}</span>' for name, on in zip(LEVELS, row["levels"]))
            facts = [f"Last answer with shows {_when(row['seen'])}" if row["seen"] else "No answer with shows seen yet",
                     f"{row['films']} film{'s' if row['films'] != 1 else ''} listed from today on",
                     f"Alert email accepted by Google {_when(row['told'])}" if row["told"] else "No alert email of your monitors in the last 14 days"]
            problem = {"unavailable": "Not answering at the moment", "refused": "BookMyShow refuses requests"}.get(row["state"], "")
            cards += (f'<div class="th"><div class="n">{C.e(row["name"])}<i>{C.e(row["code"])} / {C.e(row["company"])}{" · added here" if row["added"] else ""}</i></div>'
                      f'<div class="lv">{steps}</div><div class="f">{C.e(" · ".join(facts))}</div>{f"""<div class="p">{C.e(problem)}</div>""" if problem else ""}</div>')
        C.html(f'{CSS}<div class="tr-ths">{cards}</div>')
        st.caption("These are separate steps. That a cinema was read does not prove that an alert for it works; only an alert does. Accepted means that Google took the email; whether it reached the inbox is not something Google says.")
        with st.expander(f"Known from the historical catalogue only ({len(older)})", icon=":material/theaters:"):
            st.caption("They cannot be checked: BookMyShow's company code for them is not known here, and it is never guessed. "
                       "A wrong one gives empty answers that look like “no shows”.")
            _table(["Theatre", "Area", "Venue code"], [[v.name, v.area, v.code] for v in sorted(older, key=lambda v: v.name.lower())])
        if is_admin:
            _add_form(added, cv.view(slug).directory, notify)


def _add_form(added: dict[str, Any], directory: dict[str, Any], notify) -> None:
    with st.expander("Add a theatre", icon=":material/add:"):
        st.caption("Both codes come from the theatre's own booking site: its requests to cinemas.bookmyshow.com name a venueCode and a companyCode. "
                   "Don't guess them. The script needs no change: the engine knows the theatre within a quarter of an hour, and its films after the next round.")
        with st.form("engine_add_theatre", border=False, clear_on_submit=True):
            a, b = st.columns(2, gap="small")
            code = a.text_input("Venue code", key="eng_venue", max_chars=6, help="As in BookMyShow's address, for example ALUC")
            company = b.text_input("Company code", key="eng_company", max_chars=6, help="From the theatre's own booking page, for example ALCC")
            name = a.text_input("Name (empty: as in the historical catalogue)", key="eng_name", max_chars=80)
            slug = b.text_input("Name in BookMyShow's address (optional)", key="eng_slug", max_chars=80, help="For the booking link, for example allu-cinemas-kokapet")
            if st.form_submit_button("Add theatre", use_container_width=True, icon=":material/add:"):
                old = directory.get(code.strip().upper())
                notify(*add_theatre(code, company, name or (old.name if old else ""), slug))
                st.rerun()
        for code, venue in sorted(added.items()):
            if code in engine.builtin_venues() or not isinstance(venue, dict):
                continue
            on = venue.get("enabled") is not False
            left, right = st.columns([3, 1], vertical_alignment="center")
            left.caption(f"{venue.get('name') or code} ({code}){'' if on else ' · switched off'}")
            if right.button("Switch off" if on else "Switch on", key=f"eng_off_{code}", use_container_width=True):
                notify(*add_theatre(code, str(venue.get("company_code") or ""), str(venue.get("name") or code), str(venue.get("slug") or ""), enabled=not on))
                st.rerun()


def add_theatre(code: str, company: str, name: str, slug: str, *, enabled: bool = True) -> tuple[str, str]:
    code, company, name, slug = code.strip().upper(), company.strip().upper(), name.strip(), slug.strip().lower()
    if not engine.VENUE_CODE.match(code) or not engine.VENUE_CODE.match(company):
        return "error", "Both codes are 3 to 6 capital letters or digits."
    if not name or (slug and not engine.SLUG.match(slug)):
        return "error", "Give the theatre's name; the address part may only have small letters, digits and dashes."
    if code in engine.builtin_venues():
        return "error", f"{name} is configured already."
    try:
        state_store.save_engine_venue(code, {"company_code": company, "name": name, "slug": slug, "enabled": enabled,
                                             "added_at": now_ist().isoformat(timespec="seconds")})
    except policy.MonitorNotAllowed as exc:
        return "error", str(exc)
    except Exception as exc:  # noqa: BLE001 - said, not shown raw: it can hold a path
        print(f"[engine] theatre not saved ({type(exc).__name__})", flush=True)
        return "error", "Not saved. Check that the engine's Firestore rules are published, then try again."
    _venues.clear()
    if not enabled:
        return "success", f"{name} is switched off. Its monitors say that it is not supported."
    return "success", f"{name} is added. It counts as answering once it has listed shows; a wrong code never does."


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


__all__ = ["add_theatre", "added_venues", "alerted", "catalogue_card", "diagnostics", "markup", "pace_table", "theatres", "watchdog_card"]
