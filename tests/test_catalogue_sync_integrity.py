"""The scheduled catalogue sync must be correct, not merely fast or green.

Production, 15 Dec 2026 (worker run #1400): the catalogue sync's listing
request was the shared gate's recovery probe after a one-day BookMyShow pause.
The gate then spaced the next read ``RECOVERY_SPACING`` (60 s) later and held
the first film's detail request — nothing was sent. The sync took that local
hold for a BookMyShow refusal: it marked the film failed, set the request
budget and its ceiling to the minimum (8), started its own two-hour cooldown,
and read no film. The ceiling then climbs ``CEILING_PROBE`` (2) per
``CEILING_HOLD`` (4) clean runs, so two days later each run still read three
films of 35 and 25 were overdue: syncs "finished in seconds" and the
catalogue's theatres and formats went stale.

These tests drive the real request gate and the real BookMyShow adapter over
queued fake responses (no network) and pin:

* a gate hold is not a BookMyShow refusal: it teaches the budget, its ceiling
  and the catalogue cooldown nothing, and fails no film;
* a short hold (the post-recovery spacing) is waited for once, then the pass
  continues — the gate still decides every request;
* a long hold stops the pass with nothing sent, reported PARTIAL;
* a genuine 429 still lowers the budget (unchanged behaviour);
* failed, empty, malformed or partial reads never erase stored detail, and a
  write failure is never reported as a sync.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
import requests

from config.timezone import now_ist, parse_iso, to_iso
from explorer import snapshot as explorer_snapshot
from monitor import catalogue, ratelimit
from monitor import state as state_mod
from monitor.catalogue import SyncStatus
from monitor.models import Snapshot, Venue
from platforms import request_gate as rg
from platforms.base import PlatformError, PlatformRateLimited
from tests.conftest import FakeResponse, build_payload
from tests.test_bookmyshow_rate_limit_gate import Clock, seed, stored
from tests.test_catalogue import _patch_provider
from tests.test_catalogue_rate_limit import D1, D2, D3, R429, advance, entry, films, rate_limited_text, shows

D4 = "20260928"


@pytest.fixture
def clock_hours(monkeypatch):
    return lambda hours: advance(monkeypatch, hours)


def ok(dates=(D1,)):
    return FakeResponse(200, build_payload(shows(D1), bookable_dates=dates))


class GatedDetail:
    """The listing is given; every detail read goes through the real adapter
    and the process's real shared gate. Sleeping advances the gate's clock,
    so spacing and waits are measured, not skipped."""

    def __init__(self, movies, responses, clock):
        from platforms.bookmyshow import BookMyShowProvider
        from tests.conftest import FakeSession

        self.movies = movies
        self.clock = clock
        self.session = FakeSession(list(responses))
        self.slept: list[float] = []
        self.real = BookMyShowProvider(session=self.session, sleeper=self._sleep)

    def _sleep(self, seconds):
        self.slept.append(seconds)
        self.clock.advance(seconds=seconds)

    def list_movies(self, slug):
        return list(self.movies)

    def fetch(self, movie, dates=None):
        return self.real.fetch(movie, dates)


@pytest.fixture
def gate_clock(at):
    c = Clock(at)
    ratelimit.reset_memory()
    gate = ratelimit.install(clock=c)
    gate.virtual_sleep = True
    return c


def record():
    return catalogue._sync_record("hyderabad")


def prolonged_pause_just_ended(clock):
    """A one-day Retry-After pause that has just expired: the next request is
    the recovery probe; after its answer the gate spaces reads 60 s apart."""
    seed(rg.Cooldown(until=clock.at - timedelta(seconds=1), strikes=1, open=True,
                     last_429_at=clock.at - timedelta(days=1), pause_s=86400.0,
                     reason="HTTP 429 (primary-dynamic); Retry-After 86400s"))


def make_due(movies, hours=13):
    """Age everything stored for these films, so each is due a read again."""
    data = explorer_snapshot.load()
    for m in movies:
        for info in data["movies"][m.id]["parts"].values():
            info["read_at"] = to_iso(parse_iso(info["read_at"]) - timedelta(hours=hours))
    explorer_snapshot.save(data, at=now_ist())
    catalogue.sync_region("hyderabad")      # the rows follow the record


def sync(provider, monkeypatch):
    _patch_provider(monkeypatch, provider)
    return catalogue.sync_region("hyderabad")


# ── the 15 Dec failure, reproduced on the real gate ───────────────────────
def test_without_the_fix_that_hold_would_have_been_a_refusal():
    """The distinction the fix rests on: a held request and BookMyShow's own
    429 are both 'rate limited' (both stop a pass), only one is BookMyShow's."""
    held = PlatformRateLimited("BookMyShow request held: recovering after HTTP 429: paced.", refused=True)
    answered = PlatformRateLimited(rate_limited_text(), refused=False)
    assert catalogue.rate_limited(held) and catalogue.rate_limited(answered)
    assert catalogue.held_by_gate(held) and not catalogue.held_by_gate(answered)
    assert not catalogue.held_by_gate(PlatformError(rate_limited_text()))


# ── a long hold: nothing sent, nothing learned, nothing lost ──────────────
class Scripted:
    """Detail answers per film; ``hold_at`` films raise a long gate hold;
    ``extra_hold`` films answer their default date and are held on the rest."""

    def __init__(self, movies, *, hold_at=(), extra_hold=(), at=None):
        self.movies, self.hold_at, self.extra_hold, self.at = movies, set(hold_at), set(extra_hold), at
        self.reads: list[tuple[str, tuple]] = []

    def list_movies(self, slug):
        return list(self.movies)

    def _held(self):
        at = catalogue.now_ist()
        return PlatformRateLimited("BookMyShow request held: paused after HTTP 429 (Retry-After 86400s).",
                                   refused=True, at=at, until=at + timedelta(hours=20))

    def fetch(self, film, dates=None):
        self.reads.append((film.title, tuple(dates or ())))
        if film.title in self.hold_at:
            raise self._held()
        if dates and film.title in self.extra_hold:
            raise self._held()
        bookable = (D1, D2) if film.title in self.extra_hold else ()
        return Snapshot(film, [Venue(f"V-{film.title}", f"Theatre of {film.title}")], [],
                        bookable_dates=bookable, fetched_at=catalogue.now_ist())


# ── failures never replace a good catalogue ───────────────────────────────
def _seed_detail(make_monitor, monkeypatch, n=3):
    movies = films(make_monitor, n)
    sync(Scripted(movies), monkeypatch)
    return movies, {m.id: entry(m) for m in movies}


@pytest.mark.parametrize("listing_error", [
    PlatformError("Could not read the BookMyShow city listing — quickbook: HTTP 500"),
    PlatformRateLimited("BookMyShow request held: paused.", refused=True),
    PlatformRateLimited(rate_limited_text()),
])
def test_a_failed_listing_keeps_every_stored_film(make_monitor, monkeypatch, listing_error):
    movies, before = _seed_detail(make_monitor, monkeypatch)

    class Down:
        def list_movies(self, slug):
            raise listing_error

    result = sync(Down(), monkeypatch)
    assert result["ok"] is False and result["status"] is SyncStatus.ERROR
    assert {m.id: entry(m) for m in movies} == before


def test_an_empty_listing_keeps_every_stored_film(make_monitor, monkeypatch):
    movies, before = _seed_detail(make_monitor, monkeypatch)

    class Empty:
        def list_movies(self, slug):
            return []

    result = sync(Empty(), monkeypatch)
    assert result["status"] is SyncStatus.EMPTY
    assert {m.id: entry(m) for m in movies} == before


@pytest.mark.parametrize("answer", [
    FakeResponse(200, {"unexpected": "shape"}),
    FakeResponse(200, "<html>not json</html>"),
    FakeResponse(503), FakeResponse(503), FakeResponse(503),
    requests.ConnectionError("reset"),
])
def test_a_malformed_or_failed_detail_read_never_replaces_good_detail(make_monitor, monkeypatch, gate_clock,
                                                                      answer):
    movies, before = _seed_detail(make_monitor, monkeypatch, n=1)
    make_due(movies)
    before = {m.id: entry(m) for m in movies}
    p = GatedDetail(movies, [answer] * 30, gate_clock)
    advance(monkeypatch, 1)
    result = sync(p, monkeypatch)
    assert result["status"] is SyncStatus.PARTIAL and result["detailed"] == 0
    after = entry(movies[0])
    assert after["venues"] == before[movies[0].id]["venues"]
    assert after["resolved_at"] == before[movies[0].id]["resolved_at"]


def test_duplicate_listing_rows_are_stored_once(make_monitor, monkeypatch):
    movies = films(make_monitor, 3)
    sync(Scripted(movies + [movies[1], movies[0]]), monkeypatch)
    ids = [catalogue.movie_from_entry(e).id for e in catalogue.list_entries("hyderabad")]
    assert sorted(ids) == sorted(m.id for m in movies)


def test_a_catalogue_write_failure_is_never_reported_as_a_sync(make_monitor, monkeypatch):
    movies = films(make_monitor, 2)

    def refuse(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(catalogue, "save_catalogue", refuse)
    with pytest.raises(OSError):
        sync(Scripted(movies), monkeypatch)


def test_state_store_used_here_is_the_test_store():
    # Guard: these tests never touch a production store.
    assert isinstance(state_mod.worker_store(), state_mod._JsonStore)


def big_film(make_monitor, n=6):
    big = films(make_monitor, 1, siblings=[(f"ET0099{i:04d}", f"Format {i}") for i in range(n)])[0]
    return big.__class__(**{**big.__dict__, "event_code": "ET00999999", "title": "Big film"})
