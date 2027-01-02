"""The website's side of the Apps Script engine: what it saves, what it asks,
and what it shows. The engine itself is tested in ``engine/test`` (Node.js)
and the rules in ``tests/firestore_rules``. Nothing here reaches a network."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest

from config import firestore as fs
from config.timezone import fmt_time, now_ist, to_iso
from monitor import dispatch, engine, engine_catalogue, policy
from monitor import state as state_mod
from monitor.models import ANY_FORMAT, Availability, Monitor, MonitorStatus, MovieRef, TheatreTarget
from monitor.state import MonitorState, Scope, TargetState, get_monitor, load_monitors, upsert_monitor
from ui import components as C
from ui import detail, engine_panel, flow
from tests.test_app import run, seeded, text  # noqa: F401 - the fixture is used by name

ROOT = Path(__file__).resolve().parent.parent
URL = "https://script.google.com/macros/s/AKfycbTESTTESTTESTTESTTEST_-1/exec"
SECRET = "a-test-secret-of-more-than-32-characters"
UID = "uid-test-1"


@pytest.fixture(autouse=True)
def nobody_stays_signed_in():
    yield
    state_mod.set_scope_provider(None)


@pytest.fixture
def engine_on(monkeypatch):
    monkeypatch.setenv("TICKETRADAR_ENGINE_ENABLED", "1")
    monkeypatch.setenv("TICKETRADAR_ENGINE_URL", URL)
    monkeypatch.setenv("TICKETRADAR_ENGINE_SECRET", SECRET)
    calls = []
    monkeypatch.setattr(engine, "_call", lambda url, body, timeout: calls.append((url, body)) or {"ok": True, "valid": 1})
    monkeypatch.setattr(engine.wake, "__kwdefaults__", {**engine.wake.__kwdefaults__, "call": lambda *a: engine._call(*a)})
    from ui import catalogue_view

    engine_panel._venues.clear()
    catalogue_view._engine_read.clear()
    yield calls
    engine_panel._venues.clear()
    catalogue_view._engine_read.clear()


def watch(**changes) -> Monitor:
    base = dict(movie=MovieRef("bookmyshow", "ET00439706", "Test Film", "HYD", "hyderabad", language="English"),
                targets=[TheatreTarget("ALUC", "ALLU Cinemas", "Kokapet", ANY_FORMAT)], interval_minutes=5,
                monitor_until=now_ist() + timedelta(days=3), notify_email="tester@example.com", owner_uid=UID,
                date_codes=["20260926"], engine="v3", watch={"high_priority": True})
    return Monitor(**{**base, **changes})


def status(**changes) -> dict:
    at = now_ist()
    gid = "ALUC-ALCC-20260926"
    return {"version": "3.0.0", "heartbeat_at": to_iso(at), "mode": "ok", "active_monitors": 1, "last_ok_check_at": to_iso(at),
            "source": {"state": "ok"}, "groups": {gid: {"venue": "ALUC", "date": "20260926", "last_try": to_iso(at), "last_ok": to_iso(at),
                                                        "state": "ok", "wanted_minutes": 5, "effective_minutes": 5, "high_priority": False}},
            "venues": {"ALUC": {"name": "ALLU Cinemas", "company": "ALCC", "state": "verified"}},
            "quota": {"fetches": 3200, "fetch_target": 16000, "fetch_limit": 20000, "runtime_s": 1500, "runtime_target_s": 4320, "mail_left": 97,
                      "mail_reserve": 10, "mail_limit": 100, "step": 0, "reason": ""},
            "catalogue": {"slot": f"{at:%Y%m%d}{at.hour // 6 * 6:02d}", "state": "complete", "read": 15, "wanted": 15, "complete_at": to_iso(at)}, **changes}


def record(availability=Availability.SOLD_OUT, **changes) -> MonitorState:
    at = now_ist() - timedelta(minutes=9)
    return MonitorState(last_check_at=at, last_success_at=at, check_count=3, success_count=3,
                        targets={"ALUC::Any format": TargetState(availability=availability, since=at, seen_at=at)},
                        engine={"groups": ["ALUC-ALCC-20260926"], "effective_minutes": 5, "wanted_minutes": 5}, **changes)


# ── Off means as before ───────────────────────────────────────────────────
def test_while_it_is_off_nothing_of_it_is_there(seeded):
    assert not engine.enabled() and engine.wake("a" * 12)[0] is False
    plain = watch(engine="", watch={}, interval_minutes=10).to_dict()
    assert not {"engine", "watch", "paused_at"} & set(plain) and "screen" not in plain["targets"][0]
    for page in ("Home", "My Monitors", "Settings"):
        app = run(page)
        assert not app.exception and "Monitoring engine" not in text(app)


# ── What is saved ─────────────────────────────────────────────────────────
def test_secrets_are_read_on_the_page_and_nowhere_else(monkeypatch):
    """Outside a page run Streamlit's secrets would be loaded into a worker."""
    import streamlit as st

    monkeypatch.setattr(st, "secrets", {"engine": {"enabled": True, "url": URL, "secret": SECRET}})
    assert not engine.enabled()
    from streamlit.testing.v1 import AppTest

    app = AppTest.from_string("import streamlit as st\nfrom monitor import engine\nst.text(engine.settings().can_wake)")
    app.secrets["engine"] = {"enabled": True, "url": URL, "secret": SECRET}
    assert app.run().text[0].value == "True"


def test_an_engine_monitor_survives_storage_and_reads_as_stopped_to_older_code():
    m = watch(targets=[TheatreTarget("ALUC", "ALLU Cinemas", "", "Dolby Cinema", "SCREEN 1")])
    m.pause()
    back = Monitor.from_dict(fs.decode(fs.encode(m.to_dict())))
    assert back.to_dict() == m.to_dict() and back.is_paused and back.targets[0].key == "ALUC::Dolby Cinema::SCREEN 1"
    assert back.status is MonitorStatus.STOPPED and not back.is_running()
    back.resume()
    assert back.is_running() and not back.is_paused


@pytest.mark.parametrize("change, wrong", [
    ({"interval_minutes": 1}, ""), ({"interval_minutes": 15}, ""), ({"interval_minutes": 3}, "interval"), ({"interval_minutes": 30}, "interval"),
    ({"engine": "v4"}, "engine"), ({"watch": {"url": "x"}}, "settings"), ({"watch": {"times": ["2500"]}}, "settings"),
    ({"watch": {"repeat_minutes": 5}}, "settings"), ({"watch": {"time_from": "2000", "time_to": "1000"}}, "end before"),
    ({"date_codes": [f"202701{d:02d}" for d in range(1, 32)] + ["20270201"]}, "dates"), ({"engine": "", "watch": {}, "interval_minutes": 1}, "interval")])
def test_the_bounds_of_an_engine_monitor(change, wrong):
    said = policy.shape_problem(watch(**change))
    assert (wrong in said) if wrong else said == ""


def test_the_worker_leaves_the_engines_monitors_alone():
    screened = policy.screen([watch(), watch(engine="", watch={}, interval_minutes=10)], at=now_ist(), resolver=policy.LOCAL)
    assert len(screened.eligible) == 1 and not screened.eligible[0].on_engine and len(screened.rejected) == 1
    assert policy.unknown_fields(watch(engine="", watch={}).to_dict() | {"watch": {}}) == {"watch"}


class Store:
    """Firestore's REST surface as far as these calls use it."""

    def __init__(self, monitor: Monitor):
        self.doc, self.bodies = fs.encode(monitor.to_dict())["mapValue"]["fields"], []

    def __call__(self, method, url, token, body):
        if url.endswith(":commit"):
            self.bodies.append(body["writes"])
            for w in body["writes"]:
                if "update" in w and "/monitors/" in w["update"]["name"]:
                    self.doc = {**(self.doc if "updateMask" in w else {}), **w["update"]["fields"]}
            return 200, {}
        name = "projects/p/databases/(default)/documents/monitors/" + fs.decode(self.doc["id"])
        if url.endswith(":runQuery"):
            return 200, [{"document": {"name": name, "fields": self.doc}}] if body["structuredQuery"]["from"][0]["collectionId"] == "monitors" else []
        return (200, {"name": name, "fields": self.doc, "updateTime": "t1"}) if "/monitors/" in url else (404, {})

    @property
    def stamps(self):
        return [w for writes in self.bodies for w in writes if "updateTransforms" in w]


@pytest.fixture
def firestore(monkeypatch):
    def make(monitor: Monitor, uid: str = UID, admin: bool = True) -> Store:
        store = Store(monitor)
        monkeypatch.setattr(state_mod, "_transport", store)
        monkeypatch.setattr(state_mod, "_scope_provider", lambda: Scope("p", uid, lambda: "t", admin=admin, email="tester@example.com"))
        return store
    return make


@pytest.mark.parametrize("change", [
    lambda m: upsert_monitor(m), lambda m: state_mod.stop_monitor(m.id), lambda m: state_mod.pause_monitor(m.id),
    lambda m: state_mod.extend_monitor_by(m.id, 1), lambda m: state_mod.change_interval(m.id, 1, seen=5),
    lambda m: state_mod.record_retry(m.id, ok=True), lambda m: state_mod.delete_monitor(m.id), lambda m: state_mod.delete_all_monitors(),
    lambda m: state_mod.edit_monitor(m.id, {"date_codes": ["20260927"]}, seen={})])
def test_every_change_tells_the_engine_in_the_same_commit_with_the_servers_time(firestore, change):
    m = watch()
    store = firestore(m)
    change(m)
    (stamp,) = store.stamps
    assert stamp == {"update": {"name": f"projects/p/databases/(default)/documents/config_rev/{UID}", "fields": {"owner_uid": {"stringValue": UID}}},
                     "updateTransforms": [{"fieldPath": "at", "setToServerValue": "REQUEST_TIME"}]}
    writes = next(w for w in store.bodies if stamp in w)
    assert any("/monitors/" in (w.get("delete") or w.get("update", {}).get("name", "")) for w in writes)


def test_a_change_of_the_workers_monitor_is_written_as_it_always_was(firestore):
    m = watch(engine="", watch={}, interval_minutes=10)
    store = firestore(m)
    state_mod.change_interval(m.id, 5, seen=10)
    state_mod.stop_monitor(m.id)
    assert not store.stamps


def test_pause_resume_edit_and_move():
    m = watch()
    upsert_monitor(m, mirror=False)
    assert state_mod.pause_monitor(m.id) == "paused" and get_monitor(m.id).is_paused
    assert state_mod.pause_monitor(m.id) == "finished" and state_mod.resume_monitor(m.id) == "resumed"
    assert get_monitor(m.id).is_running() and state_mod.resume_monitor(m.id) == "running"
    seen = {"date_codes": ["20260926"]}
    assert state_mod.edit_monitor(m.id, {"date_codes": ["20260927"]}, seen=seen) == "changed"
    assert state_mod.edit_monitor(m.id, {"date_codes": ["20260928"]}, seen=seen) == "other"
    assert state_mod.edit_monitor(m.id, {"date_codes": ["20260927"]}, seen={}) == "same"
    with pytest.raises(policy.MonitorNotAllowed):
        state_mod.edit_monitor(m.id, {"watch": {"repeat_minutes": 1}}, seen={})
    with pytest.raises(ValueError):
        state_mod.edit_monitor(m.id, {"owner_uid": "x"}, seen={})
    old = watch(engine="", watch={}, interval_minutes=30)
    upsert_monitor(old, mirror=False)
    assert state_mod.move_to_engine(old.id) == "moved" and get_monitor(old.id).on_engine and get_monitor(old.id).interval_minutes == 15
    assert state_mod.move_to_engine(old.id) == "finished" and state_mod.pause_monitor("0" * 12) == "missing"


def test_an_ordinary_account_may_pause_but_not_edit_or_move(firestore):
    m = watch(interval_minutes=10)
    firestore(m, admin=False)
    assert state_mod.pause_monitor(m.id) == "paused"
    for forbidden in (lambda: state_mod.edit_monitor(m.id, {"date_codes": []}, seen={}), lambda: state_mod.move_to_engine(m.id),
                      lambda: state_mod.save_engine_venue("SOME", {"company_code": "TEST", "name": "x"})):
        with pytest.raises(policy.MonitorNotAllowed):
            forbidden()


# ── "Check now" ───────────────────────────────────────────────────────────
@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node.js")
def test_the_engine_accepts_what_the_website_signs_and_nothing_altered():
    script = """
      const { World } = require(process.argv[1]); const w = new World(); w.start(); const now = Math.floor(w.now / 1000);
      const post = m => JSON.parse(w.call('doPost', { postData: { contents: JSON.stringify(m) } }).t);
      process.stdin.on('data', d => { const m = JSON.parse(d); w.now = Number(m.ts) * 1000 + 1500; console.log(JSON.stringify([post({ ...m, monitor_id: 'b'.repeat(12) }).ok, post(m).ok, post(m).why])); });"""
    message = engine.signed("a" * 12, SECRET)
    out = subprocess.run(["node", "-e", script, str(ROOT / "engine" / "test" / "world.js")], input=json.dumps(message), capture_output=True, text=True, check=True)
    assert json.loads(out.stdout) == [False, True, "seen"]


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node.js")
def test_what_the_website_saves_is_checked_at_the_interval_it_says():
    """Each of the five intervals, five without a choice, and every minute in
    the hours before the show: saved by Python, run by the engine itself."""
    script = """
      const { World, iso } = require(process.argv[1]);
      process.stdin.on('data', d => console.log(JSON.stringify(JSON.parse(d).map(([start, doc]) => {
        const w = new World(start, { props: { CONFIG: '{"catalogueDays":0}' } }); w.owners[doc.owner_uid] = { email: 'a@example.com', emailVerified: true, customAttributes: '{"admin":true}' };
        w.save(doc.id, { ...doc, monitor_until: iso(w.now + 4 * 864e5) }).start().run(60); return w.asked.length; }))));"""
    def saved(**changes):
        return Monitor.from_dict(fs.decode(fs.encode(watch(date_codes=["20270105"], **changes).to_dict()))).to_dict()

    chosen = {"time_from": "1200", "time_to": "1500", "high_priority": True, "high_window_min": 240}
    unset = saved()
    del unset["interval_minutes"]
    cases = [("2027-01-04T10:00:00+05:30", saved(interval_minutes=n)) for n in policy.ENGINE_INTERVALS] + [
        ("2027-01-04T10:00:00+05:30", unset),
        ("2027-01-05T06:55:00+05:30", saved(interval_minutes=15, watch=chosen)),                                 # before the window
        ("2027-01-05T08:00:00+05:30", saved(interval_minutes=15, watch=chosen)),                                 # in it, no show listed
        ("2027-01-05T10:00:00+05:30", saved(interval_minutes=15, watch={**chosen, "high_window_min": 60})),      # a shorter one
        ("2027-01-05T08:00:00+05:30", saved(interval_minutes=15, watch={**chosen, "high_priority": False}))]
    out = subprocess.run(["node", "-e", script, str(ROOT / "engine" / "test" / "world.js")], input=json.dumps(cases), capture_output=True, text=True, check=True)
    assert json.loads(out.stdout) == [60, 30, 12, 6, 4, 12, 4, 60, 4, 4]


def test_a_call_names_one_monitor_and_goes_only_to_google(engine_on, monkeypatch):
    assert engine.wake("a" * 12) == (True, "The engine is checking now.")
    (url, body), = engine_on
    assert url == URL and set(body) == {"v", "action", "monitor_id", "ts", "nonce", "sig"} and SECRET not in json.dumps(body)
    for bad in ("http://script.google.com/macros/s/AKfycbTESTTESTTESTTESTTEST/exec", "https://evil.example/macros/s/AKfycbTESTTESTTESTTESTTEST/exec", ""):
        monkeypatch.setenv("TICKETRADAR_ENGINE_URL", bad)
        assert not engine.settings().can_wake and engine.wake("a" * 12)[0] is True and len(engine_on) == 1


def test_the_answers_second_address_is_followed_only_to_googles_own(monkeypatch):
    import requests

    class Reply:
        def __init__(self, code, where="", body=None):
            self.status_code, self.headers, self._body = code, {"Location": where}, body

        def json(self):
            return self._body

    asked = []
    monkeypatch.setattr(requests, "get", lambda url, **k: asked.append(url) or Reply(200, body={"ok": True}))
    for where, want in (("https://script.googleusercontent.com/x", {"ok": True}), ("https://evil.example/x", {}), ("http://script.googleusercontent.com/x", {})):
        monkeypatch.setattr(requests, "post", lambda url, **k: Reply(302, where))
        assert engine._call(URL, {}, 1) == want
    assert asked == ["https://script.googleusercontent.com/x"]


def test_a_call_that_fails_or_hangs_is_no_problem_of_the_monitor(engine_on):
    def broken(*_):
        raise OSError("no network")
    ok, said = engine.wake("a" * 12, call=broken)
    assert ok and "within three minutes" in said
    import threading
    import time

    release, began = threading.Event(), time.monotonic()
    assert engine.wake("a" * 12, call=lambda *_: release.wait(20) and {} or {}, wait=0.2)[0] and time.monotonic() - began < 5
    release.set()


def test_check_now_goes_to_the_engine_only_for_ones_own_running_monitor(engine_on, monkeypatch):
    m = watch()
    monkeypatch.setattr(state_mod, "_scope_provider", lambda: Scope("", UID, lambda: "t", firestore_enabled=False, admin=True, email="tester@example.com"))
    upsert_monitor(m, mirror=False)
    assert dispatch.check_now(m.id)[0] and engine_on[0][1]["monitor_id"] == m.id
    with pytest.raises(dispatch.DispatchNotAllowed):
        dispatch.check_now("0" * 12)
    state_mod.pause_monitor(m.id)
    with pytest.raises(dispatch.DispatchNotAllowed):
        dispatch.check_now(m.id)


# ── What is shown ─────────────────────────────────────────────────────────
def shown(raw, state=None, monitor=None):
    m = monitor or watch()
    states = engine.overlay([m], {m.id: state or record()}, engine.read_status(raw), now_ist())
    return C.phase_for(m, states[m.id]), states[m.id], m


def test_the_words_on_the_card():
    old = to_iso(now_ist() - timedelta(minutes=30))
    assert shown(status())[0].label == "TICKETS UNAVAILABLE"
    assert shown(status(), record(Availability.SHOW_NOT_AVAILABLE))[0].label == "SHOW NOT FOUND"
    assert shown(status(), record(Availability.AVAILABLE))[0].label == "TICKETS AVAILABLE"
    assert shown(status(heartbeat_at=old), record(Availability.AVAILABLE))[0].label == "NOT CHECKING NOW"
    assert shown(None)[0].label == "NOT CHECKING NOW" and shown(status(mode="stopped"))[0].label == "NOT CHECKING NOW"
    assert shown(status(source={"state": "refused", "refused_at": old}))[0].label == "BLOCKED"
    assert shown(status(source={"state": "rate_limited", "until": to_iso(now_ist() + timedelta(minutes=30))}))[0].label == "PAUSED"
    assert shown(status(source={"state": "not_authorised"}))[0].label == "ON HOLD"
    assert shown(status(groups={}), MonitorState(engine={"groups": []}))[0].label == "WAITING FOR FIRST CHECK"
    paused = watch()
    paused.pause()
    assert shown(status(), monitor=paused)[0].label == "PAUSED"
    rejected = MonitorState(engine={"state": "rejected"}, last_error="Not monitored: its owner has no account.", consecutive_errors=1)
    phase, state, m = shown(status(), rejected)
    assert phase.label == "NOT MONITORED" and "no account" in C.problems_for(m, state)[0][1]


def test_a_heartbeat_is_never_shown_as_a_check():
    _, state, _ = shown(status(groups={"ALUC-ALCC-20260926": {"last_try": to_iso(now_ist()), "last_ok": None, "effective_minutes": 5}}), MonitorState(
        engine={"groups": ["ALUC-ALCC-20260926"]}))
    assert state.last_success_at is None
    two = record()
    two.engine["groups"] = ["ALUC-ALCC-20260926", "AMBH-ASMB-20260926"]
    before = two.last_success_at
    raw = status()
    raw["groups"]["AMBH-ASMB-20260926"] = {"last_ok": to_iso(before - timedelta(hours=1)), "effective_minutes": 5}
    assert shown(raw, two)[1].last_success_at == before, "one theatre does not speak for the other"


def test_no_countdown_runs_to_a_check_nobody_will_make():
    old = to_iso(now_ist() - timedelta(minutes=30))
    _, state, m = shown(status(heartbeat_at=old))
    assert C.next_check_text(m, state, now_ist())[0] == "when the engine is back"
    assert "none while it is off" in engine_panel.markup(engine.read_status(status(heartbeat_at=old)), [m], now_ist())
    _, state, m = shown(status())
    assert C.next_check_text(m, state, now_ist())[0] == f"about {fmt_time(now_ist() + timedelta(minutes=5))}"


@pytest.mark.parametrize("changes, tone, words", [
    ({}, "ok", "Engine online"), ({"active_monitors": 0}, "info", "nothing to watch"), ({"last_ok_check_at": None}, "warn", "no answer yet"),
    ({"mode": "stopped"}, "warn", "owner stopped it"), ({"source": {"state": "refused"}}, "bad", "refuses"), ({"mode": "quota"}, "bad", "quota"), ({"mode": "offline"}, "bad", "unreachable"),
    ({"source": {"state": "not_authorised"}}, "warn", "owner"), ({"source": {"state": "unavailable"}}, "warn", "not answering"),
    ({"heartbeat_at": "2026-09-25T20:00:00+05:30"}, "bad", "offline")])
def test_the_engines_headline(changes, tone, words):
    raw = status(**changes)
    said = engine.headline(engine.read_status(raw), raw["active_monitors"], now_ist())
    assert said[0] == tone and words in said[1] + said[2]


def test_a_slower_pace_is_shown_with_its_reason_and_high_priority_as_such():
    raw = status()
    group = raw["groups"]["ALUC-ALCC-20260926"]
    group.update(effective_minutes=12)
    state = record()
    state.engine["reason"] = "daily runtime budget"
    _, state, m = shown(raw, state)
    assert engine.every(m, state) == 12 and C.pace_note(m, state).startswith("Checked a little less often for now")
    group.update(effective_minutes=1, wanted_minutes=1, high_priority=True)
    _, state, m = shown(raw)
    assert C.pace_note(m, state) == "Checked more often: a show you chose begins soon."


def paced(chosen, now, *, reason="", at=None, **group):
    """A monitor of one cinema as the page gets it: from 3.1 without, from 3.2
    with what was chosen and when it is due."""
    raw, state = status(), record()
    raw["groups"]["ALUC-ALCC-20260926"].update(effective_minutes=now, **{"wanted_minutes": chosen, **group})
    state.engine["reason"] = reason
    _, state, m = shown(raw, state, watch(interval_minutes=chosen))
    return engine.pace(m, state), state, m, raw


def test_what_was_asked_for_and_what_is_done_are_said_apart(capsys, monkeypatch):
    drawn = []
    monkeypatch.setattr(C, "html", drawn.append)
    for newer in ({}, {"chosen_minutes": 2, "next_at": to_iso(now_ist() + timedelta(minutes=11))}):      # 3.1, then 3.2
        p, state, m, raw = paced(2, 12, reason="daily runtime budget", **newer)
        assert (p.chosen, p.now, p.why, p.tone) == (2, 12, "Daily runtime budget protection", "amber") and "by itself" in p.more
        for card in (C.active_monitor_card, C.monitor_card):
            drawn.clear()
            card(m, state)
            words = re.sub(r"<[^>]+>|\s+", " ", drawn[0])
            words = re.sub(r"\s+", " ", words)
            assert ("Requested interval 2 minutes" in words and "Current interval 12 minutes" in words) if card is C.monitor_card else "Every 12 min" in words and "You chose every 2 minutes" in drawn[0]
            assert "Checked a little less often for now" in words and "udget" not in words and "About every" not in words and "Checks run" not in words
        facts = detail._engine_facts(m, state)
        assert "12 minutes" in facts and "Checked a little less often for now" in facts and "udget" not in facts
        whole = engine_panel.markup(engine.read_status(raw), [m], now_ist())
        assert "Requested interval" in whole and "2 min" in whole and "12 min" in whole
        assert engine_panel.why_pace(engine.read_status(raw))[0] == "wait"


def test_a_pace_that_is_kept_or_faster_is_not_called_a_slowdown():
    p, state, m, raw = paced(5, 5)
    assert (p.chosen, p.now, p.why, p.more) == (5, 5, "", "") and engine.slower_because(m, state) == "" and engine_panel.why_pace(engine.read_status(raw))[0] == "ok"
    assert paced(5, 1, wanted_minutes=1, high_priority=True)[0].why == "Pre-show priority"
    # Two minutes chosen and kept; only the extra checks before a show wait.
    p, state, m, raw = paced(2, 2, wanted_minutes=1, high_priority=True, chosen_minutes=2, reason="daily runtime budget")
    assert (p.now, p.why, p.tone) == (2, "", "") and "wait for room" in p.more and engine.slower_because(m, state) == ""
    raw["quota"]["reason"] = "runtime"
    assert engine_panel.why_pace(engine.read_status(raw)) == ("info", "Every chosen interval is kept. The extra checks before a show come less often for now: "
                                                              "the daily runtime budget has no room for more.")
    assert paced(10, 2)[0].why == "Shared checks"


def test_an_ordinary_account_is_told_its_own_shortest_interval():
    _, state, m, _ = paced(5, 10)
    state.engine["chosen_minutes"] = 10                # as the engine took it
    p = engine.pace(m, state)
    assert (p.chosen, p.now, p.why) == (10, 10, "")


@pytest.mark.parametrize("due, words", [(4, "about "), (-1, "due now"), (-4, "due, waiting for the engine")])
def test_the_next_check_is_the_engines_own_time_and_late_is_called_late(due, words):
    _, state, m, _ = paced(5, 5, next_at=to_iso(now_ist() + timedelta(minutes=due)))
    assert C.next_check_text(m, state, now_ist())[0].startswith(words)
    m = watch(monitor_until=now_ist() + timedelta(minutes=2))
    assert due < 0 or C.next_check_text(m, state, now_ist())[0] == "none — it ends first"


def test_of_two_cinemas_each_says_when_it_answered():
    raw, two = status(), record(Availability.AVAILABLE)
    two.targets["AMBH::Any format"] = TargetState(availability=Availability.SHOW_NOT_AVAILABLE)
    two.engine["groups"] = ["ALUC-ALCC-20260926", "AMBH-ASMB-20260926"]
    raw["groups"]["AMBH-ASMB-20260926"] = {"venue": "AMBH", "last_ok": None, "last_try": to_iso(now_ist()), "effective_minutes": 5}
    m = watch(targets=[TheatreTarget("ALUC", "ALLU Cinemas", "", ANY_FORMAT), TheatreTarget("AMBH", "AMB Cinemas", "", ANY_FORMAT)])
    _, state, _ = shown(raw, two, m)
    rows = [C.target_row_markup(m, state, t) for t in m.targets]
    assert "answered " in rows[0] and "no answer yet" in rows[1]


def test_the_diagnostics_tell_measured_from_estimated_with_both_engines_and_nothing_private():
    plain = dict(engine_panel.diagnostic_rows(engine.read_status(status())))
    assert any("measured" in k for k in plain) and any("estimated" in k for k in plain) and not any("averages" in k for k in plain)
    raw = status(version="3.2.0", pace={"rest_s": 0.3, "idle_s": 1.4, "ask_s": 2.6, "per_date_s": 0.2, "extra_s": 0.1, "startup_s": 0.4, "runs": {"rest": 9, "idle": 4, "ask": 30}, "recent_s": [2.4, 2.9]},
                 last_failure={"at": to_iso(now_ist()), "venue": "AMBH", "date": "20260926", "why": "HTTP 502"}, url="https://script.google.com/macros/s/SECRET/exec", key="PRIVATE", owner="someone@example.com")
    raw["quota"].update(slowed="chosen", reason="runtime", floor=[5, 3], forecast_runtime_s=4100, forecast_fetches=5000)
    raw["groups"]["ALUC-ALCC-20260926"].update(chosen_minutes=2, monitors=3)
    found = dict(engine_panel.diagnostic_rows(engine.read_status(raw)))
    said = repr(found)
    for words in ("yes, below what was chosen", "daily runtime budget", "5 min, 3 min before a show", "2 of 3 watches share", "2.6 s (from 30 runs)", "HTTP 502", "68 min", "2.4 s, 2.9 s"):
        assert words in said, words
    assert not re.search("SECRET|PRIVATE|example.com|script.google", said)
    for bad in ({"pace": 3, "last_failure": [], "quota": {"floor": "x"}}, {"pace": {"runs": 1, "recent_s": ["a"]}}):
        engine_panel.diagnostic_rows(engine.read_status(bad))


def test_accepted_is_never_called_delivered():
    for said, word in (("accepted", "accepted for delivery"), ("retry", "tried again"), ("failed", "failed"), ("uncertain", "not confirmed"), ("", "pending")):
        state = record(Availability.AVAILABLE)
        state.engine["mail"] = {"status": said, "at": to_iso(now_ist())}
        label = C.email_status(watch(), state, state.targets["ALUC::Any format"])[0]
        assert word in label and "delivered" not in label


def test_unreadable_status_never_breaks_a_page():
    for raw in ({"groups": 5, "quota": "x", "venues": [1], "source": None, "heartbeat_at": 3}, {"a": 1}, [], "x", None):
        markup = engine_panel.markup(engine.read_status(raw), [watch()], now_ist())
        assert ">Offline<" in markup
        shown(raw)


# ── Theatres and catalogue ────────────────────────────────────────────────
def test_theatres_are_listed_only_with_both_codes_and_verified_only_by_an_answer():
    read = engine.read_status(status())
    assert set(engine.builtin_venues()) == {"ALUC", "AMBH", "PRHN"}
    assert engine.venue_state("ALUC", read) == "verified" and engine.venue_state("AMBH", read) == "unverified" and engine.venue_state("ACAS", read) == "unsupported"
    added = {"ACAS": {"company_code": "TEST", "name": "AAA"}, "BAD!": {"company_code": "TEST"}, "PVHM": {"company_code": "a b"}, "ALUC": {"company_code": "ALCC", "enabled": False}}
    assert set(engine.venues(added)) == {"ALUC", "AMBH", "PRHN", "ACAS"}
    assert engine_panel.add_theatre("x", "TEST", "A", "")[0] == "error" and engine_panel.add_theatre("ACAS", "TEST", "A", "../x")[0] == "error"


DAY = {"kind": "day", "venue": "ALUC", "date": "20270105", "read_at": "2026-12-31T06:00:00+05:30"}
FILM = {"title": "Known Film", "name": "Known Film (English)", "code": "ET00000001", "formats": ["DOLBY CINEMA 3D"], "screens": ["SCREEN 1"], "times": ["1920"],
        "categories": [{"area": "0000000003", "name": "3D GOLD", "price": 395, "screen": "SCREEN 1"}]}


def entries():
    return [{"movie": {"platform": "bookmyshow", "event_code": "ET00000001", "title": "Known Film", "region_code": "HYD", "region_slug": "hyderabad", "city": "Hyderabad",
                       "language": "English", "poster_url": "https://in.bmscdn.com/x.jpg", "source_url": "", "variants": []},
             "venues": [{"code": "AMBH", "name": "AMB Cinemas", "area": "Gachibowli", "formats": ["2D"], "categories": []}],
             "listings": {"20270105": {"AMBH": ["2D"], "ALUC": ["Laser"]}}, "bookable_dates": ["20270105"], "resolved_at": "2026-12-25T00:00:00+05:30"}]


def test_the_engines_readings_add_to_the_catalogue_and_take_nothing_away():
    before = entries()
    new = {**FILM, "title": "New Film", "name": "New Film (Telugu)", "code": "ET00000077", "formats": ["2D"]}
    sibling = {**FILM, "code": "ET00000002", "formats": ["MS INFVSN 3D"]}
    known, added = engine_catalogue.merged(before, [{**DAY, "films": [FILM, sibling, new, {"title": "No code"}, "x"]}], "hyderabad")
    assert before == entries(), "the given entries are not touched"
    assert known["movie"]["poster_url"] and known["listings"]["20270105"] == {"AMBH": ["2D"], "ALUC": ["Dolby Cinema 3D", "Ms Infvsn 3D", "Infinity Vision 3D"][:1] + known["listings"]["20270105"]["ALUC"][1:]}
    assert ["ET00000002", known["movie"]["variants"][0][1]] in known["movie"]["variants"]
    assert {v["code"] for v in known["venues"]} == {"AMBH", "ALUC"} and known["venues"][1]["categories"][0]["area_code"] == "0000000003"
    assert added["movie"]["title"] == "New Film" and added["movie"]["language"] == "Telugu" and added["partial"] and added["listings"] == {"20270105": {"ALUC": ["2D"]}}
    empty, = engine_catalogue.merged(before, [{**DAY, "films": []}], "hyderabad")
    assert empty["listings"]["20270105"] == {"AMBH": ["2D"]}, "a day that was read and is empty is empty there, and only there"
    assert engine_catalogue.merged(before, [], "hyderabad") is before and engine_catalogue.merged(before, [DAY], "pune") is before
    assert engine_catalogue.days({"a": {"kind": "index"}, "b": 5, "c": {**DAY, "films": []}, "d": {**DAY, "venue": "../x", "films": []}}) == [{**DAY, "films": []}]


# ── The page ──────────────────────────────────────────────────────────────
@pytest.fixture
def at_theatres(seeded, isolated_data):
    (isolated_data / "engine_status.local.json").write_text(json.dumps(status()), encoding="utf-8")
    from monitor import catalogue

    codes = [v.code for v in catalogue.venues_from_entry(catalogue.find_entry(seeded))]
    return seeded, codes


def wizard(movie, codes, **more):
    return run(step=5, furthest=5, location="hyderabad", movie_id=movie, theatres=codes, formats={c: [ANY_FORMAT] for c in codes}, **more)


def test_a_theatre_the_engine_cannot_ask_for_is_said_and_not_saved(engine_on, at_theatres):
    movie, codes = at_theatres
    unknown = [c for c in codes if c not in engine.builtin_venues()][:1]
    app = wizard(movie, unknown)
    assert not app.exception and "TicketRadar can't check" in text(app)
    app.button(key="start").click().run()
    assert not app.exception and load_monitors() == []


def test_the_whole_way_from_the_wizard_to_a_saved_and_woken_monitor(engine_on, at_theatres, monkeypatch):
    movie, codes = at_theatres
    monkeypatch.setattr(engine, "builtin_venues", lambda: {codes[0]: {"name": "Some Cinema", "company_code": "TEST", "slug": "some"}})
    app = wizard(movie, codes[:1])
    assert not app.exception, [str(e) for e in app.exception]
    assert [b.key for b in app.button if (b.key or "").startswith("interval_")] == [f"interval_{n}" for n in (1, 2, 5, 10, 15)]
    assert app.session_state["engine_interval"] == 5
    app.button(key="interval_1").click().run()
    app.selectbox(key="eng_repeat").set_value(60).run()
    app.button(key="step_3").click().run()
    app.radio(key="eng_times_mode").set_value("Between two times").run()
    app.button(key="step_5").click().run()
    app.button(key="start").click().run()
    assert not app.exception, [str(e) for e in app.exception]
    (saved,) = load_monitors()
    assert saved.on_engine and saved.interval_minutes == 1 and saved.first_check_requested_at
    assert saved.watch == {"time_from": "0900", "time_to": "2345", "high_priority": True, "high_window_min": 240, "repeat_minutes": 60}
    assert policy.shape_problem(saved) == "" and engine_on[0][1]["monitor_id"] == saved.id


@pytest.mark.parametrize("pressed, saved", [(None, 5), (2, 2), (5, 5), (10, 10), (15, 15)])
def test_every_interval_can_be_chosen_and_five_is_the_default(engine_on, at_theatres, monkeypatch, pressed, saved):
    movie, codes = at_theatres
    monkeypatch.setattr(engine, "builtin_venues", lambda: {codes[0]: {"name": "Some Cinema", "company_code": "TEST", "slug": "some"}})
    app = wizard(movie, codes[:1])
    if pressed:
        app.button(key=f"interval_{pressed}").click().run()
    app.button(key="start").click().run()
    assert not app.exception and [m.interval_minutes for m in load_monitors()] == [saved]


def test_the_card_can_pause_resume_edit_and_check(engine_on, at_theatres):
    m = watch()
    upsert_monitor(m, mirror=False)
    app = run("My Monitors")
    assert not app.exception, [str(e) for e in app.exception]
    app.button(key=f"m_check_{m.id}").click().run()
    assert engine_on and get_monitor(m.id).first_check_requested_at
    app.button(key=f"m_edit_{m.id}").click().run()
    app.multiselect(key=f"ed_dates_{m.id}").set_value(["20260926", "20260927"])
    next(b for b in app.button if b.label == "Save changes").click().run()
    assert not app.exception, [str(e) for e in app.exception]
    assert get_monitor(m.id).date_codes == ["20260926", "20260927"]
    app.button(key=f"m_pause_{m.id}").click().run()
    assert get_monitor(m.id).is_paused
    app.button(key="monitors_tab_paused").click().run()
    assert "Nothing is checked" in text(app)
    app.button(key=f"m_resume_{m.id}").click().run()
    assert get_monitor(m.id).is_running() and not app.exception


def test_engine_control_shows_the_engine(engine_on, at_theatres):
    upsert_monitor(watch(), mirror=False)
    for tab, words in (("overview", ("Engine online", "Last valid answer", "3,200 of 16,000", "25 of 72 min", "97 of 100 left")),
                       ("performance", ("ALLU Cinemas · 26 Sep 2026",)), ("theatres", ("No answer with shows seen yet",)),
                       ("catalogue", ("Supported cinemas updated at", "15 of 15 cinema-date combinations refreshed", "3 cinemas currently configured"))):
        app = run("Engine Control", control_tab=tab)
        assert not app.exception, [str(e) for e in app.exception]
        for word in words:
            assert word in text(app), (tab, word)


def test_the_older_workers_monitor_can_be_moved(engine_on, at_theatres):
    m = watch(engine="", watch={}, interval_minutes=10)
    upsert_monitor(m, mirror=False)
    app = run("My Monitors")
    app.button(key=f"m_move_{m.id}").click().run()
    assert not app.exception and get_monitor(m.id).on_engine


def test_reminder_choices_are_ones_the_engine_takes():
    assert all(policy.WATCH_FIELDS["repeat_minutes"](n) for n in flow.REMINDERS)
