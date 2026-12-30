"""One page, read by hand before a monitor is activated (tools/access_check.py)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from monitor import ratelimit
from platforms import bookmyshow as bms
from platforms import request_gate as rg
from platforms.bookmyshow import BookMyShowProvider
from tests.conftest import FakeResponse
from tests.test_booking_page_dates import day, moved_to, page
from tests.test_bookmyshow_rate_limit_gate import seed
from tests.test_hold_on_the_card import refusal
from tests.test_showtimes_page import EVENT
from tools import access_check

DAY = "20260925"
LINK = f"https://in.bookmyshow.com/movies/hyderabad/avengers-endgame/buytickets/{EVENT}"


@pytest.fixture
def ask(monkeypatch):
    def run(*answers, link=LINK):
        urls, queue = [], list(answers)

        class Site:
            def get(self, url, headers=None, params=None, timeout=None):
                urls.append(url)
                return queue.pop(0)
        provider = BookMyShowProvider(session=Site(), sleeper=lambda _s: None)
        monkeypatch.setattr("platforms.get_provider", lambda _p: provider)
        return access_check.main(["--link", link]), urls
    return run


def good():
    return FakeResponse(200, text=page((DAY, day(DAY))))


def test_a_page_with_shows_is_the_go_ahead_and_costs_one_request(ask, capsys, isolated_data):
    before = {p.name: p.read_bytes() for p in isolated_data.iterdir()}
    code, urls = ask(good())
    out = capsys.readouterr().out
    assert code == access_check.ANSWERED and urls == [LINK]
    assert "VERDICT: ANSWERED" in out and "theatres 1, shows 1" in out and f"shows dated {DAY}" in out
    assert "ALLU Cinemas: 1 show(s), Dolby Cinema" in out and "AMB Cinemas: not in this answer" in out
    after = {p.name: p.read_bytes() for p in isolated_data.iterdir() if p.name in before}
    assert after == before                                                 # nothing stored
    assert bms.MAX_ATTEMPTS == 3


def test_while_requests_are_stopped_nothing_is_sent(ask, at, capsys):
    ratelimit.reset_memory()
    seed(refusal(at - timedelta(days=2)))
    code, urls = ask()
    assert (code, urls) == (access_check.HELD, []) and "VERDICT: NOT ASKED" in capsys.readouterr().out


@pytest.mark.parametrize("status, text", [(403, "no"), (200, "<html><title>Just a moment...</title></html>")])
def test_a_refusal_is_asked_once_and_stops_everybody(ask, capsys, status, text):
    code, urls = ask(FakeResponse(status, text=text), good())
    assert code == access_check.FAILED and len(urls) == 1
    assert "VERDICT: REFUSED" in capsys.readouterr().out
    assert rg.request_gate().begin() is not None
    assert ask(good())[1] == []                                            # and it stays so


def test_the_pages_own_address_is_the_only_second_request(ask):
    proper = LINK.replace("avengers-endgame", "new-title")
    assert ask(moved_to(proper), good()) == (access_check.ANSWERED, [LINK, proper])
    code, urls = ask(FakeResponse(500), FakeResponse(500), good())
    assert code == access_check.FAILED and len(urls) == 2


def test_an_unknown_page_tells_its_shape_and_nothing_it_says(ask, capsys):
    text = page((DAY, day(DAY))).replace("showtimesSections", "showsByScreen")
    code, _ = ask(FakeResponse(200, text=text))
    out = capsys.readouterr().out
    assert code == access_check.FAILED and "NOT READABLE" in out
    assert "question fetchPrimaryDynamic-ET99999999---99999999-HYD-: fulfilled" in out and "Kokapet" not in out


def test_a_page_without_shows_is_no_go_ahead(ask, capsys):
    from tests.test_showtimes_page import listing

    assert ask(FakeResponse(200, text=page((DAY, listing()))))[0] == access_check.FAILED
    assert "proves nothing" in capsys.readouterr().out


def test_without_a_link_the_most_shown_stored_film_is_asked(ask, monkeypatch):
    from monitor import catalogue

    monkeypatch.setattr(catalogue, "list_entries", lambda *_a: [
        {"movie": {"platform": "bookmyshow", "event_code": code, "title": code, "region_code": "HYD", "region_slug": "hyderabad",
                   "source_url": f"https://in.bookmyshow.com/movies/hyderabad/x/buytickets/{code}"},
         "venues": [{}] * n} for code, n in (("ET00000001", 1), (EVENT, 9))])
    assert ask(good(), link="")[1] == [f"https://in.bookmyshow.com/movies/hyderabad/x/buytickets/{EVENT}"]


def test_what_is_no_link_is_refused_before_any_request(ask):
    assert ask(link="https://example.com/x") == (access_check.FAILED, [])
