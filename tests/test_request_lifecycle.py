"""Every BookMyShow request has a durable beginning and end.

Its entry in the shared count is open from before it is sent until what became
of it is recorded. A runner that dies in between leaves it open, and the next
one stops instead of guessing. Everything here is offline."""

from __future__ import annotations

import multiprocessing
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from config import store as config_store
from monitor import allowance, ratelimit
from monitor.models import MovieRef
from monitor.state import worker_store
from platforms import access
from platforms import request_gate as rg
from platforms.base import PlatformBlocked, PlatformError, PlatformRateLimited
from platforms.bookmyshow import BookMyShowProvider
from tests import rate_limit_procs
from tests.conftest import FakeResponse, build_payload
from tests.test_worker_reads import firestore_worker  # noqa: F401 - a fixture

FILM = MovieRef("bookmyshow", "ET00700001", "Synthetic", "HYD", "hyderabad")


class Killed(BaseException):
    """The runner is gone: nothing after this line runs."""


class Site:
    """BookMyShow: one answer after the other, the last one again and again."""

    def __init__(self, *answers):
        self.answers, self.asked = list(answers), 0

    def get(self, *_a, **_k):
        self.asked += 1
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, tuple):
            answer, headers = FakeResponse(answer[0]), answer[1]
            answer.headers = headers
            return answer
        return FakeResponse(200, build_payload([])) if answer == 200 else FakeResponse(answer)


class World:
    def __init__(self, at, monkeypatch):
        self.at, self.monkeypatch = at, monkeypatch
        store = type(worker_store())
        real, self.down = store.update_worker_doc, set()

        def update(this, name, change):
            if name in self.down:
                raise OSError("synthetic: the store takes no writes")
            return real(this, name, change)
        monkeypatch.setattr(store, "update_worker_doc", update)

    def runner(self, name="next"):
        """A new runner: nothing in memory, nothing on its disk."""
        ratelimit.reset_memory()
        path = ratelimit._spool_path()
        if path.exists():
            path.unlink()
        gate = ratelimit.SharedGate(clock=lambda: self.at, owner=name, virtual_sleep=True)
        rg.set_request_gate(gate)
        return gate

    def read(self, site):
        return BookMyShowProvider(session=site, sleeper=lambda _s: None).fetch(FILM)

    def doc(self, name=ratelimit.COOLDOWN_DOC):
        return worker_store().load_worker_doc(name) or {}

    def open(self):
        return [r for r in self.doc(allowance.REQUESTS_DOC).get("sent", []) if r.get("open")]

    def stopped(self):
        """No runner sends anything, however long one waits."""
        site = Site(200)
        for days in (0, 1, 400):
            self.at += timedelta(days=days, minutes=5)
            gate = self.runner(f"after {days} days")
            with pytest.raises(PlatformRateLimited) as held:
                self.read(site)
            assert held.value.refused and rg.NO_END in held.value.reason
            assert gate.begin() is not None
        return site.asked == 0 and bool(self.doc()["refused_at"])


@pytest.fixture
def world(at, monkeypatch, tmp_path):
    monkeypatch.setenv(allowance.LEDGER_ENV, str(tmp_path / "ledger.json"))       # the real count
    w = World(at, monkeypatch)
    w.runner("first").begin()
    return w


# ── the runner is lost ─────────────────────────────────────────────────────
def test_a_runner_lost_during_a_request_stops_everybody_until_the_owner_says_so(world, monkeypatch, capsys):
    site = Site(Killed())
    with pytest.raises(Killed):
        world.read(site)
    assert site.asked == 1 and len(world.open()) == 1
    assert world.stopped()
    assert "worker ended during a request" in world.doc()["reason"]
    assert "no recorded answer" in capsys.readouterr().out
    assert world.open() == []                                # on record as a refusal now, once
    # The owner looks and allows it: one probing request, then as usual.
    monkeypatch.setattr(access, "RESUME_REFUSALS_UNTIL", world.at.isoformat())
    monkeypatch.setattr(access, "resumed", lambda refused_at, now=None: refused_at <= world.at)
    world.at += timedelta(minutes=5)
    world.runner("resumed")
    site = Site(200)
    world.read(site)
    assert site.asked == 1 and world.open() == []


@pytest.mark.parametrize("status", [401, 403, (429, {"Retry-After": "600"})])
def test_a_stop_the_store_would_not_take_is_not_lost_with_the_runner(world, status):
    world.down = {ratelimit.COOLDOWN_DOC}
    site = Site(status)
    with pytest.raises((PlatformBlocked, PlatformRateLimited)):
        world.read(site)
    with pytest.raises(PlatformRateLimited):                  # nor does this runner go on
        world.read(site)
    world.down = set()                                        # up again; the runner and its disk are gone
    assert site.asked == 1 and world.stopped()


def test_a_store_that_goes_down_during_the_request_and_comes_back(world):
    """The same runner writes the refusal as soon as it can, and closes the entry after it."""
    site = Site(403)
    world.down = {ratelimit.COOLDOWN_DOC, allowance.REQUESTS_DOC}
    with pytest.raises(PlatformRateLimited):                  # down before the request: nothing is sent
        world.read(site)
    world.down = set()
    real = site.get

    def get(*a, **k):
        world.down = {ratelimit.COOLDOWN_DOC, allowance.REQUESTS_DOC}
        return real(*a, **k)
    site.get = get
    with pytest.raises(PlatformBlocked):
        world.read(site)
    world.down = {allowance.REQUESTS_DOC}
    assert rg.request_gate().begin() is not None
    assert world.doc()["refused_at"] and len(world.open()) == 1
    world.down = set()
    assert rg.request_gate().begin() is not None and world.open() == []
    assert site.asked == 1 and "HTTP 403" in world.doc()["reason"]


def test_a_good_answer_whose_end_was_not_recorded_holds_until_it_is(world):
    site = Site(200)
    real = site.get

    def get(*a, **k):
        world.down = {allowance.REQUESTS_DOC}
        return real(*a, **k)
    site.get = get
    world.read(site)
    with pytest.raises(PlatformRateLimited):
        world.read(site)
    assert site.asked == 1
    site.get, world.down = real, set()
    world.read(site)                                          # recorded first, then sent
    assert site.asked == 2 and world.open() == [] and not world.doc().get("refused_at")


@pytest.mark.parametrize("error", ["timeout", "reset"])
def test_no_answer_at_all_is_a_known_end(world, error):
    import requests

    site = Site(requests.Timeout() if error == "timeout" else requests.ConnectionError())
    with pytest.raises(PlatformError):
        world.read(site)
    assert site.asked == 3 == len(world.doc(allowance.REQUESTS_DOC)["sent"])     # each attempt counted
    assert world.open() == [] and not world.doc().get("refused_at")


def test_an_entry_whose_write_was_not_confirmed_is_no_lost_request(world, monkeypatch):
    """The store wrote it, but its answer was lost: nothing is sent, and the
    entry is closed by the one who knows."""
    real = allowance.take

    def take(*a, **k):
        real(*a, **k)
        raise OSError("synthetic: no answer to the commit")
    monkeypatch.setattr(allowance, "take", take)
    site = Site(200)
    with pytest.raises(PlatformRateLimited):
        world.read(site)
    assert site.asked == 0 and len(world.open()) == 1
    monkeypatch.setattr(allowance, "take", real)
    world.read(site)
    assert site.asked == 1 and world.open() == [] and len(world.doc(allowance.REQUESTS_DOC)["sent"]) == 2


def test_a_real_process_killed_during_its_request(world):
    child = multiprocessing.get_context("spawn").Process(
        target=rate_limit_procs.lost_during_a_request, args=("json", str(config_store.DATA_DIR), world.at.isoformat()))
    child.start()
    child.join(timeout=60)
    assert child.exitcode == 9 and len(world.open()) == 1
    assert world.stopped()


# ── several workers ────────────────────────────────────────────────────────
def test_only_one_request_is_under_way_for_all_workers_and_none_passes_a_refusal(world):
    """Five workers with threads of their own. The third request is refused
    while the others wait for their turn: none of them sends after it."""
    under_way, most, asked, lock = 0, 0, [], threading.Lock()

    class Busy:
        def get(self, *_a, **_k):
            nonlocal under_way, most
            with lock:
                under_way += 1
                most = max(most, under_way)
                asked.append(time.monotonic())
                n = len(asked)
            time.sleep(0.03)
            with lock:
                under_way -= 1
            return FakeResponse(403) if n == 3 else FakeResponse(200, build_payload([]))

    def worker(name):
        gate = ratelimit.SharedGate(clock=lambda: world.at, owner=name, sleeper=lambda _s: time.sleep(0.01))
        for _ in range(4):
            try:
                gate.before_request(rg.PLATFORM)
            except PlatformRateLimited:
                return
            answer = Busy().get()
            if answer.status_code == 403:
                gate.rate_limited(rg.PLATFORM, at=world.at, retry_after=None, where="HTTP 403, refused by BookMyShow")
            else:
                gate.finished(rg.PLATFORM)

    threads = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert most == 1 and len(asked) == 3
    assert world.stopped()


def test_a_request_under_way_elsewhere_is_waited_for_then_held_never_passed(world):
    a = world.runner("a")
    a.before_request(rg.PLATFORM)
    b = ratelimit.SharedGate(clock=lambda: world.at, owner="b", virtual_sleep=True)
    with pytest.raises(PlatformRateLimited) as held:
        b.before_request(rg.PLATFORM)
    assert "still under way" in held.value.reason and b.sent == 0
    a.finished(rg.PLATFORM)
    b.before_request(rg.PLATFORM)
    assert b.sent == 1


@pytest.mark.parametrize("window, limit", allowance.LIMITS)
def test_one_place_left_in_a_window_and_eight_workers_want_it(world, window, limit):
    at = world.at
    spread = [at - window + timedelta(seconds=30 + i * ((window.total_seconds() - 60) / limit)) for i in range(limit - 1)]
    rows = [{"at": t.isoformat(), "for": t.isoformat(), "by": "sync"} for t in spread]
    if limit != allowance.CAP:                                # the ten-minute window itself is not full
        assert sum(t > at - timedelta(minutes=10) for t in spread) < allowance.CAP - 1
    worker_store().save_worker_doc(allowance.REQUESTS_DOC, {"sent": rows})
    results, start = [], threading.Barrier(8)

    def one(i):
        gate = ratelimit.SharedGate(clock=lambda: at, owner=str(i), sleeper=lambda _s: time.sleep(0.005))
        gate._wait = lambda _s: time.sleep(0.005)
        start.wait()
        try:
            gate.before_request(rg.PLATFORM)
            gate.finished(rg.PLATFORM)
            results.append("sent")
        except PlatformRateLimited as exc:
            results.append(exc.reason)
    threads = [threading.Thread(target=one, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert results.count("sent") == 1 and len(results) == 8
    assert all("request limit" in r for r in results if r != "sent"), results
    assert len(world.doc(allowance.REQUESTS_DOC)["sent"]) == limit


@pytest.mark.parametrize("first, second", [(403, (429, {"Retry-After": "60"})), ((429, {"Retry-After": "60"}), 403)])
def test_workers_with_different_answers_end_in_the_refusal(world, first, second):
    """Whichever is written last."""
    for name, status in (("a", first), ("b", second)):
        gate = ratelimit.SharedGate(clock=lambda: world.at, owner=name)
        where = "HTTP 403, refused by BookMyShow" if status == 403 else "a read"
        gate.rate_limited(rg.PLATFORM, at=world.at, retry_after=None if status == 403 else 60, where=where)
    assert world.stopped() and "HTTP 403" in world.doc()["reason"]


# ── the shared record itself ───────────────────────────────────────────────
def test_a_missing_record_of_refusals_is_a_stop_not_a_fresh_start(world):
    site = Site(200)
    world.read(site)
    (config_store.DATA_DIR / "worker_runtime" / f"{ratelimit.COOLDOWN_DOC}.json").unlink(missing_ok=True)
    for path in config_store.DATA_DIR.rglob(f"*{ratelimit.COOLDOWN_DOC}*"):
        path.unlink()
    assert world.doc() == {}
    assert world.stopped() and "is missing" in world.doc()["reason"] and site.asked == 1


@pytest.mark.parametrize("name, doc", [
    (ratelimit.COOLDOWN_DOC, {"open": "yes"}), (ratelimit.COOLDOWN_DOC, {"refused_at": "soon", "open": True}),
    (allowance.REQUESTS_DOC, {"sent": "x"}), (allowance.REQUESTS_DOC, {"sent": [{"at": "2026-09-25T10:00:00+05:30"}]}),
    (allowance.REQUESTS_DOC, {"sent": [{"at": "2026-09-25T10:00:00+05:30", "for": "2026-09-25T10:00:00+05:30",
                                        "by": "sync", "open": True}]})])
def test_a_damaged_shared_document_sends_nothing(world, name, doc):
    worker_store().save_worker_doc(name, doc)
    site = Site(200)
    world.runner()
    with pytest.raises(PlatformRateLimited):
        world.read(site)
    assert site.asked == 0


def test_without_credentials_in_actions_nothing_is_sent(world, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    site = Site(200)
    with pytest.raises(PlatformRateLimited) as held:
        world.read(site)
    assert site.asked == 0 and "no shared store" in held.value.reason


def test_a_record_from_before_requests_had_an_end_is_read_as_closed(world):
    t = (world.at - timedelta(minutes=1)).isoformat()
    worker_store().save_worker_doc(allowance.REQUESTS_DOC, {"sent": [{"at": t, "for": t, "by": "monitor"}]})
    site = Site(200)
    world.read(site)
    assert site.asked == 1


def test_a_request_early_by_less_than_the_clock_moves_is_sent(world, tmp_path):
    """The clock goes on while the count is read. Room that opened in those
    microseconds is room, not a reason to hold the check for minutes."""
    for early in range(100, 6000, 200):
        first = world.at - timedelta(minutes=10) - allowance.MARGIN + timedelta(microseconds=early)
        rows = [{"at": t.isoformat(), "for": t.isoformat(), "by": "monitor"}
                for t in (first + timedelta(seconds=i) for i in range(allowance.CAP))]
        worker_store().save_worker_doc(allowance.REQUESTS_DOC, {"sent": rows})
        (tmp_path / "ledger.json").unlink(missing_ok=True)                # another check each time
        ticks = iter(range(10**6))
        gate = ratelimit.SharedGate(clock=lambda t=ticks: world.at + timedelta(microseconds=300 * next(t)),
                                    virtual_sleep=True)
        gate.before_request(rg.PLATFORM)
        gate.finished(rg.PLATFORM)
        assert gate.sent == 1


@pytest.mark.parametrize("raised", [allowance.UnderWay("x", datetime.now(timezone.utc)), ValueError("damaged"), KeyboardInterrupt()],
                         ids=["another request under way", "damaged document", "stopped"])
def test_a_transaction_that_is_given_up_leaves_no_lock(firestore_worker, raised):  # noqa: F811
    """Firestore keeps the document locked until it is committed or rolled
    back. A worker waiting for its turn would have kept the one whose turn it
    is from recording the end of its request."""
    seen = []
    client = worker_store().client
    real_begin, real_rollback = client.begin_transaction, client.rollback
    client.begin_transaction = lambda: (seen.append(real_begin()), seen[-1])[1]
    client.rollback = lambda tx: (seen.remove(tx), real_rollback(tx))

    def change(_raw):
        raise raised
    with pytest.raises(type(raised)):
        worker_store().update_worker_doc(allowance.REQUESTS_DOC, change)
    assert seen == []
