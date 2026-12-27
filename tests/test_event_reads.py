"""Watches of a film sold as seven events, every five minutes.

``City`` is a fake BookMyShow that answers each event separately, under the
real worker loop, checker, gate and adapter; every segment is a new runner,
started 35 seconds after the last one ended.
Intervals and request counts are read off the requests it received. No
request leaves the test.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
from datetime import timedelta

import pytest

from monitor import checker, discovery, ratelimit, worker
from monitor.models import ANY_FORMAT, Availability, Monitor, MovieRef, TheatreTarget
from monitor.state import load_history, load_state, upsert_monitor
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
        self.sent = []
        self.shows = {MAIN: [show("1000", fmt="ATMOS")], **{code: [] for code, _ in NAMES}}
        self.answers: dict = {}                       # event -> what to answer instead
        self.family = NAMES
        self.dates: dict = {}                         # event -> its dates on sale, when not both

    def count(self):
        """One more request of any kind."""
        self.runner += 1
        self.sent.append(self.clock())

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
        city.runner = 0
        ratelimit.reset_memory()
        ratelimit.install(clock=city.clock).virtual_sleep = True
        worker.run_loop(max_minutes=minutes, poll_seconds=30, clock=city.clock, sleeper=sleep, notifier=notify,
                        use_git=False, chain=False)
        city.per_runner.append(city.runner)
        sleep(HANDOVER)


def gaps(minutes):
    return [round(b - a, 2) for a, b in zip(minutes, minutes[1:])]


def test_a_killed_runner_costs_no_check(city):
    """Cancelled three minutes after its first reads, and restarted at once."""
    for name, event in (("a", MAIN), ("b", "ET00710000"), ("c", "ET00720000")):
        names = tuple((c.replace("ET00700", event[:7]), label) for c, label in NAMES)
        for code in (event, *dict(names)):
            city.shows.setdefault(code, [])
        watch(city, name, event=event, names=names)

    def kill():
        raise KeyboardInterrupt
    city.todo = [(3, kill)]
    with pytest.raises(KeyboardInterrupt):
        run(city)
    run(city, 1)
    state = load_state()
    assert all(state[n].check_count >= 10 and not state[n].consecutive_errors for n in "abc")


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


def test_an_event_that_did_not_answer_leaves_the_answer_open_until_it_does(city):
    watch(city)
    city.answers = {IV3: FakeResponse(408)}
    city.todo = [(7, city.answers.clear)]
    seen = []
    city.todo += [(1, lambda: seen.append((answer(), load_state()["a"].last_error))),
                  (12, lambda: seen.append((answer(), load_state()["a"].last_error)))]
    run(city)
    assert seen[0][0] is Availability.UNKNOWN and seen[0][1]            # not "not available"
    assert seen[1][0] is Availability.SHOW_NOT_AVAILABLE and seen[1][1] == ""
    assert city.minutes(city.start, IV3)[:2] == [0, 5] and city.minutes(city.start, MAIN)[:2] == [0, 5]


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


def test_several_films_and_dates_keep_their_intervals(city):
    """Two seven-event films (or dates) and a single-event one, together."""
    watch(city, "a")
    watch(city, "b", target=AMB, dates=(NEXT,))
    city.shows["ET00800000"] = []
    watch(city, "c", names=(), event="ET00800000", interval=10)
    checked = checks(city)
    run(city, 3)
    assert max(gaps(checked["a"])) <= 5.7 and max(gaps(checked["b"])) <= 5.7 and max(gaps(checked["c"])) <= 10.7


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


# ── the original model ────────────────────────────────────────────────────
def test_every_check_reads_every_version_on_every_date(city):
    watch(city, dates=(DAY, NEXT))
    run(city)
    codes = [MAIN, *(c for c, _ in NAMES)]
    assert all(city.minutes(city.start, c, d) == [5.0 * n for n in range(10)] for c in codes for d in (DAY, NEXT))


def test_no_monitor_waits_for_another(city):
    """Ten films, five of them sold as seven versions, every five minutes:
    each check of each at its own time, as many requests as that takes."""
    for i in range(10):
        event = f"ET0080{i}000"
        names = tuple((f"ET0080{i}00{n + 1}", label) for n, (_, label) in enumerate(NAMES)) if i % 2 else ()
        city.shows.update({c: [] for c in (event, *(c for c, _ in names))})
        watch(city, f"m{i}", names=names, event=event)
    checked = checks(city)
    run(city, 2)
    assert len(checked) == 10 and all(max(gaps(v)) <= 5.7 for v in checked.values())
    assert all(s.success_count == s.check_count and not s.held for s in load_state().values())
