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
    text = rate_limited_text()
    assert text == "Could not reach BookMyShow after 3 attempts — HTTP 429 (rate limited)."
    assert catalogue.rate_limited(text) and catalogue.rate_limited(PlatformError(text))
    for other in ("HTTP 429 (rate limited)", "Could not reach BookMyShow after 3 attempts — HTTP 503 "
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
    assert p.requested() == [(a.event_code, "")] * 3                  # b never asked
    assert result["throttled"] is True and result["failed"] == 1 and result["deferred"] == 1


def test_a_429_in_a_sibling_of_the_default_read_stops_before_any_extra_date(make_monitor, monkeypatch):
    a, b = films(make_monitor, 2, siblings=(("ET00999901", "4DX 3D"),))
    payload = build_payload(shows(D1), bookable_dates=(D1, D2, D3))
    p = RealDetail([a, b], [FakeResponse(200, payload), R429, R429, R429])
    _patch_provider(monkeypatch, p)
    result = catalogue.sync_region("hyderabad")
    assert p.requested() == [(a.event_code, ""), ("ET00999901", ""), ("ET00999901", ""), ("ET00999901", "")]
    assert result["throttled"] is True and result["partial"] == 1 and result["deferred"] == 1


def test_a_429_on_one_extra_date_stops_the_pass(make_monitor, monkeypatch):
    a, b = films(make_monitor, 2)
    p = RealDetail([a, b], [FakeResponse(200, build_payload(shows(D1), bookable_dates=(D1, D2, D3))),
                            FakeResponse(200, build_payload(shows(D2), bookable_dates=(D1, D2, D3))),
                            R429, R429, R429])
    _patch_provider(monkeypatch, p)
    result = catalogue.sync_region("hyderabad")
    assert p.requested() == [(a.event_code, ""), (a.event_code, D2), (a.event_code, D3),
                             (a.event_code, D3), (a.event_code, D3)]
    assert result["throttled"] is True and result["deferred"] == 1


def test_a_429_in_a_sibling_of_an_extra_date_response_stops_the_pass(make_monitor, monkeypatch):
    a, b = films(make_monitor, 2, siblings=(("ET00999901", "4DX 3D"),))
    p = RealDetail([a, b], [FakeResponse(200, build_payload(shows(D1), bookable_dates=(D1, D2))),
                            FakeResponse(200, build_payload([], bookable_dates=(D1, D2))),   # sibling, D1
                            FakeResponse(200, build_payload(shows(D2), bookable_dates=(D1, D2))),
                            R429, R429, R429])                                           # sibling, D2
    _patch_provider(monkeypatch, p)
    result = catalogue.sync_region("hyderabad")
    assert [e for e, _ in p.requested()] == [a.event_code, "ET00999901", a.event_code] + ["ET00999901"] * 3
    assert result["throttled"] is True and result["deferred"] == 1


def test_an_extra_date_read_that_raises_429_stops_the_pass(make_monitor, monkeypatch):
    a, b = films(make_monitor, 2)
    p = RealDetail([a, b], [FakeResponse(200, build_payload(shows(D1), bookable_dates=(D1, D2))),
                            R429, R429, R429])
    _patch_provider(monkeypatch, p)
    result = catalogue.sync_region("hyderabad")
    assert p.requested() == [(a.event_code, ""), (a.event_code, D2), (a.event_code, D2), (a.event_code, D2)]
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
    assert result == {"ok": True, "status": SyncStatus.OK, "movies": 2, "detailed": 2, "failed": 0, "partial": 0}
    assert catalogue.sync_state("hyderabad")["status"] is SyncStatus.OK
    assert all(not e.get("detail_incomplete") for e in catalogue.list_entries("hyderabad"))


def test_on_demand_reads_are_unchanged_by_the_scheduled_stop(make_monitor, monkeypatch):
    """``refresh_entry`` (the page's own read) still asks for the extra dates
    after a default read that carried a 429; only the scheduled pass stops."""
    a = films(make_monitor, 1, siblings=(("ET00999901", "4DX 3D"),))[0]
    p = RealDetail([a], [FakeResponse(200, build_payload(shows(D1), bookable_dates=(D1, D2))), R429, R429, R429,
                         FakeResponse(200, build_payload(shows(D2))), FakeResponse(200, build_payload([]))])
    snapshot = catalogue.read_detail(p, a)
    assert (a.event_code, D2) in p.requested() and catalogue.snapshot_rate_limited(snapshot)


# ──────────────────────────────────────────────────────────────────────────
# Reporting
# ──────────────────────────────────────────────────────────────────────────
def test_a_429_on_the_last_film_is_reported_as_throttled_with_nothing_skipped(make_monitor, monkeypatch, capsys):
    import sync_catalogue

    movies = films(make_monitor, 3)
    _patch_provider(monkeypatch, Scripted(movies, limit_after=2))
    monkeypatch.setattr(sync_catalogue, "enabled_locations", lambda: [sync_catalogue.get_location("hyderabad")])
    assert sync_catalogue.main([]) == 0
    out = capsys.readouterr().out
    assert "rate limited (HTTP 429): 0 refresh(es) skipped" in out
    assert ("::warning::Hyderabad catalogue details could not be fully refreshed for 1 movie(s). BookMyShow "
            "rate-limited the refresh (HTTP 429); the detail pass stopped and skipped 0 movie refresh(es).") in out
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
