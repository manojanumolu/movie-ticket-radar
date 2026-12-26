"""After BookMyShow refuses a request (HTTP 401 or 403) nothing is asked again
until the owner allows it in a reviewed change, whatever the time that passes
and whoever starts next. No request leaves the test."""

from __future__ import annotations

import json
import random
import re
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
import yaml

from config import readonly
from monitor import allowance, checker, dispatch, ratelimit, worker
from monitor.models import Snapshot
from monitor.state import Scope, load_state, set_scope_provider, upsert_monitor, worker_store
from platforms import PLATFORMS, access
from platforms import request_gate as rg
from platforms.base import PlatformBlocked, PlatformError, PlatformRateLimited
from platforms.bookmyshow import BookMyShowProvider
from tests.conftest import QUICKBOOK_HYD, FakeResponse
from tests.test_bookmyshow_rate_limit_gate import ENTRY_POINTS

ROOT = Path(__file__).resolve().parents[1]


class Clock:
    def __init__(self, at):
        self.at = at

    def __call__(self):
        return self.at


class Site:
    def __init__(self, status=403, headers=None):
        self.status, self.headers, self.asked = status, headers or {}, 0

    def get(self, *_a, **_k):
        self.asked += 1
        answer = FakeResponse(self.status, QUICKBOOK_HYD)
        answer.headers = self.headers
        return answer


def process(clock, name="p"):
    """A new process: nothing in memory, the shared record only."""
    ratelimit.reset_memory()
    gate = ratelimit.SharedGate(clock=clock, owner=name, virtual_sleep=True)
    rg.set_request_gate(gate)
    return gate


def ask(site):
    return BookMyShowProvider(session=site, sleeper=lambda _s: None).list_movies("hyderabad")


@pytest.fixture
def refused(at):
    clock, site = Clock(at), Site()
    process(clock)
    with pytest.raises(PlatformBlocked):
        ask(site)
    assert site.asked == 1
    site.status = 200
    return clock, site


@pytest.mark.parametrize("later", [timedelta(minutes=1), timedelta(days=7, hours=1), timedelta(days=30),
                                   timedelta(days=365 * 12)])
def test_no_time_that_passes_starts_it_again(refused, later):
    clock, site = refused
    clock.at += later
    for name in ("same runner", "next runner", "another branch"):
        gate = process(clock, name)
        assert gate.begin() is not None and rg.NO_END in gate.begin()[1]
        with pytest.raises(PlatformRateLimited) as held:
            ask(site)
        assert held.value.refused and rg.NO_END in held.value.reason and held.value.until > clock.at
    assert site.asked == 1


@pytest.mark.parametrize("setting, allowed", [
    ("", False), ("yes", False), ("2026", False), ("now", False), (None, False), (True, False),
    ("-1 minute", False),            # before the refusal: does not cover it
    ("+0", True), ("+1 hour", True),
    ("+1 hour no zone", False),
    ("+3 days", False),              # still to come: nobody can allow that yet
])
def test_only_a_moment_the_owner_wrote_after_the_refusal_allows_it(refused, monkeypatch, setting, allowed):
    clock, site = refused
    at = clock.at
    setting = {"-1 minute": (at - timedelta(minutes=1)).isoformat(), "+0": at.isoformat(),
               "+1 hour": (at + timedelta(hours=1)).isoformat(),
               "+1 hour no zone": (at + timedelta(hours=1)).replace(tzinfo=None).isoformat(),
               "+3 days": (at + timedelta(days=3)).isoformat()}.get(setting, setting)
    clock.at += timedelta(days=2)
    real = access.resumed
    monkeypatch.setattr(access, "resumed", lambda refused_at, now=None: real(refused_at, clock.at))
    monkeypatch.setattr(access, "RESUME_REFUSALS_UNTIL", setting)
    process(clock, "after")
    if not allowed:
        with pytest.raises(PlatformRateLimited):
            ask(site)
        assert site.asked == 1
        return
    # One request first, then slowly: as after any pause.
    ask(site)
    assert site.asked == 2
    # And a new refusal is a new stop: the setting does not cover it.
    site.status = 403
    clock.at += timedelta(minutes=5)
    process(clock, "again")
    with pytest.raises(PlatformBlocked):
        ask(site)
    clock.at += timedelta(days=400)
    process(clock, "much later")
    with pytest.raises(PlatformRateLimited):
        ask(site)
    assert site.asked == 3


def test_a_longer_wait_bookmyshow_asked_for_outlives_the_owner_s_word(at, monkeypatch):
    clock, site = Clock(at), Site(403, {"Retry-After": "86400"})
    process(clock)
    with pytest.raises(PlatformBlocked):
        ask(site)
    monkeypatch.setattr(access, "resumed", lambda *_a: True)
    clock.at += timedelta(hours=23)
    process(clock, "early")
    with pytest.raises(PlatformRateLimited):
        ask(site)
    clock.at += timedelta(hours=1, minutes=1)
    site.status = 200
    process(clock, "late")
    ask(site)
    assert site.asked == 2


def test_a_429_after_a_refusal_does_not_turn_it_into_a_pause(at):
    cur = rg.after_429(rg.Cooldown(), at, None, "HTTP 403, refused by BookMyShow")
    cur = rg.after_429(cur, at + timedelta(seconds=1), 60.0, "a read under way")
    assert cur.refused_at == at
    assert rg.decide(rg.Cooldown.parse(cur.to_dict()), at + timedelta(days=5000), "x").action == "hold"


def test_a_refusal_met_in_a_dry_run_stops_everybody(at):
    clock, site = Clock(at), Site(401)
    process(clock)
    with readonly.read_only(), pytest.raises(PlatformBlocked):
        ask(site)
    # In the shared record itself, not only in this runner's own files.
    assert worker_store().load_worker_doc(ratelimit.COOLDOWN_DOC)["refused_at"] == at.isoformat()
    process(clock, "the worker")
    with pytest.raises(PlatformRateLimited):
        ask(site)
    assert site.asked == 1


@pytest.mark.parametrize("doc", [
    {"reason": "HTTP 403, refused by BookMyShow", "refused_at": ""},      # as written before 26 Dec 2026
])
def test_a_refusal_recorded_by_the_earlier_version_is_one_too(at, doc):
    old = rg.after_429(rg.Cooldown(), at, 7 * 86400.0, "x").to_dict()
    worker_store().save_worker_doc(ratelimit.COOLDOWN_DOC, {**old, **doc})
    clock, site = Clock(at + timedelta(days=8)), Site(200)
    process(clock)
    with pytest.raises(PlatformRateLimited) as held:
        ask(site)
    assert rg.NO_END in held.value.reason and site.asked == 0


# ── when the refusal could not be saved ───────────────────────────────────
@pytest.fixture
def unsaved(at, monkeypatch):
    """Refused while the shared record could not be written."""
    store = type(worker_store())
    real, down = store.update_worker_doc, [True]

    def update(self, name, change):
        if down[0] and name == ratelimit.COOLDOWN_DOC:
            raise OSError("down")
        return real(self, name, change)

    monkeypatch.setattr(store, "update_worker_doc", update)
    clock, site = Clock(at), Site(403)
    down[0] = False
    gate = process(clock)
    gate.begin()                                  # the record could be written until now
    down[0] = True
    with pytest.raises(PlatformBlocked):
        ask(site)
    return clock, site, gate, down


def test_an_unsaved_refusal_is_not_called_a_429(unsaved, capsys):
    _clock, site, gate, _down = unsaved
    with pytest.raises(PlatformRateLimited) as held:
        ask(site)
    with pytest.raises(PlatformRateLimited) as queued:
        gate.recheck("bookmyshow")
    for text in (str(held.value), str(queued.value), gate.hold()[1], capsys.readouterr().out):
        assert "429" not in text and "refusal" in text
    assert site.asked == 1


@pytest.mark.parametrize("damage", [None, "", "{", "{}", "null", "[1]", '[{"id": "a"}]',
                                    '[{"id": "a", "at": "x", "where": "HTTP 403"}]',
                                    '[{"id": "a", "at": "2026-09-25T10:00:00+05:30"}]', "cut short"])
def test_an_unsaved_refusal_is_kept_for_the_next_process_even_when_its_record_is_damaged(unsaved, damage):
    clock, site, _gate, down = unsaved
    path = ratelimit._spool_path()
    if damage is not None:
        path.write_text(path.read_text()[:-20] if damage == "cut short" else damage)
    down[0], site.status = False, 200
    for _ in range(3):
        clock.at += timedelta(days=200)
        process(clock, "next")
        with pytest.raises(PlatformRateLimited):
            ask(site)
    assert worker_store().load_worker_doc(ratelimit.COOLDOWN_DOC)["refused_at"]
    assert site.asked == 1 and ratelimit._spool_read(path) == []


# ── every way of asking ───────────────────────────────────────────────────
@pytest.mark.parametrize("name", list(ENTRY_POINTS))
@pytest.mark.parametrize("status, switch, sent", [(401, True, 1), (403, True, 1), (403, False, 0), (200, False, 0)])
def test_every_way_of_asking_is_counted_stopped_and_switched(at, monkeypatch, tmp_path, listing_url, name, status,
                                                             switch, sent):
    monkeypatch.setenv(allowance.LEDGER_ENV, str(tmp_path / "ledger.json"))       # the real count
    monkeypatch.setattr(access, "BOOKMYSHOW_APPROVED", switch)
    clock, site = Clock(at), Site(status)
    provider = BookMyShowProvider(session=site, sleeper=lambda _s: None)
    monkeypatch.setattr(checker, "get_provider", lambda _p: provider)
    for _ in range(3):
        process(clock)
        try:
            ENTRY_POINTS[name](provider, listing_url)
        except PlatformError:
            pass
        clock.at += timedelta(days=20)
    counted = (worker_store().load_worker_doc(allowance.REQUESTS_DOC) or {"sent": []})["sent"]
    assert site.asked == len(counted) == sent
    stopped = worker_store().load_worker_doc(ratelimit.COOLDOWN_DOC)
    assert bool(stopped and stopped["refused_at"]) == switch


@pytest.mark.parametrize("name", list(ENTRY_POINTS))
def test_every_way_of_asking_counts_what_it_sends(at, monkeypatch, tmp_path, listing_url, name):
    """Retries too: a server error is asked again."""
    monkeypatch.setenv(allowance.LEDGER_ENV, str(tmp_path / "ledger.json"))
    site = Site(503)
    process(Clock(at))
    provider = BookMyShowProvider(session=site, sleeper=lambda _s: None)
    monkeypatch.setattr(checker, "get_provider", lambda _p: provider)
    try:
        ENTRY_POINTS[name](provider, listing_url)
    except PlatformError:
        pass
    assert site.asked > 1
    assert site.asked == len(worker_store().load_worker_doc(allowance.REQUESTS_DOC)["sent"])


def test_whatever_happens_in_any_order_a_refusal_stays_and_a_429_never_becomes_one(at):
    rnd = random.Random(5)
    for _ in range(1500):
        cur, now, refused = rg.Cooldown(), at, False
        for _ in range(12):
            now += timedelta(seconds=rnd.choice([0, 1, 61, 200, 4000, 90000, 9e6, 4e8]))
            who, met = rnd.choice("abc"), now - timedelta(seconds=rnd.choice([0, 0, 5, 5000]))
            what, wait = rnd.choice(["429", "401", "403", "answered", "asks", "older version"]), rnd.choice([None, 5, 1e9])
            if what == "429":
                cur = rg.after_429(cur, met, wait, "a read")
            elif what in ("401", "403"):
                cur, refused = rg.after_429(cur, met, wait, f"HTTP {what}, refused by BookMyShow"), True
            elif what == "answered":
                cur = rg.after_answer(cur, now, who) or cur
            elif what == "asks":
                cur = rg.decide(cur, now, who).new or cur
            else:                                               # written by a version without the field
                cur = rg.Cooldown.parse({k: v for k, v in cur.to_dict().items() if k != "refused_at"})
            cur = rg.Cooldown.parse(json.loads(json.dumps(cur.to_dict())))
            assert (cur.refused_at is not None) == refused
            if refused:
                assert rg.decide(cur, now + timedelta(days=9999), who).action == "hold"


# ── another ticket site is not BookMyShow ─────────────────────────────────
class Other:
    """A second ticket site, as ``platforms.pvr_inox`` would be."""

    slug = "pvr_inox"

    def __init__(self):
        self.asked = 0

    def fetch(self, movie, dates=None):
        rg.request_gate().before_request(self.slug)
        self.asked += 1
        return Snapshot(movie=movie, venues=[], showtimes=[])

    def booking_url(self, _movie, _date=""):
        return "https://example.com/"


@pytest.mark.parametrize("why", ["refused", "switched off"])
def test_a_stopped_bookmyshow_does_not_stop_another_site(refused, make_monitor, monkeypatch, why):
    clock, site = refused
    if why == "switched off":
        monkeypatch.setattr(access, "BOOKMYSHOW_APPROVED", False)
    other = Other()
    monkeypatch.setattr("platforms.PLATFORMS", [replace(p, enabled=True) if p.slug == other.slug else p
                                                for p in PLATFORMS])
    assert not access.nothing_to_ask()
    providers = {other.slug: other, "bookmyshow": BookMyShowProvider(session=site, sleeper=lambda _s: None)}
    monkeypatch.setattr(checker, "get_provider", providers.__getitem__)
    bms = make_monitor(interval=5, until=clock.at + timedelta(days=1))
    pvr = replace(make_monitor(interval=5, until=clock.at + timedelta(days=1)), id="b22e1c2f0002")
    pvr.movie = replace(pvr.movie, platform=other.slug)
    for m in (bms, pvr):
        upsert_monitor(m, mirror=False)
    clock.at += timedelta(minutes=10)
    process(clock)
    loop = worker.run_loop(max_minutes=11, poll_seconds=30, use_git=False, chain=False, clock=clock,
                           sleeper=lambda s: setattr(clock, "at", clock.at + timedelta(seconds=s)),
                           notifier=lambda *_a: None)
    assert loop.failed_ticks == 0 and other.asked >= 2 and site.asked == 1
    states = load_state()
    assert states[pvr.id].check_count >= 2 and not getattr(states.get(bms.id), "check_count", 0)


def test_only_bookmyshow_s_own_checks_cannot_be_asked_for(monkeypatch, make_monitor, at):
    monkeypatch.setattr(access, "BOOKMYSHOW_APPROVED", False)
    started = []
    monkeypatch.setattr(dispatch.store, "request_check_now", lambda *a, **_k: started.append(a) or (True, ""))
    set_scope_provider(lambda: Scope("", "uid-admin", lambda: "t", firestore_enabled=False, admin=True))
    try:
        for platform, allowed in (("bookmyshow", False), ("pvr_inox", True)):
            m = make_monitor(interval=5, until=at + timedelta(days=1))
            m.movie = replace(m.movie, platform=platform)
            monkeypatch.setattr(dispatch.state, "get_monitor", lambda _id, m=m: m)
            if allowed:
                dispatch.check_now(m.id)
            else:
                with pytest.raises(dispatch.DispatchNotAllowed):
                    dispatch.check_now(m.id)
    finally:
        set_scope_provider(None)
    assert len(started) == 1


# ── nothing but a reviewed change to the code switches it on ──────────────
def test_no_workflow_input_or_variable_can_switch_it_on():
    source = (ROOT / "platforms/access.py").read_text(encoding="utf-8")
    assert "\nBOOKMYSHOW_APPROVED = False\n" in source and '\nRESUME_REFUSALS_UNTIL = ""\n' in source
    assert "environ" not in source and "getenv" not in source
    names = re.compile(r"(BOOKMYSHOW_APPROVED|RESUME_REFUSALS_UNTIL)['\"]?\s*[=,:](?!=)")
    for folder in (".github", "monitor", "platforms", "tools", "ui", "config", "explorer"):
        for path in (ROOT / folder).rglob("*"):
            if path.suffix in (".py", ".yml", ".yaml", ".sh") and path != ROOT / "platforms/access.py":
                assert not names.search(path.read_text(encoding="utf-8")), path


def test_two_monitoring_runs_never_work_at_once_on_any_branch():
    flow = yaml.safe_load((ROOT / ".github/workflows/bookmyshow-monitor.yml").read_text(encoding="utf-8"))
    groups = [flow.get("concurrency"), *(job.get("concurrency") for job in flow["jobs"].values())]
    groups = [g for g in groups if g]
    assert any((g["group"] if isinstance(g, dict) else g) == "bookmyshow-monitor" for g in groups)
    assert not any("ref" in str(g) for g in groups)


def test_the_suite_itself_cannot_reach_bookmyshow():
    import requests

    with pytest.raises(AssertionError, match="tried to reach"):
        requests.get("https://in.bookmyshow.com/", timeout=1)
