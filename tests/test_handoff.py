"""One answer for everybody it answers: watches of one film, the catalogue's
sync, the pages. Fresh stays fresh, old stays old, partial stays partial, and
nothing gets past the gate. Offline."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

import tests.conftest as suite
from config.timezone import now_ist, parse_iso
from explorer import snapshot as pages
from monitor import allowance, catalogue, checker, handoff, ratelimit, reads
from monitor.models import Availability, Monitor, TheatreTarget
from monitor.state import MonitorState, load_state, upsert_monitor
from platforms.bookmyshow import BookMyShowProvider
from tests.conftest import FakeResponse, build_payload
from tests.test_catalogue_rate_limit import films
from tests.test_event_reads import DAY, MAIN, NAMES, NEXT, city, film, run, show, watch  # noqa: F401 - a fixture
from tools import bms_requests

ALLU = TheatreTarget("ALUC", "Allu Cinemas", "Kokapet", "Dolby Cinema")


@pytest.fixture(autouse=True)
def folder(tmp_path, monkeypatch):
    monkeypatch.setenv(handoff.FOLDER_ENV, str(tmp_path / "answers"))
    return tmp_path / "answers"


def later(monkeypatch, **by):
    monkeypatch.setattr(suite, "SUITE_NOW", suite.SUITE_NOW + timedelta(**by))


# ── within a tick ──────────────────────────────────────────────────────────
def test_watches_with_dates_in_common_ask_for_them_once(city):  # noqa: F811
    watch(city, "a", dates=(DAY,))
    watch(city, "b", dates=(DAY, NEXT))
    watch(city, "c", dates=(NEXT,))
    run(city, 1, minutes=21)
    asked = [(at, code, day) for at, code, day in city.asked]
    assert len(asked) == len(set(asked))                       # no event and date twice at one moment
    state = load_state()
    assert [state[n].check_count for n in "abc"] == [5, 5, 5]  # and nobody waits for room
    assert min(state[n].success_count for n in "abc") >= 3     # fourteen parts take a moment to be read first


def test_a_shared_answer_serves_every_watch_as_its_own(city):  # noqa: F811
    from tests.test_event_reads import DOLBY

    watch(city, "a", dates=(DAY,))
    watch(city, "b", dates=(DAY, NEXT))
    city.shows[DOLBY] = [show()]
    run(city, 1, minutes=2)
    assert {(m, times) for _, m, _, times in city.mails} == {("a", ("09:30 AM",)), ("b", ("09:30 AM",))}


class Site:
    def __init__(self, answer):
        self.answer, self.asked = answer, 0

    def get(self, *_a, **_k):
        self.asked += 1
        return self.answer


def ask(site, tick, movie=None):
    provider = BookMyShowProvider(session=site, sleeper=lambda _s: None)
    provider.tick = tick
    return provider.fetch(movie or film(names=()), [DAY])


def test_an_answer_is_shared_for_two_minutes_and_not_longer(monkeypatch):
    tick, site = handoff.Tick(), Site(FakeResponse(200, build_payload([show()])))
    ask(site, tick), ask(site, tick)
    assert (site.asked, tick.saved) == (1, 1)
    later(monkeypatch, minutes=2, seconds=1)
    ask(site, tick)
    assert site.asked == 2
    ask(site, handoff.Tick())                                  # another tick shares nothing
    assert site.asked == 3


@pytest.mark.parametrize("bad", [FakeResponse(503), FakeResponse(403), FakeResponse(200, {"x": 1}),
                                 FakeResponse(200, None, text="<title>Access Denied</title>")])
def test_what_is_no_answer_is_not_passed_on(bad):
    tick = handoff.Tick()
    with pytest.raises(Exception):
        ask(Site(bad), tick)
    assert not tick.has("hyderabad", MAIN, DAY) and list(handoff.kept("hyderabad")) == []


def test_outside_a_worker_nothing_is_kept_or_shared(monkeypatch, folder):
    monkeypatch.setenv(handoff.FOLDER_ENV, "off")
    site = Site(FakeResponse(200, build_payload([show()])))
    ask(site, None), ask(site, None)
    assert site.asked == 2 and not folder.exists() and list(handoff.kept("hyderabad")) == []
    monkeypatch.delenv(handoff.FOLDER_ENV)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    assert handoff.folder() is None


# ── from the watches to the catalogue ──────────────────────────────────────
TODAY = "20260925"


@pytest.fixture
def world(make_monitor, monkeypatch):
    """Two films of the city; the second has a 4DX event."""
    a, b = films(make_monitor, 2)
    b = replace(b, variants=(("ET00999901", "4DX 3D"),))

    class City:
        base_dimensions: dict = {}
        listed, asked = 0, []

        def __init__(self):
            self.asked = []
            self.real = BookMyShowProvider(session=self, sleeper=lambda _s: None)

        def list_movies(self, _slug):
            self.listed += 1
            return [a, b]

        def get(self, _url, headers=None, params=None, timeout=None):
            self.asked.append((params["eventCode"], params["dateCode"]))
            return FakeResponse(200, build_payload([show("2330", date=params["dateCode"] or TODAY)],
                                                   bookable_dates=(TODAY, DAY), closed_dates=()))

        def fetch(self, movie, dates=None):
            return self.real.fetch(movie, dates)
    it = City()
    it.a, it.b = a, b
    monkeypatch.setattr(catalogue, "get_provider", lambda _p: it)
    return it


def read_by_a_watch(world, movie, days, tick=None):
    world.real.tick = tick or handoff.Tick()
    world.real.fetch(movie, days)
    world.real.tick = None
    asked, world.asked = world.asked, []
    return asked


def parts(movie):
    rec = pages.load()["movies"].get(movie.id) or {}
    return {k: p["read_at"] for k, p in (rec.get("parts") or {}).items() if p.get("read_at")}


def test_the_sync_does_not_ask_for_what_a_watch_just_read(world, monkeypatch):
    told = read_by_a_watch(world, world.b, [TODAY, DAY])
    read_at = now_ist()
    assert len(told) == 4                                      # two events, two dates
    later(monkeypatch, minutes=40)
    catalogue.sync_region("hyderabad", budgeted=True)
    assert not set(world.asked) & set(told) and world.asked    # only the other film's
    assert {parse_iso(t) for t in parts(world.b).values()} == {read_at}        # as old as it is
    stored = pages.load()["movies"][world.b.id]["shows"]
    assert {(r[8], r[1], r[5]) for r in stored} == {(world.b.event_code, d, "") for d in (TODAY, DAY)} | {
        ("ET00999901", d, "4DX 3D") for d in (TODAY, DAY)}


def test_taken_over_and_asked_for_give_the_same_record(world):
    catalogue.sync_region("hyderabad", budgeted=True)
    own = pages.load()["movies"][world.b.id], catalogue.list_entries("hyderabad")
    for path in ("showtimes.json", "catalogue.json"):
        (suite_data() / path).unlink()
    world.asked = []
    read_by_a_watch(world, world.b, [TODAY, DAY])
    read_by_a_watch(world, world.a, [TODAY, DAY])
    catalogue.sync_region("hyderabad", budgeted=True)
    assert world.asked == []

    def shape(rec):
        return {k: rec[k] for k in ("shows", "venues", "events")}, set(rec["parts"])
    assert shape(pages.load()["movies"][world.b.id]) == shape(own[0])
    assert catalogue.list_entries("hyderabad") == own[1]


def suite_data():
    from config import store

    return store.DATA_DIR


def test_an_old_answer_never_replaces_a_newer_one(world, monkeypatch):
    read_by_a_watch(world, world.a, [TODAY])
    later(monkeypatch, minutes=30)
    handoff_files = {p: p.read_bytes() for p in handoff.folder().glob("*.json")}
    for path in handoff_files:
        path.unlink()
    catalogue.sync_region("hyderabad", budgeted=True)
    before = parts(world.a)
    for path, content in handoff_files.items():
        path.write_bytes(content)
    assert catalogue.absorb("hyderabad") == 0
    catalogue.sync_region("hyderabad", budgeted=True)
    assert parts(world.a) == before


@pytest.mark.parametrize("damage", ["", "{", "[]", '{"at": "soon"}', '{"at": "2026-09-25T10:00:00"}',
                                    '{"at": "2036-09-25T10:00:00+05:30", "region": "hyderabad"}'])
def test_a_damaged_answer_is_asked_for_as_before(world, damage):
    told = read_by_a_watch(world, world.a, [TODAY])
    for path in handoff.folder().glob("show-*.json"):
        path.write_text(damage)
    result = catalogue.sync_region("hyderabad", budgeted=True)
    assert result["ok"] and set(told) & {(e, d or TODAY) for e, d in world.asked}


def test_answers_about_a_date_not_on_sale_are_taken_in_once(world, monkeypatch):
    """Nothing is stored for such a date. The sync looked at the same answer
    again and again and never ended."""
    read_by_a_watch(world, world.a, ["20261224"])
    calls, real = [], catalogue.refresh.merge
    monkeypatch.setattr(catalogue.refresh, "merge", lambda *a: calls.append(a[2]) or real(*a))
    catalogue.sync_region("hyderabad", budgeted=True)
    assert calls.count("20261224") == 1


def test_a_partial_read_hands_on_only_what_was_answered(world):
    """The 4DX event did not answer: the sync knows nothing of it."""
    real = world.get
    world.get = lambda url, **k: (FakeResponse(503) if k["params"]["eventCode"] == "ET00999901" else real(url, **k))
    read_by_a_watch(world, world.b, [TODAY])
    world.get = real
    assert [event for _, event, *_ in handoff.kept("hyderabad")] == [world.b.event_code]
    assert catalogue.absorb("hyderabad") == 0                  # not in the catalogue yet
    catalogue.sync_region("hyderabad", budgeted=True)
    assert ("ET00999901", "") in world.asked and (world.b.event_code, "") not in world.asked


def test_the_city_is_listed_once_for_the_watches_and_the_sync(world, monkeypatch):
    handoff.keep_listing("hyderabad", [world.a, world.b], {world.a.event_code: "2D"}, now_ist())
    later(monkeypatch, minutes=59)
    catalogue.sync_region("hyderabad", budgeted=True)
    assert world.listed == 0 and {catalogue.movie_from_entry(e) for e in catalogue.list_entries("hyderabad")} == {
        world.a, world.b}
    later(monkeypatch, minutes=2)
    catalogue.sync_region("hyderabad", budgeted=True)
    assert world.listed == 1
    later(monkeypatch, minutes=2)                              # and the other way round
    assert handoff.listing("hyderabad", timedelta(minutes=2, seconds=15)) and not handoff.listing(
        "hyderabad", timedelta(minutes=1))


def test_an_empty_listing_is_not_passed_on():
    handoff.keep_listing("hyderabad", [], {}, now_ist())
    assert handoff.listing("hyderabad") is None


def test_the_pages_get_what_the_watches_read_without_a_request(world, monkeypatch):
    catalogue.sync_region("hyderabad", budgeted=True)
    before = parts(world.a)
    for _ in range(3):                                         # read every five minutes by a watch…
        later(monkeypatch, minutes=40)
        read_by_a_watch(world, world.a, [TODAY])
        assert catalogue.absorb("hyderabad") == 0 and parts(world.a) == before       # …and the public file does not tell
    catalogue.sync_region("hyderabad", budgeted=True)
    assert parts(world.a).items() <= before.items()            # nor when the sync writes it (yesterday is dropped)
    later(monkeypatch, hours=11)                               # next morning: due for a sync as well
    read_by_a_watch(world, world.a, [DAY])
    seen = now_ist()
    later(monkeypatch, minutes=5)
    world.asked, world.listed = [], 0
    synced = json.loads((suite_data() / "catalogue.json").read_text())["sync"]
    assert catalogue.absorb("hyderabad") == 1
    assert parse_iso(parts(world.a)[f"{world.a.event_code}|{DAY}"]) == seen
    assert world.asked == [] and world.listed == 0
    assert json.loads((suite_data() / "catalogue.json").read_text())["sync"] == synced       # it was no sync


# ── the sync's turn ────────────────────────────────────────────────────────
@pytest.fixture
def plan(monkeypatch, tmp_path, at):
    monkeypatch.setenv(allowance.LEDGER_ENV, str(tmp_path / "ledger.json"))
    monkeypatch.setattr(allowance, "TURN_S", 1200.0)
    allowance.expect(lambda _seen: [], at)
    return at


def test_in_its_turn_the_sync_comes_before_reads_that_can_wait_and_never_before_checks(plan):
    assert allowance.extra([], plan, kept=6) == 12 and allowance.extra([], plan) == 18
    allowance.begin_turn(plan)
    assert allowance.extra([], plan, kept=6) == 0
    assert allowance.extra([], plan) == 0                      # its first requests come before unread events…
    for _ in range(allowance.TURN_FLOOR):
        assert allowance.spend(allowance.SYNC, plan) is None
    assert allowance.extra([], plan) == 18 - allowance.TURN_FLOOR              # …and only those
    assert allowance.extra([], plan, kept=6) == 0
    assert allowance.left(plan) == 18 - allowance.TURN_FLOOR                   # a check is never held for it
    allowance.expect(lambda _seen: [(plan + timedelta(minutes=5), 16)], plan)
    assert "running monitors" in allowance.spend(allowance.SYNC, plan)[1]      # what a check needs is not the sync's


def test_a_turn_ends_by_itself_and_with_the_sync(plan):
    allowance.begin_turn(plan)
    assert allowance.extra([], plan + timedelta(minutes=20), kept=6) == 12     # its process was lost
    allowance.end_turn(plan)
    assert allowance.extra([], plan, kept=6) == 12


def test_the_sync_waits_for_room_in_its_turn_and_reads_the_rest(world, plan, monkeypatch):
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        later(monkeypatch, seconds=seconds)
    monkeypatch.setattr(catalogue, "_sleep", sleep)
    ratelimit.reset_memory()
    ratelimit.install().virtual_sleep = True
    for _ in range(allowance.CAP - 1):
        allowance.spend(allowance.MONITOR, plan)               # the watches used this window, all but one
    result = catalogue.sync_region("hyderabad", budgeted=True)
    assert waits and result["complete"] and len(world.asked) == 6
    assert allowance.extra([], now_ist(), kept=6) > 0          # its turn is over


@pytest.mark.parametrize("status", [403, 429])
def test_a_refusal_is_never_waited_out(world, plan, monkeypatch, status):
    monkeypatch.setattr(catalogue, "_sleep", lambda _s: pytest.fail("it waited"))
    ratelimit.reset_memory()
    ratelimit.install().virtual_sleep = True
    world.get = lambda *_a, **_k: world.asked.append(1) or FakeResponse(status)
    catalogue.sync_region("hyderabad", budgeted=True)
    catalogue.sync_region("hyderabad", budgeted=True)
    assert len(world.asked) == 1


def test_a_store_that_is_down_is_not_waited_for_and_nothing_is_sent(world, plan, monkeypatch):
    from monitor.state import worker_store

    monkeypatch.setattr(catalogue, "_sleep", lambda _s: pytest.fail("it waited"))
    ratelimit.reset_memory()
    ratelimit.install()
    monkeypatch.setattr(type(worker_store()), "load_worker_doc_strict", lambda *_a: 1 / 0)
    catalogue.sync_region("hyderabad", budgeted=True)
    assert world.asked == []


# ── the planner ────────────────────────────────────────────────────────────
def test_the_longest_overdue_goes_first_by_its_own_interval(make_monitor, at):
    from monitor.sharing import group_for_fetch

    def one(name, every, minutes_ago):
        m = replace(make_monitor(interval=every), id=name)
        m.movie = replace(m.movie, event_code=f"ET0099{name}")
        return m, MonitorState(last_check_at=at - timedelta(minutes=minutes_ago), check_count=1)
    pairs = [one("0010", 10, 11), one("0002", 2, 6), one("0005", 5, 7)]
    state = {m.id: s for m, s in pairs}
    ordered, _ = checker._within_budget(group_for_fetch([m for m, _ in pairs]), state, 1)
    assert [g.monitors[0].id for g in ordered] == ["0002", "0005", "0010"]


def test_events_in_common_are_planned_once(at):
    def one(name, *days):
        return Monitor(id=name, movie=film(), targets=[ALLU], interval_minutes=5, monitor_until=at + timedelta(days=2),
                       notify_email="w@example.com", owner_uid=name, date_codes=list(days))
    running = [one("a", DAY), one("b", DAY, NEXT), one("c", NEXT)]
    assert {n for _, n in reads.ahead([running[1]], {}, at)} >= {2}
    alone = sum(n for _, n in reads.ahead([running[1]], {}, at))
    assert sum(n for _, n in reads.ahead(running, {}, at)) == alone


def test_an_event_is_relied_on_an_hour_and_ninety_minutes_only_under_load(at):
    def one(i, names=NAMES):
        return Monitor(id=f"m{i}", movie=replace(film(names, f"ET0071{i}000"), variants=tuple(
            (f"ET0071{i}{k:03d}", label) for k, (_, label) in enumerate(names, 1))), targets=[ALLU], interval_minutes=5,
            monitor_until=at + timedelta(days=2), notify_email="w@example.com", owner_uid="u", date_codes=[DAY])
    assert reads.pace([one(1)], at)[1] == reads.RELIED_ON == timedelta(hours=1)
    assert reads.pace([one(i) for i in range(5)], at)[1] == reads.RELIED_ON_AT_MOST == timedelta(minutes=90)


def _record(group, at, minutes):
    """All of the film's events were last read ``minutes`` ago."""
    return {reads.film_key(group): {"read": {c: (at - timedelta(minutes=minutes)).isoformat()
                                             for c in (MAIN, *(c for c, _ in NAMES))}}}


def test_other_events_are_read_again_one_by_one_before_they_run_out(at):
    """All were read at once in the beginning. They ran out at once, too, and
    the checks were incomplete until each had had its turn. Not earlier than
    needed either: each such read is one the catalogue does not get."""
    from monitor.sharing import group_for_fetch

    watch_ = Monitor(id="a", movie=film(), targets=[ALLU], interval_minutes=5, monitor_until=at + timedelta(days=2),
                     notify_email="w@example.com", owner_uid="u", date_codes=[DAY])
    group, relied = group_for_fetch([watch_])[0], timedelta(minutes=60)
    due = [len(reads.due_again([watch_], _record(group, at, m), at, relied)) for m in range(0, 61, 5)]
    assert due[0] == 0 and due[-1] == 6 and due == sorted(due) and max(b - a for a, b in zip(due, due[1:])) == 1
    # Read one by one as they come due, none ever runs out.
    seen, oldest = _record(group, at, 0), []
    record = seen[reads.film_key(group)]["read"]
    for minute in range(0, 600, 5):
        now = at + timedelta(minutes=minute)
        for _region, code, _date in reads.due_again([watch_], seen, now, relied):
            record[code] = now.isoformat()
        oldest.append(max((now - datetime.fromisoformat(t)) for c, t in record.items()
                          if c not in reads.home(group, {})))
    assert timedelta(minutes=35) <= max(oldest) < relied


def test_a_fast_watch_gives_way_only_when_the_others_would_get_no_whole_answer(at):
    def one(i, every, names=()):
        return Monitor(id=f"m{i}", movie=replace(film((), f"ET0072{i}000"), variants=tuple(
            (f"ET0072{i}{k:03d}", label) for k, label in enumerate(names, 1))), targets=[ALLU], interval_minutes=every,
            monitor_until=at + timedelta(days=2), notify_email="w@example.com", owner_uid="u", date_codes=[DAY])
    many = ["Dolby Cinema 3D", "4DX 3D", "EPIQ", "IMAX 3D", "HDR", "3D"]
    assert not reads.spacing([one(0, 2)], at)
    assert not reads.spacing([one(0, 2), one(1, 5, many)], at)
    crowded = [one(0, 2), one(1, 5, many[:1]), one(2, 5, many[:2]), one(3, 10, many[:1]), one(4, 10, many)]
    slower = reads.spacing(crowded, at)
    assert timedelta(minutes=2) < slower.least <= timedelta(minutes=3) and slower.times == 1
    # Beyond that everybody does, by the same factor, and nobody for ever.
    heavy = reads.spacing([one(i, 5, many) for i in range(6)], at)
    assert heavy.least == timedelta(0) and 1 < heavy.times < reads.STRETCHED_AT_MOST
    assert heavy.step(5) / heavy.step(10) == 0.5
    assert reads.spacing([one(i, 2, many) for i in range(12)], at).times <= reads.STRETCHED_AT_MOST
    assert reads.expected_minutes(crowded[0], crowded, at) == 3 and reads.expected_minutes(crowded[1], crowded, at) is None
    assert [m.interval_minutes for m in crowded] == [2, 5, 5, 10, 10]


def test_the_catalogue_is_parsed_once_while_it_does_not_change(world, monkeypatch):
    from config import store

    catalogue.sync_region("hyderabad", budgeted=True)
    parsed, real = [], store.read_json
    monkeypatch.setattr(store, "read_json", lambda p: parsed.append(p) or real(p))
    alone = replace(world.b, variants=())
    assert {checker.with_current_variants(alone).variants for _ in range(30)} == {(("ET00999901", "4DX 3D"),)}
    assert len(parsed) == 1
    data = store.load_catalogue()
    next(e for e in data["movies"] if e["movie"]["event_code"] == alone.event_code)["movie"]["variants"].append(
        ["ET00999902", "IMAX 3D"])
    store.save_catalogue(data, mirror=False)
    assert checker.with_current_variants(alone).variant_codes == ("ET00999901", "ET00999902")       # seen at once


# ── the runner's last act ──────────────────────────────────────────────────
from tests.test_bms_requests import World, template  # noqa: E402,F401 - a fixture


@pytest.mark.parametrize("news", [True, False])
def test_the_runner_commits_the_watches_answers_once_and_only_when_there_is_news(tmp_path, template, monkeypatch,  # noqa: F811
                                                                                news):
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    world = World(tmp_path, template)
    (tmp_path / "ticketradar-answers").mkdir()
    (tmp_path / "ticketradar-answers" / "show-hyderabad-ET1-first.json").write_text("{}")
    ran = []

    def execute(argv, cwd, _timeout):
        ran.append(argv)
        if news:
            (cwd / bms_requests.SHOWTIMES_FILE).write_text('{"version": 1, "movies": {}}')
        return 0
    world.execute = execute
    code, _ = world.serve(scheduled=False)
    log = os.popen(f"git -C {world.origin} log --format=%s main -3").read()
    assert code == 0 and ran == [["sync_catalogue.py", "--from-watches"]] and world.sent() == []
    assert ("the watches read" in log) == news


# ── what the card says ─────────────────────────────────────────────────────
def test_a_check_answered_in_part_is_called_that_and_no_connection_problem(make_monitor, monkeypatch, at):
    from monitor.models import ReadFailure
    from ui import components as C
    from ui import detail

    monitor = make_monitor(interval=5, until=at + timedelta(days=1))
    for why in (reads.UNREAD, "HTTP 503"):
        state = MonitorState(last_check_at=at, last_success_at=at - timedelta(minutes=5), check_count=2, success_count=1,
                             consecutive_errors=1, last_error_kind="ERROR",
                             last_error=checker.describe_failures([ReadFailure("ET1", DAY, why)]))
        assert C.phase_for(monitor, state, at=at).label == "PARTLY CHECKED"
        note = C._note(monitor, state, C.phase_for(monitor, state, at=at), at)
        assert "answered in part" in note and "Connection problem" not in note and "not a \"no tickets\" answer" in note
        assert "Read in part" in detail.checks_now(monitor, state, at)[0]
        assert C.problems_for(monitor, state, at=at) == []
    state.last_error = "Could not reach BookMyShow after 3 attempts"
    assert C.phase_for(monitor, state, at=at).key == "error"
    state.targets[monitor.targets[0].key] = state.target(monitor.targets[0].key)
    state.targets[monitor.targets[0].key].availability = Availability.AVAILABLE
    state.last_error = checker.describe_failures([ReadFailure("ET1", DAY, reads.UNREAD)])
    # Found earlier, and not said again by the last check: last seen, not on sale now.
    assert C.phase_for(monitor, state, at=at).key == "partial" and C.live_target_keys(monitor, state, at) == []
