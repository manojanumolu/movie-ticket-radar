"""Separate OS processes sharing one BookMyShow rate-limit gate (test helper).

``tests/test_bookmyshow_rate_limit_gate.py`` and
``tests/test_rate_limit_emulator.py`` start these with
``multiprocessing``'s *spawn* method: each child is a fresh interpreter with
its own memory — its own ``SharedGate``, nothing shared with the parent but
the store — exactly as two worker runs, or a worker and the catalogue sync,
are in production. The store is either the local JSON files (a real file
lock and atomic replace between processes) or the Firestore emulator (real
Firestore transactions).

Nothing here reaches BookMyShow: each child's adapter talks to an in-memory
session that answers 200 (or 429 when asked to), and records what was sent.
"""

from __future__ import annotations

import os
import time
from datetime import datetime

EMULATOR_PROJECT = "demo-ticketradar-ratelimit"


def _use_store(kind: str, where: str) -> None:
    """Point this fresh process's worker store at the shared one."""
    for name in ("FIREBASE_SERVICE_ACCOUNT", "FIREBASE_PROJECT_ID", "GOOGLE_APPLICATION_CREDENTIALS"):
        os.environ.pop(name, None)
    from monitor import state as state_mod

    from platforms import access

    access.BOOKMYSHOW_APPROVED = True              # off in the code itself until approved
    state_mod.set_scope_provider(None)
    if kind == "json":
        from pathlib import Path

        from config import store

        store.DATA_DIR = Path(where)
        return
    if kind == "emulator":
        import requests

        from config import firestore as fs

        session = requests.Session()
        session.trust_env = False

        def transport(method, url, _token, body):
            path = url.removeprefix(fs.BASE)
            reply = session.request(method, f"http://{where}/v1{path}", json=body, timeout=10,
                                    headers={"Authorization": "Bearer owner"}, allow_redirects=False)
            return reply.status_code, reply.json()

        worker = state_mod._FirestoreStore(fs.FirestoreClient(EMULATOR_PROJECT, lambda: "owner",
                                                              transport=transport), uid=None)
        state_mod._backend = lambda: worker
        return
    raise ValueError(kind)


class _Session:
    """BookMyShow as an in-memory answer: 200 with an empty listing, or 429."""

    def __init__(self, status: int):
        self.status = status
        self.sent = 0

    def get(self, url, headers=None, params=None, timeout=None):
        from tests.conftest import FakeResponse, build_payload

        self.sent += 1
        if self.status == 429:
            resp = FakeResponse(429)
            resp.headers = {"Retry-After": "600"}
            return resp
        return FakeResponse(200, build_payload([]))


def read_once(kind: str, where: str, owner: str, at_iso: str, status: int, barrier, results) -> None:
    """One process making one BookMyShow showtimes read at ``at_iso``,
    released together with its peers by ``barrier``. Reports what it sent
    and when (its gate's clock, including any paced wait)."""
    _use_store(kind, where)
    from monitor import ratelimit
    from monitor.models import MovieRef
    from platforms import request_gate as rg
    from platforms.base import PlatformRateLimited
    from platforms.bookmyshow import BookMyShowProvider

    at = datetime.fromisoformat(at_iso)
    gate = ratelimit.SharedGate(owner=owner, clock=lambda: at, virtual_sleep=True)
    skip = gate._wait
    # Its clock jumps, but the others are real processes: give them a moment.
    gate._wait = lambda seconds: (time.sleep(min(seconds, 0.1)), skip(seconds))
    rg.set_request_gate(gate)
    session = _Session(status)
    provider = BookMyShowProvider(session=session, sleeper=lambda _s: None)
    movie = MovieRef("bookmyshow", "ET00439706", "Doomsday", "HYD", "hyderabad")
    barrier.wait(timeout=60)
    outcome, detail, sent_at = "sent", "", None
    try:
        snap = provider.fetch(movie, ["20261217"])
        sent_at = gate.now().isoformat() if session.sent else None
        if snap.failures:
            outcome, detail = "failed", snap.failures[0].message
    except PlatformRateLimited as exc:
        outcome = "held" if exc.refused else "limited"
        detail = exc.reason or str(exc)
        sent_at = gate.now().isoformat() if session.sent else None
    except Exception as exc:  # noqa: BLE001 - reported to the parent, which fails the test
        outcome, detail = "error", f"{type(exc).__name__}: {exc}"
    results.put((owner, outcome, session.sent, sent_at, detail))


def limited_without_store_writes(kind: str, where: str, at_iso: str, results) -> None:
    """A short-lived process (the catalogue sync, say) meets HTTP 429 while
    the shared cooldown cannot be written, then exits. Reports what it sent
    and whether it still held its own 429 in memory when it ended."""
    _use_store(kind, where)
    from monitor import ratelimit
    from monitor import state as state_mod
    from monitor.models import MovieRef
    from platforms import request_gate as rg
    from platforms.base import PlatformRateLimited
    from platforms.bookmyshow import BookMyShowProvider

    store = state_mod.worker_store()

    ratelimit.SharedGate(clock=lambda: datetime.fromisoformat(at_iso)).begin()      # it could be written until now
    real = store.update_worker_doc

    def refuse(name, change):
        if name == ratelimit.COOLDOWN_DOC:
            raise OSError("injected: the shared cooldown cannot be written")
        return real(name, change)                  # the request itself was counted

    store.update_worker_doc = refuse
    at = datetime.fromisoformat(at_iso)
    gate = ratelimit.SharedGate(owner="short-lived", clock=lambda: at, virtual_sleep=True)
    rg.set_request_gate(gate)
    session = _Session(429)
    provider = BookMyShowProvider(session=session, sleeper=lambda _s: None)
    try:
        provider.fetch(MovieRef("bookmyshow", "ET00439706", "Doomsday", "HYD", "hyderabad"), ["20261217"])
        outcome = "sent"
    except PlatformRateLimited as exc:
        outcome = "held" if exc.refused else "limited"
    results.put((outcome, session.sent, len(gate._pending)))


def lost_during_a_request(kind: str, where: str, at_iso: str) -> None:
    """A runner that is gone while BookMyShow is still answering: no handler,
    no ``finally``, nothing at exit runs."""
    _use_store(kind, where)
    from monitor import ratelimit
    from monitor.models import MovieRef
    from platforms import request_gate as rg
    from platforms.bookmyshow import BookMyShowProvider

    class Gone:
        def get(self, *_a, **_k):
            os._exit(9)

    at = datetime.fromisoformat(at_iso)
    rg.set_request_gate(ratelimit.SharedGate(owner="lost", clock=lambda: at, virtual_sleep=True))
    BookMyShowProvider(session=Gone()).fetch(MovieRef("bookmyshow", "ET00439706", "Doomsday", "HYD", "hyderabad"))


def reserve_once(kind, where, name, at_iso, numbers, barrier, results):
    """One worker process deciding who has room (``monitor.reservations``),
    with the monitors it knows. Reports whom it let in."""
    try:
        _use_store(kind, where)
        from monitor import capacity, reservations
        from monitor import state as state_mod
        from tests.test_reservations import PARTS, large

        capacity.catalogue_parts = lambda: PARTS
        at = datetime.fromisoformat(at_iso)
        known = [large(at, i, "ab"[i % 2]) for i in numbers]
        barrier.wait(timeout=120)
        given = reservations.decide(known, lambda _m: False, at, state_mod.worker_store())
        results.put((name, sorted(given.let_in), sorted(given.waits.values())))
    except Exception as exc:  # noqa: BLE001 - told to the parent
        results.put((name, "error", repr(exc)[:300]))
