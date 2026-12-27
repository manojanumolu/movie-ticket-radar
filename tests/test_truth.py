"""An answer that does not say what was asked is not an answer. Offline."""

from __future__ import annotations

from datetime import timedelta

import pytest

from monitor import checker
from monitor.evidence import Answer, answer
from monitor.models import Availability
from monitor.state import load_state
from tests.conftest import FakeResponse, build_payload
from tests.test_event_reads import DAY, DOLBY, NEXT, city, run, show, watch  # noqa: F401 - a fixture


def said(name="a"):
    state = load_state()[name]
    ts = next(iter(state.targets.values()), None)
    return state, (ts.availability if ts else Availability.UNKNOWN)


OTHER_DAY = FakeResponse(200, build_payload([show(date="20260928")], bookable_dates=(DAY, NEXT, "20260928"), closed_dates=()))
NO_LIST = build_payload([])
NO_LIST["data"].pop("topStickyWidgets")


@pytest.mark.parametrize("reply", [OTHER_DAY, FakeResponse(200, NO_LIST)], ids=["another day's shows", "no shows and no dates"])
def test_an_answer_about_something_else_is_not_no_tickets(city, reply):  # noqa: F811
    """The date is on sale by BookMyShow's own list, and the shows it sent are
    another day's: it fell back. Or it sent nothing at all to go by."""
    watch(city)
    city.answers = dict.fromkeys(city.shows, reply)
    run(city, 1, minutes=7)
    state, availability = said()
    assert not availability.is_answer and state.consecutive_errors and state.is_partial
    city.answers.clear()
    city.shows[DOLBY] = [show()]
    run(city, 1, minutes=7)
    assert said()[1] is Availability.AVAILABLE


def test_a_date_that_is_not_on_sale_is_an_answer(city):  # noqa: F811
    watch(city)
    city.answers = dict.fromkeys(city.shows, FakeResponse(200, build_payload(
        [show(date="20260928")], bookable_dates=("20260928",), closed_dates=(DAY,))))
    run(city, 1, minutes=7)
    state, availability = said()
    assert availability is not Availability.UNKNOWN and state.consecutive_errors == 0


def test_no_alert_is_sent_on_an_answer_that_is_not_this_check_s_own(city, monkeypatch):  # noqa: F811
    """Whatever hands the checker an old listing, nobody is mailed for it."""
    watch(city)
    city.shows[DOLBY] = [show()]
    real = checker.fetch_listing

    def old(*a, **k):
        listing = real(*a, **k)
        listing.snapshot.fetched_at -= timedelta(minutes=30)
        return listing
    monkeypatch.setattr(checker, "fetch_listing", old)
    run(city, 1, minutes=7)
    state, availability = said()
    assert city.mails == [] and availability is not Availability.AVAILABLE and state.consecutive_errors
    monkeypatch.setattr(checker, "fetch_listing", real)
    run(city, 1, minutes=7)
    assert len(city.mails) == 1


# ── what a check reads, one version on one date at a time ──────────────────
def test_no_stale_or_unsettled_answer_is_ever_confirmed_empty(city):  # noqa: F811
    watch(city)
    run(city, 1, minutes=7)
    state = load_state()["a"]
    key = next(iter(state.targets))
    monitor = watch(city, save=False)
    assert answer(monitor, state, key, state.last_check_at).kind in (Answer.EMPTY, Answer.CACHED)
    city.answers = dict.fromkeys(city.shows, OTHER_DAY)
    run(city, 1, minutes=12)
    state = load_state()["a"]
    assert answer(monitor, state, key, state.last_check_at).kind is Answer.PARTIAL
