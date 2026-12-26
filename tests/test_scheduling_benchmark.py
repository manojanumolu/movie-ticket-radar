"""Watches and catalogue beside each other, measured on the real code.

The real worker tick, checker, planner, sync, gate, shared count and adapter
run over virtual time against a synthetic BookMyShow. Freshness is read from
``data/showtimes.json``, the file the pages show, not from what was sent. By
default two short runs guard the result. The whole table:

    BENCHMARK=1 PYTHONHASHSEED=1 python -m pytest -q -s tests/test_scheduling_benchmark.py

For an older revision copy this file into a worktree of it: what that one does
not have yet is not called. Offline measurements, not production.
"""

from __future__ import annotations

import json
import os
import random
import statistics
import threading
import time
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
import requests

import tests.conftest as suite
from config import store as config_store
from config.timezone import now_ist
from monitor import allowance, catalogue, checker, discovery, ratelimit
from monitor.models import Availability, TheatreTarget
from monitor.state import load_state, upsert_monitor, worker_store
from platforms import request_gate
from platforms.bookmyshow import BookMyShowProvider
from tests.conftest import FakeResponse, build_payload
from tests.test_catalogue_rate_limit import films
from tools import catalogue_due

try:
    from monitor import reservations
except ImportError:                       # an older revision
    reservations = None
try:
    from monitor import capacity, evidence, metrics
except ImportError:                       # an older revision
    capacity = evidence = metrics = None

FRESH = timedelta(hours=30)
LABELS = ("Dolby Cinema 3D", "4DX 3D", "3D", "EPIQ", "IMAX 3D", "HDR By Barco")
#: Events of film i (repeated): film 0 has one, film 9 seven.
SIBLINGS = (0, 0, 0, 1, 0, 0, 2, 0, 1, 6)
SCREENS = [TheatreTarget("ALUC", "Allu Cinemas", "Kokapet", "Dolby Cinema"),
           TheatreTarget("AMBH", "AMB Cinemas", "Gachibowli", "HDR By Barco"),
           TheatreTarget("PVRX", "PVR X", "X", "2D")]
#: (film, screen, minutes, first day, days, begins at, ends at) for each watch.
#: ``tickets``: about every two hours tickets for a watch really go on sale, under
#: a version and on a date drawn at random, and are gone 100 minutes later.
#: ``open_dates``: films whose watched dates are on sale already (not the screen).
#: ``grows``: (film, hour, how many) versions BookMyShow adds.
FIVE = [(f, 0, 5, 0, 1) for f in (0, 3, 6, 8, 9)]
MIXED = [(0, 2, 2, 0, 1), (3, 0, 5, 0, 1), (6, 1, 5, 0, 1), (8, 0, 10, 0, 1), (9, 0, 10, 0, 1)]
SCENARIOS = {
    "1 one small film": {"watches": [(0, 2, 5, 0, 1)]},
    "2 one large film": {"watches": [(9, 0, 5, 0, 1)]},
    "3 one large film, 3 dates": {"watches": [(9, 0, 5, 0, 3)]},
    "4 five films": {"watches": FIVE},
    "5 mixed 2, 5 and 10 minutes": {"watches": MIXED},
    "6 two people, overlapping": {"watches": [(9, 0, 5, 0, 1), (9, 1, 5, 0, 2), (0, 2, 5, 0, 1), (3, 0, 5, 0, 1)]},
    "7 versions appear one by one": {"watches": [(0, 2, 5, 0, 1), (3, 0, 5, 0, 1)],
                                     "grows": [(0, h, 1) for h in (6, 9, 12, 15, 18)]},
    "8 a new event": {"watches": [(9, 0, 5, 0, 1)], "grows": [(9, 12.2, 1)]},
    "9 new versions under heavy load": {"watches": FIVE, "grows": [(0, 7.3, 1), (3, 12.6, 1), (8, 17.4, 1)]},
    "10 one large, four small": {"watches": [(9, 0, 5, 0, 1), *((f, 2, 5, 0, 1) for f in (0, 1, 2, 4))]},
    "11 a quarter of requests fail": {"watches": [(9, 0, 5, 0, 1)], "fail": 0.25},
    "12 the network fails for 3 hours": {"watches": [(9, 0, 5, 0, 1)], "network": (13, 16)},
    "13 store down for an hour": {"watches": [(9, 0, 5, 0, 1)], "down": (14, 15)},
    "14 watch added": {"watches": [(0, 2, 5, 0, 1), (9, 0, 5, 0, 1, 12, None)]},
    "15 watch removed": {"watches": [(0, 2, 5, 0, 1), (9, 0, 5, 0, 1, 0, 12)]},
    "16 films, versions, dates on sale": {"watches": [(9, 0, 5, 0, 2), (6, 1, 5, 0, 2), (3, 0, 10, 0, 1)],
                                          "open_dates": (9, 6)},
    "17 six more versions at once": {"watches": [(0, 2, 5, 0, 1), (3, 0, 5, 0, 1)], "grows": [(0, 12.2, 6)]},
    "18 more than there is room for": {"watches": [(f, 0, 5, 0, 2) for f in (9, 19, 6, 16, 8, 3)],
                                       "open_dates": (9, 6, 8)},
}


class City:
    """Synthetic BookMyShow. Counts what it is sent, and what it is asked
    although the same was answered less than ten minutes ago."""

    def __init__(self, movies, fail):
        self.movies, self.fail, self.rng = movies, fail, random.Random(7)
        self.on_sale: dict[str, list[str]] = {}
        self.sent: list[datetime] = []
        self.by = defaultdict(int)
        self.last: dict = {}
        self.repeated = self.under_way = self.most = 0
        self.refuse = self.silent = False
        #: (version, date) -> the screen its tickets are for, while they are on sale
        self.released: dict[tuple[str, str], TheatreTarget] = {}
        self.first_asked: dict[str, datetime] = {}
        self.real = BookMyShowProvider(session=self, sleeper=lambda _s: None)
        self.base_dimensions: dict = {}
        self._sleep = lambda _s: None

    def clock(self, moment=None):
        """One time for both processes: never before the last request."""
        return max([moment or now_ist(), *self.sent[-1:]])

    def _count(self, what):
        gate = ratelimit.install()
        now = gate.now()
        self.sent.append(now)
        self.by[gate.role] += 1
        # The city's list, or one event on one date, asked for twice by two parts of the worker.
        before = self.last.get(what)
        if before and now - before[0] < timedelta(minutes=10) and (before[1] != gate.role or before[0] == now):
            self.repeated += 1
        self.last[what] = (now, gate.role)

    def get(self, url, headers=None, params=None, timeout=None):
        code, asked = params["eventCode"], params["dateCode"]
        self.under_way += 1
        self.most = max(self.most, self.under_way)
        try:
            self._count((code, asked))
            if self.refuse:
                return FakeResponse(403)
            if self.silent:
                raise requests.ConnectionError("synthetic")
            self.first_asked.setdefault(code, self.sent[-1])
            if self.rng.random() < self.fail:
                return FakeResponse(200, None, text="{cut")
            dates = self.on_sale[code]
            day = asked if asked in dates else min(dates, default="")
            shows = [{"venue_code": t.venue_code if n < 3 else f"V{n:02d}", "venue_name": t.venue_name if n < 3 else f"T{n}",
                      "area": "H", "time": "11:30 PM", "time_code": "2330", "date": day, "fmt": "2D", "status": "0",
                      "session_id": f"{code}{day}{n}"} for n, t in enumerate(SCREENS * 4) if day]
            # The list of dates is the version's own, the same whichever date is asked.
            dates = sorted({*dates, *(d for c, d in self.released if c == code)})
            if screen := self.released.get((code, asked)):
                shows = [x for x in shows if x["date"] == asked] + [
                    {"venue_code": screen.venue_code, "venue_name": screen.venue_name, "area": screen.area, "date": asked,
                     "time": "09:30 PM", "time_code": "2130", "fmt": screen.fmt, "status": "3", "session_id": "new"}]
            answer = build_payload(shows, bookable_dates=tuple(sorted(dates)), closed_dates=())
            for widget in answer["data"]["topStickyWidgets"]:                   # the day it answers for is marked
                for item in widget.get("data") or ():
                    if item.get("id") == (asked if asked in dates else day):
                        item["styleId"] = "date-selected"
            return FakeResponse(200, answer)
        finally:
            self.under_way -= 1

    def list_movies(self, _slug):
        gate = request_gate.request_gate()
        gate.before_request("bookmyshow")                 # a request like any other
        self._count("city")
        gate.finished("bookmyshow")
        return list(self.movies)

    @property
    def tick(self):
        return self.real.tick

    @tick.setter
    def tick(self, tick):
        self.real.tick = tick

    def __getattr__(self, name):
        return getattr(self.__dict__["real"], name)


class Store:
    """Counts reads and writes of the worker's documents; can be down."""

    def __init__(self, monkeypatch):
        self.reads = self.writes = 0
        self.down = False
        cls = type(worker_store())
        strict, update = cls.load_worker_doc_strict, cls.update_worker_doc

        def load(this, name):
            self.look()
            return strict(this, name)

        def change(this, name, fn):
            self.look()
            wrote = []
            out = update(this, name, lambda raw: (wrote.append(fn(raw)), wrote[-1])[1])
            self.writes += wrote[-1] is not None
            return out
        monkeypatch.setattr(cls, "load_worker_doc_strict", load)
        monkeypatch.setattr(cls, "update_worker_doc", change)

    def look(self):
        if self.down:
            raise OSError("synthetic: the store is down")
        self.reads += 1


class Beside:
    """The sync as it runs in production: its own process, with its own gate,
    beside the worker. Here it is a thread that runs only while the worker
    does not, and whose sleeping is virtual time. One of the two runs at any
    moment, always in the same order."""

    def __init__(self, work, clock):
        self.gate = ratelimit.SharedGate(sleeper=self.sleep, clock=lambda: clock() + timedelta(seconds=self.debt))
        self.mine, self.theirs = threading.Semaphore(0), threading.Semaphore(0)
        self.debt, self.done, self.error, self.stop = 0.0, False, None, False
        self.thread = threading.Thread(target=self._run, args=(work,), daemon=True)
        self.thread.start()

    def _run(self, work):
        self.mine.acquire()
        try:
            if not self.stop:
                work()
        except BaseException as exc:  # noqa: BLE001 - told to the test below
            self.error = exc
        self.done = True
        self.theirs.release()

    def sleep(self, seconds):
        self.debt += seconds
        while self.debt >= 60:
            self.debt -= 60
            self.theirs.release()
            self.mine.acquire()

    def turn(self):
        """Let it run until it sleeps into the next minute, or ends."""
        worker = ratelimit.install()
        ratelimit._shared = self.gate
        request_gate.set_request_gate(self.gate)
        self.mine.release()
        self.theirs.acquire()
        ratelimit._shared = worker
        request_gate.set_request_gate(worker)
        if self.error is not None:
            raise self.error


def _dates(movie_index, now):
    ahead = 1 + movie_index % 3 - (now.hour < movie_index * 7 % 24)
    return [(now + timedelta(days=k)).strftime("%Y%m%d") for k in range(ahead + 1)]


def simulate(make_monitor, monkeypatch, tmp_path, *, days=2.0, watches=(), films_=28, fail=0.0, down=None, refused=None,
             network=None, grows=(), open_dates=(), tickets=True, shared=False):
    if reservations is not None and not shared:
        # What a set of watches gets once all of it is let in: that is measured here.
        monkeypatch.setattr(reservations, "decide", lambda running, *_a, **_k: reservations.Given())
    base, start = films(make_monitor, 1)[0], suite.SUITE_NOW
    movies = [replace(base, event_code=f"ET0070{i:04d}", title=f"F{i}", variants=tuple(
        (f"ET8{i:03d}{k:04d}", LABELS[k]) for k in range(SIBLINGS[i % 10]))) for i in range(films_)]
    city, store = City(movies, fail), Store(monkeypatch)
    for module in (checker, discovery, catalogue):
        monkeypatch.setattr(module, "get_provider", lambda _p: city)
    answers = tmp_path / "answers"
    monkeypatch.setenv("TICKETRADAR_ANSWERS", str(answers))
    monkeypatch.setattr(allowance, "SYNC_WAIT_S", 720.0)         # the real waits, in virtual time
    if hasattr(allowance, "TURN_S"):
        monkeypatch.setattr(allowance, "TURN_S", 1200.0)

    def nap(seconds):
        if beside is not None:
            beside.sleep(seconds)
    room_for_sync = allowance.room_for_sync
    monkeypatch.setattr(allowance, "room_for_sync", lambda now, **k: room_for_sync(now, sleeper=nap, **k))
    monkeypatch.setattr(catalogue, "_sleep", nap, raising=False)

    unread, learned = [0, 0], checker._learned

    def count_unread(group, *a, **k):
        out = learned(group, *a, **k)
        for m in group.monitors:
            unread[0] += 1
            unread[1] += bool(out[0].snapshot is None or out[0].snapshot.failures_for(m.date_codes))
        return out
    monkeypatch.setattr(checker, "_learned", count_unread)

    def at(hours):
        monkeypatch.setattr(suite, "SUITE_NOW", start + timedelta(hours=hours))
        return now_ist()

    def estimated(these, now):
        """As the pages ask for it: what the catalogue and earlier checks know."""
        parts, states = sum(len(city.on_sale[c]) for m in movies for c in (m.event_code, *m.variant_codes)), load_state()
        missed = [getattr(states[m.id], "unanswered", 0.0) for m in these if m.id in states]
        shut = {c: list(d) for c, d in city.on_sale.items()}
        return capacity.estimate(
            [replace(m, status=type(m.status)("ACTIVE"), monitor_until=now + timedelta(days=9)) for m in these], now,
            catalogue_parts=parts, **({"fails": statistics.mean(missed)} if missed and hasattr(capacity, "play") else {}),
            **({"shut": lambda code, day: day not in shut.get(code, ())} if hasattr(capacity, "Shut") else {}))

    last_days = [(start + timedelta(days=days + k)).strftime("%Y%m%d") for k in range(1, 5)]
    monitors, lives = {}, {}
    for n, (film, screen, every, first, n_dates, *life) in enumerate(watches):
        m = replace(make_monitor(interval=every, until=start + timedelta(days=days + 6), targets=[SCREENS[screen]]),
                    id=f"m{n}", owner_uid=f"u{n % 2}", movie=movies[film], date_codes=last_days[first:first + n_dates])
        monitors[m.id], lives[m.id] = m, (life[0] if life else 0, life[1] if life and life[1] else 1e9)

    ratelimit.reset_memory()
    if metrics is not None:
        metrics.reset()
    ratelimit.install().virtual_sleep = True
    monkeypatch.setattr(checker, "_decision_time", city.clock)
    monkeypatch.setenv(allowance.LEDGER_ENV, str(tmp_path / "ledger.json"))
    allowance.expect(lambda _seen: [], at(0))
    checks, full = defaultdict(list), defaultdict(list)
    tries = failed = wrong = confirmed = 0
    sale_at = 0
    draw, sale, sales, gone_at = random.Random(int(os.environ.get("SEED", "11"))), None, [], {}
    at_saving = None
    late = 0                                        # checks that say "on sale" after a whole check of it said not
    grows, appeared = list(grows), {}
    waited = defaultdict(float)
    rows, synced, cpu, beside, tried = [], 0, 0.0, None, False
    running: set[str] = set()
    for minute in range(int(days * 24 * 60)):
        t = minute / 60
        now = at(t)
        store.down = bool(down and down[0] <= t < down[1])
        city.refuse = refused is not None and t >= refused
        city.silent = bool(network and network[0] <= t < network[1])
        for i, _, more in [g for g in grows if t >= g[1]]:           # BookMyShow opens more versions of a film
            grows = [g for g in grows if t < g[1]]
            have = len(movies[i].variants)
            movies[i] = replace(movies[i], variants=(*movies[i].variants, *(
                (f"ET8{i:03d}{k:04d}", f"{LABELS[k % len(LABELS)]}") for k in range(have, have + more))))
            fresh_codes = movies[i].variant_codes[have:]
            city.on_sale.update(dict.fromkeys(fresh_codes, _dates(i, now)))
            appeared.update(dict.fromkeys(fresh_codes, now))
        if sale and (t >= sale["from"] + 100 / 60 or sale["watch"] not in running):
            city.released.clear()
            gone_at[sale["watch"]] = now
            if t >= sale["from"] + 100 / 60:
                sales.append(sale.get("noticed", 100))
            sale = None
        if minute % 120 == 0:
            sale_at = minute + draw.randrange(2, 19)
        if tickets and running and minute == sale_at and t < days * 24 - 2 and not city.silent and not store.down:
            mid = draw.choice(sorted(running))
            of = monitors[mid]
            film_now = next(m for m in movies if m.event_code == of.movie.event_code)
            code = draw.choice([film_now.event_code, *film_now.variant_codes])
            day = draw.choice(of.date_codes)
            city.released[(code, day)] = of.targets[0]
            sale = {"watch": mid, "from": t}
        if minute % 60 == 0:
            for i, movie in enumerate(movies):
                city.on_sale.update(dict.fromkeys((movie.event_code, *movie.variant_codes), sorted({
                    *_dates(i, now), *(last_days if i in open_dates else ())})))
        for mid, (begin, end) in lives.items():
            if begin <= t < end and mid not in running:
                upsert_monitor(monitors[mid], mirror=False)
                running.add(mid)
            elif t >= end and mid in running:
                monitors[mid].stop(now) if hasattr(monitors[mid], "stop") else None
                upsert_monitor(monitors[mid], mirror=False)
                running.discard(mid)
        if minute == round(60 * max((begin for begin, _ in lives.values()), default=0)) and hasattr(capacity, "estimate"):
            # What the app would say when the last watch is saved, with what is on sale by then.
            at_saving = estimated([monitors[i] for i in sorted(running)], now)
        began = time.process_time()
        if running:
            due = {mid for mid in running if (last := checks[mid][-1] if checks[mid] else None) is None
                   or now - last >= timedelta(minutes=monitors[mid].interval_minutes)}
            report = checker.run_once(at=now, mirror=False, notifier=lambda *_a, **_k: True)
            made = set(report.checked) | set(report.failed)
            for mid in due - made:
                waited[mid] += 1
            for mid in made & running:
                checks[mid].append(now)
                tries += 1
                failed += mid in report.failed
                if mid in report.checked:
                    full[mid].append(now)
                ts = report.state[mid].targets.get(monitors[mid].targets[0].key)
                said = ts.availability if ts is not None else Availability.UNKNOWN
                if sale and sale["watch"] == mid:
                    if said is Availability.AVAILABLE:
                        sale.setdefault("noticed", round((t - sale["from"]) * 60))
                    elif "noticed" not in sale and mid in report.checked and said.is_answer:
                        wrong += 1                      # "not available", said as an answer, and it was
                        if evidence is None or evidence.answer(monitors[mid], report.state[mid],
                                                               monitors[mid].targets[0].key, now).kind is evidence.Answer.EMPTY:
                            confirmed += 1              # ...and called confirmed
                elif said is Availability.AVAILABLE and mid in report.checked and evidence is not None and (
                        evidence.answer(monitors[mid], report.state[mid], monitors[mid].targets[0].key, now).on_sale_now):
                    late += 1
        # A runner lives for 50 minutes. The scheduled sync starts once on
        # each, if its slot is still due and it can end before the runner does.
        if minute % 50 == 0:
            tried = False
        if beside is None and not tried and not store.down and minute % 50 <= 25 and catalogue_due.is_due(
                config_store.DATA_DIR / "catalogue.json", "worker", now)[0]:
            tried = True
            beside = Beside(lambda: catalogue.sync_region("hyderabad", budgeted=True, on_progress=lambda _m: None),
                            city.clock)
        if beside is not None:
            before = len(city.sent)
            beside.turn()
            synced += len(city.sent) - before
            if beside.done:
                beside = None
        if minute % 50 == 49 and hasattr(catalogue, "absorb"):       # the segment's end
            catalogue.absorb("hyderabad", say=lambda _m: None)
        cpu += time.process_time() - began
        counted = len(city.sent)
        if minute % 60 == 59 and t > days * 12:
            rows.append(_freshness(movies, city, now))
    while beside is not None and not beside.done:                  # let it end: nothing is left behind
        city.refuse = True
        beside.turn()
    city.sent = city.sent[:counted]
    assert city.sent == sorted(city.sent)
    for window, limit in allowance.LIMITS:
        assert all(b - a >= window for a, b in zip(city.sent, city.sent[limit:])), f"over {limit} in {window}"
    # Two watches of one listing are one check; a gap ends where the watch does.
    gaps = {i: [(b - a).total_seconds() / 60 for a, b in zip(v, v[1:])] for i, v in checks.items() if len(v) > 1}

    def burst(window):
        return max((sum(s <= u < s + window for u in city.sent) for s in city.sent), default=0)

    told = {}
    if metrics is not None:
        guess = at_saving
        told = {"counted": metrics.total(), "estimate": {
            "per_hour": getattr(guess, "sent_per_hour", None) or guess.wanted_per_hour, "sustainable": guess.sustainable,
            "fresh": guess.fresh_percent(days * 18) if callable(guess.fresh_percent) else guess.fresh_percent,
            "fresh_later": guess.fresh_percent(days * 18, later=True) if callable(guess.fresh_percent) else None,
            "minutes": [w.minutes for w in guess.watches.values()], "longest": [w.longest for w in guess.watches.values()],
            **{name: round(statistics.mean([getattr(w, field, 0) / w.asked for w in guess.watches.values()] or [0])
                           / statistics.mean([1 / w.asked for w in guess.watches.values()] or [1]))
               for name, field in (("partial", "partial_percent"), ("partial_later", "partial_later"))},
            "whole": [getattr(w, "whole_every", None) for w in guess.watches.values()],
            "noticed": getattr(guess, "noticed", None), "new_version": getattr(guess, "new_version", None)}}
    return {
        **told, "requests": len(city.sent), "watch": len(city.sent) - synced, "sync": synced,
        "in_10": burst(timedelta(minutes=10)), "in_30": burst(timedelta(minutes=30)), "at_once": city.most,
        "checks": tries, "without_full_answer": failed,
        # Stricter: a check that left anything unread, whatever it found.
        "not_all_read": unread[1],
        "asked_every": [monitors[i].interval_minutes for i in sorted(gaps)],
        "average_gap": [round(statistics.mean(gaps[i]), 1) for i in sorted(gaps)],
        "partial_of_each": [round(100 * (1 - len(full[i]) / len(checks[i]))) for i in sorted(gaps)],
        "longest_gap": [round(max(gaps[i])) for i in sorted(gaps)],
        "longest_without_full_answer": [round(max(((b - a).total_seconds() / 60 for a, b in zip(full[i], full[i][1:])),
                                                  default=-1)) for i in sorted(gaps)],
        "minutes_waiting": [round(waited[i]) for i in sorted(gaps)],
        "fresh_percent": round(statistics.mean(r["fresh"] for r in rows)),
        "films_without_today": round(statistics.mean(r["old"] for r in rows), 1),
        "films_never_read": round(statistics.mean(r["never"] for r in rows), 1),
        "repeated": city.repeated, "wrong_not_available": wrong, "wrong_and_confirmed": confirmed, "on_sale_when_gone": late,
        # Minutes until tickets were noticed (100: not before they were gone), and until a new version was first read.
        "noticed_mean": round(statistics.mean(sales), 1) if sales else None, "noticed_most": max(sales, default=None),
        "sales": len(sales), "missed": sum(n >= 100 for n in sales),
        "new_versions_read_after": [round((city.first_asked[c] - since).total_seconds() / 60) if c in city.first_asked
                                    else None for c, since in appeared.items()],
        "reads": store.reads, "writes": store.writes, "cpu_s": round(cpu, 1),
    }


def _freshness(movies, city, now):
    from explorer import snapshot

    stored = snapshot.load()["movies"]
    total = fresh = old = never = 0
    for movie in movies:
        parts = (stored.get(movie.id) or {}).get("parts") or {}
        codes = (movie.event_code, *movie.variant_codes)

        def young(code, day):
            read = (parts.get(f"{code}|{day}") or {}).get("read_at")
            return bool(read) and now - datetime.fromisoformat(read) <= FRESH
        days = [(c, d) for c in codes for d in city.on_sale[c][:3]]               # what the catalogue covers
        total += len(days)
        fresh += sum(young(*p) for p in days)
        old += not all(young(c, now.strftime("%Y%m%d")) for c in codes)
        never += not any(young(*p) for p in days)
    return {"fresh": 100 * fresh / total, "old": old, "never": never}


@pytest.mark.skipif(not os.environ.get("BENCHMARK"), reason="the full table: set BENCHMARK=1")
@pytest.mark.parametrize("name", SCENARIOS)
def test_table(make_monitor, monkeypatch, tmp_path, capsys, name):
    options = dict(SCENARIOS[name])
    result = simulate(make_monitor, monkeypatch, tmp_path, days=float(os.environ.get("DAYS", "2")),
                      films_=options.pop("films", 28), **options)
    with capsys.disabled():
        print(f"\nBENCH {name}: {json.dumps(result)}")


def _held(result):
    assert result["in_10"] <= 18 and result["in_30"] <= 36 and result["at_once"] == 1, result
    assert all(gap <= 1.04 * asked for gap, asked in zip(result["average_gap"], result["asked_every"])), result
    assert max(result["longest_gap"]) <= 10, result


def test_a_large_film_keeps_its_interval_and_the_catalogue_its_share(make_monitor, monkeypatch, tmp_path):
    """On the version before: a quarter of this."""
    result = simulate(make_monitor, monkeypatch, tmp_path, days=.4, tickets=False, watches=SCENARIOS["2 one large film"]["watches"])
    _held(result)
    assert result["without_full_answer"] == 0 and result["repeated"] == 0, result
    assert result["fresh_percent"] >= 60 and result["sync"] >= 60, result


def test_a_watch_added_and_one_removed_change_nothing_for_the_other(make_monitor, monkeypatch, tmp_path):
    result = simulate(make_monitor, monkeypatch, tmp_path, days=.25, tickets=False,
                      watches=[(0, 2, 5, 0, 1), (9, 0, 5, 0, 1, 2, 4), (3, 0, 5, 0, 1, 3, None)])
    _held(result)
    assert result["without_full_answer"] == 0, result
    assert result["checks"] == 72 + 24 + 36, result                # each from when it began to when it ended


def test_overloaded_every_watch_still_has_its_turn(make_monitor, monkeypatch, tmp_path):
    result = simulate(make_monitor, monkeypatch, tmp_path, days=.25, tickets=False, watches=SCENARIOS["4 five films"]["watches"])
    _held(result)
    assert result["checks"] >= 5 * 71 and result["films_never_read"] < 28, result
