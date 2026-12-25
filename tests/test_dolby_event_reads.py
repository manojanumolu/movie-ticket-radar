"""The Dolby Cinema watch of a film with seven events, every five minutes.

``City`` is a fake BookMyShow that answers each event separately, under the
real worker loop, checker, planner, gate and adapter; every segment is a new
runner with its own allowance, started 35 seconds after the last one ended.
Intervals and request counts are read off the requests it received. No
request leaves the test.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import replace
from datetime import timedelta

import pytest

from monitor import allowance, checker, discovery, ratelimit, reads, worker
from monitor.models import Availability, Monitor, MovieRef, TheatreTarget
from monitor.sharing import group_for_fetch
from monitor.state import load_history, load_state, upsert_monitor
from platforms.bookmyshow import BookMyShowProvider
from tests.conftest import FakeResponse, build_payload
from tests.test_bookmyshow_rate_limit_gate import Clock

MAIN, THREE_D, DOLBY, IV3, IV2, HDR, FOURDX = (f"ET0070000{i}" for i in range(7))
NAMES = ((THREE_D, "3D"), (DOLBY, "Dolby Cinema 3D"), (IV3, "Infinity Vision 3D"), (IV2, "Ms Infvsn 2D"),
         (HDR, "HDR By Barco"), (FOURDX, "Ms - Inf Vsn 4DX 3D"))
DAY, NEXT = "20260926", "20260927"
ALLU = TheatreTarget("ALUC", "Allu Cinemas", "Kokapet", "Dolby Cinema")
HANDOVER = 35


def show(time="0930", *, date=DAY, status="3", fmt="DOLBY CINEMA", venue="ALUC", session=None):
    return {"venue_code": venue, "venue_name": {"ALUC": "Allu Cinemas"}.get(venue, venue), "area": "Kokapet",
            "time": f"{time[:2]}:{time[2:]} AM", "time_code": time, "date": date, "fmt": fmt, "status": status,
            "session_id": session or f"{venue}{date}{time}{fmt[:3]}"}


class City:
    """What BookMyShow sells, per event; every request it was sent."""

    def __init__(self, clock):
        self.clock, self.asked, self.listed, self.runner = clock, [], 0, 0
        self.shows = {MAIN: [show("1000", fmt="ATMOS")], **{code: [] for code, _ in NAMES}}
        self.answers: dict = {}                       # event -> what to answer instead
        self.family = NAMES

    def get(self, url, headers=None, params=None, timeout=None):
        code, date = params["eventCode"], params["dateCode"]
        self.runner += 1
        assert self.runner <= allowance.CAP, "more than one runner's allowance was sent"
        self.asked.append((self.clock(), code, date))
        if code in self.answers:
            return self.answers[code]
        if code not in self.shows:
            return FakeResponse(404)
        return FakeResponse(200, build_payload([s for s in self.shows[code] if s["date"] == date],
                                               bookable_dates=(DAY, NEXT), closed_dates=()))

    def minutes(self, start, code=DOLBY, date=DAY):
        return [round((t - start).total_seconds() / 60, 2) for t, c, d in self.asked if (c, d) == (code, date)]


@pytest.fixture
def city(monkeypatch, at, tmp_path):
    clock = Clock(at)
    bms = City(clock)

    class Provider(BookMyShowProvider):
        def list_movies(self, slug="hyderabad"):
            bms.listed += 1
            return [film(bms.family)]

    provider = Provider(session=bms, sleeper=lambda _s: None)
    monkeypatch.setattr(checker, "get_provider", lambda _p: provider)
    monkeypatch.setattr(discovery, "get_provider", lambda _p: provider)
    monkeypatch.setattr(checker, "_decision_time", lambda t: t)
    monkeypatch.setattr(checker, "now_ist", clock)
    bms.start, bms.mails, bms.per_runner, bms.tmp, bms.monkeypatch = at, [], [], tmp_path, monkeypatch
    bms.todo = []
    return bms


def film(names=NAMES, event=MAIN):
    return MovieRef(platform="bookmyshow", event_code=event, title="Seven Versions", region_code="HYD",
                    region_slug="hyderabad", city="Hyderabad", language="English", variants=tuple(names),
                    source_url=f"https://in.bookmyshow.com/movies/hyderabad/seven-versions/buytickets/{event}")


def watch(city, name="a", *, target=ALLU, dates=(DAY,), interval=5, names=NAMES, event=MAIN, save=True):
    monitor = Monitor(id=name, movie=film(names, event), targets=[target], interval_minutes=interval,
                      monitor_until=city.start + timedelta(days=2), notify_email="w@example.com",
                      owner_uid=f"uid-{name}", date_codes=list(dates))
    if save:
        upsert_monitor(monitor, mirror=False)
    return monitor


def run(city, segments=1, *, minutes=50):
    """Segments through the real loop; ``city.todo`` holds (minute, action)."""
    def notify(monitor, change):
        city.mails.append((round((city.clock() - city.start).total_seconds() / 60, 1), monitor.id,
                           change.kind.value, tuple(change.time_labels)))

    def sleep(seconds):
        city.clock.advance(seconds=seconds)
        for item in [x for x in city.todo if city.clock() >= city.start + timedelta(minutes=x[0])]:
            city.todo.remove(item)
            item[1]()

    for _ in range(segments):
        ledger = city.tmp / f"allowance-{len(city.per_runner)}.json"
        city.monkeypatch.setenv(allowance.LEDGER_ENV, str(ledger))
        city.runner = 0
        ratelimit.reset_memory()
        ratelimit.install(clock=city.clock).virtual_sleep = True
        worker.run_loop(max_minutes=minutes, poll_seconds=30, clock=city.clock, sleeper=sleep, notifier=notify,
                        use_git=False, chain=False)
        city.per_runner.append(city.runner)
        sleep(HANDOVER)


def gaps(minutes):
    return [round(b - a, 2) for a, b in zip(minutes, minutes[1:])]


def answer(name="a"):
    return next((t.availability for t in load_state()[name].targets.values()), Availability.UNKNOWN)


# ── cadence and requests ──────────────────────────────────────────────────
def test_the_seven_event_watch_is_checked_every_five_minutes_across_handovers(city):
    """Three segments, over two and a half hours: 19.5 and 30 minutes apart before."""
    watch(city)
    run(city, 3)
    asked = city.minutes(city.start)
    print("MEAS gaps", gaps(asked), "per runner", city.per_runner)
    assert len(asked) >= 30 and asked[-1] > 140
    assert min(gaps(asked)) >= 4.9 and max(gaps(asked)) <= 5.7           # 5 min; a handover adds under 40 s
    assert max(city.per_runner) <= 17
    for code in (MAIN, *(c for c, _ in NAMES if c != DOLBY)):
        assert max(gaps(city.minutes(city.start, code))) <= 52           # every other event once a runner


@pytest.mark.parametrize("interval, checks", [(2, 13), (10, 5)])
def test_two_and_ten_minute_watches_of_the_same_film(city, interval, checks):
    watch(city, interval=interval)
    run(city)
    asked = city.minutes(city.start)
    print("MEAS", interval, gaps(asked), city.per_runner)
    assert len(asked) >= checks - 1 and max(gaps(asked)) <= 10 and (interval == 2 or set(gaps(asked)) == {10.0})


def test_a_new_runner_after_a_lost_one_starts_with_every_event(city):
    watch(city)
    run(city, 1, minutes=17)                                    # the runner is lost here
    city.clock.advance(minutes=12)
    before = len(city.asked)
    run(city)
    assert {c for _, c, _ in city.asked[before:before + 7]} == {MAIN, *(c for c, _ in NAMES)}
    assert city.per_runner[1] == 16 and set(gaps(city.minutes(city.start))[-8:]) == {5.0}


# ── releases ──────────────────────────────────────────────────────────────
@pytest.mark.parametrize("minute", [0.6, 5.5, 47.0, 50.2, 61.0])
def test_a_release_is_mailed_at_the_next_check_and_only_once(city, minute):
    watch(city)
    city.todo = [(minute, lambda: city.shows[DOLBY].extend([show("0930"), show("1150")]))]
    run(city, 3)
    [(when, _, kind, times)] = city.mails
    print("MEAS release", minute, "mail", when)
    assert minute <= when <= minute + 5.7 and kind == "TICKETS_LIVE" and len(times) == 2
    assert max(gaps(city.minutes(city.start))) <= 5.7 and max(city.per_runner) <= 17       # also after it


def test_a_further_show_is_mailed_once_as_a_new_showtime(city):
    watch(city)
    city.shows[DOLBY] = [show("0930")]
    city.todo = [(95, lambda: city.shows[DOLBY].append(show("1150")))]
    run(city, 3)
    assert [k for _, _, k, _ in city.mails] == ["TICKETS_LIVE", "NEW_SHOWTIME"]


def test_only_the_theatre_screen_date_and_language_watched_are_mailed(city):
    watch(city)
    city.shows[DOLBY] = [show(venue="AMBH"), show(date=NEXT), show("1150", status="0"), show("1210", status=None)]
    city.shows[THREE_D] = [show("1300", fmt="DOLBY ATMOS"), show("1310", fmt="LASER")]
    city.shows["ET00799999"] = [show()]                         # the same film in another language: another row
    run(city, 2)
    assert city.mails == [] and answer() is Availability.NOT_BOOKABLE
    assert "ET00799999" not in {c for _, c, _ in city.asked}


def test_the_mail_links_and_labels_are_those_of_a_whole_read(city):
    """The Dolby event asked first, and asked as a sibling, give one answer."""
    m = watch(city, save=False)
    city.shows[DOLBY] = [show(fmt=""), show("1150")]            # one card without a screen name
    [group] = group_for_fetch([m])
    record = {reads.film_key(group): {"read": dict.fromkeys([MAIN, *(c for c, _ in NAMES)], city.start.isoformat())}}
    small = reads.aimed(group, record, city.start)
    assert small.key.request_count == 1 and small.movie.event_code == DOLBY
    run(city, 0)
    whole = checker.fetch_listing(group.movie, group.date_codes)
    part, _ = checker._learned(small, checker.fetch_listing(checker._aimed_movie(small), group.date_codes),
                               record, city.start)
    a, b = (checker.outcome_for(m, x, at=city.start).results[0] for x in (whole, part))
    assert a.availability is Availability.AVAILABLE and len(a.showtimes) == 2
    assert (a.showtimes, a.booking_url, a.date_codes) == (b.showtimes, b.booking_url, b.date_codes)


# ── events that are not where they were ───────────────────────────────────
def test_a_dolby_event_created_while_watching_is_read_once_it_is_listed(city):
    city.family = tuple(x for x in NAMES if x[0] != DOLBY)
    del city.shows[DOLBY]
    watch(city, names=city.family)

    def created():
        city.family, city.shows[DOLBY] = NAMES, [show()]
    city.todo = [(21, created)]
    run(city, 2)
    print("MEAS new event at 21: mail", city.mails, city.per_runner)
    assert len(city.mails) == 1 and city.mails[0][0] <= 21 + 20 and max(city.per_runner) <= 18


def test_a_second_dolby_event_is_read_at_once_without_reading_the_rest_again(city):
    new = ("ET00700009", "Dolby Cinema 2D")
    watch(city)

    def created():
        city.family, city.shows[new[0]] = (*NAMES, new), [show("1150")]
    city.todo = [(16, created)]
    run(city, 2)
    print("MEAS second event at 16: mail", city.mails, city.per_runner, gaps(city.minutes(city.start)))
    assert len(city.mails) == 1 and city.mails[0][0] <= 16 + 20 and max(city.per_runner) <= allowance.CAP


def test_shows_moved_to_another_event_are_found_and_not_mailed_again(city):
    watch(city)
    city.shows[DOLBY] = [show()]

    def moved():
        city.shows[THREE_D], city.shows[DOLBY] = city.shows[DOLBY], []
    city.todo = [(12, moved)]
    run(city, 2)
    print("MEAS moved", city.per_runner, gaps(city.minutes(city.start)))
    assert len(city.mails) == 1 and answer() is Availability.AVAILABLE
    first = city.minutes(city.start, THREE_D)
    assert 12 < first[1] <= 21 and max(city.per_runner) <= allowance.CAP


def test_an_event_replaced_by_a_new_one_is_followed(city):
    watch(city)
    city.shows[DOLBY] = [show()]

    def replaced():
        city.family = tuple(("ET00700010", n) if c == DOLBY else (c, n) for c, n in NAMES)
        city.shows["ET00700010"] = city.shows.pop(DOLBY)                # HTTP 404 from now on
    city.todo = [(12, replaced)]
    run(city, 3)
    print("MEAS replaced", city.per_runner, city.minutes(city.start, "ET00700010")[:4], city.mails)
    assert answer() is Availability.AVAILABLE and max(city.per_runner) <= allowance.CAP
    # Between the two events nothing was on sale anywhere: the return is news.
    assert len(city.mails) == 2


def test_one_404_from_the_dolby_event_costs_one_check(city):
    """It read every event at every later check, and the run was used up."""
    watch(city)
    city.todo = [(12, lambda: city.answers.update({DOLBY: FakeResponse(404)})), (17, city.answers.clear),
                 (22, lambda: city.shows[DOLBY].append(show()))]
    run(city, 2)
    assert set(gaps(city.minutes(city.start))[:9]) == {5.0} and city.per_runner[0] == 16
    assert [m[0] for m in city.mails] == [25.0]


@pytest.mark.parametrize("answer_", [FakeResponse(404), FakeResponse(503), FakeResponse(403),
                                     FakeResponse(200, build_payload([]))])
def test_tickets_already_mailed_are_not_forgotten_by_a_check_that_saw_less(city, answer_):
    watch(city)
    city.shows[DOLBY] = [show()]
    known = []
    city.todo = [(12, lambda: city.answers.update({DOLBY: answer_})), (17, city.answers.clear)]
    city.todo += [(t, lambda: known.append(answer())) for t in (14, 16, 19, 21, 40)]
    run(city, 3)
    assert set(known) == {Availability.AVAILABLE} and len(city.mails) == 1


def test_a_dolby_show_under_an_unexpected_event_is_found_by_the_next_runner_then_followed(city):
    """The blind spot: an event known, read and empty is read once a runner."""
    watch(city)
    city.todo = [(1, lambda: city.shows[THREE_D].append(show()))]
    run(city, 2)
    print("MEAS unexpected at 1: mail", city.mails, city.per_runner)
    assert len(city.mails) == 1 and 45 <= city.mails[0][0] <= 51
    assert len(city.minutes(city.start, THREE_D)) >= 6                  # read with the Dolby event from then on


def test_an_answer_that_cannot_be_placed_is_no_answer(city, monkeypatch):
    watch(city)
    city.shows[DOLBY] = [show()]
    city.todo = [(12, lambda: monkeypatch.setattr(reads, "learn", lambda *_a, **_k: 1 / 0))]
    run(city)
    assert load_state()["a"].consecutive_errors and answer() is Availability.AVAILABLE and len(city.mails) == 1


# ── answers that are not answers ──────────────────────────────────────────
@pytest.mark.parametrize("bad", ["503", "malformed", "not json shape", "403"])
def test_a_failed_check_is_unknown_and_never_unavailable(city, bad):
    watch(city)
    city.shows[DOLBY] = [show()]
    city.answers = {}
    reply = {"503": FakeResponse(503), "403": FakeResponse(403), "malformed": FakeResponse(200, {"data": {"x": 1}}),
             "not json shape": FakeResponse(200, [])}[bad]
    city.todo = [(12, lambda: city.answers.update({DOLBY: reply})), (18, city.answers.clear)]
    run(city, 2)
    assert len(city.mails) == 1 and answer() is Availability.AVAILABLE
    assert max(city.per_runner) <= allowance.CAP
    assert any(h.get("kind") == "ERROR" for h in load_history()) or load_state()["a"].success_count < load_state()["a"].check_count


def test_an_event_that_did_not_answer_is_asked_again_alone(city):
    watch(city)
    city.answers = {IV3: FakeResponse(403)}
    city.todo = [(7, city.answers.clear)]
    seen = []
    city.todo += [(1, lambda: seen.append((answer(), load_state()["a"].last_error))),
                  (12, lambda: seen.append((answer(), load_state()["a"].last_error)))]
    run(city)
    assert seen[0][0] is Availability.UNKNOWN and seen[0][1]            # not "not available"
    assert seen[1][0] is Availability.SHOW_NOT_AVAILABLE and seen[1][1] == ""
    assert len(city.minutes(city.start, MAIN)) == 1 and len(city.minutes(city.start, IV3)) == 3


def test_a_rate_limit_stops_everything_until_its_end(city):
    watch(city)
    refusal = FakeResponse(429)
    refusal.headers = {"Retry-After": "1500"}
    city.todo = [(12, lambda: city.answers.update({DOLBY: refusal})), (16, city.answers.clear)]
    run(city, 2)
    asked = [round((t - city.start).total_seconds() / 60, 1) for t, _, _ in city.asked]
    print("MEAS 429", sorted(set(asked)))
    assert not [t for t in asked if 15.1 < t < 40] and city.mails == []
    assert answer() is Availability.SHOW_NOT_AVAILABLE


def test_with_little_allowance_left_the_dolby_event_is_read_and_the_rest_is_called_unread(city, monkeypatch):
    watch(city)
    monkeypatch.setenv(allowance.LEDGER_ENV, str(city.tmp / "short.json"))
    ratelimit.reset_memory()
    ratelimit.install(clock=city.clock).virtual_sleep = True
    for _ in range(15):
        allowance.spend(allowance.OTHER, city.start)
    checker.run_once(at=city.start, mirror=False)
    assert [c for _, c, _ in city.asked] == [MAIN, THREE_D, DOLBY]
    ms = load_state()["a"]
    assert ms.last_success_at is None and "still to be read" in ms.last_error and answer() is Availability.UNKNOWN
    # Tickets are reported however little was read.
    city.shows[DOLBY] = [show()]
    monkeypatch.setenv(allowance.LEDGER_ENV, str(city.tmp / "shorter.json"))
    for _ in range(17):
        allowance.spend(allowance.OTHER, city.start)
    checker.run_once(at=city.start + timedelta(minutes=5), mirror=False, notifier=lambda _m, c: city.mails.append(c))
    assert city.asked[-1][1] == DOLBY and len(city.mails) == 1 and answer() is Availability.AVAILABLE


# ── several monitors ──────────────────────────────────────────────────────
def test_monitors_sharing_the_listing_cost_what_one_costs(city):
    for name in "abcde":
        watch(city, name)
    city.todo = [(22, lambda: city.shows[DOLBY].append(show()))]
    run(city, 2)
    assert city.per_runner == [16, 16] and max(gaps(city.minutes(city.start))) <= 5.7
    assert Counter(who for _, who, _, _ in city.mails) == dict.fromkeys("abcde", 1)


def test_a_second_monitor_started_later_joins_the_first_ones_reads(city):
    """Apart they took turns, 8.3 minutes each, for one and the same answer."""
    watch(city, "a")
    second = watch(city, "b", save=False)
    city.todo = [(7, lambda: upsert_monitor(second, mirror=False)), (62, lambda: city.shows[DOLBY].append(show()))]
    checked = {"a": [], "b": []}
    real = checker._check_one

    def spy(monitor, *args, **kw):
        checked[monitor.id].append((city.clock() - city.start).total_seconds() / 60)
        return real(monitor, *args, **kw)
    city.monkeypatch.setattr(checker, "_check_one", spy)
    run(city, 3)
    print("MEAS joined", {k: [round(x, 1) for x in v[:6]] for k, v in checked.items()}, city.per_runner)
    assert checked["b"][0] <= 8.5 and checked["a"][3:] == checked["b"][1:]
    assert max(gaps(checked["a"])) <= 5.7 and max(gaps(checked["b"])) <= 5.7
    assert sorted(who for _, who, _, _ in city.mails) == ["a", "b"] and max(city.per_runner) <= allowance.CAP


def test_the_catalogue_sync_takes_the_rest_and_the_interval_holds(city):
    watch(city)
    taken = []

    def sync():
        while not allowance.spend(allowance.SYNC, city.clock()):
            taken.append(1)
    city.todo = [(t, sync) for t in (1, 20, 40)]
    run(city)
    assert len(taken) == 2 and city.per_runner == [16]                  # 18 in all
    assert set(gaps(city.minutes(city.start))) == {5.0}


def test_two_dates_are_checked_as_often_as_the_allowance_lets_them(city):
    watch(city, "a")
    watch(city, "b", dates=(NEXT,))
    run(city, 3)
    for date in (DAY, NEXT):
        print("MEAS two dates", date, city.minutes(city.start, date=date), city.per_runner)
        assert max(gaps(city.minutes(city.start, date=date))) <= 17.2                   # 38.9 before
    assert max(city.per_runner) <= allowance.CAP


def test_beside_a_single_event_monitor(city):
    watch(city, "a")
    city.shows["ET00800000"] = []
    watch(city, "b", names=(), event="ET00800000")
    run(city, 3)
    print("MEAS beside single", city.minutes(city.start), city.minutes(city.start, "ET00800000"), city.per_runner)
    for code in (DOLBY, "ET00800000"):
        assert max(gaps(city.minutes(city.start, code))) <= 8.7
    assert max(city.per_runner) <= allowance.CAP


def test_a_watch_for_another_screen_still_reads_every_event(city):
    watch(city, target=replace(ALLU, fmt="IMAX"))
    run(city)
    assert Counter(c for _, c, _ in city.asked)[FOURDX] == Counter(c for _, c, _ in city.asked)[DOLBY] == 2


# ── creating, editing, stopping, resuming ─────────────────────────────────
def test_editing_stopping_and_resuming(city):
    m = watch(city)

    def saved(**kw):
        upsert_monitor(replace(m, **kw), mirror=False)

    city.shows[DOLBY] = [show(date=NEXT)]
    stopped = replace(m)
    stopped.stop(city.start)
    city.todo = [(11, lambda: upsert_monitor(stopped, mirror=False))]
    run(city, 2)                                                # the second finds nothing to do
    before, count = len(city.asked), load_state()["a"].check_count
    assert max(city.minutes(city.start)) <= 11
    saved()                                                     # resumed, then another date chosen
    resumed = (city.clock() - city.start).total_seconds() / 60
    city.todo = [(resumed + 12, lambda: saved(date_codes=[NEXT]))]
    run(city)
    print("MEAS edit", resumed, [(round((t - city.start).total_seconds() / 60, 1), c, d) for t, c, d in city.asked[before:]], city.mails)
    assert [who for _, who, _, _ in city.mails] == ["a"] and city.mails[0][0] <= resumed + 17.1
    assert load_state()["a"].check_count > count and max(city.per_runner) <= allowance.CAP


# ── the plan and the record ───────────────────────────────────────────────
def test_the_plan_states_what_the_segment_sends(city):
    watch(city)
    stated = []
    city.todo = [(t, lambda: stated.append(json.loads(next(iter(sorted(city.tmp.glob("allow*")))).read_text())["needed"]))
                 for t in (1, 14, 33, 48)]
    run(city)
    assert stated == [16] * 4 and city.per_runner == [16]


def test_the_page_promises_what_is_kept(city):
    one = watch(city, save=False)
    other = watch(city, "b", dates=(NEXT,), save=False)
    assert reads.expected_minutes(one, [], city.start) is None
    assert reads.expected_minutes(one, [replace(one, id="c")], city.start) is None
    assert reads.expected_minutes(one, [other], city.start) == 17                   # as measured above
    single = watch(city, "d", names=(), event="ET00800000", save=False)
    assert reads.expected_minutes(one, [single], city.start) == 8


def test_nothing_is_aimed_without_a_dolby_event_a_ledger_or_an_exact_watch(city):
    group = lambda **kw: group_for_fetch([watch(city, save=False, **kw)])[0]        # noqa: E731
    assert reads.aimed(group(), None, city.start) is None
    assert reads.aimed(group(names=NAMES[:1]), {}, city.start) is None
    assert reads.aimed(group(target=replace(ALLU, fmt="Dolby Atmos")), {}, city.start) is None
    assert reads.aimed(group(), {}, city.start).key.request_count == 7


def test_what_was_read_is_relied_on_for_an_hour_at_most(city):
    [group] = group_for_fetch([watch(city, save=False)])
    old = {reads.film_key(group): {"read": dict.fromkeys(dict(NAMES) | {MAIN: ""}, city.start.isoformat())}}
    assert reads.aimed(group, old, city.start + timedelta(minutes=59)).key.request_count == 1
    assert reads.aimed(group, old, city.start + timedelta(minutes=60)).key.request_count == 7


@pytest.mark.parametrize("damage", [[], {"x": 1}])
def test_a_damaged_record_holds_every_request(city, monkeypatch, damage):
    path = city.tmp / "damaged.json"
    monkeypatch.setenv(allowance.LEDGER_ENV, str(path))
    path.write_text(json.dumps({"started": city.start.isoformat(), "spent": {}, "needed": None, "events": damage}))
    assert "could not be read" in allowance.spend(allowance.MONITOR, city.start)
