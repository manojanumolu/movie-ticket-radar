"""The scheduled catalogue sync's request budget, cooldown and rotation.

Production evidence (catalogue-sync runs #2–#239): from 13 Sep to 27 Nov
every run read every listed film's detail — about 140 requests at a 1.2 s
pace — and BookMyShow answered all of them. From run #230 (27 Nov) on, the
runner is refused (HTTP 429) after roughly 20–30 requests; nothing in the code or
the runner changed between #229 and #230. So the scheduled sync now plans a
small, persisted request budget per run, grows it while BookMyShow answers,
halves it on a refusal, reads nothing but the listing during a cooldown
after one, and rotates films so each is read in turn.

Request counts here are the real adapter's requests (``RealDetail`` over a
queued fake session): the budget is checked against what is actually sent.
These tests prove our own request behaviour and recovery — not that
BookMyShow will never refuse.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta

import pytest

import tests.conftest as suite
from monitor import catalogue
from monitor.catalogue import SyncStatus
from monitor.models import Snapshot, Venue
from platforms.base import PlatformError
from tests.conftest import FakeResponse, build_payload
from tests.test_catalogue import _patch_provider
from tests.test_catalogue_rate_limit import (
    D1, D2, D3, R429, RealDetail, advance, entry, films, rate_limited_text, shows,
)


def ok(day=D1, dates=(D1,)):
    return FakeResponse(200, build_payload(shows(day), bookable_dates=dates))


class Counted:
    """Every film answers completely, one request per film, unless it is
    refused; ``refuse_after`` requests per sync are answered. Counts the
    requests of each sync."""

    def __init__(self, movies, *, refuse_after=None):
        self.movies = list(movies)
        self.refuse_after = refuse_after
        self.reads: list[str] = []
        # Built before the sync: producing the adapter's text sends a request
        # through the shared gate, which would count as this sync's own.
        self.limited = rate_limited_text()

    def list_movies(self, slug):
        return list(self.movies)

    def fetch(self, film, dates=None):
        if self.refuse_after is not None and len(self.reads) >= self.refuse_after:
            self.reads.append(film.title)
            raise PlatformError(self.limited)
        self.reads.append(film.title)
        return Snapshot(film, [Venue(f"V-{film.title}", f"Theatre of {film.title}")], [],
                        fetched_at=catalogue.now_ist())          # no further dates: one request a film


def record():
    return catalogue._sync_record("hyderabad")


def sync(provider, monkeypatch, **kw):
    provider.reads = []
    _patch_provider(monkeypatch, provider)
    return catalogue.sync_region("hyderabad", budgeted=True, **kw)


# ── the cost of a film is what the adapter sends ───────────────────────────
@pytest.mark.parametrize("siblings,dates,expected", [
    ((), (D1,), 1), ((), (D1, D2, D3), 3), ((("ET00999901", "4DX 3D"),), (D1, D2, D3), 6),
    ((("ET00999901", "4DX 3D"), ("ET00999902", "IMAX 3D")), (D1, D2), 6),
])
def test_request_cost_matches_the_requests_the_real_adapter_sends(make_monitor, monkeypatch, siblings, dates,
                                                                  expected):
    [a] = films(make_monitor, 1, siblings=siblings)
    answers = [FakeResponse(200, build_payload(shows(d), bookable_dates=dates)) for d in dates
               for _ in range(1 + len(siblings))]
    p = RealDetail([a], answers)
    _patch_provider(monkeypatch, p)
    catalogue.sync_region("hyderabad")                                # unbudgeted: read it, whatever it costs
    assert len(p.requested()) == expected
    assert catalogue.request_cost(entry(a)) == expected               # the stored film, costed for next time
    never = catalogue.entry_from_movie(a)
    assert catalogue.request_cost(never) == 3 * (1 + len(siblings))   # never detailed: the full date sweep


#: Run #239's 41 films as data/catalogue.json at 4fc370a stores them, in
#: listing order: (premium siblings, dates the detail read covers).
RUN_239 = [(2, 3), (0, 3), (1, 3), (4, 3), (1, 3), (0, 3), (0, 3), (0, 3), (0, 1), (0, 3), (0, 3), (0, 3),
           (1, 3), (2, 3), (0, 3), (0, 1), (3, 3), (0, 3), (0, 3), (0, 3), (1, 3), (0, 1), (0, 3), (1, 3),
           (0, 1), (0, 2), (1, 1), (1, 2), (0, 2), (0, 2), (0, 2), (0, 1), (0, 1), (0, 1), (0, 3), (0, 1),
           (0, 1), (0, 1), (0, 1), (0, 1), (0, 1)]


def test_production_shaped_city_costs_141_requests_a_full_pass(make_monitor):
    """The old system read every film every run: 141 requests, four times a
    day. The budget starts below what #239 had answered when it was refused."""
    base = make_monitor().movie
    total = 0
    for i, (sib, d) in enumerate(RUN_239):
        film = replace(base, event_code=f"ET0091{i:04d}",
                       variants=tuple((f"ET0092{i:02d}{k:02d}", "3D") for k in range(sib)))
        e = {**catalogue.entry_from_movie(film), "resolved_at": "2026-12-03T20:00:00+05:30",
             "bookable_dates": [D1, D2, D3][:d]}
        total += catalogue.request_cost(e)
    assert total == 141
    # #239's detail order: Vrushakarma (9 requests), Alias Rukmini (3), AOT
    # (6), Eetha (3) all answered — 21 — then Ramayana's 3D sibling was
    # refused (log of run 47193171801).
    answered = 9 + 3 + 6 + 3
    assert catalogue.BUDGET_START < answered == 21


# ── the budget ─────────────────────────────────────────────────────────────
def test_the_first_budgeted_run_plans_no_more_than_the_starting_budget(make_monitor, monkeypatch):
    movies = films(make_monitor, 40)
    p = Counted(movies)
    result = sync(p, monkeypatch)
    # Never detailed, each is costed at the full three-date sweep.
    assert len(p.reads) == catalogue.BUDGET_START // 3 and result["planned"] == catalogue.BUDGET_START
    assert result["waiting"] == 40 - len(p.reads)
    assert record()["request_budget"] == min(catalogue.BUDGET_START + catalogue.BUDGET_STEP, catalogue.BUDGET_MAX)


def test_films_that_wait_keep_their_stored_detail_untouched(make_monitor, monkeypatch):
    movies = films(make_monitor, 12)
    p = Counted(movies)
    _patch_provider(monkeypatch, p)
    catalogue.sync_region("hyderabad")                               # everything detailed, unbudgeted
    before = {m.title: entry(m)["resolved_at"] for m in movies}
    advance(monkeypatch, 13)
    monkeypatch.setattr(catalogue, "BUDGET_START", 3)
    monkeypatch.setattr(catalogue, "BUDGET_MIN", 3)
    sync(p, monkeypatch)
    read = set(p.reads)
    assert len(read) == 3
    for m in movies:
        changed = entry(m)["resolved_at"] != before[m.title]
        assert changed is (m.title in read)
        assert entry(m)["venues"]                                     # nothing emptied


def test_a_budget_that_was_not_needed_is_not_raised(make_monitor, monkeypatch):
    p = Counted(films(make_monitor, 2))
    sync(p, monkeypatch)
    assert record()["request_budget"] == catalogue.BUDGET_START and record()["details_waiting"] == 0


def test_the_budget_grows_while_bookmyshow_answers_and_never_passes_its_cap(make_monitor, monkeypatch):
    p = Counted(films(make_monitor, 80))
    budgets = []
    for _ in range(25):
        sync(p, monkeypatch)
        budgets.append(record()["request_budget"])
        advance(monkeypatch, 6)
    assert budgets[0] == min(catalogue.BUDGET_START + catalogue.BUDGET_STEP, catalogue.BUDGET_MAX)
    assert max(budgets) <= catalogue.BUDGET_MAX and budgets == sorted(budgets)


# ── HTTP 429: stop, cool down, resume gradually ────────────────────────────
def test_a_refusal_stops_the_pass_sets_the_budget_to_what_was_answered_and_starts_a_cooldown(make_monitor,
                                                                                            monkeypatch):
    movies = films(make_monitor, 20)
    p = Counted(movies, refuse_after=4)
    result = sync(p, monkeypatch)
    assert p.reads == [m.title for m in movies[:5]]                   # four answered, the fifth refused, stop
    assert result["throttled"] is True and result["status"] is SyncStatus.PARTIAL
    rec = record()
    # Four films answered (3 planned requests each) before the fifth was
    # refused: BookMyShow's limit this run was 12, and that is now the
    # budget and its ceiling.
    # (REFUSAL_MARGIN under it: 10).
    assert rec["rate_limited_at"] and rec["request_budget"] == rec["request_ceiling"] == 12 - catalogue.REFUSAL_MARGIN
    assert "rate-limited" in rec["message"]


def test_a_run_inside_the_cooldown_reads_only_the_listing(make_monitor, monkeypatch):
    movies = films(make_monitor, 10)
    sync(Counted(movies, refuse_after=2), monkeypatch)
    budget = record()["request_budget"]
    advance(monkeypatch, 1)                                          # a manual dispatch an hour later
    p = Counted(movies)
    result = sync(p, monkeypatch)
    assert p.reads == [] and result["planned"] == 0 and result["waiting"] == 8
    assert result["status"] is SyncStatus.PARTIAL and "paused" in record()["message"]
    assert record()["request_budget"] == budget                     # the cooldown changes nothing
    assert record()["rate_limited_at"]                               # and it carries on


def test_after_the_cooldown_the_next_slot_resumes_where_the_last_one_stopped(make_monitor, monkeypatch):
    movies = films(make_monitor, 10)
    sync(Counted(movies, refuse_after=2), monkeypatch)              # films 0, 1 read; 2 refused
    assert "detail_failed_at" not in entry(movies[2])                # the run's limit, not the film's fault
    advance(monkeypatch, 6)                                          # the next slot
    p = Counted(movies)
    result = sync(p, monkeypatch)
    assert p.reads == [movies[2].title, movies[3].title]           # the refused film first, then the queue
    assert "throttled" not in result
    assert record()["request_budget"] == catalogue.BUDGET_MIN       # held at the ceiling the refusal showed


def test_a_cooldown_survives_between_runs_in_the_committed_file(make_monitor, monkeypatch):
    """The record lives in data/catalogue.json, which the workflow commits:
    the next run, on a fresh runner, reads it back."""
    sync(Counted(films(make_monitor, 6), refuse_after=1), monkeypatch)
    saved = json.loads(json.dumps(catalogue.load_catalogue()))       # what is committed
    budget, until = catalogue.plan_budget(saved["sync"]["hyderabad"], catalogue.now_ist())
    assert budget == 0 and until is not None
    assert catalogue.plan_budget(saved["sync"]["hyderabad"], until)[0] >= catalogue.BUDGET_MIN


@pytest.mark.parametrize("raw", [None, {}, {"request_budget": "x"}, {"request_budget": -4},
                                 {"request_budget": 10 ** 6}, {"rate_limited_at": "garbage"}])
def test_a_missing_or_unreadable_record_falls_back_to_the_starting_budget(raw):
    budget, until = catalogue.plan_budget(raw, catalogue.now_ist())
    assert until is None and catalogue.BUDGET_MIN <= budget <= catalogue.BUDGET_MAX
    if not raw or raw.get("request_budget") in ("x", None):
        assert budget == catalogue.BUDGET_START


def test_a_failed_listing_keeps_the_budget_and_the_cooldown(make_monitor, monkeypatch):
    sync(Counted(films(make_monitor, 6), refuse_after=1), monkeypatch)
    kept = {k: record()[k] for k in ("request_budget", "rate_limited_at")}

    class Down:
        def list_movies(self, slug):
            raise PlatformError("listing failed")

    _patch_provider(monkeypatch, Down())
    catalogue.sync_region("hyderabad", budgeted=True)
    assert record()["status"] == "ERROR" and {k: record()[k] for k in kept} == kept


# ── rotation: new films first, unchanged films not re-read too often ───────
def test_a_newly_listed_film_is_read_first_even_on_a_small_budget(make_monitor, monkeypatch):
    movies = films(make_monitor, 8)
    _patch_provider(monkeypatch, Counted(movies))
    catalogue.sync_region("hyderabad")
    advance(monkeypatch, 13)
    monkeypatch.setattr(catalogue, "BUDGET_START", 3)
    newcomer = replace(movies[0], event_code="ET00777777", title="Newcomer")
    p = Counted([*movies, newcomer])
    sync(p, monkeypatch)
    assert p.reads[0] == "Newcomer"


def test_a_complete_film_is_not_re_read_until_it_is_twelve_hours_old(make_monitor, monkeypatch):
    movies = films(make_monitor, 4)
    p = Counted(movies)
    sync(p, monkeypatch)
    assert len(p.reads) == 4
    advance(monkeypatch, 6)                                          # the next slot
    sync(p, monkeypatch)
    assert p.reads == []                                             # nothing unchanged is fetched again
    assert record()["status"] == "OK"
    advance(monkeypatch, 6)
    sync(p, monkeypatch)
    assert sorted(p.reads) == sorted(m.title for m in movies)


def test_a_provisional_read_is_retried_at_the_next_run_whatever_its_age(make_monitor, monkeypatch):
    [a, b] = films(make_monitor, 2)
    p = RealDetail([a, b], [ok(D1, (D1, D2)), R429, R429, R429])    # a's extra date refused → provisional
    _patch_provider(monkeypatch, p)
    catalogue.sync_region("hyderabad", budgeted=True)
    assert entry(a)["detail_incomplete"] is True
    advance(monkeypatch, 1)                                          # inside the cooldown: nothing read
    assert catalogue.plan_budget(record(), catalogue.now_ist())[0] == 0
    advance(monkeypatch, 5)                                          # the next slot: it is queued again
    assert catalogue._needs_refresh(entry(a), catalogue.now_ist())


def test_rotation_reaches_every_film_and_reads_none_twice_before_all_are_read(make_monitor, monkeypatch):
    """41 films, the budget starting small: films are first read in queue
    order — none waits behind a film read again — and all are read within
    seven slots (14 h at the two-hour schedule). A budget's leftover that no unread film fits may refresh
    a cheaper film already due (it delays no unread one: those go first
    next run)."""
    movies = films(make_monitor, 41)
    p = Counted(movies)
    seen: list[str] = []
    for _ in range(7):                                               # seven slots
        sync(p, monkeypatch)
        seen += p.reads
        advance(monkeypatch, 6)
    first_reads = list(dict.fromkeys(seen))
    assert first_reads == [m.title for m in movies]                    # first read in queue order
    assert set(seen) == {m.title for m in movies}


def test_overdue_details_make_the_run_partial_with_an_honest_message(make_monitor, monkeypatch):
    movies = films(make_monitor, 30)
    monkeypatch.setattr(catalogue, "BUDGET_START", 3)
    monkeypatch.setattr(catalogue, "BUDGET_MIN", 3)
    monkeypatch.setattr(catalogue, "BUDGET_STEP", 0)
    result = sync(Counted(movies), monkeypatch)
    assert result["status"] is SyncStatus.PARTIAL and result["overdue"] == 29
    assert "29 movie(s) have details older than 30 h or none yet" in record()["message"]


# ── PR #16's protections hold on the budgeted path ─────────────────────────
def test_a_budgeted_429_never_replaces_good_detail(make_monitor, monkeypatch):
    [a, b] = films(make_monitor, 2)
    _patch_provider(monkeypatch, RealDetail([a, b], [ok(), ok()]))
    catalogue.sync_region("hyderabad")
    good = entry(a)
    advance(monkeypatch, 13)
    _patch_provider(monkeypatch, RealDetail([a, b], [R429, R429, R429]))
    result = catalogue.sync_region("hyderabad", budgeted=True)
    assert result["throttled"] is True
    after = entry(a)
    assert after["resolved_at"] == good["resolved_at"] and after["venues"] == good["venues"]
    assert after["detail_failed_at"]


def test_the_unbudgeted_sync_is_unchanged(make_monitor, monkeypatch):
    p = Counted(films(make_monitor, 40))
    _patch_provider(monkeypatch, p)
    result = catalogue.sync_region("hyderabad")
    assert len(p.reads) == 40 and "budget" not in result and "request_budget" not in record()


def test_the_scheduled_command_runs_the_budgeted_sync(monkeypatch):
    import sync_catalogue

    seen = {}

    def fake(slug, platform, **kw):
        seen.update(kw)
        return {"ok": True, "status": SyncStatus.OK, "movies": 1, "detailed": 1, "failed": 0, "partial": 0,
                "budget": 24, "planned": 3, "waiting": 0, "overdue": 0}

    monkeypatch.setattr(sync_catalogue, "sync_region", fake)
    assert sync_catalogue.main(["--city", "hyderabad"]) == 0
    assert seen["budgeted"] is True


def test_the_pace_between_films_is_slower_than_the_old_one():
    assert catalogue.DETAIL_DELAY >= 4.0 > 1.2
    assert catalogue.RATE_LIMIT_COOLDOWN < timedelta(hours=6)        # the next slot always resumes
    assert catalogue.SYNC_REFRESH_AGE >= catalogue.DETAIL_TTL
    assert suite.SUITE_NOW                                           # the suite's clock drives every age here


# ── production, 4 Dec: the refusal is the run's limit, not a film's ───────
# Run #242 (47344884806): 20 detail requests answered, then the 21st —
# Bokshi's second date — refused; run #239: 21 answered, the 22nd refused.
# The refused film was marked ``detail_failed_at`` and sent behind every
# other film, so whichever film met the limit — often an expensive one, or
# one already days old — waited behind films refreshed hours earlier; and
# the budget then climbed 8 a run back past ~21 into the next refusal.
def test_a_film_refused_after_others_answered_keeps_its_place_and_goes_first(make_monitor, monkeypatch):
    movies = films(make_monitor, 12)
    sync(Counted(movies, refuse_after=3), monkeypatch)
    refused = movies[3]
    assert not entry(refused).get("detail_failed_at") and entry(refused).get("resolved_at") is None
    advance(monkeypatch, 6)
    p = Counted(movies)
    sync(p, monkeypatch)
    assert p.reads[0] == refused.title


def test_a_partial_read_cut_short_by_the_run_limit_keeps_good_detail_and_its_place(make_monitor, monkeypatch):
    [a, b] = films(make_monitor, 2)
    _patch_provider(monkeypatch, RealDetail([a, b], [ok(), ok()]))
    catalogue.sync_region("hyderabad")                              # both complete
    good = entry(b)
    advance(monkeypatch, 13)
    # a answers; b's default date answers, its second date is refused.
    _patch_provider(monkeypatch, RealDetail([a, b], [ok(), ok(D1, (D1, D2)), R429, R429, R429]))
    result = catalogue.sync_region("hyderabad", budgeted=True)
    assert result["throttled"] is True
    after = entry(b)
    assert after["resolved_at"] == good["resolved_at"] and after["venues"] == good["venues"]   # nothing replaced
    assert "detail_failed_at" not in after                          # and it keeps its place
    assert catalogue._pending_order(after) < catalogue._pending_order(entry(a))


def test_a_film_refused_as_the_run_s_first_still_rotates_back(make_monitor, monkeypatch):
    """Refused with nothing read before it, the refusal may be the film's own:
    it moves behind the others (PR #16), so it cannot block the queue."""
    movies = films(make_monitor, 4)
    sync(Counted(movies, refuse_after=0), monkeypatch)
    assert entry(movies[0])["detail_failed_at"]
    advance(monkeypatch, 6)
    p = Counted(movies)
    sync(p, monkeypatch)
    assert p.reads[0] == movies[1].title


def test_after_a_refusal_the_budget_holds_at_what_was_answered_before_probing(monkeypatch):
    # The learning itself, measured without the hard cap (tested below).
    monkeypatch.setattr(catalogue, "BUDGET_MAX", 160)
    limit, ceiling, clean = catalogue.next_budget(26, 24, throttled=True, waiting=31, accepted=21)   # run #242
    assert (limit, ceiling, clean) == (19, 19, 0)                    # 21 answered, REFUSAL_MARGIN under
    budgets = []
    for _ in range(9):
        limit, ceiling, clean = catalogue.next_budget(limit, limit, throttled=False, waiting=20,
                                                      ceiling=ceiling, clean_runs=clean)
        budgets.append(limit)
    assert budgets == [19, 19, 19, 21, 21, 21, 21, 23, 23]          # +2 only after four clean runs at it
    assert catalogue.next_budget(18, 18, throttled=False, waiting=5)[0] == 18 + catalogue.BUDGET_STEP   # never refused


def test_the_ceiling_survives_in_the_committed_record(make_monitor, monkeypatch):
    movies = films(make_monitor, 12)
    sync(Counted(movies, refuse_after=3), monkeypatch)
    saved = json.loads(json.dumps(catalogue.load_catalogue()))["sync"]["hyderabad"]
    assert saved["request_ceiling"] == saved["request_budget"] == catalogue.BUDGET_MIN    # 9 - margin, floored
    assert saved["ceiling_clean_runs"] == 0


def test_every_stale_film_gets_a_turn_under_a_fixed_per_run_limit(make_monitor, monkeypatch):
    """Twelve films, BookMyShow answering 4 reads a run and refusing the 5th:
    every film is read within the next few runs, in turn, none twice before
    all have been read once — whichever film the refusal lands on."""
    movies = films(make_monitor, 12)
    p = Counted(movies)
    _patch_provider(monkeypatch, p)
    catalogue.sync_region("hyderabad")                              # everything detailed once
    advance(monkeypatch, 13)
    seen: list[str] = []
    for _ in range(5):
        q = Counted(movies, refuse_after=4)
        sync(q, monkeypatch)
        seen += q.reads[:4]                                          # the answered ones
        advance(monkeypatch, 6)
    first = seen[:12]
    assert len(set(first)) == 12, first


def test_a_never_read_film_whose_first_read_the_run_limit_cut_short_goes_first_next_time(make_monitor,
                                                                                         monkeypatch):
    """Run #242's Bokshi: never detailed, its default date answered, its
    second date refused after five other films had answered. The partial
    read is kept (flagged provisional) and the film goes first next sync."""
    films_ = films(make_monitor, 3)
    a, bokshi, c = films_
    _patch_provider(monkeypatch, RealDetail(films_, [ok(), ok(D1, (D1, D2)), R429, R429, R429]))
    result = catalogue.sync_region("hyderabad", budgeted=True)
    assert result["throttled"] is True
    kept = entry(bokshi)
    assert kept["detail_incomplete"] is True and kept["venues"] and not kept.get("detail_failed_at")
    advance(monkeypatch, 6)
    pending = sorted((e for e in catalogue.list_entries("hyderabad")
                      if catalogue._needs_refresh(e, catalogue.now_ist())), key=catalogue._pending_order)
    assert catalogue.movie_from_entry(pending[0]).id == bokshi.id


# ── 12 syncs on the production catalogue, BookMyShow refusing at #242's boundary ──
#: The 40 films of data/catalogue.json at 6811451 (after run #242), in listing
#: order: (premium siblings, dates on sale up to 3, detail age in hours at
#: 4 Dec 19:20 UTC or None when never read, flags: i = provisional,
#: s = invalidated, f = a failed attempt recorded).
PRODUCTION_6811451 = [
    (2, 3, 23.1, ""), (0, 3, 23.1, ""), (0, 3, 63.1, ""), (1, 3, 23.1, ""), (0, 3, 23.1, ""), (4, 3, 118.1, "i"),
    (1, 3, 5.8, ""), (0, 3, 118.1, ""), (1, 3, 142.5, "sf"), (3, 3, 11.5, ""), (0, 3, 11.5, ""), (0, 3, 165.4, ""),
    (0, 3, 165.4, ""), (0, 3, 154.5, ""), (0, 3, 87.6, ""), (0, 3, 11.5, ""), (0, 3, 87.6, ""), (0, 3, 105.6, ""),
    (0, 3, 105.6, ""), (3, 3, 63.1, "i"), (1, 3, 63.1, ""), (1, 3, 177.7, ""), (0, 2, 177.7, ""), (0, 2, 5.8, ""),
    (0, 3, 87.6, ""), (0, 3, 5.8, ""), (1, 3, 5.8, ""), (0, 2, 5.8, ""), (0, 2, 5.8, "if"), (0, 2, None, ""),
    (0, 3, None, ""), (0, 2, 154.5, ""), (1, 2, 154.5, ""), (0, 2, 154.5, ""), (0, 2, 154.5, ""), (0, 2, None, ""),
    (0, 3, None, ""), (0, 3, 105.6, ""), (0, 2, None, ""), (0, 3, None, ""),
]
RUN_LIMIT = 20          # run #242: 20 detail requests answered, then HTTP 429 for the rest of the run


class LimitedBookMyShow:
    """The real adapter over a session that answers ``RUN_LIMIT`` requests
    a run (a film's base event and siblings, every date it lists) and
    answers HTTP 429 to everything after — retries included."""

    def __init__(self, movies, dates_by_code, limit=RUN_LIMIT):
        from platforms.bookmyshow import BookMyShowProvider

        self.movies, self.dates, self.sent, self.limit = movies, dates_by_code, 0, limit
        self.real = BookMyShowProvider(session=self, sleeper=lambda _s: None)
        self._sleep = lambda _s: None

    def get(self, url, headers=None, params=None, timeout=None):
        self.sent += 1
        if self.sent > self.limit:
            return R429
        dates = self.dates[params["eventCode"]]
        return FakeResponse(200, build_payload(shows(params["dateCode"] or dates[0]), bookable_dates=dates))

    def list_movies(self, slug):
        return list(self.movies)

    def fetch(self, movie, dates=None):
        return self.real.fetch(movie, dates)


def test_twelve_syncs_on_the_production_catalogue_reach_every_film_fairly(make_monitor, monkeypatch, capsys):
    """The real sync_region and the real adapter, 12 six-hour syncs from the
    committed production state, BookMyShow answering 20 requests a run.

    What it shows (printed with -s): never-read films are read first and
    gone by run 3; every film is read within 10 runs and none more than twice
    in 12; at most one refusal after the ceiling is learnt. A full pass of
    ~141 requests at ~17 a run takes 8–10 runs, so the oldest detail settles
    around 54–60 h, not 48 h: that is BookMyShow's limit, not the queue."""
    base = make_monitor().movie
    days = ["20261205", "20261206", "20261207"]
    movies, dates_by_code = [], {}
    for i, (sib, d, _age, _flags) in enumerate(PRODUCTION_6811451):
        film = replace(base, event_code=f"ET0093{i:04d}", title=f"P{i:02d}",
                       variants=tuple((f"ET0094{i:02d}{k:02d}", "3D") for k in range(sib)))
        movies.append(film)
        for code in (film.event_code, *film.variant_codes):
            dates_by_code[code] = tuple(days[:d])
    # The production state: every film detailed once, then aged and flagged
    # as the committed file has it.
    _patch_provider(monkeypatch, LimitedBookMyShow(movies, dates_by_code, limit=10 ** 6))
    catalogue.sync_region("hyderabad")
    data = catalogue.load_catalogue()
    now = catalogue.now_ist()
    by_id = {catalogue.movie_from_entry(e).id: e for e in data["movies"]}
    for film, (_s, _d, age, flags) in zip(movies, PRODUCTION_6811451):
        e = by_id[film.id]
        if age is None:
            for key in ("resolved_at", "venues", "listings", "bookable_dates", "showtime_count"):
                e.pop(key, None)
            continue
        e["resolved_at"] = catalogue.to_iso(now - timedelta(hours=age))
        if "i" in flags:
            e["detail_incomplete"] = True
        if "s" in flags:
            e["detail_stale"] = True
        if "f" in flags:
            e["detail_failed_at"] = catalogue.to_iso(now - timedelta(hours=min(age, 6)))
    data["sync"] = {"hyderabad": {"status": "PARTIAL", "at": catalogue.to_iso(now - timedelta(hours=6)),
                                  "request_budget": 12, "rate_limited_at": catalogue.to_iso(now - timedelta(hours=6))}}
    catalogue.save_catalogue(data, mirror=False)

    reads = {m.id: 0 for m in movies}
    rows, first_full_round = [], None
    for run in range(1, 13):
        advance(monkeypatch, 6)
        # Each sync is its own workflow run: a new process on the one shared
        # cooldown (monitor.ratelimit), as in production.
        from monitor import ratelimit
        ratelimit.reset_memory()
        ratelimit.install().virtual_sleep = True
        before = {m.id: (entry(m) or {}).get("resolved_at") for m in movies}
        p = LimitedBookMyShow(movies, dates_by_code)
        _patch_provider(monkeypatch, p)
        result = catalogue.sync_region("hyderabad", budgeted=True)
        now = catalogue.now_ist()
        refreshed = [m for m in movies if (entry(m) or {}).get("resolved_at") != before[m.id]]
        for m in refreshed:
            reads[m.id] += 1
        ages = [(now - catalogue.parse_iso(entry(m)["resolved_at"])).total_seconds() / 3600
                if (entry(m) or {}).get("resolved_at") else None for m in movies]
        never = sum(a is None for a in ages)
        oldest = max(a for a in ages if a is not None)
        if first_full_round is None and all(reads.values()):
            first_full_round = run
        rows.append((run, result["budget"], result["planned"], min(p.sent, RUN_LIMIT), bool(result.get("throttled")),
                     len(refreshed), never, round(oldest), sum(a is not None and a > 30 for a in ages)))
    with capsys.disabled():
        print("\nrun budget planned answered 429 refreshed never-read oldest-h over-30h")
        for r in rows:
            print(" ".join(str(x) for x in r))
        print("reads per film:", sorted(reads.values()), "every film read by run", first_full_round)

    assert all(r[3] <= RUN_LIMIT for r in rows)
    assert rows[-1][6] == 0                                          # no film left never read
    assert all(reads.values()) and first_full_round is not None      # every film had a turn
    assert max(reads.values()) - min(reads.values()) <= 2            # no film monopolises the queue
    assert sum(r[4] for r in rows[4:]) <= 2                          # the held budget rarely meets the limit again


def test_no_run_ever_plans_past_the_hard_cap():
    """23 Dec 2026: four clean runs probed the learned limit 18 → 20 → 22,
    BookMyShow refused the 21st detail request and paused for 24 hours. The
    cap holds whatever the learning, the ceiling or a stored record says."""
    assert catalogue.BUDGET_MAX == 18
    limit, ceiling, clean = catalogue.next_budget(26, 24, throttled=True, waiting=31, accepted=21)
    assert limit <= 18 and ceiling <= 18
    for _ in range(40):                                              # clean runs that keep probing
        limit, ceiling, clean = catalogue.next_budget(limit, limit, throttled=False, waiting=20,
                                                      ceiling=ceiling, clean_runs=clean)
        assert limit <= 18
    assert catalogue.next_budget(18, 18, throttled=False, waiting=5)[0] == 18      # never refused
    at = catalogue.now_ist()
    stored = {"request_budget": 22, "request_ceiling": 22, "at": (at - timedelta(hours=3)).isoformat()}
    assert catalogue.plan_budget(stored, at)[0] == 18                 # the 23 Dec record, read back
