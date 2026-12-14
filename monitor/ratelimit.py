"""The worker's BookMyShow request gate, shared through Firestore.

``platforms.request_gate`` holds the rules (when a request is held, how a
429 extends the pause, how recovery proceeds) and a process-local gate. This
module is the same rules with their state kept where every worker sees it —
the worker-only document ``worker_runtime/bookmyshow_cooldown``
(:data:`COOLDOWN_DOC`) — so a later 50-minute segment, a restarted worker,
a "Check now" run and two workers overlapping all obey one pause.

Concurrency: every change is an atomic read-modify-write
(``monitor.state.update_worker_doc``: a Firestore read-write transaction,
re-applied if another writer got there first; a file lock locally). The
rules themselves are monotonic — a pause's end only moves later
(``after_429`` keeps the later end), a success never touches a pause in
force (``after_answer``), the strike count is read and raised inside the
same transaction — so neither a stale worker nor two concurrent 429s can
shorten or erase a pause.

Fail closed: if the shared state cannot be read, or a 429 cannot be
recorded in it, this worker sends no BookMyShow request
(``PlatformRateLimited``, ``refused=True``) and says why, until the state is
verified again (:data:`UNVERIFIED_RETRY`). It never carries on with a
private, unshared idea of the pause.

Installed by the checker for every tick that will read BookMyShow
(:func:`install`); in the worker process every BookMyShow request — monitor
reads, "Check now", city discovery, the ``fetch_listing`` and
``check_monitor`` helpers — goes through it (``platforms.bookmyshow._send``).
"""

from __future__ import annotations

import secrets
import threading
import time
from datetime import datetime, timedelta
from typing import Callable

from platforms import request_gate as rg
from platforms.base import PlatformRateLimited
from platforms.request_gate import (  # noqa: F401 - re-exported: one vocabulary for callers
    BASE_COOLDOWN,
    MAX_BACKOFF,
    PROBE_LEASE,
    RECOVERY_SPACING,
    RETRY_AFTER_MAX,
    RETRY_AFTER_MIN,
    STRIKE_WINDOW,
    Cooldown,
    after_429,
    after_answer,
    decide,
    hold_of,
    parse_retry_after,
    pause_for,
)

#: ``worker_runtime/<COOLDOWN_DOC>`` — worker-only (the rules deny clients).
COOLDOWN_DOC = "bookmyshow_cooldown"
#: A view of the shared state is trusted this long (monotonic seconds)
#: before the next request re-reads it. Every tick re-reads it once anyway.
VERIFY_TTL = 5.0
#: When the shared state cannot be verified: hold, and look again after this.
UNVERIFIED_RETRY = timedelta(seconds=60)


class GateUnverified(Exception):
    """The shared rate-limit state could not be read or written."""


class SharedGate:
    """The request gate over the shared document (see the module docstring)."""

    def __init__(self, *, clock: Callable[[], datetime] | None = None, owner: str = "",
                 monotonic: Callable[[], float] = time.monotonic):
        self.owner = owner or f"worker-{secrets.token_hex(4)}"
        self.clock = clock or rg._default_clock
        self._monotonic = monotonic
        self._lock = threading.RLock()
        self._view: Cooldown | None = None
        self._verified_at: float | None = None
        #: A 429 this worker met but could not yet record in the shared
        #: document. While it is pending, every request is held.
        self._pending: tuple[datetime, float | None, str] | None = None

    # -- the clock ---------------------------------------------------------
    def now(self) -> datetime:
        return self.clock()

    def use_clock(self, clock: Callable[[], datetime]) -> None:
        self.clock = clock

    # -- the shared document -----------------------------------------------
    def _transact(self, change: Callable[[Cooldown], Cooldown | None]) -> Cooldown:
        from monitor import state

        def apply(raw):
            new = change(Cooldown.from_dict(raw))
            return None if new is None else new.to_dict()

        try:
            stored = state.worker_store().update_worker_doc(COOLDOWN_DOC, apply)
        except Exception as exc:  # noqa: BLE001 - any store failure is "unverified"
            self._verified_at = None
            raise GateUnverified(type(exc).__name__) from exc
        self._view = Cooldown.from_dict(stored)
        self._verified_at = self._monotonic()
        return self._view

    def _read(self) -> Cooldown:
        from monitor import state

        try:
            raw = state.worker_store().load_worker_doc(COOLDOWN_DOC)
        except Exception as exc:  # noqa: BLE001
            self._verified_at = None
            raise GateUnverified(type(exc).__name__) from exc
        self._view = Cooldown.from_dict(raw)
        self._verified_at = self._monotonic()
        return self._view

    def _flush_pending(self) -> None:
        if self._pending is None:
            return
        at, retry_after, where = self._pending
        self._transact(lambda cur: after_429(cur, at, retry_after, where))
        self._pending = None
        print("[ratelimit] the earlier HTTP 429 is now recorded in the shared cooldown", flush=True)

    def verified(self, *, force: bool = False) -> Cooldown:
        """The shared state, verified: re-read unless a fresh view is held.
        Raises :class:`GateUnverified` when it cannot be."""
        with self._lock:
            self._flush_pending()
            fresh = (self._view is not None and self._verified_at is not None
                     and self._monotonic() - self._verified_at < VERIFY_TTL)
            return self._view if (fresh and not force) else self._read()

    # -- what the checker asks ---------------------------------------------
    def hold(self, now: datetime | None = None, *, force: bool = False) -> tuple[datetime, str] | None:
        """Would a BookMyShow request be held at ``now``? ``(until, reason)``
        or None. Unverifiable state holds (fail closed). Changes nothing."""
        now = now or self.now()
        try:
            view = self.verified(force=force)
        except GateUnverified as exc:
            return now + UNVERIFIED_RETRY, (f"the shared BookMyShow rate-limit state could not be verified "
                                            f"({exc}); no BookMyShow request until it can")
        return hold_of(view, now, self.owner)

    # -- the RequestGate protocol (platforms.bookmyshow._send) --------------
    def before_request(self, platform: str) -> None:
        if platform != rg.PLATFORM:
            return
        with self._lock:
            now = self.now()
            try:
                view = self.verified()
                action, _new, until, reason = decide(view, now, self.owner)
                if action == "probe":
                    # Take the recovery lease atomically: of two workers
                    # coming back at once, exactly one sends the probe.
                    view = self._transact(lambda cur: decide(cur, now, self.owner)[1])
                    mine = (view.probe_owner == self.owner and view.probe_until is not None
                            and now < view.probe_until)
                    if mine:
                        print(f"[ratelimit] recovery probe: one BookMyShow request after the pause "
                              f"({view.reason or 'rate limited'})", flush=True)
                        return
                    action, _new, until, reason = decide(view, now, self.owner)
                    if action != "hold":
                        until, reason = view.probe_until or now, "another worker took the recovery probe"
                    action = "hold"
                if action == "hold":
                    raise PlatformRateLimited(f"BookMyShow request held: {reason}.", refused=True,
                                              at=now, until=until, reason=reason)
            except GateUnverified as exc:
                reason = (f"the shared BookMyShow rate-limit state could not be verified ({exc}); "
                          "failing closed")
                print(f"::warning::BookMyShow request held: {reason}", flush=True)
                raise PlatformRateLimited(f"BookMyShow request held: {reason}.", refused=True, at=now,
                                          until=now + UNVERIFIED_RETRY, reason=reason) from None

    def rate_limited(self, platform: str, *, at: datetime, retry_after: float | None,
                     where: str = "") -> None:
        if platform != rg.PLATFORM:
            return
        with self._lock:
            try:
                view = self._transact(lambda cur: after_429(cur, at, retry_after, where))
            except GateUnverified as exc:
                # Not shared yet: this worker holds every request until it is
                # (``_flush_pending``) — never a private pause it carries on past.
                self._pending = (at, retry_after, where)
                self._view = after_429(self._view or Cooldown(), at, retry_after, where)
                print(f"::warning::BookMyShow answered HTTP 429 but the shared cooldown could not be "
                      f"written ({exc}); holding every BookMyShow request until it is", flush=True)
                return
            print(f"::warning::BookMyShow answered HTTP 429 ({where or 'a read'}): no BookMyShow request "
                  f"until {view.until.isoformat() if view.until else '?'} ({view.reason}). "
                  "Monitors stay due; nothing is recorded as sold out.", flush=True)

    def answered(self, platform: str) -> None:
        if platform != rg.PLATFORM:
            return
        with self._lock:
            view = self._view
            now = self.now()
            # Nothing to close (the common case): no write per success.
            if view is None or not view.open or after_answer(view, now, self.owner) is None:
                return
            try:
                new = self._transact(lambda cur: after_answer(cur, now, self.owner))
            except GateUnverified:
                return                       # the episode stays open: more caution, never less
            print(f"[ratelimit] {new.reason or 'recovering'}"
                  + (f"; full reads from {new.sweep_after.isoformat()}" if new.open and new.sweep_after else ""),
                  flush=True)


_shared: SharedGate | None = None
_install_lock = threading.Lock()


def install(clock: Callable[[], datetime] | None = None) -> SharedGate:
    """Put this process's BookMyShow requests behind the shared gate (once)
    and return it. ``clock`` (the tick's decision time) dates its decisions."""
    global _shared
    with _install_lock:
        if _shared is None:
            _shared = SharedGate()
        if rg.request_gate() is not _shared:
            rg.set_request_gate(_shared)
    if clock is not None:
        _shared.use_clock(clock)
    return _shared


def installed() -> SharedGate | None:
    return _shared if _shared is not None and rg.request_gate() is _shared else None


def current_hold(at: datetime) -> tuple[datetime, str] | None:
    """Would a BookMyShow request be held now in this process, by whichever
    gate it has? Uses the gate's current view (no extra store read)."""
    gate = rg.request_gate()
    if isinstance(gate, SharedGate):
        return gate.hold(at)
    hold = getattr(gate, "hold", None)
    return hold(at) if callable(hold) else None


def reset_memory() -> None:
    """Forget this process's gate (tests: each starts as a new process)."""
    global _shared
    with _install_lock:
        if _shared is not None and rg.request_gate() is _shared:
            rg.set_request_gate(None)
        _shared = None


def is_rate_limited(text: str) -> bool:
    """Does an error text say BookMyShow rate-limited the read?"""
    return "HTTP 429" in (text or "")


__all__ = [
    "BASE_COOLDOWN", "COOLDOWN_DOC", "Cooldown", "GateUnverified", "MAX_BACKOFF", "PROBE_LEASE",
    "RECOVERY_SPACING", "RETRY_AFTER_MAX", "RETRY_AFTER_MIN", "STRIKE_WINDOW", "SharedGate",
    "UNVERIFIED_RETRY", "VERIFY_TTL", "after_429", "after_answer", "current_hold", "decide", "hold_of",
    "install", "installed", "is_rate_limited", "parse_retry_after", "pause_for", "reset_memory",
]
