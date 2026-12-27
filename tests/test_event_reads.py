"""Watches of a film sold as seven events, every five minutes.

``City`` is a fake BookMyShow that answers each event separately, under the
real worker loop, checker, gate and adapter; every segment is a new runner,
started 35 seconds after the last one ended.
Intervals and request counts are read off the requests it received. No
request leaves the test.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import replace
from datetime import timedelta

import pytest

from monitor import allowance, catalogue, checker, discovery, ratelimit, reads, worker
from monitor.models import ANY_FORMAT, Availability, Monitor, MovieRef, Snapshot, TheatreTarget
from monitor.sharing import group_for_fetch
from monitor.state import load_history, load_state, upsert_monitor, worker_store
from platforms.base import PlatformRateLimited
from platforms.bookmyshow import BookMyShowProvider
from platforms.request_gate import request_gate
from tests.conftest import FakeResponse, build_payload
from tests.test_bookmyshow_rate_limit_gate import Clock

MAIN, THREE_D, DOLBY, IV3, IV2, HDR, FOURDX = (f"ET0070000{i}" for i in range(7))
NAMES = ((THREE_D, "3D"), (DOLBY, "Dolby Cinema 3D"), (IV3, "Infinity Vision 3D"), (IV2, "Ms Infvsn 2D"),
         (HDR, "HDR By Barco"), (FOURDX, "Ms - Inf Vsn 4DX 3D"))
DAY, NEXT = "20260926", "20260927"
ALLU = TheatreTarget("ALUC", "Allu Cinemas", "Kokapet", "Dolby Cinema")
AMB = TheatreTarget("AMBH", "AMB Cinemas", "Gachibowli", "HDR By Barco")
HANDOVER = 35


def show(time="0930", *, date=DAY, status="3", fmt="DOLBY CINEMA", venue="ALUC", session=None):
    return {"venue_code": venue, "venue_name": {"ALUC": "Allu Cinemas", "AMBH": "AMB Cinemas"}.get(venue, venue), "area": "Kokapet",
            "time": f"{time[:2]}:{time[2:]} AM", "time_code": time, "date": date, "fmt": fmt, "status": status,
            "session_id": session or f"{venue}{date}{time}{fmt[:3]}"}


class City:
    """What BookMyShow sells, per event; every request it was sent."""

    def __init__(self, clock):
        self.clock, self.asked, self.listed, self.runner = clock, [], 0, 0
        self.sent, self.over = [], []
        self.shows = {MAIN: [show("1000", fmt="ATMOS")], **{code: [] for code, _ in NAMES}}
        self.answers: dict = {}                       # event -> what to answer instead
        self.family = NAMES
        self.dates: dict = {}                         # event -> its dates on sale, when not both

    def count(self):
        """One more request of any kind; ``run`` fails when a limit was passed."""
        self.runner += 1
        self.sent.append(self.clock())
        self.over += [f"over {limit} in {window}" for window, limit in allowance.LIMITS
                      if sum(t > self.clock() - window for t in self.sent) > limit]

    def get(self, url, headers=None, params=None, timeout=None):
        code, date = params["eventCode"], params["dateCode"]
        self.asked.append((self.clock(), code, date))
        self.count()
        if code in self.answers:
            return self.answers[code]
        if code not in self.shows:
            return FakeResponse(404)
        return FakeResponse(200, build_payload([s for s in self.shows[code] if s["date"] == date],
                                               bookable_dates=self.dates.get(code, (DAY, NEXT)), closed_dates=()))

    def minutes(self, start, code=DOLBY, date=DAY):
        return [round((t - start).total_seconds() / 60, 2) for t, c, d in self.asked if (c, d) == (code, date)]


@pytest.fixture
def city(monkeypatch, at, tmp_path):
    clock = Clock(at)
    bms = City(clock)

    class Provider(BookMyShowProvider):
        def list_movies(self, slug="hyderabad"):
            request_gate().before_request("bookmyshow")          # counted like any request
            request_gate().finished("bookmyshow")
            bms.listed += 1
            bms.count()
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
    assert city.over == []


def gaps(minutes):
    return [round(b - a, 2) for a, b in zip(minutes, minutes[1:])]


def test_a_killed_runner_leaves_nothing_to_guess(city):
    """Cancelled three minutes after its first, largest reads, and restarted
    at once: the checks go on, and the limits hold across both."""
    for name, event in (("a", MAIN), ("b", "ET00710000"), ("c", "ET00720000")):
        watch(city, name, event=event, names=tuple((c.replace("ET00700", event[:7]), label) for c, label in NAMES))

    def kill():
        raise KeyboardInterrupt
    city.todo = [(3, kill)]
    with pytest.raises(KeyboardInterrupt):
        run(city)
    run(city, 1)
    assert max(sum(t <= u < t + timedelta(minutes=10) for u in city.sent) for t in city.sent) <= 18
    state = load_state()
    assert all(state[n].check_count >= 10 for n in "abc")


def answer(name="a"):
    return next((t.availability for t in load_state()[name].targets.values()), Availability.UNKNOWN)


# ── cadence and requests ──────────────────────────────────────────────────
@pytest.mark.parametrize("target, own", [(ALLU, DOLBY), (AMB, HDR), (replace(ALLU, fmt="4DX"), FOURDX)])
def test_the_seven_event_watch_is_checked_every_five_minutes_across_handovers(city, target, own):
    """Three segments, over two and a half hours, for any screen."""
    watch(city, target=target)
    run(city, 3)
    asked = city.minutes(city.start, own)
    assert len(asked) >= 30 and asked[-1] > 140
    assert min(gaps(asked)) >= 4.9 and max(gaps(asked)) <= 5.7           # 5 min; a handover adds under 40 s
    for code in (MAIN, *(c for c, _ in NAMES if c != own)):
        assert max(gaps(city.minutes(city.start, code))) <= 15.7         # every other event: the blind spot


@pytest.mark.parametrize("interval, checks", [(2, 25), (10, 5)])
def test_two_and_ten_minute_watches_of_the_same_film(city, interval, checks):
    watch(city, interval=interval)
    run(city)
    asked = city.minutes(city.start)
    assert len(asked) >= checks - 1 and set(gaps(asked)) == {float(interval)}


def test_a_new_runner_knows_what_the_last_one_read_and_sent(city):
    """A new runner is not a new allowance, and starts where the last one was
    lost, unless that is too long ago."""
    watch(city)
    run(city, 1, minutes=17)                                    # the runner ends here
    before = len(city.asked)
    run(city, 1, minutes=2)
    assert len(city.asked) - before <= 1
    city.clock.advance(minutes=70)
    before = len(city.asked)
    run(city, 1, minutes=2)
    assert {c for _, c, _ in city.asked[before:]} == {MAIN, *(c for c, _ in NAMES)}


# ── releases ──────────────────────────────────────────────────────────────
@pytest.mark.parametrize("minute", [0.6, 5.5, 47.0, 50.2, 61.0])
def test_a_release_is_mailed_at_the_next_check_and_only_once(city, minute):
    watch(city)
    city.todo = [(minute, lambda: city.shows[DOLBY].extend([show("0930"), show("1150")]))]
    run(city, 3)
    [(when, _, kind, times)] = city.mails
    assert minute <= when <= minute + 5.7 and kind == "TICKETS_LIVE" and len(times) == 2
    assert max(gaps(city.minutes(city.start))) <= 5.7                                      # also after it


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
    small = reads.choose(group, record, city.start)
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
    assert len(city.mails) == 1 and city.mails[0][0] <= 21 + 20


def test_a_second_dolby_event_is_read_at_once_without_reading_the_rest_again(city):
    new = ("ET00700009", "Dolby Cinema 2D")
    watch(city)

    def created():
        city.family, city.shows[new[0]] = (*NAMES, new), [show("1150")]
    city.todo = [(16, created)]
    run(city, 2)
    assert len(city.mails) == 1 and city.mails[0][0] <= 16 + 20


def test_shows_moved_to_another_event_are_found_and_not_mailed_again(city):
    watch(city)
    city.shows[DOLBY] = [show()]

    def moved():
        city.shows[THREE_D], city.shows[DOLBY] = city.shows[DOLBY], []
    city.todo = [(12, moved)]
    run(city, 2)
    assert len(city.mails) == 1 and answer() is Availability.AVAILABLE
    assert min(m for m in city.minutes(city.start, THREE_D) if m > 12) <= 21
    assert max(gaps([m for m in city.minutes(city.start, THREE_D) if m > 20])) <= 5.7    # followed from then on


def test_an_event_replaced_by_a_new_one_is_followed(city):
    watch(city)
    city.shows[DOLBY] = [show()]

    def replaced():
        city.family = tuple(("ET00700010", n) if c == DOLBY else (c, n) for c, n in NAMES)
        city.shows["ET00700010"] = city.shows.pop(DOLBY)                # HTTP 404 from now on
    city.todo = [(12, replaced)]
    run(city, 3)
    assert answer() is Availability.AVAILABLE
    # Between the two events nothing was on sale anywhere: the return is news.
    assert len(city.mails) == 2


def test_one_404_from_the_dolby_event_costs_one_check(city):
    """It read every event at every later check, and the run was used up."""
    watch(city)
    city.todo = [(12, lambda: city.answers.update({DOLBY: FakeResponse(404)})), (17, city.answers.clear),
                 (22, lambda: city.shows[DOLBY].append(show()))]
    run(city, 2)
    assert set(gaps(city.minutes(city.start))[:9]) == {5.0}
    assert [m[0] for m in city.mails] == [25.0]


@pytest.mark.parametrize("answer_", [FakeResponse(404), FakeResponse(503), FakeResponse(408),
                                     FakeResponse(200, build_payload([]))])
def test_tickets_already_mailed_are_not_forgotten_by_a_check_that_saw_less(city, answer_):
    watch(city)
    city.shows[DOLBY] = [show()]
    known = []
    city.todo = [(12, lambda: city.answers.update({DOLBY: answer_})), (17, city.answers.clear)]
    city.todo += [(t, lambda: known.append(answer())) for t in (14, 16, 19, 21, 40)]
    run(city, 3)
    assert set(known) == {Availability.AVAILABLE} and len(city.mails) == 1


@pytest.mark.parametrize("minute", [1, 23, 48, 63])
@pytest.mark.parametrize("target, fmt", [(ALLU, "DOLBY CINEMA"), (AMB, "HDR BY BARCO")])
def test_a_show_under_an_unexpected_event_is_found_soon_then_followed(city, minute, target, fmt):
    """The blind spot: 50 minutes when an event that held nothing was read once a runner."""
    watch(city, target=target)
    city.todo = [(minute, lambda: city.shows[FOURDX].append(show(fmt=fmt, venue=target.venue_code)))]
    run(city, 2)
    assert len(city.mails) == 1 and city.mails[0][0] <= minute + 15.7
    assert max(gaps([m for m in city.minutes(city.start, FOURDX) if m >= city.mails[0][0] - .1])) <= 5.7


def test_an_answer_that_cannot_be_placed_is_no_answer(city, monkeypatch):
    watch(city)
    city.shows[DOLBY] = [show()]
    city.todo = [(12, lambda: monkeypatch.setattr(reads, "learn", lambda *_a, **_k: 1 / 0))]
    run(city, minutes=30)                          # soon after, the whole film is read again: that can be placed
    assert load_state()["a"].consecutive_errors and answer() is Availability.AVAILABLE and len(city.mails) == 1


# ── answers that are not answers ──────────────────────────────────────────
@pytest.mark.parametrize("bad", ["503", "malformed", "not json shape", "408"])
def test_a_failed_check_is_unknown_and_never_unavailable(city, bad):
    watch(city)
    city.shows[DOLBY] = [show()]
    city.answers = {}
    reply = {"503": FakeResponse(503), "408": FakeResponse(408), "malformed": FakeResponse(200, {"data": {"x": 1}}),
             "not json shape": FakeResponse(200, [])}[bad]
    city.todo = [(12, lambda: city.answers.update({DOLBY: reply})), (18, city.answers.clear)]
    run(city, 2)
    assert len(city.mails) == 1 and answer() is Availability.AVAILABLE
    assert any(h.get("kind") == "ERROR" for h in load_history()) or load_state()["a"].success_count < load_state()["a"].check_count


def test_an_event_that_did_not_answer_is_asked_again_alone(city):
    watch(city)
    city.answers = {IV3: FakeResponse(408)}
    city.todo = [(7, city.answers.clear)]
    seen = []
    city.todo += [(1, lambda: seen.append((answer(), load_state()["a"].last_error))),
                  (12, lambda: seen.append((answer(), load_state()["a"].last_error)))]
    run(city)
    assert seen[0][0] is Availability.UNKNOWN and seen[0][1]            # not "not available"
    assert seen[1][0] is Availability.SHOW_NOT_AVAILABLE and seen[1][1] == ""
    assert city.minutes(city.start, IV3)[:2] == [0, 5] and city.minutes(city.start, MAIN)[:2] == [0, 10]


def test_an_event_only_looked_at_again_that_fails_is_no_failed_check(city):
    """It held nothing minutes ago, and the watched screen's event answered."""
    watch(city)
    city.todo = [(7, lambda: city.answers.update({IV3: FakeResponse(408)}))]
    run(city)
    ms = load_state()["a"]
    assert ms.success_count == ms.check_count and answer() is Availability.SHOW_NOT_AVAILABLE
    city.clock.advance(minutes=25)                              # an hour without an answer: unknown again
    run(city, 1, minutes=6)
    assert load_state()["a"].consecutive_errors and answer() is Availability.SHOW_NOT_AVAILABLE


def test_a_refusal_stops_everything_and_nothing_is_forgotten(city):
    watch(city)
    city.shows[DOLBY] = [show()]
    city.todo = [(12, lambda: city.answers.update({DOLBY: FakeResponse(403)})), (17, city.answers.clear)]
    run(city, 2)
    asked = [round((t - city.start).total_seconds() / 60) for t, *_ in city.asked]
    assert max(asked) == 15 and len(city.mails) == 1 and answer() is Availability.AVAILABLE


def test_a_rate_limit_stops_everything_until_its_end(city):
    watch(city)
    refusal = FakeResponse(429)
    refusal.headers = {"Retry-After": "1500"}
    city.todo = [(12, lambda: city.answers.update({DOLBY: refusal})), (16, city.answers.clear)]
    run(city, 2)
    asked = [round((t - city.start).total_seconds() / 60, 1) for t, _, _ in city.asked]
    assert not [t for t in asked if 15.1 < t < 40] and city.mails == []
    assert answer() is Availability.SHOW_NOT_AVAILABLE


def test_with_little_room_the_watched_event_is_read_and_the_rest_is_called_unread(city, monkeypatch):
    watch(city)
    monkeypatch.setenv(allowance.LEDGER_ENV, str(city.tmp / "short.json"))
    ratelimit.reset_memory()
    ratelimit.install(clock=city.clock).virtual_sleep = True
    for _ in range(13):
        allowance.spend(allowance.OTHER, city.start)
    checker.run_once(at=city.start, mirror=False)
    assert [c for _, c, _ in city.asked] == [MAIN, DOLBY]       # one listed the city; two are kept for in 5 minutes
    ms = load_state()["a"]
    assert ms.last_success_at is None and "still to be read" in ms.last_error and answer() is Availability.UNKNOWN
    # Tickets are reported however little was read.
    city.shows[DOLBY] = [show()]
    monkeypatch.setenv(allowance.LEDGER_ENV, str(city.tmp / "shorter.json"))
    for _ in range(17):
        allowance.spend(allowance.OTHER, city.start)
    checker.run_once(at=city.start + timedelta(minutes=5), mirror=False, notifier=lambda _m, c: city.mails.append(c))
    assert city.asked[-1][1] == DOLBY and len(city.mails) == 1 and answer() is Availability.AVAILABLE


def test_events_still_to_be_read_are_not_mailed_as_an_outage(city, monkeypatch):
    """Two failed checks in a row of the ALLU watch are; these are not failed."""
    from monitor import failure_alerts

    mails = []
    monkeypatch.setattr(failure_alerts, "watched", lambda _m: True)
    monkeypatch.setattr(failure_alerts, "_send", lambda *a: mails.append(a))
    monkeypatch.setattr(allowance, "extra", lambda *_a, **_k: 0)                   # no room for them, ever
    watch(city)
    run(city, 1, minutes=17)
    assert load_state()["a"].consecutive_errors >= 3 and mails == []
    city.answers = {DOLBY: FakeResponse(408)}
    run(city, 1, minutes=12)
    assert len(mails) == 1


# ── several monitors ──────────────────────────────────────────────────────
def test_monitors_sharing_the_listing_cost_what_one_costs(city):
    watch(city, "a")
    run(city, 1)
    one, city.start = city.per_runner[0], city.clock()
    city.asked.clear()
    for name in "abcde":
        watch(city, name)
    city.todo = [(22, lambda: city.shows[DOLBY].append(show()))]
    city.clock.advance(minutes=70)
    city.start = city.clock()
    run(city, 1)
    assert city.per_runner[1] <= one + 2 and max(gaps(city.minutes(city.start))) <= 5.7
    assert Counter(who for _, who, _, _ in city.mails) == dict.fromkeys("abcde", 1)


def checks(city):
    seen = {}
    real = checker._check_one

    def spy(monitor, *args, **kw):
        seen.setdefault(monitor.id, []).append((city.clock() - city.start).total_seconds() / 60)
        return real(monitor, *args, **kw)
    city.monkeypatch.setattr(checker, "_check_one", spy)
    return seen


def test_a_second_monitor_started_later_keeps_its_own_five_minutes(city):
    watch(city, "a")
    second = watch(city, "b", save=False)
    city.todo = [(7, lambda: upsert_monitor(second, mirror=False)), (62, lambda: city.shows[DOLBY].append(show()))]
    checked = checks(city)
    run(city, 3)
    assert checked["b"][0] <= 8.5
    assert max(gaps(checked["a"])) <= 5.7 and max(gaps(checked["b"])) <= 5.7
    assert sorted(who for _, who, _, _ in city.mails) == ["a", "b"]


def test_the_catalogue_sync_takes_only_what_the_monitors_leave(city):
    watch(city)
    taken = []

    def sync():
        now = city.clock()
        while not allowance.spend(allowance.SYNC, now, lambda at: allowance.take(worker_store(), "sync", now, at)):
            taken.append(round((city.clock() - city.start).total_seconds() / 60))
            city.count()
    city.todo = [(t, sync) for t in (1, 20, 40)]
    run(city)
    assert len(taken) >= 12 and set(gaps(city.minutes(city.start))) == {5.0}


def test_the_list_of_films_is_synced_however_many_monitors_there_are(city, monkeypatch):
    """Its one request is counted, and goes before what is kept for the monitors."""
    monkeypatch.setenv(allowance.LEDGER_ENV, str(city.tmp / "many.json"))
    ratelimit.reset_memory()
    gate = ratelimit.install(clock=city.clock)
    gate.virtual_sleep, gate.role = True, allowance.SYNC
    allowance.expect(lambda _seen: [(city.start + timedelta(minutes=m), 6) for m in range(0, 30, 5)], city.start)
    assert allowance.room_for_sync(city.start, sleeper=lambda _s: None) == 0
    [listed] = catalogue._list_city(checker.get_provider("bookmyshow"), "hyderabad")
    assert listed.event_code == MAIN and gate.role == allowance.SYNC and gate.sent == 1
    with pytest.raises(PlatformRateLimited):                    # a film's details still wait
        gate.before_request("bookmyshow")


def test_several_films_and_dates_keep_their_intervals(city):
    """Two seven-event films (or dates) and a single-event one, together."""
    watch(city, "a")
    watch(city, "b", target=AMB, dates=(NEXT,))
    city.shows["ET00800000"] = []
    watch(city, "c", names=(), event="ET00800000", interval=10)
    checked = checks(city)
    run(city, 3)
    assert max(gaps(checked["a"])) <= 5.7 and max(gaps(checked["b"])) <= 5.7 and max(gaps(checked["c"])) <= 10.7


def test_more_monitors_than_there_is_room_for_take_turns(city, let_in):
    """Ten films every five minutes need 60 requests in thirty minutes, and 36
    may be sent. Each waits its turn, the longest waiting first; none is
    dropped, and the page said so beforehand."""
    many = []
    for i in range(10):
        event = f"ET0080000{i}"
        city.shows[event] = []
        many.append(watch(city, f"m{i}", names=(), event=event))
    said = reads.expected_minutes(many[0], many[1:], city.start)
    checked = checks(city)
    run(city, 3)
    slowest = {k: max(gaps(v)) for k, v in checked.items()}
    counts = [len(v) for v in checked.values()]
    mean = 150 / (sum(counts) / 10)
    assert len(checked) == 10 and max(counts) - min(counts) <= 2
    assert said in (8, 9) and mean <= said + 1.5 and max(slowest.values()) <= 21


def test_an_any_format_watch_follows_every_event_that_lists_its_theatre(city):
    watch(city, target=replace(ALLU, fmt=ANY_FORMAT))
    city.shows[THREE_D] = [show("1300", fmt="LASER", status="0")]
    run(city)
    for code in (MAIN, THREE_D):                                # both list ALLU
        assert set(gaps(city.minutes(city.start, code))) == {5.0}
    assert max(gaps(city.minutes(city.start, FOURDX))) <= 15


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
    assert [who for _, who, _, _ in city.mails] == ["a"] and city.mails[0][0] <= resumed + 17.1
    assert load_state()["a"].check_count > count


# ── the plan and the record ───────────────────────────────────────────────
def test_with_many_films_the_city_is_listed_less_often_and_every_event_is_still_read(city):
    """Listed at every check, five films had never been read whole: their
    checks could report tickets, and never say that there were none."""
    films = [f"ET00{n}0000" for n in (71, 72, 73, 74, 75)]
    every = [reads.list_every([watch(city, f"m{i}", event=e, save=False, names=tuple(
        (c.replace("ET00700", e[:7]), label) for c, label in NAMES)) for i, e in enumerate(films[:n])], city.start)
        for n in (0, 1, 2, 3, 5)]
    assert [round(e.total_seconds() / 60, 1) for e in every] == [4.5, 4.5, 4.5, 15.0, 30.0]
    single = [watch(city, f"s{i}", event=e, names=(), save=False) for i, e in enumerate(films)]
    assert [round(reads.list_every(single[:n], city.start).total_seconds() / 60, 1) for n in (4, 5)] == [4.5, 15.0]
    for i, e in enumerate(films[:4]):
        city.shows[e] = []
        watch(city, f"s{i}", event=e, names=())
    names = tuple((c.replace("ET00700", films[4][:7]), n) for c, n in NAMES)
    city.shows.update({c: [] for c in (films[4], *dict(names))})
    watch(city, "big", event=films[4], names=names)
    run(city, 3)
    full = {k: v.success_count for k, v in load_state().items()}
    assert all(full[f"s{i}"] >= 29 for i in range(4)) and full["big"] >= 15, sorted(full.items())
    assert city.listed <= 13, city.listed                            # not at each of the 30 checks


def test_what_is_kept_for_a_stopped_watch_is_released(city, monkeypatch):
    monkeypatch.setenv(allowance.LEDGER_ENV, str(city.tmp / "kept.json"))
    ratelimit.reset_memory()
    ratelimit.install(clock=city.clock).virtual_sleep = True
    m = watch(city, names=())
    checker.run_once(at=city.start, mirror=False)
    busy = allowance.room_for_sync(city.start)                  # the rest of the family was read too
    m.stop(city.start)
    upsert_monitor(m, mirror=False)
    checker.run_once(at=city.start + timedelta(seconds=30), mirror=False)
    assert (busy, allowance.room_for_sync(city.start + timedelta(seconds=30))) == (6, 10)


def test_the_page_promises_what_is_kept(city):
    one = watch(city, save=False)
    other = watch(city, "b", dates=(NEXT,), save=False)
    assert reads.expected_minutes(one, [other], city.start) is None                  # as measured above
    assert reads.refresh_minutes(one, [], city.start) == 10
    assert reads.refresh_minutes(one, [other], city.start) == 30


def test_which_events_every_check_reads(city):
    group = lambda **kw: group_for_fetch([watch(city, save=False, **kw)])[0]        # noqa: E731
    assert reads.home(group(), {}) == [DOLBY] and reads.home(group(target=AMB), {}) == [HDR]
    assert reads.home(group(names=NAMES[:1]), {}) == [MAIN]                          # no such event yet
    assert reads.home(group(target=replace(ALLU, fmt=ANY_FORMAT)), {}) == [MAIN]
    assert reads.home(group(), {"gone": [DOLBY]}) == [MAIN]
    held = {"held": {IV2: [["ALUC", "Allu Cinemas", "DOLBY CINEMA"]], IV3: [["AMBH", "AMB Cinemas", "DOLBY CINEMA"]]}}
    assert reads.home(group(), held) == [DOLBY, IV2]                                 # the watched theatre's only
    assert reads.home(group(), {**held, "tight": True}) == [IV2]                     # where it is, when there is no room
    assert reads.home(group(), {"tight": True}) == [DOLBY]
    assert reads.choose(group(), None, city.start).key.request_count == 7            # nothing known: all of it


def test_what_was_read_is_relied_on_for_an_hour_at_most(city):
    [group] = group_for_fetch([watch(city, save=False)])
    old = {reads.film_key(group): {"read": dict.fromkeys(dict(NAMES) | {MAIN: ""}, city.start.isoformat())}}
    at = lambda m: city.start + timedelta(minutes=m)                                # noqa: E731
    assert reads.choose(group, old, at(9)).key.request_count == 1
    assert reads.choose(group, old, at(10)).key.request_count == 7
    none = lambda _kept: 0                                                          # noqa: E731
    small = reads.choose(group, old, at(59), extra=none)
    snapshot = Snapshot(movie=small.movie, venues=[], showtimes=[])
    assert reads.learn(small, snapshot, old, at(59))[0].failures == []
    unread = reads.learn(small, snapshot, old, at(60))[0].failures
    assert len(unread) == 6 and {f.message for f in unread} == {reads.UNREAD}


@pytest.mark.parametrize("damage", [[], {"x": 1}])
def test_a_damaged_record_holds_every_request(city, monkeypatch, damage):
    path = city.tmp / "damaged.json"
    monkeypatch.setenv(allowance.LEDGER_ENV, str(path))
    path.write_text(json.dumps({"sent": [], "ahead": None, "events": damage}))
    assert "could not be read" in allowance.spend(allowance.MONITOR, city.start)[1]
