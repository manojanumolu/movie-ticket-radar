"""The gate in front of every BookMyShow request.

Why: on 14 Dec 2026 BookMyShow rate-limited the worker during a release and
every read kept asking — three attempts per request, every sibling listing,
every monitor — so the refusal was renewed instead of lifting. A 429 is about
the *client*, not about one listing: the answer is for every request this
client makes to stop for a while, then come back carefully.

How it works:

* ``platforms.bookmyshow`` sends every request through :func:`request_gate`
  (``BookMyShowProvider._send``). Before a request the gate may hold it
  (:class:`~platforms.base.PlatformRateLimited` with ``refused=True``: no
  request is sent). On a 429 the adapter tells the gate — with the server's
  ``Retry-After`` and the moment the response arrived — and stops at once:
  no retry, no further date or sibling event, no other listing strategy.
* The pause is :data:`BASE_COOLDOWN` doubling per 429 of one episode up to
  :data:`MAX_BACKOFF` (2, 4, 8, 15 minutes), or the server's ``Retry-After``
  when valid (held between :data:`RETRY_AFTER_MIN` and
  :data:`RETRY_AFTER_MAX`). A pause's end only ever moves later
  (:func:`after_429` takes the later of the two), so nothing shortens it.
* Recovery: when the pause ends, the episode is still open. The next request
  is a single **probe**, leased to one client (:data:`PROBE_LEASE`) so two
  workers cannot both come back at once. After a short pause a good probe
  ends the episode. After a *prolonged* one (a second 429 in the episode, or
  a pause of :data:`PROLONGED` or more) a good probe opens a **spacing**
  (:data:`RECOVERY_SPACING`) before full reads (every sibling and date)
  resume, and the first good request after it ends the episode. A 429 at any
  point starts the next, longer pause.
* A success never clears a pause in force (:func:`after_answer`): a stale
  or out-of-order answer cannot erase a newer 429.

Every entry point (all BookMyShow HTTP goes through ``_send``: there is no
other request site in the adapter, and nothing else in the code base talks
to BookMyShow):

==========================================  ======================================
Path                                        Gate
==========================================  ======================================
Scheduled monitor checks (worker)           shared (``monitor.ratelimit``)
"Check now" (a worker run for one monitor)  shared — the same worker code path
City / sibling discovery (worker)           shared; held reads are skipped
``checker.fetch_listing`` / ``check_monitor``  shared in the worker; local elsewhere
Catalogue sync (``sync_catalogue.py``)      local, per run (see below)
URL resolution (``resolve_movie.py``)       local (one manual run, one URL)
Diagnostics (``tools/bms_diagnose.py``)     local (manual runs)
The app's live Explorer (Streamlit)         local, plus its own token bucket
==========================================  ======================================

The catalogue sync, URL resolution and diagnostics run on their own GitHub
runners with no Firestore credential (their workflows have none, and giving
them one would widen what they can touch), and the Explorer runs in the
Streamlit process, which may not read worker documents by design. They
cannot see the worker's pause, and the worker cannot see theirs. What keeps
them from undermining it: each is a different machine — a different client
to BookMyShow — and each now stops at its own first 429 (no retry, no
further request in that process for the pause, a probe after it). The
catalogue sync additionally stops its whole pass at a 429 and holds a
two-hour cooldown of its own across runs, and its per-run request budget is
far below a monitor's daily volume; a worker-dispatched sync that is not
due makes no BookMyShow request at all.

This module holds the rules (pure functions over :class:`Cooldown`) and the
process-local :class:`LocalGate` — the default in every process. The worker
installs a shared gate over the same rules whose state lives in Firestore
(``monitor.ratelimit.SharedGate``): atomic, shared by every segment and
every concurrent worker, and failing closed when it cannot be verified.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Callable, Protocol

from platforms.base import PlatformRateLimited

PLATFORM = "bookmyshow"

#: The first pause of an episode when BookMyShow sends no usable Retry-After.
BASE_COOLDOWN = timedelta(minutes=2)
#: The longest backoff pause: 2, 4, 8, then 15 minutes.
MAX_BACKOFF = timedelta(minutes=15)
#: A Retry-After below this is lengthened to it (waiting longer honours it).
RETRY_AFTER_MIN = timedelta(seconds=60)
#: A Retry-After above this is capped at it: a bad header cannot park a watch for hours.
RETRY_AFTER_MAX = timedelta(minutes=30)
#: A 429 within this long of the previous one continues the same episode.
STRIKE_WINDOW = timedelta(minutes=30)
#: How long one client holds the recovery probe before another may try.
PROBE_LEASE = timedelta(seconds=90)
#: After a good probe that ends a *prolonged* pause, full reads wait this
#: long: never a whole sibling/date sweep straight after a long block.
RECOVERY_SPACING = timedelta(seconds=60)
#: A pause this long (or a second 429 in one episode) counts as prolonged.
PROLONGED = timedelta(minutes=5)


def parse_retry_after(value, *, now: datetime | None = None) -> float | None:
    """Seconds from a ``Retry-After`` header — delta-seconds or an HTTP date —
    or None when it is missing, malformed, zero, negative or in the past."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        seconds = float(int(text))
        return seconds if seconds > 0 else None
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    seconds = (when - (now or datetime.now(timezone.utc))).total_seconds()
    return seconds if seconds > 0 else None


def pause_for(strikes: int, retry_after: float | None) -> tuple[timedelta, str]:
    """``(pause, why)`` for the ``strikes``-th 429 of an episode."""
    if retry_after is not None:
        try:
            seconds = float(retry_after)
        except (TypeError, ValueError):
            seconds = -1.0
        if 0 < seconds < float("inf"):
            asked = timedelta(seconds=seconds)
            return min(max(asked, RETRY_AFTER_MIN), RETRY_AFTER_MAX), f"Retry-After {int(seconds)}s"
    pause = BASE_COOLDOWN * (2 ** max(0, min(int(strikes) - 1, 8)))
    return min(pause, MAX_BACKOFF), f"backoff, 429 #{max(1, int(strikes))}"


def _iso(value: datetime | None) -> str:
    return value.isoformat() if value is not None else ""


def _when(value) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _later(a: datetime | None, b: datetime | None) -> datetime | None:
    return max((x for x in (a, b) if x is not None), default=None)


@dataclass(frozen=True)
class Cooldown:
    """The rate-limit state.

    ``open`` — an episode is in progress: a pause, then a probe, then (after
    a prolonged pause) spacing, until a good read closes it. ``strikes`` —
    how many 429s within :data:`STRIKE_WINDOW` of each other: the backoff's
    memory. A success closes the episode but never resets the strikes: on
    14 Dec-style blocks the city listing kept answering while showtimes kept
    answering 429, and a reset-on-success kept every pause at 2 minutes."""

    until: datetime | None = None
    strikes: int = 0
    open: bool = False
    last_429_at: datetime | None = None
    probe_owner: str = ""
    probe_until: datetime | None = None
    sweep_after: datetime | None = None
    #: The length of the last pause set, in seconds (decides "prolonged").
    pause_s: float = 0.0
    reason: str = ""

    @property
    def prolonged(self) -> bool:
        return self.strikes >= 2 or self.pause_s >= PROLONGED.total_seconds()

    def to_dict(self) -> dict:
        return {"until": _iso(self.until), "strikes": int(self.strikes), "open": bool(self.open),
                "last_429_at": _iso(self.last_429_at), "probe_owner": self.probe_owner,
                "probe_until": _iso(self.probe_until), "sweep_after": _iso(self.sweep_after),
                "pause_s": float(self.pause_s), "reason": self.reason[:200]}

    @classmethod
    def from_dict(cls, raw) -> "Cooldown":
        if not isinstance(raw, dict):
            return cls()
        try:
            strikes = max(0, int(raw.get("strikes") or 0))
        except (TypeError, ValueError):
            strikes = 0
        try:
            pause_s = max(0.0, float(raw.get("pause_s") or 0.0))
        except (TypeError, ValueError):
            pause_s = 0.0
        return cls(until=_when(raw.get("until")), strikes=strikes, pause_s=pause_s,
                   open=bool(raw.get("open", strikes > 0)),
                   last_429_at=_when(raw.get("last_429_at")),
                   probe_owner=str(raw.get("probe_owner") or ""),
                   probe_until=_when(raw.get("probe_until")),
                   sweep_after=_when(raw.get("sweep_after")),
                   reason=str(raw.get("reason") or "")[:200])


# ── the rules ───────────────────────────────────────────────────────────────
def after_429(cur: Cooldown, at: datetime, retry_after: float | None, where: str = "") -> Cooldown:
    """BookMyShow answered 429 at ``at``. The pause's end only moves later;
    the strike count goes up by one (from zero when the last 429 is more than
    :data:`STRIKE_WINDOW` away); the episode is open."""
    same = cur.last_429_at is not None and abs(at - cur.last_429_at) <= STRIKE_WINDOW
    strikes = (cur.strikes if same else 0) + 1
    pause, why = pause_for(strikes, retry_after)
    until = _later(cur.until, at + pause)
    return Cooldown(until=until, strikes=strikes, open=True, last_429_at=_later(cur.last_429_at, at),
                    pause_s=max(pause.total_seconds(), (until - at).total_seconds()),
                    reason=f"HTTP 429{f' ({where})' if where else ''}; {why}")


def decide(cur: Cooldown, now: datetime, owner: str) -> tuple[str, Cooldown | None, datetime | None, str]:
    """Before a request: ``(action, new_state, hold_until, reason)`` where
    ``action`` is ``"allow"``, ``"probe"`` (allowed, as this client's
    recovery probe — ``new_state`` takes the lease) or ``"hold"``."""
    if cur.until is not None and now < cur.until:
        return "hold", None, cur.until, f"paused after HTTP 429 ({cur.reason or 'rate limited'})"
    if not cur.open:
        return "allow", None, None, ""
    if cur.sweep_after is not None:
        if now < cur.sweep_after:
            return "hold", None, cur.sweep_after, "recovering after HTTP 429: full reads resume shortly"
        return "allow", None, None, ""
    if cur.probe_until is not None and now < cur.probe_until:
        who = "this worker's" if cur.probe_owner == owner else "another worker's"
        return "hold", None, cur.probe_until, f"{who} recovery probe is in flight"
    return "probe", replace(cur, probe_owner=owner, probe_until=now + PROBE_LEASE), None, "recovery probe"


def after_answer(cur: Cooldown, now: datetime, owner: str) -> Cooldown | None:
    """BookMyShow answered a request. The new state, or None for no change.
    A pause in force is never touched: a stale or out-of-order success
    cannot clear a newer 429."""
    if not cur.open or (cur.until is not None and now < cur.until):
        return None
    closed = replace(cur, open=False, probe_owner="", probe_until=None, sweep_after=None,
                     reason="recovered")     # the strikes stay: they decay with STRIKE_WINDOW
    if cur.sweep_after is None:
        if cur.probe_owner != owner:
            return None                       # not this client's probe: no say in recovery
        if not cur.prolonged:
            return closed
        return replace(cur, probe_owner="", probe_until=None, sweep_after=now + RECOVERY_SPACING,
                       reason="recovery probe answered after a prolonged pause")
    if now < cur.sweep_after:
        return None
    return closed


def hold_of(cur: Cooldown, now: datetime, owner: str) -> tuple[datetime, str] | None:
    """Would a request be held right now? ``(until, reason)`` or None (a
    probe counts as allowed). Changes nothing."""
    action, _new, until, reason = decide(cur, now, owner)
    return (until, reason) if action == "hold" else None


# ── the gate ────────────────────────────────────────────────────────────────
class RequestGate(Protocol):
    def now(self) -> datetime: ...

    def before_request(self, platform: str) -> None:
        """Raise :class:`PlatformRateLimited` (``refused=True``) to hold it."""

    def rate_limited(self, platform: str, *, at: datetime, retry_after: float | None,
                     where: str = "") -> None: ...

    def answered(self, platform: str) -> None: ...


def _default_clock() -> datetime:
    from config import timezone as tz       # looked up each call: one clock for the app

    return tz.now_ist()


class LocalGate:
    """The rules over in-process state: the default gate in every process
    (catalogue sync, URL resolution, diagnostics, the app's live Explorer).
    It cannot see other processes — see ``monitor.ratelimit`` for the
    worker's shared gate."""

    owner = "local"

    def __init__(self, clock: Callable[[], datetime] | None = None):
        self._lock = threading.Lock()
        self.state = Cooldown()
        self.clock = clock or _default_clock

    def now(self) -> datetime:
        return self.clock()

    def before_request(self, platform: str) -> None:
        if platform != PLATFORM:
            return
        with self._lock:
            now = self.now()
            action, new, until, reason = decide(self.state, now, self.owner)
            if action == "hold":
                raise PlatformRateLimited(f"BookMyShow request held: {reason}.", refused=True,
                                          at=now, until=until, reason=reason)
            if new is not None:
                self.state = new

    def rate_limited(self, platform: str, *, at: datetime, retry_after: float | None,
                     where: str = "") -> None:
        if platform != PLATFORM:
            return
        with self._lock:
            self.state = after_429(self.state, at, retry_after, where)

    def answered(self, platform: str) -> None:
        if platform != PLATFORM:
            return
        with self._lock:
            new = after_answer(self.state, self.now(), self.owner)
            if new is not None:
                self.state = new

    def hold(self, now: datetime | None = None) -> tuple[datetime, str] | None:
        with self._lock:
            return hold_of(self.state, now or self.now(), self.owner)


class GatedTransport:
    """Any HTTP session or module (``requests``, a ``requests.Session``, a
    ``curl_cffi`` session) with every BookMyShow request put through the
    process's gate — for tools that must talk to BookMyShow without the
    adapter (``tools/bms_diagnose.py`` compares raw HTTP stacks). Held
    requests raise :class:`PlatformRateLimited` (``refused``) unsent; a 429
    is reported with its ``Retry-After`` and raised. Nothing else changes."""

    def __init__(self, inner):
        self._inner = inner

    def get(self, url, *args, **kwargs):
        gate = request_gate()
        gate.before_request(PLATFORM)
        resp = self._inner.get(url, *args, **kwargs)
        status = getattr(resp, "status_code", None)
        if status == 429:
            at = gate.now()
            retry_after = parse_retry_after((getattr(resp, "headers", None) or {}).get("Retry-After"))
            gate.rate_limited(PLATFORM, at=at, retry_after=retry_after, where="diagnostics")
            raise PlatformRateLimited("BookMyShow rate-limited the request (HTTP 429 (rate limited)).",
                                      retry_after=retry_after, at=at)
        if status == 200:
            gate.answered(PLATFORM)
        return resp

    def __getattr__(self, name):
        return getattr(self._inner, name)


_gate_lock = threading.Lock()
_gate: RequestGate = LocalGate()


def request_gate() -> RequestGate:
    """The gate every BookMyShow request in this process goes through."""
    return _gate


def set_request_gate(gate: RequestGate | None) -> RequestGate:
    """Install ``gate`` (None: a fresh process-local gate). Returns the old one."""
    global _gate
    with _gate_lock:
        previous, _gate = _gate, (gate if gate is not None else LocalGate())
    return previous


__all__ = [
    "BASE_COOLDOWN", "Cooldown", "GatedTransport", "LocalGate", "MAX_BACKOFF", "PLATFORM", "PROBE_LEASE", "PROLONGED",
    "RECOVERY_SPACING", "RETRY_AFTER_MAX", "RETRY_AFTER_MIN", "RequestGate", "STRIKE_WINDOW",
    "after_429", "after_answer", "decide", "hold_of", "parse_retry_after", "pause_for",
    "request_gate", "set_request_gate",
]
