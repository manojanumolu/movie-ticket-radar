"""Which of the answers on a booking page is the one that was asked for.

A page can carry several answers for one film and city: other dates, an older
copy, in any order. Only the one for the date watched may say anything about
it, before anything is judged, kept or mailed.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest

from config.timezone import IST
from monitor.checker import run_once
from monitor.models import ANY_FORMAT, TheatreTarget
from monitor.state import get_monitor_state, upsert_monitor
from platforms.base import PlatformError
from platforms.bookmyshow import BookMyShowProvider, same_page_at, showtimes_in_page
from tests.conftest import FakeResponse
from tests.test_showtimes_page import EVENT, listing, show

DAY, NEXT = "20260925", "20260926"
URL = f"https://in.bookmyshow.com/movies/hyderabad/avengers-endgame/buytickets/{EVENT}"


def page(*answers, tail="</script>"):
    """A page with these answers: ``(date, listing[, extra fields[, city[, event]]])``."""
    queries = {}
    for n, (date, data, *more) in enumerate(answers):
        extra, city, event = (list(more) + [{}, "HYD", EVENT][len(more):])[:3]
        queries[f"fetchPrimaryDynamic-{event}-{'' if not n else n}--{date}-{city}-"] = {
            "status": "fulfilled", "data": data, **extra}
    state = {"showtimesFunctionalApi": {"queries": queries}}
    return f"<html><script>window.__INITIAL_STATE__ = {json.dumps(state)}{tail}</html>"


def day(date, status="3", dates=(DAY, NEXT), time="07:30 PM", code="1930"):
    """BookMyShow's answer for ``date``: its shows, and it marked in the list of dates."""
    out = listing(show(time, code, date=date, status=status), dates=(date, *(d for d in dates if d != date)))
    return out


def dates_in(payload):
    return {s["additionalData"]["showDateCode"] for card in payload["data"]["showtimeWidgets"][1]["data"][0]["data"]
            for section in card["showtimesSections"] for s in section["showtimes"]}


# ── reading ───────────────────────────────────────────────────────────────
@pytest.mark.parametrize("order", [(DAY, NEXT), (NEXT, DAY)])
@pytest.mark.parametrize("wanted", [DAY, NEXT])
def test_the_date_asked_for_is_read_wherever_it_stands(order, wanted):
    assert dates_in(showtimes_in_page(page(*((d, day(d)) for d in order)), EVENT, "HYD", wanted)) == {wanted}


def test_a_date_on_sale_that_the_page_does_not_answer_is_not_read():
    with pytest.raises(PlatformError, match="on the date asked for"):
        showtimes_in_page(page((DAY, day(DAY))), EVENT, "HYD", NEXT)


def test_a_date_not_on_sale_is_told_by_the_list_of_dates():
    other = day(DAY, dates=(DAY,))
    assert showtimes_in_page(page((DAY, other)), EVENT, "HYD", NEXT) == other


def test_an_answer_for_another_day_without_a_list_of_dates_says_nothing():
    other = day(DAY)
    other["data"]["topStickyWidgets"] = []
    with pytest.raises(PlatformError):
        showtimes_in_page(page((DAY, other)), EVENT, "HYD", NEXT)


def test_an_empty_answer_that_marks_another_day_is_not_no_shows():
    """The question names the date, the answer is another day's and has no
    show at all: nothing in it would have given it away."""
    other = listing(dates=(DAY, NEXT))
    with pytest.raises(PlatformError, match="another day"):
        showtimes_in_page(page((NEXT, other)), EVENT, "HYD", NEXT)
    assert showtimes_in_page(page((DAY, other)), EVENT, "HYD", DAY) == other


def test_another_citys_answer_never_counts():
    html = page((DAY, day(DAY), {}, "CHEN"))
    with pytest.raises(PlatformError, match="no showtimes answer"):
        showtimes_in_page(html, EVENT, "HYD", DAY)
    both = page((DAY, day(DAY, "3"), {}, "CHEN"), (DAY, day(DAY, "0"), {}, "HYD"))
    assert showtimes_in_page(both, EVENT, "HYD", DAY) == day(DAY, "0")


def test_another_films_answer_never_counts():
    with pytest.raises(PlatformError, match="no showtimes answer"):
        showtimes_in_page(page((DAY, day(DAY), {}, "HYD", "ET00999999")), EVENT, "HYD", DAY)


def test_of_an_old_and_a_new_answer_the_new_one_counts():
    old, new = day(DAY, "3"), day(DAY, "0")
    for answers in ([(DAY, old, {"fulfilledTimeStamp": 1000}), (DAY, new, {"fulfilledTimeStamp": 2000})],
                    [(DAY, new, {"fulfilledTimeStamp": 2000}), (DAY, old, {"fulfilledTimeStamp": 1000})]):
        assert showtimes_in_page(page(*answers), EVENT, "HYD", DAY) == new


def test_two_different_answers_of_unknown_age_are_no_answer():
    with pytest.raises(PlatformError, match="two different answers"):
        showtimes_in_page(page((DAY, day(DAY, "3")), (DAY, day(DAY, "0"))), EVENT, "HYD", DAY)
    same = day(DAY)
    assert showtimes_in_page(page((DAY, same), (DAY, same)), EVENT, "HYD", DAY) == same


def test_an_answer_still_under_way_is_not_used():
    html = page((DAY, day(DAY), {"status": "pending"}), (NEXT, day(NEXT)))
    with pytest.raises(PlatformError):
        showtimes_in_page(html, EVENT, "HYD", DAY)


def test_with_no_date_asked_the_pages_first_day_is_read():
    html = page((NEXT, day(NEXT)), (DAY, day(DAY)))
    assert dates_in(showtimes_in_page(html, EVENT, "HYD")) == {DAY}


@pytest.mark.parametrize("tail", [";</script>", ";window.__OTHER__ = {\"a\": 1};</script>", "\n</script>"])
def test_what_a_script_does_after_the_data_does_not_matter(tail):
    assert showtimes_in_page(page((DAY, day(DAY)), tail=tail), EVENT, "HYD", DAY) == day(DAY)


def test_a_page_cut_off_in_the_middle_is_no_answer():
    html = page((DAY, day(DAY)))
    with pytest.raises(PlatformError, match="no data TicketRadar recognises"):
        showtimes_in_page(html[: len(html) // 2], EVENT, "HYD", DAY)


# ── from the page to the mail ─────────────────────────────────────────────
class Site:
    """Answers every request with the page ``pages[date]`` (or the only one)."""

    def __init__(self, pages):
        self.pages, self.urls = pages, []

    def get(self, url, headers=None, params=None, timeout=None):
        self.urls.append(url)
        page_ = self.pages.get(url.rsplit("/", 1)[-1]) if isinstance(self.pages, dict) else self.pages
        return page_ if isinstance(page_, FakeResponse) else FakeResponse(200, text=page_)


def checked(monkeypatch, site, at, **kw):
    provider = BookMyShowProvider(session=site, sleeper=lambda _s: None)
    monkeypatch.setattr("monitor.checker.get_provider", lambda slug: provider)
    sent = []
    run_once(at=at, force=True, mirror=False, notifier=lambda m, c: sent.append(c), **kw)
    return sent


@pytest.fixture
def watch(make_monitor):
    def make(*dates, until=None):
        m = make_monitor(targets=[TheatreTarget("ALUC", "ALLU Cinemas", "Kokapet", ANY_FORMAT)], until=until)
        m.date_codes = list(dates)
        upsert_monitor(m, mirror=False)
        return m
    return make


def test_tickets_on_the_wrong_date_send_nothing_and_are_no_check(watch, monkeypatch, later):
    """Tomorrow is watched, the page answers for today only although tomorrow
    is on sale: not "no tickets", not a mail, not a successful check."""
    m = watch(NEXT)
    assert checked(monkeypatch, Site(page((DAY, day(DAY)))), later(0)) == []
    st = get_monitor_state(m.id)
    assert (st.success_count, st.last_success_at, st.targets) == (0, None, {}) and st.last_error


def test_the_wrong_date_first_does_not_hide_the_right_one(watch, monkeypatch, later):
    m = watch(NEXT)
    change, = checked(monkeypatch, Site(page((DAY, day(DAY, "0")), (NEXT, day(NEXT, "3")))), later(0))
    assert change.date_codes == [NEXT] and get_monitor_state(m.id).success_count == 1


def test_todays_tickets_never_answer_for_tomorrow(watch, monkeypatch, later):
    watch(NEXT)
    assert checked(monkeypatch, Site(page((DAY, day(DAY, "3")), (NEXT, day(NEXT, "0")))), later(0)) == []


def test_a_date_not_on_sale_yet_is_a_real_answer(watch, monkeypatch, later):
    m = watch(NEXT)
    assert checked(monkeypatch, Site(page((DAY, day(DAY, dates=(DAY,))))), later(0)) == []
    st = get_monitor_state(m.id)
    assert st.success_count == 1 and not st.targets[m.targets[0].key].availability.value == "AVAILABLE"


def test_two_watches_of_two_dates_are_never_mixed(watch, monkeypatch, later):
    """They share one worker tick, and so its answers (``handoff.Tick``)."""
    first, second = watch(DAY), watch(NEXT)
    both = page((NEXT, day(NEXT, "0")), (DAY, day(DAY, "3")))
    change, = checked(monkeypatch, Site(both), later(0))
    assert change.monitor_id == first.id and change.date_codes == [DAY]
    assert get_monitor_state(second.id).targets[second.targets[0].key].availability.value == "SOLD_OUT"


@pytest.mark.parametrize("minute", [-1, 0, 1])
def test_around_midnight_between_the_years_the_date_stays_the_one_watched(watch, monkeypatch, minute):
    """IST midnight, 31 December to 1 January: what counts is the date watched,
    never what today is."""
    from config import timezone as tz

    at = datetime(2027, 1, 1, tzinfo=IST) + timedelta(minutes=minute)
    monkeypatch.setattr(tz, "now_ist", lambda: at)
    for module in ("platforms.bookmyshow", "monitor.handoff", "monitor.state", "monitor.checker"):
        monkeypatch.setattr(f"{module}.now_ist", lambda: at)
    old, new = "20261231", "20270101"
    watched = watch(new, until=at + timedelta(days=2))
    both = page((old, day(old, "3", dates=(old, new))), (new, day(new, "0", dates=(old, new))))
    assert checked(monkeypatch, Site(both), at) == []
    st = get_monitor_state(watched.id)
    assert st.success_count == 1 and st.targets[watched.targets[0].key].availability.value == "SOLD_OUT"
    both = page((old, day(old, "0", dates=(old, new))), (new, day(new, "3", dates=(old, new))))
    change, = checked(monkeypatch, Site(both), at + timedelta(seconds=30))
    assert change.date_codes == [new]


# ── the page's own address ────────────────────────────────────────────────
@pytest.mark.parametrize("location, to", [
    (f"/movies/hyderabad/new-title/buytickets/{EVENT}/{DAY}", f"https://in.bookmyshow.com/movies/hyderabad/new-title/buytickets/{EVENT}/{DAY}"),
    (f"https://in.bookmyshow.com/movies/hyderabad/new-title/buytickets/{EVENT}?x=1", f"https://in.bookmyshow.com/movies/hyderabad/new-title/buytickets/{EVENT}"),
    (f"{URL}/{DAY}", ""),                                                        # where it was asked for
    (f"{URL}/{NEXT}", ""),                                                       # another date
    (f"/movies/chennai/avengers-endgame/buytickets/{EVENT}/{DAY}", ""),
    (f"/movies/hyderabad/avengers-endgame/buytickets/ET00999999/{DAY}", ""),
    (f"https://example.com/movies/hyderabad/x/buytickets/{EVENT}/{DAY}", ""),
    (f"http://in.bookmyshow.com/movies/hyderabad/x/buytickets/{EVENT}/{DAY}", ""),
    ("/explore/movies-hyderabad", ""), ("", ""), ("https://[", "")])
def test_only_the_same_page_is_followed(location, to):
    assert same_page_at(location, f"{URL}/{DAY}") == to


def moved_to(location):
    out = FakeResponse(301, text="")
    out.headers = {"Location": location}
    return out


def test_a_page_kept_under_another_title_is_read_there_and_remembered(watch, monkeypatch, later):
    m = watch(DAY)
    proper = f"https://in.bookmyshow.com/movies/hyderabad/new-title/buytickets/{EVENT}/{DAY}"

    class Moved(Site):
        def get(self, url, **kw):
            self.urls.append(url)
            return FakeResponse(200, text=page((DAY, day(DAY)))) if url == proper else moved_to(proper)
    site = Moved("")
    provider = BookMyShowProvider(session=site, sleeper=lambda _s: None)
    monkeypatch.setattr("monitor.checker.get_provider", lambda slug: provider)
    for n in range(2):
        run_once(at=later(10 * n), force=True, mirror=False, notifier=lambda m, c: None)
    assert site.urls == [f"{URL}/{DAY}", proper, proper]
    assert get_monitor_state(m.id).success_count == 2


def test_a_page_that_sends_on_and_on_is_given_up_after_one_step(monkeypatch):
    class Round(Site):
        def get(self, url, **kw):
            self.urls.append(url)
            return moved_to(f"/movies/hyderabad/title-{len(self.urls)}/buytickets/{EVENT}/{DAY}")
    site = Round("")
    provider = BookMyShowProvider(session=site, sleeper=lambda _s: None)
    with pytest.raises(PlatformError):
        provider._get(EVENT, DAY, ("HYD", "hyderabad", "", "", ""), URL)
    assert len(site.urls) == 2


def test_other_versions_a_page_names_are_said_but_never_counted(capsys):
    data = day(DAY)
    card = data["data"]["showtimeWidgets"][1]["data"][0]["data"][0]
    card["showtimesSections"].append({"showtimes": [show("09:00 PM", "2100", "IMAX")],
                                      "additionalData": {"eventCode": "ET00999999"}})
    provider = BookMyShowProvider(session=Site(page((DAY, data))), sleeper=lambda _s: None)
    snap = provider.resolve(f"{URL}/{DAY}")
    assert [s.time_code for s in snap.showtimes] == ["1930"]
    out = capsys.readouterr().out
    assert "1 other version(s)" in out and "ET00999999" not in out
