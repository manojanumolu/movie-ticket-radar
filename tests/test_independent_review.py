"""Defects an independent review reproduced on commit 2225288.

Monitors: the real worker tick, gate, ledger and adapter over a synthetic
BookMyShow. Catalogue: the real sync, or ``monitor.refresh`` with answers built
here. Nothing leaves the test.
"""

from __future__ import annotations

import itertools
import json
from dataclasses import replace
from datetime import timedelta

import pytest

from config.timezone import parse_iso, to_iso
from explorer import snapshot as saved
from monitor import allowance, checker, discovery, ratelimit, reads, refresh
from monitor.models import Availability, MovieRef, Showtime, Snapshot, TheatreTarget, Venue
from monitor.state import load_state, upsert_monitor
from platforms.bookmyshow import BookMyShowProvider
from tests.conftest import FakeResponse, build_payload
from tests.test_bookmyshow_rate_limit_gate import Clock
from tests.test_catalogue_incremental import (
    D1, D2, D3, SIB, World, advance, entry, film, now_ist, record, rows, show, sync, three_events,
)
from tests.test_monitor_reads import DOLBY, FAMILY, END, seen, watch  # noqa: F401 - fixture
from tests.test_runner_allowance import ledger  # noqa: F401 - fixture

DATES = ("20260926", "20260927", "20260928")
LASER = replace(DOLBY, fmt="Laser 4K")
#: Seven events on three dates: 21 requests; 12 without the 4DX, Barco and EPIQ ones.
SEVEN = FAMILY[:6]


# ── 1 and 2. A watch that cannot be read never holds back one that can ─────
class Tickets:
    """Synthetic BookMyShow: counts requests, sells what ``on_sale`` names."""

    def __init__(self):
        self.asked, self.on_sale = [], {}

    def get(self, url, headers=None, params=None, timeout=None):
        code, day = params["eventCode"], params["dateCode"]
        self.asked.append((code, day))
        return FakeResponse(200, build_payload(self.on_sale.get((code, day), []), bookable_dates=DATES,
                                               closed_dates=()))


@pytest.fixture
def worker(monkeypatch, at, ledger):  # noqa: F811
    clock, bms = Clock(at), Tickets()
    ratelimit.reset_memory()
    ratelimit.install(clock=clock).virtual_sleep = True

    class Provider(BookMyShowProvider):
        def list_movies(self, slug="hyderabad"):
            return []

    provider = Provider(session=bms, sleeper=lambda _s: None)
    monkeypatch.setattr(checker, "get_provider", lambda _p: provider)
    monkeypatch.setattr(discovery, "get_provider", lambda _p: provider)
    monkeypatch.setattr(checker, "_decision_time", lambda t: t)

    def tick(minutes=0, **kw):
        clock.advance(seconds=60 * minutes)
        return checker.run_once(at=clock(), mirror=False, **kw)

    tick.bms, tick.clock, tick.ledger = bms, clock, ledger
    return tick


def saved_checks(*monitors):
    return [bool((s := load_state().get(m.id)) and s.last_success_at) for m in monitors]


@pytest.mark.parametrize("order", list(itertools.permutations("abc")))
def test_an_impossible_watch_does_not_stop_a_dolby_one_due_with_it(watch, worker, order):  # noqa: F811
    """Three accounts, one film, the same dates."""
    all_ = {"a": replace(watch("aaa", variants=SEVEN, dates=DATES), owner_uid="u1"),
            "b": replace(watch("bbb", variants=SEVEN, dates=DATES, target=LASER), owner_uid="u2"),
            "c": replace(watch("ccc", variants=SEVEN, dates=DATES), owner_uid="u3")}
    for name in order:
        upsert_monitor(all_[name], mirror=False)
    report = worker()
    assert saved_checks(*(all_[x] for x in "abc")) == [True, False, True]
    assert len(worker.bms.asked) == 12 and report.fetches == 1         # the two Dolby watches share it
    assert [s for s in report.skipped if "needs 21 requests" in s] and allowance.left(worker.clock()) == 6


def test_a_watch_for_both_formats_is_not_answered_from_half_a_read(watch, worker):  # noqa: F811
    """One monitor that also wants another format cannot use the smaller read."""
    both = replace(watch("mix", variants=SEVEN, dates=DATES), targets=[DOLBY, LASER])
    alone = watch("one", variants=SEVEN, dates=DATES)
    for m in (both, alone):
        upsert_monitor(m, mirror=False)
    worker()
    assert saved_checks(both, alone) == [False, True] and reads.too_large(both) == 21 and not reads.too_large(alone)


def test_the_dolby_watch_is_checked_on_every_runner(watch, worker):  # noqa: F811
    good, bad = watch("aaa", variants=SEVEN, dates=DATES), watch("bbb", variants=SEVEN, dates=DATES, target=LASER)
    for m in (bad, good):
        upsert_monitor(m, mirror=False)
    for _runner in range(4):
        worker.ledger.unlink(missing_ok=True)
        before = len(worker.bms.asked)
        for _ in range(10):
            worker(5)
        assert len(worker.bms.asked) - before == 12 + 3 + 3            # every event once, then the Dolby one
    assert load_state()[good.id].last_success_at and not saved_checks(bad)[0]


def test_many_impossible_watches_do_not_fill_the_tick(make_monitor, watch, worker):  # noqa: F811
    """Never checked, they always waited longest: ten of them (24 requests
    each) took the whole tick's request budget, and the watch behind them
    never had a turn."""
    for i in range(10):
        m = watch(f"x{i:02d}", variants=FAMILY, dates=DATES, target=LASER)
        upsert_monitor(replace(m, movie=replace(m.movie, event_code=f"ET0099{i:04d}")), mirror=False)
    good = watch("zzz")
    upsert_monitor(good, mirror=False)
    worker()
    worker(5)
    assert saved_checks(good) == [True] and len(worker.bms.asked) == 2


def test_the_reservation_keeps_what_the_feasible_watch_sends(watch, worker, at):  # noqa: F811
    good, bad = watch("aaa", variants=SEVEN, dates=DATES), watch("bbb", variants=SEVEN, dates=DATES, target=LASER)
    alone = reads.segment_need([good], {}, at, at + END)
    for pair in ([good, bad], [bad, good]):
        assert reads.segment_need(pair, {}, at, at + END) == alone == 120
    assert reads.segment_need([bad], {}, at, at + END) == 0
    small = replace(good, date_codes=["20260926"])                     # 7 whole, 4 without those events
    other = replace(small, id="ccc", targets=[LASER])
    state = {m.id: seen(m, at - timedelta(minutes=1)) for m in (small, other)}
    assert reads.segment_need([small, other], state, at, at + timedelta(minutes=5)) == 7      # due together: whole
    state[other.id] = seen(other, at - timedelta(minutes=2))
    assert reads.segment_need([small, other], state, at, at + timedelta(minutes=5)) == 4 + 7  # apart: each its own


@pytest.mark.parametrize("how", ["force", "monitor_id", "both"])
def test_a_forced_or_targeted_check_reads_what_fits(watch, worker, how):  # noqa: F811
    m = watch("aaa", variants=SEVEN, dates=DATES)
    upsert_monitor(m, mirror=False)
    worker.bms.on_sale[("ET00500002", D2)] = [
        {"venue_code": "ALUC", "venue_name": "Allu Cinemas", "area": "Kokapet", "time": "7:00 PM",
         "time_code": "1900", "date": D2, "fmt": "DOLBY CINEMA", "status": "3"}]
    report = worker(**{**({"force": True} if how != "monitor_id" else {}),
                       **({"monitor_id": m.id} if how != "force" else {}), "notifier": lambda *_a, **_k: True})
    assert len(worker.bms.asked) == 12 and report.fetches == 1
    [target] = load_state()[m.id].targets.values()
    assert target.availability is Availability.AVAILABLE


def test_a_forced_check_that_fits_still_reads_every_event(watch, worker, at):  # noqa: F811
    m = watch("aaa", variants=SEVEN)                                   # one date: 7 requests
    upsert_monitor(m, mirror=False)
    worker()
    worker(25)                                                         # every event has been read
    assert len(worker.bms.asked) == 7 + 1                              # then the Dolby event alone
    worker(1, force=True, monitor_id=m.id)
    assert len(worker.bms.asked) == 7 + 1 + 7


@pytest.mark.parametrize("kw", [{}, {"force": True}])
def test_with_little_left_on_the_runner_the_smaller_read_is_made(watch, worker, at, kw):  # noqa: F811
    good, other = watch("aaa", variants=SEVEN), watch("bbb", variants=SEVEN, target=LASER)
    for m in (good, other):
        upsert_monitor(m, mirror=False)
    for _ in range(allowance.CAP - 5):
        allowance.spend(allowance.OTHER, at)
    report = worker(**kw)
    assert len(worker.bms.asked) == 4 and saved_checks(good, other) == [True, False]
    assert any("needs 7 requests, 5 left" in s for s in report.skipped)


def test_a_watch_that_has_seen_tickets_waits_for_the_whole_read(watch, at):  # noqa: F811
    """The smaller read could miss them; the next whole one would then
    announce the same tickets again."""
    m = watch("aaa", variants=SEVEN)
    [group] = reads.plan(reads.group_for_fetch([m]))
    state = {m.id: seen(m, at, Availability.AVAILABLE)}
    assert reads.split(group, 5, state) == [group] and reads.split(group, 5, {})[0].narrowed


# ── 3. A show is as old as the moment it was seen ──────────────────────────
A, B = "20260926", "20260927"
OTHER = "ET00710001"


def answer(at, shows=(), dates=(A, B), closed=()):
    """``shows``: (venue, date, clock)."""
    return Snapshot(movie=MovieRef(platform="bookmyshow", event_code="x", title="x", region_code="HYD",
                                   region_slug="hyderabad", city="Hyderabad", source_url=""),
                    venues=[Venue(code=v, name=v, area="") for v, *_ in shows],
                    showtimes=[Showtime(venue_code=v, venue_name=v, session_id=f"{v}{d}{t}", date_code=d,
                                        time_label=t, time_code=t, format_label="", availability=Availability.AVAILABLE)
                               for v, d, t in shows],
                    bookable_dates=list(dates), closed_dates=list(closed), fetched_at=at)


@pytest.fixture
def one(make_monitor, monkeypatch, at):
    """A film with one sibling and its empty record."""
    movie = film(make_monitor, 0, ((OTHER, "4DX 3D"),))
    return movie, refresh.blank(movie), movie.event_code


def offered(movie, rec, at, day=B):
    got = saved.movie_record(movie.id, at=at, data={"movies": {movie.id: rec}})
    return sorted(r[0] for r in (got or {"shows": []})["shows"] if r[1] == day)


def test_an_unrelated_answer_never_renews_an_old_show(one, at):
    movie, rec, main = one
    refresh.merge(rec, main, A, answer(at, [("AMB", A, "1900"), ("OLD", B, "0015")]), at)
    assert offered(movie, rec, at + timedelta(hours=30)) == ["OLD"]                      # the boundary itself
    assert offered(movie, rec, at + timedelta(hours=30, seconds=1)) == []
    later = at + timedelta(hours=32)
    refresh.merge(rec, main, A, answer(later, [("AMB", A, "1900")]), later)
    refresh.merge(rec, OTHER, B, answer(later, [("PVR", B, "2100")]), later)
    assert offered(movie, rec, later) == ["PVR"]
    assert saved.day_state(rec, B, at=later).state == saved.PARTIAL                      # and said to be partial


def test_a_show_seen_again_has_its_new_time_and_stands_once(one, at):
    movie, rec, main = one
    refresh.merge(rec, main, A, answer(at, [("AMB", A, "1900"), ("LATE", B, "0015")]), at)
    again = at + timedelta(hours=20)
    refresh.merge(rec, main, A, answer(again, [("AMB", A, "1900"), ("LATE", B, "0015")]), again)
    assert [r[9] for r in rec["shows"] if r[1] == B] == [to_iso(again)]
    assert offered(movie, rec, at + timedelta(hours=49)) == ["LATE"]
    got = saved.movie_record(movie.id, at=again, data={"movies": {movie.id: rec}})
    assert parse_iso(got["read_at"]) == again
    own = again + timedelta(hours=1)
    refresh.merge(rec, main, B, answer(own, [("PVR", B, "2100")]), own)                 # the day's own answer decides
    assert [(r[0], len(r)) for r in rec["shows"] if r[1] == B] == [("PVR", 9)]


def test_each_event_keeps_the_time_of_its_own_late_show(one, at):
    movie, rec, main = one
    refresh.merge(rec, main, A, answer(at, [("ONE", B, "0015"), ("AMB", A, "1900")]), at)
    second = at + timedelta(hours=10)
    refresh.merge(rec, OTHER, A, answer(second, [("TWO", B, "0030"), ("AMB", A, "2100")]), second)
    assert offered(movie, rec, at + timedelta(hours=29)) == ["ONE", "TWO"]
    assert offered(movie, rec, at + timedelta(hours=35)) == ["TWO"]


def test_an_older_file_s_shows_keep_that_file_s_time(one, at):
    """A date the whole-film read missed: its late shows are as old as it."""
    movie, _, main = one
    old = {"region": "hyderabad", "read_at": to_iso(at), "venues": {"AMB": ["AMB", ""], "OLD": ["OLD", ""]},
           "missing_dates": [B], "shows": [["AMB", A, "1900", "1900", "", "", "s1", 0],
                                           ["OLD", B, "0015", "0015", "", "", "s2", 0]]}
    rec = refresh.adopt(old, movie, {"bookable_dates": [A, B]}, at)
    assert [len(r) for r in rec["shows"]] == [9, 10] and offered(movie, rec, at) == ["OLD"]
    later = at + timedelta(hours=31)
    refresh.merge(rec, main, A, answer(later, [("AMB", A, "1900")]), later)
    assert offered(movie, rec, later) == []
    rec = json.loads(json.dumps(rec))
    rec["shows"] = [[*r[:9], "damaged"] if r[1] == B else r for r in rec["shows"]]       # an unknown time is no time
    assert offered(movie, refresh.adopt(rec, movie, None, later), later) == []


# ── 4. An answer about another day ─────────────────────────────────────────
def test_another_day_s_answer_does_not_empty_the_day_asked_for(one, at):
    movie, rec, main = one
    refresh.merge(rec, main, B, answer(at, [("AMB", B, "1900")]), at)
    later = at + timedelta(hours=19)
    assert refresh.merge(rec, main, B, answer(later, [("PVR", A, "1900")]), later) is None
    part = rec["parts"][f"{main}|{B}"]
    assert parse_iso(part["read_at"]) == at and parse_iso(part["failed_at"]) == later    # as old as it was
    assert offered(movie, rec, later) == ["AMB"] and offered(movie, rec, later, A) == ["PVR"]
    assert B not in [p.date for p in refresh.due(rec, movie, later) if p.event == main]  # not at once
    assert B in [p.date for p in refresh.due(rec, movie, later + timedelta(hours=2)) if p.event == main]
    refresh.merge(rec, main, B, answer(later, []), later)                                # now it answers for B
    assert offered(movie, rec, later) == [] and "failed_at" not in rec["parts"][f"{main}|{B}"]


def test_a_day_never_read_stays_unread(one, at):
    movie, rec, main = one
    rec["events"][OTHER] = {"at": to_iso(at), "dates": [], "closed": []}
    refresh.merge(rec, main, B, answer(at, [("PVR", A, "1900")]), at)
    assert saved.day_state(rec, B, at=at).state == saved.UNREAD
    assert refresh.coverage(rec, movie, at)["unread"] >= 1


def test_an_answer_without_dates_does_not_renew_the_list_of_dates(one, at):
    """Else a day the old list left out would be "not on sale" for ever."""
    movie, rec, main = one
    rec["events"][OTHER] = {"at": to_iso(at + timedelta(hours=31)), "dates": [], "closed": []}
    refresh.merge(rec, main, A, answer(at, [("AMB", A, "1900")], dates=(A,)), at)
    assert saved.day_state(rec, B, at=at).state == saved.NOT_ON_SALE
    later = at + timedelta(hours=31)
    for snap in (answer(later, [], ()), answer(later, [("PVR", D3, "1900")], ())):
        refresh.merge(rec, main, A, snap, later)
        assert parse_iso(rec["events"][main]["at"]) == at
        assert saved.day_state(rec, B, at=later).state == saved.UNREAD


# ── The second review, of a02bf99 ──────────────────────────────────────────
def test_shows_without_a_list_of_dates_say_nothing_about_other_dates(one, at):
    movie, rec, main = one
    rec["events"][OTHER] = {"at": to_iso(at), "dates": [], "closed": []}
    refresh.merge(rec, main, A, answer(at, [("AMB", A, "1900")], (A, B), (D3,)), at)
    later = at + timedelta(hours=13)
    assert refresh.merge(rec, main, A, answer(later, [("NEW", A, "2000")], ()), later) == A
    assert offered(movie, rec, later, A) == ["NEW"]                    # the day asked for is updated
    assert parse_iso(rec["parts"][f"{main}|{A}"]["read_at"]) == later
    assert rec["events"][main] == {"at": to_iso(at), "dates": [A, B], "closed": [D3]}
    assert saved.day_state(rec, B, at=later).state == saved.UNREAD     # was "not on sale"
    assert (main, B) in refresh.parts_of(rec, movie, later)
    # With no list ever seen, no other date is known to be off sale.
    rec = refresh.blank(movie)
    refresh.merge(rec, main, A, answer(at, [("AMB", A, "1900")], ()), at)
    assert rec["events"][main]["dates"] == [A] and "at" not in rec["events"][main]
    assert saved.day_state(rec, B, at=at).state == saved.UNREAD


def test_the_default_date_s_shows_without_a_list_keep_the_other_dates(one, at):
    movie, rec, main = one
    refresh.merge(rec, main, "", answer(at, [("AMB", A, "1900")], (A, B)), at)
    later = at + timedelta(hours=13)
    assert refresh.merge(rec, main, "", answer(later, [("NEW", A, "2000")], ()), later) == A
    assert rec["events"][main]["dates"] == [A, B] and rec["events"][main]["at"] == to_iso(at)


@pytest.mark.parametrize("asked", [A, ""])
def test_blank_answers_are_never_believed_however_often(one, at, asked):
    movie, rec, main = one
    rec["events"][OTHER] = {"at": to_iso(at), "dates": [], "closed": []}
    refresh.merge(rec, main, A, answer(at, [("AMB", A, "1900"), ("LATE", B, "0015")], (A, B)), at)
    shows, event = [list(r) for r in rec["shows"]], dict(rec["events"][main])
    for n in range(1, 9):
        later = at + timedelta(hours=3 * n)
        assert refresh.merge(rec, main, asked, answer(later, [], ()), later) is None
        assert rec["shows"] == shows and rec["events"][main] == event
        assert parse_iso(rec["parts"][f"{main}|{A}"]["read_at"]) == at
    if asked:
        assert rec["parts"][f"{main}|{A}"]["fails"] == 8               # asked again ever more seldom
    old = at + timedelta(hours=31)
    assert offered(movie, rec, old, A) == [] and saved.day_state(rec, A, at=old).state == saved.EXPIRED


def test_a_film_that_only_ever_answered_blank_is_unknown(one, at):
    movie, rec, main = one
    for n in range(3):
        assert refresh.merge(rec, main, "", answer(at + timedelta(hours=9 * n), [], ()), at) is None
    assert rec["events"] == {} and saved.day_state(rec, A, at=at).state == saved.UNREAD
    assert refresh.coverage(rec, movie, at)["never"] and rec["parts"][f"{main}|"]["fails"] == 3
    assert refresh.merge(rec, main, "", answer(at, [], (), (B,)), at) == ""      # closed dates: known, none on sale
    assert saved.day_state(rec, B, at=at).state != saved.COMPLETE and not refresh.coverage(rec, movie, at)["never"]


def test_a_blank_answer_still_shows_the_event_exists(make_monitor, at):
    """200 between two 404s of the event's own page: not two in a row."""
    movie = film(make_monitor, 0, SIB[:1])
    rec, code = refresh.blank(movie), SIB[0][0]
    refresh.merge(rec, code, D1, answer(at, [("PVR", D1, "2100")], (D1,)), at)
    page = refresh.Part(movie.id, code, "", at, refresh.DUE)
    assert refresh.not_found(rec, page, at) is False
    refresh.merge(rec, code, "", answer(at, [], ()), at)
    assert refresh.not_found(rec, page, at) is False and len(rec["shows"]) == 1
    assert refresh.not_found(rec, page, at) is True


@pytest.mark.parametrize("shows, dates, closed, said, state", [
    ([("AMB", B, "1900")], (A, B), (), "shows", saved.COMPLETE),
    ([], (A, B), (), "empty", saved.COMPLETE),
    ([], (A,), (B,), "not on sale", saved.NOT_ON_SALE),
    ([("AMB", A, "1900")], (A,), (), "not on sale", saved.NOT_ON_SALE),
    ([("AMB", A, "1900")], (), (), "another day", saved.UNREAD),
    ([], (), (), "nothing", saved.UNREAD),
])
def test_what_an_answer_says_about_the_day(make_monitor, at, shows, dates, closed, said, state):
    movie = film(make_monitor)
    rec, snap = refresh.blank(movie), answer(at, shows, dates, closed)
    rec["events"][movie.event_code] = {"at": to_iso(at), "dates": [A, B], "closed": []}
    assert refresh.verdict(snap, B) == said
    refresh.merge(rec, movie.event_code, B, snap, at)
    assert saved.day_state(rec, B, at=at).state == state


def test_the_sync_asks_again_and_says_what_it_could_not_read(make_monitor, monkeypatch, capsys):
    a = film(make_monitor)
    w = World([a], {a.event_code: {d: [show("AMB", d)] for d in (D1, D2)}})
    sync(w, monkeypatch)
    advance(monkeypatch, 19)
    wrong = FakeResponse(200, build_payload([show("PVR", D1)], bookable_dates=(D1, D2), closed_dates=()))
    w.override = {(a.event_code, D2): wrong}
    result = sync(w, monkeypatch)
    assert [r[0] for r in rows(a, D2)] == ["AMB"] and result["complete"] is False
    assert w.calls.count((a.event_code, D2)) == 1 and "does not cover this date" in capsys.readouterr().out
    w.override = {}
    w.events[a.event_code][D2] = [show("NEW", D2)]
    advance(monkeypatch, 3)
    sync(w, monkeypatch)
    assert [r[0] for r in rows(a, D2)] == ["NEW"]


# ── 5. A 404 for one date ──────────────────────────────────────────────────
def test_404s_for_two_dates_erase_no_show(make_monitor, at):
    movie = film(make_monitor, 0, SIB[:1])
    rec, code = refresh.blank(movie), SIB[0][0]
    for day in (D1, D2, D3):
        refresh.merge(rec, code, day, answer(at, [("PVR", day, "2100")], (D1, D2, D3)), at)
    before = [list(r) for r in rec["shows"]]
    later = at + timedelta(hours=13)
    for day in (D1, D2, D1):
        assert refresh.not_found(rec, refresh.Part(movie.id, code, day, later, refresh.DUE), later) is False
    assert rec["shows"] == before and all(parse_iso(rec["parts"][f"{code}|{d}"]["read_at"]) == at for d in (D1, D2, D3))
    # The event's own page is asked before any other date of it.
    assert [p.date for p in refresh.due(rec, movie, later + timedelta(hours=9)) if p.event == code] == [""]


def test_dates_that_answer_404_while_the_event_lives_cost_nothing(make_monitor, monkeypatch):
    a, w = three_events(make_monitor)
    sync(w, monkeypatch)
    code = SIB[0][0]
    before = [r for r in rows(a) if r[8] == code]
    w.override = {(code, D1): FakeResponse(404), (code, D2): FakeResponse(404)}
    advance(monkeypatch, 16)
    asked = []
    for _ in range(3):
        advance(monkeypatch, 3)
        sync(w, monkeypatch)
        asked += [c for c in w.calls if c[0] == code]
        assert [r for r in rows(a) if r[8] == code] == before          # its page answered each time: it is there
    assert (code, "") in asked and len(asked) <= 12


def test_an_event_that_is_gone_is_removed_after_its_page_says_so_twice(make_monitor, monkeypatch):
    a, w = three_events(make_monitor)
    sync(w, monkeypatch)
    code = SIB[0][0]
    del w.events[code]
    advance(monkeypatch, 13)
    sync(w, monkeypatch)
    assert w.calls.count((code, "")) == 1 and len([r for r in rows(a) if r[8] == code]) == 3
    advance(monkeypatch, 3)
    sync(w, monkeypatch)
    assert w.calls.count((code, "")) == 1 and not [r for r in rows(a) if r[8] == code]
    assert len(rows(a)) == 8 and "4DX" not in json.dumps(entry(a)["listings"])
    advance(monkeypatch, 3)
    sync(w, monkeypatch)
    assert not [c for c in w.calls if c[0] == code]                    # and not asked for again today


# ── 6. What no monitor could use goes to the catalogue ─────────────────────
def test_the_most_a_choice_of_reads_can_take():
    assert allowance.most([(5,)] * 9, 18) == 15
    assert allowance.most([(7, 5)] * 9, 18) == 17
    assert allowance.most([(1,)] * 40, 18) == 18
    assert allowance.most([(12,)] * 9, 6) == 0 and allowance.most([], 18) == 0


def test_the_sync_gets_only_what_no_monitor_could_use(watch, ledger, at):  # noqa: F811
    """Ten checks of 5 requests: three fit, and 3 requests are no use to a
    fourth. The monitors send the same with the sync beside them."""
    sizes = [(5,)] * 10
    allowance.reserve(lambda _end: sizes, at)
    assert json.loads(ledger.read_text())["needed"] == 50 and allowance.room_for_sync(at) == 3
    assert [bool(allowance.spend(allowance.SYNC, at)) for _ in range(4)] == [False] * 3 + [True]
    for n in range(3):
        allowance.reserve(lambda _end, n=n: sizes[n:], at)
        assert allowance.left(at) >= 5 and allowance.room_for_sync(at) == 0
        assert all(allowance.spend(allowance.MONITOR, at) == "" for _ in range(5))
    allowance.reserve(lambda _end: [(1,)] * 40, at)
    assert allowance.room_for_sync(at) == 0
