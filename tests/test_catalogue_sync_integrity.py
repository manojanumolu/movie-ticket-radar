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

from monitor import catalogue, ratelimit
from monitor import state as state_mod
from monitor.catalogue import SyncStatus
from monitor.models import Snapshot, Venue
from platforms import request_gate as rg
from platforms.base import PlatformError, PlatformRateLimited
from tests.conftest import FakeResponse, build_payload
from tests.test_bookmyshow_rate_limit_gate import Clock, seed, stored
from tests.test_catalogue import _patch_provider
from tests.test_catalogue_rate_limit import D1, D2, R429, entry, films, rate_limited_text, shows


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


def sync(provider, monkeypatch):
    _patch_provider(monkeypatch, provider)
    return catalogue.sync_region("hyderabad", budgeted=True)


# ── the 15 Dec failure, reproduced on the real gate ───────────────────────
def test_the_spacing_after_recovery_is_waited_for_not_learned_as_a_refusal(make_monitor, monkeypatch,
                                                                           gate_clock, capsys):
    movies = films(make_monitor, 6)
    prolonged_pause_just_ended(gate_clock)
    p = GatedDetail(movies, [ok()] * 7, gate_clock)
    p.real.fetch(movies[0])                     # the listing's request: the recovery probe, answered
    assert stored().open and stored().next_slot_at > gate_clock.at          # reads now spaced
    result = sync(p, monkeypatch)
    sent = len(p.session.calls) - 1
    assert sent == 6                                                        # every film read once
    assert result["status"] is SyncStatus.OK and result["detailed"] == 6 and result["failed"] == 0
    assert "held" not in result and "throttled" not in result
    out = capsys.readouterr().out
    assert "waiting at this request" in out                                 # the gate waited for the slot
    rec = record()
    assert not rec.get("rate_limited_at") and rec.get("request_ceiling") is None
    assert rec["request_budget"] == catalogue.BUDGET_START                   # not cut to BUDGET_MIN
    assert all(not entry(m).get("detail_failed_at") for m in movies)
    assert "outcome: OK" in out and "sent 6, answered 6" in out


def test_without_the_fix_that_hold_would_have_been_a_refusal():
    """The distinction the fix rests on: a held request and BookMyShow's own
    429 are both 'rate limited' (both stop a pass), only one is BookMyShow's."""
    held = PlatformRateLimited("BookMyShow request held: recovering after HTTP 429: paced.", refused=True)
    answered = PlatformRateLimited(rate_limited_text(), refused=False)
    assert catalogue.rate_limited(held) and catalogue.rate_limited(answered)
    assert catalogue.held_by_gate(held) and not catalogue.held_by_gate(answered)
    assert not catalogue.held_by_gate(PlatformError(rate_limited_text()))


# ── a long hold: nothing sent, nothing learned, nothing lost ──────────────
def test_a_long_pause_at_the_first_film_sends_nothing_and_changes_no_budget(make_monitor, monkeypatch,
                                                                            gate_clock):
    movies = films(make_monitor, 4)
    sync(GatedDetail(movies, [ok()] * 4, gate_clock), monkeypatch)          # all four detailed
    before = {m.id: entry(m) for m in movies}
    rec = record()
    catalogue._record_sync("hyderabad", SyncStatus.OK, "", movie_count=4, mirror=False,
                           extra={**{k: rec.get(k) for k in catalogue.CARRIED},
                                  "request_budget": 30, "request_ceiling": 30})
    seed(rg.Cooldown(until=gate_clock.at + timedelta(days=1), strikes=1, open=True,
                     last_429_at=gate_clock.at, pause_s=86400.0, reason="HTTP 429; Retry-After 86400s"))
    monkeypatch.setattr(catalogue, "_needs_refresh", lambda e, at: True)     # every film due
    p = GatedDetail(movies, [], gate_clock)
    result = sync(p, monkeypatch)
    assert p.session.calls == []                                            # nothing sent
    assert result["status"] is SyncStatus.PARTIAL and result.get("held") and result["deferred"] == 4
    rec = record()
    assert (rec["request_budget"], rec["request_ceiling"]) == (30, 30)      # unchanged
    assert not rec.get("rate_limited_at")                                   # no catalogue cooldown
    assert "rate-limit gate held" in rec["message"]
    for m in movies:
        after = entry(m)
        assert not after.get("detail_failed_at")
        assert after["venues"] == before[m.id]["venues"] and after["resolved_at"] == before[m.id]["resolved_at"]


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


def test_a_long_hold_mid_pass_keeps_the_rest_queued_and_the_budget(make_monitor, monkeypatch):
    movies = films(make_monitor, 6)
    p = Scripted(movies, hold_at={"Film 2"})
    result = sync(p, monkeypatch)
    assert [t for t, _ in p.reads] == ["Film 0", "Film 1", "Film 2"]
    assert result["status"] is SyncStatus.PARTIAL and result["held"] and result["deferred"] == 4
    assert result["detailed"] == 2 and result["failed"] == 0
    rec = record()
    assert rec["request_budget"] == catalogue.BUDGET_START and rec.get("request_ceiling") is None
    assert not rec.get("rate_limited_at") and not entry(movies[2]).get("detail_failed_at")


def test_a_hold_on_the_further_dates_keeps_the_default_date_and_stops(make_monitor, monkeypatch):
    movies = films(make_monitor, 3)
    p = Scripted(movies, extra_hold={"Film 0"})
    result = sync(p, monkeypatch)
    assert [t for t, _ in p.reads] == ["Film 0", "Film 0"]                 # default, then the held extra
    assert result.get("held") and result["deferred"] == 2 and result["partial"] == 1
    assert entry(movies[0])["venues"] and not entry(movies[0]).get("detail_failed_at")
    assert not record().get("rate_limited_at")


def test_a_genuine_429_still_lowers_the_budget_and_starts_the_cooldown(make_monitor, monkeypatch):
    movies = films(make_monitor, 6)

    class Answer429(Scripted):
        def fetch(self, film, dates=None):
            if film.title == "Film 3":
                self.reads.append((film.title, ()))
                raise PlatformError(rate_limited_text())
            return super().fetch(film, dates)

    result = sync(Answer429(movies), monkeypatch)
    assert result.get("throttled") and not result.get("held")
    rec = record()
    assert rec["rate_limited_at"] and rec["request_budget"] == rec["request_ceiling"] < catalogue.BUDGET_START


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
    monkeypatch.setattr(catalogue, "_needs_refresh", lambda e, at: True)
    p = GatedDetail(movies, [answer] * 3, gate_clock)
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


def test_sync_catalogue_warns_when_details_are_overdue(monkeypatch, capsys):
    import sync_catalogue

    monkeypatch.setattr(sync_catalogue, "sync_region", lambda *a, **k: {
        "ok": True, "status": SyncStatus.PARTIAL, "movies": 35, "detailed": 3, "failed": 0, "partial": 0,
        "budget": 10, "planned": 9, "waiting": 29, "overdue": 25})
    monkeypatch.setattr(ratelimit, "require", lambda name: None)
    assert sync_catalogue.main(["--city", "hyderabad"]) == 0
    out = capsys.readouterr().out
    assert "::warning::" in out and "25 movie(s)" in out and "older than 30 h" in out


def test_state_store_used_here_is_the_test_store():
    # Guard: these tests never touch a production store.
    assert isinstance(state_mod.worker_store(), state_mod._JsonStore)


@pytest.mark.parametrize("complete,code", [(True, 0), (False, 3)])
def test_sync_catalogue_exit_code_says_whether_the_sync_finished(monkeypatch, capsys, complete, code):
    import sync_catalogue

    monkeypatch.setattr(sync_catalogue, "sync_region", lambda *a, **k: {
        "ok": True, "status": SyncStatus.PARTIAL, "complete": complete, "movies": 35, "detailed": 3,
        "failed": 0, "partial": 0, "budget": 10, "planned": 9, "waiting": 29, "overdue": 25})
    monkeypatch.setattr(ratelimit, "require", lambda name: None)
    monkeypatch.delenv(sync_catalogue.INCOMPLETE_EXIT_ENV, raising=False)
    assert sync_catalogue.main(["--city", "hyderabad"]) == code
    monkeypatch.setenv(sync_catalogue.INCOMPLETE_EXIT_ENV, "77")
    assert sync_catalogue.main(["--city", "hyderabad"]) == (0 if complete else 77)


def test_a_film_too_large_for_the_budget_does_not_block_the_rest(make_monitor, monkeypatch, capsys):
    """20 Dec 2026: a film costing ~21 requests sat second in the queue of a
    16-request run; each run read the first film, then stopped. Films that
    do not fit now wait, and smaller ones behind them use the budget; the
    large film goes when it reaches the front (the first film always goes)."""
    from tests.test_catalogue_request_budget import Counted, record

    small = films(make_monitor, 8)
    big = films(make_monitor, 1, siblings=[(f"ET0099{i:04d}", f"Format {i}") for i in range(6)])[0]
    big = big.__class__(**{**big.__dict__, "event_code": "ET00999999", "title": "Big film"})
    movies = [small[0], big, *small[1:]]
    catalogue._record_sync("hyderabad", SyncStatus.OK, "", mirror=False, extra={"request_budget": 16})
    p = Counted(movies)
    _patch_provider(monkeypatch, p)
    result = catalogue.sync_region("hyderabad", budgeted=True)
    assert catalogue.request_cost(catalogue.entry_from_movie(big)) > 16
    assert p.reads[0] == small[0].title and "Big film" not in p.reads
    assert len(p.reads) == 5                                   # 5 x 3 planned = 15 of 16, not just 1 film
    assert result["planned"] == 15 and result["waiting"] == 4
    assert "did not fit" in capsys.readouterr().out


def test_a_first_film_larger_than_the_budget_is_read_for_fewer_dates(make_monitor, monkeypatch, capsys):
    """20 Dec 2026, 17:49 IST: the large film reached the front of the queue
    and, as a run's first, was read whole — 21 requests, past BookMyShow's
    limit — and BookMyShow paused every request for a day. A run now never
    plans past its budget: the film is read for as many dates as fit."""
    from tests.test_catalogue_request_budget import Counted

    big = films(make_monitor, 1, siblings=[(f"ET0099{i:04d}", f"Format {i}") for i in range(6)])[0]
    big = big.__class__(**{**big.__dict__, "event_code": "ET00999999", "title": "Big film"})
    catalogue._record_sync("hyderabad", SyncStatus.OK, "", mirror=False, extra={"request_budget": 16})
    asked = []
    p = Counted([big])
    real = catalogue.read_detail
    monkeypatch.setattr(catalogue, "read_detail", lambda *a, **k: asked.append(k.get("max_dates")) or real(*a, **k))
    _patch_provider(monkeypatch, p)
    result = catalogue.sync_region("hyderabad", budgeted=True)
    assert asked == [2]                                        # 7 events x 2 dates = 14 <= 16 (whole: 21)
    assert result["planned"] == 14 and p.reads == ["Big film"]
    assert "reading 2 date(s) of it (14 request(s))" in capsys.readouterr().out


def test_a_film_whose_single_date_exceeds_the_budget_waits_and_sends_nothing(make_monitor, monkeypatch):
    from tests.test_catalogue_request_budget import Counted

    huge = films(make_monitor, 1, siblings=[(f"ET0098{i:04d}", f"Format {i}") for i in range(20)])[0]
    catalogue._record_sync("hyderabad", SyncStatus.OK, "", mirror=False, extra={"request_budget": 16})
    p = Counted([huge])
    _patch_provider(monkeypatch, p)
    result = catalogue.sync_region("hyderabad", budgeted=True)
    assert p.reads == [] and result["planned"] == 0 and result["waiting"] == 1


def test_after_a_refusal_the_learned_limit_keeps_a_margin():
    limit, ceiling, _ = catalogue.next_budget(20, 21, throttled=True, waiting=10, accepted=20)
    assert limit == ceiling == 20 - catalogue.REFUSAL_MARGIN
