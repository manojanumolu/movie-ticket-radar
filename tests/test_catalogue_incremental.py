"""The catalogue's incremental refresh (``monitor.refresh``).

One request answers for one event on one date. These tests run the scheduled
sync and the real BookMyShow adapter over a synthetic BookMyShow (``World``:
films, their premium sibling events, each event's own dates on sale) and
check what is asked, what each answer may change, and what it may not. No
network: every response is built here.
"""

from __future__ import annotations

import copy
import json
import random
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

import tests.conftest as suite
from config.timezone import now_ist, parse_iso, to_iso
from explorer import snapshot as explorer_snapshot
from monitor import catalogue, refresh
from monitor.catalogue import SyncStatus
from platforms.bookmyshow import BookMyShowProvider
from tests.conftest import FakeResponse, build_payload
from tests.test_catalogue import _patch_provider
from tests.test_catalogue_rate_limit import advance, entry, films

TODAY, D1, D2, D3, D4 = "20260925", "20260926", "20260927", "20260928", "20260929"


def show(venue, day, clock="1900", fmt="", session="", status="3"):
    return {"venue_code": venue, "venue_name": f"Theatre {venue}", "area": "Hyderabad", "time": clock,
            "time_code": clock, "date": day, "fmt": fmt, "status": status,
            "session_id": session or f"{venue}-{day}-{clock}"}


class World:
    """``events[code] = {date: [shows]}``; an event's dates on sale are its
    keys. ``answer`` overrides a request: ``{(code, date) or n: response}``."""

    def __init__(self, movies, events):
        self.movies, self.events = list(movies), events
        self.calls: list[tuple[str, str]] = []
        self.override: dict = {}
        self.real = BookMyShowProvider(session=self, sleeper=lambda _s: None)
        self._sleep = lambda _s: None

    def get(self, url, headers=None, params=None, timeout=None):
        code, day = params["eventCode"], params["dateCode"]
        self.calls.append((code, day))
        for key in (len(self.calls), (code, day)):
            if key in self.override:
                answer = self.override[key]
                if isinstance(answer, BaseException):
                    raise answer
                return answer
        if code not in self.events:
            return FakeResponse(404)
        dates = {d: s for d, s in self.events[code].items() if d >= now_ist().strftime("%Y%m%d")}
        picked = day if day in dates else min(dates, default="")
        return FakeResponse(200, build_payload(dates.get(picked, []), bookable_dates=tuple(sorted(dates)),
                                               closed_dates=()))

    def list_movies(self, slug):
        return list(self.movies)

    def fetch(self, movie, dates=None):
        return self.real.fetch(movie, dates)


def film(make_monitor, i=0, siblings=()):
    return replace(films(make_monitor, 1)[0], event_code=f"ET0070{i:04d}", title=f"Film {i}",
                   variants=tuple(siblings))


def sync(world, monkeypatch, **kw):
    world.calls = []
    _patch_provider(monkeypatch, world)
    return catalogue.sync_region("hyderabad", budgeted=True, **kw)


def record(movie):
    return explorer_snapshot.load()["movies"][movie.id]


def rows(movie, day=None):
    return [r for r in record(movie)["shows"] if day is None or r[1] == day]


def budget(n):
    catalogue._record_sync("hyderabad", SyncStatus.OK, "", mirror=False,
                           extra={"request_budget": n, "request_ceiling": n})


# ── what a request may change ─────────────────────────────────────────────
SIB = (("ET00710001", "4DX 3D"), ("ET00710002", "Dolby Cinema 3D"))


def three_events(make_monitor):
    a = film(make_monitor, 0, SIB)
    return a, World([a], {
        a.event_code: {d: [show("AMB", d), show("PVR", d, fmt="DOLBY ATMOS")] for d in (D1, D2, D3)},
        SIB[0][0]: {d: [show("PVR", d, "2100", "4DX")] for d in (D1, D2, D3)},
        SIB[1][0]: {d: [show("ALUC", d, "1130", "DOLBY CINEMA")] for d in (D1, D2)},
    })


def test_every_event_is_read_on_each_date_it_sells_and_no_other(make_monitor, monkeypatch):
    a, w = three_events(make_monitor)
    result = sync(w, monkeypatch)
    # A first request per event, then its other dates; Dolby sells only two.
    assert len(w.calls) == len(set(w.calls)) == 8 and (SIB[1][0], D3) not in w.calls
    assert result["status"] is SyncStatus.OK and len(rows(a)) == 11
    assert not record(a).get("missing_dates") and "pending_dates" not in entry(a)


def test_the_incremental_record_equals_one_whole_film_read(make_monitor, monkeypatch):
    """Same shows, same names for each format, same theatres: reading a film
    event by event is the whole-film read, cut into its requests."""
    a, w = three_events(make_monitor)
    sync(w, monkeypatch)
    whole = w.real.fetch(a, [D1, D2, D3])
    old = explorer_snapshot.record_of(whole)
    # The whole-film read asks Dolby for a date it does not sell and is
    # answered with another day's shows, so it lists those twice.
    unique = {tuple(r) for r in old["shows"]}
    assert {tuple(r[:8]) for r in rows(a)} == unique and len(rows(a)) == len(unique)
    assert record(a)["venues"] == dict(sorted(old["venues"].items()))
    new, before = entry(a), catalogue.entry_from_snapshot(whole)
    assert {v["code"]: (v["name"], v["area"], v["formats"], v["categories"], v["screen_categories"])
            for v in new["venues"]} == {
        v["code"]: (v["name"], v["area"], v["formats"], v["categories"], v["screen_categories"])
        for v in before["venues"]}
    assert {d: {c: sorted(f) for c, f in day.items()} for d, day in new["listings"].items()} == {
        d: {c: sorted(f) for c, f in day.items()} for d, day in before["listings"].items()}


def test_an_answer_replaces_only_its_own_event_and_date(make_monitor, monkeypatch):
    a, w = three_events(make_monitor)
    sync(w, monkeypatch)
    before, seen = copy.deepcopy(rows(a)), dict(record(a)["parts"])
    advance(monkeypatch, 13)
    w.events[a.event_code][D1] = [show("NEW", D1)]                 # both theatres replaced by one
    budget(8)
    w.override = {n: FakeResponse(503) for n in range(2, 20)}      # only the first request answers
    sync(w, monkeypatch)
    assert w.calls[0] == (a.event_code, D1)
    kept = [r for r in before if not (r[8] == a.event_code and r[1] == D1)]
    assert [r for r in rows(a) if r[0] != "NEW"] == kept
    assert [r[0] for r in rows(a, D1) if r[8] == a.event_code] == ["NEW"]
    for key, info in record(a)["parts"].items():
        if key != f"{a.event_code}|{D1}":
            assert info["read_at"] == seen[key]["read_at"]          # nothing else became fresh


def test_reading_one_date_never_marks_another_fresh(make_monitor, monkeypatch):
    a = film(make_monitor)
    w = World([a], {a.event_code: {d: [show("AMB", d)] for d in (D1, D2, D3)}})
    sync(w, monkeypatch)
    advance(monkeypatch, 31)                                       # every date is now too old
    now = now_ist()
    assert refresh.coverage(record(a), a, now)["expired"] == 2     # D1 is past
    budget(8)
    w.override = {n: FakeResponse(503) for n in range(2, 20)}
    sync(w, monkeypatch)
    after = refresh.coverage(record(a), a, now_ist())
    assert w.calls[0] == (a.event_code, D2) and after["expired"] == 1 and after["overdue"] is False


def test_a_stop_after_any_request_keeps_every_answer(make_monitor, monkeypatch):
    """Killed after request k (nothing after it runs, not even the end of
    the sync): the k answers are on disk and are not asked for again."""
    class Killed(BaseException):
        pass

    for k in range(1, 8):
        a, w = three_events(make_monitor)
        explorer_snapshot.path().unlink(missing_ok=True)
        catalogue.save_catalogue({"movies": [], "sync": {}}, mirror=False)
        w.override = {k + 1: Killed()}
        with pytest.raises(Killed):
            sync(w, monkeypatch)
        answered = w.calls[:k]
        w.override = {}
        sync(w, monkeypatch)
        assert len(w.calls) == 8 - k, (k, answered, w.calls)
        assert len(rows(a)) == 11


# ── answers that need care ────────────────────────────────────────────────
def test_a_midnight_show_does_not_mark_the_next_day_read(make_monitor, monkeypatch):
    a = film(make_monitor)
    late = show("AMB", D2, "0015")
    w = World([a], {a.event_code: {D1: [show("AMB", D1), late], D2: [show("PVR", D2)]}})
    budget(8)
    w.override = {n: FakeResponse(503) for n in range(2, 20)}
    sync(w, monkeypatch)
    assert {r[1] for r in rows(a)} == {D1, D2}                     # the late show is kept
    assert not (record(a)["parts"].get(f"{a.event_code}|{D2}") or {}).get("read_at")
    assert entry(a)["detail_incomplete"] is True                    # D2 is shown, and said to be partial
    w.override = {}
    advance(monkeypatch, 3)
    sync(w, monkeypatch)
    assert [r[0] for r in rows(a, D2)] == ["PVR"] and "detail_incomplete" not in entry(a)


def test_a_date_answered_with_another_day_is_read_as_having_no_shows(make_monitor, monkeypatch):
    a = film(make_monitor)
    w = World([a], {a.event_code: {d: [show("AMB", d)] for d in (D1, D2)}})
    sync(w, monkeypatch)
    advance(monkeypatch, 19)
    del w.events[a.event_code][D2]                                  # taken off sale
    sync(w, monkeypatch)
    assert not rows(a, D2) and len(rows(a, D1)) == 1
    assert D2 not in entry(a)["listings"] and entry(a)["bookable_dates"] == [D1]


def test_a_sibling_event_that_no_longer_exists_holds_no_shows(make_monitor, monkeypatch):
    a, w = three_events(make_monitor)
    sync(w, monkeypatch)
    advance(monkeypatch, 13)
    del w.events[SIB[0][0]]                                         # HTTP 404 from now on
    result = sync(w, monkeypatch)
    # A 404 for one date removes nothing: the event's own page is asked next.
    assert result["failed"] == 0 and (SIB[0][0], "") in w.calls
    assert {r[1] for r in rows(a) if r[8] == SIB[0][0]} == {D1, D2, D3}
    advance(monkeypatch, 3)
    sync(w, monkeypatch)
    assert not [r for r in rows(a) if r[8] == SIB[0][0]]
    assert "4DX" not in json.dumps(entry(a)["listings"])


def test_one_404_between_good_answers_removes_no_other_date(make_monitor, monkeypatch):
    a, w = three_events(make_monitor)
    sync(w, monkeypatch)
    before = len(rows(a))
    advance(monkeypatch, 13)
    w.override = {(SIB[0][0], D1): FakeResponse(404)}
    sync(w, monkeypatch)
    w.override = {}
    advance(monkeypatch, 3)
    sync(w, monkeypatch)
    assert len(rows(a)) == before and "not_found" not in record(a)["events"][SIB[0][0]]


def test_the_film_s_own_event_missing_is_a_failure_and_removes_nothing(make_monitor, monkeypatch):
    a, w = three_events(make_monitor)
    sync(w, monkeypatch)
    kept = rows(a)
    advance(monkeypatch, 13)
    w.override = {(a.event_code, D1): FakeResponse(404)}
    result = sync(w, monkeypatch)
    assert result["partial"] == 1 and result["complete"] is False and rows(a) == kept
    assert entry(a)["detail_failed_at"]


def test_a_source_that_answers_nothing_is_not_asked_eighteen_times(make_monitor, monkeypatch):
    movies = [film(make_monitor, i) for i in range(12)]
    w = World(movies, {m.event_code: {D1: [show("AMB", D1)]} for m in movies})
    w.override = {n: FakeResponse(408) for n in range(1, 99)}
    result = sync(w, monkeypatch)
    assert len(w.calls) == catalogue.FAILURES_IN_A_ROW
    assert result["complete"] is False and result["failed"] == 3


def test_one_refusal_ends_the_sync_and_keeps_what_is_stored(make_monitor, monkeypatch):
    movies = [film(make_monitor, i) for i in range(12)]
    w = World(movies, {m.event_code: {D1: [show("AMB", D1)]} for m in movies})
    sync(w, monkeypatch)
    kept = rows(movies[0])
    advance(monkeypatch, 13)
    w.calls.clear()
    w.override = {n: FakeResponse(403) for n in range(1, 99)}
    result = sync(w, monkeypatch)
    assert len(w.calls) == 1 and result["complete"] is False and kept and rows(movies[0]) == kept


def test_a_part_that_keeps_failing_waits_longer_each_time_and_blocks_nobody(make_monitor, monkeypatch):
    movies = [film(make_monitor, i) for i in range(3)]
    w = World(movies, {m.event_code: {D1: [show("AMB", D1)]} for m in movies})
    w.override = {(movies[0].event_code, ""): FakeResponse(500)}
    asked = []
    for _ in range(8):
        sync(w, monkeypatch)
        asked.append((movies[0].event_code, "") in w.calls)
        advance(monkeypatch, 2)
    assert asked == [True, True, False, True, False, False, False, True]   # after 2, 4, 8 h
    assert all(rows(m) for m in movies[1:])


# ── listings that change ──────────────────────────────────────────────────
def test_a_new_event_is_read_and_the_film_keeps_what_it_has(make_monitor, monkeypatch):
    a, w = three_events(make_monitor)
    sync(w, monkeypatch)
    kept = rows(a)
    w.movies = [replace(a, variants=(*SIB, ("ET00710003", "IMAX 3D")))]
    w.events["ET00710003"] = {D1: [show("IMX", D1, "2200", "IMAX")]}
    advance(monkeypatch, 2)
    sync(w, monkeypatch)
    assert w.calls == [("ET00710003", "")]                          # only the new event
    assert [r for r in rows(a) if r[0] != "IMX"] == kept and len(rows(a)) == len(kept) + 1


def test_one_listing_without_an_event_removes_nothing_a_lasting_one_does(make_monitor, monkeypatch):
    a, w = three_events(make_monitor)
    sync(w, monkeypatch)
    full = rows(a)
    w.movies = [replace(a, variants=SIB[1:])]
    advance(monkeypatch, 2)
    sync(w, monkeypatch)
    assert rows(a) == full
    w.movies = [a]                                                  # it was one odd listing
    advance(monkeypatch, 2)
    sync(w, monkeypatch)
    assert rows(a) == full and "gone_at" not in record(a)["events"][SIB[0][0]]
    w.movies = [replace(a, variants=SIB[1:])]
    for _ in range(4):
        advance(monkeypatch, 2)
        sync(w, monkeypatch)
    assert not [r for r in rows(a) if r[8] == SIB[0][0]] and rows(a)


def test_a_film_missing_from_one_listing_comes_back_without_a_request(make_monitor, monkeypatch):
    a, b = film(make_monitor, 0), film(make_monitor, 1)
    w = World([a, b], {m.event_code: {D1: [show("AMB", D1)]} for m in (a, b)})
    sync(w, monkeypatch)
    w.movies = [b]
    advance(monkeypatch, 2)
    sync(w, monkeypatch)
    assert entry(a) is None and record(a)["delisted_at"]           # hidden at once, kept for a day
    w.movies = [a, b]
    advance(monkeypatch, 1)
    sync(w, monkeypatch)
    assert w.calls == [] and entry(a)["venues"] and "delisted_at" not in record(a)
    w.movies = [b]
    for _ in range(14):
        advance(monkeypatch, 2)
        sync(w, monkeypatch)
    assert a.id not in explorer_snapshot.load()["movies"]


# ── records written before this one ───────────────────────────────────────
def legacy(make_monitor, monkeypatch, siblings=SIB, hours=0):
    a, w = three_events(make_monitor)
    a = replace(a, variants=siblings)
    w.movies = [a]
    _patch_provider(monkeypatch, w)
    catalogue.sync_region("hyderabad")                              # whole-film reads: the old record
    assert "parts" not in record(a)
    advance(monkeypatch, hours)
    return a, w


def test_an_older_record_is_adopted_with_its_own_age_and_nothing_is_lost(make_monitor, monkeypatch):
    a, w = legacy(make_monitor, monkeypatch, hours=2)
    before, read_at = record(a), record(a)["read_at"]
    result = sync(w, monkeypatch)
    assert w.calls == [] and result["status"] is SyncStatus.OK      # everything is young: nothing to ask
    assert {tuple(r[:8]) for r in rows(a)} == {tuple(r) for r in before["shows"]}
    assert {p["read_at"] for p in record(a)["parts"].values()} == {read_at} == {record(a)["read_at"]}
    by_event = {r[8] for r in rows(a)}
    assert by_event == {a.event_code, SIB[0][0], SIB[1][0]}         # placed by each event's own label


def test_a_date_an_older_record_missed_is_asked_for(make_monitor, monkeypatch):
    a, w = legacy(make_monitor, monkeypatch, hours=2)
    data = explorer_snapshot.load()
    rec = data["movies"][a.id]
    rec["shows"] = [r for r in rec["shows"] if r[1] != D2]
    rec["missing_dates"] = [D2]
    explorer_snapshot.save(data, at=now_ist())
    sync(w, monkeypatch)
    assert sorted(w.calls) == sorted((c, D2) for c in (a.event_code, SIB[0][0], SIB[1][0]))
    assert len(rows(a, D2)) == 4


def test_two_events_with_one_label_keep_their_rows_until_both_are_read(make_monitor, monkeypatch):
    twins = (("ET00710001", "Infinity Vision 3D"), ("ET00710002", "Infinity Vision 3D"))
    a, w = legacy(make_monitor, monkeypatch, siblings=twins, hours=0)
    before = {tuple(r[:8]) for r in record(a)["shows"]}
    advance(monkeypatch, 13)
    budget(8)
    w.override = {n: FakeResponse(503) for n in range(3, 20)}       # the main event and one twin answer
    sync(w, monkeypatch)
    assert {tuple(r[:8]) for r in rows(a)} == before
    w.override = {}
    advance(monkeypatch, 13)
    sync(w, monkeypatch)
    advance(monkeypatch, 13)
    sync(w, monkeypatch)
    assert all("+" not in r[8] for r in rows(a))


def test_theatres_stay_listed_when_the_showtimes_file_is_lost(make_monitor, monkeypatch):
    a, w = three_events(make_monitor)
    sync(w, monkeypatch)
    before = entry(a)
    explorer_snapshot.path().unlink()
    w.override = {n: FakeResponse(503) for n in range(1, 20)}
    advance(monkeypatch, 1)
    sync(w, monkeypatch)
    after = entry(a)
    assert {v["code"] for v in after["venues"]} == {v["code"] for v in before["venues"]}
    assert after["listings"] == before["listings"]
    w.override = {}
    advance(monkeypatch, 5)
    sync(w, monkeypatch)
    assert {v["code"] for v in entry(a)["venues"]} == {v["code"] for v in before["venues"]}
    assert "inherit" not in record(a)


def test_the_previous_release_can_still_read_and_write_the_file(make_monitor, monkeypatch):
    """Rolling back: the old reader takes the first eight values of a row and
    the film's own (oldest) read time; the old writer replaces whole films;
    and this code adopts what it wrote."""
    a, w = three_events(make_monitor)
    sync(w, monkeypatch)
    rec = record(a)
    for row in rec["shows"]:
        code, day, clock, label, fmt, event_fmt, session, sold = row[:8]
        assert code in rec["venues"] and day.isdigit()
    assert rec["read_at"] == min(p["read_at"] for p in rec["parts"].values())
    assert explorer_snapshot.load()["version"] == 1
    explorer_snapshot.record("hyderabad", [w.real.fetch(a, [D1, D2, D3])], listed_ids={a.id})
    assert "parts" not in record(a)
    sync(w, monkeypatch)
    assert record(a)["parts"] and len(rows(a)) == 11


@pytest.mark.parametrize("broken", [
    "nonsense", {"parts": [], "events": {}}, {"parts": {}, "events": {}, "shows": "x"}, {"read_at": "?"},
    {"read_at": "2026-09-25T10:00:00+05:30", "shows": [["A"], None, "x"], "venues": [], "missing_dates": "no"},
])
def test_a_damaged_record_is_read_again_and_hurts_no_other_film(make_monitor, monkeypatch, broken):
    a, b = film(make_monitor, 0), film(make_monitor, 1)
    w = World([a, b], {m.event_code: {D1: [show("AMB", D1)]} for m in (a, b)})
    sync(w, monkeypatch)
    data = explorer_snapshot.load()
    data["movies"][a.id] = broken
    explorer_snapshot.save(data, at=now_ist())
    good = record(b)
    advance(monkeypatch, 2)
    result = sync(w, monkeypatch)
    assert result["ok"] and record(b) == good and rows(a, D1)


# ── who goes first ────────────────────────────────────────────────────────
def test_every_new_film_gets_its_first_read_before_any_film_s_second(make_monitor, monkeypatch):
    movies = [film(make_monitor, i) for i in range(10)]
    w = World(movies, {m.event_code: {d: [show("AMB", d)] for d in (D1, D2, D3)} for m in movies})
    budget(12)
    sync(w, monkeypatch)
    assert w.calls[:10] == [(m.event_code, "") for m in movies]
    assert all(entry(m)["venues"] for m in movies)


def test_no_part_waits_for_ever_when_there_is_always_more_urgent_work(make_monitor, monkeypatch):
    """A city too large for the budget: nearest dates alone would take every
    request. Each film's further dates are still read within two days."""
    movies = [film(make_monitor, i) for i in range(30)]
    calendar = [(datetime(2026, 9, 25) + timedelta(days=i)).strftime("%Y%m%d") for i in range(12)]
    w = World(movies, {m.event_code: {d: [show("AMB", d, "2359")] for d in calendar} for m in movies})
    budget(8)
    asked: dict[str, set[bool]] = {m.event_code: set() for m in movies}
    for run in range(8 * 5):                                        # eight runs a day, five days
        near = now_ist().strftime("%Y%m%d")
        budget(8)
        sync(w, monkeypatch)
        assert len(w.calls) <= 8
        for code, day in w.calls:
            asked[code].add(bool(day) and day > near)
        advance(monkeypatch, 3)
    assert all(asked[m.event_code] == {False, True} for m in movies)
    known = [refresh.coverage(record(m), m, now_ist()) for m in movies]
    assert not any(k["never"] for k in known)


def test_today_is_not_read_again_once_its_last_show_has_started(make_monitor, monkeypatch):
    a = film(make_monitor)
    w = World([a], {a.event_code: {TODAY: [show("AMB", TODAY, "2130")], D1: [show("AMB", D1)]}})
    sync(w, monkeypatch)
    data = explorer_snapshot.load()
    for info in data["movies"][a.id]["parts"].values():
        info["read_at"] = to_iso(parse_iso(info["read_at"]) - timedelta(hours=13))
    explorer_snapshot.save(data, at=now_ist())
    sync(w, monkeypatch)                                            # 22:20: the 21:30 show is under way
    assert w.calls == [(a.event_code, D1)]                          # tomorrow is due again, today is over


# ── any order, any interruption ───────────────────────────────────────────
def test_random_histories_never_invent_lose_or_duplicate_a_show(make_monitor, monkeypatch):
    """Random cities, budgets, failures, refusals and changes over simulated
    days. After every sync: no show twice, no show the city never listed for
    that event and date, and each part's shows are exactly what BookMyShow
    answered when that part was last read."""
    rng = random.Random(20261224)
    days = [(datetime(2026, 9, 25) + timedelta(days=i)).strftime("%Y%m%d") for i in range(7)]
    for _round in range(6):
        explorer_snapshot.path().unlink(missing_ok=True)
        catalogue.save_catalogue({"movies": [], "sync": {}}, mirror=False)
        movies, events = [], {}
        for i in range(rng.randint(2, 6)):
            sibs = tuple((f"ET00{_round}{i}{k}777", rng.choice(["3D", "4DX 3D", "Dolby Cinema 3D"]))
                         for k in range(rng.randint(0, 3)))
            m = film(make_monitor, i, sibs)
            movies.append(m)
            for code in (m.event_code, *m.variant_codes):
                events[code] = {d: [show(v, d, f"{rng.randint(10, 23)}00", session=f"{code}{v}{d}{n}")
                                    for n, v in enumerate(rng.sample(["A", "B", "C", "D"], rng.randint(1, 3)))]
                                for d in rng.sample(days, rng.randint(0, 5))}
        w = World(movies, events)
        truth: dict[tuple[str, str], set] = {}
        ever: dict[str, set] = {code: set() for code in events}
        for _run in range(14):
            for code, dated in events.items():                      # the city changes between syncs
                for d in dated:
                    if rng.random() < 0.2:
                        dated[d] = [s for s in dated[d] if rng.random() < 0.7]
                ever[code] |= {s["session_id"] for shows_ in dated.values() for s in shows_}
            w.override = {n: FakeResponse(rng.choice([500, 403, 404, 429])) for n in range(1, 40)
                          if rng.random() < 0.08}
            budget(rng.choice([8, 12, 18]))
            stamp = to_iso(now_ist())
            sync(w, monkeypatch)
            for m in movies:
                rec = record(m)
                ids = [r[6] for r in rec["shows"]]
                assert len(ids) == len(set(ids))
                for r in rec["shows"]:
                    assert r[6] in ever[r[8]]
                for key, info in rec["parts"].items():
                    code, _, d = key.partition("|")
                    if info.get("read_at") == stamp and d and d in events[code]:
                        truth[code, d] = {s["session_id"] for s in events[code][d]}
                    if info.get("read_at") and d and (code, d) in truth:
                        assert {r[6] for r in rec["shows"] if r[8] == code and r[1] == d} == truth[code, d]
            from monitor import ratelimit
            ratelimit.reset_memory()
            advance(monkeypatch, rng.choice([2, 3, 7]))


# ── damaged, renamed, gone, midnight (independent review) ─────────────────
ROW = ["AMB", D1, "1900", "", "", "", "s", 0]
DAMAGED = [
    {"parts": {}, "events": {"E": None}}, {"parts": {}, "events": {"E": []}},
    {"parts": {"x|20260926": {"read_at": 5}}, "events": {}}, {"parts": {}, "events": {"E": {"dates": [20260926]}}},
    {"parts": {}, "events": {"E": {"dates": 5}}}, {"parts": {}, "events": {}, "venues": []},
    {"parts": {}, "events": {}, "shows": [[["l"], *ROW[1:], "E"]]}, {"parts": {}, "events": {}, "shows": 5},
    {"parts": {}, "events": {}, "venues": {"AMB": ["one"]}, "shows": [[*ROW, "E"]]},
    {"parts": {"E|20260926": {"idle": 5}}, "events": {}}, {"parts": {"E|20260926": {"idle": [["a"]]}}, "events": {}},
    {"parts": {"E|": {"fails": "x", "failed_at": "2026-09-25T10:00:00+05:30"}}, "events": {}},
    {"read_at": "2026-09-25T10:00:00+05:30", "shows": [[["A"], *ROW[1:]]]},
    {"read_at": "2026-09-25T10:00:00+05:30", "shows": 5}, {"parts": {}, "events": {}, "delisted_at": 5},
]


def two_films(make_monitor):
    a, b = film(make_monitor, 0), film(make_monitor, 1)
    return a, World([a, b], {m.event_code: {D1: [show("AMB", D1)]} for m in (a, b)})


@pytest.mark.parametrize("bad", DAMAGED, ids=range(len(DAMAGED)))
def test_a_damaged_record_is_read_again_and_stops_nothing(make_monitor, monkeypatch, bad):
    a, w = two_films(make_monitor)
    sync(w, monkeypatch)
    data = explorer_snapshot.load()
    data["movies"][a.id] = json.loads(json.dumps(bad).replace('"E', f'"{a.event_code}'))
    explorer_snapshot.save(data, at=now_ist())
    advance(monkeypatch, 13)
    assert sync(w, monkeypatch)["ok"] and rows(a, D1) and len(w.calls) == 2


@pytest.mark.parametrize("name,value", [
    ("venues", None), ("venues", 5), ("listings", 5), ("listings", {D1: {"A": 5}}), ("venues", [{"code": ["x"]}]),
    ("bookable_dates", 5), ("detail_failed_at", 5)])
def test_a_damaged_catalogue_row_stops_nothing(make_monitor, monkeypatch, name, value):
    from config.store import load_catalogue, save_catalogue

    a, w = two_films(make_monitor)
    sync(w, monkeypatch)
    stored = load_catalogue()
    stored["movies"][0][name] = value
    save_catalogue(stored, mirror=False)
    explorer_snapshot.path().unlink()
    advance(monkeypatch, 13)
    assert sync(w, monkeypatch)["ok"] and rows(a, D1) and len(w.calls) == 2
    assert entry(a)["listings"][D1]


def test_an_event_the_older_record_never_read_is_not_adopted_as_read(make_monitor, monkeypatch):
    a, w = legacy(make_monitor, monkeypatch, siblings=SIB[:1], hours=2)
    b = replace(a, variants=SIB)                                    # a premium event was added since
    w.movies = [b]
    sync(w, monkeypatch)
    assert {code for code, _ in w.calls} == {SIB[1][0]}


def test_a_late_show_does_not_mark_the_next_day_read(make_monitor, monkeypatch):
    a = film(make_monitor)
    w = World([a], {a.event_code: {d: [show("AMB", d)] for d in (D1, D2, D3, D4)}})
    w.events[a.event_code][D3].append(show("AMB", D4, "0015"))      # listed in D3's answer
    _patch_provider(monkeypatch, w)
    catalogue.sync_region("hyderabad")
    sync(w, monkeypatch)
    assert rows(a, D4) and not (record(a)["parts"].get(f"{a.event_code}|{D4}") or {}).get("read_at")


def test_blank_answers_never_empty_a_film_a_closed_list_does(make_monitor, monkeypatch):
    a = film(make_monitor)
    w = World([a], {a.event_code: {d: [show("AMB", d)] for d in (D1, D2, D3)}})
    sync(w, monkeypatch)
    w.events[a.event_code] = {}
    advance(monkeypatch, 13)
    sync(w, monkeypatch)
    # No show and no list of dates: not believed, however often it comes.
    assert len(rows(a)) == 3 and entry(a)["bookable_dates"] == [D1, D2, D3]
    for hours in (2, 2, 2):
        advance(monkeypatch, hours)
        sync(w, monkeypatch)
        assert len(rows(a)) == 3 and entry(a)["bookable_dates"] == [D1, D2, D3]
    closed = FakeResponse(200, build_payload([], bookable_dates=(), closed_dates=(D1, D2, D3)))
    w.override = {(a.event_code, d): closed for d in (D1, D2, D3)}
    for hours in (24, 24):
        advance(monkeypatch, hours)
        sync(w, monkeypatch)
    assert rows(a) == [] and entry(a)["listings"] == {} and entry(a)["bookable_dates"] == []


def test_an_answer_for_yesterday_does_not_mark_today_read(make_monitor, monkeypatch):
    a = film(make_monitor)
    w = World([a], {a.event_code: {TODAY: [show("LATE", TODAY, "2350")], D1: [show("AMB", D1)]}})
    monkeypatch.setattr(suite, "SUITE_NOW", suite.SUITE_NOW.replace(hour=23, minute=59, second=59))
    real = w.fetch

    def across_midnight(movie, dates=None):
        answer = real(movie, dates)
        if len(w.calls) == 1:
            monkeypatch.setattr(suite, "SUITE_NOW", suite.SUITE_NOW + timedelta(seconds=2))
        return answer

    w.fetch = across_midnight
    sync(w, monkeypatch)
    assert w.calls == [(a.event_code, ""), (a.event_code, D1)] and rows(a, D1)


def test_further_dates_get_their_turn_when_a_run_may_send_only_a_few(make_monitor, monkeypatch):
    """The turn goes on from run to run: counted per run, a run of three
    never reached a further date."""
    movies = [film(make_monitor, i) for i in range(12)]
    w = World(movies, {m.event_code: {d: [show("AMB", d)] for d in (D1, D2, D3)} for m in movies})
    budget(18)
    sync(w, monkeypatch)                                            # every film's nearest date, few others
    advance(monkeypatch, 31)                                        # and all of them are too old again
    monkeypatch.setattr(catalogue.allowance, "room_for_sync", lambda _now: 4)      # one lists the city
    asked = []
    for _ in range(4):
        sync(w, monkeypatch)
        assert len(w.calls) == 3
        asked += [day > now_ist().strftime("%Y%m%d") for _, day in w.calls]
        advance(monkeypatch, 2)
    assert 2 <= sum(asked) <= 4


def test_the_previous_release_is_told_which_dates_were_not_read(make_monitor, monkeypatch):
    a, w = three_events(make_monitor)
    budget(8)
    monkeypatch.setattr(catalogue.allowance, "room_for_sync", lambda _now: 2)      # one lists the city
    sync(w, monkeypatch)
    assert D2 in record(a)["missing_dates"]
    monkeypatch.setattr(catalogue.allowance, "room_for_sync", lambda _now: 18)
    sync(w, monkeypatch)
    assert "missing_dates" not in record(a)


def test_a_run_killed_between_the_two_files_reads_the_part_again(make_monitor, monkeypatch):
    class Killed(BaseException):
        pass

    a, w = two_films(make_monitor)
    real, saves = explorer_snapshot.save, []

    def save(data, **kw):
        saves.append(1)
        if len(saves) == 2:
            raise Killed
        real(data, **kw)

    monkeypatch.setattr(explorer_snapshot, "save", save)
    with pytest.raises(Killed):
        sync(w, monkeypatch)
    assert entry(a)["venues"][0]["categories"]                      # the catalogue has the prices …
    monkeypatch.setattr(explorer_snapshot, "save", real)
    sync(w, monkeypatch)
    assert (a.event_code, "20260925") in w.calls or w.calls[0][0] == a.event_code   # … and the part is asked again


def test_tomorrow_is_read_before_it_becomes_the_nearest_date(make_monitor, monkeypatch):
    """Ahead of routine refreshes: at midnight every film's nearest date
    changes, and one never read left the film without a current listing."""
    a, b = film(make_monitor, 0), film(make_monitor, 1)
    w = World([a, b], {m.event_code: {d: [show("AMB", d, "2350")] for d in (TODAY, D1, D2)} for m in (a, b)})
    sync(w, monkeypatch)
    now = now_ist()
    rec = record(a)
    rec["parts"].pop(f"{a.event_code}|{D1}")
    rec["parts"].pop(f"{a.event_code}|{D2}")
    rec["parts"][f"{a.event_code}|{TODAY}"]["read_at"] = to_iso(now - timedelta(hours=13))
    waiting = refresh.due(rec, a, now)
    assert (waiting[0].date, waiting[0].tier) == (D1, refresh.NEXT)
    assert {(p.date, p.tier) for p in waiting[1:]} == {(D2, refresh.DUE), (TODAY, refresh.DUE)}
    late = {**rec, "parts": {**rec["parts"], f"{a.event_code}|{D1}": {"read_at": to_iso(now)}}}
    assert D1 not in [p.date for p in refresh.due(late, a, now)]


def test_a_showtimes_file_that_cannot_be_written_is_a_failed_run_with_the_catalogue_kept(make_monitor, monkeypatch):
    def refused(*_a, **_k):
        raise OSError("synthetic: disk full")

    a, w = two_films(make_monitor)
    monkeypatch.setattr(explorer_snapshot, "save", refused)
    result = sync(w, monkeypatch)
    assert result["failed"] == 1 and result["status"] is not SyncStatus.OK
    assert entry(a)["listings"][D1]


def test_an_answer_with_only_a_past_day_is_not_asked_for_on_every_run(make_monitor, monkeypatch):
    a = film(make_monitor)
    w = World([a], {a.event_code: {TODAY: [show("LATE", TODAY, "2350")]}})
    past = build_payload([show("LATE", "20260924", "2350")], bookable_dates=("20260924",), closed_dates=())
    w.override = {n: FakeResponse(200, past) for n in range(1, 50)}
    asked = 0
    for _ in range(6):
        sync(w, monkeypatch)
        asked += len(w.calls)
        advance(monkeypatch, 2)
    assert asked == 3 and rows(a) == []                             # every four hours, not every sync


def test_an_event_that_stays_gone_is_not_asked_for_at_every_sync(make_monitor, monkeypatch):
    a, w = three_events(make_monitor)
    del w.events[SIB[0][0]]
    w.events[SIB[1][0]][D3] = [show("ALUC", D3, "1130", "DOLBY CINEMA")]     # on sale to the end
    asked = []
    for _ in range(36):
        sync(w, monkeypatch)
        asked += [c for c in w.calls if c[0] == SIB[0][0]]
        assert not (entry(a).get("detail_incomplete") and now_ist().hour not in (0, 1))
        advance(monkeypatch, 2)
    assert len(asked) <= 13                                         # of 36 syncs in three days
