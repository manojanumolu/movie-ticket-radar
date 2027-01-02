"""The website of 3.3: who sees what, and where things are now.

The two halves: what an ordinary account must never be shown or given, whatever
its browser sends, and what moved to Engine Control and must still be there.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta

import pytest

from config.timezone import IST, now_ist, to_iso
from monitor import engine, policy
from monitor import state as state_store
from monitor.models import ANY_FORMAT, Availability, MonitorStatus, TheatreTarget
from monitor.state import MonitorState, TargetState, load_monitors
from tests.test_app import run, seeded, text  # noqa: F401 - a fixture
from tests.test_isolation import cloud  # noqa: F401 - a fixture
from tests.test_engine_site import UID, at_theatres, engine_on, nobody_stays_signed_in, record, status, watch  # noqa: F401 - fixtures
from ui import components as C
from ui import control, design, engine_panel, nav, notices, prefs, timeline

#: What an ordinary person is never told about.
WORKINGS = re.compile(r"heartbeat|quota|runtime|firestore|apps script|watchdog|github|scheduler|governor|\bengine\b|request budget|cinema-date|company code", re.I)


def write(folder, name, data):
    (folder / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")


def site(folder, *, monitors=(), states=None, history=(), **engine_says):
    write(folder, "engine_status.local", status(**engine_says))
    write(folder, "monitors", [m.to_dict() for m in monitors])
    write(folder, "state", {k: s.to_dict() for k, s in (states or {}).items()})
    write(folder, "history", [{"owner_uid": UID, **h} for h in history])
    state_store.invalidate_cache()


def keys(app) -> set[str]:
    return {b.key for b in app.button if b.key}


def everything(app) -> str:
    return " ".join([text(app), *(b.label for b in app.button), *(b.help or "" for b in app.button), *(c.value for c in app.caption), *(e.label for e in app.expander)])


# ── Engine Control is the administrator's ─────────────────────────────────
def test_the_administrator_has_it_and_a_member_does_not(signed_in, engine_on, isolated_data):
    site(isolated_data)
    app = run("Home")
    assert app.radio(key="page").options == [*nav.MEMBER_PAGES, nav.CONTROL]
    signed_in.admin = False
    app = run("Home")
    assert app.radio(key="page").options == nav.MEMBER_PAGES and not {"set_control", "notice_control"} & keys(app)


@pytest.mark.parametrize("tab", list(control.TABS))
def test_a_member_who_asks_for_it_by_any_way_gets_home(signed_in, engine_on, isolated_data, monkeypatch, tab):
    """An old session, a made-up widget message, an address: the page is
    decided on the server, and nothing of it is read or drawn."""
    site(isolated_data)
    signed_in.admin = False
    asked = []
    monkeypatch.setattr(state_store, "load_open_mail", lambda: asked.append("mail") or [])
    monkeypatch.setattr(engine_panel.watchdog_runs, "recent", lambda: asked.append("runs") or [])
    app = run(nav.CONTROL, control_tab=tab)
    assert not app.exception and app.session_state["page"] == "Home" and "Never miss your favourite show" in text(app)
    assert not asked and not any(k.startswith("control_tab_") for k in keys(app)) and "Engine Control" not in everything(app)

    from streamlit.testing.v1 import AppTest

    from tests.test_app import APP
    linked = AppTest.from_file(APP, default_timeout=60)
    linked.query_params["page"] = nav.CONTROL
    linked.run()
    assert linked.session_state["page"] == "Home" and not asked


def test_the_page_itself_and_every_action_behind_it_refuse_a_member(signed_in, engine_on, isolated_data, monkeypatch):
    """Should the page ever be reached, it draws nothing; and what it can do is
    refused where it is done."""
    site(isolated_data)
    drawn = []
    monkeypatch.setattr(design, "page_head", lambda *a: drawn.append(a))
    control.page([], {}, [], {}, admin=False, mirror=False, notify=None, older=lambda: drawn.append("older"))
    assert drawn == []
    from monitor import dispatch

    scope = state_store.Scope(project_id="", uid=UID, token=lambda: "", admin=False)
    monkeypatch.setattr(dispatch, "_scope", lambda: scope)
    monkeypatch.setattr(state_store, "_signed_in_scope", lambda: scope)
    with pytest.raises(dispatch.DispatchNotAllowed):
        dispatch.sync_engine_catalogue()
    with pytest.raises(dispatch.DispatchNotAllowed):
        dispatch.refresh_catalogue("hyderabad")
    with pytest.raises(policy.MonitorNotAllowed):
        state_store.save_engine_venue("TEST", {})


def test_signing_out_forgets_the_page_and_its_tab(signed_in, engine_on, isolated_data):
    site(isolated_data)
    app = run(nav.CONTROL, control_tab="performance")
    assert "Budget and forecast" in text(app)
    app.button(key="auth_signout").click().run()
    assert not app.exception and "control_tab" not in app.session_state and "Budget and forecast" not in text(app)


def test_a_member_is_shown_none_of_the_workings(signed_in, engine_on, isolated_data, seeded):  # noqa: F811
    m = watch()
    site(isolated_data, monitors=[m], states={m.id: record()}, quota={**status()["quota"], "reason": "runtime", "slowed": "chosen"},
         groups={"ALUC-ALCC-20260926": {"venue": "ALUC", "date": "20260926", "last_ok": to_iso(now_ist()), "state": "ok", "chosen_minutes": 5, "wanted_minutes": 5, "effective_minutes": 9}})
    signed_in.admin = False
    for page in nav.MEMBER_PAGES:
        app = run(page)
        assert not app.exception
        found = WORKINGS.findall(re.sub(r"<style>.*?</style>|<[^>]+>", " ", everything(app), flags=re.S))
        assert found == [], page
    assert "Checked a little less often for now" in text(run("My Monitors"))      # …but that it is slower is said


def test_everything_that_moved_is_on_engine_control(engine_on, isolated_data):
    site(isolated_data)
    shown = {tab: run(nav.CONTROL, control_tab=tab) for tab in control.TABS}
    assert not any(a.exception for a in shown.values())
    words = {t: text(a) for t, a in shown.items()}
    for fact in ("Last heartbeat", "Last ticket check", "Active monitors", "Cinema-dates checked", "Next ticket check", "Requests, 24 h", "Runtime, 24 h", "Emails today"):
        assert fact in words["overview"]
    assert "Used in the last 24 hours, measured" in words["performance"] and "Forecast of the fullest 24 hours, estimated" in words["performance"]
    assert {"cat_reload", "cat_ask"} <= keys(shown["catalogue"]) and shown["catalogue"].text_input(key="add_film_link") is not None
    assert "ALLU Cinemas" in words["theatres"] and shown["theatres"].text_input(key="eng_venue") is not None
    assert "Watchdog:" in words["watchdog"] and "Engine version" in words["watchdog"]
    settings = run("Settings")
    assert not WORKINGS.search(re.sub(r"<[^>]+>", " ", text(settings)).replace("Engine Control", "")) and {"test_email", "save_display_name", "pref_save", "set_signout", "set_avatar"} <= keys(settings)


# ── Which cinema an accepted email was about ──────────────────────────────
TWO = [TheatreTarget("AMBH", "AMB Cinemas", "Gachibowli", ANY_FORMAT), TheatreTarget("PRHN", "Prasads Multiplex", "", ANY_FORMAT)]


def mailed(line: str, at: datetime, **more) -> dict:
    return {"kind": "MAILED", "message": f"Email accepted for delivery — {line}", "at": to_iso(at), "monitor_id": "x", "movie": "Dune: Part Three", **more}


def test_both_cinemas_of_one_monitor_are_credited_with_their_own_email():
    """The report: a monitor for AMB and Prasads mailed twice, and the card said
    of both that no alert email had been sent."""
    now = now_ist()
    m = watch(targets=TWO)
    state = record()
    state.engine["mail"] = {"status": "accepted", "at": to_iso(now), "line": "Prasads Multiplex — Tickets are live: 3 Jan 7:00 PM"}
    history = [mailed("Prasads Multiplex — Tickets are live: 3 Jan 7:00 PM", now), mailed("AMB Cinemas — Already available: 3 Jan 9:45 PM · Screen 1", now - timedelta(minutes=1))]
    known = engine.venues({})
    assert engine_panel.alerted([m], {m.id: state}, history, known) == {"PRHN": to_iso(now), "AMBH": to_iso(now - timedelta(minutes=1))}
    # the state alone keeps one email, and its line names the cinema
    assert engine_panel.alerted([m], {m.id: state}, [], known) == {"PRHN": to_iso(now)}
    # a deleted monitor's emails are still its theatres'
    assert set(engine_panel.alerted([], {}, history, known)) == {"AMBH", "PRHN"}


@pytest.mark.parametrize("mail, history, expected", [
    ({"status": "accepted"}, [], set()),                                          # several cinemas and no line: nobody can say
    ({"status": "failed", "line": "AMB Cinemas — Tickets are live: x"}, [], set()),
    ({"status": "sending", "line": "AMB Cinemas — Tickets are live: x"}, [], set()),
    ({}, [{"kind": "EMAIL", "message": "AMB Cinemas — Tickets are live: x — the email failed"}], set()),
    ({}, [{"kind": "TICKETS_LIVE", "message": "AMB Cinemas — Tickets are live: x"}], set()),      # found is not mailed
    ({}, [{"kind": "MAILED", "message": "Email accepted for delivery — A Cinema Nobody Knows — Tickets are live: x"}], set()),
    ({}, [{"kind": "MAILED", "message": "Email accepted for delivery"}], set()),
    ({}, [{"kind": "MAILED", "message": "Email accepted for delivery — AMB Cinemas — New showtime: x"}], {"AMBH"})])
def test_nothing_is_credited_that_no_record_says(mail, history, expected):
    m, now = watch(targets=TWO), now_ist()
    state = record()
    state.engine["mail"] = {**mail, "at": to_iso(now)} if mail else {}
    got = engine_panel.alerted([m], {m.id: state}, [{"at": to_iso(now), **h} for h in history], engine.venues({}))
    assert set(got) == expected


def test_the_theatres_tab_reads_the_history_and_says_accepted_not_delivered(engine_on, isolated_data):
    m, now = watch(targets=TWO), now_ist()
    site(isolated_data, monitors=[m], states={m.id: record()}, history=[mailed("AMB Cinemas — Tickets are live: x", now, monitor_id=m.id), mailed("Prasads Multiplex — Tickets are live: x", now, monitor_id=m.id)])
    body = text(run(nav.CONTROL, control_tab="theatres"))
    assert body.count("Alert email accepted by Google") == 2 and body.count("No alert email of your monitors in the last 14 days") == 1
    assert "whether it reached the inbox is not something Google says" in body


# ── Reads ─────────────────────────────────────────────────────────────────
def test_the_history_is_read_only_where_it_is_shown(engine_on, isolated_data, monkeypatch):
    site(isolated_data)
    asked = []
    real = state_store.load_many
    monkeypatch.setattr(state_store, "load_many", lambda *kinds: asked.append(kinds) or real(*kinds))
    for page, more in (("Home", {}), ("My Monitors", {}), ("Settings", {}), (nav.CONTROL, {}), (nav.CONTROL, {"control_tab": "performance"})):
        run(page, **more)
    assert asked and not any("history" in kinds for kinds in asked)
    asked.clear()
    run("History"), run(nav.CONTROL, control_tab="theatres")
    assert len(asked) == 2 and all("history" in kinds for kinds in asked)


# ── What everybody is told when something is wrong ────────────────────────
AT = datetime(2026, 9, 25, 15, 0, tzinfo=IST)


def says(**changes):
    return engine.read_status({**status(), "heartbeat_at": to_iso(AT), "last_ok_check_at": to_iso(AT), **changes})


@pytest.mark.parametrize("found, title, must", [
    (None, "Monitoring hasn't started yet", "nothing is being checked"),
    (says(heartbeat_at=to_iso(AT - timedelta(hours=2))), "Monitoring is temporarily delayed", "No checks are running right now"),
    (says(mode="stopped"), "Monitoring is switched off", "Nothing is being checked"),
    (says(mode="offline"), "Monitoring is temporarily delayed", "No checks are running right now"),
    (says(mode="quota"), "Monitoring is paused for now", "as soon as there is room again"),
    (says(source={"state": "refused"}), "BookMyShow isn't letting us check", "doesn't mean there are none"),
    (says(source={"state": "rate_limited", "until": to_iso(AT + timedelta(minutes=20))}), "Monitoring is temporarily delayed", "3:20 PM"),
    (says(source={"state": "unavailable"}), "BookMyShow isn't answering right now", "trying again automatically"),
    (says(last_ok_check_at=to_iso(AT - timedelta(hours=1))), "Monitoring is temporarily delayed", "2:00 PM")])
def test_a_failure_is_said_plainly_and_without_its_workings(found, title, must):
    m = watch(monitor_until=AT + timedelta(days=2), created_at=AT - timedelta(hours=3))
    tone, said, body = notices.for_person(found, [m], {}, AT)
    assert said == title and must in body and tone in ("bad", "warn") and not WORKINGS.search(f"{said} {body}")
    assert notices.for_person(found, [], {}, AT) is None                            # nobody is waiting for anything


def test_all_is_well_says_nothing_and_one_silent_cinema_is_named():
    m = watch(monitor_until=AT + timedelta(days=2), created_at=AT, targets=[*TWO])
    assert notices.for_person(says(), [m], {}, AT) is None
    silent = says(groups={"a": {"venue": "AMBH", "date": "20260926", "state": "unavailable"}, "b": {"venue": "PRHN", "date": "20260926", "state": "ok"}})
    _, title, body = notices.for_person(silent, [m], {}, AT)
    assert title == "AMB Cinemas isn’t responding right now" and "Your other cinemas are checked as usual" in body
    lost = record()
    lost.engine["mail"] = {"status": "uncertain"}
    assert "may not have arrived" in notices.for_person(says(), [m], {m.id: lost}, AT)[1]


def test_the_notice_is_on_home_and_my_monitors_with_a_way_for_the_administrator(engine_on, isolated_data, signed_in):
    m = watch()
    site(isolated_data, monitors=[m], states={m.id: record()}, heartbeat_at=to_iso(now_ist() - timedelta(hours=3)))
    for page in ("Home", "My Monitors"):
        app = run(page)
        assert "Monitoring is temporarily delayed" in text(app) and "notice_control" in keys(app)
    app.button(key="notice_control").click().run()
    assert app.session_state["page"] == nav.CONTROL and "Engine offline" in text(app)
    signed_in.admin = False
    app = run("Home")
    assert "Monitoring is temporarily delayed" in text(app) and "notice_control" not in keys(app)


# ── My Monitors ───────────────────────────────────────────────────────────
def four(now):
    """Running, running with tickets, paused, and stopped."""
    plain, live, resting, done = (watch(created_at=now - timedelta(minutes=i)) for i in range(4))
    resting.pause()
    done.stop()
    sale = record(Availability.AVAILABLE)
    sale.last_check_at = sale.last_success_at = now
    sale.targets["ALUC::Any format"].seen_at = now
    return [plain, live, resting, done], {plain.id: record(), live.id: sale, resting.id: record(), done.id: record()}


@pytest.mark.parametrize("tab, which", [("active", (0, 1)), ("available", (1,)), ("paused", (2,)), ("completed", (3,))])
def test_each_tab_holds_what_it_says(engine_on, isolated_data, tab, which):
    monitors, states = four(now_ist())
    site(isolated_data, monitors=monitors, states=states)
    app = run("My Monitors", monitors_tab=tab)
    assert not app.exception
    assert {k.removeprefix("detail_") for k in keys(app) if k.startswith("detail_")} == {monitors[i].id for i in which}
    labels = {b.key: b.label for b in app.button}
    assert labels["monitors_tab_active"] == "Active (2)" and labels["monitors_tab_available"] == "Tickets available (1)"


def test_an_empty_tab_says_so_and_offers_the_way_on(engine_on, isolated_data):
    site(isolated_data)
    for tab in ("active", "available", "paused", "completed"):
        app = run("My Monitors", monitors_tab=tab)
        assert not app.exception and "tr-nothing" in text(app)
    app = run("My Monitors")
    app.button(key="monitors_start").click().run()
    assert app.session_state["page"] == "Home" and app.session_state["making"] is True and "Choose a movie" in text(app)


def test_deleting_is_asked_once_and_can_be_declined(engine_on, isolated_data):
    m = watch()
    site(isolated_data, monitors=[m], states={m.id: record()})
    app = run("My Monitors")
    app.button(key=f"m_del_{m.id}").click().run()
    assert [x.id for x in load_monitors()] == [m.id] and "Delete this monitor for good?" in text(app)
    app.button(key=f"m_delno_{m.id}").click().run()
    assert f"m_delok_{m.id}" not in keys(app) and len(load_monitors()) == 1
    app.button(key=f"m_del_{m.id}").click().run()
    app.button(key=f"m_delok_{m.id}").click().run()
    assert load_monitors() == [] and not app.exception


def test_a_member_keeps_every_action_but_editing(engine_on, isolated_data, signed_in):
    m = watch()
    site(isolated_data, monitors=[m], states={m.id: record()})
    mine = {f"{k}_{m.id}" for k in ("detail", "m_pause", "m_check", "m_int", "m_ext", "m_stop", "m_del")}
    assert mine | {f"m_edit_{m.id}"} <= keys(run("My Monitors"))
    signed_in.admin = False
    shown = keys(run("My Monitors"))
    assert mine <= shown and f"m_edit_{m.id}" not in shown


def test_pausing_from_home_shows_it_under_paused(engine_on, isolated_data):
    m = watch()
    site(isolated_data, monitors=[m], states={m.id: record()})
    app = run("Home")
    app.button(key=f"pause_{m.id}").click().run()
    assert not app.exception and load_monitors()[0].is_paused
    assert f"m_resume_{m.id}" in keys(run("My Monitors", monitors_tab="paused"))


# ── Tickets ───────────────────────────────────────────────────────────────
def on_sale(now, *venues) -> MonitorState:
    targets = {f"{v}::Any format": TargetState(availability=Availability.AVAILABLE, since=now, seen_at=now, time_labels=["07:00 PM"], date_code="20260926",
                                               booking_url=f"https://in.bookmyshow.com/{v.lower()}") for v in venues}
    return MonitorState(last_check_at=now, last_success_at=now, check_count=3, success_count=3, targets=targets, engine={"groups": [], "mail": {"status": "accepted", "at": to_iso(now)}})


def drawn(monkeypatch, draw) -> str:
    out = []
    monkeypatch.setattr(C, "html", out.append)
    draw()
    return " ".join(out)


def test_every_cinema_with_tickets_has_its_own_way_to_book(monkeypatch):
    now = now_ist()
    m = watch(targets=TWO)
    both = drawn(monkeypatch, lambda: C.live_card(m, on_sale(now, "AMBH", "PRHN"), "AMBH::Any format", "PRHN::Any format"))
    assert both.count('class="show"') == 2 and "bookmyshow.com/ambh" in both and "bookmyshow.com/prhn" in both and "Still checking for new showtimes" in both
    one = drawn(monkeypatch, lambda: C.live_card(m, on_sale(now, "AMBH"), "AMBH::Any format", seen={"AMBH::Any format": ("Screen 1 · HDR by Barco", "GOLD ₹295")}))
    assert one.count('class="show"') == 1 and "Still checking Prasads Multiplex" in one and "Screen 1 · HDR by Barco" in one and "GOLD ₹295" in one
    assert "stopped" not in one.lower()


def test_two_films_with_tickets_are_both_on_home(engine_on, isolated_data):
    now = now_ist()
    first, second = watch(targets=TWO[:1]), watch(targets=TWO[1:])
    site(isolated_data, monitors=[first, second], states={first.id: on_sale(now, "AMBH"), second.id: on_sale(now, "PRHN")})
    body = text(run("Home"))
    assert body.count('class="tr-live"') == 2 and "bookmyshow.com/ambh" in body and "bookmyshow.com/prhn" in body


# ── A new monitor, step by step ───────────────────────────────────────────
@pytest.fixture
def three_cinemas(at_theatres, monkeypatch):  # noqa: F811
    movie, codes = at_theatres
    monkeypatch.setattr(engine, "builtin_venues", lambda: {c: {"name": c, "company_code": "TEST", "slug": "x"} for c in codes})
    return movie, codes


def test_from_start_monitoring_to_a_saved_monitor(engine_on, three_cinemas):  # noqa: F811
    movie, codes = three_cinemas
    app = run("Home")
    assert "Never miss your favourite show" in text(app) and app.session_state["location"] == "hyderabad"      # one city: not asked
    app.button(key="hero_start").click().run()
    assert "New monitor" in text(app) and "Never miss your favourite show" not in text(app)
    app.session_state["movie_shelf"] = "saved"
    app.run()
    app.session_state["movie_id"] = movie
    app.run()
    app.button(key="movie_continue").click().run()
    app.button(key=f"feat_{codes[0]}").click().run()
    app.button(key="th_continue").click().run()
    app.button(key="datemode_single").click().run()
    app.radio(key="eng_times_mode").set_value("Between two times").run()
    app.button(key="dates_continue").click().run()
    for box in [c.key for c in app.checkbox if (c.key or "").startswith(f"fmt_{codes[0]}_")][:1]:      # where its formats are known
        app.checkbox(key=box).check().run()
    app.button(key="fmt_continue").click().run()
    app.button(key="interval_10").click().run()
    body = text(app)
    assert not app.exception and "9:00 AM to 11:45 PM" in body and "Every 10 minutes" in body and "tester@example.com" in body
    app.button(key="start").click().run()
    assert not app.exception, [str(e) for e in app.exception]
    (saved,) = load_monitors()
    assert (saved.interval_minutes, saved.watch["time_from"], saved.watch["time_to"], len(saved.date_codes)) == (10, "0900", "2345", 1)
    assert [t.venue_code for t in saved.targets] == codes[:1]
    assert app.session_state["step"] == 1 and app.session_state["making"] is False and "Watching **" not in text(app)


def test_answers_survive_going_back_and_looking_at_another_page(engine_on, three_cinemas):  # noqa: F811
    movie, codes = three_cinemas
    app = run("Home", step=3, furthest=3, movie_id=movie, theatres=codes[:1])
    app.button(key="datemode_range").click().run()
    app.radio(key="eng_times_mode").set_value("Between two times").run()
    days = app.session_state["show_date_range"]
    app.button(key="nav_history").click().run()
    assert app.session_state["page"] == "History"
    app.button(key="nav_home").click().run()
    assert not app.exception and app.session_state["step"] == 3 and app.session_state["show_date_range"] == days
    assert app.radio(key="eng_times_mode").value == "Between two times" and len(app.session_state["show_dates"]) == 4
    app.button(key="back").click().run()
    assert app.session_state["step"] == 2 and app.session_state["theatres"] == codes[:1]


def test_another_cinema_means_the_later_steps_are_gone_through_again(engine_on, three_cinemas):  # noqa: F811
    movie, codes = three_cinemas
    app = run("Home", step=2, furthest=5, movie_id=movie, theatres=codes[:1], formats={codes[0]: [ANY_FORMAT]})
    app.button(key=f"feat_{codes[1]}").click().run()
    assert app.session_state["furthest"] == 2 and not {"step_4", "step_5"} & keys(app)
    assert app.session_state["formats"] == {codes[0]: [ANY_FORMAT]}                 # what was answered is still there


def test_cancelling_saves_nothing_and_leaves_nothing(engine_on, three_cinemas):  # noqa: F811
    movie, codes = three_cinemas
    app = run("Home", step=5, furthest=5, movie_id=movie, theatres=codes[:1], formats={codes[0]: [ANY_FORMAT]})
    app.button(key="wizard_leave").click().run()
    assert not app.exception and load_monitors() == [] and app.session_state["step"] == 1 and app.session_state["movie_id"] == ""
    assert "Never miss your favourite show" in text(app)


def test_a_day_that_has_passed_meanwhile_does_not_stop_the_page(engine_on, three_cinemas):  # noqa: F811
    movie, codes = three_cinemas
    old = now_ist().date() - timedelta(days=3)
    for step, more in ((3, {"date_mode": "single", "show_date_single": old}), (3, {"date_mode": "range", "show_date_range": (old, old)}), (5, {"until_date": old})):
        app = run("Home", step=step, furthest=5, movie_id=movie, theatres=codes[:1], formats={codes[0]: [ANY_FORMAT]}, **more)
        assert not app.exception, more


@pytest.mark.parametrize("admin, offered", [(True, [1, 2, 5, 10, 15]), (False, [n for n in policy.ENGINE_INTERVALS if n in policy.MEMBER_INTERVALS])])
def test_the_intervals_are_those_the_account_may_choose(engine_on, three_cinemas, signed_in, admin, offered):  # noqa: F811
    signed_in.admin = admin
    movie, codes = three_cinemas
    app = run("Home", step=5, furthest=5, movie_id=movie, theatres=codes[:1], formats={codes[0]: [ANY_FORMAT]})
    assert [b.key for b in app.button if (b.key or "").startswith("interval_")] == [f"interval_{n}" for n in offered]


def stored_settings(data, **fields):
    """What another device, or anything else, has put on this account's document."""
    (data / "settings.json").write_text(json.dumps({"users": {UID: fields}}))
    state_store.invalidate_cache()


# ── Preferences ───────────────────────────────────────────────────────────
def test_preferences_are_kept_and_used_by_the_next_monitor(engine_on, three_cinemas, isolated_data):  # noqa: F811
    app = run("Settings")
    app.selectbox(key="pref_interval_pick").set_value(15).run()
    app.radio(key="pref_spacing").set_value("compact").run()
    app.radio(key="pref_motion").set_value("off").run()
    app.button(key="pref_save").click().run()
    assert not app.exception and "Your preferences are saved." in text(app)
    state_store.invalidate_cache()
    assert json.loads((isolated_data / "settings.json").read_text())["users"][UID][prefs.FIELD] == {"interval": 15, "spacing": "compact", "motion": "off"}
    fresh = run("Home")                                                                # another device
    assert fresh.session_state["engine_interval"] == 15 and design.COMPACT in text(fresh) and design.STILL in text(fresh)


@pytest.mark.parametrize("raw", [None, "x", {"interval": 1}, {"interval": "5"}, {"interval": 7, "spacing": "huge", "motion": 3}, {"interval": True},
                                 {"interval": [5], "spacing": ["compact"], "motion": {"off": 1}}, {"interval": -2, "spacing": None, "motion": ""}, {"interval": 5.0}, [], 3])
def test_a_preference_nobody_may_have_is_the_default(engine_on, raw):
    assert prefs.read({prefs.FIELD: raw}, admin=False) == {"interval": policy.ENGINE_DEFAULT_INTERVAL if policy.ENGINE_DEFAULT_INTERVAL in policy.MEMBER_INTERVALS else policy.MEMBER_INTERVALS[0],
                                                           "spacing": "comfortable", "motion": "on"}


def test_other_settings_survive_a_preference(engine_on, isolated_data):
    app = run("Settings")
    app.text_input(key="settings_display_name").set_value("Ravi").run()
    app.button(key="save_display_name").click().run()
    app.button(key="pref_save").click().run()
    state_store.invalidate_cache()
    mine = json.loads((isolated_data / "settings.json").read_text())["users"][UID]
    assert mine["display_name"] == "Ravi" and mine[prefs.FIELD]["motion"] == "on"


def test_a_page_left_open_does_not_undo_what_another_device_changed(engine_on, isolated_data):
    here = run("Settings")
    stored_settings(isolated_data, display_name="Newer", avatar_key="batman", notify_email="me@example.com", added_films=[{"code": "ET1"}])
    here.radio(key="pref_spacing").set_value("compact").run()
    here.button(key="pref_save").click().run()
    mine = json.loads((isolated_data / "settings.json").read_text())["users"][UID]
    assert (mine["display_name"], mine["avatar_key"], mine["notify_email"], mine["added_films"]) == ("Newer", "batman", "me@example.com", [{"code": "ET1"}])
    assert mine[prefs.FIELD]["spacing"] == "compact"


def test_a_preference_is_one_read_and_one_write_of_ones_own_document(cloud):  # noqa: F811
    cloud.as_user("uid-a")
    state_store.save_settings({"notify_email": "a@example.com", "avatar_key": "thor"}, mirror=False)
    before = len(cloud.calls)
    prefs.keep(prefs.FIELD, {"interval": 5, "spacing": "compact", "motion": "on"}, mirror=False)
    assert [c[0] for c in cloud.calls[before:]] == ["GET", "POST"]
    doc = cloud.docs["users"]["uid-a"]
    assert doc["notify_email"] == "a@example.com" and doc["avatar_key"] == "thor" and doc["owner_uid"] == "uid-a"
    assert doc[prefs.FIELD] == {"interval": 5, "spacing": "compact", "motion": "on"}


def test_a_read_that_fails_writes_nothing_and_says_so(engine_on, isolated_data, monkeypatch):
    stored_settings(isolated_data, display_name="Kept")
    app = run("Settings")
    monkeypatch.setattr(prefs, "load_settings", lambda: (_ for _ in ()).throw(OSError("offline")))
    app.button(key="pref_save").click().run()
    assert "could not be saved" in " ".join(e.value for e in app.error) and "Your preferences are saved." not in text(app)
    assert prefs.FIELD not in json.loads((isolated_data / "settings.json").read_text())["users"][UID]


def test_a_preference_is_no_way_to_an_interval_kept_for_the_administrator(engine_on, three_cinemas, isolated_data, signed_in, monkeypatch):  # noqa: F811
    """Written past the page into the document: neither offered nor used; and made up in the session, never stored."""
    signed_in.admin = False
    stored_settings(isolated_data, **{prefs.FIELD: {"interval": 1}})
    app = run("Settings")
    assert 1 not in policy.MEMBER_INTERVALS and app.session_state["engine_interval"] in policy.MEMBER_INTERVALS
    assert app.selectbox(key="pref_interval_pick").value in policy.MEMBER_INTERVALS
    kept = []
    monkeypatch.setattr(prefs, "save_settings", lambda s, **k: kept.append(s[prefs.FIELD]))
    monkeypatch.setattr(prefs.st, "session_state", {"pref_interval_pick": 1, "pref_spacing": ["x"], "pref_motion": "off"})
    prefs._save(False, False, lambda *a: None)
    assert kept == [{"interval": policy.MEMBER_INTERVALS[0], "spacing": "comfortable", "motion": "off"}]


def test_preferences_leave_every_monitor_as_it_is(engine_on, isolated_data):
    monitors, states = four(now_ist())
    site(isolated_data, monitors=monitors, states=states)
    before = {name: (isolated_data / name).read_text() for name in ("monitors.json", "state.json")}
    app = run("Settings")
    app.selectbox(key="pref_interval_pick").set_value(15).run()
    app.button(key="pref_save").click().run()
    assert "Your preferences are saved." in text(app)
    assert before == {name: (isolated_data / name).read_text() for name in before}


# ── History ───────────────────────────────────────────────────────────────
def happened(kind, at, message="", monitor="m1", **more):
    return {"kind": kind, "at": to_iso(at), "message": message, "monitor_id": monitor, "movie": "Dune: Part Three", "language": "English", "targets": ["AMB Cinemas · HDR by Barco"], **more}


def test_the_timeline_keeps_every_event_and_folds_only_true_repeats():
    items = [happened("MAILED", AT, "Email accepted for delivery — AMB Cinemas — Back on sale: 26 Sep 7:00 PM"),
             happened("TICKETS_LIVE", AT, "AMB Cinemas — Back on sale: 26 Sep 7:00 PM"),
             happened("ERROR", AT - timedelta(minutes=5), "timeout"), happened("ERROR", AT - timedelta(minutes=70), "timeout"),
             happened("ERROR", AT - timedelta(minutes=80), "timeout", monitor="m2"),
             happened("NEW_SHOWTIME", AT - timedelta(days=1)), happened("STOPPED", AT - timedelta(days=1)), happened("CREATED", AT - timedelta(days=40)),
             happened("SOMETHING_NEW", AT - timedelta(days=41)), {"kind": "CREATED"}]
    found = timeline.events(items)
    assert sum(max(1, len(ev.times)) for ev in found) == len(items)                    # nothing is lost
    assert [len(ev.times) for ev in found if ev.kind[3] == "A check failed"] == [2, 1]
    assert found[1].kind is timeline.REOPENED and found[0].text == "AMB Cinemas — Back on sale: 26 Sep 7:00 PM"
    body = timeline.markup(found, AT)
    for said in ("Today", "Yesterday", "2 times this day", "Email sent", "Back on sale", "New showtime", "Monitoring stopped", "Something new", "Date not known"):
        assert said in body
    assert body.count('<div class="tr-tl">') == body.count('class="tr-tl-day"') == 5 and body.count("<div") == body.count("</div>")


def test_the_filters_show_their_own_and_say_when_there_is_none(engine_on, isolated_data):
    now = now_ist()
    site(isolated_data, history=[happened("TICKETS_LIVE", now, "AMB Cinemas — Tickets are live: x"), happened("CREATED", now)])
    app = run("History")
    assert "Tickets found" in text(app) and "Monitoring started" in text(app)
    app.button(key="history_filter_started").click().run()
    assert "Tickets found" not in text(app) and "Monitoring started" in text(app)
    app.button(key="history_filter_errors").click().run()
    assert "Nothing of this kind yet" in text(app) and not app.exception
    site(isolated_data)
    assert "Nothing here yet" in text(run("History"))


def test_the_timeline_is_newest_first_however_it_is_stored_and_shows_the_films_poster():
    found = timeline.events([happened("CREATED", AT - timedelta(hours=5)), happened("MAILED", AT, "b"), {"kind": "STOPPED", "monitor_id": "gone"}], posters={"m1": "https://in.bmscdn.com/x.jpg"})
    assert [ev.at for ev in found] == [AT, AT - timedelta(hours=5), None] and [bool(ev.poster_url) for ev in found] == [True, True, False]


def test_the_phones_bar_says_the_page_and_nothing_can_be_smuggled_into_it():
    assert '--tr-page:"My Monitors"' in design.bar_title("My Monitors")
    assert design.bar_title('x";}</style><script>').count("<") == 2 and "script>" not in design.bar_title('x";}</style><script>')


def test_what_a_film_is_called_cannot_change_the_page():
    evil = '<img src=x onerror=alert(1)>'
    body = timeline.markup(timeline.events([happened("CREATED", AT, movie=evil, targets=[evil], language=evil)]), AT)
    assert "<img src=x" not in body and "&lt;img" in body


def test_the_engine_control_page_shows_no_secret_or_address(engine_on, isolated_data):
    from tests.test_engine_site import SECRET, URL

    site(isolated_data, history=[])
    for tab in control.TABS:
        page = run(nav.CONTROL, control_tab=tab).main
        body = " ".join([*(m.value for m in page.markdown), *(c.value for c in page.caption), *(t.value or "" for t in page.text_input), *(b.help or "" for b in page.button)])
        assert SECRET not in body and URL not in body and "tester@example.com" not in body, tab


def test_stopped_is_completed_and_said(engine_on, isolated_data):
    m = watch()
    site(isolated_data, monitors=[m], states={m.id: record()})
    app = run("My Monitors")
    app.button(key=f"m_stop_{m.id}").click().run()
    assert load_monitors()[0].status is MonitorStatus.STOPPED and "under Completed" in text(app)


@pytest.mark.parametrize("url, there", [("https://movie-ticket-radar.streamlit.app/~/+/?x=1", True), ("http://localhost:8501/", False), (None, False),
                                        ("https://example.com/?u=.streamlit.app", False), ("https://streamlit.app.example.com/", False)])
def test_the_bar_makes_room_for_the_hostings_badge_only_there(monkeypatch, url, there):
    assert design.hosted(url) is there
    monkeypatch.setattr(design.st, "context", type("Context", (), {"url": url})())
    assert ("--tr-badge:46px" in design._badge()) is there


def test_on_the_hosting_the_page_gets_that_room(engine_on, isolated_data, monkeypatch):
    assert "--tr-badge:46px" not in text(run("Home"))
    monkeypatch.setattr(design, "hosted", lambda url: True)
    assert "--tr-badge:46px" in text(run("Home"))
