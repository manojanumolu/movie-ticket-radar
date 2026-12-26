"""What is known about a watched screen, how, and since when. Never more than
that. Offline."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest

from monitor.changes import apply_outcome
from monitor.evidence import Answer, answer
from monitor.models import Availability, CheckOutcome, TargetResult
from monitor.state import PARTLY, MonitorState, load_state
from tests.conftest import FakeResponse
from tests.test_event_reads import AMB, DOLBY, FOURDX, HDR, NAMES, city, run, show, watch  # noqa: F401 - a fixture
from ui import components as C


def result(target, availability):
    return TargetResult(target.key, target.venue_name, target.fmt, availability)


def test_tickets_left_unconfirmed_by_later_checks_are_not_shown_as_on_sale(make_monitor, at):
    """The other theatre answers at every check, this one's part never does:
    its AVAILABLE is from an hour ago and must read so."""
    monitor = make_monitor(interval=5, until=at + timedelta(days=1))
    a = monitor.targets[0]
    b = replace(a, venue_code="OTHR", venue_name="Other")
    monitor.targets = [a, b]
    state = MonitorState()
    apply_outcome(CheckOutcome("m", at, True, [result(a, Availability.AVAILABLE), result(b, Availability.SOLD_OUT)]), state)
    assert C.live_target_keys(monitor, state, at) == [a.key]
    for minute in range(5, 65, 5):
        apply_outcome(CheckOutcome("m", at + timedelta(minutes=minute), True, [
            result(a, Availability.UNKNOWN), result(b, Availability.SOLD_OUT)], partial=True), state)
    now = at + timedelta(hours=1)
    assert C.live_target_keys(monitor, state, now) == [] and C.phase_for(monitor, state, at=now).key != "available"


def test_a_version_that_is_not_found_once_is_not_an_empty_one(city):  # noqa: F811
    """HTTP 404 may be a slip. Taken for "it holds no shows", it said that
    tickets which were on sale there were not."""
    names = tuple((c, label if c != HDR else "Something Else") for c, label in NAMES)
    watch(city, target=replace(AMB, fmt="Barco Laser"), names=names)
    city.shows[HDR] = [show(venue="AMBH", fmt="BARCO LASER")]
    city.answers = {HDR: FakeResponse(404)}
    run(city, 1, minutes=2)
    state = load_state()["a"]
    assert state.success_count == 0 and state.consecutive_errors and not any(t.availability.is_answer for t in state.targets.values())
    city.answers.clear()
    run(city, 1, minutes=12)
    assert load_state()["a"].targets["AMBH::Barco Laser"].availability is Availability.AVAILABLE


def test_a_version_gone_for_good_is_known_after_the_second_time(city):  # noqa: F811
    watch(city)
    city.answers = {FOURDX: FakeResponse(404)}
    run(city, 1, minutes=40)
    state = load_state()["a"]
    assert state.consecutive_errors == 0 and state.success_count >= 5


# ── the states ─────────────────────────────────────────────────────────────
def known(monitor, availability, *, at, seen=timedelta(minutes=3), rests=None, checked=None, errors=0, kind="ERROR", why=""):
    state = MonitorState(check_count=9, success_count=9, consecutive_errors=errors, last_error=why,
                         last_error_kind=kind if errors else "")
    ts = state.target(monitor.targets[0].key)
    ts.availability = availability
    if seen is not None:
        ts.seen_at = state.last_success_at = state.last_check_at = at - seen
        ts.rests_on = at - rests if rests is not None else None
    state.listed_at = at - (seen or timedelta(0)) - timedelta(minutes=4)
    if checked is not None:
        state.last_check_at = at - checked
        if not errors:
            state.last_success_at = at - checked
    return state


PART = f"2 other version(s) of this film are still to be read, so this check {PARTLY}."
M = timedelta(minutes=1)
CASES = {
    "live": (dict(availability=Availability.AVAILABLE), Answer.LIVE, 3),
    "live, sold out": (dict(availability=Availability.SOLD_OUT), Answer.LIVE, 3),
    "empty": (dict(availability=Availability.SHOW_NOT_AVAILABLE), Answer.EMPTY, 3),
    "cached": (dict(availability=Availability.SHOW_NOT_AVAILABLE, rests=74 * M), Answer.CACHED, 74),
    "cached, sold out": (dict(availability=Availability.SOLD_OUT, rests=74 * M), Answer.CACHED, 74),
    "partial": (dict(availability=Availability.SHOW_NOT_AVAILABLE, seen=9 * M, checked=M, errors=1, why=PART), Answer.PARTIAL, 9),
    "partial for this screen only": (dict(availability=Availability.AVAILABLE, seen=9 * M, checked=M), Answer.PARTIAL, 9),
    "failed": (dict(availability=Availability.SHOW_NOT_AVAILABLE, seen=9 * M, checked=M, errors=2, why="timeout"), Answer.FAILED, 9),
    "refused": (dict(availability=Availability.AVAILABLE, seen=9 * M, checked=M, errors=1, kind="BLOCKED"), Answer.FAILED, 9),
    "stale": (dict(availability=Availability.AVAILABLE, seen=61 * M), Answer.STALE, 61),
    "stale, whatever fails since": (dict(availability=Availability.AVAILABLE, seen=61 * M, checked=M, errors=9, why="x"), Answer.STALE, 61),
    "never answered": (dict(availability=Availability.UNKNOWN, seen=None), Answer.UNKNOWN, None),
    "never but failed": (dict(availability=Availability.UNKNOWN, seen=None, checked=M, errors=1, why="x"), Answer.FAILED, None),
    "from the future": (dict(availability=Availability.AVAILABLE, seen=-9 * M), Answer.UNKNOWN, None),
}


@pytest.mark.parametrize("name", CASES)
def test_every_state_and_its_age(make_monitor, at, name):
    monitor = make_monitor(interval=5, until=at + timedelta(days=1))
    how, kind, age = CASES[name]
    state = known(monitor, at=at, **how)
    key = monitor.targets[0].key
    said = answer(monitor, state, key, at)
    assert (said.kind, said.age(at)) == (kind, None if age is None else age * M)
    assert MonitorState.from_dict(state.to_dict()).to_dict() == state.to_dict()
    # What the pages make of it.
    note = C.answer_note(monitor, state, key, at)
    assert (key in C.live_target_keys(monitor, state, at)) <= (how["availability"] is Availability.AVAILABLE
                                                               and kind in (Answer.LIVE, Answer.PARTIAL, Answer.FAILED))
    assert ("confirmed" in note) == (kind is Answer.EMPTY)
    if kind is Answer.CACHED:
        assert "read since 9:06 PM" in note
    if age is not None:
        assert "PM" in note


def test_a_record_from_before_has_its_check_s_time(make_monitor, at):
    monitor = make_monitor(interval=5, until=at + timedelta(days=1))
    state = known(monitor, Availability.AVAILABLE, at=at)
    raw = state.to_dict()
    for ts in raw["targets"].values():
        ts.pop("seen_at")
    old = MonitorState.from_dict(raw)
    assert answer(monitor, old, monitor.targets[0].key, at).kind is Answer.LIVE


def test_the_worker_writes_what_an_answer_rests_on(city):  # noqa: F811
    watch(city)
    run(city, 1, minutes=40)
    state = load_state()["a"]
    ts, = state.targets.values()
    others = [t for t, code, _ in city.asked if code != DOLBY]
    assert ts.seen_at == state.last_success_at and ts.rests_on in others and ts.rests_on < ts.seen_at
    city.shows[DOLBY] = [show()]
    run(city, 1, minutes=7)
    ts, = load_state()["a"].targets.values()
    assert ts.availability is Availability.AVAILABLE and ts.rests_on is None         # found: that needs nothing else


@pytest.mark.parametrize("bad", [FakeResponse(503), FakeResponse(200, None, text="{cut"), FakeResponse(403),
                                 FakeResponse(200, None, text="<title>Access Denied</title>")])
def test_no_failed_answer_becomes_an_empty_one(city, bad):  # noqa: F811
    watch(city)
    city.answers = dict.fromkeys(city.shows, bad)
    run(city, 1, minutes=12)
    state = load_state()["a"]
    assert state.success_count == 0 and not any(t.availability.is_answer for t in state.targets.values())
    assert city.mails == []


def test_an_alert_is_sent_for_tickets_seen_in_that_check_only(city):  # noqa: F811
    """Tickets in a part that answered are confirmed, whatever is unread. No
    alert comes from a cached or an older answer."""
    watch(city)
    city.shows[DOLBY] = [show()]
    city.answers = {FOURDX: FakeResponse(503)}
    run(city, 1, minutes=2)
    assert [kind for _, _, kind, _ in city.mails] == ["TICKETS_LIVE"]
    city.answers = dict.fromkeys(city.shows, FakeResponse(503))
    run(city, 1, minutes=30)
    assert len(city.mails) == 1
