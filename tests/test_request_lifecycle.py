"""What a refusal, a pause and a damaged or missing record do to every later
request, whichever worker makes it. Everything here is offline."""

from __future__ import annotations

import threading
import time
from datetime import timedelta

import pytest

from monitor import ratelimit
from monitor.models import MovieRef
from monitor.state import worker_store
from platforms import request_gate as rg
from platforms.base import PlatformBlocked, PlatformError, PlatformRateLimited
from platforms.bookmyshow import BookMyShowProvider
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
    w = World(at, monkeypatch)
    w.runner("first").begin()
    return w


# ── the runner is lost ─────────────────────────────────────────────────────
@pytest.mark.parametrize("status", [401, 403, (429, {"Retry-After": "600"})])
def test_a_stop_the_store_would_not_take_still_stops_this_runner(world, status):
    world.down = {ratelimit.COOLDOWN_DOC}
    site = Site(status)
    with pytest.raises((PlatformBlocked, PlatformRateLimited)):
        world.read(site)
    with pytest.raises(PlatformRateLimited):                  # nor does this runner go on
        world.read(site)
    world.down = set()                                        # up again: it is written down for the others
    assert site.asked == 1 and rg.request_gate().begin() is not None and world.doc()


@pytest.mark.parametrize("error", ["timeout", "reset"])
def test_no_answer_at_all_is_a_known_end(world, error):
    import requests

    site = Site(requests.Timeout() if error == "timeout" else requests.ConnectionError())
    with pytest.raises(PlatformError):
        world.read(site)
    assert site.asked == 3 and not world.doc().get("refused_at")


# ── several workers ────────────────────────────────────────────────────────
def test_no_worker_begins_a_request_after_another_ones_refusal(world):
    """Five workers with threads of their own. The third request is refused:
    only what was already on its way then can still be sent."""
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
    assert most <= 5 and len(asked) <= 3 + 4 * 2, asked
    assert world.stopped()


@pytest.mark.parametrize("first, second", [(403, (429, {"Retry-After": "60"})), ((429, {"Retry-After": "60"}), 403)])
def test_workers_with_different_answers_end_in_the_refusal(world, first, second):
    """Whichever is written last."""
    for name, status in (("a", first), ("b", second)):
        gate = ratelimit.SharedGate(clock=lambda: world.at, owner=name)
        where = "HTTP 403, refused by BookMyShow" if status == 403 else "a read"
        gate.rate_limited(rg.PLATFORM, at=world.at, retry_after=None if status == 403 else 60, where=where)
    assert world.stopped() and "HTTP 403" in world.doc()["reason"]


# ── the shared record itself ───────────────────────────────────────────────
@pytest.mark.parametrize("name, doc", [
    (ratelimit.COOLDOWN_DOC, {"open": "yes"}), (ratelimit.COOLDOWN_DOC, {"refused_at": "soon", "open": True})])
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


@pytest.mark.parametrize("raised", [ValueError("damaged"), KeyboardInterrupt()], ids=["damaged document", "stopped"])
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
        worker_store().update_worker_doc(ratelimit.COOLDOWN_DOC, change)
    assert seen == []
