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
from explorer import snapshot as explorer_snapshot
from monitor import allowance, catalogue, refresh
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


def record_of(movie):
    return explorer_snapshot.load()["movies"][movie.id]


def part(movie, date, event=""):
    return record_of(movie)["parts"][f"{event or movie.event_code}|{date}"]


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
def test_the_first_budgeted_run_sends_no_more_than_the_starting_budget(make_monitor, monkeypatch):
    movies = films(make_monitor, 40)
    p = Counted(movies)
    result = sync(p, monkeypatch)
    # One request a film: the budget reaches that many films, not a third of them.
    assert len(p.reads) == result["planned"] == catalogue.BUDGET_START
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
    assert all(entry(m)["venues"] for m in movies[:4])               # and the four are stored
    assert result["throttled"] is True and result["status"] is SyncStatus.PARTIAL
    rec = record()
    # Four requests answered before the fifth was refused: that is what the
    # run learns (raised to the floor), never a planned cost.
    assert rec["rate_limited_at"] and rec["request_budget"] == rec["request_ceiling"] == catalogue.BUDGET_MIN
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
    assert p.reads == [m.title for m in movies[2:]]                # the refused film first, then the queue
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


def test_a_complete_film_is_read_again_within_six_hours_and_not_at_every_sync(make_monitor, monkeypatch):
    movies = films(make_monitor, 4)
    p = Counted(movies)
    sync(p, monkeypatch)
    assert len(p.reads) == 4
    advance(monkeypatch, 2)                                          # the next slot
    sync(p, monkeypatch)
    assert p.reads == []                                             # nothing just read is fetched again
    assert record()["status"] == "OK"
    advance(monkeypatch, 3)                                          # five hours old: before the six are over
    sync(p, monkeypatch)
    assert sorted(p.reads) == sorted(m.title for m in movies)


def test_a_date_the_refusal_left_out_is_read_at_the_next_run(make_monitor, monkeypatch):
    [a] = films(make_monitor, 1)
    p = RealDetail([a], [ok(D1, (D1, D2)), R429])                   # its second date refused
    _patch_provider(monkeypatch, p)
    catalogue.sync_region("hyderabad", budgeted=True)
    assert entry(a)["venues"] and entry(a)["pending_dates"] == [D2]  # the first date stands on its own
    assert "detail_incomplete" not in entry(a)
    advance(monkeypatch, 1)                                          # inside the cooldown: nothing read
    assert catalogue.plan_budget(record(), catalogue.now_ist())[0] == 0
    p = RealDetail([a], [])
    _patch_provider(monkeypatch, p)
    catalogue.sync_region("hyderabad", budgeted=True)
    assert p.requested() == []
    advance(monkeypatch, 3)                                          # the next slot: only what is missing
    p = RealDetail([a], [ok(D2, (D2,))])
    _patch_provider(monkeypatch, p)
    catalogue.sync_region("hyderabad", budgeted=True)
    assert p.requested() == [(a.event_code, D2)] and "pending_dates" not in entry(a)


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
    assert result["status"] is SyncStatus.PARTIAL and result["overdue"] == 27
    assert "27 movie(s) have details older than 30 h or none yet" in record()["message"]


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
    # Its own stored date is over; the theatres last known stay until the
    # nearest date is read, and the row says it is not complete.
    assert after["detail_incomplete"] is True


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
    assert refresh.EXPIRES == catalogue.DETAIL_OVERDUE == explorer_snapshot.MAX_AGE
    for again, by in (refresh.NEAR, refresh.LATER, refresh.IDLE):    # asked for well before it expires
        assert timedelta(hours=3) < again < by == refresh.TARGET == catalogue.DETAIL_TTL == timedelta(hours=6)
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
    assert all(entry(m)["resolved_at"] for m in movies[:3])
    advance(monkeypatch, 6)
    p = Counted(movies)
    sync(p, monkeypatch)
    assert p.reads[0] == refused.title


def test_a_read_cut_short_by_the_run_limit_keeps_what_was_answered(make_monitor, monkeypatch):
    [a, b] = films(make_monitor, 2)
    days = (D2, D3)
    _patch_provider(monkeypatch, RealDetail([a, b], [ok(D2, days), ok(D2, days), ok(D3, days), ok(D3, days)]))
    catalogue.sync_region("hyderabad", budgeted=True)               # both complete, both dates
    good = record_of(b)
    advance(monkeypatch, 13)
    # The nearest date of each is due; a's answers, b's is refused.
    p = RealDetail([a, b], [ok(D2, days), R429])
    _patch_provider(monkeypatch, p)
    result = catalogue.sync_region("hyderabad", budgeted=True)
    assert result["throttled"] is True and p.requested() == [(a.event_code, D2), (b.event_code, D2)]
    assert record_of(b) == good                                      # nothing replaced, no failure noted
    assert part(a, D2)["read_at"] > part(b, D2)["read_at"]
    assert part(a, D3)["read_at"] == part(b, D3)["read_at"]         # reading one date never freshens another
    advance(monkeypatch, 3)
    p = RealDetail([a, b], [ok(D2, days)])
    _patch_provider(monkeypatch, p)
    catalogue.sync_region("hyderabad", budgeted=True)
    assert p.requested()[0] == (b.event_code, D2)                    # it kept its place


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


def test_a_new_film_s_answered_date_is_kept_when_its_next_date_is_refused(make_monitor, monkeypatch):
    """Run #242's Bokshi: never detailed, its default date answered, its
    second date refused. The answer is stored, complete for its date, and
    the next run asks for the missing date only."""
    films_ = films(make_monitor, 3)
    a, bokshi, c = films_
    _patch_provider(monkeypatch, RealDetail(films_, [ok(), ok(D1, (D1, D2)), ok(), R429]))
    result = catalogue.sync_region("hyderabad", budgeted=True)
    assert result["throttled"] is True and result["deferred"] == 1
    kept = entry(bokshi)
    assert kept["venues"] and not kept.get("detail_failed_at") and kept["pending_dates"] == [D2]
    advance(monkeypatch, 3)
    p = RealDetail(films_, [ok(D2, (D2,)), ok(D2, (D2,)), ok(D2, (D2,))])
    _patch_provider(monkeypatch, p)
    catalogue.sync_region("hyderabad", budgeted=True)
    assert p.requested()[0] == (bokshi.event_code, D2)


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
        self.asked: list[str] = []
        self.real = BookMyShowProvider(session=self, sleeper=lambda _s: None)
        self._sleep = lambda _s: None

    def get(self, url, headers=None, params=None, timeout=None):
        self.sent += 1
        self.asked.append(params["eventCode"])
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

    What it shows (printed with -s): every never-read film has theatres after
    the first sync that reads; every film's nearest date is read within six
    runs; no film waits while another is read again and again. A full pass of
    ~141 requests at 18 a run still takes about eight runs: that is
    BookMyShow's limit, not the queue."""
    base = make_monitor().movie
    days = ["20261205", "20261206", "20261207"]
    movies, dates_by_code = [], {}
    for i, (sib, d, _age, _flags) in enumerate(PRODUCTION_6811451):
        film = replace(base, event_code=f"ET0093{i:04d}", title=f"P{i:02d}",
                       variants=tuple((f"ET0094{i:02d}{k:02d}", "3D") for k in range(sib)))
        movies.append(film)
        for code in (film.event_code, *film.variant_codes):
            dates_by_code[code] = tuple(days[:d])
    # The production state: every film detailed once by whole-film reads, then
    # aged and flagged as the committed files have it.
    _patch_provider(monkeypatch, LimitedBookMyShow(movies, dates_by_code, limit=10 ** 6))
    catalogue.sync_region("hyderabad")
    data, saved = catalogue.load_catalogue(), explorer_snapshot.load()
    now = catalogue.now_ist()
    by_id = {catalogue.movie_from_entry(e).id: e for e in data["movies"]}
    for film, (_s, _d, age, flags) in zip(movies, PRODUCTION_6811451):
        e, rec = by_id[film.id], saved["movies"][film.id]
        if age is None:
            for key in ("resolved_at", "venues", "listings", "bookable_dates", "showtime_count"):
                e.pop(key, None)
            del saved["movies"][film.id]
            continue
        e["resolved_at"] = rec["read_at"] = catalogue.to_iso(now - timedelta(hours=age))
        if "i" in flags:
            e["detail_incomplete"] = True
            rec["missing_dates"] = [""]
        if "s" in flags:
            e["detail_stale"] = True
        if "f" in flags:
            e["detail_failed_at"] = catalogue.to_iso(now - timedelta(hours=min(age, 6)))
    data["sync"] = {"hyderabad": {"status": "PARTIAL", "at": catalogue.to_iso(now - timedelta(hours=6)),
                                  "request_budget": 12, "rate_limited_at": catalogue.to_iso(now - timedelta(hours=6))}}
    catalogue.save_catalogue(data, mirror=False)
    explorer_snapshot.save(saved, at=now)
    theatres_before = {m.id: len(entry(m).get("venues") or ()) for m in movies}

    asked = {m.id: 0 for m in movies}
    owner = {code: m.id for m in movies for code in (m.event_code, *m.variant_codes)}
    rows, near_done = [], None
    for run in range(1, 13):
        advance(monkeypatch, 6)
        # Each sync is its own workflow run: a new process on the one shared
        # cooldown (monitor.ratelimit), as in production.
        from monitor import ratelimit
        ratelimit.reset_memory()
        ratelimit.install().virtual_sleep = True
        p = LimitedBookMyShow(movies, dates_by_code)
        _patch_provider(monkeypatch, p)
        result = catalogue.sync_region("hyderabad", budgeted=True)
        now = catalogue.now_ist()
        for code in p.asked:
            asked[owner[code]] += 1
        known = [refresh.coverage(record_of(m), m, now) for m in movies]
        rows.append((run, result["budget"], result["planned"], min(p.sent, RUN_LIMIT), bool(result.get("throttled")),
                     sum(k["never"] for k in known), sum(k["overdue"] for k in known),
                     sum(k["unread"] for k in known), sum(k["expired"] for k in known)))
        if near_done is None and not rows[-1][6]:
            near_done = run
        # Nothing already known is lost on the way.
        assert all(len(entry(m).get("venues") or ()) >= theatres_before[m.id] for m in movies)
    with capsys.disabled():
        print("\nrun budget planned answered 429 never-read overdue-films unread-parts expired-parts")
        for r in rows:
            print(" ".join(str(x) for x in r))
        print("requests per film:", [asked[m.id] for m in movies], "nearest dates all fresh by run", near_done)

    assert all(r[3] <= RUN_LIMIT for r in rows)
    assert not any(r[4] for r in rows)                               # the cap is never met
    assert next(r for r in rows if r[2])[5] == 0                     # the first sync that reads leaves none unread
    assert near_done is not None and near_done <= 7
    assert all(asked.values())                                       # every film had a turn


def test_no_run_ever_plans_past_the_hard_cap():
    """23 Dec 2026: clean runs had probed the learned limit up to 22,
    BookMyShow refused the 21st detail request and paused for 24 hours. The
    cap holds whatever the learning, the ceiling or a stored record says: 36
    in a run, of which the shared limits let 18 out in any ten minutes."""
    assert catalogue.BUDGET_MAX == 36 and allowance.CAP == 18
    limit, ceiling, clean = catalogue.next_budget(26, 24, throttled=True, waiting=31, accepted=21)
    assert (limit, ceiling) == (19, 19)                              # under what was answered
    for _ in range(60):                                              # clean runs that keep probing
        limit, ceiling, clean = catalogue.next_budget(limit, limit, throttled=False, waiting=20,
                                                      ceiling=ceiling, clean_runs=clean)
        assert limit <= 36
    assert catalogue.next_budget(36, 36, throttled=False, waiting=5)[0] == 36      # never refused
    at = catalogue.now_ist()
    stored = {"request_budget": 90, "request_ceiling": 90, "at": (at - timedelta(hours=3)).isoformat()}
    assert catalogue.plan_budget(stored, at)[0] == 36


def test_a_run_sends_one_burst_where_nobody_plans_the_ten_minutes(make_monitor, monkeypatch):
    """No ledger (or watches beside it): 18, whatever the stored budget is."""
    catalogue._record_sync("hyderabad", SyncStatus.OK, "", mirror=False, extra={"request_budget": 36})
    p = Counted(films(make_monitor, 30))
    assert sync(p, monkeypatch)["budget"] == 18 and len(p.reads) == 18
