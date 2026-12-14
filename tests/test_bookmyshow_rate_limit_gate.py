"""Every BookMyShow request behind one rate-limit gate.

Production, 14 Dec 2026: BookMyShow answered HTTP 429 to the worker during a
release; every request kept retrying (three attempts each), every sibling
listing and every monitor kept asking, so the refusal was renewed. The fix is
at the request boundary (``platforms.bookmyshow.BookMyShowProvider._send``):
the first 429 stops the request and the read, and the request gate
(``platforms.request_gate``; the worker's shared, transactional
``monitor.ratelimit.SharedGate``) holds every later request until the pause
ends, then recovers with a single probe.

No test reaches BookMyShow, Gmail or production: BookMyShow is a fake
session and Firestore the suite's fakes (including one that aborts a
contended transaction the way Firestore does).
"""
from __future__ import annotations

from datetime import timedelta

import pytest
import requests

from monitor import checker, ratelimit
from monitor import state as state_mod
from monitor.checker import run_once
from monitor.models import Availability, MovieRef
from platforms import request_gate as rg
from platforms.base import PlatformBlocked, PlatformError, PlatformRateLimited
from platforms.bookmyshow import NOT_REQUESTED_TEXT, RATE_LIMITED_TEXT, TIMEOUT
from tests.conftest import FakeResponse, build_payload
from tests.test_expedited_dolby_discovery import (  # noqa: F401 - fixtures used by name
    BookMyShow,
    firestore,
    tick,
    watch,
)
from tests.test_worker_reads import firestore_worker  # noqa: F401 - fixture
from tests.test_worker_resilience import _monitor as _worker_monitor, live  # noqa: F401 - fixture


class Limited(FakeResponse):
    def __init__(self, retry_after=None):
        super().__init__(429)
        self.headers = {} if retry_after is None else {"Retry-After": str(retry_after)}


def movie(variants=()) -> MovieRef:
    return MovieRef("bookmyshow", "ET00439706", "Doomsday", "HYD", "hyderabad", variants=tuple(variants))


SIBLINGS = (("ET00526336", "Dolby Cinema 3D"), ("ET00526289", "3D"), ("ET00526320", "4DX 3D"))


class Clock:
    def __init__(self, at):
        self.at = at

    def __call__(self):
        return self.at

    def advance(self, **kw):
        self.at = self.at + timedelta(**kw)
        return self.at


@pytest.fixture
def clock(at):
    c = Clock(at)
    rg.set_request_gate(rg.LocalGate(clock=c))
    return c


# ══════════════════════════════════════════════════════════════════════════
# 1 · The first 429 aborts the request: no retry
# ══════════════════════════════════════════════════════════════════════════
def test_1_the_first_429_aborts_its_request_no_retry(provider_factory, listing_url, clock):
    provider = provider_factory([Limited(), build_payload([])])
    with pytest.raises(PlatformRateLimited) as exc:
        provider.resolve(listing_url)
    assert len(provider.session.calls) == 1                     # was three attempts
    assert not exc.value.refused and exc.value.at == clock.at and str(exc.value) == RATE_LIMITED_TEXT


def test_1b_the_city_listing_tries_no_other_strategy_after_a_429(clock):
    from platforms.bookmyshow import BookMyShowProvider

    class Session:
        calls: list = []

        def get(self, url, headers=None, params=None, timeout=None):
            self.calls.append(url)
            return Limited()

    session = Session()
    with pytest.raises(PlatformRateLimited):
        BookMyShowProvider(session=session, sleeper=lambda _s: None).list_movies("hyderabad")
    assert len(session.calls) == 1                              # quickbook, then nothing


# ══════════════════════════════════════════════════════════════════════════
# 2 · The first 429 ends the read: no further sibling or date
# ══════════════════════════════════════════════════════════════════════════
def test_2_a_429_on_a_sibling_ends_the_read_and_says_what_was_not_read(provider_factory, clock):
    provider = provider_factory([build_payload([], bookable_dates=("20261217", "20261218")),
                                 build_payload([]), Limited()] + [build_payload([])] * 8)
    snap = provider.fetch(movie(SIBLINGS), ["20261217", "20261218"])
    asked = [(c["params"]["eventCode"], c["params"]["dateCode"]) for c in provider.session.calls]
    # main 17, main 18, sibling 1 on 17 → 429: nothing more
    assert asked == [("ET00439706", "20261217"), ("ET00439706", "20261218"), ("ET00526336", "20261217")]
    messages = [f.message for f in snap.failures]
    assert messages[0] == RATE_LIMITED_TEXT
    assert messages[1:] == [NOT_REQUESTED_TEXT] * 5             # 1 sibling date + 2 siblings × 2 dates
    assert checker._rate_limited(checker.Listing(snapshot=snap))


def test_2b_a_429_on_the_first_request_is_the_whole_read(provider_factory, clock):
    provider = provider_factory([Limited()] + [build_payload([])] * 8)
    with pytest.raises(PlatformRateLimited):
        provider.fetch(movie(SIBLINGS), ["20261217", "20261218"])
    assert len(provider.session.calls) == 1


def test_2c_the_explorer_read_stops_at_a_sibling_429(provider_factory, clock):
    provider = provider_factory([build_payload([]), Limited()] + [build_payload([])] * 4)
    day = provider.read_day(movie(SIBLINGS), "20261217")
    assert len(provider.session.calls) == 2
    assert [m for _c, m in day.errors] == [RATE_LIMITED_TEXT, NOT_REQUESTED_TEXT, NOT_REQUESTED_TEXT]


# ══════════════════════════════════════════════════════════════════════════
# 3 · 4 · A later success cannot hide or shorten an earlier 429
# ══════════════════════════════════════════════════════════════════════════
def test_3_retry_after_holds_even_when_an_unrelated_request_succeeds(clock):
    gate = rg.request_gate()
    gate.rate_limited(rg.PLATFORM, at=clock.at, retry_after=600)
    clock.advance(seconds=5)
    gate.answered(rg.PLATFORM)                                  # a reply that was already in flight
    assert gate.hold()[0] == clock.at - timedelta(seconds=5) + timedelta(seconds=600)
    with pytest.raises(PlatformRateLimited) as exc:
        gate.before_request(rg.PLATFORM)
    assert exc.value.refused


def test_4_a_429_then_200_cannot_hide_the_rate_limit(provider_factory, listing_url, clock):
    provider = provider_factory([Limited(), build_payload([])])
    with pytest.raises(PlatformRateLimited):
        provider.resolve(listing_url)
    with pytest.raises(PlatformRateLimited) as exc:
        provider.resolve(listing_url)                           # the 200 is never even asked for
    assert exc.value.refused and len(provider.session.calls) == 1


# ══════════════════════════════════════════════════════════════════════════
# 5 · City discovery cannot bypass the pause
# ══════════════════════════════════════════════════════════════════════════
def test_5_while_paused_neither_the_city_listing_nor_showtimes_are_requested(monkeypatch, at):
    from monitor.state import upsert_monitor

    bms = BookMyShow(monkeypatch)
    upsert_monitor(watch(at, interval=2), mirror=False)
    ratelimit.SharedGate().rate_limited(rg.PLATFORM, at=at, retry_after=600)   # another worker's 429
    report = tick(at + timedelta(minutes=1))
    assert bms.tick_counts() == (0, [])                         # not one BookMyShow request
    assert report.rate_limited_until == at + timedelta(minutes=10)
    # The pause over (600 s: a prolonged one): one probe — the city
    # listing — then the showtimes wait out the recovery spacing.
    report = tick(at + timedelta(minutes=10))
    assert bms.tick_counts() == (1, [])
    # Spacing runs from the probe's own answer (microseconds into the tick).
    assert abs(report.rate_limited_until - (at + timedelta(minutes=10) + rg.RECOVERY_SPACING)) < timedelta(seconds=1)
    report = tick(report.rate_limited_until)                    # then the monitor is checked
    listings, requests_ = bms.tick_counts()
    assert requests_ and report.checked


def test_5b_a_429_on_the_city_listing_holds_the_showtimes_reads_too(monkeypatch, at):
    from monitor.state import upsert_monitor

    bms = BookMyShow(monkeypatch)
    bms.listing_error = PlatformRateLimited(RATE_LIMITED_TEXT, at=at)
    upsert_monitor(watch(at, interval=2), mirror=False)
    # The fake listing raises without the adapter: record what _send would have.
    ratelimit.install(clock=lambda: at).rate_limited(rg.PLATFORM, at=at, retry_after=None)
    report = tick(at)
    listings, requests_ = bms.tick_counts()
    assert listings == 0 and requests_ == [] and report.rate_limited_until is not None


# ══════════════════════════════════════════════════════════════════════════
# 6 · Every BookMyShow entry point goes through the gate
# ══════════════════════════════════════════════════════════════════════════
ENTRY_POINTS = {
    "monitor fetch": lambda p, u: p.fetch(movie(SIBLINGS), ["20261217"]),
    "explorer read_day": lambda p, u: p.read_day(movie(SIBLINGS), "20261217"),
    "city listing / discovery / catalogue": lambda p, u: p.list_movies("hyderabad"),
    "URL resolution (resolve_movie, admin)": lambda p, u: p.resolve(u),
    "catalogue detail": lambda p, u: __import__("monitor.catalogue", fromlist=["x"]).read_detail(p, movie()),
    "probe_listing (diagnostics)": lambda p, u: p.probe_listing("hyderabad"),
}


@pytest.mark.parametrize("name", list(ENTRY_POINTS))
def test_6_every_entry_point_sends_nothing_while_the_gate_holds(name, provider_factory, listing_url, clock):
    rg.request_gate().rate_limited(rg.PLATFORM, at=clock.at, retry_after=300)
    provider = provider_factory([build_payload([])] * 10)
    try:
        ENTRY_POINTS[name](provider, listing_url)
    except PlatformError:
        pass
    assert provider.session.calls == []                         # held before anything was sent


def test_6b_check_monitor_and_fetch_listing_go_through_the_gate(provider_factory, monkeypatch, clock):
    rg.request_gate().rate_limited(rg.PLATFORM, at=clock.at, retry_after=300)
    provider = provider_factory([build_payload([])] * 4)
    monkeypatch.setattr(checker, "get_provider", lambda _p: provider)
    listing = checker.fetch_listing(movie(), ["20261217"])
    assert listing.rate_limited and listing.refused and provider.session.calls == []


def test_6c_a_new_process_has_a_gate_and_the_worker_installs_the_shared_one(at):
    assert isinstance(rg.request_gate(), rg.LocalGate)          # catalogue sync, resolve, app, tools
    gate = ratelimit.install(clock=lambda: at)
    assert rg.request_gate() is gate and isinstance(gate, ratelimit.SharedGate)


# ══════════════════════════════════════════════════════════════════════════
# 7 · 8 · Concurrency: the audit's two races, reproduced
# ══════════════════════════════════════════════════════════════════════════
def _shared(firestore):  # noqa: F811
    return firestore.docs.get(("worker_runtime", ratelimit.COOLDOWN_DOC))


def test_7_a_60s_pause_cannot_overwrite_a_600s_one(firestore, at):  # noqa: F811
    """Worker B reads the shared state (no pause); A's 600 s pause lands while
    B's transaction is open; B's 60 s write is aborted, re-applied to A's,
    and the later end stands."""
    a = ratelimit.SharedGate(owner="A", clock=lambda: at)
    b = ratelimit.SharedGate(owner="B", clock=lambda: at)
    b.verified()                                                # B's view: no pause
    firestore.during_transaction = lambda: a.rate_limited(rg.PLATFORM, at=at, retry_after=600)
    b.rate_limited(rg.PLATFORM, at=at + timedelta(seconds=1), retry_after=60)
    stored = rg.Cooldown.from_dict(_shared(firestore))
    assert stored.until == at + timedelta(seconds=600)          # never shortened
    assert stored.strikes == 2                                  # both 429s counted, atomically
    assert b._view.until == at + timedelta(seconds=600)


def test_7b_concurrent_429s_keep_the_strongest_pause_whatever_the_order(firestore, at):  # noqa: F811
    a = ratelimit.SharedGate(owner="A", clock=lambda: at)
    b = ratelimit.SharedGate(owner="B", clock=lambda: at)
    a.rate_limited(rg.PLATFORM, at=at, retry_after=600)
    b.rate_limited(rg.PLATFORM, at=at + timedelta(seconds=2), retry_after=60)
    assert rg.Cooldown.from_dict(_shared(firestore)).until == at + timedelta(seconds=600)


def test_8_a_stale_success_cannot_clear_an_active_900s_pause(firestore, at):  # noqa: F811
    """Worker B holds a stale view (an old episode it was recovering from)
    and gets a success; meanwhile A recorded a 900 s pause. B's success is
    applied to the stored state inside a transaction and changes nothing."""
    old = at - timedelta(minutes=40)
    b = ratelimit.SharedGate(owner="B", clock=lambda: old)
    b.rate_limited(rg.PLATFORM, at=old, retry_after=None)        # an old 2-minute episode
    b.use_clock(lambda: old + timedelta(minutes=3))
    b.before_request(rg.PLATFORM)                               # B takes the recovery probe
    a = ratelimit.SharedGate(owner="A", clock=lambda: at)
    a.rate_limited(rg.PLATFORM, at=at, retry_after=900)          # the new, active pause
    b.use_clock(lambda: at + timedelta(seconds=10))
    b.answered(rg.PLATFORM)                                     # B's probe answer arrives late
    stored = rg.Cooldown.from_dict(_shared(firestore))
    assert stored.until == at + timedelta(seconds=900) and stored.open


# ══════════════════════════════════════════════════════════════════════════
# 9 · Fail closed
# ══════════════════════════════════════════════════════════════════════════
def test_9_an_unreadable_shared_state_holds_every_request(monkeypatch, at):
    gate = ratelimit.install(clock=lambda: at)

    class Down:
        def load_worker_doc(self, name):
            raise state_mod.fs.FirestoreError("UNAVAILABLE", status=503)

        def update_worker_doc(self, name, change):
            raise state_mod.fs.FirestoreError("UNAVAILABLE", status=503)

    monkeypatch.setattr(state_mod, "worker_store", lambda: Down())
    with pytest.raises(PlatformRateLimited) as exc:
        gate.before_request(rg.PLATFORM)
    assert exc.value.refused and "could not be verified" in exc.value.reason
    held = gate.hold(at, force=True)
    assert held is not None and held[0] == at + ratelimit.UNVERIFIED_RETRY


def test_9b_a_429_that_cannot_be_shared_holds_until_it_is(monkeypatch, at):
    gate = ratelimit.install(clock=lambda: at)
    real = state_mod.worker_store
    monkeypatch.setattr(state_mod, "worker_store", lambda: (_ for _ in ()).throw(RuntimeError("down")))
    gate.rate_limited(rg.PLATFORM, at=at, retry_after=60)        # not written
    gate.use_clock(lambda: at + timedelta(minutes=5))           # long after its own pause…
    with pytest.raises(PlatformRateLimited) as exc:
        gate.before_request(rg.PLATFORM)                        # …still held: the 429 is not shared
    assert exc.value.refused and "could not be verified" in exc.value.reason
    monkeypatch.setattr(state_mod, "worker_store", real)        # the store answers again
    gate.before_request(rg.PLATFORM)                            # flushed first, then the probe
    stored = rg.Cooldown.from_dict(state_mod.worker_store().load_worker_doc(ratelimit.COOLDOWN_DOC))
    assert stored.strikes == 1 and stored.last_429_at == at and stored.probe_owner == gate.owner


def test_9c_a_held_tick_records_nothing_and_the_monitor_stays_due(live, monkeypatch):
    m = live.seed(_worker_monitor("ET2", live.now, interval=2), checked=False)
    monkeypatch.setattr(state_mod, "worker_store",
                        lambda: (_ for _ in ()).throw(RuntimeError("store down")))
    report = run_once(at=live.now, notifier=live.notify)
    assert report.rate_limited_until == live.now + ratelimit.UNVERIFIED_RETRY
    assert m.id not in report.checked and m.id not in report.failed
    assert m.id not in live.docs.get("monitor_state", {})       # nothing recorded


# ══════════════════════════════════════════════════════════════════════════
# 10 · Recovery: one probe, never a burst
# ══════════════════════════════════════════════════════════════════════════
def test_10_two_workers_coming_back_send_exactly_one_probe(firestore, at):  # noqa: F811
    a = ratelimit.SharedGate(owner="A", clock=lambda: at)
    a.rate_limited(rg.PLATFORM, at=at, retry_after=None)
    later = at + timedelta(minutes=2, seconds=1)
    a.use_clock(lambda: later)
    b = ratelimit.SharedGate(owner="B", clock=lambda: later)
    a.before_request(rg.PLATFORM)                               # A's probe
    with pytest.raises(PlatformRateLimited) as exc:
        b.before_request(rg.PLATFORM)                           # B waits for it
    assert "recovery probe" in exc.value.reason


def test_10b_after_a_prolonged_pause_the_full_sweep_waits_after_the_probe(provider_factory, clock):
    gate = rg.request_gate()
    gate.rate_limited(rg.PLATFORM, at=clock.at, retry_after=None)
    gate.rate_limited(rg.PLATFORM, at=clock.at, retry_after=None)       # a second 429: prolonged
    clock.advance(minutes=4, seconds=1)
    provider = provider_factory([build_payload([])] * 10)
    with pytest.raises(PlatformRateLimited) as exc:
        provider.fetch(movie(SIBLINGS), ["20261217"])
    assert len(provider.session.calls) == 1 and exc.value.refused       # the probe, then held
    clock.advance(seconds=int(rg.RECOVERY_SPACING.total_seconds()))
    provider.fetch(movie(SIBLINGS), ["20261217"])                       # the full read, later
    assert len(provider.session.calls) == 1 + 4


def test_10c_backoff_is_unchanged_and_retry_after_takes_both_formats():
    assert [rg.pause_for(n, None)[0] for n in (1, 2, 3, 4, 5)] == [
        timedelta(minutes=m) for m in (2, 4, 8, 15, 15)]
    assert rg.pause_for(1, 5)[0] == rg.RETRY_AFTER_MIN and rg.pause_for(1, 7200)[0] == rg.RETRY_AFTER_MAX
    from datetime import datetime, timezone

    now = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
    assert rg.parse_retry_after("120") == 120.0
    assert rg.parse_retry_after("Mon, 14 Dec 2026 10:03:00 GMT", now=now) == 180.0
    for bad in (None, "", "soon", "-5", "0", "Wed, 21 Oct 2015 07:28:00 GMT"):
        assert rg.parse_retry_after(bad) is None


def test_10d_the_strike_count_survives_a_success_on_another_endpoint(clock):
    """Evidence for keeping the strikes across a success: during a block the
    city listing answered while showtimes kept answering 429."""
    gate = rg.request_gate()
    gate.rate_limited(rg.PLATFORM, at=clock.at, retry_after=None)        # 2 min
    clock.advance(minutes=2, seconds=1)
    gate.before_request(rg.PLATFORM)
    gate.answered(rg.PLATFORM)                                          # the listing answered
    gate.rate_limited(rg.PLATFORM, at=clock.at, retry_after=None)        # showtimes: 429 again
    assert gate.hold()[0] == clock.at + timedelta(minutes=4)            # escalated, not reset


def test_10e_a_403_is_a_bot_check_not_a_rate_limit(provider_factory, listing_url, clock):
    provider = provider_factory([FakeResponse(403)])
    with pytest.raises(PlatformBlocked) as exc:
        provider.resolve(listing_url)
    assert not isinstance(exc.value, PlatformRateLimited) and rg.request_gate().hold() is None


# ══════════════════════════════════════════════════════════════════════════
# 11 · Successful responses are exactly as before
# ══════════════════════════════════════════════════════════════════════════
def test_11_a_successful_read_sends_the_same_requests_and_parses_the_same(provider_factory, clock):
    from platforms.bookmyshow import API_URL, region_for

    payload = build_payload([], bookable_dates=("20261217",))
    provider = provider_factory([payload])
    snap = provider.fetch(movie(), ["20261217"])
    (call,) = provider.session.calls
    region = region_for("hyderabad")
    assert call["url"] == API_URL
    assert call["headers"] == provider._headers(*region, "ET00439706")
    assert call["params"]["eventCode"] == "ET00439706" and call["params"]["dateCode"] == "20261217"
    direct = provider._snapshot(payload, provider._movie_ref(payload, {"event_code": "ET00439706",
                                "region_slug": "hyderabad", "date_code": "20261217"}, region,
                                source_url="", fallback_title="Doomsday"))
    assert [s.__dict__ for s in snap.showtimes] == [s.__dict__ for s in direct.showtimes]
    assert snap.failures == [] and rg.request_gate().hold() is None


@pytest.mark.parametrize("status, kind, calls", [
    (408, PlatformError, 1), (500, PlatformError, 3), (403, PlatformBlocked, 1)])
def test_11b_other_errors_are_handled_exactly_as_before(provider_factory, listing_url, clock,
                                                        status, kind, calls):
    provider = provider_factory([FakeResponse(status)] * 3)
    with pytest.raises(kind) as exc:
        provider.resolve(listing_url)
    assert not isinstance(exc.value, PlatformRateLimited) and len(provider.session.calls) == calls


def test_11c_timeouts_are_still_retried(provider_factory, listing_url, clock):
    provider = provider_factory([requests.Timeout("t")] * 3)
    with pytest.raises(PlatformError):
        provider.resolve(listing_url)
    assert len(provider.session.calls) == 3 and TIMEOUT


# ══════════════════════════════════════════════════════════════════════════
# 12 · Notifications are as before
# ══════════════════════════════════════════════════════════════════════════
def test_12_ticket_emails_still_go_through_the_existing_pipeline(live, monkeypatch):
    import notifications.email as email

    sent = []

    def fake_send(to, subject, html, text, *, before_submit=None, **_k):
        if before_submit:
            before_submit()
        sent.append((to, subject))

    monkeypatch.setattr(email, "send_email", fake_send)
    m = live.seed(_worker_monitor("ET2", live.now, interval=2), checked=False)
    run_once(at=live.now)
    assert len(sent) == 1 and "TICKETS" in sent[0][1].upper()
    run_once(at=live.now + timedelta(minutes=2))                # still live: no second email
    assert len(sent) == 1 and live.stored(m).check_count == 2


def test_12b_a_429_is_a_failed_check_never_sold_out_and_sends_no_ticket_email(monkeypatch, at):
    from monitor.state import upsert_monitor

    bms = BookMyShow(monkeypatch)
    allu = watch(at, interval=2)
    upsert_monitor(allu, mirror=False)
    sent: list = []
    tick(at, sent)

    class Refusing:
        def get(self, url, headers=None, params=None, timeout=None):
            return Limited()

    bms.provider._session = Refusing()
    report = tick(at + timedelta(minutes=2), sent)
    assert report.failed == [allu.id] and sent == []
    state_mod.invalidate_cache()
    target = state_mod.load_state()[allu.id].targets.get(next(iter(allu.targets)).key)
    assert target is None or target.availability is not Availability.SOLD_OUT


def test_6d_the_diagnostics_raw_requests_go_through_the_gate_too(monkeypatch, clock):
    """``tools/bms_diagnose.py`` compares raw HTTP stacks (no adapter). Its
    BookMyShow requests are gated: after the first 429, none is sent."""
    import requests as real_requests

    from tools import bms_diagnose

    sent = []

    class Fake:
        status_code, text, headers = 429, "", {}

    def fake_get(url, *a, **k):
        sent.append(url)
        if "ipify" in url:
            ok = Fake()
            ok.status_code = 200
            return ok
        return Fake()

    class Session:
        cookies: dict = {}

        def get(self, url, *a, **k):
            return fake_get(url)

    monkeypatch.setattr(real_requests, "get", fake_get)
    monkeypatch.setattr(real_requests, "Session", Session)
    bms_diagnose.probe_requests("hyderabad")
    bms = [u for u in sent if "bookmyshow" in u]
    assert len(bms) == 1                                        # the first 429, then nothing
    assert rg.request_gate().hold() is not None
