"""The gate in front of every BookMyShow request.

Why: on 14 Dec 2026 BookMyShow rate-limited the worker during a release and
every read kept asking — three attempts per request, every sibling listing,
every monitor — so the refusal was renewed instead of lifting. A 429 is about
the *client*, not one listing: every request must stop for a while, then come
back carefully, and every process must agree on when.

One authority
-------------
There is exactly one authoritative pause: the worker-only Firestore document
``worker_runtime/bookmyshow_cooldown``, kept by ``monitor.ratelimit.SharedGate``
(atomic transactions; see there). A process sends a BookMyShow request only
through a gate (:func:`request_gate`), and the default gate in every process
is :class:`DeniedGate` — it refuses everything. A process that can reach the
shared document installs the shared gate (``monitor.ratelimit.install``); one
that cannot stays denied. There is no process-local fallback that could send
while a shared pause is in force.

Every BookMyShow request path (``tests/test_bookmyshow_rate_limit_gate.py``
scans the repository to keep this inventory complete):

=============================================  ===========================  ==========================
Path                                           Request site                 Gate
=============================================  ===========================  ==========================
Scheduled worker checks, "Check now"           ``BookMyShowProvider._send``  shared (checker installs)
City / sibling discovery (worker)              ``_send`` via ``_raw_get``    shared
``checker.fetch_listing`` / ``check_monitor``  ``_send``                    shared in the worker
Catalogue sync, probes (``sync_catalogue.py``)  ``_send``                    shared (``require`` in main) (*)
URL resolution (``resolve_movie.py``)          ``_send``                    shared (``require`` in main) (*)
Diagnostics (``tools/bms_diagnose.py``)        ``_send``                    shared (``require`` in main) (*)
The app's live Explorer (Streamlit)            ``_send``, then               denied: the app may not
                                               ``GatedSession.get``          read worker documents, so
                                               (re-checked after its queue)  it serves the sync snapshot
=============================================  ===========================  ==========================

(*) In production these run inside the worker job — the only job holding the
service account that reaches the shared cooldown (``tests/
test_phase7_environments.py``). Their workflows (catalogue-sync, resolve-movie,
bms-diagnose) hold no secret: they record a request on ``main`` and start the
worker, whose request runner (``tools/bms_requests.py``) runs the unchanged
entry point as its own process beside the monitor segment. Run anywhere
without the shared store (a credential-free Actions job, whose local files
are never the shared pause), they fail closed: exit 2, nothing sent.

The rules (pure functions over :class:`Cooldown`)
--------------------------------------------------
* A 429 opens an episode: a pause of :data:`BASE_COOLDOWN` doubling per 429
  within :data:`STRIKE_WINDOW` (2, 4, 8, 15 minutes), or the server's
  ``Retry-After`` held between :data:`RETRY_AFTER_MIN` and
  :data:`RETRY_AFTER_MAX`. A pause's end only moves later.
* When the pause ends, one request — the **probe** — is leased to one client
  (:data:`PROBE_LEASE`). Every other request waits.
* A good probe starts the **ramp**: after a prolonged pause (a second 429, or
  :data:`PROLONGED` or more) a further :data:`RECOVERY_SPACING`, then for
  :data:`RAMP` every request takes a shared slot, :data:`RAMP_STEP` apart,
  across every process. No two full reads can run at once at the boundary.
* After the ramp the episode closes. Strikes decay only with the window (a
  success on one endpoint does not prove another has recovered).
* A success never touches a pause in force.
* A request to wait (HTTP 503 with ``Retry-After``) and an answer that is not
  data are pauses like a 429. The :data:`NOT_DATA_STOPS`-th of the latter in a
  row is a refusal: asking on would be asking for the same blocked page.
* A refusal (``platforms.answers``), and a request whose outcome nobody
  recorded, is no pause. It has no end of its own: no
  probe, no ramp, nothing is sent until the owner says so
  (``platforms.access.RESUME_REFUSALS_UNTIL``). Then the episode goes on with
  one probe, like after a pause.
"""

from __future__ import annotations

import math
import threading
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Callable, Protocol

from platforms import access
from platforms.base import PlatformRateLimited

PLATFORM = "bookmyshow"

BASE_COOLDOWN = timedelta(minutes=2)
MAX_BACKOFF = timedelta(minutes=15)
RETRY_AFTER_MIN = timedelta(seconds=60)
RETRY_AFTER_MAX = timedelta(days=365)
STRIKE_WINDOW = timedelta(minutes=30)
PROBE_LEASE = timedelta(seconds=90)
RECOVERY_SPACING = timedelta(seconds=60)
PROLONGED = timedelta(minutes=5)
#: After the probe, requests are paced through shared slots for this long…
RAMP = timedelta(minutes=2)
#: …one slot per this interval, across every process.
RAMP_STEP = timedelta(seconds=1)
#: A slot this close is waited for (the adapter's own gap is 1 s); further is a hold.
MAX_SLOT_WAIT = timedelta(seconds=3)
#: Any Retry-After beyond this (decades, overflowing numbers) is not a wait
#: anyone means; it is read as this and then capped at RETRY_AFTER_MAX.
RETRY_AFTER_CEILING_S = 10 * 365 * 24 * 3600.0
#: What ``until`` says after a refusal. The refusal itself has no end
#: (``Cooldown.refused_at``); this keeps versions of this file that do not
#: know ``refused_at`` (an old branch) from asking again too.
REFUSED_FOR = timedelta(days=3650)


def parse_retry_after(value, *, now: datetime | None = None) -> float | None:
    """Seconds from a ``Retry-After`` header — delta-seconds or an HTTP date —
    or None when it is missing, malformed, zero, negative or in the past.
    Never raises; enormous values come back as :data:`RETRY_AFTER_CEILING_S`."""
    try:
        if value is None:
            return None
        text = str(value).strip()
        if not text or len(text) > 64:
            return None if not text else (RETRY_AFTER_CEILING_S if text.isdigit() else None)
        if text.isdigit():
            if len(text) > 12:                       # beyond any float worth reading
                return RETRY_AFTER_CEILING_S
            seconds = float(int(text))
            return min(seconds, RETRY_AFTER_CEILING_S) if seconds > 0 else None
        when = parsedate_to_datetime(text)
        if when is None:
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        seconds = (when - (now or datetime.now(timezone.utc))).total_seconds()
        if not math.isfinite(seconds) or seconds <= 0:
            return None
        return min(seconds, RETRY_AFTER_CEILING_S)
    except Exception:  # noqa: BLE001 - a header can never be allowed to break the gate
        return None


def pause_for(strikes: int, retry_after: float | None) -> tuple[timedelta, str]:
    """``(pause, why)`` for the ``strikes``-th 429 of an episode. Clamped
    before any ``timedelta`` is built, so no value can overflow it."""
    seconds = None
    try:
        if retry_after is not None:
            seconds = float(retry_after)
    except (TypeError, ValueError, OverflowError):
        seconds = None
    if seconds is not None and math.isfinite(seconds) and seconds > 0:
        clamped = min(max(seconds, RETRY_AFTER_MIN.total_seconds()), RETRY_AFTER_MAX.total_seconds())
        shown = int(min(seconds, RETRY_AFTER_CEILING_S))
        return timedelta(seconds=clamped), f"Retry-After {shown}s"
    n = max(1, min(int(strikes or 1), 8))
    pause = BASE_COOLDOWN * (2 ** (n - 1))
    return min(pause, MAX_BACKOFF), f"backoff #{n}"


# ── the state ──────────────────────────────────────────────────────────────
class CorruptState(ValueError):
    """The stored state is not something these rules wrote. Unsafe: never
    read as "no pause"."""


def _iso(value: datetime | None) -> str:
    return value.isoformat() if value is not None else ""


def _when(raw, name: str) -> datetime | None:
    value = raw.get(name)
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        raise CorruptState(f"{name} is not a timestamp")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise CorruptState(f"{name} is not a timestamp") from None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _later(a: datetime | None, b: datetime | None) -> datetime | None:
    return max((x for x in (a, b) if x is not None), default=None)


@dataclass(frozen=True)
class Cooldown:
    until: datetime | None = None
    strikes: int = 0
    open: bool = False
    last_429_at: datetime | None = None
    pause_s: float = 0.0
    probe_owner: str = ""
    probe_until: datetime | None = None
    ramp_until: datetime | None = None
    next_slot_at: datetime | None = None
    #: Who took the last ramp slot: two processes deciding at the same
    #: instant would otherwise both read the same ``next_slot_at`` as theirs.
    slot_owner: str = ""
    permit_at: datetime | None = None
    permit_owner: str = ""
    reason: str = ""
    #: When the uninterrupted provider hold began: the first 429 of this
    #: episode. A 429 that renews the pause (the recovery probe refused
    #: again) moves ``last_429_at``, never this, so health checks can still
    #: tell a continuous pause from a gap that began before it.
    hold_started_at: datetime | None = None
    #: BookMyShow refused a request (or none knows its answer) then, and the owner has
    #: not allowed requests again since. ``pause_s`` is then only the wait
    #: that applies once the owner has.
    refused_at: datetime | None = None

    @property
    def prolonged(self) -> bool:
        return self.strikes >= 2 or self.pause_s >= PROLONGED.total_seconds()

    def to_dict(self) -> dict:
        return {"until": _iso(self.until), "strikes": int(self.strikes), "open": bool(self.open),
                "last_429_at": _iso(self.last_429_at), "pause_s": float(self.pause_s),
                "probe_owner": self.probe_owner, "probe_until": _iso(self.probe_until),
                "ramp_until": _iso(self.ramp_until), "next_slot_at": _iso(self.next_slot_at),
                "slot_owner": self.slot_owner,
                "permit_at": _iso(self.permit_at), "permit_owner": self.permit_owner,
                "reason": self.reason[:200], "hold_started_at": _iso(self.hold_started_at),
                "refused_at": _iso(self.refused_at)}

    @classmethod
    def parse(cls, raw) -> "Cooldown":
        """Strict: None (never written) is no pause; anything malformed raises
        :class:`CorruptState` — a damaged record must never read as "go"."""
        if raw is None:
            return cls()
        if not isinstance(raw, dict):
            raise CorruptState("the cooldown record is not a mapping")
        strikes = raw.get("strikes", 0)
        if isinstance(strikes, bool) or not isinstance(strikes, (int, float)) or strikes < 0:
            raise CorruptState("strikes is not a count")
        pause_s = raw.get("pause_s", 0.0)
        if isinstance(pause_s, bool) or not isinstance(pause_s, (int, float)) or not math.isfinite(pause_s):
            raise CorruptState("pause_s is not a number")
        opened = raw.get("open", int(strikes) > 0)
        if not isinstance(opened, bool):
            raise CorruptState("open is not a flag")
        for name in ("probe_owner", "slot_owner", "permit_owner", "reason"):
            if not isinstance(raw.get(name, ""), str):
                raise CorruptState(f"{name} is not text")
        view = cls(until=_when(raw, "until"), strikes=int(strikes), open=opened,
                   last_429_at=_when(raw, "last_429_at"), pause_s=float(pause_s),
                   probe_owner=raw.get("probe_owner", ""), probe_until=_when(raw, "probe_until"),
                   ramp_until=_when(raw, "ramp_until"), next_slot_at=_when(raw, "next_slot_at"),
                   slot_owner=raw.get("slot_owner", ""),
                   permit_at=_when(raw, "permit_at"), permit_owner=raw.get("permit_owner", ""),
                   reason=raw.get("reason", "")[:200], hold_started_at=_when(raw, "hold_started_at"),
                   refused_at=_when(raw, "refused_at"))
        if view.refused_at is None and view.open and is_refusal(view.reason):
            view = replace(view, refused_at=view.last_429_at)       # written before the field was
        if view.open:
            # An open episode is one ``after_429`` wrote: it always records
            # the 429, the pause's end after it, a counted strike and a
            # pause length. Anything less could read as "no pause in force"
            # and allow a probe; fail closed instead.
            if view.until is None or view.last_429_at is None:
                raise CorruptState("an open episode has no pause end or no 429 time")
            if view.strikes < 1 or view.pause_s <= 0:
                raise CorruptState("an open episode has no counted 429 or no pause length")
            if view.until <= view.last_429_at:
                raise CorruptState("the pause ends before its 429")
            if view.hold_started_at is not None and view.hold_started_at > view.last_429_at:
                raise CorruptState("the hold began after its latest 429")
        if view.refused_at is not None:
            if not view.open:
                raise CorruptState("a refusal without an open episode")
            if access.resumed(view.refused_at):
                pause = timedelta(seconds=min(view.pause_s, RETRY_AFTER_MAX.total_seconds()))
                view = replace(view, refused_at=None, until=view.last_429_at + pause, pause_s=pause.total_seconds(),
                               reason="the owner allowed requests again after a refusal")
        return view

    from_dict = parse


# ── the rules ──────────────────────────────────────────────────────────────
#: A 429 within this long after the pause in force ended (the recovery probe
#: refused) renews the same continuous hold; a later one starts a new hold.
RENEWAL_GAP = timedelta(hours=1)


#: What stops requests is named by text, kept in ``Cooldown.reason``.
#: "HTTP 403, …" (any but 429) is a refusal, and so are these three:
UNKNOWN_ANSWER = "HTTP answer unknown: a worker ended during a request"
LOST_RECORD = "HTTP answers unknown: the record of pauses and refusals is missing"
NO_DATA_AGAIN = "HTTP answers without data, again and again"
#: These are pauses. Anything else is where an HTTP 429 was met.
WAIT_503 = "a server error with a time to wait (503)"
NOT_DATA = "an answer that is not data"
NOT_DATA_STOPS = 3


def is_refusal(text: str) -> bool:
    return text.startswith("HTTP ") and not text.startswith("HTTP 429")


def after_429(cur: Cooldown, at: datetime, retry_after: float | None, where: str = "") -> Cooldown:
    """After an HTTP 429 or, when ``where`` names it, another pause or a refusal."""
    same = cur.last_429_at is not None and abs(at - cur.last_429_at) <= STRIKE_WINDOW
    strikes = (cur.strikes if same else 0) + 1
    if where.startswith(NOT_DATA) and strikes >= NOT_DATA_STOPS:
        where = f"{NO_DATA_AGAIN}: {where}"
    refused = _later(cur.refused_at, at if is_refusal(where) else None)
    pause, why = pause_for(strikes, retry_after)
    until = _later(cur.until if cur.refused_at is None else None, at + pause)
    # The episode continues (a renewal) while the previous one is still
    # open: its start stays. A closed or new episode starts here.
    continuous = cur.open and cur.until is not None and at <= cur.until + RENEWAL_GAP
    started = (cur.hold_started_at or cur.last_429_at) if continuous else None
    last = _later(cur.last_429_at, at)
    if refused is not None:
        # The wait there would be without the refusal stays on record.
        wait = max((until - last).total_seconds(), cur.pause_s if cur.refused_at is not None else 0.0)
        return Cooldown(until=last + REFUSED_FOR, strikes=strikes, open=True, last_429_at=last, pause_s=wait,
                        permit_at=cur.permit_at, permit_owner=cur.permit_owner,
                        reason=where if is_refusal(where) else cur.reason,
                        hold_started_at=min(started, at) if started is not None else at, refused_at=refused)
    return Cooldown(until=until, strikes=strikes, open=True, last_429_at=last,
                    pause_s=max(pause.total_seconds(), (until - at).total_seconds()),
                    permit_at=cur.permit_at, permit_owner=cur.permit_owner,
                    reason=(f"{where}; {why}" if where.startswith((WAIT_503, NOT_DATA)) else
                            f"HTTP 429{f' ({where})' if where else ''}; {why}"),
                    hold_started_at=min(started, at) if started is not None else at)


@dataclass(frozen=True)
class Decision:
    action: str                      # allow · take (write `new`, then allowed) · wait · hold
    new: Cooldown | None = None
    until: datetime | None = None
    reason: str = ""


def was_refused(cur: Cooldown) -> bool:
    """Is this the stop after a refusal, not a pause that ends?"""
    return cur.refused_at is not None


def known_refusal(cur: Cooldown) -> bool:
    """...and did BookMyShow really say no, or does nobody know?"""
    return was_refused(cur) and not cur.reason.startswith((UNKNOWN_ANSWER, LOST_RECORD, NO_DATA_AGAIN))


#: How the reason of a hold that has no end by itself says so.
NO_END = "until the owner allows requests again"


def held_text(until: datetime, reason: str, shown: Callable[[datetime], str]) -> str:
    """"until 10:15 AM: why", or only why when no time ends the hold."""
    return reason if NO_END in reason or reason == access.PAUSED else f"until {shown(until)}: {reason}"


def paused_text(cur: Cooldown) -> str:
    if was_refused(cur):
        return f"stopped {'after a refusal ' if known_refusal(cur) else ''}({cur.reason}) {NO_END}"
    if cur.reason.startswith((WAIT_503, NOT_DATA)):
        return f"paused after {cur.reason}"
    return f"paused after HTTP 429 ({cur.reason or 'rate limited'})"


def decide(cur: Cooldown, now: datetime, owner: str) -> Decision:
    """May ``owner`` send a request at ``now``?"""
    if cur.refused_at is not None:                          # whatever the clock says
        return Decision("hold", until=max(cur.until, now + RETRY_AFTER_MAX), reason=paused_text(cur))
    if cur.until is not None and now < cur.until:
        return Decision("hold", until=cur.until, reason=paused_text(cur))
    if not cur.open:
        return Decision("allow")
    if cur.ramp_until is None:                              # the probe phase
        if cur.probe_until is not None and now < cur.probe_until:
            who = "this process's" if cur.probe_owner == owner else "another process's"
            return Decision("hold", until=cur.probe_until, reason=f"{who} recovery probe is in flight")
        return Decision("take", new=replace(cur, probe_owner=owner, probe_until=now + PROBE_LEASE),
                        reason="recovery probe")
    if now >= cur.ramp_until:                               # recovered: close the episode
        return Decision("take", new=replace(cur, open=False, probe_owner="", probe_until=None,
                                            ramp_until=None, next_slot_at=None, slot_owner="",
                                            reason="recovered"),
                        reason="recovered")
    if cur.next_slot_at is not None and now < cur.next_slot_at:
        if cur.next_slot_at - now <= MAX_SLOT_WAIT:
            return Decision("wait", until=cur.next_slot_at, reason="recovering: paced")
        return Decision("hold", until=cur.next_slot_at, reason="recovering after HTTP 429: paced")
    return Decision("take", new=replace(cur, next_slot_at=now + RAMP_STEP, slot_owner=owner),
                    reason="recovering: paced slot")


def granted(stored: Cooldown, decision: Decision) -> bool:
    """Did the transaction that wrote ``decision.new`` land as ours?"""
    new = decision.new
    if new is None:
        return False
    if decision.reason == "recovery probe":
        return stored.probe_owner == new.probe_owner and stored.probe_until == new.probe_until
    if decision.reason == "recovered":
        return not stored.open or stored.until == new.until
    return stored.next_slot_at == new.next_slot_at and stored.slot_owner == new.slot_owner


def after_answer(cur: Cooldown, now: datetime, owner: str) -> Cooldown | None:
    """BookMyShow answered. Only this owner's probe answer changes anything
    (it starts the ramp); a pause in force is never touched."""
    if not cur.open or (cur.until is not None and now < cur.until):
        return None
    if cur.ramp_until is None and cur.probe_owner == owner and cur.probe_until is not None:
        start = now + (RECOVERY_SPACING if cur.prolonged else timedelta(0))
        return replace(cur, probe_owner="", probe_until=None, next_slot_at=start, ramp_until=start + RAMP,
                       reason="recovery probe answered" + (" after a prolonged pause" if cur.prolonged else ""))
    return None


def hold_of(cur: Cooldown, now: datetime, owner: str) -> tuple[datetime, str] | None:
    """Would a request be held at ``now``? A probe, a slot or a short wait
    count as allowed. Changes nothing."""
    d = decide(cur, now, owner)
    return (d.until, d.reason) if d.action == "hold" else None


# ── the gates ──────────────────────────────────────────────────────────────
class RequestGate(Protocol):
    def now(self) -> datetime: ...

    def before_request(self, platform: str) -> None:
        """Authorise one request, or raise ``PlatformRateLimited(refused=True)``."""

    def recheck(self, platform: str) -> None:
        """Raise if a pause is now in force (a request about to leave a queue)."""

    def rate_limited(self, platform: str, *, at: datetime, retry_after: float | None,
                     where: str = "") -> None: ...

    def answered(self, platform: str) -> None:
        """BookMyShow answered with something that can be read."""

    def finished(self, platform: str) -> None:
        """What became of the request is known: its record may be closed."""


def _default_clock() -> datetime:
    from config import timezone as tz       # looked up each call: one clock for the app

    return tz.now_ist()


class DeniedGate:
    """The default in every process: no shared gate, no BookMyShow request.
    A process that can reach the shared cooldown installs the shared gate
    (``monitor.ratelimit.install``); one that cannot fails closed here."""

    reason = ("no shared BookMyShow rate-limit gate in this process (it cannot reach the "
              "shared cooldown); failing closed")

    def now(self) -> datetime:
        return _default_clock()

    def _refuse(self):
        now = self.now()
        raise PlatformRateLimited(f"BookMyShow request held: {self.reason}.", refused=True, at=now,
                                  until=now + RETRY_AFTER_MIN, reason=self.reason)

    def before_request(self, platform: str) -> None:
        if platform == PLATFORM:
            self._refuse()

    def recheck(self, platform: str) -> None:
        if platform == PLATFORM:
            self._refuse()

    def rate_limited(self, platform: str, *, at: datetime, retry_after: float | None,
                     where: str = "") -> None:
        return None

    def answered(self, platform: str) -> None:
        return None

    def finished(self, platform: str) -> None:
        return None

    def hold(self, now: datetime | None = None) -> tuple[datetime, str]:
        now = now or self.now()
        return now + RETRY_AFTER_MIN, self.reason


RATE_LIMITED_TEXT = "BookMyShow rate-limited the request (HTTP 429 (rate limited))."


def report_429(gate: RequestGate, resp, *, where: str = "") -> None:
    """Tell ``gate`` about a 429 and raise ``PlatformRateLimited`` — always,
    whatever the header or the gate does."""
    at = None
    retry_after = None
    try:
        at = gate.now()
        retry_after = parse_retry_after((getattr(resp, "headers", None) or {}).get("Retry-After"), now=at)
        gate.rate_limited(PLATFORM, at=at, retry_after=retry_after, where=where)
    finally:
        raise PlatformRateLimited(RATE_LIMITED_TEXT, retry_after=retry_after, at=at)


_gate_lock = threading.Lock()
_gate: RequestGate = DeniedGate()


def request_gate() -> RequestGate:
    """The gate every BookMyShow request in this process goes through."""
    return _gate


def set_request_gate(gate: RequestGate | None) -> RequestGate:
    """Install ``gate`` (None: the fail-closed :class:`DeniedGate`). Returns the old one."""
    global _gate
    with _gate_lock:
        previous, _gate = _gate, (gate if gate is not None else DeniedGate())
    return previous


__all__ = [
    "BASE_COOLDOWN", "Cooldown", "CorruptState", "Decision", "DeniedGate", "MAX_BACKOFF",
    "MAX_SLOT_WAIT", "PLATFORM", "PROBE_LEASE", "PROLONGED", "RAMP", "RAMP_STEP", "RATE_LIMITED_TEXT",
    "RECOVERY_SPACING", "REFUSED_FOR", "RETRY_AFTER_MAX", "RETRY_AFTER_MIN", "RequestGate", "STRIKE_WINDOW", "after_429",
    "after_answer", "decide", "granted", "held_text", "hold_of", "parse_retry_after", "pause_for", "paused_text", "report_429",
    "request_gate", "set_request_gate", "was_refused",
]
