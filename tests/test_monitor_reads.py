"""What the running monitors need of the request allowance, and the reads that
do not fit it (``monitor.reads``). Which events are read, and how often, over
hours of the real worker loop: ``tests/test_event_reads.py``. No request
leaves the test."""

from __future__ import annotations

import itertools
from dataclasses import replace
from datetime import timedelta

import pytest

from monitor import allowance, checker, reads
from monitor.models import Availability, Snapshot, TheatreTarget
from monitor.sharing import group_for_fetch
from monitor.state import MonitorState, TargetState, load_state, upsert_monitor
from tests.test_runner_allowance import ledger  # noqa: F401 - fixture

DOLBY = TheatreTarget("ALUC", "Allu Cinemas", "Kokapet", "Dolby Cinema")
FAMILY = (("ET00500001", "3D"), ("ET00500002", "Dolby Cinema 2D"), ("ET00500003", "4DX"),
          ("ET00500004", "HDR By Barco"), ("ET00500005", "Infinity Vision 3D"), ("ET00500006", "EPIQ"),
          ("ET00500007", "Ms - Inf Vsn 4DX 3D"))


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


def need(monitors, state, at, **kw):
    return sum(n for _, n in reads.ahead(monitors, state, at, **kw))


# ── how many, and when ────────────────────────────────────────────────────
def test_one_watch_needs_one_read_per_interval(watch, at):
    assert [need([watch(interval=i)], {}, at) for i in (2, 5, 10)] == [20, 12, 5]          # in thirty minutes
    # The checks (15, 6, 3) and the city listings that tell of new events (5, 6, 2).
    assert [n for _, n in reads.ahead([watch(variants=FAMILY)], {}, at)] == [1] * 12       # its own screen's event
    found = {"m1": seen(watch(), at - timedelta(hours=1), Availability.AVAILABLE)}
    assert need([watch()], found, at) == 6                                                 # nothing to look for
    assert reads.ahead([watch()], {}, at)[2][0] == at + timedelta(minutes=5)


def test_watches_on_the_same_listing_are_counted_once_when_due_together(watch, at):
    three = [watch(x) for x in "abc"]
    assert need(three, {}, at) == 6 + 6                         # and one city listing for all of them
    apart = {m.id: seen(m, at - timedelta(minutes=i)) for i, m in enumerate(three)}
    assert need(three, apart, at) == 5 + 6 + 6 + 6              # due at different moments: no sharing assumed
    assert need([watch("a"), watch("b", interval=10)], {}, at) == 6 + 6


def test_a_watch_that_ends_or_was_just_checked_needs_less(watch, at):
    assert need([watch(until=at + timedelta(minutes=12))], {}, at) == 3 + 3
    m = watch(interval=10)
    assert need([m], {m.id: seen(m, at - timedelta(minutes=1))}, at) == 3 + 2   # 9, 19, 29; listed at 9, 29
    assert need([m], {m.id: seen(m, at - timedelta(hours=9))}, at) == 3 + 2     # overdue: one now, then on
    assert need([m], {}, at, begun=[m.id]) == 2 + 1                             # the one now is being made
    assert need([watch(until=at - timedelta(minutes=1))], {}, at) == 0


def test_a_need_that_cannot_be_counted_keeps_everything_for_the_monitors(at, ledger):  # noqa: F811
    def broken(_seen):
        raise RuntimeError("synthetic")

    allowance.expect(broken, at)
    assert allowance.room_for_sync(at, sleeper=lambda _s: None) == 0
    assert allowance.spend(allowance.MONITOR, at) is None


# ── whose events come first ───────────────────────────────────────────────
@pytest.mark.parametrize("theirs, taken", [("", 0), ("2026-09-24T09:00:00+05:30", 0), ("2026-09-24T11:00:00+05:30", 2)])
def test_a_film_leaves_the_room_to_events_unread_for_longer(watch, at, theirs, taken):
    """Two requests to spare. Taken in the order of the checks, the first film
    of every tick had them all, and an event of the last was never read."""
    [group] = group_for_fetch([watch(variants=FAMILY)])
    old = "2026-09-24T10:00:00+05:30"
    seen = {reads.film_key(group): {"read": dict.fromkeys([group.movie.event_code, *group.movie.variant_codes], old)}}
    chosen = reads.choose(group, seen, at, extra=lambda _kept: 2, waiting=[(theirs, 1)] * 2)
    assert chosen.key.request_count == 1 + taken


# ── what was seen under other events ──────────────────────────────────────
def test_a_theatre_seen_under_another_screen_is_not_said_to_be_unlisted(watch, at):
    m = watch(variants=FAMILY)
    outcome = checker.outcome_for(m, checker.Listing(snapshot=Snapshot(m.movie, [], [])), at=at)
    assert outcome.results[0].availability is Availability.THEATRE_NOT_AVAILABLE
    checker._keep_theatre_seen(outcome, seen(m, at))
    assert outcome.results[0].availability is Availability.SHOW_NOT_AVAILABLE
    again = checker.outcome_for(m, checker.Listing(snapshot=Snapshot(m.movie, [], [])), at=at)
    checker._keep_theatre_seen(again, seen(m, at, Availability.THEATRE_NOT_AVAILABLE))
    assert again.results[0].availability is Availability.THEATRE_NOT_AVAILABLE


@pytest.mark.parametrize("before", [Availability.SOLD_OUT, Availability.NOT_BOOKABLE, Availability.SHOW_NOT_AVAILABLE])
def test_a_listed_theatre_is_never_unlisted_by_a_read_that_left_events_out(watch, at, before):
    monitor = watch(variants=FAMILY)
    outcome = checker.CheckOutcome(monitor.id, at, ok=True, results=[
        checker.TargetResult(DOLBY.key, DOLBY.venue_name, DOLBY.fmt, Availability.THEATRE_NOT_AVAILABLE)])
    checker._keep_theatre_seen(outcome, seen(monitor, at, before))
    assert outcome.results[0].availability is Availability.SHOW_NOT_AVAILABLE


# ── reads that do not fit ─────────────────────────────────────────────────
@pytest.mark.parametrize("spent, asked", [(11, 5), (13, 3), (16, 1), (18, 0)])
def test_a_read_that_does_not_fit_is_cut_to_the_watched_event_or_not_begun(watch, monkeypatch, at, ledger, spent, asked):  # noqa: F811
    """Begun with too little left, its last requests were refused and what
    the first ones had answered — tickets included — was thrown away."""
    monitor = watch(variants=FAMILY[:4])                        # five events
    upsert_monitor(monitor, mirror=False)
    for _ in range(spent):
        allowance.spend(allowance.OTHER, at)
    calls = []

    def fetch(movie, dates=None, **_):
        calls.extend([movie.event_code, *movie.variant_codes])
        return checker.Listing(None, "synthetic failure")

    monkeypatch.setattr(checker, "fetch_listing", fetch)
    report = checker.run_once(at=at, mirror=False)
    assert len(calls) == asked and (not asked or "ET00500002" in calls)
    if not asked:
        assert report.failed == [] and any("still due" in s for s in report.skipped)
        assert load_state().get(monitor.id) is None or load_state()[monitor.id].last_check_at is None


def test_a_fault_in_the_choice_reads_every_event(watch, at, monkeypatch):
    group = group_for_fetch([watch(variants=FAMILY)])[0]
    monkeypatch.setattr(reads, "choose", lambda *_a, **_k: 1 / 0)
    assert checker._choose(group, {}, [], {}, at, False) is group


def test_an_unreadable_ledger_begins_no_read(at, ledger):  # noqa: F811
    ledger.write_text("not json")
    assert allowance.left(at) == 0


@pytest.mark.parametrize("order", ["ab", "ba"])
def test_two_watches_that_do_not_fit_together_take_turns(watch, monkeypatch, at, ledger, order, let_in):  # noqa: F811
    """10 and 14 dates of two films, 18 requests at a time: read in stored
    order, the second was left out for ever."""
    days = [f"202609{d:02d}" for d in range(1, 31)]
    both = {"a": watch("aaa", dates=days[:10]), "b": watch("bbb", dates=days[:14])}
    both["b"] = replace(both["b"], movie=replace(both["b"].movie, event_code="ET00999999"))
    for name in order:
        upsert_monitor(both[name], mirror=False)
    read, clock = [], [at]

    def fetch(movie, dates=None, **_):
        for _n in range(len(dates)):
            assert allowance.spend(allowance.MONITOR, clock[0]) is None
        read.append(movie.event_code)
        return checker.Listing(None, "synthetic failure")

    monkeypatch.setattr(checker, "fetch_listing", fetch)
    for minute in range(0, 240, 2):
        clock[0] = at + timedelta(minutes=minute)
        checker.run_once(at=clock[0], mirror=False)
    assert abs(read.count("ET00999999") - (len(read) - read.count("ET00999999"))) <= 1 and len(read) >= 16
    assert all(a != b for a, b in itertools.pairwise(read))


def test_a_watch_that_can_never_be_read_takes_nothing_from_the_others(watch, monkeypatch, at, ledger):  # noqa: F811
    never = watch(dates=[f"202609{d:02d}" for d in range(1, 20)])                          # 19 dates
    assert reads.too_large(never) == 19 and need([never], {}, at) == 0
    upsert_monitor(never, mirror=False)
    asked = []
    monkeypatch.setattr(checker, "fetch_listing", lambda *a, **k: asked.append(a))
    report = checker.run_once(at=at, mirror=False)
    assert asked == [] and allowance.left(at) == allowance.CAP and any("needs 19 requests" in s for s in report.skipped)
