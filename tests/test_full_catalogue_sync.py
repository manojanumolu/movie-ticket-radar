"""The full catalogue sync, over a whole real city (``tests/city.py``).

``sync_catalogue.main`` → ``catalogue.sync_region`` → the real BookMyShow
adapter → a synthetic BookMyShow. What is asserted is read back from the two
files the pages read. No request leaves the tests, and nothing here says that
the live site would answer 183 requests: only that this program asks for all
of them, keeps all of them, and never calls less than all of them complete.
"""

from __future__ import annotations

import copy
import json
from collections import Counter
from datetime import timedelta

import pytest
from requests.exceptions import ConnectionError as Lost

import sync_catalogue
import tests.conftest as suite
from config.store import load_catalogue
from explorer import snapshot as explorer_snapshot
from monitor import catalogue, ratelimit
from monitor.catalogue import SyncStatus
from platforms.bookmyshow import BookMyShowProvider
from platforms.request_gate import Cooldown
from tests.city import EVENTS, FILMS, READS, SHOWS, Site
from tests.conftest import FakeResponse, build_payload
from tests.test_bookmyshow_rate_limit_gate import seed
from tests.test_catalogue import _patch_provider


@pytest.fixture
def site(monkeypatch, request):
    site = Site()
    if not any(name in request.node.name for name in ("proves_it", "size_it_says")):
        # What may go wrong has nothing to do with how many shows there are:
        # all films, events and dates, with a few shows each.
        for _film, event in site.events.values():
            few = Counter()
            event["shows"] = [s for s in event["shows"] if not few.update([s[1]]) and few[s[1]] <= 3]
    monkeypatch.setattr(suite, "SUITE_NOW", site.at)
    provider = BookMyShowProvider(session=site, sleeper=lambda _s: None)
    _patch_provider(monkeypatch, provider)
    site.provider = provider
    return site


def advance(monkeypatch, hours):
    monkeypatch.setattr(suite, "SUITE_NOW", suite.SUITE_NOW + timedelta(hours=hours))


def sync():
    return catalogue.sync_region("hyderabad", mirror=False)


def again(site):
    """Forget what was asked, keep what is stored."""
    site.asked.clear()
    site._times.clear()


def entry_of(film):
    return catalogue.find_entry("bookmyshow:" + film["events"][0]["code"])


def record_of(film):
    return explorer_snapshot.load()["movies"]["bookmyshow:" + film["events"][0]["code"]]


def rows_of(film):
    return record_of(film)["shows"]


def assert_all_is_stored(site):
    """Both files hold the whole city, compared with the fixture itself."""
    data = site.data
    assert len(catalogue.list_entries("hyderabad")) == FILMS
    total = 0
    for film in data["films"]:
        entry, rows, sold = entry_of(film), rows_of(film), site.shows(film)
        total += len(rows)
        assert {(r[0], r[1], r[2], r[6], r[8]) for r in rows} == {(s[0], s[1], s[2], s[4], s[5]) for s in sold}, film["title"]
        assert len(rows) == len(sold)                                    # nothing twice
        # theatres, with their names and areas
        theatres = {s[0] for s in sold}
        assert {v["code"] for v in entry["venues"]} == theatres
        assert all([v["name"], v["area"]] == data["venues"][v["code"]] for v in entry["venues"])
        # screens and formats, on each date
        labels = {e["code"]: e["format"] for e in film["events"][1:]}
        for venue, day, _t, screen, _s, event in sold:
            named = entry["listings"][day][venue]
            assert not screen or screen in named, (film["title"], screen, named)
            assert event not in labels or labels[event] in named
        # languages, versions, dates, prices
        movie = catalogue.movie_from_entry(entry)
        assert (movie.title, movie.language) == (film["title"], film["language"])
        assert movie.variants == tuple((e["code"], e["format"]) for e in film["events"][1:])
        assert entry["bookable_dates"] == sorted({d for e in film["events"] for d in e["dates"]})
        for v in entry["venues"]:
            wanted = film["prices"].get(v["code"]) or [["GOLD", "200.00"]]
            assert {(c["name"], float(c["price"])) for c in v["categories"]} >= {(n, float(p)) for n, p in wanted if p}
        assert not entry.get("detail_incomplete") and not entry.get("pending_dates") and entry["resolved_at"]
    assert total == sum(len(e["shows"]) for _f, e in site.events.values())


# ── the whole city ────────────────────────────────────────────────────────
def test_the_fixture_is_the_size_it_says(site):
    assert (len(site.data["films"]), len(site.events), len(site.required()),
            sum(len(site.shows(f)) for f in site.data["films"])) == (FILMS, EVENTS, READS, SHOWS)


def test_one_run_syncs_every_film_of_the_city_and_proves_it(site, capsys):
    assert sync_catalogue.main(["--city", "hyderabad"]) == 0
    out = capsys.readouterr().out
    print(out)
    # Asked for: everything, once. An event's first request names its dates.
    first = {code: min(e["dates"]) for code, (_f, e) in site.events.items()}
    asked = [(e, d or first[e]) for e, d in site.asked]
    assert Counter(asked) == Counter(site.required()) and site.listings == 1
    assert_all_is_stored(site)
    assert sum(len(rows_of(f)) for f in site.data["films"]) == SHOWS
    # The reconciliation, as printed and as recorded.
    for line in ("Films left out of the list 0 0", "Eligible films 45 45", f"{len({d for _, d in site.required()})} date(s), 68 version(s), 4388 show(s)", "Films attempted 45 45", "Films fully synced 45 45", "Films partially synced 0 0",
                 "Failed films 0 0", "Films not reached 0 0", "Event-and-date reads 183 183", "Missing required details 0 0",
                 "Overall completion 100% 100%"):
        assert line in " ".join(out.split()), line
    record = load_catalogue()["sync"]["hyderabad"]
    assert (record["status"], record["outcome"], record["percent"], record["movie_count"]) == ("OK", "complete", 100, FILMS)
    assert record["completed_at"] and record["incomplete"] == [] and record["requests"] == READS


def test_no_number_of_films_is_too_many(site):
    """No cap, no rotation: three such cities in one list are read in one run."""
    films = site.data["films"]
    for n in (1, 2):
        for film in copy.deepcopy(films[:FILMS]):
            for e in film["events"]:
                e["code"] = f"ET{int(e['code'][2:]) + n * 10_000_000:08d}"
            film["title"] += f" ({n})"
            films.append(film)
    site.events = {e["code"]: (f, e) for f in films for e in f["events"]}
    report = sync()["report"]
    assert report.complete and report.eligible == 3 * FILMS and len(site.asked) == 3 * READS


def test_the_next_sync_reads_everything_anew(site, monkeypatch):
    sync()
    again(site)
    advance(monkeypatch, 6)
    result = sync()
    assert result["complete"] and not result["report"].resumed and len(site.asked) == READS
    assert_all_is_stored(site)


# ── what goes wrong ──────────────────────────────────────────────────────
def test_a_read_that_fails_is_retried_after_the_others(site):
    lost = [("ET00482388", "20261128"), (site.data["films"][20]["events"][0]["code"], "")]
    site.answer = lambda e, d, nth: Lost("reset") if (e, d) in lost and nth <= 3 else None     # the adapter tries 3 times
    result = sync()
    assert result["complete"] and result["report"].retried == 2
    assert_all_is_stored(site)


def test_one_film_that_fails_does_not_make_the_catalogue_look_complete(site, capsys):
    film = site.data["films"][27]
    assert film["title"] == "Hexed"
    codes = {e["code"] for e in film["events"]}
    site.answer = lambda e, d, nth: FakeResponse(503) if e in codes else None
    assert sync_catalogue.main([]) == sync_catalogue.INCOMPLETE
    out = capsys.readouterr().out
    record = load_catalogue()["sync"]["hyderabad"]
    assert (record["status"], record["outcome"], record["synced"], record["failed"]) == ("PARTIAL", "incomplete", 44, 1)
    assert 0 < record["percent"] < 100 and "completed_at" not in record
    assert [f["title"] for f in record["incomplete"]] == ["Hexed"] and record["incomplete"][0]["kind"] == catalogue.NO_ANSWER
    assert "NOT COMPLETE" in out and "- Hexed: no answer from BookMyShow" in out and "100% 100%" not in " ".join(out.split())
    # The other 44 are complete and stored.
    for other in site.data["films"]:
        if other is not film:
            assert {(r[0], r[1], r[2], r[6], r[8]) for r in rows_of(other)} == {
                (s[0], s[1], s[2], s[4], s[5]) for s in site.shows(other)}


def test_one_date_of_one_version_missing_is_a_partial_film(site):
    film = site.data["films"][27]
    version = next(e for e in film["events"][1:] if len(e["dates"]) > 1)
    site.answer = lambda e, d, nth: FakeResponse(500) if (e, d) == (version["code"], version["dates"][-1]) else None
    report = sync()["report"]
    assert (report.synced, report.partial, report.failed, report.read, report.missing) == (44, 1, 0, READS - 1, 1)
    assert report.percent == 99 and not report.complete
    assert report.incomplete[0]["missing"] == [f"{version['format']}|{version['dates'][-1]}"]


def test_an_older_answer_is_kept_and_counted_as_stale(site, monkeypatch):
    sync()
    before = rows_of(site.data["films"][3])
    again(site)
    advance(monkeypatch, 6)
    code = site.data["films"][3]["events"][0]["code"]
    site.answer = lambda e, d, nth: FakeResponse(502) if e == code else None
    report = sync()["report"]
    assert (report.stale, report.missing, report.failed, report.synced) == (3, 0, 1, 44)
    assert rows_of(site.data["films"][3]) == before
    assert load_catalogue()["sync"]["hyderabad"]["completed_at"].startswith("2026-11-27T09")   # the last complete one


def test_a_software_error_is_named_as_one(site):
    code = site.data["films"][5]["events"][0]["code"]
    site.answer = lambda e, d, nth: ZeroDivisionError("bug") if e == code else None
    report = sync()["report"]
    assert not report.complete and report.incomplete[0]["kind"] == catalogue.SOFTWARE and report.synced == 44


def test_an_answer_with_nothing_in_it_is_not_counted_as_read(site):
    code = site.data["films"][5]["events"][0]["code"]
    empty = build_payload([], bookable_dates=(), closed_dates=())
    site.answer = lambda e, d, nth: FakeResponse(200, empty) if e == code else None
    report = sync()["report"]
    assert not report.complete and report.synced == 44 and report.incomplete[0]["kind"] == catalogue.UNAVAILABLE


def test_a_withdrawn_version_is_settled_not_missing(site):
    """BookMyShow itself says a version is gone (404 for its own page): it has
    no shows, and the film is complete without it."""
    film = site.data["films"][0]
    gone = film["events"][2]["code"]
    site.answer = lambda e, d, nth: FakeResponse(404) if e == gone else None
    report = sync()["report"]
    assert report.complete and not [r for r in rows_of(film) if r[8] == gone]


@pytest.mark.parametrize("status, name", [(429, "HTTP 429"), (403, "refus"), (401, "refus")])
def test_a_refusal_stops_the_run_and_says_what_is_missing(site, status, name):
    site.answer = lambda e, d, nth: FakeResponse(status) if len(site.asked) == 22 else None
    result = sync()
    report = result["report"]
    assert len(site.asked) == 22                                          # not one request more, and no retry
    assert not result["complete"] and result["status"] is SyncStatus.PARTIAL and report.read == 21 and report.stopped
    assert report.synced + report.partial + report.failed + report.not_attempted == FILMS and report.not_attempted > 30
    assert len(report.incomplete) == FILMS - report.synced
    assert load_catalogue()["sync"]["hyderabad"]["outcome"] == "incomplete"


# ── interrupted and gone on with ──────────────────────────────────────────
def test_the_next_run_goes_on_where_a_refused_one_stopped(site, monkeypatch):
    site.answer = lambda e, d, nth: FakeResponse(429) if len(site.asked) == 100 else None
    sync()
    done = {(e, d) for e, d in site.asked[:-1]}
    again(site)
    site.answer = lambda e, d, nth: None
    advance(monkeypatch, 6)
    result = sync()
    assert result["complete"] and result["report"].resumed and len(site.asked) == READS - 99
    assert not done & {(e, d) for e, d in site.asked if d}
    assert_all_is_stored(site)


@pytest.mark.parametrize("after", [1, 50, 182])
def test_a_killed_run_loses_no_answer(site, monkeypatch, after):
    """The process ends between two requests: no code of ours runs any more."""
    class Killed(BaseException):
        pass

    site.answer = lambda e, d, nth: Killed() if len(site.asked) == after + 1 else None
    with pytest.raises(Killed):
        sync()
    record = load_catalogue()["sync"]["hyderabad"]
    assert (record["status"], record["outcome"]) == ("PARTIAL", "running")            # never OK
    again(site)
    site.answer = lambda e, d, nth: None
    advance(monkeypatch, 1)
    result = sync()
    assert result["complete"] and len(site.asked) == READS - after
    assert_all_is_stored(site)


def test_an_old_unfinished_pass_is_begun_anew(site, monkeypatch):
    site.answer = lambda e, d, nth: FakeResponse(429) if len(site.asked) == 100 else None
    sync()
    again(site)
    site.answer = lambda e, d, nth: None
    advance(monkeypatch, 13)
    result = sync()
    assert result["complete"] and not result["report"].resumed and len(site.asked) == READS


def test_an_unreachable_site_is_given_up_and_reported(site):
    site.answer = lambda e, d, nth: Lost("down")
    report = sync()["report"]
    assert report.synced == 0 and not report.complete and report.percent == 0
    assert report.failed + report.not_attempted == FILMS
    films_asked = len({e for e, _ in site.asked})
    assert films_asked < 15                                                # three rounds of three films, not 183 reads


def test_a_failed_write_is_not_a_complete_sync(site, monkeypatch):
    monkeypatch.setattr(explorer_snapshot, "save", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    result = sync()
    assert not result["complete"] and "disk full" in result["report"].unsaved


# ── the site's own changes ────────────────────────────────────────────────
def test_new_films_versions_and_dates_are_found(site, monkeypatch):
    sync()
    again(site)
    advance(monkeypatch, 24)                                                # 28 Nov
    films = site.data["films"]
    new = copy.deepcopy(films[12])
    new["title"], new["events"][0]["code"] = "Brand New", "ET00999001"
    films.append(new)
    version = {"code": "ET00999002", "format": "IMAX 3D", "dates": ["20261128"],
               "shows": [["ACAS", "20261128", "2230", "10:30 PM", 0, "imax-1", 0]]}
    films[4]["events"].append(version)
    main = films[3]["events"][0]                                            # sells 7 dates; 30 Nov is now in the window
    main["shows"].append(["ACAS", "20261130", "1100", "11:00 AM", 0, "late-1", 0])
    site.events = {e["code"]: (f, e) for f in films for e in f["events"]}
    result = sync()
    assert result["complete"] and result["report"].eligible == FILMS + 1
    first = {c: min((d for d in e["dates"] if d >= "20261128"), default="") for c, (_f, e) in site.events.items()}
    asked = {(e, d or first[e]) for e, d in site.asked}
    # An event that sold 27 Nov only is asked whether it sells another day now.
    assert {(e, d) for e, d in asked if d} == site.required("20261128") and {e for e, _ in asked} == set(site.events)
    assert entry_of(new)["venues"] and "IMAX 3D" in json.dumps(entry_of(films[4])["listings"])
    assert "20261130" in entry_of(films[3])["listings"]


def test_a_film_no_longer_listed_leaves_the_catalogue(site, monkeypatch):
    sync()
    gone = site.data["films"].pop()
    for e in gone["events"]:
        del site.events[e["code"]]                                          # BookMyShow has no page for it any more
    again(site)
    advance(monkeypatch, 6)
    assert sync()["complete"] and entry_of(gone) is None and len(catalogue.list_entries("hyderabad")) == FILMS - 1


def test_a_failed_list_of_films_changes_nothing(site):
    sync()
    before = load_catalogue()["movies"]
    site.get = lambda url, **kw: FakeResponse(503)
    result = sync()
    assert result["status"] is SyncStatus.ERROR and load_catalogue()["movies"] == before


# ── a pause in force ──────────────────────────────────────────────────────
def paused(site, ends_in):
    """BookMyShow has refused another process, and named an end."""
    ratelimit.reset_memory()
    ratelimit.install().virtual_sleep = True
    seed(Cooldown(until=site.at + ends_in, strikes=1, open=True, last_429_at=site.at - timedelta(minutes=5),
                  pause_s=600.0, reason="HTTP 429 (another process)"))


def test_a_pause_named_by_bookmyshow_is_kept_to_and_the_run_is_no_success(site, capsys):
    sync()
    before = load_catalogue()["movies"]
    again(site)
    paused(site, timedelta(hours=20))
    assert sync_catalogue.main([]) == sync_catalogue.INCOMPLETE
    assert site.asked == [] and site.listings == 1 and "NOT complete" in capsys.readouterr().out
    assert load_catalogue()["movies"] == before


def shown():
    """What the pages say: (banner status, its message, the schedule's first line)."""
    from config.timezone import now_ist
    from ui import catalogue_health, catalogue_schedule

    state = catalogue.sync_state("hyderabad")
    now, held = now_ist(), catalogue_health.held(state)
    info = catalogue_schedule.next_sync({}, now, [(0, (1, 7, 13, 19))])
    return *catalogue_health.banner(state, catalogue_health.Health(films=3)), catalogue_schedule.lines(info, now, held)[0][1]


def test_a_run_held_by_a_pause_says_paused_and_until_when(site):
    sync()
    before = load_catalogue()["sync"]["hyderabad"]
    again(site)
    paused(site, timedelta(hours=20))
    sync_catalogue.main([])
    after = load_catalogue()
    assert {k: v for k, v in after["sync"]["hyderabad"].items() if not k.startswith("hold")} == before
    status, said, following = shown()
    assert status == "PAUSED" and "may start again after" in said and following.startswith("Next full")
    ratelimit.reset_memory()
    ratelimit.install()
    sync_catalogue.main([])
    assert load_catalogue() == after                             # said once: no new commit, no new deployment


@pytest.mark.parametrize("status, said", [(403, "BLOCKED"), (429, "PAUSED")])
@pytest.mark.parametrize("where", ["listing", "midway"])
def test_a_refusal_and_a_wait_are_told_apart_wherever_they_come(site, monkeypatch, status, said, where):
    if where == "listing":
        site.get = lambda *a, **k: FakeResponse(status)
    else:
        site.answer = lambda e, d, nth: FakeResponse(status) if len(site.asked) == 22 else None
    sync()
    assert shown()[0] == said
    assert ("No catalogue sync is expected" in shown()[2]) == (status == 403)


def test_a_failure_and_a_success_are_neither(site):
    sync()
    assert shown()[0] == "OK" and "hold" not in load_catalogue()["sync"]["hyderabad"]
    site.get = lambda url, **kw: FakeResponse(503)
    sync()
    assert shown()[0] == "ERROR" and "hold" not in load_catalogue()["sync"]["hyderabad"]


def test_a_run_held_by_a_refusal_another_process_met_says_blocked(site):
    sync()
    again(site)
    ratelimit.reset_memory()
    ratelimit.install()
    at = site.at - timedelta(minutes=5)
    seed(Cooldown(until=site.at + timedelta(days=3650), strikes=1, open=True, last_429_at=at, pause_s=600.0,
                  reason="HTTP 403, refused by BookMyShow", refused_at=at))
    assert sync_catalogue.main([]) == sync_catalogue.INCOMPLETE and site.asked == []
    assert shown()[0] == "BLOCKED" and catalogue.sync_state("hyderabad")["status"] is SyncStatus.OK
    again(site)                                                  # allowed again, and read: the word goes
    ratelimit.reset_memory()
    ratelimit.install()
    seed(Cooldown())
    sync()
    assert shown()[0] == "OK"


def test_after_a_pause_the_whole_city_is_read_at_the_gate_s_own_pace(site):
    """The first requests after a pause are spaced: waited for, not a failure."""
    paused(site, timedelta(seconds=-5))
    result = sync()
    assert result["complete"] and len(site.asked) == READS
    assert_all_is_stored(site)


# ── C1 to C4 of the audit of 27 December ──────────────────────────────────
def record():
    return load_catalogue()["sync"]["hyderabad"]


@pytest.mark.parametrize("stored", [True, False], ids=["films known", "nothing known yet"])
def test_c1_an_empty_list_of_films_is_never_a_complete_sync(site, monkeypatch, capsys, stored):
    if stored:
        sync()
        advance(monkeypatch, 6)
        again(site)
    before = load_catalogue().get("movies")
    site.data["films"][:] = []
    assert sync_catalogue.main([]) != 0
    out = capsys.readouterr().out
    assert "sync complete" not in out and "::error::" in out and "came back empty" in out
    assert record()["status"] == "ERROR" and record()["outcome"] == "incomplete" and site.asked == []
    assert load_catalogue().get("movies", []) == (before or [])


@pytest.mark.parametrize("left", [5, 30])
def test_c2_a_shortened_list_is_not_100_percent_and_loses_no_film(site, monkeypatch, capsys, left):
    sync()
    advance(monkeypatch, 6)
    again(site)
    del site.data["films"][left:]                                           # the pages of the others still answer
    assert sync_catalogue.main([]) == sync_catalogue.INCOMPLETE
    out, last = capsys.readouterr().out, record()
    assert last["status"] == "PARTIAL" and last["list_short"] and last["percent"] < 100
    assert (last["listed"], last["unlisted"], last["eligible"]) == (left, FILMS - left, FILMS)
    assert len(catalogue.list_entries("hyderabad")) == FILMS and len(site.asked) == READS     # the others were asked for too
    assert "too short" in out and "100%       99%" in out and "sync complete" not in out
    assert last["completed_at"].startswith("2026-11-27T09")


def test_c2_a_list_of_half_the_films_is_short_although_the_others_are_gone(site, monkeypatch):
    sync()
    gone = site.data["films"][20:]
    del site.data["films"][20:]
    for film in gone:
        for e in film["events"]:
            del site.events[e["code"]]
    for _ in range(3):                                                       # and stays short, however often it is said
        advance(monkeypatch, 6)
        result = sync()
        assert not result["complete"] and result["report"].list_short and record()["expected_films"] == FILMS
    advance(monkeypatch, 24 * 7)                                             # a week on it is what the city has
    for film in site.data["films"]:
        for e in film["events"]:
            e["dates"] = [f"202612{d:02d}" for d in range(5, 8)]
            e["shows"] = [["ACAS", d, "2200", "10:00 PM", 0, f"{e['code']}{d}", 0] for d in e["dates"]]
    assert sync()["complete"]


def test_c2_a_few_films_left_out_of_the_list_are_read_all_the_same(site, monkeypatch):
    sync()
    advance(monkeypatch, 6)
    again(site)
    out = [site.data["films"].pop() for _ in range(2)]
    result = sync()
    assert result["complete"] and result["report"].unlisted == 2 and result["report"].eligible == FILMS
    assert all(entry_of(f)["venues"] for f in out) and len(site.asked) == READS


def test_c3_the_pages_name_the_last_full_sync_not_a_later_failure_nor_an_old_batch(site, monkeypatch):
    from ui import catalogue_health, catalogue_schedule, catalogue_view

    old = {"status": "OK", "outcome": "complete", "at": "2026-11-25T22:06:21+05:30", "requests_sent": 18}
    assert catalogue_schedule.last_complete({"hyderabad": old}) is None
    rows = dict(catalogue_health.diagnostics(old, catalogue_health.Health()))
    assert rows["Last sync run"] == "Not recorded" and rows["Last full sync that was complete"] == "none recorded"
    sync()
    good = site.get
    site.get = lambda *a, **k: FakeResponse(503)
    advance(monkeypatch, 6)
    sync()
    rows = dict(catalogue_health.diagnostics(record(), catalogue_health.Health()))
    assert rows["Last sync run"] == "Not complete" and "HTTP 503" in rows["Stopped because"]
    assert rows["Last full sync that was complete"] == "2026-11-27 09:00"
    assert catalogue_schedule.last_complete(load_catalogue()["sync"]).isoformat() == "2026-11-27T09:00:00+05:30"
    assert catalogue_health.listings_age(catalogue_view.view("hyderabad"))[1] == "Updated 6h ago"      # not "just now"
    site.get = good
    advance(monkeypatch, 6)
    sync()
    assert record()["completed_at"].startswith("2026-11-27T21:00")


@pytest.mark.parametrize("between", ["error", "empty", "refused again"])
def test_c4_a_refused_pass_is_still_gone_on_with_after_a_failed_list(site, monkeypatch, between):
    site.answer = lambda e, d, nth: FakeResponse(429) if len(site.asked) == 100 else None
    sync()
    assert "HTTP 429" in record()["stopped"] and "HTTP 429" in record()["open_reason"]
    begun = record()["open_pass"]
    again(site)
    site.answer, good, films = (lambda *_a: None), site.get, site.data["films"]
    if between == "empty":
        site.data["films"] = []
    else:
        site.get = lambda *a, **k: FakeResponse(429 if between == "refused again" else 503)
    advance(monkeypatch, 5)
    sync()
    now = record()
    assert now["outcome"] == "incomplete" and now["stopped"] and "HTTP 429" in now["open_reason"]       # both are told
    assert now["open_pass"] == begun and ("empty" in now["stopped"]) == (between == "empty")
    site.get, site.data["films"] = good, films
    advance(monkeypatch, 5)
    result = sync()
    assert result["complete"] and result["report"].resumed and len(site.asked) == READS - 99
    assert not record().get("open_pass") and not record().get("open_reason")
