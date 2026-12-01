"""The catalogue's detail pass when BookMyShow rate-limits the runner.

Evidence (Actions logs of every Catalogue sync, 15 Nov – 1 Dec 2026): until
27 Nov 09:35Z every run refreshed every movie it attempted (up to the
60-movie cap). From the 27 Nov 21:53Z run on, BookMyShow answered HTTP 429
after the first 3–9 movies, and in all seven such runs **not one later read
succeeded** (~270 movies, three requests each after the adapter's retries).
No code, workflow, lock file or runner image changed between those runs.

So the pass now stops at the first rate-limited movie instead of spending
~115 more refused requests: the remaining movies keep the detail they have,
the sync is reported PARTIAL with the reason, and the stalest are read first
on the next sync. Any other failure still skips only its own movie.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest

from monitor import catalogue
from monitor.catalogue import SyncStatus
from monitor.models import Snapshot, Venue
from platforms.base import PlatformError, PlatformNotFound
from tests.conftest import FakeResponse
from tests.test_catalogue import _patch_provider


def films(make_monitor, n):
    base = make_monitor().movie
    return [replace(base, event_code=f"ET0090{i:04d}", title=f"Film {i}", variants=()) for i in range(n)]


class Provider:
    """A listing of ``movies``; detail reads answer until ``limit_after``
    successful reads, then raise the adapter's own 429 error — like the runs
    since 27 Nov. ``fail`` maps a title to a different error."""

    def __init__(self, movies, limit_after=None, fail=None):
        self.movies = movies
        self.limit_after = limit_after
        self.fail = fail or {}
        self.reads: list[str] = []
        self.ok = 0

    def list_movies(self, slug):
        return list(self.movies)

    def fetch(self, film, dates=None):
        self.reads.append(film.title)
        if film.title in self.fail:
            raise self.fail[film.title]
        if self.limit_after is not None and self.ok >= self.limit_after:
            raise PlatformError("Could not reach BookMyShow after 3 attempts — HTTP 429 (rate limited).")
        self.ok += 1
        # Stamped like a real read: when it happened (on the test's clock).
        return Snapshot(film, [Venue(f"V{self.ok:03d}", f"Theatre {film.title}")], [],
                        fetched_at=catalogue.now_ist())


def test_the_adapter_s_429_message_is_what_the_catalogue_recognises(provider_factory, make_monitor):
    """The real BookMyShow adapter, retrying three times, then failing."""
    provider = provider_factory([FakeResponse(429), FakeResponse(429), FakeResponse(429)])
    with pytest.raises(PlatformError) as exc:
        provider.fetch(make_monitor().movie)
    assert catalogue.rate_limited(exc.value)
    assert len(provider.session.calls) == 3
    assert not catalogue.rate_limited(PlatformError("Could not reach BookMyShow after 3 attempts — HTTP 503 "
                                                    "(BookMyShow server error)."))
    assert not catalogue.rate_limited(PlatformNotFound("BookMyShow has no listing for ET1 (HTTP 404)."))


def test_a_rate_limited_pass_stops_and_keeps_every_movie_and_its_earlier_detail(make_monitor, monkeypatch):
    movies = films(make_monitor, 10)
    first = Provider(movies)
    _patch_provider(monkeypatch, first)
    assert catalogue.sync_region("hyderabad")["status"] is SyncStatus.OK          # all detailed once
    before = {m.id: catalogue.venues_from_entry(catalogue.find_entry(m.id)) for m in movies}

    # Six hours later every entry is stale; BookMyShow now allows 3 reads.
    later = catalogue.now_ist() + catalogue.DETAIL_TTL + timedelta(minutes=1)
    monkeypatch.setattr(catalogue, "now_ist", lambda: later)
    limited = Provider(movies, limit_after=3)
    _patch_provider(monkeypatch, limited)
    result = catalogue.sync_region("hyderabad")
    assert result["status"] is SyncStatus.PARTIAL
    assert result == {"ok": True, "status": SyncStatus.PARTIAL, "movies": 10, "detailed": 3,
                      "failed": 1, "partial": 0, "deferred": 6}
    assert len(limited.reads) == 4, "3 answered + the one refused: no read is spent after the refusal"
    state = catalogue.sync_state("hyderabad")
    assert state["status"] is SyncStatus.PARTIAL and "rate-limited" in state["message"]
    assert "7 movie(s)" in state["message"]
    # Nothing is lost: all 10 films are listed, each with the theatres it had.
    entries = catalogue.list_entries("hyderabad")
    assert len(entries) == 10
    for m in movies:
        assert catalogue.venues_from_entry(catalogue.find_entry(m.id)), m.title
    untouched = [m for m in movies if m.title not in limited.reads[:3]]
    assert all(catalogue.venues_from_entry(catalogue.find_entry(m.id)) == before[m.id] for m in untouched)


def test_the_next_syncs_read_the_stalest_first_and_recover_completely(make_monitor, monkeypatch):
    movies = films(make_monitor, 9)
    clock = {"now": catalogue.now_ist()}
    monkeypatch.setattr(catalogue, "now_ist", lambda: clock["now"])
    _patch_provider(monkeypatch, Provider(movies))
    catalogue.sync_region("hyderabad")
    refreshed: list[str] = []
    for _ in range(3):                                        # three rate-limited syncs, 7 h apart
        clock["now"] += catalogue.DETAIL_TTL + timedelta(hours=1)
        p = Provider(movies, limit_after=3)
        _patch_provider(monkeypatch, p)
        catalogue.sync_region("hyderabad")
        refreshed += p.reads[:3]
    assert sorted(refreshed) == sorted(m.title for m in movies), "every film refreshed across the syncs"
    clock["now"] += catalogue.DETAIL_TTL + timedelta(hours=1)
    _patch_provider(monkeypatch, Provider(movies))            # BookMyShow lets the runner through again
    assert catalogue.sync_region("hyderabad")["status"] is SyncStatus.OK
    assert catalogue.sync_state("hyderabad")["status"] is SyncStatus.OK


@pytest.mark.parametrize("error", [
    PlatformError("Could not reach BookMyShow after 3 attempts — HTTP 503 (BookMyShow server error)."),
    PlatformNotFound("BookMyShow has no listing for ET1 (HTTP 404)."),
    PlatformError("BookMyShow replied with something that isn't JSON. The endpoint may have changed."),
], ids=["5xx", "404", "not-json"])
def test_any_other_failure_still_skips_only_its_own_movie(make_monitor, monkeypatch, error):
    movies = films(make_monitor, 5)
    p = Provider(movies, fail={"Film 1": error})
    _patch_provider(monkeypatch, p)
    result = catalogue.sync_region("hyderabad")
    assert p.reads == [m.title for m in movies]
    assert result["detailed"] == 4 and result["failed"] == 1 and "deferred" not in result


def test_a_429_on_the_last_movie_defers_nothing(make_monitor, monkeypatch):
    movies = films(make_monitor, 4)
    p = Provider(movies, limit_after=3)
    _patch_provider(monkeypatch, p)
    result = catalogue.sync_region("hyderabad")
    assert result["failed"] == 1 and "deferred" not in result and len(p.reads) == 4


def test_new_films_never_detailed_are_read_before_stale_ones(make_monitor, monkeypatch):
    movies = films(make_monitor, 6)
    _patch_provider(monkeypatch, Provider(movies[:4]))
    catalogue.sync_region("hyderabad")
    later = catalogue.now_ist() + catalogue.DETAIL_TTL + timedelta(minutes=1)
    monkeypatch.setattr(catalogue, "now_ist", lambda: later)
    p = Provider(movies, limit_after=2)
    _patch_provider(monkeypatch, p)
    catalogue.sync_region("hyderabad")
    assert p.reads[:2] == ["Film 4", "Film 5"]


def test_the_cli_reports_the_deferred_movies(make_monitor, monkeypatch, capsys):
    import sync_catalogue

    movies = films(make_monitor, 6)
    _patch_provider(monkeypatch, Provider(movies, limit_after=2))
    monkeypatch.setattr(sync_catalogue, "enabled_locations",
                        lambda: [sync_catalogue.get_location("hyderabad")])
    assert sync_catalogue.main([]) == 0
    out = capsys.readouterr().out
    assert "3 kept from an earlier sync (rate limited)" in out
    assert "::warning::" in out and "for 4 movie(s)" in out
    assert "rate limited by BookMyShow: stopping the detail pass; 3 movie(s)" in out
