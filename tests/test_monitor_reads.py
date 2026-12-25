"""What the running monitors take of a runner's requests (``monitor.reads``):
how many a segment needs, and which events an exact Dolby Cinema watch reads.
No request leaves the test."""

from __future__ import annotations

import itertools
import json
import random
from dataclasses import replace
from datetime import timedelta

import pytest

from monitor import allowance, checker, reads
from monitor.models import Availability, MovieRef, Showtime, Snapshot, TheatreTarget, Venue
from monitor.sharing import group_for_fetch
from monitor.state import MonitorState, TargetState
from tests.test_runner_allowance import gaps, ledger, segment  # noqa: F401 - fixture

DOLBY = TheatreTarget("ALUC", "Allu Cinemas", "Kokapet", "Dolby Cinema")
FAMILY = (("ET00500001", "3D"), ("ET00500002", "Dolby Cinema 2D"), ("ET00500003", "4DX"),
          ("ET00500004", "HDR By Barco"), ("ET00500005", "Infinity Vision 3D"), ("ET00500006", "EPIQ"),
          ("ET00500007", "Ms - Inf Vsn 4DX 3D"))
END = timedelta(minutes=50)


def seen(monitor, last, availability=Availability.SHOW_NOT_AVAILABLE, success=True):
    ms = MonitorState()
    ms.last_check_at, ms.last_success_at = last, last if success else None
    ms.targets = {t.key: TargetState(availability=availability) for t in monitor.targets}
    return ms


@pytest.fixture
def watch(make_monitor, at):
    def make(mid="m1", *, interval=5, target=DOLBY, variants=(), until=None, dates=("20260926",)):
        m = make_monitor(interval=interval, until=until or at + timedelta(days=1), targets=[target])
        return replace(m, id=mid, date_codes=list(dates), movie=replace(m.movie, variants=tuple(variants)))
    return make


def need(monitors, state, at):
    return reads.segment_need(monitors, state, at, at + END)


# ── how many ──────────────────────────────────────────────────────────────
def test_one_watch_needs_one_read_per_interval(watch, at):
    assert [need([watch(interval=i)], {}, at) for i in (2, 5, 10)] == [25, 10, 5]


def test_watches_on_the_same_listing_are_counted_once_when_due_together(watch, at):
    three = [watch(x, interval=5) for x in "abc"]
    assert need(three, {}, at) == 10                            # was 30
    apart = {m.id: seen(m, at - timedelta(minutes=i)) for i, m in enumerate(three)}
    assert need(three, apart, at) == 9 + 10 + 10                # due at different moments: no sharing assumed
    assert need([watch("a"), watch("b", interval=10)], {}, at) == 10


def test_a_watch_that_ends_or_was_just_checked_needs_less(watch, at):
    assert need([watch(until=at + timedelta(minutes=12))], {}, at) == 3
    m = watch(interval=10)
    assert need([m], {m.id: seen(m, at - timedelta(minutes=1))}, at) == 5       # 9, 19, 29, 39, 49
    assert need([m], {m.id: seen(m, at - timedelta(hours=9))}, at) == 5         # overdue: one now, then on
    assert need([watch(until=at - timedelta(minutes=1))], {}, at) == 0


def test_the_need_is_what_the_worker_then_sends(make_monitor, monkeypatch, at, ledger):  # noqa: F811
    """Stated on every tick of a real segment: spent + still needed never
    falls short of what is sent, and ends equal to it."""
    stated = []
    bms, asked = segment(make_monitor, monkeypatch, at, interval=5,
                         beside=lambda c, _b: stated.append(json.loads(ledger.read_text())["needed"]))
    assert len(asked) == 10 and set(stated) == {10}


def test_requests_kept_for_a_stopped_watch_are_released(watch, at, ledger):  # noqa: F811
    m = watch(interval=5)
    allowance.reserve(lambda end: reads.segment_need([m], {}, at, end), at)
    assert allowance.room_for_sync(at) == allowance.CAP - 10
    for _ in range(4):
        assert allowance.spend(allowance.MONITOR, at) == ""
    allowance.reserve(lambda end: 0, at + timedelta(minutes=20))
    assert allowance.room_for_sync(at) == allowance.CAP - 4


def test_other_requests_never_eat_what_is_kept_for_monitors(at, ledger):  # noqa: F811
    allowance.reserve(10, at)
    allowance.spend(allowance.OTHER, at)
    sent = sum(allowance.spend(allowance.SYNC, at) == "" for _ in range(20))
    assert sent == allowance.CAP - 10 - 1


# ── which events ──────────────────────────────────────────────────────────
def one(monitors):
    [group] = group_for_fetch(monitors)
    return group


def test_an_exact_dolby_watch_leaves_out_other_screens_events_only(watch, at):
    m = watch(variants=FAMILY)
    state = {m.id: seen(m, at - timedelta(minutes=5))}
    group = reads.narrowed(one([m]), state, at)
    assert group.narrowed and group.movie.variant_codes == ("ET00500001", "ET00500002", "ET00500005")
    assert group.key.request_count == 4 and group.movie.event_code == m.movie.event_code


@pytest.mark.parametrize("change", ["never checked", "failed", "on sale", "unknown", "new hour",
                                    "atmos", "any", "4dx", "a second watch"])
def test_everything_else_reads_the_whole_family(watch, at, change):
    fmt = {"atmos": "Dolby Atmos", "any": "Any format", "4dx": "4DX"}.get(change, "Dolby Cinema")
    m = watch(variants=FAMILY, target=replace(DOLBY, fmt=fmt))
    state = {m.id: seen(m, at - timedelta(minutes=30 if change == "new hour" else 5),
                        {"on sale": Availability.AVAILABLE, "unknown": Availability.UNKNOWN}.get(
                            change, Availability.SHOW_NOT_AVAILABLE), success=change != "failed")}
    monitors = [m]
    if change == "never checked":
        state = {}
    if change == "a second watch":
        other = watch("m2", variants=FAMILY, target=replace(DOLBY, fmt="IMAX"))
        state[other.id] = seen(other, at - timedelta(minutes=5))
        monitors.append(other)
    group = one(monitors)
    assert reads.narrowed(group, state, at) is group


def test_the_whole_family_is_read_at_least_once_every_clock_hour(watch, at):
    m, last, moments = watch(variants=FAMILY), at, []
    for k in range(1, 100):
        now = at + timedelta(minutes=5 * k)
        if not reads.narrowed(one([m]), {m.id: seen(m, last)}, now).narrowed:
            moments.append(now)
        last = now
    assert all(b - a == timedelta(hours=1) for a, b in itertools.pairwise(moments)) and len(moments) >= 8


def test_the_reservation_counts_narrowed_checks_as_they_are_made(watch, at):
    m = watch(variants=FAMILY)
    state, sent, now = {m.id: seen(m, at)}, 0, at
    stated = reads.segment_need([m], state, at, at + END)
    while (now := now + timedelta(minutes=5)) < at + END:
        sent += reads.narrowed(one([m]), state, now).key.request_count
        state = {m.id: seen(m, now)}
    assert stated == sent


SCREENS = {"4DX": ["4DX", "4DX 3D"], "EPIQ": ["EPIQ"], "HDR By Barco": ["HDR By Barco", "PCX HDR By Barco"],
           "Ms - Inf Vsn 4DX 3D": ["4DX 3D"], "Dolby Cinema 2D": ["Dolby Cinema"], "3D": ["3D", "Dolby Cinema 3D"],
           "Infinity Vision 3D": ["Infinity Vision 3D", "Dolby Cinema"]}


def test_leaving_those_events_out_never_changes_a_dolby_answer(watch):
    """Random listings in which each exclusive event sells only its own
    screen, as every recorded one does: the same verdict and the same shows,
    with and without them. (A theatre only they list is the one difference,
    and ``_keep_theatre_seen`` keeps the earlier answer for it.)"""
    rng = random.Random(7)
    status = [Availability.AVAILABLE, Availability.SOLD_OUT, Availability.NOT_BOOKABLE]
    m = watch(variants=FAMILY)
    film: MovieRef = m.movie
    answers = set()
    for _ in range(400):
        full, small = [], []
        for code, label in (("", "2D"), *FAMILY):
            for n in range(rng.randrange(3)):
                fmt = rng.choice(SCREENS.get(label, ["2D", "Dolby Atmos", "Dolby Cinema"]))
                venue = rng.choice(["ALUC", "AMBH"])
                show = Showtime(venue, venue, f"{code}{n}", rng.choice(["20260926", "20260927"]), "07:00 PM", "1900",
                                fmt, rng.choice(status), event_format=label)
                full.append(show)
                if not reads._exclusive(label):
                    small.append(show)

        def verdict(shows):
            venues = [Venue(c, c, "") for c in sorted({s.venue_code for s in shows})]
            return checker.evaluate_target(m, DOLBY, Snapshot(film, venues, shows))

        a, b = verdict(full), verdict(small)
        answers.add(a.availability)
        if b.availability is Availability.THEATRE_NOT_AVAILABLE:
            assert a.availability in (Availability.THEATRE_NOT_AVAILABLE, Availability.SHOW_NOT_AVAILABLE)
        else:
            assert (a.availability, a.showtimes) == (b.availability, b.showtimes)
    assert len(answers) >= 4


def test_a_theatre_seen_under_another_screen_is_not_said_to_be_unlisted(watch, at):
    m = watch(variants=FAMILY)
    outcome = checker.outcome_for(m, checker.Listing(snapshot=Snapshot(m.movie, [], [])), at=at)
    assert outcome.results[0].availability is Availability.THEATRE_NOT_AVAILABLE
    checker._keep_theatre_seen(outcome, seen(m, at))
    assert outcome.results[0].availability is Availability.SHOW_NOT_AVAILABLE
    again = checker.outcome_for(m, checker.Listing(snapshot=Snapshot(m.movie, [], [])), at=at)
    checker._keep_theatre_seen(again, seen(m, at, Availability.THEATRE_NOT_AVAILABLE))
    assert again.results[0].availability is Availability.THEATRE_NOT_AVAILABLE


# ── never short, never wasted ─────────────────────────────────────────────
def test_two_watches_due_at_different_minutes_are_never_undercounted(watch, at):
    """Each makes its own whole read of the hour (``narrowed`` decides per
    read), so the need says so too."""
    from monitor.sharing import select_for_fetch

    for start, apart, interval in itertools.product(range(0, 60, 5), (1, 3, 4), (5, 10)):
        now = at.replace(minute=0) + timedelta(minutes=start)
        both = [watch(x, interval=interval, variants=FAMILY) for x in "ab"]
        state = {"a": seen(both[0], now - timedelta(minutes=interval)),
                 "b": seen(both[1], now - timedelta(minutes=apart))}
        stated, sent, moment = need(both, state, now), 0, now
        while moment < now + END:
            due = [m.id for m in both if state[m.id].last_check_at + timedelta(minutes=interval) <= moment]
            for group in select_for_fetch(both, due):
                group = reads.narrowed(group, state, moment)
                sent += group.key.request_count
                state.update({m.id: seen(m, moment) for m in group.monitors})
            moment += timedelta(seconds=30)
        assert stated >= sent, (start, apart, interval)


def test_a_need_that_cannot_be_counted_keeps_everything_for_the_monitors(at, ledger):  # noqa: F811
    def broken(_end):
        raise RuntimeError("synthetic")

    allowance.reserve(broken, at)
    assert allowance.room_for_sync(at, sleeper=lambda _s: None) == 0
    assert allowance.spend(allowance.MONITOR, at) == ""


@pytest.mark.parametrize("spent, asked", [(13, 5), (14, 4), (16, 2), (18, 0)])
def test_a_read_that_does_not_fit_is_cut_to_the_dolby_event_or_not_begun(watch, monkeypatch, at, ledger, spent, asked):  # noqa: F811
    """Begun with too little left, its last requests were refused and what
    the first ones had answered — tickets included — was thrown away."""
    from monitor.state import load_state, upsert_monitor

    monitor = watch(variants=FAMILY[:4])                        # five requests, the Dolby event at the least
    upsert_monitor(monitor, mirror=False)
    for _ in range(spent):
        allowance.spend(allowance.OTHER, at)
    calls = []

    def fetch(movie, dates=None, **_):
        calls.extend([movie.event_code, *movie.variant_codes])
        return checker.Listing(None, "synthetic failure")

    monkeypatch.setattr(checker, "fetch_listing", fetch)
    report = checker.run_once(at=at, mirror=False)
    assert len(calls) == asked
    if not asked:
        assert report.failed == [] and any("still due" in s for s in report.skipped)
        assert load_state().get(monitor.id) is None or load_state()[monitor.id].last_check_at is None


def test_a_fault_in_the_narrowing_reads_every_event(watch, at, monkeypatch):
    group = group_for_fetch([watch(variants=FAMILY)])[0]
    monkeypatch.setattr(reads, "narrowed", lambda *_: 1 / 0)
    assert checker._narrowed(group, {}, at) is group


@pytest.mark.parametrize("before", [Availability.SOLD_OUT, Availability.NOT_BOOKABLE, Availability.SHOW_NOT_AVAILABLE])
def test_a_listed_theatre_is_never_unlisted_by_a_read_that_left_events_out(watch, at, before):
    monitor = watch(variants=FAMILY)
    outcome = checker.CheckOutcome(monitor.id, at, ok=True, results=[
        checker.TargetResult(DOLBY.key, DOLBY.venue_name, DOLBY.fmt, Availability.THEATRE_NOT_AVAILABLE)])
    checker._keep_theatre_seen(outcome, seen(monitor, at, before))
    assert outcome.results[0].availability is Availability.SHOW_NOT_AVAILABLE


def test_an_unreadable_ledger_begins_no_read(at, ledger):  # noqa: F811
    ledger.write_text("not json")
    assert allowance.left(at) == 0


@pytest.mark.parametrize("order", ["ab", "ba"])
def test_two_watches_that_do_not_fit_together_take_turns(watch, monkeypatch, at, ledger, order):  # noqa: F811
    """4 and 15 requests, 18 a runner: read in stored order, the second was
    left out on every runner, for ever."""
    from monitor.state import upsert_monitor

    both = {"a": watch("aaa", variants=FAMILY[:1], dates=("20260926", "20260927")),
            "b": watch("bbb", variants=FAMILY[:4], dates=("20260926", "20260927", "20260928"))}
    both["b"] = replace(both["b"], movie=replace(both["b"].movie, event_code="ET00999999"))
    for name in order:
        upsert_monitor(both[name], mirror=False)
    read, clock = [], [at]

    def fetch(movie, dates=None, **_):
        for _n in range((1 + len(movie.variants)) * len(dates)):
            assert allowance.spend(allowance.MONITOR, clock[0]) == ""
        read.append(movie.event_code)
        return checker.Listing(None, "synthetic failure")

    monkeypatch.setattr(checker, "fetch_listing", fetch)
    for runner in range(6):
        ledger.unlink(missing_ok=True)
        for tick in range(0, 50, 2):
            clock[0] = at + timedelta(minutes=55 * runner + tick)
            checker.run_once(at=clock[0], mirror=False)
    assert read.count("ET00999999") >= 3 and len(read) - read.count("ET00999999") >= 3


def test_a_watch_no_runner_can_read_whole_reads_what_it_can(watch, at):
    """Seven events on three dates: 21 requests, never possible in one run."""
    monitor = watch(variants=FAMILY[:6], dates=("20260926", "20260927", "20260928"))
    group = group_for_fetch([monitor])[0]
    assert group.key.request_count == 21
    small = reads.narrowed(group, {}, at)                       # also when never checked before
    assert small.narrowed and small.key.request_count <= allowance.CAP and reads.too_large(monitor) == 0
    assert need([monitor], {}, at) == 10 * small.key.request_count
    other = watch(target=replace(DOLBY, fmt="Laser 4K"), variants=FAMILY[:6], dates=monitor.date_codes)
    assert reads.narrowed(group_for_fetch([other])[0], {}, at).key.request_count == 21
    assert reads.too_large(other) == 21 and need([other], {}, at) == 0


def test_a_watch_that_can_never_be_read_takes_nothing_from_the_others(watch, monkeypatch, at, ledger):  # noqa: F811
    from monitor.state import upsert_monitor

    upsert_monitor(watch(target=replace(DOLBY, fmt="Laser 4K"), variants=FAMILY[:6],
                         dates=("20260926", "20260927", "20260928")), mirror=False)
    asked = []
    monkeypatch.setattr(checker, "fetch_listing", lambda *a, **k: asked.append(a))
    report = checker.run_once(at=at, mirror=False)
    assert asked == [] and allowance.left(at) == allowance.CAP and any("needs 21 requests" in s for s in report.skipped)
