"""The scheduled catalogue sync when BookMyShow answers HTTP 429.

Detection runs on the **real** BookMyShow adapter (``BookMyShowProvider`` over
the suite's queued fake session): a 429 is recognised whether it ends a film's
read (raised) or is recorded inside a snapshot — a sibling event, a date, an
extra-date response, or an extra-date read that raised. After the first one
the pass stops; no further detail request is made in it.

Preservation: an incomplete, failed or skipped refresh never replaces stored
detail, never advances its ``resolved_at`` or the Explorer record's
``read_at``, and a sibling change invalidates stored detail instead of
erasing it. Rotation: a film whose read keeps failing moves behind the
others (``detail_failed_at``), without being recorded as refreshed.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest
import requests

import tests.conftest as suite
from explorer import snapshot as explorer_snapshot
from monitor import catalogue
from monitor.catalogue import DETAIL_LIMIT, SyncStatus
from monitor.models import Snapshot, Venue
from platforms.base import PlatformError
from tests.conftest import ALLU_LIVE, FakeResponse, FakeSession, build_payload
from tests.test_catalogue import _patch_provider

R429 = FakeResponse(429)
D1, D2, D3 = "20260925", "20260926", "20260927"


# ──────────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────────
def rate_limited_text() -> str:
    """The adapter's own terminal-429 text, produced by the adapter."""
    from platforms.bookmyshow import BookMyShowProvider

    provider = BookMyShowProvider(session=FakeSession([R429, R429, R429]), sleeper=lambda _s: None)
    try:
        provider._get("ET00000001", "", ("HYD", "hyderabad", "17.385", "78.4867", "tepg"))
    except PlatformError as exc:
        return str(exc)
    raise AssertionError("the adapter did not raise")


def films(make_monitor, n, *, siblings=()):
    base = make_monitor().movie
    return [replace(base, event_code=f"ET0090{i:04d}", title=f"Film {i}", variants=tuple(siblings))
            for i in range(n)]


def shows(day=D1):
    return [{**s, "date": day} for s in ALLU_LIVE]


class RealDetail:
    """The city listing is given; every detail read is the real adapter's,
    answered from ``responses`` in order (the queue is the request log)."""

    def __init__(self, movies, responses):
        from platforms.bookmyshow import BookMyShowProvider

        self.movies = movies
        self.session = FakeSession(list(responses))
        self.real = BookMyShowProvider(session=self.session, sleeper=lambda _s: None)
        self._sleep = lambda _s: None

    def list_movies(self, slug):
        return list(self.movies)

    def fetch(self, movie, dates=None):
        return self.real.fetch(movie, dates)

    def requested(self) -> list[tuple[str, str]]:
        return [(c["params"]["eventCode"], c["params"]["dateCode"]) for c in self.session.calls]


class Scripted:
    """A listing and a detail answer per film: ``ok`` films answer
    completely, ``limit_after`` successes are allowed per sync, ``always_429``
    films are refused every time."""

    def __init__(self, movies, *, limit_after=None, always_429=()):
        self.movies = movies
        self.limit_after = limit_after
        self.always_429 = set(always_429)
        self.reads: list[str] = []
        self.ok = 0

    def list_movies(self, slug):
        return list(self.movies)

    def fetch(self, film, dates=None):
        self.reads.append(film.title)
        if film.title in self.always_429 or (self.limit_after is not None and self.ok >= self.limit_after):
            raise PlatformError(rate_limited_text())
        self.ok += 1
        return Snapshot(film, [Venue(f"V-{film.title}", f"Theatre of {film.title}")], [],
                        fetched_at=catalogue.now_ist())


def advance(monkeypatch, hours):
    monkeypatch.setattr(suite, "SUITE_NOW", suite.SUITE_NOW + timedelta(hours=hours))


def entry(movie):
    return catalogue.find_entry(movie.id)


# ──────────────────────────────────────────────────────────────────────────
# Recognising the adapter's 429, exactly
# ──────────────────────────────────────────────────────────────────────────
def test_only_the_adapters_exact_429_text_counts():
    from platforms.base import PlatformRateLimited
    from platforms.bookmyshow import NOT_REQUESTED_TEXT

    text = rate_limited_text()
    assert text == "BookMyShow rate-limited the request (HTTP 429 (rate limited))."   # one attempt, never retried
    assert catalogue.rate_limited(text) and catalogue.rate_limited(PlatformError(text))
    assert catalogue.rate_limited(NOT_REQUESTED_TEXT)                 # a request left unsent after it
    assert catalogue.rate_limited(PlatformRateLimited("held", refused=True))   # held by the request gate
    for other in ("HTTP 429 (rate limited)", "Could not reach BookMyShow after 3 attempts — HTTP 429 "
                  "(rate limited).", "Could not reach BookMyShow after 3 attempts — HTTP 503 "
                  "(BookMyShow server error).", "BookMyShow has no listing for ET1 (HTTP 404).",
                  "Could not reach BookMyShow after 3 attempts — Timeout: read timed out.", "HTTP 4290"):
        assert not catalogue.rate_limited(other), other


# ──────────────────────────────────────────────────────────────────────────
# Every observable 429 stops the pass — and nothing is requested after it
# ──────────────────────────────────────────────────────────────────────────
def test_a_terminal_429_stops_the_pass(make_monitor, monkeypatch):
    a, b = films(make_monitor, 2)
    p = RealDetail([a, b], [R429, R429, R429])
    _patch_provider(monkeypatch, p)
    result = catalogue.sync_region("hyderabad")
    assert p.requested() == [(a.event_code, "")]                      # one request: a 429 is never retried; b never asked
    assert result["throttled"] is True and result["failed"] == 1 and result["deferred"] == 1


def test_a_429_in_a_sibling_of_the_default_read_stops_before_any_extra_date(make_monitor, monkeypatch):
    a, b = films(make_monitor, 2, siblings=(("ET00999901", "4DX 3D"),))
    payload = build_payload(shows(D1), bookable_dates=(D1, D2, D3))
    p = RealDetail([a, b], [FakeResponse(200, payload), R429, R429, R429])
    _patch_provider(monkeypatch, p)
    result = catalogue.sync_region("hyderabad")
    assert p.requested() == [(a.event_code, ""), ("ET00999901", "")]   # the 429 is the last request
    assert result["throttled"] is True and result["partial"] == 1 and result["deferred"] == 1


def test_a_429_on_one_extra_date_stops_the_pass(make_monitor, monkeypatch):
    a, b = films(make_monitor, 2)
    p = RealDetail([a, b], [FakeResponse(200, build_payload(shows(D1), bookable_dates=(D1, D2, D3))),
                            FakeResponse(200, build_payload(shows(D2), bookable_dates=(D1, D2, D3))),
                            R429, R429, R429])
    _patch_provider(monkeypatch, p)
    result = catalogue.sync_region("hyderabad")
    assert p.requested() == [(a.event_code, ""), (a.event_code, D2), (a.event_code, D3)]
    assert result["throttled"] is True and result["deferred"] == 1


def test_a_429_in_a_sibling_of_an_extra_date_response_stops_the_pass(make_monitor, monkeypatch):
    a, b = films(make_monitor, 2, siblings=(("ET00999901", "4DX 3D"),))
    p = RealDetail([a, b], [FakeResponse(200, build_payload(shows(D1), bookable_dates=(D1, D2))),
                            FakeResponse(200, build_payload([], bookable_dates=(D1, D2))),   # sibling, D1
                            FakeResponse(200, build_payload(shows(D2), bookable_dates=(D1, D2))),
                            R429, R429, R429])                                           # sibling, D2
    _patch_provider(monkeypatch, p)
    result = catalogue.sync_region("hyderabad")
    assert [e for e, _ in p.requested()] == [a.event_code, "ET00999901", a.event_code, "ET00999901"]
    assert result["throttled"] is True and result["deferred"] == 1


def test_an_extra_date_read_that_raises_429_stops_the_pass(make_monitor, monkeypatch):
    a, b = films(make_monitor, 2)
    p = RealDetail([a, b], [FakeResponse(200, build_payload(shows(D1), bookable_dates=(D1, D2))),
                            R429, R429, R429])
    _patch_provider(monkeypatch, p)
    result = catalogue.sync_region("hyderabad")
    assert p.requested() == [(a.event_code, ""), (a.event_code, D2)]
    assert result["throttled"] is True and result["deferred"] == 1
    assert entry(a)["detail_incomplete"] is True                      # what it did read is kept, flagged


@pytest.mark.parametrize("answers", [
    [requests.Timeout("read timed out")] * 3,
    [FakeResponse(404)],
    [FakeResponse(503)] * 3,
    [FakeResponse(200, None, text="<html>not json</html>")],
], ids=["timeout", "404", "503", "malformed"])
def test_ordinary_failures_skip_only_their_own_film(make_monitor, monkeypatch, answers):
    a, b = films(make_monitor, 2)
    p = RealDetail([a, b], answers + [FakeResponse(200, build_payload(shows(D1)))])
    _patch_provider(monkeypatch, p)
    result = catalogue.sync_region("hyderabad")
    assert p.requested()[-1] == (b.event_code, "")                    # b was still read
    assert "throttled" not in result and result["detailed"] == 1 and result["failed"] == 1
    assert catalogue.sync_state("hyderabad")["status"] is SyncStatus.PARTIAL


def test_a_non_429_sibling_failure_is_partial_and_the_pass_goes_on(make_monitor, monkeypatch):
    a, b = films(make_monitor, 2, siblings=(("ET00999901", "4DX 3D"),))
    p = RealDetail([a, b], [FakeResponse(200, build_payload(shows(D1))), FakeResponse(503), FakeResponse(503),
                            FakeResponse(503), FakeResponse(200, build_payload(shows(D1))),
                            FakeResponse(200, build_payload([]))])
    _patch_provider(monkeypatch, p)
    result = catalogue.sync_region("hyderabad")
    assert result["partial"] == 1 and result["detailed"] == 1 and "throttled" not in result


def test_complete_answers_are_a_complete_sync(make_monitor, monkeypatch):
    a, b = films(make_monitor, 2)
    p = RealDetail([a, b], [FakeResponse(200, build_payload(shows(D1)))] * 2)
    _patch_provider(monkeypatch, p)
    result = catalogue.sync_region("hyderabad")
    assert result == {"ok": True, "status": SyncStatus.OK, "complete": True, "movies": 2, "detailed": 2,
                      "failed": 0, "partial": 0}
    assert catalogue.sync_state("hyderabad")["status"] is SyncStatus.OK
    assert all(not e.get("detail_incomplete") for e in catalogue.list_entries("hyderabad"))


def test_on_demand_reads_respect_the_request_gate_after_a_429(make_monitor, monkeypatch):
    """``refresh_entry`` (the page's own read) used to ask for the extra
    dates even after its default read carried a 429 — only the scheduled
    pass stopped. Every BookMyShow request now goes through the request gate
    (``platforms.request_gate``): after that 429 the extra dates are held,
    not requested, and the read is flagged rate-limited, never complete."""
    from platforms import request_gate

    a = films(make_monitor, 1, siblings=(("ET00999901", "4DX 3D"),))[0]
    p = RealDetail([a], [FakeResponse(200, build_payload(shows(D1), bookable_dates=(D1, D2))), R429,
                         FakeResponse(200, build_payload(shows(D2), bookable_dates=(D2,), closed_dates=())),
                         FakeResponse(200, build_payload([]))])
    snapshot = catalogue.read_detail(p, a)
    assert p.requested() == [(a.event_code, ""), ("ET00999901", "")]   # nothing after the 429
    assert catalogue.snapshot_rate_limited(snapshot)
    assert request_gate.request_gate().hold() is not None              # the pause holds this process


# ──────────────────────────────────────────────────────────────────────────
# Reporting
# ──────────────────────────────────────────────────────────────────────────
def test_a_429_on_the_last_film_is_reported_as_throttled_with_nothing_skipped(make_monitor, monkeypatch, capsys):
    import sync_catalogue

    movies = films(make_monitor, 3)
    _patch_provider(monkeypatch, Scripted(movies, limit_after=2))
    monkeypatch.setattr(sync_catalogue, "enabled_locations", lambda: [sync_catalogue.get_location("hyderabad")])
    assert sync_catalogue.main([]) == 3                 # kept what it read, but did not finish
    out = capsys.readouterr().out
    # The scheduled (budgeted) sync: the last film, refused after two others
    # answered, is the run's limit — deferred to the next sync, not failed.
    assert "rate limited (HTTP 429): 1 refresh(es) skipped" in out
    assert ("::warning::Hyderabad catalogue details could not be fully refreshed for 1 movie(s). BookMyShow "
            "rate-limited the refresh (HTTP 429); the detail pass stopped and skipped 1 movie refresh(es).") in out
    state = catalogue.sync_state("hyderabad")
    assert state["status"] is SyncStatus.PARTIAL and "rate-limited" in state["message"]


def test_skipped_refreshes_are_counted_and_not_described_as_kept_detail(make_monitor, monkeypatch):
    movies = films(make_monitor, 6)
    _patch_provider(monkeypatch, Scripted(movies, limit_after=2))
    result = catalogue.sync_region("hyderabad")
    assert (result["detailed"], result["failed"], result["partial"], result["deferred"]) == (2, 1, 0, 3)
    message = catalogue.sync_state("hyderabad")["message"]
    assert "for 4 movie(s)" in message and "skipped 3 movie refresh(es)" in message
    assert "kept" not in message                                     # most of them were never detailed


# ──────────────────────────────────────────────────────────────────────────
# Nothing good is overwritten, and nothing is dated as refreshed
# ──────────────────────────────────────────────────────────────────────────
def detailed_then_stale(make_monitor, monkeypatch):
    a = films(make_monitor, 1)[0]
    p = RealDetail([a], [FakeResponse(200, build_payload(shows(D1)))])
    _patch_provider(monkeypatch, p)
    catalogue.sync_region("hyderabad")
    good = dict(entry(a))
    record = dict(explorer_snapshot.load()["movies"][a.id])
    advance(monkeypatch, 7)                                           # past DETAIL_TTL
    return a, good, record


@pytest.mark.parametrize("answers", [
    [R429, R429, R429],                                                # terminal 429
    [FakeResponse(503)] * 3,                                           # terminal 5xx
], ids=["429", "503"])
def test_a_failed_refresh_keeps_the_last_good_detail_and_its_times(make_monitor, monkeypatch, answers):
    a, good, record = detailed_then_stale(make_monitor, monkeypatch)
    _patch_provider(monkeypatch, RealDetail([a], answers))
    catalogue.sync_region("hyderabad")
    now = entry(a)
    for key in ("venues", "listings", "bookable_dates", "showtime_count", "resolved_at"):
        assert now[key] == good[key], key
    kept = explorer_snapshot.load()["movies"][a.id]
    # The Explorer drops shows on dates already past (the clock crossed
    # midnight); the record itself — its read time and theatres — is kept.
    assert kept["read_at"] == record["read_at"] and kept["venues"] == record["venues"]


def test_an_incomplete_refresh_never_replaces_good_detail(make_monitor, monkeypatch):
    """Codex's first destructive path: a partial read used to be stored over
    the good entry (fewer theatres, a new resolved_at) and over the
    Explorer's record (a new read_at)."""
    a, good, record = detailed_then_stale(make_monitor, monkeypatch)
    a = replace(a, variants=(("ET00999901", "4DX 3D"),))
    _patch_provider(monkeypatch, RealDetail([a], [FakeResponse(200, build_payload([])), R429, R429, R429]))
    catalogue.sync_region("hyderabad")
    now = entry(a)
    assert catalogue.venues_from_entry(now) and now["venues"] == good["venues"]
    assert now["listings"] == good["listings"] and now["resolved_at"] == good["resolved_at"]
    assert explorer_snapshot.load()["movies"][a.id]["read_at"] == record["read_at"]
    assert now["detail_failed_at"]                                     # tried, and failed — that is all


def test_a_sibling_change_on_a_skipped_film_keeps_its_detail_until_a_complete_read(make_monitor, monkeypatch):
    """Codex's second destructive path: the listing naming new siblings used
    to empty the film's detail before it was re-read — and a throttled pass
    never re-read it."""
    blocker, film = films(make_monitor, 2)
    _patch_provider(monkeypatch, RealDetail([film], [FakeResponse(200, build_payload(shows(D1)))]))
    catalogue.sync_region("hyderabad")
    good = dict(entry(film))
    advance(monkeypatch, 7)

    # A new film (never detailed, listed first) is refused; the grown one is skipped.
    grown = replace(film, variants=(("ET00999901", "IMAX 3D"),))
    _patch_provider(monkeypatch, Scripted([blocker, grown], always_429={"Film 0"}))
    result = catalogue.sync_region("hyderabad")
    assert result["deferred"] == 1                                     # the film was skipped this sync
    now = entry(film)
    assert now["venues"] == good["venues"] and now["resolved_at"] == good["resolved_at"]
    assert now["detail_stale"] is True and catalogue.is_stale(now)
    assert catalogue.movie_from_entry(now).variant_codes == ("ET00999901",)   # the listing's row, kept

    advance(monkeypatch, 1)
    _patch_provider(monkeypatch, Scripted([blocker, grown]))           # BookMyShow answers again
    catalogue.sync_region("hyderabad")
    fresh = entry(film)
    assert "detail_stale" not in fresh and fresh["venues"] != good["venues"]   # replaced by the complete read


def test_a_first_time_partial_read_is_stored_flagged_and_retried(make_monitor, monkeypatch):
    a = films(make_monitor, 1, siblings=(("ET00999901", "4DX 3D"),))[0]
    _patch_provider(monkeypatch, RealDetail([a], [FakeResponse(200, build_payload(shows(D1))), R429, R429, R429]))
    catalogue.sync_region("hyderabad")
    first = entry(a)
    assert first["detail_incomplete"] is True and catalogue.venues_from_entry(first)
    assert explorer_snapshot.load()["movies"][a.id].get("missing_dates") == [""]
    advance(monkeypatch, 7)
    assert catalogue.is_stale(entry(a))                                # eligible again
    from monitor import ratelimit
    ratelimit.reset_memory()                                           # the next sync: a new run, a new process…
    ratelimit.install().virtual_sleep = True                           # …on the same shared cooldown (long over)
    p = RealDetail([a], [FakeResponse(200, build_payload(shows(D1))), FakeResponse(200, build_payload([]))])
    _patch_provider(monkeypatch, p)
    catalogue.sync_region("hyderabad")
    assert p.requested()[0] == (a.event_code, "") and "detail_incomplete" not in entry(a)


def test_a_film_the_city_no_longer_lists_is_still_removed(make_monitor, monkeypatch):
    a, b = films(make_monitor, 2)
    _patch_provider(monkeypatch, RealDetail([a, b], [FakeResponse(200, build_payload(shows(D1)))] * 2))
    catalogue.sync_region("hyderabad")
    _patch_provider(monkeypatch, Scripted([a], always_429={"Film 0"}))
    catalogue.sync_region("hyderabad")
    assert entry(b) is None and b.id not in explorer_snapshot.load()["movies"]


# ──────────────────────────────────────────────────────────────────────────
# Cap, rotation, recovery
# ──────────────────────────────────────────────────────────────────────────
def test_the_60_film_cap_and_never_detailed_first_are_kept(make_monitor, monkeypatch):
    movies = films(make_monitor, DETAIL_LIMIT + 5)
    p = Scripted(movies)
    _patch_provider(monkeypatch, p)
    catalogue.sync_region("hyderabad")
    assert len(p.reads) == DETAIL_LIMIT == 60
    p2 = Scripted(movies)
    _patch_provider(monkeypatch, p2)
    catalogue.sync_region("hyderabad")
    assert p2.reads == [m.title for m in movies[DETAIL_LIMIT:]]        # the five never detailed, and only them


def test_a_film_refused_every_time_does_not_hold_the_others_back(make_monitor, monkeypatch):
    """Zero progress: the first film is refused on every sync. The pass stops
    at it each time — and the next sync starts with a different film."""
    movies = films(make_monitor, 4)
    firsts = []
    for _ in range(4):
        p = Scripted(movies, always_429={"Film 0"}, limit_after=0)
        _patch_provider(monkeypatch, p)
        result = catalogue.sync_region("hyderabad")
        assert len(p.reads) == 1 and result["detailed"] == 0 and result["throttled"] is True
        firsts.append(p.reads[0])
        advance(monkeypatch, 1)
    assert sorted(firsts) == ["Film 0", "Film 1", "Film 2", "Film 3"]   # every film got its turn
    assert all(entry(m)["resolved_at"] is None for m in movies)        # none recorded as refreshed


def test_rotation_and_recovery_across_capped_syncs(make_monitor, monkeypatch):
    movies = films(make_monitor, 9)
    _patch_provider(monkeypatch, Scripted(movies))
    catalogue.sync_region("hyderabad")
    refreshed: set[str] = set()
    syncs = 0
    while refreshed != {m.title for m in movies}:                       # throttled after 3 reads, every sync
        syncs += 1
        assert syncs <= 5, f"not every film refreshed within 5 throttled syncs: {sorted(refreshed)}"
        advance(monkeypatch, 7)
        p = Scripted(movies, limit_after=3)
        _patch_provider(monkeypatch, p)
        catalogue.sync_region("hyderabad")
        assert len(p.reads) == 4                                       # 3 answered + the refused one
        refreshed |= set(p.reads[:3])
    advance(monkeypatch, 7)
    _patch_provider(monkeypatch, Scripted(movies))                     # BookMyShow answers again
    assert catalogue.sync_region("hyderabad")["status"] is SyncStatus.OK


# ──────────────────────────────────────────────────────────────────────────
# Rotation across priority groups (Codex review of eee537c, blocker 1)
# ──────────────────────────────────────────────────────────────────────────
def test_a_throttled_never_detailed_film_does_not_starve_a_stale_detailed_one(make_monitor, monkeypatch):
    """A never-detailed film (first group) refused on every sync used to be
    the only film ever requested: the stale, detailed one behind it (second
    group) was never refreshed."""
    blocked, healthy = films(make_monitor, 2)
    _patch_provider(monkeypatch, Scripted([healthy]))
    catalogue.sync_region("hyderabad")
    seeded = entry(healthy)["resolved_at"]

    reads, failures = [], []
    for _ in range(3):
        advance(monkeypatch, 7)
        p = Scripted([blocked, healthy], always_429={blocked.title})
        _patch_provider(monkeypatch, p)
        assert catalogue.sync_region("hyderabad")["throttled"] is True      # the same-pass stop is kept
        reads.append(p.reads)
        failures.append(entry(blocked)["detail_failed_at"])
    assert reads[0] == [blocked.title]                                     # never-detailed first, as before
    assert reads[1] == [healthy.title, blocked.title]                      # then the healthy film gets its turn
    assert entry(healthy)["resolved_at"] != seeded                         # and is refreshed
    assert failures == sorted(set(failures))                               # the refused one retried every sync
    assert entry(blocked)["resolved_at"] is None                           # and never recorded as refreshed

    advance(monkeypatch, 7)
    _patch_provider(monkeypatch, Scripted([blocked, healthy]))             # it answers again
    assert catalogue.sync_region("hyderabad")["status"] is SyncStatus.OK
    assert catalogue.venues_from_entry(entry(blocked)) and "detail_failed_at" not in entry(blocked)


def test_a_throttled_sibling_invalidated_film_does_not_starve_a_stale_detailed_one(make_monitor, monkeypatch):
    """The same, when the refused film is in the first group because a
    sibling change invalidated its detail."""
    grown_from, healthy = films(make_monitor, 2)
    _patch_provider(monkeypatch, Scripted([grown_from, healthy]))
    catalogue.sync_region("hyderabad")
    good = dict(entry(grown_from))
    seeded = entry(healthy)["resolved_at"]
    grown = replace(grown_from, variants=(("ET00999901", "IMAX 3D"),))

    reads = []
    for _ in range(3):
        advance(monkeypatch, 7)
        p = Scripted([grown, healthy], always_429={grown.title})
        _patch_provider(monkeypatch, p)
        catalogue.sync_region("hyderabad")
        reads.append(p.reads)
    assert reads[0] == [grown.title]
    assert reads[1] == [healthy.title, grown.title]
    assert entry(healthy)["resolved_at"] != seeded
    kept = entry(grown_from)
    assert kept["detail_stale"] is True and kept["venues"] == good["venues"]
    assert kept["resolved_at"] == good["resolved_at"] and kept["detail_failed_at"]

    advance(monkeypatch, 7)
    _patch_provider(monkeypatch, Scripted([grown, healthy]))
    assert catalogue.sync_region("hyderabad")["status"] is SyncStatus.OK
    fresh = entry(grown_from)
    assert "detail_stale" not in fresh and "detail_failed_at" not in fresh and fresh["resolved_at"] != good["resolved_at"]


# ──────────────────────────────────────────────────────────────────────────
# Provisional (first-time partial) detail is not fresh (blocker 2)
# ──────────────────────────────────────────────────────────────────────────
def test_a_first_time_partial_read_is_retried_before_the_ttl_and_cannot_report_ok(make_monitor, monkeypatch):
    a = films(make_monitor, 1, siblings=(("ET00999901", "4DX 3D"),))[0]
    partial = [FakeResponse(200, build_payload(shows(D1))), FakeResponse(503), FakeResponse(503), FakeResponse(503)]
    _patch_provider(monkeypatch, RealDetail([a], partial))
    assert catalogue.sync_region("hyderabad")["status"] is SyncStatus.PARTIAL
    provisional = entry(a)
    assert provisional["detail_incomplete"] is True and catalogue.venues_from_entry(provisional)
    assert catalogue.is_stale(provisional)                                 # provisional, not fresh

    # A listing rebuild keeps the provisional detail and its marker.
    _patch_provider(monkeypatch, RealDetail([a], []))
    catalogue.sync_region("hyderabad", detail=False)
    assert entry(a)["venues"] == provisional["venues"] and entry(a)["detail_incomplete"] is True

    # Still partial a little later: the sync re-reads it and says PARTIAL, not OK.
    advance(monkeypatch, 1)
    p = RealDetail([a], partial)
    _patch_provider(monkeypatch, p)
    result = catalogue.sync_region("hyderabad")
    assert p.requested() and result["status"] is SyncStatus.PARTIAL and result["partial"] == 1

    # Healthy 5 h 59 min after that — inside the six-hour TTL — it is retried and completed.
    advance(monkeypatch, 5 + 59 / 60)
    p = RealDetail([a], [FakeResponse(200, build_payload(shows(D1))), FakeResponse(200, build_payload([]))])
    _patch_provider(monkeypatch, p)
    result = catalogue.sync_region("hyderabad")
    assert p.requested()[0] == (a.event_code, "")
    assert result["status"] is SyncStatus.OK and result["detailed"] == 1
    done = entry(a)
    assert "detail_incomplete" not in done and "detail_failed_at" not in done and not catalogue.is_stale(done)


def test_a_legacy_incomplete_row_is_not_fresh():
    """Rows written before this change carry ``detail_incomplete`` with a
    recent ``resolved_at`` and no ``detail_failed_at``."""
    now = catalogue.to_iso(catalogue.now_ist())
    assert catalogue.is_stale({"resolved_at": now, "detail_incomplete": True})
    assert not catalogue.is_stale({"resolved_at": now})


# ──────────────────────────────────────────────────────────────────────────
# The Explorer record is guarded on its own (blocker 3)
# ──────────────────────────────────────────────────────────────────────────
def _listing_only(movie):
    """Split cache: the catalogue row for ``movie`` is listing-only."""
    data = catalogue.load_catalogue("bookmyshow")
    data["movies"] = [catalogue.entry_from_movie(movie) if catalogue.movie_from_entry(e).id == movie.id else e
                      for e in data["movies"]]
    catalogue.save_catalogue(data, mirror=False, platform="bookmyshow")


def test_an_incomplete_refresh_keeps_a_complete_explorer_record_when_the_catalogue_row_is_unresolved(
        make_monitor, monkeypatch):
    a = films(make_monitor, 1, siblings=(("ET00999901", "4DX 3D"),))[0]
    complete = [FakeResponse(200, build_payload(shows(D1))), FakeResponse(200, build_payload([]))]
    _patch_provider(monkeypatch, RealDetail([a], complete))
    catalogue.sync_region("hyderabad")
    good = dict(explorer_snapshot.load()["movies"][a.id])
    assert "missing_dates" not in good and good["venues"]
    _listing_only(a)
    assert not catalogue.is_detailed(entry(a))

    advance(monkeypatch, 1)
    partial = [FakeResponse(200, build_payload(shows(D2), bookable_dates=(D2,), closed_dates=())), FakeResponse(503), FakeResponse(503), FakeResponse(503)]
    _patch_provider(monkeypatch, RealDetail([a], partial))
    assert catalogue.sync_region("hyderabad")["status"] is SyncStatus.PARTIAL
    kept = explorer_snapshot.load()["movies"][a.id]
    assert kept["read_at"] == good["read_at"] and kept["venues"] == good["venues"]
    assert kept["shows"] == good["shows"] and "missing_dates" not in kept
    assert entry(a)["detail_incomplete"] is True                           # the catalogue's own fallback

    advance(monkeypatch, 1)
    _patch_provider(monkeypatch, RealDetail([a], [FakeResponse(200, build_payload(shows(D2), bookable_dates=(D2,), closed_dates=())),
                                                  FakeResponse(200, build_payload([], bookable_dates=(D2,),
                                                                                  closed_dates=()))]))
    assert catalogue.sync_region("hyderabad")["status"] is SyncStatus.OK
    replaced = explorer_snapshot.load()["movies"][a.id]
    assert replaced["read_at"] != good["read_at"] and "missing_dates" not in replaced
    assert {s[1] for s in replaced["shows"]} == {D2}
    assert "detail_incomplete" not in entry(a)


def test_a_partial_read_is_kept_for_the_explorer_where_no_complete_record_is_offered(make_monitor, monkeypatch):
    a = films(make_monitor, 1, siblings=(("ET00999901", "4DX 3D"),))[0]
    _patch_provider(monkeypatch, RealDetail([a], [FakeResponse(200, build_payload(shows(D1))),
                                                  FakeResponse(200, build_payload([]))]))
    catalogue.sync_region("hyderabad")
    old = explorer_snapshot.load()["movies"][a.id]
    _listing_only(a)
    advance(monkeypatch, explorer_snapshot.MAX_AGE.total_seconds() / 3600 + 1)   # no longer offered
    _patch_provider(monkeypatch, RealDetail([a], [FakeResponse(200, build_payload(shows(D1))),
                                                  FakeResponse(503), FakeResponse(503), FakeResponse(503)]))
    catalogue.sync_region("hyderabad")
    now = explorer_snapshot.load()["movies"][a.id]
    assert now["read_at"] != old["read_at"] and now["missing_dates"] == [""]   # partial, and says so


# ──────────────────────────────────────────────────────────────────────────
# The Explorer decision is made at publication, record by record
# (Codex review of 32f0c2b)
# ──────────────────────────────────────────────────────────────────────────
class PartialAfter:
    """Answers every film with a usable but partial read (one failed date),
    the clock moving ``seconds`` while the read is under way."""

    def __init__(self, movies, monkeypatch, seconds=0):
        self.movies, self.monkeypatch, self.seconds = movies, monkeypatch, seconds

    def list_movies(self, slug):
        return list(self.movies)

    def fetch(self, film, dates=None):
        from monitor.models import ReadFailure

        self.monkeypatch.setattr(suite, "SUITE_NOW", suite.SUITE_NOW + timedelta(seconds=self.seconds))
        return Snapshot(film, [Venue(f"P-{film.event_code}", "Partial Theatre")], [],
                        failures=[ReadFailure(film.event_code, D2, "HTTP 503")],
                        fetched_at=catalogue.now_ist())


def _seed_complete(make_monitor, monkeypatch, n=1):
    movies = films(make_monitor, n)
    _patch_provider(monkeypatch, RealDetail(movies, [FakeResponse(200, build_payload(shows(D1)))] * n))
    catalogue.sync_region("hyderabad")
    records = explorer_snapshot.load()["movies"]
    for m in movies:
        assert "missing_dates" not in records[m.id] and records[m.id]["venues"] and records[m.id]["shows"]
        _listing_only(m)
    return movies, {m.id: dict(records[m.id]) for m in movies}


def _age_to(monkeypatch, read_at, age):
    monkeypatch.setattr(suite, "SUITE_NOW", catalogue.parse_iso(read_at) + age)


MAX = explorer_snapshot.MAX_AGE
SECOND = timedelta(seconds=1)


def test_a_complete_record_that_expires_during_the_pass_gives_way_to_the_partial_read(make_monitor, monkeypatch):
    (a,), good = _seed_complete(make_monitor, monkeypatch)
    _age_to(monkeypatch, good[a.id]["read_at"], MAX - SECOND)              # 29 h 59 min 59 s at the start
    _patch_provider(monkeypatch, PartialAfter([a], monkeypatch, seconds=2))  # 30 h 00 min 01 s at publication
    assert catalogue.sync_region("hyderabad")["status"] is SyncStatus.PARTIAL
    published = explorer_snapshot.movie_record(a.id)
    assert published is not None                                            # a usable fallback is offered
    assert published["missing_dates"] == [D2] and list(published["venues"]) == [f"P-{a.event_code}"]
    assert published["read_at"] == catalogue.to_iso(catalogue.now_ist())   # the read's own time


@pytest.mark.parametrize("age", [MAX - SECOND, MAX], ids=["29h59m59s", "30h-exactly"])
def test_a_complete_record_is_kept_through_exactly_30_hours_then_replaced_by_a_complete_read(
        make_monitor, monkeypatch, age):
    (a,), good = _seed_complete(make_monitor, monkeypatch)
    _age_to(monkeypatch, good[a.id]["read_at"], age)
    _patch_provider(monkeypatch, PartialAfter([a], monkeypatch))
    catalogue.sync_region("hyderabad")
    kept = explorer_snapshot.load()["movies"][a.id]
    assert kept["read_at"] == good[a.id]["read_at"] and kept["venues"] == good[a.id]["venues"]
    assert "missing_dates" not in kept and explorer_snapshot.movie_record(a.id) is not None

    advance(monkeypatch, 1)                                                 # a complete read replaces it
    _patch_provider(monkeypatch, Scripted([a]))
    assert catalogue.sync_region("hyderabad")["status"] is SyncStatus.OK
    replaced = explorer_snapshot.movie_record(a.id)
    assert replaced["read_at"] == catalogue.to_iso(catalogue.now_ist()) and "missing_dates" not in replaced
    assert list(replaced["venues"]) == [f"V-{a.title}"]


def test_one_malformed_record_does_not_disable_protection_for_another_film(make_monitor, monkeypatch):
    from config import store

    (a, b), good = _seed_complete(make_monitor, monkeypatch, n=2)
    data = explorer_snapshot.load()
    data["movies"][b.id] = {**data["movies"][b.id], "read_at": 0}          # b's record is malformed
    store.write_json(explorer_snapshot.path(), data, mirror=False, message="test")
    advance(monkeypatch, 1)
    _patch_provider(monkeypatch, PartialAfter([a, b], monkeypatch))
    assert catalogue.sync_region("hyderabad")["status"] is SyncStatus.PARTIAL
    records = explorer_snapshot.load()["movies"]
    assert records[a.id]["read_at"] == good[a.id]["read_at"]                # a's complete record is kept
    assert records[a.id]["venues"] == good[a.id]["venues"] and "missing_dates" not in records[a.id]
    assert records[a.id]["shows"] == [s for s in good[a.id]["shows"] if s[1] >= catalogue.now_ist().strftime("%Y%m%d")]
    fallback = explorer_snapshot.movie_record(b.id)                         # b has no usable complete record:
    assert fallback is not None and fallback["missing_dates"] == [D2]       # its partial read is published
    assert fallback["read_at"] == catalogue.to_iso(catalogue.now_ist())
