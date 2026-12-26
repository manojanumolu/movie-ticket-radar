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
* **Dry runs** (``config.readonly``) read the pause and obey it but take no
  permit, no probe and no slot (a dry run meeting recovery is held). What
  they really sent, and a 429 or refusal they met, is recorded like anyone's
  (``readonly.requests_sent``): otherwise the next worker would send too much
  or ask again after a refusal.
* **One count.** Every request, retries and city listings included, is
  entered in one shared document before it is sent (``allowance.take``): at
  most 18 in any ten minutes and 36 in any thirty, whoever sends them. A
  request that is at most :data:`COUNT_WAIT` early waits; others are held.
* **One at a time, and none unaccounted for.** A request's entry in that
  document is open until its answer is dealt with: a pause or a refusal is
  written to the shared document first, only then is the entry closed. While
  it is open nobody else sends. A runner that dies during a request, or that
  meets a refusal while the store takes no writes, therefore leaves an open
  entry, and whoever comes next records that as a refusal
  (``rg.UNKNOWN_ANSWER``): it may have been one.
* **A refusal has no end.** After a refusal every request is held
  until the owner allows it again (``platforms.access``). No clock, probe,
  restart or new runner does.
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

What this costs: a runner lost at the wrong second stops monitoring until the
owner allows it again, although BookMyShow may have answered normally. What
it cannot see: someone deleting both worker documents by hand. If only the
one with the pauses and refusals is gone, that counts as a refusal
(``rg.LOST_RECORD``).
"""

from __future__ import annotations

import json
import os
import secrets
import tempfile
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from config import readonly
from monitor import allowance, metrics
from platforms import access, request_gate as rg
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
#: A request this much too early for the shared count is waited for.
COUNT_WAIT = timedelta(seconds=60)
#: How long to wait for somebody else's request to end, looking every second.
TURN_LOOKS = 60
#: Rounds of "wait for my slot / someone else took it" before giving up.
DECIDE_ROUNDS = 6
#: ``TICKETRADAR_GATE_SPOOL`` (or, in GitHub Actions, a file in RUNNER_TEMP):
#: where a 429 this process could not write to the shared document waits,
#: so every other process on the same runner — the worker and the requested
#: work beside it — holds too, and publishes it as soon as the store takes
#: writes. A process elsewhere cannot see it; see the module docstring.
SPOOL_ENV = "TICKETRADAR_GATE_SPOOL"


def _spool_path() -> Path | None:
    explicit = os.environ.get(SPOOL_ENV)
    if explicit:
        return Path(explicit)
    runner = os.environ.get("RUNNER_TEMP")
    return Path(runner) / "ticketradar-gate-spool.json" if runner else None


#: What a damaged spool held cannot be known, so it counts as the worst it
#: may have been: a refusal (``rg.is_refusal``), which only the owner ends.
DAMAGED = "HTTP 401, 403 or 429, not known which: the record of it is damaged"


def _spool_entry(raw) -> bool:
    try:
        return (all(isinstance(raw[k], str) for k in ("id", "at", "where"))
                and datetime.fromisoformat(raw["at"]).tzinfo is not None)
    except (KeyError, TypeError, ValueError):
        return False


def _spool_read(path: Path) -> list[dict]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        raw = None
    whole = isinstance(raw, list)
    good = [e for e in raw if _spool_entry(e)] if whole else []
    if whole and len(good) == len(raw):
        return good
    # Unsafe to read as "nothing pending", or as a pause that ends.
    return [{"id": "unreadable-spool", "at": datetime.now().astimezone().isoformat(),
             "retry_after": None, "where": DAMAGED}, *good]


def _spool_write(path: Path, entries: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".gate-spool-")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(entries, handle)
    os.replace(tmp, path)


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
        #: Has the request being decided already waited for the shared count?
        self._waited = False
        #: 429s this process (or, through the spool, another process on this
        #: runner) met that are not in the shared document yet. While any is
        #: pending, this process sends nothing.
        self._pending: list[tuple[datetime, float | None, str]] = []
        #: Spool ids of the pending entries above (None: this process's own,
        #: not spooled).
        self._pending_ids: list[str | None] = []
        #: The entry of the request this process has under way, and those
        #: whose outcome is known but not yet written there.
        self._open = ""
        self._known: list[str] = []
        #: A hold that ends within this long is waited for at the request
        #: that met it, then decided again (the catalogue sync sets it; the
        #: worker keeps 0: a held tick simply ends). Only ever waits.
        self.hold_wait = timedelta(0)
        #: Whose requests these are in this runner's allowance
        #: (``monitor.allowance``): the worker's checks, the sync, or other.
        self.role = allowance.OTHER
        #: Requests this gate authorised, and BookMyShow answers 200 it was
        #: told of: what was actually sent and answered, for accounting.
        self.sent = 0
        self.ok = 0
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

    def _parse(self, store, raw) -> Cooldown:
        if raw is None and store.load_worker_doc_strict(allowance.REQUESTS_DOC) is not None:
            # Requests were sent, and this document is written before the first.
            return after_429(Cooldown(), self.now(), None, rg.LOST_RECORD)
        return Cooldown.parse(raw)

    def _read(self) -> Cooldown:
        try:
            store = self._store()
            view = self._parse(store, store.load_worker_doc_strict(COOLDOWN_DOC))
        except Exception as exc:  # noqa: BLE001 - unreadable or corrupt is unsafe
            raise GateUnverified(f"{type(exc).__name__}: {exc}"[:160]) from exc
        self.last_view = view
        return view

    def _transact(self, change: Callable[[Cooldown], Cooldown | None]) -> Cooldown:
        def apply(raw):
            cur = self._parse(store, raw)
            new = change(cur)
            if new is None and raw is None and cur.refused_at is not None:
                new = cur                                   # the loss itself is put on record
            return None if new is None else new.to_dict()

        try:
            store = self._store()
            view = self._parse(store, store.update_worker_doc(COOLDOWN_DOC, apply))
        except Exception as exc:  # noqa: BLE001
            raise GateUnverified(f"{type(exc).__name__}: {exc}"[:160]) from exc
        self.last_view = view
        return view

    def _unsaved(self) -> str:
        """What this process met and could not write yet, by its own name."""
        if not self._pending:
            return "the end of a BookMyShow request"
        if any(rg.is_refusal(w) for *_, w in self._pending):
            return "a BookMyShow refusal"
        return "a BookMyShow HTTP 429 or request to wait"

    def _merge_spool(self) -> None:
        """Take in 429s other processes on this runner could not publish."""
        path = _spool_path()
        if path is None:
            return
        known = {i for i in self._pending_ids if i}
        for entry in _spool_read(path):
            if entry["id"] in known:
                continue
            at = datetime.fromisoformat(entry["at"])
            retry = entry.get("retry_after")
            retry = float(retry) if isinstance(retry, (int, float)) and not isinstance(retry, bool) else None
            self._pending.append((at, retry, entry["where"][:80]))
            self._pending_ids.append(entry["id"])
            if isinstance(entry.get("request"), str) and entry["request"]:
                self._known.append(entry["request"])

    def _spool(self, at: datetime, retry_after: float | None, where: str) -> str | None:
        """Record an unpublished 429 for the other processes on this runner."""
        path = _spool_path()
        if path is None:
            return None
        from config import filelock

        entry = {"id": uuid.uuid4().hex, "at": at.isoformat(), "retry_after": retry_after, "where": where[:80],
                 "request": self._known[-1] if self._known else ""}
        try:
            with filelock.locked(path):
                _spool_write(path, [*_spool_read(path), entry])
        except Exception as exc:  # noqa: BLE001 - this process still holds; reported
            print(f"::error::{self._unsaved()} could not be written to the shared cooldown or to this "
                  f"runner's spool ({type(exc).__name__}); only this process holds", flush=True)
            return None
        return entry["id"]

    def _unspool(self, spool_id: str | None) -> None:
        path = _spool_path()
        if not spool_id or path is None:
            return
        from config import filelock

        try:
            with filelock.locked(path):
                _spool_write(path, [e for e in _spool_read(path) if e.get("id") != spool_id])
        except Exception:  # noqa: BLE001 - published already; a stale entry only republishes (idempotent pause)
            pass

    def _flush(self) -> None:
        """Write every pending 429 or refusal to the shared document, then
        close the requests whose outcome is known, or raise."""
        self._merge_spool()
        while len(self._pending_ids) < len(self._pending):
            self._pending_ids.append(None)
        while self._pending:
            at, retry_after, where = self._pending[0]
            with readonly.requests_sent():
                self._transact(lambda cur: after_429(cur, at, retry_after, where))
            what = self._unsaved()
            self._pending.pop(0)
            self._unspool(self._pending_ids.pop(0))
            print(f"[ratelimit] {what} is now in the shared cooldown", flush=True)
        while self._known:
            try:
                with readonly.requests_sent():
                    allowance.settle(self._store(), self._known[0])
            except Exception as exc:  # noqa: BLE001
                raise GateUnverified(f"{type(exc).__name__}: {exc}"[:160]) from exc
            self._known.pop(0)

    def _refuse(self, now: datetime, until: datetime | None, reason: str) -> PlatformRateLimited:
        metrics.add("deferred" if reason in (allowance.SPENT, allowance.KEPT_FOR_CHECKS) else "blocked")
        return PlatformRateLimited(f"BookMyShow request held: {reason}.", refused=True, at=now,
                                   until=until, reason=reason)

    def _unverified(self, now: datetime, exc: Exception) -> PlatformRateLimited:
        reason = (f"the shared BookMyShow rate-limit state could not be verified ({exc}); failing closed"
                  if not self._pending and not self._known else
                  f"{self._unsaved()} could not be recorded in the shared cooldown ({exc}); failing closed")
        print(f"::warning::BookMyShow request held: {reason}", flush=True)
        return self._refuse(now, now + UNVERIFIED_RETRY, reason)

    # -- per tick ----------------------------------------------------------
    def _switched_off(self, now: datetime) -> tuple[datetime, str] | None:
        return None if access.approved() else (now + rg.RETRY_AFTER_MAX, access.PAUSED)

    def begin(self, now: datetime | None = None) -> tuple[datetime, str] | None:
        """Start a tick that may read BookMyShow: flush any pending 429, and
        prove the shared document can be written (a permit) — a store that
        cannot record a pause is never requested past. Returns ``(until,
        reason)`` when requests are held, else None."""
        with self._lock:
            now = now or self.now()
            if self._switched_off(now):
                return self._switched_off(now)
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
        if self._switched_off(now):
            return self._switched_off(now)
        if self._pending:
            return now + UNVERIFIED_RETRY, f"{self._unsaved()} is not yet in the shared cooldown"
        if force or self.last_view is None:
            try:
                view = self._read()
            except GateUnverified as exc:
                return now + UNVERIFIED_RETRY, f"the shared rate-limit state could not be verified ({exc})"
        else:
            view = self.last_view
        return hold_of(view, now, self.owner)

    def _count(self, now: datetime, planned: datetime) -> datetime | None:
        """Enter one request, open. ``_open`` names it from before the write:
        should the store's answer be lost, the entry may be there all the same."""
        self._open = uuid.uuid4().hex
        try:
            with readonly.requests_sent():
                held = allowance.take(self._store(), self.role, now, planned, self._open)
        except allowance.UnderWay:
            self._open = ""
            raise
        except Exception:
            self._let_go()
            raise
        if held is not None:
            self._open = ""
        return held

    def _let_go(self) -> None:
        """What became of the request under way is known (or it is not sent).
        It stays counted; ``_flush`` closes its entry."""
        if self._open:
            self._known.append(self._open)
            self._open = ""

    def _turn(self, now: datetime) -> tuple[datetime, str] | None:
        """``allowance.spend``, once nobody else's request is under way. One
        that lost its process is put on record as a refusal."""
        for _ in range(TURN_LOOKS):
            now = self.now()
            try:
                return allowance.spend(self.role, now, lambda planned: self._count(now, planned))
            except allowance.UnderWay as exc:
                if abs(now - exc.since) > allowance.IN_FLIGHT:
                    self._pending.append((now, None, rg.UNKNOWN_ANSWER))
                    self._known.append(exc.token)
                    print(f"::error::a BookMyShow request of {exc.since.isoformat()} has no recorded answer: its "
                          "worker ended. It may have been refused, so nothing is asked until the owner allows it",
                          flush=True)
                    return now, ""                          # decide again: the refusal is written first
                held = exc.since + allowance.IN_FLIGHT, "another BookMyShow request is still under way"
            self._wait(1.0)
        return held

    def _spend(self, now: datetime) -> bool:
        """Count one request (True), or wait a little for room (False: decide
        again, a pause may have begun meanwhile), or raise: held."""
        held = self._turn(now)
        if held is None:
            return True
        if held[1] == "":
            return False
        until, why = held
        now = self.now()
        if why == allowance.SPENT:
            wait = until - now
            if wait <= timedelta(0):
                return False                    # there is room by now
            if wait <= max(COUNT_WAIT, self.hold_wait) and not self._waited:
                self._waited = True
                self._wait(wait.total_seconds())
                return False
            try:
                allowance.adopt(self._store(), now)     # somebody else sent too: plan with that
            except Exception:  # noqa: BLE001 - only the plan; this request is held anyway
                pass
        raise self._refuse(now, until, why)

    def _admitted(self) -> bool:
        """Decide once more with our own entry open, and claim the probe, a
        ramp slot or the close. Whoever sent last wrote what it met before it
        let go and nobody else sends now, so this look misses no pause and no
        refusal. False: held after all, and the entry is given back."""
        try:
            for _ in range(DECIDE_ROUNDS):
                now = self.now()
                decision = decide(self._read(), now, self.owner)
                if decision.action == "allow":
                    return True
                if decision.action == "hold" or (decision.action == "take" and readonly.active()):
                    break
                if decision.action == "wait":
                    self._wait(max(0.0, (decision.until - now).total_seconds()))
                    continue
                stored = self._transact(lambda cur: decide(cur, now, self.owner).new
                                        if decide(cur, now, self.owner).action == "take" else None)
                if granted(stored, decision):
                    if decision.reason == "recovery probe":
                        print(f"[ratelimit] recovery probe by {self.owner}: one BookMyShow request "
                              f"after the pause ({stored.reason})", flush=True)
                    return True
        except GateUnverified as exc:
            self._let_go()
            raise self._unverified(self.now(), exc) from None
        self._let_go()
        return False

    # -- the RequestGate protocol -------------------------------------------
    def before_request(self, platform: str) -> None:
        if platform != rg.PLATFORM:
            return
        with self._lock:
            self._waited = False
            for _ in range(DECIDE_ROUNDS):
                now = self.now()
                if self._switched_off(now):
                    raise self._refuse(now, *self._switched_off(now))
                try:
                    self._flush()
                    view = self._read()
                    if view == Cooldown() or view.reason.startswith(rg.LOST_RECORD):
                        # Never written: it is, before the first request. Or
                        # lost: put on record once (``_transact``), with the
                        # one time that the owner's word can then cover.
                        with readonly.requests_sent():
                            view = self._transact(lambda cur: Cooldown(permit_at=now, permit_owner=self.owner)
                                                  if cur == Cooldown() else None)
                except GateUnverified as exc:
                    raise self._unverified(now, exc) from None
                decision = decide(view, now, self.owner)
                if decision.action == "hold":
                    if (decision.until is not None and self.hold_wait
                            and timedelta(0) < decision.until - now <= self.hold_wait):
                        print(f"[ratelimit] held for {(decision.until - now).total_seconds():.0f}s "
                              f"({decision.reason}); waiting at this request", flush=True)
                        self._wait((decision.until - now).total_seconds())
                        continue
                    raise self._refuse(now, decision.until, decision.reason)
                if decision.action == "wait":
                    self._wait(max(0.0, (decision.until - now).total_seconds()))
                    continue
                if decision.action == "take" and readonly.active():
                    raise self._refuse(now, decision.until or now + UNVERIFIED_RETRY,
                                       f"a dry run takes no {decision.reason} (it may not write "
                                       f"the shared cooldown)")
                if self._spend(now) and self._admitted():
                    self.sent += 1
                    metrics.add("sent")
                    return
                # Something changed meanwhile: decide again on what is there now.
            raise self._refuse(self.now(), None, "the shared recovery pacing is busy")

    def recheck(self, platform: str) -> None:
        """A request leaving a local queue: refuse it if a pause (or an
        unshared 429) is now in force. Takes no slot."""
        if platform != rg.PLATFORM:
            return
        with self._lock:
            now = self.now()
            if self._switched_off(now):
                raise self._refuse(now, *self._switched_off(now))
            if self._pending:
                raise self._refuse(now, now + UNVERIFIED_RETRY,
                                   f"{self._unsaved()} is not yet in the shared cooldown")
            try:
                view = self._read()
            except GateUnverified as exc:
                raise self._unverified(now, exc) from None
            if view.refused_at is not None or view.until is not None and now < view.until:
                raise self._refuse(now, view.until, rg.paused_text(view))

    def rate_limited(self, platform: str, *, at: datetime, retry_after: float | None,
                     where: str = "") -> None:
        if platform != rg.PLATFORM:
            return
        with self._lock:
            # Block this process first: nothing leaves it until this 429 is shared.
            self._pending.append((at, retry_after, where))
            self._pending_ids.append(None)
            self._let_go()                        # sent and answered: its entry closes after this is written
            try:
                self._flush()
            except GateUnverified as exc:
                # Not shared: spool it so every process on this runner holds
                # too (and publishes it), not only this one.
                index = len(self._pending) - 1
                if index >= 0 and self._pending_ids[index] is None:
                    self._pending_ids[index] = self._spool(at, retry_after, where)
                print(f"::warning::{self._unsaved()} was met, but the shared cooldown could not be "
                      f"written ({exc}); this process sends nothing until it is"
                      + ("; every process on this runner holds too"
                         if index >= 0 and self._pending_ids[index] else ""),
                      flush=True)
                return
            view = self.last_view
            answered = (where if where.startswith(("HTTP ", rg.WAIT_503, rg.NOT_DATA)) else
                        f"HTTP 429 ({where or 'a read'})")
            end = ("until the owner allows it again (platforms/access.py)" if view and view.refused_at else
                   f"until {view.until.isoformat() if view and view.until else '?'} ({view.reason if view else ''})")
            print(f"::warning::BookMyShow answered {answered}: no BookMyShow request {end}. "
                  "Monitors stay due; nothing is recorded as sold out.",
                  flush=True)

    def answered(self, platform: str) -> None:
        if platform != rg.PLATFORM:
            return
        with self._lock:
            self.ok += 1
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


    def finished(self, platform: str) -> None:
        if platform != rg.PLATFORM:
            return
        with self._lock:
            self._let_go()
            try:
                self._flush()
            except GateUnverified as exc:           # retried before anything else is sent
                print(f"::warning::the end of a BookMyShow request could not be recorded ({exc}); "
                      "nothing is sent until it is", flush=True)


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
        if gate.last_view is None and not gate._pending and access.approved():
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
        verified = not access.approved() or (gate.last_view is not None and not gate._pending)
        end = f" (until {until.isoformat()})" if gate_ends(gate) else ""
        print(f"::{'notice' if verified else 'error'}::{name}: BookMyShow is not being asked now — {reason}"
              f"{end}. Nothing was requested.", flush=True)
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


def gate_ends(gate: SharedGate) -> bool:
    """Does what holds this gate end by itself? Not without approval, and not
    after a refusal: only the owner ends those."""
    return access.approved() and not (gate.last_view is not None and gate.last_view.refused_at is not None)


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
