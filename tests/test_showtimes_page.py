"""The booking page as BookMyShow sends it since December 2026.

The shapes are those of a page read on 30 December 2026: shows sit in
``showtimesSections``, and a show's seat categories are on its details sheet
without area numbers. The shows themselves are invented.
"""

from __future__ import annotations

import pytest

from monitor.checker import run_once
from monitor.models import ANY_FORMAT, Availability, TheatreTarget
from monitor.state import get_monitor_state, upsert_monitor
from platforms.base import PlatformBlocked, PlatformError
from platforms.bookmyshow import showtimes_in_page
from tests.conftest import FakeResponse, showtimes_page

EVENT = "ET00478890"
LAYOUT = {"AVAILABLE": "available", "FILLING FAST": "filling-fast", "ALMOST FULL": "almost-full", "SOLD OUT": "sold-out"}


def show(time="07:30 PM", code="1930", screen="Dolby Cinema", date="20260925", status="3", cats=()):
    sheet = [{"layoutId": "format-container", "type": "utility", "variableData": {"format": f"English • 3D | {screen}"}}]
    sheet += [{"layoutId": f"seat-category-type-{LAYOUT.get(said, 'new')}", "type": "text",
               "variableData": {"seatType": name, "seatCost": f"₹ {price}", "seatAvalibility": said}}
              for name, price, said in cats]
    return {"title": time, "screenAttr": screen, "styleId": "green-pill-with-border",
            "additionalData": {"sessionId": f"S{code}", "availStatus": status, "showDateCode": date,
                               "showDateTime": date + code, "showTimeCode": code, "showTime": time},
            "customGestureCTA": {"type": "bottomsheet", "additionalData": {"bottomSheetData": {"widgets": sheet}}}}


def listing(*shows, venue="ALUC", name="ALLU Cinemas: Kokapet", event=EVENT, dates=("20260925",)):
    card = {"type": "venue-card", "additionalData": {"venueCode": venue, "venueName": name},
            "showtimesSections": [{"showtimes": list(shows), "filters": [], "additionalData": {"eventCode": event}}]}
    return {"data": {
        "topStickyWidgets": [{"type": "horizontal-block-list",
                              "data": [{"id": d, "styleId": "date-selected" if d == dates[0] else "date-default"}
                                       for d in dates]}],
        "showtimeWidgets": [{"type": "adtech", "data": []},
                            {"type": "groupList", "data": [{"type": "venueGroup", "data": [card]}]}]}}


DOLBY = [("3D PLATINUM", "450.00", "SOLD OUT"), ("3D GOLD", "395.00", "SOLD OUT"),
         ("3D DIRECTOR CHOICE", "450.00", "SOLD OUT"), ("3D GOLD.", "395.00", "FILLING FAST")]


def read(provider_factory, listing_url, payload):
    return provider_factory([payload]).resolve(listing_url)


def test_the_shows_and_categories_are_read(provider_factory, listing_url):
    snap = read(provider_factory, listing_url, listing(show(cats=DOLBY), show("10:00 PM", "2200", status="0", cats=[
        ("3D GOLD", "395.00", "SOLD OUT")])))
    first, second = snap.showtimes
    assert (first.venue_code, first.venue_name, first.date_code, first.time_label) == (
        "ALUC", "ALLU Cinemas", "20260925", "07:30 PM")
    assert "Dolby Cinema" in first.format_labels and first.dimension == "3D"
    assert [(c.name, c.price, c.availability.value) for c in first.categories] == [
        ("3D PLATINUM", "450.00", "SOLD_OUT"), ("3D GOLD", "395.00", "SOLD_OUT"),
        ("3D DIRECTOR CHOICE", "450.00", "SOLD_OUT"), ("3D GOLD.", "395.00", "AVAILABLE")]
    assert first.availability is Availability.AVAILABLE and second.availability is Availability.SOLD_OUT


def test_what_the_sheet_says_in_new_words_is_unknown_never_sold_out(provider_factory, listing_url):
    snap = read(provider_factory, listing_url, listing(show(cats=[("GOLD", "295.00", "SOLD OUT"),
                                                                  ("SILVER", "150.00", "OPENING SOON")])))
    assert snap.showtimes[0].availability is Availability.NOT_BOOKABLE


@pytest.mark.parametrize("status, expected", [("3", "AVAILABLE"), ("0", "SOLD_OUT"), ("9", "NOT_BOOKABLE")])
def test_a_show_without_a_sheet_has_its_own_status(provider_factory, listing_url, status, expected):
    snap = read(provider_factory, listing_url, listing(show(status=status)))
    assert snap.showtimes[0].availability.value == expected


def test_another_events_section_is_not_this_film(provider_factory, listing_url):
    assert read(provider_factory, listing_url, listing(show(), event="ET00999999")).showtimes == []


def test_verified_sections_keep_their_numbers(provider_factory, listing_url):
    snap = read(provider_factory, listing_url, listing(show(cats=DOLBY)))
    assert [c.area_code[-1] for c in snap.showtimes[0].categories] == ["2", "3", "4", "5"]
    other = read(provider_factory, listing_url, listing(show(screen="LASER 4K ATMOS", cats=[("GOLD", "295.00", "AVAILABLE")])))
    assert other.showtimes[0].categories[0].area_code == ""          # that auditorium is not verified


def test_two_golds_of_one_name_are_numbered_only_when_they_agree(provider_factory, listing_url):
    def areas(a, b):
        cats = [("GOLD", "295.00", a), ("GOLD", "295.00", b)]
        return [c.area_code[-1:] for c in read(provider_factory, listing_url, listing(show(cats=cats))).showtimes[0].categories]
    assert areas("AVAILABLE", "FILLING FAST") == ["3", "5"]
    assert areas("SOLD OUT", "AVAILABLE") == ["", ""]


@pytest.mark.parametrize("entry, told", [("@ALUC|Dolby Cinema|0000000005", 1), ("@ALUC|Dolby Cinema|0000000003", 0),
                                         ("0000000005|3D GOLD.", 1), ("0000000003|3D GOLD", 0), ("3D GOLD.", 1)])
def test_a_saved_section_watch_still_names_its_own_seats(make_monitor, provider_factory, monkeypatch, later, entry, told):
    watch = make_monitor(targets=[TheatreTarget("ALUC", "ALLU Cinemas", "Kokapet", "Dolby Cinema")])
    watch.categories = [entry]
    upsert_monitor(watch, mirror=False)
    assert len(check(provider_factory([listing(show(cats=DOLBY))]), monkeypatch, later(0))) == told


def test_a_watch_by_number_follows_its_name_at_an_unverified_theatre(make_monitor, provider_factory, monkeypatch, later):
    watch = make_monitor(targets=[TheatreTarget("AMBH", "AMB Cinemas", "Gachibowli", ANY_FORMAT)])
    watch.categories = ["0000000002|GOLD"]
    upsert_monitor(watch, mirror=False)

    def amb(gold, loungers):
        return listing(show(screen="HDR BY BARCO", cats=[("GOLD", "295.00", gold), ("LOUNGERS", "295.00", loungers)]),
                       venue="AMBH", name="AMB Cinemas: Gachibowli")
    assert check(provider_factory([amb("SOLD OUT", "AVAILABLE")]), monkeypatch, later(0)) == []
    assert len(check(provider_factory([amb("FILLING FAST", "SOLD OUT")]), monkeypatch, later(10))) == 1


def check(provider, monkeypatch, at):
    sent = []
    monkeypatch.setattr("monitor.checker.get_provider", lambda slug: provider)
    run_once(at=at, force=True, mirror=False, notifier=lambda m, c: sent.append(c))
    return sent


def test_a_new_monitor_checks_counts_and_mails_once(make_monitor, provider_factory, monkeypatch, later):
    watch = make_monitor(targets=[TheatreTarget("ALUC", "ALLU Cinemas", "Kokapet", "Dolby Cinema")])
    upsert_monitor(watch, mirror=False)
    shut, opened = listing(show(status="0")), listing(show(status="3"))
    assert check(provider_factory([shut]), monkeypatch, later(0)) == []
    assert get_monitor_state(watch.id).check_count == 1
    assert len(check(provider_factory([opened]), monkeypatch, later(10))) == 1
    assert check(provider_factory([opened]), monkeypatch, later(20)) == []
    assert get_monitor_state(watch.id).check_count == 3


# ── The request, and pages that are not an answer ────────────────────────
def test_the_page_is_asked_for_by_name_and_date_as_ticketradar(provider_factory, listing_url):
    provider = provider_factory([listing(show())])
    urls = []
    get = provider._session.get
    provider._session.get = lambda url, **k: (urls.append((url, k)), get(url, **k))[1]
    provider.resolve(listing_url)
    (url, asked), = urls
    assert url.startswith("https://in.bookmyshow.com/movies/hyderabad/") and f"/buytickets/{EVENT}" in url
    assert not asked["params"] and asked["headers"]["Accept"] == "text/html"
    assert asked["headers"]["User-Agent"].startswith("TicketRadar/") and "Cookie" not in asked["headers"]


def test_only_a_finished_answer_to_this_question_counts():
    page = showtimes_page(listing(show()), EVENT, "20260925")
    assert showtimes_in_page(page, EVENT, "HYD")["data"]["showtimeWidgets"]
    for wrong in (("ET00999999", "HYD"), (EVENT, "CHEN")):
        with pytest.raises(PlatformError):
            showtimes_in_page(page, *wrong)
    for other in (page.replace("fulfilled", "pending"), "<html><title>BookMyShow</title></html>", ""):
        with pytest.raises(PlatformError):
            showtimes_in_page(other, EVENT, "HYD")


def test_theatres_without_a_known_list_of_shows_are_not_an_empty_listing(provider_factory, listing_url):
    payload = listing(show())
    card = payload["data"]["showtimeWidgets"][1]["data"][0]["data"][0]
    card["showsByScreen"] = card.pop("showtimesSections")
    with pytest.raises(PlatformError, match="no theatre carries a list of shows"):
        read(provider_factory, listing_url, payload)


def test_a_block_page_is_a_refusal(provider_factory, listing_url):
    provider = provider_factory([FakeResponse(200, text="<html><title>Just a moment...</title></html>")] * 2)
    with pytest.raises(PlatformBlocked):
        provider.resolve(listing_url)
    assert len(provider.session.calls) == 1


def test_the_same_page_at_another_address_fails_the_read_and_stops_nothing(provider_factory, listing_url):
    moved = FakeResponse(301, text="")
    moved.headers = {"Location": f"https://in.bookmyshow.com/movies/hyderabad/new-title/buytickets/{EVENT}/20260925"}
    provider = provider_factory([moved, listing(show())])
    with pytest.raises(PlatformError):
        provider.resolve(listing_url)
    assert provider.resolve(listing_url).showtimes                      # asked again at the next check
