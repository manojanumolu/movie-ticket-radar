"""The ALLU Dolby watch learns of a new BookMyShow event at its next check,
and storing what discovery learns can never undo a change made in the app.

The production case (Doomsday release, Dec 2026)
------------------------------------------------
Avengers: Doomsday (English, ET00439706) · ALLU Cinemas · Dolby Cinema is
watched every five minutes. No Dolby sibling event exists yet; BookMyShow
usually publishes a premium format as a *new* sibling event. Discovery
re-listed the city at most every :data:`DISCOVERY_TTL` (15 min), so a Dolby
event published just after a listing went unread for up to fifteen minutes —
two or three five-minute checks — while it was on sale.

Two defects sat on the same path and are fixed with it:

* a discovered sibling was saved by writing the tick's whole (stale) copy of
  the monitor, so a stop, an expiry change or a deletion made in the app
  during the tick was undone — a deleted monitor was even recreated;
* the listing was recorded as fresh *before* that save, so a failed save
  suppressed the retry for a whole TTL.

Every tick here is the real worker tick (``checker.run_once``) with
BookMyShow faked per event code underneath the real provider and parser, and
— where it matters — Firestore faked at the REST level with document
versions, update masks and preconditions.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import Any, Callable

import pytest

from config import firestore as fs
from config import store
from monitor import checker, discovery, sharing
from monitor import state as state_mod
from monitor.discovery import (
    DISCOVERY_RETRY,
    DISCOVERY_TTL,
    EXPEDITED_TTL,
    EXPEDITED_CONFIG_DOC,
    EXPEDITED_WATCH,
    discover_siblings,
    expedited_reason,
    is_fresh,
    merge_variants,
)
from monitor.models import Availability, Monitor, MonitorStatus, MovieRef, TheatreTarget
from monitor.state import (
    DUE_TOLERANCE_SECONDS,
    MonitorState,
    TargetState,
    load_history,
    load_monitors,
    load_state,
    upsert_monitor,
)
from platforms.base import PlatformBlocked
from tests.conftest import FakeResponse, build_payload, build_quickbook

# ── The film as BookMyShow lists it in production (29 Nov 2026) ──────────
DOOMSDAY = "ET00439706"
KNOWN = (("ET00526306", "Infinity Vision 3D"), ("ET00526287", "Infinity Vision 2D"),
         ("ET00526396", "HDR By Barco"), ("ET00526320", "Ms - Inf Vsn 4DX 3D"))
DOLBY = "ET00599901"                 # the Dolby Cinema event BookMyShow has yet to publish
SHOW_DATE = "20261217"

ALLU_DOLBY = TheatreTarget("ALUC", "ALLU Cinemas", "Kokapet", "Dolby Cinema")
PRASADS_PCX = TheatreTarget("PRHY", "Prasads Multiplex", "Hyderabad", "PCX")

#: The production entry as shipped: the watch is fixed, the document identity
#: (ID and owner) is not filled in — it cannot be read from the repository.
PRODUCTION_ENTRY = EXPEDITED_WATCH
#: What expedited_watches() returns without a valid private configuration:
#: the watch bound by its own content, not by a document.
BY_CONTENT = replace(EXPEDITED_WATCH, by_content=True)


def bound_to_a_document(watches) -> bool:
    """Did a valid private configuration narrow the watch to one document?"""
    return len(watches) == 1 and not watches[0].by_content
#: A synthetic monitor identity the tests bind the entry to (never production's).
ALLU_ID, ALLU_OWNER = "a11d0b1e0001", "uid-allu-test"


@pytest.fixture(autouse=True)
def bound_watch(monkeypatch):
    """The private configuration document names the test ALLU monitor's ID
    and owner, exactly as production's must name the real document's. Every
    other private document is read from the real (fake or JSON) store."""
    real = discovery._load_worker_doc

    def load(name):
        if name == EXPEDITED_CONFIG_DOC:
            return {"monitor_id": ALLU_ID, "owner_uid": ALLU_OWNER}
        return real(name)

    monkeypatch.setattr(discovery, "_load_worker_doc", load)


def pending_records() -> dict:
    """The private pending-work records, as the worker would read them."""
    return discovery._load_pending()


def pending_codes(monitor_id: str) -> list:
    return [(c["code"], c["label"]) for c in pending_records()[monitor_id]["codes"]]


@pytest.fixture(autouse=True)
def worker_view():
    """Every tick here is the worker's: no signed-in page scope, whatever an
    app test earlier in the run left registered (as in test_sharing_alignment)."""
    state_mod.set_scope_provider(None)
    state_mod.invalidate_cache()
    yield
    state_mod.set_scope_provider(None)
    state_mod.invalidate_cache()


def doomsday() -> MovieRef:
    return MovieRef(
        platform="bookmyshow", event_code=DOOMSDAY, title="Avengers: Doomsday",
        region_code="HYD", region_slug="hyderabad", language="English",
        source_url=f"https://in.bookmyshow.com/movies/hyderabad/avengers-doomsday/buytickets/{DOOMSDAY}",
        variants=KNOWN,
    )


def listing(*, dolby: bool, extra: tuple[tuple[str, str], ...] = (), drop: tuple[str, ...] = ()) -> dict:
    """The city QUICKBOOK answer: the Doomsday English family (+ Dolby)."""
    children = [{"code": DOOMSDAY, "language": "English", "dimension": "2D"}]
    children += [{"code": c, "language": "English", "dimension": d} for c, d in KNOWN if c not in drop]
    if dolby:
        children.append({"code": DOLBY, "language": "English", "dimension": "DOLBY CINEMA"})
    children += [{"code": c, "language": "English", "dimension": d} for c, d in extra]
    return build_quickbook([{"title": "Avengers: Doomsday", "url": "avengers-doomsday", "children": children}])


def show(venue: TheatreTarget, fmt: str, status: str = "3") -> dict:
    return {"venue_code": venue.venue_code, "venue_name": venue.venue_name, "area": venue.area,
            "time": "07:00 PM", "time_code": "1900", "fmt": fmt, "status": status, "date": SHOW_DATE}


#: What each event's showtimes page holds once Dolby is on sale. As in
#: production (29 Nov), ALLU already lists Laser 4K Atmos under the base
#: event, so before Dolby it reads SHOW_NOT_AVAILABLE; its Dolby shows are
#: listed under the Dolby event only — exactly the blind spot.
LIVE = {DOOMSDAY: [show(TheatreTarget("AMBH", "AMB Cinemas", "Gachibowli", "2D"), "2D"),
                   show(replace(ALLU_DOLBY, fmt="Laser 4K Atmos"), "LASER 4K ATMOS")],
        DOLBY: [show(ALLU_DOLBY, "DOLBY CINEMA")]}


class BookMyShow:
    """The real :class:`BookMyShowProvider` and parser over a fake session
    that answers each showtimes request by its ``eventCode`` (so a test can
    never pass by a lucky response order), plus a fake city listing."""

    def __init__(self, monkeypatch):
        from platforms.bookmyshow import BookMyShowProvider

        self.dolby_published = False
        self.dolby_on_sale = False
        self.listing_error: Exception | None = None
        #: called once, during the next showtimes request (an app action
        #: landing while the request is in flight)
        self.on_request: Callable[[], None] | None = None
        self.listings = 0
        self.requests: list[str] = []
        #: called once, during the next city listing request
        self.on_listing: Callable[[], None] | None = None
        outer = self

        class Session:
            def get(self, url, headers=None, params=None, timeout=None):
                code = (params or {}).get("eventCode", "")
                outer.requests.append(code)
                if outer.on_request is not None:
                    hook, outer.on_request = outer.on_request, None
                    hook()
                shows = LIVE.get(code, []) if (code != DOLBY or outer.dolby_on_sale) else []
                return FakeResponse(200, build_payload(shows))

        class Listing:
            slug = "bookmyshow"

            def list_movies(self, region_slug):
                outer.listings += 1
                if outer.on_listing is not None:
                    hook, outer.on_listing = outer.on_listing, None
                    hook()
                if outer.listing_error is not None:
                    raise outer.listing_error
                session = type("S", (), {"get": lambda s, *a, **k: FakeResponse(
                    200, listing(dolby=outer.dolby_published))})()
                return BookMyShowProvider(session=session, sleeper=lambda _s: None).list_movies(region_slug)

        self.provider = BookMyShowProvider(session=Session(), sleeper=lambda _s: None)
        monkeypatch.setattr(checker, "get_provider", lambda slug: self.provider)
        monkeypatch.setattr(discovery, "get_provider", lambda slug: Listing())

    def publish_dolby(self) -> None:
        self.dolby_published = self.dolby_on_sale = True

    def tick_counts(self) -> tuple[int, list[str]]:
        """Listings and showtimes requests since the last call."""
        counts = (self.listings, list(self.requests))
        self.listings, self.requests = 0, []
        return counts


def watch(at, target: TheatreTarget = ALLU_DOLBY, *, interval: int = 5, movie: MovieRef | None = None,
          owner: str = "", monitor_id: str = "") -> Monitor:
    """A monitor. The default — ALLU · Dolby · 5 min — is the bound expedited
    watch (ALLU_ID / ALLU_OWNER) unless another ID or owner is given."""
    monitor = Monitor(movie=movie or doomsday(), targets=[target], interval_minutes=interval,
                      monitor_until=at + timedelta(days=3), notify_email="watcher@example.com",
                      date_codes=[SHOW_DATE])
    is_allu = target == ALLU_DOLBY and interval == 5 and movie is None
    monitor.id = monitor_id or (ALLU_ID if is_allu else monitor.id)
    monitor.owner_uid = owner or (ALLU_OWNER if is_allu else "uid-other")
    return monitor


def tick(at, sent: list | None = None, **kw):
    sink = sent if sent is not None else []
    return checker.run_once(at=at, mirror=False, notifier=lambda m, c: sink.append((at, m.id, c)), **kw)


def allu_state(monitor_id: str) -> Availability | None:
    target = load_state().get(monitor_id, MonitorState()).targets.get(ALLU_DOLBY.key)
    return target.availability if target else None


def minutes(at, when) -> float:
    return (when - at).total_seconds() / 60


# ══════════════════════════════════════════════════════════════════════════
# Scope: exactly one watch, and only while it is unresolved
# ══════════════════════════════════════════════════════════════════════════
def test_the_expedited_ttl_is_the_five_minute_interval_less_the_early_check_tolerance():
    assert DUE_TOLERANCE_SECONDS == 30                     # what is_due still allows early
    assert EXPEDITED_TTL == timedelta(minutes=4, seconds=30)
    assert DISCOVERY_TTL == timedelta(minutes=15)          # unchanged for everyone else
    assert DISCOVERY_RETRY == timedelta(minutes=5)         # unchanged for everyone
    entry = PRODUCTION_ENTRY
    assert (entry.platform, entry.region_slug, entry.event_code, entry.venue_code, entry.fmt,
            entry.interval_minutes) == ("bookmyshow", "hyderabad", DOOMSDAY, "ALUC", "dolbycinema", 5)


def test_an_entry_without_its_document_identity_matches_nothing(at):
    """Fail closed: never a signature match. The shipped entry has no
    monitor ID or owner (they are not in the repository), so it matches no
    monitor at all until both are filled in from the Firebase console."""
    for unconfigured in (replace(PRODUCTION_ENTRY, monitor_id="", owner_uid=""),
                         replace(PRODUCTION_ENTRY, monitor_id=ALLU_ID, owner_uid=""),
                         replace(PRODUCTION_ENTRY, monitor_id="", owner_uid=ALLU_OWNER)):
        assert not unconfigured.configured
        assert unconfigured.matches(watch(at)) == (False, [])
    assert not PRODUCTION_ENTRY.configured                           # the public code names no one
    assert PRODUCTION_ENTRY.matches(watch(at)) == (False, [])


def test_1_the_exact_allu_dolby_watch_gets_the_expedited_policy(at):
    allu = watch(at)
    assert expedited_reason(allu, None)                                  # never checked: unresolved
    for unresolved in (Availability.SHOW_NOT_AVAILABLE, Availability.THEATRE_NOT_AVAILABLE,
                       Availability.UNKNOWN, Availability.NOT_FOUND):
        ms = MonitorState(targets={ALLU_DOLBY.key: TargetState(availability=unresolved)})
        assert "expedited" in expedited_reason(allu, ms)


@pytest.mark.parametrize("change", [
    "other-id", "other-owner", "other-region", "interval-10", "other-cinema", "other-format",
    "dolby-2d-label", "other-movie", "other-platform",
])
def test_2_any_other_unresolved_watch_keeps_the_fifteen_minute_policy(at, change):
    """Each near miss differs from the bound watch in exactly one respect —
    the same document ID and owner wherever the change is not the ID or owner."""
    allu = watch(at)

    def same_doc(**kw):
        return watch(at, monitor_id=ALLU_ID, owner=ALLU_OWNER, **kw)

    other = {
        "other-id": lambda: watch(at, monitor_id="b22e1c2f0002", owner=ALLU_OWNER),
        "other-owner": lambda: watch(at, monitor_id=ALLU_ID, owner="uid-someone-else"),
        "other-region": lambda: same_doc(movie=replace(doomsday(), region_slug="bengaluru", region_code="BANG")),
        "interval-10": lambda: same_doc(interval=10),
        "other-cinema": lambda: same_doc(target=TheatreTarget("AMBH", "AMB Cinemas", "Gachibowli", "Dolby Cinema")),
        "other-format": lambda: same_doc(target=PRASADS_PCX),
        "dolby-2d-label": lambda: same_doc(target=replace(ALLU_DOLBY, fmt="Dolby Cinema 2D")),
        "other-movie": lambda: same_doc(movie=replace(doomsday(), event_code="ET00514163")),
        "other-platform": lambda: same_doc(movie=replace(doomsday(), platform="pvr")),
    }[change]()
    if change == "other-region":
        # a different city is a different clock: judge it by its own
        assert expedited_reason(allu, None) and not expedited_reason(other, None)
        return
    assert expedited_reason(allu, None) and not expedited_reason(other, None)
    if change == "other-platform":
        return                     # a different platform's city is a different clock entirely
    # And through discovery itself: listed 6 minutes ago, the other watch is
    # due and unresolved, so the city is fresh under the quarter hour.
    clock = {"bookmyshow:hyderabad": {"at": (at - timedelta(minutes=6)).isoformat(), "ok": True}}
    store.save_discovery(clock, mirror=False)
    report = discover_siblings([other], [other], {}, at=at)
    assert not report.listed and not report.expedited and report.skipped


def test_3_a_resolved_allu_dolby_watch_no_longer_expedites_and_others_keep_their_policy(at):
    allu, prasads = watch(at), watch(at, PRASADS_PCX, interval=10)
    for resolved in (Availability.AVAILABLE, Availability.SOLD_OUT, Availability.NOT_BOOKABLE):
        ms = MonitorState(targets={ALLU_DOLBY.key: TargetState(availability=resolved)})
        assert expedited_reason(allu, ms) == ""
    resolved = {allu.id: MonitorState(targets={ALLU_DOLBY.key: TargetState(availability=Availability.AVAILABLE)})}
    clock = {"bookmyshow:hyderabad": {"at": (at - timedelta(minutes=6)).isoformat(), "ok": True}}
    store.save_discovery(clock, mirror=False)
    # Both due; ALLU resolved, Prasads unresolved: Prasads' own reason stands
    # and is judged by the quarter hour, so 6 minutes is still fresh.
    report = discover_siblings([allu, prasads], [allu, prasads], resolved, at=at)
    assert report.expedited == [] and report.listed == [] and "next re-list in 9 min" in report.skipped[0]
    # Only ALLU due and resolved: no reason to list at all.
    report = discover_siblings([allu, prasads], [allu], resolved, at=at + timedelta(minutes=20))
    assert not report.ran and not report.skipped


# ══════════════════════════════════════════════════════════════════════════
# Timing: the release is seen at the next five-minute check
# ══════════════════════════════════════════════════════════════════════════
def test_4_9_17_a_dolby_event_published_just_after_a_sweep_is_found_and_alerted_at_the_next_check(
        monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    upsert_monitor(allu, mirror=False)
    sent: list = []
    timeline = []
    for step in range(5):                                   # 0, 5, 10, 15, 20 min
        now = at + timedelta(minutes=5 * step)
        if step == 0:
            report = tick(now, sent)
            bms.publish_dolby()                             # published seconds after the sweep
        else:
            report = tick(now, sent)
        listings, requests = bms.tick_counts()
        timeline.append((minutes(at, now), listings, DOLBY in requests, allu_state(allu.id)))
        if step == 1:
            # Stored on the monitor *and* swept in the very same tick (9).
            assert report.discovery.updated == {allu.id: [(DOLBY, "Dolby Cinema")]}
            assert DOLBY in load_monitors()[0].movie.variant_codes
    assert timeline == [
        (0, 1, False, Availability.SHOW_NOT_AVAILABLE),
        (5, 1, True, Availability.AVAILABLE),       # 5 min, not 15: the next check
        (10, 0, True, Availability.AVAILABLE),      # resolved: no more listings
        (15, 0, True, Availability.AVAILABLE),
        (20, 0, True, Availability.AVAILABLE),
    ]
    # Exactly one alert for one genuine transition (17).
    assert [(minutes(at, when), c.kind.value, c.fmt) for when, _, c in sent] == [
        (5, "TICKETS_LIVE", "Dolby Cinema")]


def test_without_a_private_configuration_the_watch_itself_is_expedited(monkeypatch, at):
    """Production (Dec 2026) never had the private configuration, so the
    five-minute re-listing was never on and the release would have waited
    for the quarter hour. Now the exact watch is expedited by its content."""
    monkeypatch.setattr(discovery, "_load_worker_doc", lambda name: None)
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    upsert_monitor(allu, mirror=False)
    sent: list = []
    seen = []
    for step in range(5):
        tick(at + timedelta(minutes=5 * step), sent)
        if step == 0:
            bms.publish_dolby()
        listings, requests = bms.tick_counts()
        seen.append((5 * step, listings, DOLBY in requests))
    # Re-listed at +5 (found, alerted); resolved from then on, so no more
    # re-listing on its account — exactly as with a configured document.
    assert seen == [(0, 1, False), (5, 1, True), (10, 0, True), (15, 0, True), (20, 0, True)]
    assert [minutes(at, when) for when, _, _ in sent] == [5]


def test_5_a_check_thirty_seconds_early_still_relists_and_finds_the_event(monkeypatch, at):
    """``is_due`` accepts a check up to DUE_TOLERANCE_SECONDS early (single
    passes); a 5:00 TTL would call the city fresh at 4:30 and skip it."""
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    upsert_monitor(allu, mirror=False)
    sent: list = []
    tick(at, sent)
    bms.publish_dolby()
    bms.tick_counts()
    early = at + timedelta(minutes=5) - timedelta(seconds=DUE_TOLERANCE_SECONDS)
    report = tick(early, sent)
    listings, requests = bms.tick_counts()
    assert report.checked == [allu.id]                     # it is due at 4:30 …
    assert listings == 1 and DOLBY in requests             # … and the city is re-listed
    assert [minutes(at, w) for w, _, _ in sent] == [4.5]


def test_6_a_failed_listing_keeps_the_five_minute_backoff_for_the_expedited_watch(monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    upsert_monitor(allu, mirror=False)
    bms.listing_error = PlatformBlocked("HTTP 403 (refused)")
    report = tick(at)
    assert report.discovery.failed and report.checked == [allu.id]   # the check still ran
    bms.listing_error = None
    bms.tick_counts()
    # 4:30 later the expedited watch is due, but a *failed* listing is retried
    # after DISCOVERY_RETRY (5 min), exactly as before.
    report = tick(at + EXPEDITED_TTL)
    assert bms.tick_counts()[0] == 0 and "retry in" in report.discovery.skipped[0]
    report = tick(at + DISCOVERY_RETRY + EXPEDITED_TTL)
    assert bms.tick_counts()[0] == 1 and report.discovery.listed == ["hyderabad"]
    fresh, _ = is_fresh("bookmyshow:hyderabad",
                        {"bookmyshow:hyderabad": {"at": at.isoformat(), "ok": False}},
                        at + timedelta(minutes=4, seconds=59), ttl=EXPEDITED_TTL)
    assert fresh                                           # failure timing is not the TTL


# ══════════════════════════════════════════════════════════════════════════
# Merging: deduplicated, never destructive
# ══════════════════════════════════════════════════════════════════════════
def test_7_8_frequent_discovery_deduplicates_and_never_removes_an_event(monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    upsert_monitor(allu, mirror=False)
    tick(at)
    bms.publish_dolby()
    # A listing that repeats Dolby and omits a known sibling.
    monkeypatch.setattr(discovery, "family_for", lambda movie, listed: (
        (DOLBY, "Dolby Cinema"), (DOLBY, "Dolby Cinema"), KNOWN[0], KNOWN[2]))
    for step in range(1, 13):                              # an hour of five-minute checks
        tick(at + timedelta(minutes=5 * step))
    codes = load_monitors()[0].movie.variant_codes
    assert codes.count(DOLBY) == 1 and len(codes) == len(set(codes))
    assert set(c for c, _ in KNOWN) <= set(codes)          # none removed
    assert merge_variants(KNOWN, [(DOLBY, "x"), (DOLBY, "y"), KNOWN[1]], own_code=DOOMSDAY) == (
        *KNOWN, (DOLBY, "x"))


# ══════════════════════════════════════════════════════════════════════════
# PR #12: intervals, shared reads and per-monitor alerts are unchanged
# ══════════════════════════════════════════════════════════════════════════
def test_16_both_production_watches_keep_their_intervals_and_share_reads(monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    allu, prasads = watch(at), watch(at, PRASADS_PCX, interval=10)
    upsert_monitor(allu, mirror=False)
    upsert_monitor(prasads, mirror=False)
    sent: list = []
    rows = []
    for step in range(7):                                  # 0 … 30 min
        now = at + timedelta(minutes=5 * step)
        report = tick(now, sent)
        if step == 0:
            bms.publish_dolby()
        listings, requests = bms.tick_counts()
        rows.append((5 * step, sorted(report.checked) == sorted([allu.id, prasads.id]),
                     allu.id in report.checked, report.fetches, report.sharing.shared_fetches,
                     len(requests), listings))
    assert [r[0] for r in rows if r[2]] == [0, 5, 10, 15, 20, 25, 30]       # ALLU every 5
    assert [r[0] for r in rows if r[1]] == [0, 10, 20, 30]                  # Prasads every 10
    assert all(r[3] == 1 for r in rows)                                     # one read per tick
    assert [r[0] for r in rows if r[4]] == [0, 10, 20, 30]                  # shared at the boundary
    # One read sweeps base + 4 known (+ Dolby once stored): 5 then 6 requests
    # — no duplicate provider fetch for the second monitor. At 5 minutes ALLU
    # is checked alone, has never seen Dolby on sale and leaves the 4DX and HDR
    # By Barco events out (monitor/reads.py): 4. Once it is on sale the whole
    # family is read again.
    assert [r[5] for r in rows] == [5, 4, 6, 6, 6, 6, 6]
    # Listings: 0 (both unresolved) and 5 (expedited); then ALLU is resolved
    # and only Prasads' quarter-hour rule applies (due at 10, 20, 30; listed
    # at 20 — 15 min after 5).
    assert [r[0] for r in rows if r[6]] == [0, 5, 20]
    stored = {m.id: m for m in load_monitors()}
    key = lambda m: sharing.fetch_identity(checker.with_current_variants(m.movie), m.date_codes)  # noqa: E731
    assert key(stored[allu.id]) == key(stored[prasads.id])                  # still one read
    assert DOLBY in stored[prasads.id].movie.variant_codes                  # both learned it
    assert [(m, minutes(at, w)) for w, m, _ in sent] == [(allu.id, 5)]      # ALLU's alert only


def test_16_the_alignment_hold_and_expedited_discovery_work_together(monkeypatch, at):
    """PR #12's bounded hold: ALLU due 40 s before Prasads waits for it; the
    released tick lists the city (expedited) and makes one shared read."""
    bms = BookMyShow(monkeypatch)
    allu, prasads = watch(at), watch(at, PRASADS_PCX, interval=10)
    state_mod.save_monitors([allu, prasads], mirror=False)
    unresolved = lambda target: {target.key: TargetState(availability=Availability.SHOW_NOT_AVAILABLE)}  # noqa: E731
    state_mod.save_state({
        allu.id: MonitorState(last_check_at=at - timedelta(minutes=5), targets=unresolved(ALLU_DOLBY)),
        prasads.id: MonitorState(last_check_at=at - timedelta(minutes=10) + timedelta(seconds=40),
                                 targets=unresolved(PRASADS_PCX)),
    }, mirror=False)
    bms.publish_dolby()
    horizon = at + timedelta(minutes=45)
    held = tick(at, align_before=horizon)
    assert held.alignment_wait and held.checked == [] and bms.tick_counts() == (0, [])
    released = tick(at + timedelta(seconds=40), align_before=horizon)
    listings, requests = bms.tick_counts()
    assert sorted(released.checked) == sorted([allu.id, prasads.id])
    assert released.fetches == 1 and released.sharing.shared_fetches == 1
    assert listings == 1 and released.discovery.expedited == ["hyderabad"]
    assert requests.count(DOLBY) == 1 and len(requests) == 6
    assert allu_state(allu.id) is Availability.AVAILABLE


# ══════════════════════════════════════════════════════════════════════════
# A failed save is retried, and nothing unsaved is alerted on
# ══════════════════════════════════════════════════════════════════════════
def test_10_11_a_failed_sibling_save_keeps_known_checks_and_is_retried_next_check(monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    upsert_monitor(allu, mirror=False)
    sent: list = []
    tick(at, sent)
    bms.publish_dolby()
    bms.tick_counts()
    clock_before = store.load_discovery()

    def refuse(*_a, **_k):
        raise fs.FirestoreError("Firestore unreachable (ConnectionError)")

    real = discovery.update_monitor_variants
    monkeypatch.setattr(discovery, "update_monitor_variants", refuse)
    report = tick(at + timedelta(minutes=5), sent)
    listings, requests = bms.tick_counts()
    assert report.discovery.listed == ["hyderabad"] and report.discovery.save_failed
    assert report.checked == [allu.id] and not report.failed          # known events still checked (11)
    assert DOLBY not in requests and sent == []                        # never swept, never alerted
    assert allu_state(allu.id) is Availability.SHOW_NOT_AVAILABLE
    after = store.load_discovery()
    assert after["bookmyshow:hyderabad"] == clock_before["bookmyshow:hyderabad"]   # listing not counted (10)
    assert discovery.PENDING_KEY not in after                          # nothing private in the public clock
    assert pending_codes(allu.id) == [(DOLBY, "Dolby Cinema")]         # durable, private pending work
    assert DOLBY not in load_monitors()[0].movie.variant_codes

    monkeypatch.setattr(discovery, "update_monitor_variants", real)
    report = tick(at + timedelta(minutes=10), sent)
    listings, requests = bms.tick_counts()
    assert listings == 1 and report.discovery.updated == {allu.id: [(DOLBY, "Dolby Cinema")]}
    assert DOLBY in requests and allu_state(allu.id) is Availability.AVAILABLE
    assert [minutes(at, w) for w, _, _ in sent] == [10]


# ══════════════════════════════════════════════════════════════════════════
# Firestore: the write touches movie.variants only, and loses every race
# ══════════════════════════════════════════════════════════════════════════
ROOT = "projects/p/databases/(default)/documents"


class VersionedFirestore:
    """Firestore's REST surface as the worker uses it, with the behaviour this
    fix depends on modelled the way the service documents it:

    * every document has an ``updateTime``, bumped on each write;
    * ``update`` with ``updateMask`` writes only those field paths, merging
      into what is stored; without one it replaces the document;
    * ``currentDocument.updateTime`` refuses the write with
      FAILED_PRECONDITION (400) unless the stored version matches, and a
      write refused that way never creates a document; ``exists: true`` on a
      missing document is NOT_FOUND (404);
    * a commit is atomic; an array inside an array is INVALID_ARGUMENT.

    ``before_conditional`` runs once, just before the first conditional
    write is judged — the window in which someone else's change lands.
    ``fail_conditional`` makes conditional writes answer with that status.
    """

    #: The race hooks normally skip the BookMyShow rate-limit gate's own
    #: ``worker_runtime`` transactions; the gate's tests race those instead.
    hook_gate_transactions = False

    def __init__(self):
        self.docs: dict[tuple[str, str], dict[str, Any]] = {}
        self.versions: dict[tuple[str, str], str] = {}
        self._clock = 0
        self.calls: list[tuple[str, dict | None]] = []
        self.before_conditional: Callable[[], None] | None = None
        self.fail_conditional = 0
        #: monitor IDs whose conditional writes answer 503 (one save failing, others not)
        self.fail_for: set[str] = set()
        #: apply the next conditional write, then answer 503 — the answer is lost
        self.land_then_fail = False
        #: answer 503 to every commit that writes a monitor_state document
        self.fail_state_writes = False
        #: answer 503 to every commit that deletes a monitor_state document
        self.fail_state_deletes = False
        #: read-write transactions: id -> {document key: version read}
        self.transactions: dict[str, dict] = {}
        self.before_transaction: Callable[[], None] | None = None
        self.during_transaction: Callable[[], None] | None = None
        #: answer 503 to every GET of this monitor document (the re-read)
        self.fail_get: set[str] = set()
        #: answer 503 to the next N GETs of a document (then recover)
        self.fail_get_times: dict[str, int] = {}
        #: called once, right after a commit that wrote a monitor_state document lands
        self.after_state_commit: Callable[[], None] | None = None

    def _bump(self, key) -> None:
        self._clock += 1
        self.versions[key] = f"2026-12-01T00:00:{self._clock:02d}.000000Z"

    def write_raw(self, collection: str, doc: str, fields: dict[str, Any] | None) -> None:
        """Somebody else's write (the app): replace or delete a document."""
        key = (collection, doc)
        if fields is None:
            self.docs.pop(key, None)
            self.versions.pop(key, None)
        else:
            self.docs[key] = fields
            self._bump(key)

    def __call__(self, method, url, token, body):
        path = url.split("/documents", 1)[1]
        self.calls.append((f"{method} {path}", body))
        if method == "GET":
            key = tuple(path.strip("/").split("/"))
            if key[-1] in self.fail_get:
                return 503, {"error": {"code": 503, "status": "UNAVAILABLE", "message": "unavailable"}}
            if self.fail_get_times.get(key[-1], 0) > 0:
                self.fail_get_times[key[-1]] -= 1
                return 503, {"error": {"code": 503, "status": "UNAVAILABLE", "message": "unavailable"}}
            if key not in self.docs:
                return 404, {"error": {"code": 404, "message": "not found", "status": "NOT_FOUND"}}
            return 200, {"name": f"{ROOT}{path}", "updateTime": self.versions[key],
                         "fields": {k: fs.encode(v, field=k) for k, v in self.docs[key].items()}}
        if path in (":runQuery", ":runAggregationQuery"):
            q = body.get("structuredAggregationQuery", body)["structuredQuery"]
            where = q.get("where") or {}
            filters = ([where["fieldFilter"]] if "fieldFilter" in where else
                       [f["fieldFilter"] for f in where.get("compositeFilter", {}).get("filters", [])])
            id_from = next((f["value"]["referenceValue"].rsplit("/", 1)[-1] for f in filters
                            if f["field"]["fieldPath"] == "__name__"), "")
            equals = {f["field"]["fieldPath"]: fs.decode(f["value"]) for f in filters
                      if f["field"]["fieldPath"] != "__name__"}
            collection = q["from"][0]["collectionId"]
            rows = [{"document": {"name": f"{ROOT}/{c}/{d}",
                                  "fields": {k: fs.encode(v, field=k) for k, v in fields.items()}}}
                    for (c, d), fields in self.docs.items()
                    if c == collection and d >= id_from
                    and all(fields.get(k) == v for k, v in equals.items())]
            if path == ":runAggregationQuery":
                return 200, [{"result": {"aggregateFields": {"n": {"integerValue": str(len(rows))}}}}]
            return 200, rows
        if path == ":beginTransaction":
            self._tx_counter = getattr(self, "_tx_counter", 0) + 1
            tx = f"tx-{self._tx_counter}"
            self.transactions[tx] = {}
            return 200, {"transaction": tx}
        if path == ":batchGet":
            # The hooks target the monitor-state transaction, not the
            # BookMyShow rate-limit gate's own transaction on worker_runtime.
            gate_only = (not self.hook_gate_transactions
                         and all("/worker_runtime/" in name for name in body["documents"]))
            if self.before_transaction is not None and not gate_only:
                hook, self.before_transaction = self.before_transaction, None
                hook()                       # lands before this transaction reads
            reads = self.transactions.setdefault(body.get("transaction", ""), {})
            rows = []
            for name in body["documents"]:
                key = tuple(name.split("/documents/", 1)[1].split("/"))
                reads[key] = self.versions.get(key)
                if key in self.docs:
                    rows.append({"found": {"name": name, "updateTime": self.versions[key],
                                           "fields": {k: fs.encode(v, field=k) for k, v in self.docs[key].items()}}})
                else:
                    rows.append({"missing": name})
            if self.during_transaction is not None and not gate_only:
                hook, self.during_transaction = self.during_transaction, None
                hook()                       # someone else's write lands mid-transaction
            return 200, rows
        if path == ":rollback":
            self.transactions.pop(body.get("transaction", ""), None)
            return 200, {}
        if path == ":commit":
            tx = body.get("transaction")
            if tx is not None:
                reads = self.transactions.pop(tx, {})
                if any(self.versions.get(key) != version for key, version in reads.items()):
                    return 409, {"error": {"code": 409, "status": "ABORTED",
                                           "message": "Transaction lock timeout / contention"}}
            return self._commit(body)
        raise AssertionError(f"unexpected {method} {path}")

    def _commit(self, body):
        if self.fail_state_writes and any("/monitor_state/" in (w.get("update") or {}).get("name", "")
                                          for w in body["writes"]):
            return 503, {"error": {"code": 503, "message": "unavailable", "status": "UNAVAILABLE"}}
        if self.fail_state_deletes and any("/monitor_state/" in w.get("delete", "") for w in body["writes"]):
            return 503, {"error": {"code": 503, "message": "unavailable", "status": "UNAVAILABLE"}}
        staged = []
        for write in body["writes"]:
            if "delete" in write:
                staged.append((tuple(write["delete"].split("/")[-2:]), None, None))
                continue
            key = tuple(write["update"]["name"].split("/")[-2:])
            self._reject_nested_arrays(write["update"]["fields"])
            pre = write.get("currentDocument")
            if pre is not None:
                if self.before_conditional is not None:
                    hook, self.before_conditional = self.before_conditional, None
                    hook()
                if self.fail_conditional or key[1] in self.fail_for:
                    status = self.fail_conditional or 503
                    return status, {"error": {"code": status, "message": "unavailable", "status": "UNAVAILABLE"}}
                if "updateTime" in pre and self.versions.get(key) != pre["updateTime"]:
                    return 400, {"error": {"code": 400, "status": "FAILED_PRECONDITION",
                                           "message": "the stored version does not match the required base version"}}
                if pre.get("exists") is True and key not in self.docs:
                    return 404, {"error": {"code": 404, "status": "NOT_FOUND", "message": "no entity"}}
            fields = {k: fs.decode(v, field=k) for k, v in write["update"]["fields"].items()}
            mask = (write.get("updateMask") or {}).get("fieldPaths")
            staged.append((key, fields, mask))
        for key, fields, mask in staged:
            if fields is None:
                self.write_raw(*key, None)
            elif mask is None:
                self.write_raw(*key, fields)
            else:
                doc = _deep_copy(self.docs.get(key, {}))
                for field_path in mask:
                    parts = field_path.split(".")
                    source: Any = fields
                    for part in parts:
                        source = source.get(part) if isinstance(source, dict) else None
                    target = doc
                    for part in parts[:-1]:
                        target = target.setdefault(part, {})
                    if source is None:
                        target.pop(parts[-1], None)
                    else:
                        target[parts[-1]] = source
                self.write_raw(*key, doc)
        if self.after_state_commit is not None and any(key[0] == "monitor_state" for key, _, _ in staged):
            hook, self.after_state_commit = self.after_state_commit, None
            hook()
        if self.land_then_fail and any(mask is not None for _, _, mask in staged):
            self.land_then_fail = False
            return 503, {"error": {"code": 503, "message": "connection reset", "status": "UNAVAILABLE"}}
        return 200, {"writeResults": [{} for _ in staged]}

    @staticmethod
    def _reject_nested_arrays(fields):
        def walk(value, inside_array=False):
            if "arrayValue" in value:
                if inside_array:
                    raise AssertionError("INVALID_ARGUMENT: array inside an array")
                for item in value["arrayValue"].get("values") or []:
                    walk(item, True)
            elif "mapValue" in value:
                for item in (value["mapValue"].get("fields") or {}).values():
                    walk(item, False)
        for item in fields.values():
            walk(item)


def _deep_copy(value):
    import copy
    return copy.deepcopy(value)


@pytest.fixture
def firestore(monkeypatch):
    """The worker's own Firestore store (service account: no rules) over the
    versioned fake, installed as the backend every module reads and writes."""
    service = VersionedFirestore()
    client = fs.FirestoreClient("p", lambda: "worker-token", transport=service)
    worker_store = state_mod._FirestoreStore(client, uid=None)
    monkeypatch.setattr(state_mod, "_backend", lambda: worker_store)
    monkeypatch.setattr(state_mod, "_owner_of", {})
    monkeypatch.setattr(fs, "_sleep", lambda _s: None)
    service.store = worker_store
    return service


def _seed(firestore, *monitors: Monitor) -> None:
    firestore.store.save_monitors(list(monitors), mirror=False)


def _doc(firestore, monitor: Monitor) -> dict | None:
    return _deep_copy(firestore.docs.get(("monitors", monitor.id)))


def _found_dolby(firestore, monitor: Monitor, at) -> discovery.DiscoveryReport:
    """One discovery pass in which the listing names the new Dolby event."""
    def listing_provider(slug):
        class Listing:
            def list_movies(self, region_slug):
                from platforms.bookmyshow import BookMyShowProvider
                session = type("S", (), {"get": lambda s, *a, **k: FakeResponse(200, listing(dolby=True))})()
                return BookMyShowProvider(session=session, sleeper=lambda _s: None).list_movies(region_slug)
        return Listing()
    return discover_siblings([monitor], [monitor], {}, at=at, provider_for=listing_provider)


def test_firestore_discovery_writes_only_movie_variants_with_a_version_precondition(firestore, at):
    allu = watch(at)
    _seed(firestore, allu)
    before = _doc(firestore, allu)
    firestore.calls.clear()
    report = _found_dolby(firestore, allu, at)
    assert report.updated == {allu.id: [(DOLBY, "Dolby Cinema")]}
    commits = [body for call, body in firestore.calls if call == "POST :commit"]
    assert len(commits) == 1
    write = commits[0]["writes"][0]
    assert write["updateMask"] == {"fieldPaths": ["movie.variants"]}
    assert set(write["currentDocument"]) == {"updateTime"}
    assert set(write["update"]["fields"]) == {"movie"}
    assert set(write["update"]["fields"]["movie"]["mapValue"]["fields"]) == {"variants"}
    after = _doc(firestore, allu)
    assert after["movie"]["variants"] == [list(p) for p in (*KNOWN, (DOLBY, "Dolby Cinema"))]
    after["movie"]["variants"] = before["movie"]["variants"]
    assert after == before                                   # every other field byte-identical
    assert allu.movie.variant_codes[-1] == DOLBY             # this tick sweeps it


def test_12_a_concurrent_stop_is_preserved(firestore, at):
    allu = watch(at)
    _seed(firestore, allu)
    stale = Monitor.from_dict(allu.to_dict())                # what the tick read: ACTIVE

    def app_stops():
        doc = _doc(firestore, allu)
        doc["status"], doc["stopped_at"] = MonitorStatus.STOPPED.value, at.isoformat()
        firestore.write_raw("monitors", allu.id, doc)

    firestore.before_conditional = app_stops
    report = _found_dolby(firestore, stale, at)
    doc = _doc(firestore, allu)
    assert doc["status"] == "STOPPED"                        # the stop stands
    assert DOLBY not in [c for c, _ in doc["movie"]["variants"]]   # nothing written to it
    assert report.withdrawn == {allu.id: "not_running"} and report.updated == {}


def test_12_without_the_fix_the_stale_whole_document_write_undid_the_stop(firestore, at):
    """Evidence for the root cause: the old path (``save_monitors`` with the
    tick's copy) puts ACTIVE back over a stop made during the tick."""
    allu = watch(at)
    _seed(firestore, allu)
    stale = Monitor.from_dict(allu.to_dict())
    doc = _doc(firestore, allu)
    doc["status"] = MonitorStatus.STOPPED.value
    firestore.write_raw("monitors", allu.id, doc)            # the app stops it
    stale.movie = replace(stale.movie, variants=(*stale.movie.variants, (DOLBY, "Dolby Cinema")))
    firestore.store.save_monitors([stale], mirror=False, changed=[stale])
    assert _doc(firestore, allu)["status"] == "ACTIVE"       # the bug this change removes


def test_13_a_concurrent_expiry_change_is_preserved_and_the_event_still_stored(firestore, at):
    allu = watch(at)
    _seed(firestore, allu)
    stale = Monitor.from_dict(allu.to_dict())
    extended = (at + timedelta(days=5)).isoformat()

    def app_extends():
        doc = _doc(firestore, allu)
        doc["monitor_until"] = extended
        firestore.write_raw("monitors", allu.id, doc)

    firestore.before_conditional = app_extends
    report = _found_dolby(firestore, stale, at)
    doc = _doc(firestore, allu)
    assert doc["monitor_until"] == extended                  # the extension stands
    assert DOLBY in [c for c, _ in doc["movie"]["variants"]]  # re-read, re-merged, stored
    assert report.updated == {allu.id: [(DOLBY, "Dolby Cinema")]}
    conditional = [b for c, b in firestore.calls if c == "POST :commit" and "currentDocument" in b["writes"][0]]
    assert len(conditional) == 2                             # refused once, then based on the new version


@pytest.mark.parametrize("when", ["before-read", "between-read-and-write"])
def test_14_a_concurrent_deletion_is_not_undone(firestore, at, when):
    allu = watch(at)
    _seed(firestore, allu)
    stale = Monitor.from_dict(allu.to_dict())
    if when == "before-read":
        firestore.write_raw("monitors", allu.id, None)
    else:
        firestore.before_conditional = lambda: firestore.write_raw("monitors", allu.id, None)
    report = _found_dolby(firestore, stale, at)
    assert ("monitors", allu.id) not in firestore.docs       # never recreated
    assert report.withdrawn == {allu.id: "missing"}


def test_14_a_deleted_monitor_is_not_checked_or_recorded_in_the_same_tick(firestore, monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu = watch(at)
    _seed(firestore, allu)
    firestore.before_conditional = lambda: firestore.write_raw("monitors", allu.id, None)
    sent: list = []
    report = tick(at, sent)
    assert report.discovery.withdrawn == {allu.id: "missing"}
    assert report.checked == [] and sent == []
    assert not [k for k in firestore.docs if k[1] == allu.id]   # no monitor, no state document


def test_15_alert_history_state_and_unrelated_fields_are_untouched(firestore, monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    allu, prasads = watch(at), watch(at, PRASADS_PCX, interval=10, owner="uid-b")
    _seed(firestore, allu, prasads)
    tick(at)                                                  # state documents exist now
    firestore.write_raw("history", "h-earlier", {"owner_uid": ALLU_OWNER, "monitor_id": allu.id,
                                                 "kind": "TICKETS_LIVE", "message": "an earlier alert"})
    snapshot = {k: _deep_copy(v) for k, v in firestore.docs.items()}
    bms.publish_dolby()
    stale = [Monitor.from_dict(m.to_dict()) for m in (allu, prasads)]
    report = discover_siblings(stale, stale, load_state(), at=at + timedelta(minutes=5))
    assert set(report.updated) == {allu.id, prasads.id}
    for key, before in snapshot.items():
        after = _deep_copy(firestore.docs[key])
        if key[0] == "monitors":
            assert [c for c, _ in after["movie"]["variants"]][-1] == DOLBY
            after["movie"]["variants"] = before["movie"]["variants"]
        assert after == before, key                           # history, state, everything else


def test_10_firestore_save_failure_leaves_discovery_retryable(firestore, monkeypatch, at):
    allu = watch(at)
    _seed(firestore, allu)
    stale_clock = {"bookmyshow:hyderabad": {"at": (at - timedelta(minutes=20)).isoformat(), "ok": True}}
    store.save_discovery(stale_clock, mirror=False)
    firestore.fail_conditional = 503                         # retried by the client, then raised
    report = _found_dolby(firestore, Monitor.from_dict(allu.to_dict()), at)
    assert report.listed == ["hyderabad"] and allu.id in report.save_failed
    after = store.load_discovery()
    assert after["bookmyshow:hyderabad"] == stale_clock["bookmyshow:hyderabad"]   # not counted as fresh
    assert allu.id in pending_records()                      # kept as private pending work
    assert DOLBY not in [c for c, _ in _doc(firestore, allu)["movie"]["variants"]]
    fresh, _ = is_fresh("bookmyshow:hyderabad", store.load_discovery(), at + timedelta(minutes=5),
                        ttl=EXPEDITED_TTL)
    assert not fresh                                         # the next due check lists again
    firestore.fail_conditional = 0
    report = _found_dolby(firestore, Monitor.from_dict(allu.to_dict()), at + timedelta(minutes=5))
    assert report.retried == {allu.id: [(DOLBY, "Dolby Cinema")]}  # the pending work, stored first
    assert store.load_discovery()["bookmyshow:hyderabad"]["ok"] is True
    assert pending_records() == {}


def test_firestore_end_to_end_one_alert_and_one_history_row(firestore, monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    allu, prasads = watch(at), watch(at, PRASADS_PCX, interval=10, owner="uid-b")
    _seed(firestore, allu, prasads)
    sent: list = []
    for step in range(5):
        tick(at + timedelta(minutes=5 * step), sent)
        if step == 0:
            bms.publish_dolby()
    assert [(m, minutes(at, w)) for w, m, _ in sent] == [(allu.id, 5)]
    live = [d for (c, _), d in firestore.docs.items() if c == "history" and d.get("kind") == "TICKETS_LIVE"]
    assert len(live) == 1 and live[0].get("monitor_id") == allu.id
    doc = _doc(firestore, allu)
    assert doc["status"] == "ACTIVE" and doc["interval_minutes"] == 5
    assert load_history()                                    # readable through the store


# ══════════════════════════════════════════════════════════════════════════
# Blocker 1 · every re-read after a conflict is judged afresh
# ══════════════════════════════════════════════════════════════════════════
from config.timezone import to_iso  # noqa: E402


def _edit(firestore, monitor: Monitor, edit: str, at) -> None:
    """One concurrent app edit, made between discovery's read and its write."""
    if edit == "delete":
        firestore.write_raw("monitors", monitor.id, None)
        firestore.write_raw("monitor_state", monitor.id, None)
        return
    doc = _doc(firestore, monitor)
    if edit == "shorten-expiry":
        doc["monitor_until"] = to_iso(at - timedelta(seconds=1))      # already over at the tick
    elif edit == "stop":
        doc["status"] = MonitorStatus.STOPPED.value
    elif edit == "other-movie":
        doc["movie"]["event_code"] = "ET00514163"
    elif edit == "other-venue":
        doc["targets"][0]["venue_code"] = "AMBH"
    elif edit == "other-format":
        doc["targets"][0]["fmt"] = "Dolby Cinema 2D"
    elif edit == "other-region":
        doc["movie"]["region_slug"], doc["movie"]["region_code"] = "bengaluru", "BANG"
    elif edit == "unrelated":
        doc["notify_email"] = "new-address@example.com"
        doc["monitor_until"] = to_iso(at + timedelta(days=4))       # extended: still eligible
    else:
        raise AssertionError(edit)
    firestore.write_raw("monitors", monitor.id, doc)


@pytest.mark.parametrize("edit", ["shorten-expiry", "other-movie", "other-venue", "other-format",
                                  "other-region", "stop", "delete"])
def test_b1_an_edit_racing_the_save_withdraws_the_watch_and_nothing_is_applied_or_alerted(
        firestore, monkeypatch, at, edit):
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu = watch(at)
    _seed(firestore, allu)
    firestore.before_conditional = lambda: _edit(firestore, allu, edit, at)
    sent: list = []
    report = tick(at, sent)
    expected = {"delete": "missing", "stop": "not_running"}.get(edit, "ineligible")
    assert report.discovery.withdrawn == {allu.id: expected}
    assert report.checked == [] and sent == [] and report.fetches == 0      # never evaluated
    doc = _doc(firestore, allu)
    if edit == "delete":
        assert doc is None and ("monitor_state", allu.id) not in firestore.docs
    else:
        assert DOLBY not in [c for c, _ in doc["movie"]["variants"]]        # old discovery not applied
        assert ("monitor_state", allu.id) not in firestore.docs
    conditional = [b for c, b in firestore.calls if c == "POST :commit" and "currentDocument" in b["writes"][0]]
    assert len(conditional) == 1                                            # refused, re-read, judged: done


def test_b1_an_unrelated_racing_edit_is_kept_and_the_watch_is_stored_evaluated_and_alerted(
        firestore, monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu = watch(at)
    _seed(firestore, allu)
    firestore.before_conditional = lambda: _edit(firestore, allu, "unrelated", at)
    sent: list = []
    report = tick(at, sent)
    doc = _doc(firestore, allu)
    assert doc["notify_email"] == "new-address@example.com"                 # the edit stands
    assert doc["monitor_until"] == to_iso(at + timedelta(days=4))
    assert DOLBY in [c for c, _ in doc["movie"]["variants"]]
    assert report.checked == [allu.id] and [c.kind.value for _, _, c in sent] == ["TICKETS_LIVE"]


def test_b1_the_check_is_applied_to_the_read_that_the_write_is_conditioned_on(firestore, at):
    """Storage level: a document already expired, changed or of unknown shape
    is never written, even with no conflict at all."""
    allu = watch(at)
    _seed(firestore, allu)
    identity = discovery.watch_identity(allu)
    add = lambda current: (*current, (DOLBY, "Dolby Cinema"))  # noqa: E731
    assert state_mod.update_monitor_variants(
        allu.id, add, check=discovery.still_the_watch(identity, allu.monitor_until)).outcome == "ineligible"
    doc = _doc(firestore, allu)
    doc["surprise"] = "x"
    firestore.write_raw("monitors", allu.id, doc)
    result = state_mod.update_monitor_variants(allu.id, add, check=discovery.still_the_watch(identity, at))
    assert result.outcome == "ineligible" and "unknown" in result.reason
    assert DOLBY not in [c for c, _ in _doc(firestore, allu)["movie"]["variants"]]


# ══════════════════════════════════════════════════════════════════════════
# Blocker 2 · a deleted monitor's carried state is never written back
# ══════════════════════════════════════════════════════════════════════════
def test_b2_a_deleted_monitor_s_dirty_carry_is_dropped_and_nothing_is_recreated(firestore, monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu, prasads = watch(at), watch(at, PRASADS_PCX, interval=10, owner="uid-b")
    _seed(firestore, allu, prasads)
    unresolved = lambda t: {t.key: TargetState(availability=Availability.SHOW_NOT_AVAILABLE)}  # noqa: E731
    state_mod.save_state({
        allu.id: MonitorState(last_check_at=at - timedelta(minutes=5), targets=unresolved(ALLU_DOLBY)),
        prasads.id: MonitorState(last_check_at=at - timedelta(minutes=10), targets=unresolved(PRASADS_PCX)),
    }, mirror=False)
    loaded = load_state()
    # Both records changed by an earlier tick that could not save them.
    carry = {mid: ms for mid, ms in loaded.items()}
    for ms in carry.values():
        ms.check_count += 7
    assert all(ms.is_dirty() for ms in carry.values())
    prasads_expected = carry[prasads.id].check_count + 1                    # carried + this check
    firestore.before_conditional = lambda: _edit(firestore, allu, "delete", at)
    report = tick(at, carry=carry)
    assert report.discovery.withdrawn[allu.id] == "missing"
    assert ("monitors", allu.id) not in firestore.docs
    assert ("monitor_state", allu.id) not in firestore.docs                 # not recreated
    assert allu.id not in carry                                             # and never will be
    assert report.checked == [prasads.id]
    kept = firestore.docs[("monitor_state", prasads.id)]
    assert kept["check_count"] == prasads_expected                          # still-valid carry kept
    tick(at + timedelta(minutes=5), carry=carry)                            # a later tick: still absent
    assert ("monitor_state", allu.id) not in firestore.docs


# ══════════════════════════════════════════════════════════════════════════
# Blocker 3 · a failed save is durable, per-watch, first-in-line work
# ══════════════════════════════════════════════════════════════════════════
def _catalogue_sync_at(monkeypatch, when) -> None:
    """A catalogue sync of the city at ``when`` that does not know Dolby."""
    from monitor import catalogue

    monkeypatch.setattr(catalogue, "now_ist", lambda: when)
    catalogue._record_sync("hyderabad", catalogue.SyncStatus.OK, "", 44, mirror=False)


def test_b3_a_newer_catalogue_sync_cannot_postpone_a_failed_save(firestore, monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    _seed(firestore, allu)
    sent: list = []
    tick(at, sent)
    bms.publish_dolby()
    firestore.fail_conditional = 503
    report = tick(at + timedelta(minutes=5), sent)
    assert allu.id in report.discovery.save_failed and sent == []
    _catalogue_sync_at(monkeypatch, at + timedelta(minutes=6))             # newer than any listing
    firestore.fail_conditional = 0
    bms.tick_counts()
    report = tick(at + timedelta(minutes=10), sent)
    listings, requests = bms.tick_counts()
    assert report.discovery.retried == {allu.id: [(DOLBY, "Dolby Cinema")]}
    # The catalogue sync's listing no longer stands in for the expedited
    # watch's own five-minute re-listing (it stores no siblings): the city is
    # re-listed, and the stored work lands without being stored twice.
    assert listings == 1
    assert DOLBY in requests and [minutes(at, w) for w, _, _ in sent] == [10]   # +10, not +15
    assert pending_records() == {}


def test_b3_partial_success_keeps_the_failed_watch_s_work_and_restores_the_shared_read(
        firestore, monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    allu, prasads = watch(at), watch(at, PRASADS_PCX, interval=10, owner="uid-b")
    _seed(firestore, allu, prasads)
    sent: list = []
    tick(at, sent)                                                          # both, shared
    bms.publish_dolby()
    firestore.fail_for = {prasads.id}
    report = tick(at + timedelta(minutes=5), sent)                          # ALLU only
    assert report.discovery.updated == {allu.id: [(DOLBY, "Dolby Cinema")]}
    assert prasads.id in report.discovery.save_failed
    assert [(m, minutes(at, w)) for w, m, _ in sent] == [(allu.id, 5)]
    assert list(pending_records()) == [prasads.id]                                    # per watch, durable
    report = tick(at + timedelta(minutes=10), sent)                         # still failing: known checks go on
    assert sorted(report.checked) == sorted([allu.id, prasads.id]) and prasads.id in report.discovery.save_failed
    assert report.fetches == 2                                              # keys differ while unsaved
    assert DOLBY not in [c for c, _ in _doc(firestore, prasads)["movie"]["variants"]]
    firestore.fail_for = set()
    report = tick(at + timedelta(minutes=15), sent)                         # ALLU only, ALLU resolved
    assert report.discovery.retried == {prasads.id: [(DOLBY, "Dolby Cinema")]}
    assert prasads.id not in report.checked                                 # stored, not checked early
    report = tick(at + timedelta(minutes=20), sent)                         # the next shared boundary
    assert sorted(report.checked) == sorted([allu.id, prasads.id])
    assert report.fetches == 1 and report.sharing.shared_fetches == 1       # PR #12 sharing restored
    assert pending_records() == {}
    assert len(sent) == 1                                                   # ALLU's one alert only


def test_b3_pending_work_survives_a_segment_handover(firestore, monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    _seed(firestore, allu)
    sent: list = []
    tick(at, sent)
    bms.publish_dolby()
    firestore.fail_conditional = 503
    tick(at + timedelta(minutes=5), sent)
    # What the next segment starts from is what the store holds (private,
    # in Firestore) — not anything in this process's memory.
    assert pending_codes(allu.id) == [(DOLBY, "Dolby Cinema")]
    firestore.fail_conditional = 0
    state_mod.invalidate_cache()
    report = tick(at + timedelta(minutes=10), sent)
    assert report.discovery.retried == {allu.id: [(DOLBY, "Dolby Cinema")]}
    assert [minutes(at, w) for w, _, _ in sent] == [10]


def test_b3_a_pending_record_that_cannot_be_written_is_recovered_by_relisting(firestore, monkeypatch, at):
    """Both the sibling save and the pending-work write fail. The city's
    listing time was not advanced, so the next due tick lists it again and
    finds the event anew."""
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    _seed(firestore, allu)
    sent: list = []
    tick(at, sent)
    bms.publish_dolby()
    firestore.fail_conditional = 503

    def unwritable(_pending):
        raise fs.FirestoreError("Firestore unreachable (ConnectionError)")

    real_save = discovery._save_pending
    monkeypatch.setattr(discovery, "_save_pending", unwritable)
    tick(at + timedelta(minutes=5), sent)
    monkeypatch.setattr(discovery, "_save_pending", real_save)
    assert pending_records() == {}                                          # nothing was kept
    firestore.fail_conditional = 0
    bms.tick_counts()
    report = tick(at + timedelta(minutes=10), sent)
    assert report.discovery.listed == ["hyderabad"] and bms.tick_counts()[0] == 1
    assert report.discovery.updated == {allu.id: [(DOLBY, "Dolby Cinema")]}
    assert [minutes(at, w) for w, _, _ in sent] == [10]


@pytest.mark.parametrize("change", ["stop", "delete", "expire", "redefine"])
def test_b3_pending_work_for_a_stopped_deleted_expired_or_changed_watch_is_discarded(
        firestore, monkeypatch, at, change):
    """Pending work is processed on ticks where something is due — here
    Prasads, which keeps running. (With nothing else running no tick is due,
    the record is inert — never applied — and the segment ends.)"""
    bms = BookMyShow(monkeypatch)
    allu, prasads = watch(at), watch(at, PRASADS_PCX, interval=10, owner="uid-b")
    _seed(firestore, allu, prasads)
    firestore.fail_for = {allu.id}
    sent: list = []
    tick(at, sent)
    bms.publish_dolby()
    tick(at + timedelta(minutes=5), sent)
    assert allu.id in pending_records()
    firestore.fail_for = set()
    when = at + timedelta(minutes=10)
    if change == "expire":
        doc = _doc(firestore, allu)
        doc["monitor_until"] = to_iso(when - timedelta(minutes=1))
        firestore.write_raw("monitors", allu.id, doc)
    elif change == "redefine":
        _edit(firestore, allu, "other-venue", at)
    else:
        _edit(firestore, allu, {"stop": "stop", "delete": "delete"}[change], at)
    report = tick(when, sent)
    assert allu.id in report.discovery.discarded                            # dropped, never applied
    assert allu.id not in report.discovery.retried
    assert pending_records() == {}
    assert [m for _, m, _ in sent] == []
    doc = _doc(firestore, allu)
    if change == "redefine":
        # Now a different watch (AMB): checked as what it is now. Whatever it
        # learns comes from this tick's own listing of its current definition.
        assert allu.id in report.checked
        assert report.discovery.updated.get(allu.id, []) in ([], [(DOLBY, "Dolby Cinema")])
    else:
        assert allu.id not in report.checked
        if doc is not None:
            assert DOLBY not in [c for c, _ in doc["movie"]["variants"]]


def test_b3_a_retry_of_work_that_had_actually_landed_adds_nothing_twice(firestore, monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    _seed(firestore, allu)
    sent: list = []
    tick(at, sent)
    bms.publish_dolby()
    # The write lands, its answer is lost: the retry is refused as a conflict,
    # re-reads, finds the event already there and stores nothing twice.
    firestore.land_then_fail = True
    report = tick(at + timedelta(minutes=5), sent)
    assert report.discovery.updated == {allu.id: [(DOLBY, "Dolby Cinema")]} and not report.discovery.save_failed
    # A pending record for work that is already stored (a lost answer on an
    # earlier tick) is retried harmlessly.
    discovery._save_pending({allu.id: {"region": "bookmyshow:hyderabad",
                                       "codes": [{"code": DOLBY, "label": "Dolby Cinema"}],
                                       "identity": discovery.watch_identity(allu),
                                       "at": to_iso(at)}})
    tick(at + timedelta(minutes=10), sent)
    codes = [c for c, _ in _doc(firestore, allu)["movie"]["variants"]]
    assert codes.count(DOLBY) == 1 and len(codes) == len(set(codes))
    assert [minutes(at, w) for w, _, _ in sent] == [5]                       # one alert


# ══════════════════════════════════════════════════════════════════════════
# Blocker 4 · only a naturally due check of the exact watch is expedited
# ══════════════════════════════════════════════════════════════════════════
def test_b4_an_early_forced_check_runs_but_is_not_expedited(monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    upsert_monitor(allu, mirror=False)
    sent: list = []
    tick(at, sent)
    bms.publish_dolby()
    bms.tick_counts()
    early = at + timedelta(minutes=4)                 # 60 s before due: outside the 30 s tolerance
    report = tick(early, sent, force=True, monitor_id=allu.id)
    listings, _ = bms.tick_counts()
    assert report.checked == [allu.id]                # Check now still checks
    assert report.discovery.expedited == [] and listings == 0   # but on the quarter-hour policy
    natural = at + timedelta(minutes=9)               # its own next due time
    report = tick(natural, sent)
    assert report.discovery.expedited == ["hyderabad"] and bms.tick_counts()[0] == 1
    assert [minutes(at, w) for w, _, _ in sent] == [9]


def test_b4_a_forced_check_at_the_natural_due_time_may_be_expedited(monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    upsert_monitor(allu, mirror=False)
    tick(at)
    bms.publish_dolby()
    report = tick(at + timedelta(minutes=5), force=True, monitor_id=allu.id)
    assert report.discovery.expedited == ["hyderabad"]
    assert allu_state(allu.id) is Availability.AVAILABLE


@pytest.mark.parametrize("who", ["other-id", "other-owner"])
def test_b4_a_second_identical_watch_by_id_or_owner_is_not_expedited(monkeypatch, at, who):
    bms = BookMyShow(monkeypatch)
    twin = (watch(at, monitor_id="d44a3e4b0004", owner=ALLU_OWNER) if who == "other-id"
            else watch(at, monitor_id=ALLU_ID, owner="uid-someone-else"))
    upsert_monitor(twin, mirror=False)
    tick(at)
    bms.publish_dolby()
    report = tick(at + timedelta(minutes=5))
    assert report.discovery.expedited == [] and not report.discovery.listed      # quarter hour


def test_b2_when_the_tick_s_state_save_fails_the_deleted_id_is_not_parked_in_carry(firestore, monkeypatch, at):
    """The end-of-tick save fails, so the tick parks its unsaved records in
    ``carry`` for the next tick. The deleted monitor's record must not be
    among them; the other monitor's must."""
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu, prasads = watch(at), watch(at, PRASADS_PCX, interval=10, owner="uid-b")
    _seed(firestore, allu, prasads)
    unresolved = lambda t: {t.key: TargetState(availability=Availability.SHOW_NOT_AVAILABLE)}  # noqa: E731
    state_mod.save_state({
        allu.id: MonitorState(last_check_at=at - timedelta(minutes=5), targets=unresolved(ALLU_DOLBY)),
        prasads.id: MonitorState(last_check_at=at - timedelta(minutes=10), targets=unresolved(PRASADS_PCX)),
    }, mirror=False)
    carry = dict(load_state())
    for ms in carry.values():
        ms.check_count += 7
    firestore.before_conditional = lambda: _edit(firestore, allu, "delete", at)
    firestore.fail_state_writes = True
    with pytest.raises(fs.FirestoreError):
        tick(at, carry=carry)
    assert allu.id not in carry and prasads.id in carry                     # parked: only the live one
    firestore.fail_state_writes = False
    tick(at + timedelta(minutes=5), carry=carry)
    assert ("monitor_state", allu.id) not in firestore.docs
    assert ("monitor_state", prasads.id) in firestore.docs


# ══════════════════════════════════════════════════════════════════════════
# Review 2 · blocker 1 — nothing stale is checked, recorded or alerted
# ══════════════════════════════════════════════════════════════════════════
def _two_with_state(firestore, at):
    allu, prasads = watch(at), watch(at, PRASADS_PCX, interval=10, owner="uid-b")
    _seed(firestore, allu, prasads)
    unresolved = lambda t: {t.key: TargetState(availability=Availability.SHOW_NOT_AVAILABLE)}  # noqa: E731
    state_mod.save_state({
        allu.id: MonitorState(last_check_at=at - timedelta(minutes=5), targets=unresolved(ALLU_DOLBY)),
        prasads.id: MonitorState(last_check_at=at - timedelta(minutes=10), targets=unresolved(PRASADS_PCX)),
    }, mirror=False)
    return allu, prasads


@pytest.mark.parametrize("save", ["state-save-succeeds", "state-save-fails"])
def test_r1_a_monitor_deleted_while_its_showtimes_request_is_in_flight_is_not_accepted(
        firestore, monkeypatch, at, save):
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu, prasads = _two_with_state(firestore, at)
    # Dolby is already stored, so no discovery write happens: the deletion is
    # caught only by the re-read after the request.
    for m in (allu, prasads):
        doc = _doc(firestore, m)
        doc["movie"]["variants"].append([DOLBY, "Dolby Cinema"])
        firestore.write_raw("monitors", m.id, doc)
    carry = dict(load_state())
    for ms in carry.values():
        ms.check_count += 7
    bms.on_request = lambda: _edit(firestore, allu, "delete", at)
    firestore.fail_state_writes = save == "state-save-fails"
    sent: list = []
    if save == "state-save-fails":
        with pytest.raises(fs.FirestoreError):
            tick(at, sent, carry=carry)
    else:
        report = tick(at, sent, carry=carry)
        assert report.withheld == {allu.id: "missing"} and allu.id in report.gone
        assert report.checked == [prasads.id]
    assert sent == []                                                    # no alert for the deleted one
    assert allu.id not in carry                                          # never parked or carried
    assert ("monitor_state", allu.id) not in firestore.docs              # never recreated
    firestore.fail_state_writes = False
    tick(at + timedelta(minutes=10), sent, carry=carry)
    assert ("monitors", allu.id) not in firestore.docs
    assert ("monitor_state", allu.id) not in firestore.docs
    assert firestore.docs[("monitor_state", prasads.id)]["check_count"] >= 8


@pytest.mark.parametrize("edit", ["stop", "shorten-expiry", "other-venue"])
def test_r1_a_monitor_stopped_expired_or_changed_in_flight_is_not_accepted(firestore, monkeypatch, at, edit):
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu = watch(at)
    _seed(firestore, allu)
    doc = _doc(firestore, allu)
    doc["movie"]["variants"].append([DOLBY, "Dolby Cinema"])
    firestore.write_raw("monitors", allu.id, doc)
    bms.on_request = lambda: _edit(firestore, allu, edit, at)
    sent: list = []
    report = tick(at, sent)
    assert report.withheld == {allu.id: {"stop": "not_running", "shorten-expiry": "not_running"}.get(edit, "changed")}
    assert report.checked == [] and sent == []
    assert ("monitor_state", allu.id) not in firestore.docs
    assert not [d for (c, _), d in firestore.docs.items() if c == "history"]


def test_r1_a_terminal_503_on_the_re_read_leaves_the_monitor_unverified_and_unaccepted(firestore, monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu = watch(at)
    _seed(firestore, allu)
    doc = _doc(firestore, allu)
    doc["movie"]["variants"].append([DOLBY, "Dolby Cinema"])
    firestore.write_raw("monitors", allu.id, doc)
    firestore.fail_get = {allu.id}                                       # every retry: 503
    sent: list = []
    report = tick(at, sent)
    assert report.withheld == {allu.id: "unverified"} and report.checked == [] and sent == []
    assert ("monitor_state", allu.id) not in firestore.docs
    firestore.fail_get = set()
    report = tick(at + timedelta(seconds=30), sent)                      # still due: checked now
    assert report.checked == [allu.id] and [c.kind.value for _, _, c in sent] == ["TICKETS_LIVE"]


@pytest.mark.parametrize("when", ["before-the-transaction-reads", "inside-the-transaction"])
def test_r1_a_deletion_just_before_the_alert_is_recorded_stops_the_alert(firestore, monkeypatch, at, when):
    """The re-read passed; the monitor is deleted before the write-ahead mark
    lands. The guarded save refuses the record (no state document is
    created) and the alert is never sent."""
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu = watch(at)
    _seed(firestore, allu)
    doc = _doc(firestore, allu)
    doc["movie"]["variants"].append([DOLBY, "Dolby Cinema"])
    firestore.write_raw("monitors", allu.id, doc)
    delete = lambda: _edit(firestore, allu, "delete", at)  # noqa: E731
    if when == "before-the-transaction-reads":
        firestore.before_transaction = delete
    else:
        firestore.during_transaction = delete                           # commit is ABORTED, then re-read
    sent: list = []
    report = tick(at, sent)
    assert sent == [] and report.emails_sent == 0
    assert allu.id in report.gone
    assert ("monitor_state", allu.id) not in firestore.docs
    assert not [d for (c, _), d in firestore.docs.items() if c == "history" and d.get("kind") == "TICKETS_LIVE"]


def test_r1_the_guarded_save_writes_a_live_monitor_s_state_with_its_own_owner(firestore, at):
    allu = watch(at)
    _seed(firestore, allu)
    refused = state_mod.save_state({allu.id: MonitorState(check_count=3),
                                    "a0a0a0a0a0a0": MonitorState(check_count=9)}, mirror=False)
    assert refused == {"a0a0a0a0a0a0": "missing"}
    assert firestore.docs[("monitor_state", allu.id)]["owner_uid"] == ALLU_OWNER
    assert ("monitor_state", "a0a0a0a0a0a0") not in firestore.docs


# ══════════════════════════════════════════════════════════════════════════
# Review 2 · blocker 2 — pending work is private, valid and never bypassed
# ══════════════════════════════════════════════════════════════════════════
def test_r2_pending_work_lives_only_in_the_private_firestore_document_as_valid_values(firestore, monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    _seed(firestore, allu)
    tick(at)
    bms.publish_dolby()
    firestore.fail_conditional = 503
    tick(at + timedelta(minutes=5))
    stored = firestore.docs[("worker_runtime", "discovery_pending")]["records"][allu.id]
    assert stored["codes"] == [{"code": DOLBY, "label": "Dolby Cinema"}]   # maps: no array in an array
    assert discovery.PENDING_KEY not in store.load_discovery()
    assert allu.id not in store.DISCOVERY_FILE.read_text()               # nothing about it is public
    commits = [b for c, b in firestore.calls if c == "POST :commit"
               and any("discovery_pending" in (w.get("update") or {}).get("name", "") for w in b["writes"])]
    assert commits                                                       # written through the fake's
                                                                         # nested-array check


def test_r2_an_unreadable_pending_document_forces_relisting_and_is_never_overwritten(firestore, monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    allu, prasads = watch(at), watch(at, PRASADS_PCX, interval=10, owner="uid-b")
    _seed(firestore, allu, prasads)
    tick(at)                                                             # city listed at T
    other_work = {prasads.id: {"region": "bookmyshow:hyderabad", "codes": [{"code": "ET00599902", "label": "X"}],
                               "identity": discovery.watch_identity(prasads), "at": to_iso(at)}}
    firestore.write_raw("worker_runtime", "discovery_pending", {"records": other_work})
    firestore.fail_get = {"discovery_pending"}
    bms.publish_dolby()
    firestore.fail_conditional = 503                                     # ALLU's save fails too
    bms.tick_counts()
    # ALLU was checked at T, so at T+2 it is not due: force it. The city was
    # listed two minutes ago — fresh by any TTL — but with pending work
    # unreadable that listing time is not trusted.
    report = tick(at + timedelta(minutes=2), force=True, monitor_id=allu.id)
    assert report.discovery.listed == ["hyderabad"]
    assert firestore.docs[("worker_runtime", "discovery_pending")]["records"] == other_work   # untouched


# ══════════════════════════════════════════════════════════════════════════
# Review 2 · blocker 4 — the worker's failure back-off is its own
# ══════════════════════════════════════════════════════════════════════════
def test_r4_a_catalogue_sync_five_seconds_after_a_worker_failure_does_not_shorten_the_backoff(monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    upsert_monitor(allu, mirror=False)
    bms.listing_error = PlatformBlocked("HTTP 403 (refused)")
    report = tick(at)
    assert report.discovery.failed
    bms.listing_error = None
    _catalogue_sync_at(monkeypatch, at + timedelta(seconds=5))           # someone else lists the city
    clock = store.load_discovery()
    for offset in (timedelta(minutes=4, seconds=30), timedelta(minutes=4, seconds=40),
                   timedelta(minutes=4, seconds=59)):
        fresh, why = is_fresh("bookmyshow:hyderabad", clock, at + offset, ttl=EXPEDITED_TTL)
        assert fresh and "failed" in why                                 # still inside the back-off
    fresh, _ = is_fresh("bookmyshow:hyderabad", clock, at + DISCOVERY_RETRY, ttl=EXPEDITED_TTL)
    assert not fresh
    bms.tick_counts()
    report = tick(at + timedelta(minutes=4, seconds=40), force=True, monitor_id=allu.id)
    assert bms.tick_counts()[0] == 0 and "retry in" in report.discovery.skipped[0]
    report = tick(at + DISCOVERY_RETRY + timedelta(minutes=4, seconds=40))
    assert report.discovery.listed == ["hyderabad"]


# ══════════════════════════════════════════════════════════════════════════
# Review 2 · blocker 5 — the identity is private, validated, fail-closed
# ══════════════════════════════════════════════════════════════════════════
@pytest.mark.parametrize("config,ok", [
    ({"monitor_id": ALLU_ID, "owner_uid": ALLU_OWNER}, True),
    (None, False),                                                       # missing
    ({"monitor_id": ALLU_ID}, False),                                    # incomplete
    ({"owner_uid": ALLU_OWNER}, False),
    ({"monitor_id": ALLU_ID, "owner_uid": ""}, False),
    ({"monitor_id": "07e462ba", "owner_uid": ALLU_OWNER}, False),        # a prefix is not an ID
    ({"monitor_id": ALLU_ID.upper(), "owner_uid": ALLU_OWNER}, False),
    ({"monitor_id": 123456789012, "owner_uid": ALLU_OWNER}, False),
    ({"monitor_id": ALLU_ID, "owner_uid": "uid with space"}, False),
    ({"monitor_id": ALLU_ID, "owner_uid": ALLU_OWNER, "enabled": True}, False),   # unknown field
    (["a11d0b1e0001", "uid-allu-test"], False),
])
def test_r5_only_a_complete_valid_private_configuration_names_a_document(capsys, config, ok):
    watches = discovery.expedited_watches(loader=lambda name: config)
    assert bound_to_a_document(watches) is ok
    if ok:
        assert (watches[0].monitor_id, watches[0].owner_uid) == (ALLU_ID, ALLU_OWNER)
    else:
        assert watches == (BY_CONTENT,)                                  # the watch itself, never nothing
    out = capsys.readouterr().out
    assert ALLU_ID not in out and ALLU_OWNER not in out                  # values never logged


def test_r5_an_unreadable_configuration_falls_back_to_the_watch_itself(
        firestore, monkeypatch, capsys, at):
    monkeypatch.setattr(discovery, "_load_worker_doc", lambda name: (_ for _ in ()).throw(
        fs.FirestoreError("unavailable", 503, "UNAVAILABLE")) if name == EXPEDITED_CONFIG_DOC else None)
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    _seed(firestore, allu)
    tick(at)
    bms.publish_dolby()
    report = tick(at + timedelta(minutes=5))
    assert report.discovery.expedited == ["hyderabad"] and report.discovery.listed == ["hyderabad"]
    assert report.checked == [allu.id]                                   # the check itself goes on
    assert "could not be read" in capsys.readouterr().out


def test_r5_a_configuration_naming_another_monitor_expedites_nothing_here(monkeypatch, at):
    monkeypatch.setattr(discovery, "_load_worker_doc",
                        lambda name: {"monitor_id": "e5e5e5e5e5e5", "owner_uid": ALLU_OWNER}
                        if name == EXPEDITED_CONFIG_DOC else None)
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    upsert_monitor(allu, mirror=False)
    tick(at)
    bms.publish_dolby()
    report = tick(at + timedelta(minutes=5))
    assert report.discovery.expedited == [] and not report.discovery.listed


def test_r5_the_configuration_is_read_from_the_private_store(firestore, monkeypatch, at):
    """Through the worker's own Firestore store, not a monkeypatch: the
    document ``worker_runtime/expedited_discovery``."""
    monkeypatch.undo()                                                   # drop the bound_watch shortcut
    monkeypatch.setattr(state_mod, "_backend", lambda: firestore.store)
    monkeypatch.setattr(fs, "_sleep", lambda _s: None)
    assert discovery.expedited_watches() == (BY_CONTENT,)                # nothing configured: the watch itself
    firestore.write_raw("worker_runtime", "expedited_discovery", {"monitor_id": ALLU_ID, "owner_uid": ALLU_OWNER})
    (only,) = discovery.expedited_watches()
    assert only.matches(watch(at))[0]


def test_r5_a_signed_in_page_cannot_read_or_write_worker_documents():
    from monitor.state import Scope

    state_mod.set_scope_provider(lambda: Scope("", "uid-page", lambda: "tok", firestore_enabled=False, admin=True))
    try:
        with pytest.raises(PermissionError):
            state_mod.load_worker_doc(EXPEDITED_CONFIG_DOC)
        with pytest.raises(PermissionError):
            state_mod.save_worker_doc("discovery_pending", {"records": {}})
    finally:
        state_mod.set_scope_provider(None)


def test_r5_firestore_errors_and_logs_never_carry_a_document_id(firestore, capsys, at):
    allu = watch(at)
    _seed(firestore, allu)
    firestore.fail_get = {allu.id}
    with pytest.raises(fs.FirestoreError) as raised:
        state_mod.fetch_monitor(allu.id)
    client = firestore.store.client
    with pytest.raises(fs.FirestoreError) as refused:
        client.update_fields("monitors", allu.id, {"movie": {"variants": []}},
                             mask=["movie.variants"], update_time="2000-01-01T00:00:00Z")
    out = capsys.readouterr().out
    assert allu.id not in out and allu.id not in str(raised.value) and allu.id not in str(refused.value)
    assert "[firestore] GET" in out                                      # it did log the failures
    assert fs.redact(f"No document to update: projects/p/databases/(default)/documents/monitors/{allu.id}") \
        == "No document to update: monitors/…"


def test_r5_no_monitor_id_or_owner_is_hard_coded_in_the_worker():
    import re as _re
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    for rel in ("monitor/discovery.py", "monitor/checker.py", "monitor/state.py", "config/firestore.py"):
        text = (root / rel).read_text(encoding="utf-8")
        assert "07e462ba" not in text and "e2c202555929" not in text
        assert not _re.search(r'monitor_id\s*=\s*"[0-9a-f]{12}"', text)
        assert not _re.search(r'owner_uid\s*=\s*"[A-Za-z0-9_-]{6,}"', text)


def test_r5_a_service_message_quoting_a_document_path_is_redacted(capsys):
    """Firestore's own message names the document ("No document to update:
    projects/…/documents/monitors/<id>"). Neither the raised error — which a
    crash handler may print — nor the client's log line may carry the ID."""
    path = f"projects/p/databases/(default)/documents/monitors/{ALLU_ID}"

    def transport(method, url, token, body):
        return 404, {"error": {"code": 404, "status": "NOT_FOUND", "message": f"No document to update: {path}"}}

    client = fs.FirestoreClient("p", lambda: "token", transport=transport)
    with pytest.raises(fs.FirestoreError) as raised:
        client.commit([("monitors", ALLU_ID, {"status": "ACTIVE"})])
    out = capsys.readouterr().out
    assert ALLU_ID not in str(raised.value) and ALLU_ID not in out
    assert str(raised.value) == "No document to update: monitors/…"
    assert raised.value.reason == "NOT_FOUND"


# ══════════════════════════════════════════════════════════════════════════
# Review 3 · blocker 1 — the alert lifecycle
# ══════════════════════════════════════════════════════════════════════════
class Elapsed:
    """A monotonic clock a test advances: time passing *during* a tick."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _dolby_already_stored(firestore, *monitors):
    for m in monitors:
        doc = _doc(firestore, m)
        doc["movie"]["variants"].append([DOLBY, "Dolby Cinema"])
        firestore.write_raw("monitors", m.id, doc)


def test_q1_a_monitor_that_expires_during_its_showtimes_request_is_not_alerted(firestore, monkeypatch, at):
    elapsed = Elapsed()
    monkeypatch.setattr(checker, "_monotonic", elapsed)
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu = watch(at)
    allu.monitor_until = at + timedelta(seconds=10)                       # expires 10 s into the tick
    _seed(firestore, allu)
    _dolby_already_stored(firestore, allu)
    bms.on_request = lambda: elapsed.advance(30)                          # a 30-second request
    sent: list = []
    report = tick(at, sent)
    assert report.withheld == {allu.id: "not_running"}                   # judged at accept time, not at T
    assert sent == [] and report.checked == []
    assert ("monitor_state", allu.id) not in firestore.docs


@pytest.mark.parametrize("edit", ["stop", "other-venue", "shorten-expiry"])
def test_q1_a_stop_or_edit_after_the_re_read_is_caught_by_the_reservation(firestore, monkeypatch, at, edit):
    """The re-read passed; the app stops or edits the watch before the
    reservation transaction. The reservation checks the whole watch (not
    just that the document exists) and the alert is not sent."""
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu = watch(at)
    _seed(firestore, allu)
    _dolby_already_stored(firestore, allu)
    firestore.before_transaction = lambda: _edit(firestore, allu, edit, at)
    marked: list = []                                                    # notified_at in the first state commit
    firestore.after_state_commit = lambda: marked.append(
        ((firestore.docs[("monitor_state", allu.id)].get("targets") or {}).get(ALLU_DOLBY.key) or {})
        .get("notified_at"))
    sent: list = []
    report = tick(at, sent)
    assert sent == [] and report.emails_sent == 0
    assert report.withheld_alerts == [f"{allu.id[:8]}: {'changed' if edit == 'other-venue' else 'not_running'}"]
    assert not any(marked)                                               # the reservation itself was refused:
    stored = firestore.docs.get(("monitor_state", allu.id)) or {}       # no alert mark ever committed
    target = (stored.get("targets") or {}).get(ALLU_DOLBY.key) or {}
    assert not target.get("notified_at")                                 # no reservation stands
    # … and the stale observation itself is discarded whole: no availability,
    # no last_check_at (this watch never had a state record; it still has none)
    assert ("monitor_state", allu.id) not in firestore.docs
    assert report.discarded == {allu.id: 'changed' if edit == 'other-venue' else 'not_running'}


@pytest.mark.parametrize("edit", ["delete", "stop"])
def test_q1_a_deletion_or_stop_after_the_reservation_stops_the_email(firestore, monkeypatch, at, edit):
    """The reservation committed; before the notifier runs the monitor is
    deleted (or stopped). The last look before SMTP catches it."""
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu = watch(at)
    _seed(firestore, allu)
    _dolby_already_stored(firestore, allu)
    firestore.after_state_commit = lambda: _edit(firestore, allu, edit, at)
    sent: list = []
    report = tick(at, sent)
    assert sent == [] and report.emails_sent == 0
    assert report.withheld_alerts == [f"{allu.id[:8]}: {'missing' if edit == 'delete' else 'not_running'}"]
    if edit == "delete":
        assert allu.id in report.gone
    else:
        stored = firestore.docs[("monitor_state", allu.id)]
        target = (stored.get("targets") or {}).get(ALLU_DOLBY.key) or {}
        assert not target.get("notified_at")                             # the reservation was taken back,
        assert not target.get("availability") or target["availability"] == "UNKNOWN"   # with the observation
        assert not stored.get("last_check_at")


def test_q1_an_eligible_alert_still_goes_out_exactly_once(firestore, monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu = watch(at)
    _seed(firestore, allu)
    _dolby_already_stored(firestore, allu)
    sent: list = []
    tick(at, sent)
    tick(at + timedelta(minutes=5), sent)
    assert [c.kind.value for _, _, c in sent] == ["TICKETS_LIVE"]


# ══════════════════════════════════════════════════════════════════════════
# Review 3 · blocker 2 — no orphan state, no dirty carry
# ══════════════════════════════════════════════════════════════════════════
def test_q2_the_app_s_delete_racing_the_first_state_record_leaves_no_orphan(firestore, monkeypatch, at):
    """App: reads "no state" → worker: writes the monitor's first state
    record → app: deletes the monitor. The app's post-delete sweep removes
    the record; the worker's next save cannot recreate it."""
    allu = watch(at)
    _seed(firestore, allu)
    app_store = state_mod._FirestoreStore(
        fs.FirestoreClient("p", lambda: "app-token", transport=lambda *a: _app_view(firestore, allu, at, *a)),
        uid=ALLU_OWNER)
    app_store.delete_monitor(allu.id)
    assert ("monitors", allu.id) not in firestore.docs
    assert ("monitor_state", allu.id) not in firestore.docs              # swept: no orphan
    refused = state_mod.save_state({allu.id: MonitorState(check_count=1)}, mirror=False)
    assert refused == {allu.id: "missing"} and ("monitor_state", allu.id) not in firestore.docs


def _app_view(firestore, monitor, at, method, url, token, body):
    """The app's client: right after it reads that no state exists, the
    worker writes the first state record (through its guarded save)."""
    status, payload = firestore(method, url, token, body)
    if method == "GET" and url.endswith(f"/monitor_state/{monitor.id}") and status == 404 \
            and not getattr(firestore, "_raced", False):
        firestore._raced = True
        assert state_mod.save_state({monitor.id: MonitorState(check_count=1)}, mirror=False) == {}
        assert ("monitor_state", monitor.id) in firestore.docs
    return status, payload


def test_q2_a_terminal_503_on_a_mixed_batch_still_forgets_the_deleted_monitor(firestore, monkeypatch, at):
    """The end-of-tick save's batchGet finds ALLU deleted; committing
    Prasads' record then fails for good (503). ALLU must still be dropped
    from state and carry — not parked — and never recreated."""
    bms = BookMyShow(monkeypatch)
    allu, prasads = _two_with_state(firestore, at)
    carry = dict(load_state())
    for ms in carry.values():
        ms.check_count += 7
    firestore.before_transaction = lambda: _edit(firestore, allu, "delete", at)   # after the re-reads
    firestore.fail_state_writes = True
    with pytest.raises(fs.FirestoreError):
        tick(at, carry=carry)
    assert allu.id not in carry and prasads.id in carry                  # parked: only the live one
    firestore.fail_state_writes = False
    tick(at + timedelta(minutes=10), carry=carry)
    assert ("monitor_state", allu.id) not in firestore.docs
    assert firestore.docs[("monitor_state", prasads.id)]["check_count"] >= 8
    assert bms.tick_counts()[1]                                          # (listings were read)


def test_q2_missing_monitors_are_reported_before_the_commit_is_tried(firestore, at):
    allu, prasads = _two_with_state(firestore, at)
    _edit(firestore, allu, "delete", at)
    firestore.fail_state_writes = True
    gone: set = set()
    with pytest.raises(fs.FirestoreError):
        state_mod.save_state({allu.id: MonitorState(check_count=2), prasads.id: MonitorState(check_count=2)},
                             mirror=False, missing=gone)
    assert gone == {allu.id}


# ══════════════════════════════════════════════════════════════════════════
# Review 3 · blocker 3 — pending work is never lost or overwritten
# ══════════════════════════════════════════════════════════════════════════
def test_q3_double_failure_then_a_newer_catalogue_sync_still_relists(firestore, monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    _seed(firestore, allu)
    sent: list = []
    tick(at, sent)
    bms.publish_dolby()
    firestore.fail_conditional = 503                                     # the sibling write fails …

    def unwritable(_pending):
        raise fs.FirestoreError("unavailable", 503, "UNAVAILABLE")

    real_save = discovery._save_pending
    monkeypatch.setattr(discovery, "_save_pending", unwritable)          # … and so does the pending write
    tick(at + timedelta(minutes=5), sent)
    monkeypatch.setattr(discovery, "_save_pending", real_save)
    assert pending_records() == {}
    assert store.load_discovery()["bookmyshow:hyderabad"]["relist"] is True
    _catalogue_sync_at(monkeypatch, at + timedelta(minutes=6))           # a newer listing elsewhere
    firestore.fail_conditional = 0
    discovery._RELIST.clear()                                            # as a new process would start
    bms.tick_counts()
    report = tick(at + timedelta(minutes=10), sent)
    assert report.discovery.listed == ["hyderabad"]                      # not skipped as fresh
    assert [minutes(at, w) for w, _, _ in sent] == [10]
    assert "relist" not in store.load_discovery()["bookmyshow:hyderabad"]


def test_q3_a_pending_read_that_recovers_before_the_save_merges_never_overwrites(firestore, monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    _seed(firestore, allu)
    tick(at)
    older = {"code": "ET00599900", "label": "IMAX 3D"}
    firestore.write_raw("worker_runtime", "discovery_pending", {"records": {allu.id: {
        "region": "bookmyshow:hyderabad", "codes": [older],
        "identity": discovery.watch_identity(allu), "at": to_iso(at)}}})
    # unreadable at tick start only: every attempt of the client's first read fails
    firestore.fail_get_times = {"discovery_pending": fs.MAX_ATTEMPTS}
    bms.publish_dolby()
    firestore.fail_conditional = 503                                     # the new sibling cannot be stored
    tick(at + timedelta(minutes=5))
    assert firestore.fail_get_times == {"discovery_pending": 0}          # the failed-read path was taken
    codes = firestore.docs[("worker_runtime", "discovery_pending")]["records"][allu.id]["codes"]
    assert codes == [older, {"code": DOLBY, "label": "Dolby Cinema"}]    # merged, older first


def test_q3_merging_pending_work_keeps_every_older_code():
    base = {"m1": {"identity": "w", "codes": [{"code": "A", "label": "a"}, {"code": "B", "label": "b"}]},
            "m2": {"identity": "v", "codes": [{"code": "C", "label": "c"}]}}
    new = {"m1": {"identity": "w", "codes": [{"code": "B", "label": "b"}, {"code": "D", "label": "d"}]}}
    merged = discovery._merge_pending(base, new)
    assert [c["code"] for c in merged["m1"]["codes"]] == ["A", "B", "D"]
    assert merged["m2"] == base["m2"]


# ══════════════════════════════════════════════════════════════════════════
# Review 3 · blocker 4 — monitor IDs stay out of public logs; strict parsing
# ══════════════════════════════════════════════════════════════════════════
@pytest.mark.parametrize("value,ok", [
    ("a11d0b1e0001", True),
    ("A11D0B1E0001", False), ("a11d0b1e000", False), ("a11d0b1e00011", False),
    ("a11d0b1e0001\n", False), (" a11d0b1e0001", False), ("a11d0b1e0001 ", False),
    ("g11d0b1e0001", False), ("", False), (None, False), (123456789012, False),
])
def test_q4_only_an_app_shaped_monitor_id_is_accepted(value, ok):
    from monitor.models import Monitor, is_monitor_id

    assert is_monitor_id(value) is ok
    assert is_monitor_id(Monitor(movie=doomsday(), targets=[ALLU_DOLBY]).id)   # what the app generates
    if isinstance(value, str):
        watches = discovery.expedited_watches(loader=lambda name: {"monitor_id": value, "owner_uid": ALLU_OWNER})
        assert bound_to_a_document(watches) is ok


@pytest.mark.parametrize("owner,ok", [(ALLU_OWNER, True), (ALLU_OWNER + "\n", False), (" " + ALLU_OWNER, False),
                                      (ALLU_OWNER + " ", False), ("", False), ("x" * 129, False)])
def test_q4_the_owner_uid_is_matched_as_a_whole_string(owner, ok):
    watches = discovery.expedited_watches(loader=lambda name: {"monitor_id": ALLU_ID, "owner_uid": owner})
    assert bound_to_a_document(watches) is ok


@pytest.mark.parametrize("value,expected", [
    ("a11d0b1e0001", "a11d0b1e0001"), ("A11D0B1E0001", ""), ("a11d0b1e0001\n", ""),
    (" a11d0b1e0001", ""), ("a11d0b1e000", ""), ("", ""),
])
def test_q4_the_dispatched_monitor_id_is_masked_before_anything_and_validated(tmp_path, capsys, value, expected):
    import json
    import run_monitor

    event = tmp_path / "event.json"
    event.write_text(json.dumps({"inputs": {"monitor_id": value, "force": "true"}}), encoding="utf-8")
    assert run_monitor.monitor_from_event(str(event)) == expected
    lines = capsys.readouterr().out.splitlines()
    if value:
        masks = [line for line in lines if line.startswith("::add-mask::")]
        assert lines[:len(masks)] == masks and masks                     # masked first, before any use
        assert masks == [f"::add-mask::{part}" for part in value.splitlines() if part.strip()]
        assert not any(value.strip() in line for line in lines[len(masks):])
    else:
        assert lines == []


def test_q4_a_multi_line_input_cannot_start_a_workflow_command(tmp_path, capsys):
    import json
    import run_monitor

    event = tmp_path / "event.json"
    event.write_text(json.dumps({"inputs": {"monitor_id": "a11d0b1e0001\n::stop-commands::x"}}), encoding="utf-8")
    assert run_monitor.monitor_from_event(str(event)) == ""
    lines = capsys.readouterr().out.splitlines()
    assert all(line.startswith("::add-mask::") or line.startswith("::warning::") for line in lines)


def test_q4_the_monitor_workflow_never_puts_the_monitor_id_in_a_step_env():
    from pathlib import Path

    import yaml

    workflow = yaml.safe_load((Path(__file__).resolve().parents[1] / ".github/workflows/bookmyshow-monitor.yml")
                              .read_text(encoding="utf-8"))
    for job in workflow["jobs"].values():
        for step in job["steps"]:
            assert not any("monitor_id" in str(v) for v in (step.get("env") or {}).values())
            assert "inputs.monitor_id" not in step.get("run", "")
    [run] = [s for job in workflow["jobs"].values() for s in job["steps"] if "run_monitor.py" in s.get("run", "")]
    assert "--monitor-from-event" in run["run"]
    assert workflow[True]["workflow_dispatch"]["inputs"]["monitor_id"]["type"] == "string"   # dispatch kept


# ══════════════════════════════════════════════════════════════════════════
# Review 4 · 1 — a removed sibling event never triggers an alert
# ══════════════════════════════════════════════════════════════════════════
def _remove_dolby(firestore, monitor: Monitor) -> None:
    """The app removes the Dolby sibling from the stored watch."""
    doc = _doc(firestore, monitor)
    doc["movie"]["variants"] = [pair for pair in doc["movie"]["variants"] if pair[0] != DOLBY]
    firestore.write_raw("monitors", monitor.id, doc)


def _stored_target(firestore, monitor: Monitor, target: TheatreTarget = ALLU_DOLBY) -> dict:
    stored = firestore.docs.get(("monitor_state", monitor.id)) or {}
    return (stored.get("targets") or {}).get(target.key) or {}


@pytest.mark.parametrize("when", ["during-the-fetch", "before-the-reservation", "before-delivery"])
def test_t1_an_event_removed_after_the_read_used_it_never_alerts(firestore, monkeypatch, at, when):
    """The AVAILABLE result comes from the Dolby event; the app removes that
    event from the watch while the showtimes request is in flight, just
    before the reservation, or just before SMTP. watch_identity ignores
    variants, so only the event check stops the stale result."""
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu = watch(at)
    _seed(firestore, allu)
    _dolby_already_stored(firestore, allu)
    remove = lambda: _remove_dolby(firestore, allu)  # noqa: E731
    if when == "during-the-fetch":
        bms.on_request = remove
    elif when == "before-the-reservation":
        firestore.before_transaction = remove
    else:
        firestore.after_state_commit = remove
    sent: list = []
    report = tick(at, sent)
    assert sent == [] and report.emails_sent == 0
    if when == "during-the-fetch":
        assert report.withheld == {allu.id: "event_removed"}
    else:
        assert report.withheld_alerts == [f"{allu.id[:8]}: event_removed"]
        assert report.discarded == {allu.id: "event_removed"}
    target = _stored_target(firestore, allu)
    assert not target.get("notified_at")                                 # no alert reserved …
    assert target.get("availability") in (None, "UNKNOWN")               # … and no stale AVAILABLE kept
    assert allu.id not in report.checked


def test_t1_an_event_removed_while_another_event_stays_still_alerts_after_the_next_read(
        firestore, monkeypatch, at):
    """The watch is not broken by the check: once the event is gone from the
    store, the next due tick reads the events it still watches."""
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu = watch(at)
    _seed(firestore, allu)
    _dolby_already_stored(firestore, allu)
    bms.on_request = lambda: _remove_dolby(firestore, allu)
    sent: list = []
    tick(at, sent)
    bms.tick_counts()
    report = tick(at + timedelta(seconds=30), sent)                      # still due: nothing was recorded
    assert report.withheld == {} and allu.id in report.checked


def test_t1_discovery_writes_judge_expiry_at_the_decision_time(firestore, monkeypatch, at):
    """The watch expires 10 s into the tick; the city listing takes 30 s.
    Storing the newly listed sibling afterwards is judged then — not at the
    tick's start — so nothing is written onto an expired watch."""
    elapsed = Elapsed()
    monkeypatch.setattr(checker, "_monotonic", elapsed)
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu = watch(at)
    allu.monitor_until = at + timedelta(seconds=10)
    _seed(firestore, allu)
    bms.on_listing = lambda: elapsed.advance(30)
    sent: list = []
    report = tick(at, sent)
    assert allu.id in report.discovery.withdrawn
    assert DOLBY not in [code for code, _ in _doc(firestore, allu)["movie"]["variants"]]
    assert sent == []


# ══════════════════════════════════════════════════════════════════════════
# Review 4 · 2 — a rejected stale observation is never persisted
# ══════════════════════════════════════════════════════════════════════════
def _allu_with_prior_state(firestore, at):
    allu = watch(at)
    _seed(firestore, allu)
    _dolby_already_stored(firestore, allu)
    state_mod.save_state({allu.id: MonitorState(
        last_check_at=at - timedelta(minutes=5), check_count=3,
        targets={ALLU_DOLBY.key: TargetState(availability=Availability.SHOW_NOT_AVAILABLE)})}, mirror=False)
    return allu, _deep_copy(firestore.docs[("monitor_state", allu.id)])


@pytest.mark.parametrize("window", ["before-the-reservation", "before-the-final-look"])
def test_t2_a_watch_changed_in_either_window_keeps_its_previous_record(firestore, monkeypatch, at, window):
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu, prior = _allu_with_prior_state(firestore, at)
    edit = lambda: _edit(firestore, allu, "other-venue", at)  # noqa: E731
    if window == "before-the-reservation":
        firestore.before_transaction = edit
    else:
        firestore.after_state_commit = edit
    carry: dict = {}
    sent: list = []
    report = tick(at, sent, carry=carry)
    assert sent == [] and report.discarded == {allu.id: "changed"}
    stored = firestore.docs[("monitor_state", allu.id)]
    assert stored == prior                                               # no AVAILABLE, no last_check_at,
    assert stored["last_check_at"] == to_iso(at - timedelta(minutes=5))  # no notified_at, no check_count
    assert allu.id not in carry
    kept = report.state.get(allu.id)                                     # in memory: gone, or exactly
    assert kept is None or (not kept.is_dirty() and kept.target(ALLU_DOLBY.key).availability
                            is Availability.SHOW_NOT_AVAILABLE)          # the record the store holds
    # and no later save (a loop's next tick) brings the stale observation back
    tick(at + timedelta(seconds=30), sent, carry=carry, known_state=report.state)
    after = firestore.docs[("monitor_state", allu.id)]
    assert ((after.get("targets") or {}).get(ALLU_DOLBY.key) or {}).get("availability") != "AVAILABLE"


def test_t2_the_end_of_tick_save_refuses_an_observation_whose_watch_changed(firestore, monkeypatch, at):
    """No alert this tick (nothing changed for anyone): the app edits ALLU
    after its result was accepted. The end-of-tick save checks every
    observation in its own transaction: ALLU's is dropped, Prasads' kept."""
    BookMyShow(monkeypatch)
    allu, prasads = _two_with_state(firestore, at)
    prior = _deep_copy(firestore.docs[("monitor_state", allu.id)])
    firestore.before_transaction = lambda: _edit(firestore, allu, "other-venue", at)
    report = tick(at)
    assert report.discarded == {allu.id: "changed"}
    assert firestore.docs[("monitor_state", allu.id)] == prior
    assert firestore.docs[("monitor_state", prasads.id)]["last_check_at"] == to_iso(at)


# ══════════════════════════════════════════════════════════════════════════
# Review 4 · 3 — a policy-normalized watch keeps being checked
# ══════════════════════════════════════════════════════════════════════════
def test_t3_a_demoted_owner_s_five_minute_category_watch_is_checked_every_ten_minutes(firestore, monkeypatch, at):
    """Stored: 5 min, category watch (made while the owner was an admin).
    The owner is no longer an admin, so the policy watches it as an ordinary
    10-minute monitor. Comparing the store with the normalized copy said
    "changed" on every attempt and the watch was never checked again."""
    from monitor import policy

    amb = TheatreTarget("AMBH", "AMB Cinemas", "Gachibowli", "2D")
    demoted = watch(at, amb, interval=5, owner="uid-demoted")
    demoted.categories = ["GOLD"]
    _seed(firestore, demoted)
    stored_before = _doc(firestore, demoted)
    policy.set_identity_resolver(lambda uids: {
        uid: policy.OwnerIdentity(email="member@example.com", email_verified=True, admin=False) for uid in uids})
    BookMyShow(monkeypatch)
    checked_at = []
    for minute in range(0, 31, 5):
        report = tick(at + timedelta(minutes=minute))
        assert report.withheld == {} and report.discarded == {}
        if demoted.id in report.checked:
            checked_at.append(minute)
    assert checked_at == [0, 10, 20, 30]                                 # the normalized 10-minute interval
    assert _doc(firestore, demoted) == stored_before                     # the policy never rewrites it
    assert firestore.docs[("monitor_state", demoted.id)]["check_count"] == 4


def test_t3_a_genuinely_changed_watch_is_still_refused(firestore, monkeypatch, at):
    from monitor import policy

    amb = TheatreTarget("AMBH", "AMB Cinemas", "Gachibowli", "2D")
    demoted = watch(at, amb, interval=5, owner="uid-demoted")
    _seed(firestore, demoted)
    policy.set_identity_resolver(lambda uids: {
        uid: policy.OwnerIdentity(email="member@example.com", email_verified=True, admin=False) for uid in uids})
    bms = BookMyShow(monkeypatch)
    bms.on_request = lambda: _edit(firestore, demoted, "other-format", at)
    report = tick(at)
    assert report.withheld == {demoted.id: "changed"}


# ══════════════════════════════════════════════════════════════════════════
# Review 4 · 4 — orphan state is cleaned up after a terminal sweep failure
# ══════════════════════════════════════════════════════════════════════════
def _orphan_after_a_failed_sweep(firestore, at):
    """App reads "no state" → worker writes the first record → app deletes
    the monitor → the app's post-delete sweep fails for good (503)."""
    allu = watch(at)
    _seed(firestore, allu)
    app_store = state_mod._FirestoreStore(
        fs.FirestoreClient("p", lambda: "app-token", transport=lambda *a: _app_view(firestore, allu, at, *a)),
        uid=ALLU_OWNER)
    firestore.fail_state_deletes = True
    app_store.delete_monitor(allu.id)
    firestore.fail_state_deletes = False
    assert ("monitors", allu.id) not in firestore.docs
    assert ("monitor_state", allu.id) in firestore.docs                  # the orphan
    return allu, app_store


def test_t4_deleting_again_retries_the_cleanup(firestore, at):
    allu, app_store = _orphan_after_a_failed_sweep(firestore, at)
    app_store.delete_monitor(allu.id)                                    # Delete, again
    assert ("monitor_state", allu.id) not in firestore.docs


def test_t4_the_worker_sweeps_the_orphan_and_never_another_monitor_s_state(firestore, monkeypatch, at):
    allu, _ = _orphan_after_a_failed_sweep(firestore, at)
    stopped = watch(at, PRASADS_PCX, interval=10, owner="uid-b")
    stopped.status = MonitorStatus.STOPPED
    _seed(firestore, stopped)
    state_mod.save_state({stopped.id: MonitorState(check_count=9)}, mirror=False)
    BookMyShow(monkeypatch)
    report = tick(at)
    assert report.orphans_swept == [allu.id]
    assert ("monitor_state", allu.id) not in firestore.docs
    assert firestore.docs[("monitor_state", stopped.id)]["check_count"] == 9   # its monitor exists


def test_t4_the_worker_sweep_proves_absence_in_its_own_transaction(firestore, at):
    allu, _ = _orphan_after_a_failed_sweep(firestore, at)
    restored = _deep_copy(firestore.docs.get(("monitor_state", allu.id)))
    # The monitor document reappears between the sweep's reads and its commit:
    # the commit is refused (ABORTED), the retry sees it, and nothing is deleted.
    firestore.during_transaction = lambda: firestore.write_raw("monitors", allu.id, {
        "owner_uid": ALLU_OWNER, "status": "ACTIVE"})
    assert state_mod.sweep_orphan_states([allu.id]) == []
    assert firestore.docs[("monitor_state", allu.id)] == restored


def test_t4_a_failing_worker_sweep_is_retried_by_a_later_invocation(firestore, monkeypatch, at):
    allu, _ = _orphan_after_a_failed_sweep(firestore, at)
    BookMyShow(monkeypatch)
    firestore.fail_state_deletes = True
    report = tick(at)
    assert report.orphans_swept == [] and ("monitor_state", allu.id) in firestore.docs
    firestore.fail_state_deletes = False
    checker._orphan_swept_at = None                                      # a later segment / single pass
    report = tick(at + timedelta(minutes=1))
    assert report.orphans_swept == [allu.id] and ("monitor_state", allu.id) not in firestore.docs


# ══════════════════════════════════════════════════════════════════════════
# Review 4 · 5 — a durable relist mark enqueues its city on its own
# ══════════════════════════════════════════════════════════════════════════
def _resolve_from_known_events(monitor: Monitor, at) -> None:
    """The watch resolved from the events it already knows (here: recorded
    AVAILABLE and announced) — no unresolved target to call for a listing."""
    state = load_state()
    ms = state.setdefault(monitor.id, MonitorState())
    ms.last_check_at = at
    ms.targets[ALLU_DOLBY.key] = TargetState(availability=Availability.AVAILABLE,
                                             notified_availability=Availability.AVAILABLE)
    state_mod.save_state(state, mirror=False)


def test_t5_a_relist_mark_lists_the_city_for_a_watch_already_resolved(firestore, monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    _seed(firestore, allu)
    tick(at)
    bms.publish_dolby()
    firestore.fail_conditional = 503                                     # the sibling write fails …

    def unwritable(_pending):
        raise fs.FirestoreError("unavailable", 503, "UNAVAILABLE")

    real_save = discovery._save_pending
    monkeypatch.setattr(discovery, "_save_pending", unwritable)          # … and so does the pending write
    tick(at + timedelta(minutes=5))
    monkeypatch.setattr(discovery, "_save_pending", real_save)
    assert store.load_discovery()["bookmyshow:hyderabad"]["relist"] is True
    _resolve_from_known_events(allu, at + timedelta(minutes=5))
    _catalogue_sync_at(monkeypatch, at + timedelta(minutes=6))           # a newer catalogue timestamp
    firestore.fail_conditional = 0
    discovery._RELIST.clear()                                            # as a new process starts
    bms.tick_counts()
    report = tick(at + timedelta(minutes=10))
    assert report.discovery.listed == ["hyderabad"]
    assert DOLBY in [code for code, _ in _doc(firestore, allu)["movie"]["variants"]]
    assert "relist" not in store.load_discovery()["bookmyshow:hyderabad"]


def test_t5_the_relist_mark_keeps_the_failure_backoff(firestore, monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    _seed(firestore, allu)
    store.save_discovery({"bookmyshow:hyderabad": {"at": to_iso(at - timedelta(minutes=30)), "ok": True,
                                                   "relist": True}}, mirror=False)
    _resolve_from_known_events(allu, at - timedelta(minutes=5))
    bms.listing_error = PlatformBlocked("refused (HTTP 403)")
    tick(at)
    assert bms.tick_counts()[0] == 1
    assert store.load_discovery()["bookmyshow:hyderabad"]["relist"] is True   # kept with the failure
    for minute in (1, 2, 3, 4):                                          # inside the 5-minute back-off
        tick(at + timedelta(minutes=minute), force=True)
    assert bms.tick_counts()[0] == 0
    bms.listing_error = None
    tick(at + timedelta(minutes=5), force=True)
    assert bms.tick_counts()[0] == 1
    assert "relist" not in store.load_discovery()["bookmyshow:hyderabad"]


# ══════════════════════════════════════════════════════════════════════════
# Review 4 · 6 — a malformed targeted dispatch never forces every monitor
# ══════════════════════════════════════════════════════════════════════════
def _dispatch(monkeypatch, tmp_path, inputs, argv):
    import json

    import run_monitor

    event = tmp_path / "event.json"
    event.write_text(json.dumps({"inputs": inputs}), encoding="utf-8")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    calls: list[dict] = []
    monkeypatch.setattr(run_monitor, "run_loop", lambda **kw: calls.append(kw) or _LoopResult())
    assert run_monitor.main(argv) == 0
    return calls


class _LoopResult:
    ticks = checks = emails_sent = commits = failed_ticks = 0
    handed_over = False
    would_send: list = []
    reports: list = []
    push_failures = 0
    stopped_reason = ""


@pytest.mark.parametrize("value,monitor_id,force", [
    ("a11d0b1e0001", "a11d0b1e0001", True),                  # a valid targeted dispatch
    ("", "", True),                                          # intentionally untargeted "check all now"
    ("a11d0b1e0001\n", "", False),                           # malformed: naturally due checks only
    ("a11d0b1e0001\n::stop-commands::x", "", False),         # newline injection
    ("A11D0B1E0001", "", False), ("a11d0b1e000", "", False), (" a11d0b1e0001", "", False),
    ("../../etc", "", False), ("*", "", False),
])
def test_t6_the_cli_never_widens_a_malformed_target_into_a_forced_run(monkeypatch, tmp_path, capsys,
                                                                     value, monitor_id, force):
    calls = _dispatch(monkeypatch, tmp_path, {"monitor_id": value, "force": "true"},
                      ["--loop", "--force", "--monitor-from-event"])
    assert [(c["monitor_id"], c["force"]) for c in calls] == [(monitor_id, force)]
    out = capsys.readouterr().out
    if value and value != monitor_id:
        for part in value.splitlines():
            if part.strip():
                assert out.count(part) == 1 and f"::add-mask::{part}" in out    # only in its own mask


def test_t6_an_unreadable_event_is_not_a_forced_run(monkeypatch, tmp_path):
    import run_monitor

    event = tmp_path / "event.json"
    event.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    calls: list[dict] = []
    monkeypatch.setattr(run_monitor, "run_loop", lambda **kw: calls.append(kw) or _LoopResult())
    assert run_monitor.main(["--loop", "--force", "--monitor-from-event"]) == 0
    assert [(c["monitor_id"], c["force"]) for c in calls] == [("", False)]


def test_t6_the_single_pass_never_forces_every_monitor_for_a_malformed_target(monkeypatch, tmp_path):
    import json

    import run_monitor
    from monitor import worker

    event = tmp_path / "event.json"
    event.write_text(json.dumps({"inputs": {"monitor_id": "a11d0b1e0001\n"}}), encoding="utf-8")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setattr(worker, "require_worker_backend", lambda **kw: None)
    passes: list[dict] = []
    monkeypatch.setattr(run_monitor, "run_once", lambda **kw: passes.append(kw) or checker.RunReport(started_at=kw["at"]))
    assert run_monitor.main(["--force", "--monitor-from-event"]) == 0
    assert [(p["monitor_id"], p["force"]) for p in passes] == [("", False)]


@pytest.mark.parametrize("value,monitor_id,force", [
    ("a11d0b1e0001", "a11d0b1e0001", True), ("", "", True),
    ("a11d0b1e0001\n", "", False), ("a11d0b1e0001\n::stop-commands::x", "", False), ("nope", "", False),
])
def test_t6_the_workflow_step_as_written_passes_the_dispatch_safely(monkeypatch, tmp_path, value, monitor_id, force):
    """Run the workflow's own shell step (its default force=true) with a
    ``python`` shim that hands the arguments to run_monitor.main."""
    import json
    import os
    import shutil
    import subprocess
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load((root / ".github/workflows/bookmyshow-monitor.yml").read_text(encoding="utf-8"))
    [step] = [s for job in workflow["jobs"].values() for s in job["steps"] if "run_monitor.py" in s.get("run", "")]
    assert workflow[True]["workflow_dispatch"]["inputs"]["force"]["default"] is True
    shim = tmp_path / "bin"
    shim.mkdir()
    (shim / "python").write_text("#!/bin/sh\nprintf '%s\\n' \"$@\" > argv\n", encoding="utf-8")
    (shim / "python").chmod(0o755)
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"inputs": {"monitor_id": value, "force": "true", "dry_run": "false"}}),
                     encoding="utf-8")
    env = {**os.environ, "PATH": f"{shim}:{os.environ['PATH']}", "GITHUB_EVENT_NAME": "workflow_dispatch",
           "GITHUB_EVENT_PATH": str(event), "DISPATCHED": "true", "INPUT_FORCE": "true",
           "INPUT_DRY_RUN": "false"}
    env.update({k: str(v) for k, v in (step.get("env") or {}).items() if "${{" not in str(v)})
    bash = shutil.which("bash")
    if bash is None:
        git = shutil.which("git")
        if git:
            candidate = Path(git).resolve().parent.parent / "bin" / "bash.exe"
            if candidate.is_file():
                bash = str(candidate)
    if bash is None:
        pytest.skip("bash is not available on this Windows host")
    subprocess.run([bash, "-e", "-c", step["run"]], env=env, check=True, cwd=tmp_path)
    argv = (tmp_path / "argv").read_text(encoding="utf-8").splitlines()
    assert argv[0] == "run_monitor.py"
    assert "--force" in argv and "--monitor-from-event" in argv          # the step forces …
    if value:
        assert not any(value.strip() in arg for arg in argv)             # … and never splices the ID in
    calls: list[dict] = []
    import run_monitor
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setattr(run_monitor, "run_loop", lambda **kw: calls.append(kw) or _LoopResult())
    assert run_monitor.main(argv[1:]) == 0
    assert [(c["monitor_id"], c["force"]) for c in calls] == [(monitor_id, force)]


def test_second_target_rollback_preserves_first_delivery(firestore, monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu, _ = _allu_with_prior_state(firestore, at)
    laser = replace(ALLU_DOLBY, fmt="Laser 4K Atmos")
    raw = _doc(firestore, allu)
    raw["targets"].append(laser.to_dict())
    firestore.write_raw("monitors", allu.id, raw)
    sent = []

    def send(_monitor, change):
        sent.append(change.target_key)
        if len(sent) == 1:
            # B's preparation is durable, then its last read fails.
            firestore.after_state_commit = lambda: firestore.fail_get.add(allu.id)

    report = checker.run_once(at=at, mirror=False, notifier=send)
    assert report.withheld_alerts and sent == [ALLU_DOLBY.key]
    assert _stored_target(firestore, allu)["notified_availability"] == "AVAILABLE"

    firestore.fail_get.clear()
    checker.run_once(at=at + timedelta(minutes=5), mirror=False, notifier=send)
    assert sent == [ALLU_DOLBY.key, laser.key]
    assert _stored_target(firestore, allu, laser)["notified_availability"] == "AVAILABLE"


@pytest.mark.parametrize("known_refusal", [True, False])
def test_mixed_batch_failure_never_retries_observations_without_their_guards(
        firestore, monkeypatch, at, known_refusal):
    BookMyShow(monkeypatch)
    allu, prasads = _two_with_state(firestore, at)
    prior = _deep_copy(firestore.docs[("monitor_state", allu.id)])
    if known_refusal:
        firestore.before_transaction = lambda: _edit(firestore, allu, "other-venue", at)
    firestore.fail_state_writes = True
    carry = {}
    with pytest.raises(fs.FirestoreError):
        tick(at, carry=carry)
    assert prasads.id in carry
    if known_refusal:
        assert allu.id not in carry
    else:
        # The guard must also survive a failed save where A was valid when
        # the transaction read it but subsequently changed.
        _edit(firestore, allu, "other-venue", at)
    firestore.fail_state_writes = False
    state_mod.invalidate_cache()
    tick(at + timedelta(seconds=30), carry=carry, monitor_id=prasads.id)
    assert firestore.docs[("monitor_state", allu.id)] == prior
    assert firestore.docs[("monitor_state", prasads.id)]["last_check_at"] == to_iso(at)
    assert not carry



def test_lost_smtp_confirmation_does_not_resend_the_alert(firestore, monkeypatch, at):
    import smtplib

    from notifications import email

    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    _allu_with_prior_state(firestore, at)
    from tests.smtp_protocol import install_smtp

    smtp = install_smtp(monkeypatch, "final_reply_lost")

    def fail_cleanup(_server, *_exc):
        raise smtplib.SMTPResponseException(421, b"closed")

    monkeypatch.setattr(email._DeliverySMTP, "__exit__", fail_cleanup)
    checker.run_once(at=at, mirror=False)
    checker.run_once(at=at + timedelta(minutes=5), mirror=False)
    assert smtp.commands.count("BODY") == 1
    assert smtp.accepted == 1


# ── Dec 2026: the real TICKETS_LIVE email through Gmail's failure modes ──
# The Settings page showed "Could not send mail: SMTPServerDisconnected".
# These drive the worker's own path — AVAILABLE read from BookMyShow, the
# TICKETS_LIVE change, the reservation, real smtplib against a scripted
# Gmail — and assert the alert is delivered exactly once, to the monitor's
# recipient, whatever Gmail did first.
def _notified(firestore, monitor_id):
    return firestore.docs[("monitor_state", monitor_id)]["targets"][ALLU_DOLBY.key].get("notified_availability")


@pytest.mark.parametrize("first", ["auth_reject_close", "auth_534_close", "mail_disconnect", "data_reject"])
def test_a_failed_tickets_live_send_is_rearmed_and_delivered_once_next_check(firestore, monkeypatch, at, first):
    from tests.smtp_protocol import install_smtp

    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu, _ = _allu_with_prior_state(firestore, at)
    smtp = install_smtp(monkeypatch, [first, "confirmed"])

    report = checker.run_once(at=at, mirror=False)
    assert report.emails_sent == 0 and smtp.accepted == 0
    assert report.email_errors                                                  # reported, not swallowed
    assert _notified(firestore, allu.id) != Availability.AVAILABLE.value       # not marked as delivered
    assert firestore.docs[("monitor_state", allu.id)]["last_email_error"]      # the reason is kept

    report = checker.run_once(at=at + timedelta(minutes=5), mirror=False)
    assert report.emails_sent == 1 and smtp.accepted == 1
    assert b"To: watcher@example.com" in smtp.message                          # the monitor's recipient
    assert b"AVAILABLE" in smtp.message or b"LIVE" in smtp.message
    assert _notified(firestore, allu.id) == Availability.AVAILABLE.value
    assert firestore.docs[("monitor_state", allu.id)]["last_email_error"] == ""

    for step in (10, 15, 20):                                                 # never again while it stays open
        checker.run_once(at=at + timedelta(minutes=step), mirror=False)
    assert smtp.accepted == 1 and smtp.commands.count("BODY") == 1


@pytest.mark.parametrize("first", ["ehlo_421", "greeting_close", "connect_failure"])
def test_a_tickets_live_send_dropped_before_login_is_delivered_in_the_same_check(firestore, monkeypatch, at, first):
    from tests.smtp_protocol import install_smtp

    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu, _ = _allu_with_prior_state(firestore, at)
    smtp = install_smtp(monkeypatch, [first, "confirmed"])

    report = checker.run_once(at=at, mirror=False)
    assert report.emails_sent == 1 and not report.email_errors
    assert smtp.connections == 2 and smtp.accepted == 1
    assert _notified(firestore, allu.id) == Availability.AVAILABLE.value
    checker.run_once(at=at + timedelta(minutes=5), mirror=False)
    assert smtp.accepted == 1


@pytest.fixture
def github_issues(monkeypatch):
    """The fallback channel, enabled as in production, against a fake API."""
    from notifications import fallback
    from tests.test_email_fallback import FakeGitHub

    api = FakeGitHub()
    monkeypatch.setattr(fallback, "_announced", set())
    monkeypatch.setattr(fallback, "_published", {})
    monkeypatch.setattr(fallback, "_default_api", lambda: api)
    return api


def test_a_tickets_live_alert_gmail_refuses_reaches_github_once_and_email_later(
        firestore, monkeypatch, at, github_issues):
    from tests.smtp_protocol import install_smtp

    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu, _ = _allu_with_prior_state(firestore, at)
    smtp = install_smtp(monkeypatch, ["auth_reject_close", "auth_reject_close", "confirmed"])
    checker.run_once(at=at, mirror=False)
    checker.run_once(at=at + timedelta(minutes=5), mirror=False)
    [issue] = github_issues.posts                                        # one issue, not one per check
    assert "TICKETS ARE LIVE" in issue["title"] and ALLU_DOLBY.venue_name in issue["title"]
    assert "https://in.bookmyshow.com/" in issue["body"]
    assert "retries it at every check" in issue["body"]
    assert allu.id not in issue["title"] + issue["body"]                 # the repository is public:
    assert "watcher@example.com" not in issue["title"] + issue["body"]   # no monitor ID, no recipient
    assert smtp.accepted == 0
    checker.run_once(at=at + timedelta(minutes=10), mirror=False)
    assert smtp.accepted == 1 and b"To: watcher@example.com" in smtp.message
    assert len(github_issues.posts) == 1


def test_an_uncertain_tickets_live_send_also_goes_to_github(firestore, monkeypatch, at, github_issues):
    from tests.smtp_protocol import install_smtp

    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    _allu_with_prior_state(firestore, at)
    smtp = install_smtp(monkeypatch, "body_disconnect")
    checker.run_once(at=at, mirror=False)
    [issue] = github_issues.posts
    assert "may or may not have reached you" in issue["body"]
    checker.run_once(at=at + timedelta(minutes=5), mirror=False)
    assert smtp.commands.count("BODY") == 1 and len(github_issues.posts) == 1   # still never resent


def test_a_delivered_tickets_live_alert_opens_no_issue(firestore, monkeypatch, at, github_issues):
    from tests.smtp_protocol import install_smtp

    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    _allu_with_prior_state(firestore, at)
    smtp = install_smtp(monkeypatch, "confirmed")
    checker.run_once(at=at, mirror=False)
    assert smtp.accepted == 1 and github_issues.posts == []


def test_a_github_outage_does_not_disturb_the_email_retry(firestore, monkeypatch, at):
    from notifications import fallback
    from tests.smtp_protocol import install_smtp
    from tests.test_email_fallback import FakeGitHub

    monkeypatch.setattr(fallback, "_announced", set())
    monkeypatch.setattr(fallback, "_published", {})
    monkeypatch.setattr(fallback, "_default_api", lambda: FakeGitHub(fail=True))
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    _allu_with_prior_state(firestore, at)
    smtp = install_smtp(monkeypatch, ["mail_disconnect", "confirmed"])
    checker.run_once(at=at, mirror=False)
    checker.run_once(at=at + timedelta(minutes=5), mirror=False)
    assert smtp.accepted == 1


def test_an_uncertain_tickets_live_send_stays_marked_and_is_not_resent(firestore, monkeypatch, at):
    """Gmail may have accepted it: resending risks a duplicate, so the mark
    stands and the uncertainty is recorded (unchanged behaviour)."""
    from tests.smtp_protocol import install_smtp

    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu, _ = _allu_with_prior_state(firestore, at)
    smtp = install_smtp(monkeypatch, ["body_disconnect", "confirmed"])
    report = checker.run_once(at=at, mirror=False)
    assert report.emails_sent == 0
    assert _notified(firestore, allu.id) == Availability.AVAILABLE.value
    assert "unknown" in firestore.docs[("monitor_state", allu.id)]["last_email_error"]
    checker.run_once(at=at + timedelta(minutes=5), mirror=False)
    assert smtp.connections == 1 and smtp.commands.count("BODY") == 1


# ══════════════════════════════════════════════════════════════════════════
# Dec 2026 — the five-minute re-listing without the private configuration
# ══════════════════════════════════════════════════════════════════════════
# Production never had worker_runtime/expedited_discovery, so the ALLU Dolby
# watch re-listed the city every 15 min (worker logs 4–5 Dec: listings at
# :12, :27, :42, :57). Without a valid configuration the watch is now bound
# by its own content.
@pytest.fixture
def no_configuration(monkeypatch):
    monkeypatch.setattr(discovery, "_load_worker_doc", lambda name: None)


def test_d1_an_unresolved_watch_relists_once_every_five_minute_check(no_configuration, monkeypatch, at):
    """Two hours, nothing published: one city listing per check, every check —
    never two in one check, never a skipped one."""
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    upsert_monitor(allu, mirror=False)
    counts = []
    for step in range(24):
        report = tick(at + timedelta(minutes=5 * step))
        listings, _ = bms.tick_counts()
        counts.append(listings)
        assert report.checked == [allu.id]                              # the known events, every five minutes
    assert counts == [1] * 24


def test_d2_a_recent_catalogue_listing_does_not_cancel_the_five_minute_relisting(no_configuration, monkeypatch, at):
    """A catalogue sync stores no sibling event on any monitor, so its
    listing must not stand in for the watch's own re-listing."""
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    upsert_monitor(allu, mirror=False)
    sent: list = []
    tick(at, sent)
    bms.publish_dolby()
    bms.tick_counts()
    _catalogue_sync_at(monkeypatch, at + timedelta(minutes=3))        # two minutes before the next check
    tick(at + timedelta(minutes=5), sent)
    listings, requests = bms.tick_counts()
    assert listings == 1 and DOLBY in requests                       # re-listed, and the new event read
    assert [minutes(at, w) for w, _, _ in sent] == [5]               # alerted in that same check


def test_d3_the_new_dolby_event_is_checked_in_the_check_that_discovers_it(no_configuration, monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    upsert_monitor(allu, mirror=False)
    sent: list = []
    tick(at, sent)
    bms.publish_dolby()
    report = tick(at + timedelta(minutes=5), sent)
    listings, requests = bms.tick_counts()
    assert report.discovery.updated and DOLBY in requests       # discovered and read in one tick
    assert [minutes(at, w) for w, _, _ in sent] == [5]


@pytest.mark.parametrize("other", [
    lambda at: watch(at, PRASADS_PCX),                               # another cinema
    lambda at: watch(at, interval=10),                               # another interval
    lambda at: watch(at, TheatreTarget("ALUC", "ALLU Cinemas", "Kokapet", "Laser 4K Atmos")),   # another format
])
def test_d4_without_a_configuration_no_other_watch_is_expedited(no_configuration, at, other):
    monitor = other(at)
    assert expedited_reason(monitor, None) == ""                     # the quarter hour, as before


def test_d5_a_valid_configuration_still_narrows_the_watch_to_its_document(monkeypatch, at):
    monkeypatch.setattr(discovery, "_load_worker_doc",
                        lambda name: {"monitor_id": "e5e5e5e5e5e5", "owner_uid": ALLU_OWNER})
    assert expedited_reason(watch(at), None) == ""                   # another document is named
