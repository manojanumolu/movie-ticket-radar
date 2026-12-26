"""What counts as a refusal, a wait, no data, an empty listing, a listing.
Synthetic answers only."""

from __future__ import annotations

import io
import json
from datetime import timedelta

import pytest
from requests.adapters import BaseAdapter
from requests.models import Response
from urllib3.response import HTTPResponse

from monitor import allowance, ratelimit
from monitor.models import MovieRef
from monitor.state import worker_store
from platforms import answers, http
from platforms import request_gate as rg
from platforms.base import PlatformBlocked, PlatformError, PlatformRateLimited
from platforms.bookmyshow import BookMyShowProvider
from tests.conftest import QUICKBOOK_HYD, FakeResponse, build_payload
from tests.test_event_reads import show

FILM = MovieRef("bookmyshow", "ET00700001", "Synthetic", "HYD", "hyderabad", variants=(("ET00700002", "3D"),))


def page(text, status=200, **headers):
    resp = FakeResponse(status, None, text=text)
    resp.headers = {k.replace("_", "-"): v for k, v in headers.items()}
    try:
        payload = json.loads(text)
        resp.json = lambda: payload
    except ValueError:
        pass
    return resp


class Site:
    def __init__(self, answer):
        self.answer, self.asked = answer, 0

    def get(self, *_a, **_k):
        self.asked += 1
        return self.answer


BLOCKED = {
    "Akamai": page("<HTML><HEAD><TITLE>Access Denied</TITLE></HEAD><BODY>Reference #18.1 errors.edgesuite.net"),
    "Cloudflare": page("<!DOCTYPE html><title>Just a moment...</title><script>window._cf_chl_opt={}</script>"),
    "Cloudflare, under 503": page("<title>Please wait</title>", 503, cf_mitigated="challenge"),
    "Cloudflare, by its header alone": page('{"data": {}}', cf_mitigated="challenge"),
    "AWS": page("", 202, x_amzn_waf_action="challenge"),
    "PerimeterX page": page("<html><title>Shop</title><div id='px-captcha'></div>"),
    "PerimeterX JSON": page('{"appId": "PX1", "blockScript": "/x.js"}'),
    "DataDome JSON": page('{"url": "https://geo.captcha-delivery.com/captcha/?x"}'),
    "Akamai JSON": page('{"sec-cp-challenge": "true", "provider": "crypto"}'),
    "a gateway's JSON": page('{"message": "Access denied"}'),
    "Imperva": page("<html><title></title>Incapsula incident ID: 1-2"),
    "after a blank and in capitals": page("\n\n  <HTML><title>\n ACCESS DENIED \n</title>"),
    "401": page("{}", 401), "403": page("{}", 403), "451": page("{}", 451),
}


@pytest.fixture
def clock(at, monkeypatch, tmp_path):
    monkeypatch.setenv(allowance.LEDGER_ENV, str(tmp_path / "ledger.json"))

    class Clock:
        now = at

        def runner(self):
            ratelimit.reset_memory()
            rg.set_request_gate(ratelimit.SharedGate(clock=lambda: self.now, virtual_sleep=True))
    return Clock()


def stored():
    return worker_store().load_worker_doc(ratelimit.COOLDOWN_DOC) or {}


@pytest.mark.parametrize("name", BLOCKED)
@pytest.mark.parametrize("read", ["fetch", "list_movies"])
def test_a_block_page_is_a_refusal_whatever_its_status(clock, name, read):
    site = Site(BLOCKED[name])
    for n in range(3):
        clock.runner()
        with pytest.raises(PlatformBlocked if n == 0 else PlatformRateLimited) as stopped:
            getattr(BookMyShowProvider(session=site, sleeper=lambda _s: None), read)(
                *([FILM] if read == "fetch" else ["hyderabad"]))
        clock.now += timedelta(days=30)
    assert site.asked == 1 and stored()["refused_at"] and rg.NO_END in stopped.value.reason
    assert stored()["reason"].startswith(f"HTTP {BLOCKED[name].status_code}")          # named for what it was


def test_a_challenge_is_recorded_as_one_and_not_as_a_status_nobody_saw(clock):
    clock.runner()
    with pytest.raises(PlatformBlocked) as blocked:
        BookMyShowProvider(session=Site(BLOCKED["Akamai"])).list_movies("hyderabad")
    assert "HTTP 200" in str(blocked.value) and "not a 'no tickets' answer" in str(blocked.value)
    assert "bot check" in stored()["reason"] and "403" not in stored()["reason"]


@pytest.mark.parametrize("answer", [
    FakeResponse(200, QUICKBOOK_HYD), FakeResponse(200, build_payload([])),
    page(json.dumps({"data": {"title": "Access Denied", "captcha": "a film about one"}})),
    page(json.dumps({"moviesData": {}, "challenge": "x"})),
    page(json.dumps({"message": "No shows. Access denied is a film."})),
    page("<html><title>Movies in Hyderabad</title><script src='/cdn-cgi/challenge-platform/scripts/jsd/main.js'></script>"
         "<script src='/_Incapsula_Resource?x'></script><div class='g-recaptcha'></div>Access Denied (UA)"),
    page("<html><title>The Forbidden City - Movies</title>"), page("", 500), page("<title>Bad Gateway</title>", 502),
])
def test_ordinary_answers_and_ordinary_failures_are_no_refusal(answer):
    assert answers.refusal(answer, answer.text) == ""


def test_an_empty_listing_stays_an_answer_and_a_normal_one_a_listing(clock):
    clock.runner()
    empty = BookMyShowProvider(session=Site(FakeResponse(200, build_payload([]))), sleeper=lambda _s: None).fetch(FILM)
    assert empty.showtimes == [] and empty.failures == []
    full = BookMyShowProvider(session=Site(FakeResponse(200, build_payload([show()]))), sleeper=lambda _s: None).fetch(FILM)
    assert full.showtimes and full.failures == []
    assert not stored().get("open") and not stored().get("refused_at")


# ── an answer that is not data ─────────────────────────────────────────────
@pytest.mark.parametrize("answer, called", [(page("<html><title>Welcome</title>"), "a web page"),
                                            (page("", 302, Location="/x"), "a redirect")])
def test_a_page_where_data_was_asked_for_pauses_then_stops(clock, answer, called):
    """It may be a block page nobody knows yet. So it is asked for again
    twice, later each time, and then not at all."""
    site, reasons = Site(answer), []
    for _ in range(12):
        clock.runner()
        with pytest.raises(PlatformError):
            BookMyShowProvider(session=site, sleeper=lambda _s: None).fetch(FILM)
        reasons.append(stored()["reason"])
        clock.now += timedelta(minutes=5)
    assert site.asked == rg.NOT_DATA_STOPS
    assert called in reasons[0] and "429" not in " ".join(reasons)
    assert stored()["refused_at"]


def test_malformed_data_is_a_failed_read_without_a_stop(clock):
    for body in ("not json", "[1]", '{"unexpected": 1}', '{"data": {"showtimeWidgets": 3}}'):
        clock.runner()
        with pytest.raises(PlatformError):
            BookMyShowProvider(session=Site(page(body)), sleeper=lambda _s: None).fetch(FILM)
    assert not stored().get("open")


def test_a_server_that_names_a_time_to_wait_is_given_it(clock):
    site = Site(page("busy", 503, Retry_After="3600"))
    for minutes, asked in ((0, 1), (30, 1), (59, 1), (62, 2)):
        start, clock.now = clock.now, clock.now + timedelta(minutes=minutes)
        clock.runner()
        with pytest.raises(PlatformRateLimited):
            BookMyShowProvider(session=site, sleeper=lambda _s: None).fetch(FILM)
        assert site.asked == asked
        clock.now = start
    assert "503" in stored()["reason"] and "429" not in stored()["reason"] and not stored()["refused_at"]


# ── the real session, on a wire that goes nowhere ──────────────────────────
@pytest.mark.parametrize("status, sent, error", [(403, 1, PlatformBlocked), (429, 1, PlatformRateLimited),
                                                 (200, 3, PlatformError)])
def test_a_status_counts_even_when_the_body_breaks_off(clock, status, sent, error):
    """The library drops the status with the body: a 403 looked like a lost
    connection, was asked twice more and never recorded."""
    seen = []

    class Broken(BaseAdapter):
        def send(self, request, **_kwargs):
            seen.append(request.url)
            answer = Response()
            answer.status_code, answer.url, answer.request = status, request.url, request
            answer.raw = HTTPResponse(io.BytesIO(b"cut"), {"Content-Length": "500"}, status, preload_content=False,
                                      enforce_content_length=True)
            return answer

        def close(self):
            pass

    session = http._Session()
    session.mount("https://", Broken())
    clock.runner()
    with pytest.raises(error):
        BookMyShowProvider(session=session, sleeper=lambda _s: None).fetch(
            MovieRef("bookmyshow", "ET00700001", "Synthetic", "HYD", "hyderabad"))
    assert len(seen) == sent and bool(stored().get("refused_at")) == (status == 403)
