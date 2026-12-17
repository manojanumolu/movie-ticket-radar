"""The shared BookMyShow request gate: the one authoritative pause.

``platforms.request_gate`` holds the rules; this is the gate whose state is
the worker-only document ``worker_runtime/bookmyshow_cooldown``
(:data:`COOLDOWN_DOC`), installed in every process that may send BookMyShow
requests (:func:`install`): the worker, the catalogue sync, URL resolution
and the diagnostics. Every other process keeps the fail-closed
``DeniedGate``.

Consistency guarantees
----------------------
* **Every decision reads the store.** Nothing is authorised from a cached
  view: ``before_request`` reads the document immediately before each
  request, so a pause committed by any process before that read holds it.
  (A pause committed in the milliseconds between that read and the request
  leaving cannot be seen by anyone — it is the 429's own answer arriving.)
* **Every change is atomic.** A 429, taking the recovery probe, taking a
  ramp slot, closing the episode and the per-tick permit are read-modify-
  write transactions (``monitor.state.update_worker_doc``: a Firestore
  read-write transaction re-applied when another writer got there first; a
  file lock and an atomic replace locally). The rules are monotonic: a
  pause's end only moves later, a success never touches a pause in force,
  strikes are counted inside the transaction, exactly one process holds the
  probe lease, and ramp slots are handed out one at a time — each slot
  names its owner, so two processes deciding at the same instant cannot
  both read the one slot as theirs.
* **Dry runs** (``config.readonly``) read the pause and obey it but write
  nothing: no permit, no probe, no slot (a dry run meeting recovery is
  held), and a 429 met in a dry run blocks that process only.
* **Fail closed.** If the document cannot be read, is corrupt
  (``CorruptState``), or cannot be written, no BookMyShow request is sent.
  A 429 blocks this process at once — before it is even written — and
  keeps blocking it until the 429 is in the shared document; a fresh or
  restarted process reads the document, never assumes. Each checking tick
  begins with a write (:meth:`SharedGate.begin`): a process whose writes
  fail sends nothing, so a store that cannot record a pause cannot be
  requested past.

Tested across real OS processes over the local file store and the
Firestore emulator (``tests/test_bookmyshow_rate_limit_gate.py``,
``tests/test_rate_limit_emulator.py``).

What cannot be guaranteed: a 429 this process met but could not record
(the store refusing writes to it alone) is invisible to a process whose
writes still succeed until it is recorded; this process retries it before
every request and every tick.
"""

from __future__ import annotations

import os
import secrets
import threading
import time
from datetime import datetime, timedelta
from typing import Callable

from config import readonly
from platforms import request_gate as rg
from platforms.base import PlatformRateLimited
from platforms.request_gate import (  # noqa: F401 - re-exported: one vocabulary for callers
    BASE_COOLDOWN,
    MAX_BACKOFF,
    MAX_SLOT_WAIT,
    PROBE_LEASE,
    PROLONGED,
    RAMP,
    RAMP_STEP,
    RECOVERY_SPACING,
    RETRY_AFTER_MAX,
    RETRY_AFTER_MIN,
    STRIKE_WINDOW,
    Cooldown,
    CorruptState,
    after_429,
    after_answer,
    decide,
    granted,
    hold_of,
    parse_retry_after,
    pause_for,
)

#: ``worker_runtime/<COOLDOWN_DOC>`` — worker-only (the rules deny clients).
COOLDOWN_DOC = "bookmyshow_cooldown"
#: When the shared state cannot be verified: hold, and look again after this.
UNVERIFIED_RETRY = timedelta(seconds=60)
#: Rounds of "wait for my slot / someone else took it" before giving up.
DECIDE_ROUNDS = 6


class GateUnverified(Exception):
    """The shared rate-limit state could not be read, parsed or written."""


class SharedGate:
    """The request gate over the shared document (see the module docstring)."""

    def __init__(self, *, clock: Callable[[], datetime] | None = None, owner: str = "",
                 sleeper: Callable[[float], None] = time.sleep, virtual_sleep: bool = False):
        self.owner = owner or f"proc-{secrets.token_hex(4)}"
        self.clock = clock or rg._default_clock
        self._sleeper = sleeper
        #: Tests (and a replayed tick) advance a skew instead of sleeping.
        self.virtual_sleep = virtual_sleep
        self._skew = timedelta(0)
        self._lock = threading.RLock()
        #: 429s this process met that are not in the shared document yet.
        #: While any is pending, this process sends nothing.
        self._pending: list[tuple[datetime, float | None, str]] = []
        #: The last state read or written: for *holding* only (it never
        #: authorises a request — every authorisation reads the store).
        self.last_view: Cooldown | None = None

    # -- time --------------------------------------------------------------
    def now(self) -> datetime:
        return self.clock() + self._skew

    def use_clock(self, clock: Callable[[], datetime]) -> None:
        self.clock = clock
        self._skew = timedelta(0)

    def _wait(self, seconds: float) -> None:
        if self.virtual_sleep:
            self._skew += timedelta(seconds=seconds)
        else:
            self._sleeper(seconds)

    # -- the store ---------------------------------------------------------
    @staticmethod
    def _store():
        from config.store import running_in_actions
        from monitor import state

        store = state.worker_store()
        if isinstance(store, state._JsonStore) and running_in_actions():
            # A runner's local files are that runner's alone: never the
            # shared pause. Without the worker's Firestore store, fail closed.
            raise GateUnverified("no shared store in this GitHub Actions job (the local files "
                                 "are this runner's alone)")
        return store

    def _read(self) -> Cooldown:
        try:
            raw = self._store().load_worker_doc_strict(COOLDOWN_DOC)
            view = Cooldown.parse(raw)
        except Exception as exc:  # noqa: BLE001 - unreadable or corrupt is unsafe
            raise GateUnverified(f"{type(exc).__name__}: {exc}"[:160]) from exc
        self.last_view = view
        return view

    def _transact(self, change: Callable[[Cooldown], Cooldown | None]) -> Cooldown:
        def apply(raw):
            new = change(Cooldown.parse(raw))
            return None if new is None else new.to_dict()

        try:
            stored = self._store().update_worker_doc(COOLDOWN_DOC, apply)
            view = Cooldown.parse(stored)
        except Exception as exc:  # noqa: BLE001
            raise GateUnverified(f"{type(exc).__name__}: {exc}"[:160]) from exc
        self.last_view = view
        return view

    def _flush(self) -> None:
        """Write every pending 429 to the shared document, or raise."""
        if self._pending and readonly.active():
            raise GateUnverified("a dry run may not write the shared cooldown")
        while self._pending:
            at, retry_after, where = self._pending[0]
            self._transact(lambda cur: after_429(cur, at, retry_after, where))
            self._pending.pop(0)
            print("[ratelimit] an earlier HTTP 429 is now in the shared cooldown", flush=True)

    def _refuse(self, now: datetime, until: datetime | None, reason: str) -> PlatformRateLimited:
        return PlatformRateLimited(f"BookMyShow request held: {reason}.", refused=True, at=now,
                                   until=until, reason=reason)

    def _unverified(self, now: datetime, exc: Exception) -> PlatformRateLimited:
        reason = (f"the shared BookMyShow rate-limit state could not be verified ({exc}); failing closed"
                  if not self._pending else
                  f"a BookMyShow HTTP 429 could not be recorded in the shared cooldown ({exc}); failing closed")
        print(f"::warning::BookMyShow request held: {reason}", flush=True)
        return self._refuse(now, now + UNVERIFIED_RETRY, reason)

    # -- per tick ----------------------------------------------------------
    def begin(self, now: datetime | None = None) -> tuple[datetime, str] | None:
        """Start a tick that may read BookMyShow: flush any pending 429, and
        prove the shared document can be written (a permit) — a store that
        cannot record a pause is never requested past. Returns ``(until,
        reason)`` when requests are held, else None."""
        with self._lock:
            now = now or self.now()
            try:
                self._flush()
                if readonly.active():
                    # A dry run writes nothing: it reads the pause and obeys
                    # it, and takes no probe or slot (see before_request).
                    view = self._read()
                else:
                    view = self._transact(lambda cur: None if hold_of(cur, now, self.owner)
                                          else Cooldown(**{**cur.__dict__, "permit_at": now,
                                                           "permit_owner": self.owner}))
            except GateUnverified as exc:
                refusal = self._unverified(now, exc)
                return refusal.until, refusal.reason
            return hold_of(view, now, self.owner)

    def hold(self, now: datetime | None = None, *, force: bool = False) -> tuple[datetime, str] | None:
        """``(until, reason)`` if a request would be held now. With
        ``force`` it reads the store; without, it uses the last view (safe:
        a hold check never authorises anything)."""
        now = now or self.now()
        if self._pending:
            return now + UNVERIFIED_RETRY, "a BookMyShow HTTP 429 is not yet in the shared cooldown"
        if force or self.last_view is None:
            try:
                view = self._read()
            except GateUnverified as exc:
                return now + UNVERIFIED_RETRY, f"the shared rate-limit state could not be verified ({exc})"
        else:
            view = self.last_view
        return hold_of(view, now, self.owner)

    # -- the RequestGate protocol -------------------------------------------
    def before_request(self, platform: str) -> None:
        if platform != rg.PLATFORM:
            return
        with self._lock:
            for _ in range(DECIDE_ROUNDS):
                now = self.now()
                try:
                    self._flush()
                    view = self._read()             # immediately before the request
                except GateUnverified as exc:
                    raise self._unverified(now, exc) from None
                decision = decide(view, now, self.owner)
                if decision.action == "allow":
                    return
                if decision.action == "hold":
                    raise self._refuse(now, decision.until, decision.reason)
                if decision.action == "wait":
                    self._wait(max(0.0, (decision.until - now).total_seconds()))
                    continue
                # "take": claim the probe, a ramp slot or the close, atomically.
                if readonly.active():
                    raise self._refuse(now, decision.until or now + UNVERIFIED_RETRY,
                                       f"a dry run takes no {decision.reason} (it may not write "
                                       f"the shared cooldown)")
                try:
                    stored = self._transact(lambda cur: decide(cur, now, self.owner).new
                                            if decide(cur, now, self.owner).action == "take" else None)
                except GateUnverified as exc:
                    raise self._unverified(now, exc) from None
                if granted(stored, decision):
                    if decision.reason == "recovery probe":
                        print(f"[ratelimit] recovery probe by {self.owner}: one BookMyShow request "
                              f"after the pause ({stored.reason})", flush=True)
                    return
                # Someone else took it: decide again on what they wrote.
            raise self._refuse(self.now(), None, "the shared recovery pacing is busy")

    def recheck(self, platform: str) -> None:
        """A request leaving a local queue: refuse it if a pause (or an
        unshared 429) is now in force. Takes no slot."""
        if platform != rg.PLATFORM:
            return
        with self._lock:
            now = self.now()
            if self._pending:
                raise self._refuse(now, now + UNVERIFIED_RETRY,
                                   "a BookMyShow HTTP 429 is not yet in the shared cooldown")
            try:
                view = self._read()
            except GateUnverified as exc:
                raise self._unverified(now, exc) from None
            if view.until is not None and now < view.until:
                raise self._refuse(now, view.until, f"paused after HTTP 429 ({view.reason})")

    def rate_limited(self, platform: str, *, at: datetime, retry_after: float | None,
                     where: str = "") -> None:
        if platform != rg.PLATFORM:
            return
        with self._lock:
            # Block this process first: nothing leaves it until this 429 is shared.
            self._pending.append((at, retry_after, where))
            try:
                self._flush()
            except GateUnverified as exc:
                print(f"::warning::BookMyShow answered HTTP 429 but the shared cooldown could not be "
                      f"written ({exc}); this process sends nothing until it is", flush=True)
                return
            view = self.last_view
            print(f"::warning::BookMyShow answered HTTP 429 ({where or 'a read'}): no BookMyShow request "
                  f"until {view.until.isoformat() if view and view.until else '?'} "
                  f"({view.reason if view else ''}). Monitors stay due; nothing is recorded as sold out.",
                  flush=True)

    def answered(self, platform: str) -> None:
        if platform != rg.PLATFORM:
            return
        with self._lock:
            view = self.last_view
            now = self.now()
            # Only this process's own probe answer changes anything: no
            # write per success otherwise.
            if view is None or not view.open or view.probe_owner != self.owner:
                return
            try:
                new = self._transact(lambda cur: after_answer(cur, now, self.owner))
            except GateUnverified:
                return                       # the episode stays as it is: more caution, never less
            print(f"[ratelimit] {new.reason}; paced reads from "
                  f"{new.next_slot_at.isoformat() if new.next_slot_at else '?'}", flush=True)


_shared: SharedGate | None = None
_install_lock = threading.Lock()


def install(clock: Callable[[], datetime] | None = None) -> SharedGate:
    """Put this process's BookMyShow requests behind the shared gate (once)
    and return it. ``clock`` (a worker tick's decision time) dates decisions."""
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
    """Would a request be held now in this process? From the last view (no
    read): used to *skip* work early, never to authorise a request."""
    gate = rg.request_gate()
    if isinstance(gate, SharedGate):
        if gate.last_view is None and not gate._pending:
            return None
        return gate.hold(at)
    hold = getattr(gate, "hold", None)
    return hold(at) if callable(hold) else None


def require(name: str) -> SharedGate:
    """For a command-line entry point (catalogue sync, URL resolution,
    diagnostics): install the shared gate and verify it. Raises SystemExit
    with an explanation when BookMyShow may not be asked now — the shared
    state is unreachable (fail closed) or a pause is in force."""
    gate = install()
    gate.last_view = None
    held = gate.begin()
    if held is not None:
        until, reason = held
        verified = gate.last_view is not None and not gate._pending
        print(f"::{'notice' if verified else 'error'}::{name}: BookMyShow is not being asked now — {reason} "
              f"(until {until.isoformat()}). Nothing was requested.", flush=True)
        # A pause in force is a normal skip; an unreachable shared state is
        # a failure the run must show (it fails closed). The worker's request
        # runner (tools/bms_requests.py) asks for a distinct code for a pause,
        # so it keeps the request for later instead of counting it done.
        if not verified:
            try:
                raise SystemExit(int(os.environ.get("TICKETRADAR_UNVERIFIED_EXIT_CODE") or 2))
            except ValueError:
                raise SystemExit(2) from None
        try:
            raise SystemExit(int(os.environ.get("TICKETRADAR_PAUSE_EXIT_CODE") or 0))
        except ValueError:
            raise SystemExit(0) from None
    return gate


def reset_memory() -> None:
    """Forget this process's gate: the fail-closed default again (tests)."""
    global _shared
    with _install_lock:
        if _shared is not None and rg.request_gate() is _shared:
            rg.set_request_gate(None)
        _shared = None


def is_rate_limited(text: str) -> bool:
    """Does an error text say BookMyShow rate-limited the read?"""
    return "HTTP 429" in (text or "")


__all__ = [
    "BASE_COOLDOWN", "COOLDOWN_DOC", "Cooldown", "CorruptState", "GateUnverified", "MAX_BACKOFF",
    "PROBE_LEASE", "RAMP", "RAMP_STEP", "RECOVERY_SPACING", "RETRY_AFTER_MAX", "RETRY_AFTER_MIN",
    "STRIKE_WINDOW", "SharedGate", "UNVERIFIED_RETRY", "after_429", "after_answer", "current_hold",
    "decide", "hold_of", "install", "installed", "is_rate_limited", "parse_retry_after", "pause_for",
    "require", "reset_memory",
]
