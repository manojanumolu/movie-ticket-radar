"""What a watch may say when versions fail, appear, vanish or were never
listed. The synthetic BookMyShow knows the truth. Offline."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from config.timezone import IST, now_ist
from monitor import discovery
from monitor.evidence import Answer, answer
from monitor.models import Availability, Monitor
from monitor.state import MonitorState, load_state
from platforms.base import PlatformError
from platforms.bookmyshow import BookMyShowProvider
from tests.conftest import FakeResponse
from tests.test_event_reads import ALLU, DAY, DOLBY, FOURDX, MAIN, NAMES, NEXT, city, film, run, show, watch  # noqa: F401
from ui import components as C

BRAND = "ET00700009"
START = datetime(2026, 9, 25, 22, 20, tzinfo=IST)


def known(city, monitor):  # noqa: F811
    state = load_state()[monitor.id]
    return state, answer(monitor, state, monitor.targets[0].key, state.last_check_at)


# ── the list of versions has an age of its own ─────────────────────────────
def test_not_available_is_confirmed_only_with_a_recent_list_of_versions(city, monkeypatch):  # noqa: F811
    """BookMyShow opened a version with tickets, and the city could not be
    listed. Every version *known* was read at each check, and an answer from
    an hour-old list was called confirmed."""
    city.family = ()
    monitor = watch(city, names=())
    run(city, 1, minutes=9)
    assert known(city, monitor)[1].kind is Answer.EMPTY
    city.family, city.shows[BRAND] = ((BRAND, "Dolby Cinema 2D"),), [show()]
    monkeypatch.setattr(discovery.get_provider("").__class__, "list_movies", _no_answer)
    run(city, 1, minutes=45)
    state, said = known(city, monitor)
    assert state.success_count >= 8 and state.targets[monitor.targets[0].key].availability is not Availability.AVAILABLE
    assert said.kind is Answer.CACHED and said.old_list and said.listed_at < state.last_check_at - timedelta(minutes=30)
    line = C.answer_note(monitor, state, monitor.targets[0].key, state.last_check_at)
    assert "a newer one may exist" in line


def _no_answer(_self, _slug="hyderabad"):
    raise PlatformError("BookMyShow did not answer")


@pytest.mark.parametrize("age, kind", [(0, Answer.EMPTY), (19, Answer.EMPTY), (21, Answer.CACHED), (None, Answer.CACHED)])
def test_how_old_the_list_may_be(make_monitor, at, age, kind):
    monitor = make_monitor(interval=5, until=at + timedelta(days=1))
    state = MonitorState(check_count=3, success_count=3, last_check_at=at, last_success_at=at)
    state.listed_at = None if age is None else at - timedelta(minutes=age)
    for t in monitor.targets:
        ts = state.target(t.key)
        ts.availability, ts.seen_at = Availability.SHOW_NOT_AVAILABLE, at
    back = MonitorState.from_dict(state.to_dict())
    assert answer(monitor, back, monitor.targets[0].key, at).kind is kind
    # Tickets seen are tickets, whatever the age of the list; PVR has no versions.
    for t in monitor.targets:
        back.target(t.key).availability = Availability.AVAILABLE
    assert answer(monitor, back, monitor.targets[0].key, at).on_sale_now
    for t in monitor.targets:
        back.target(t.key).availability = Availability.SHOW_NOT_AVAILABLE
    monitor.movie = replace(monitor.movie, platform="pvrinox")
    assert answer(monitor, back, monitor.targets[0].key, at).kind is Answer.EMPTY


def test_a_sync_that_used_the_watches_list_does_not_make_it_younger(city, monkeypatch, tmp_path):  # noqa: F811
    """...and its public record does not tell that there was one."""
    from monitor import catalogue, handoff
    from monitor.catalogue import SyncStatus

    synced = now_ist()
    catalogue._record_sync("hyderabad", SyncStatus.OK, mirror=False)
    where = "bookmyshow:hyderabad"
    assert "listed_at" not in catalogue._sync_record("hyderabad")
    # Nothing known of the list: planned with the sync's time, confirmed only as if it was the oldest possible.
    assert abs(discovery.last_listed_at(where, {})[0] - synced) < timedelta(minutes=1)
    assert discovery.last_listed_at(where, {}, sure=True)[0] <= synced - timedelta(minutes=59)
    monkeypatch.setenv(handoff.FOLDER_ENV, str(tmp_path / "answers"))
    made = synced - timedelta(minutes=50)
    handoff.keep_listing("hyderabad", [film()], {}, made)
    for sure in (False, True):
        assert discovery.last_listed_at(where, {}, sure=sure)[0] == made
    # The worker's own listing is younger: that one counts.
    clock = {where: {"at": (synced - timedelta(minutes=4)).isoformat(), "ok": True}}
    assert discovery.last_listed_at(where, clock, sure=True)[0] == synced - timedelta(minutes=4)


# ── a new, a changed and a missing version ─────────────────────────────────
def test_a_version_opened_beside_tickets_is_found_and_read(city):  # noqa: F811
    """With tickets already found the city was not listed again, and what
    opened later was never known. Half an hour, whatever is on sale."""
    monitor = watch(city)
    city.shows[DOLBY] = [show()]
    run(city, 1, minutes=9)
    assert known(city, monitor)[1].on_sale_now
    began = city.clock()
    city.family, city.shows[BRAND] = (*NAMES, (BRAND, "Something New")), []
    run(city, 1, minutes=45)
    first = next((t for t, code, _ in city.asked if code == BRAND), None)
    assert first is not None and first - began <= timedelta(minutes=36)


def test_a_date_that_opens_is_seen_at_the_next_check_though_it_was_not_asked(city):  # noqa: F811
    """Three dates, one on sale: a version's list of dates answers for the
    others. The date that opens is on the list, and is then asked at once."""
    dates = ("20260926", "20260927", "20260928")
    city.dates = {code: ["20260926"] for code in city.shows}
    city.family = ((DOLBY, "Dolby Cinema 3D"),)
    monitor = watch(city, dates=dates, names=((DOLBY, "Dolby Cinema 3D"),))
    run(city, 1, minutes=9)
    before = len(city.asked)
    assert before <= 2 * 2 + 1                                  # not 2 checks × 2 versions × 3 dates
    assert not known(city, monitor)[1].on_sale_now
    city.dates[DOLBY], city.shows[DOLBY] = ["20260926", "20260928"], [show(date="20260928")]
    opened = city.clock()
    run(city, 1, minutes=9)
    assert known(city, monitor)[1].on_sale_now and city.mails
    assert city.mails[0][0] <= (opened - city.start).total_seconds() / 60 + 5.5


def test_a_version_whose_own_page_fails_does_not_hide_the_one_watched(city):  # noqa: F811
    """The film's own event did not answer, and nothing else was asked: a
    failed check, with tickets on sale."""
    monitor = watch(city)
    city.answers, city.shows[DOLBY] = {MAIN: FakeResponse(503)}, [show()]
    run(city, 1, minutes=4)
    assert known(city, monitor)[1].on_sale_now and city.mails


def test_when_nobody_answers_the_rest_is_not_asked(city):  # noqa: F811
    monitor = watch(city)
    city.answers = {code: FakeResponse(503) for code in city.shows}
    run(city, 1, minutes=4)
    assert len({code for _, code, _ in city.asked}) <= 2
    state = load_state()[monitor.id]
    assert state.success_count == 0 and not any(t.availability.is_answer for t in state.targets.values())


def test_the_details_say_which_versions_were_read_and_when(city):  # noqa: F811
    from ui import detail

    monitor = watch(city)
    run(city, 1, minutes=9)
    state = load_state()[monitor.id]
    assert len(state.versions) == 7 and state.listed_at is not None
    page = detail.markup(monitor, state, at=state.last_check_at)
    assert "Versions checked" in page and page.count('class="tr-det-ver"') == 7
    assert "list of versions is from" in page and "Dolby Cinema 3D" in page
    state.versions[0][2] = ""
    assert "not read yet" in detail.markup(monitor, state, at=state.last_check_at)
    state.versions = [["<b>x</b>", "20260926", "", False]] * 2
    assert "<b>x</b>" not in detail.markup(monitor, state, at=state.last_check_at)


@pytest.mark.parametrize("asked, on_sale, answers_for", [
    ("20260928", ("20260926", "20260927"), "20260926"),       # not on sale: BookMyShow answered for the marked day
    ("20260927", ("20260926", "20260927"), "20260927"),
    ("20260928", (), "20260928")])                             # no list: nothing is known of it
def test_which_date_an_answer_is_for(monkeypatch, asked, on_sale, answers_for):
    reader = BookMyShowProvider(session=object())
    monkeypatch.setattr(reader, "_parse_dates", lambda _data: (list(on_sale), []))
    monkeypatch.setattr(reader, "_answered_date", lambda _data: "20260926")
    assert reader.answers_for({"data": {}}, asked) == answers_for


# ── who is asked, and who waits ────────────────────────────────────────────
def _watch(i, every=5, events=6):
    names = tuple((f"ET0073{i}{k:03d}", label) for k, (_, label) in enumerate(NAMES[:events]))
    return Monitor(id=f"m{i}", movie=film(names, f"ET0073{i}999"), targets=[ALLU], interval_minutes=every,
                   monitor_until=START + timedelta(days=2), notify_email="w@example.com", owner_uid="u", date_codes=[DAY])
