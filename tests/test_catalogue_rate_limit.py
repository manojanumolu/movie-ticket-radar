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
from monitor.catalogue import SyncStatus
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
def test_a_non_429_sibling_failure_is_partial_and_the_pass_goes_on(make_monitor, monkeypatch):
    a, b = films(make_monitor, 2, siblings=(("ET00999901", "4DX 3D"),))
    p = RealDetail([a, b], [FakeResponse(200, build_payload(shows(D1))), FakeResponse(503), FakeResponse(503),
                            FakeResponse(503), FakeResponse(200, build_payload(shows(D1))),
                            FakeResponse(200, build_payload([]))])
    _patch_provider(monkeypatch, p)
    result = catalogue.sync_region("hyderabad")
    assert result["partial"] == 1 and result["detailed"] == 1 and "throttled" not in result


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


# ──────────────────────────────────────────────────────────────────────────
# Cap, rotation, recovery
# ──────────────────────────────────────────────────────────────────────────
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
# ──────────────────────────────────────────────────────────────────────────
# Provisional (first-time partial) detail is not fresh (blocker 2)
# ──────────────────────────────────────────────────────────────────────────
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
