"""One shared pause on BookMyShow after it answers HTTP 429.

Why: on 14 Dec 2026 BookMyShow rate-limited the worker during a release.
Every monitor and every sibling listing kept asking, a few seconds apart,
each read retrying three times, so the refusal was renewed instead of
lifting (worker log, 3:43–3:50 PM IST). A 429 is about *us*, not about one
monitor: the right answer is for the whole worker to stop asking for a
while, then try again.

What:

* When any BookMyShow read in the worker comes back 429, :func:`record`
  sets a cooldown: the server's ``Retry-After`` when it sent a valid one
  (never less than :data:`RETRY_AFTER_MIN`, never more than
  :data:`RETRY_AFTER_MAX`), otherwise :data:`BASE_COOLDOWN` doubling with
  each 429 that follows within :data:`STRIKE_WINDOW`, up to
  :data:`MAX_BACKOFF`. Bounded both ways: checks always resume.
* Until it ends, :func:`active_until` says so and the checker makes no
  BookMyShow request at all — no listing read, no city re-listing. The
  monitors simply stay due: nothing is recorded for them, nothing reads as
  "sold out" or "not listed", and they are checked on the first tick after
  the pause.
* The cooldown is kept in the worker-only store document
  ``worker_runtime/bookmyshow_cooldown`` (:data:`COOLDOWN_DOC`), read before
  BookMyShow is asked, so the next 50-minute segment, a restarted worker or
  a second worker overlapping this one all honour it. A write takes the
  later of the stored and the new end, so two workers recording at once
  cannot shorten each other's pause. If the store cannot be read or
  written, the cooldown still holds in this process (logged, never fatal).

Nothing here builds, sends or parses a BookMyShow request, and the adapter
(``platforms/``) is not changed: a ``Retry-After`` is read by a pass-through
around the provider's session (:class:`RetryAfterProbe`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

from config.timezone import fmt_time, now_ist, parse_iso, to_iso

#: ``worker_runtime/<COOLDOWN_DOC>`` — worker-only (the rules deny clients).
COOLDOWN_DOC = "bookmyshow_cooldown"
#: The first pause after a 429 with no usable ``Retry-After``.
BASE_COOLDOWN = timedelta(minutes=2)
#: The longest backoff pause (2, 4, 8, then 15 minutes).
MAX_BACKOFF = timedelta(minutes=15)
#: A ``Retry-After`` shorter than this is lengthened to it: waiting a little
#: longer than asked still honours it, and a tiny value must not let a burst
#: of reads straight back in.
RETRY_AFTER_MIN = timedelta(seconds=60)
#: A ``Retry-After`` longer than this is capped at it, so a bad header can
#: never park the watch for hours.
RETRY_AFTER_MAX = timedelta(minutes=30)
#: A 429 within this long of the previous one continues the same episode
#: (the backoff doubles); later than that it starts again from the base.
STRIKE_WINDOW = timedelta(minutes=30)


@dataclass
class Cooldown:
    until: datetime | None = None
    strikes: int = 0
    last_429_at: datetime | None = None
    reason: str = ""

    def to_dict(self) -> dict:
        return {
            "until": to_iso(self.until) if self.until else "",
            "strikes": int(self.strikes),
            "last_429_at": to_iso(self.last_429_at) if self.last_429_at else "",
            "reason": self.reason[:200],
        }

    @classmethod
    def from_dict(cls, raw) -> "Cooldown":
        if not isinstance(raw, dict):
            return cls()
        try:
            strikes = max(0, int(raw.get("strikes") or 0))
        except (TypeError, ValueError):
            strikes = 0
        return cls(until=_when(raw.get("until")), strikes=strikes,
                   last_429_at=_when(raw.get("last_429_at")), reason=str(raw.get("reason") or "")[:200])


def _when(value) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        return parse_iso(value)
    except (TypeError, ValueError):
        return None


#: This process's copy: what it last read or wrote. Holds the pause even
#: when the store cannot be reached.
_memory = Cooldown()


def reset_memory() -> None:
    """Forget this process's copy (tests; a fresh worker starts empty)."""
    global _memory
    _memory = Cooldown()


def _merge(a: Cooldown, b: Cooldown) -> Cooldown:
    """The stricter of two views: the later end, the later 429, more strikes."""
    until = max((x for x in (a.until, b.until) if x is not None), default=None)
    last = max((x for x in (a.last_429_at, b.last_429_at) if x is not None), default=None)
    reason = a.reason if a.until == until else b.reason
    return Cooldown(until=until, strikes=max(a.strikes, b.strikes), last_429_at=last, reason=reason)


def _read_store() -> Cooldown | None:
    try:
        from monitor import state

        return Cooldown.from_dict(state.load_worker_doc(COOLDOWN_DOC))
    except Exception as exc:  # noqa: BLE001 - the pause must never stop a tick
        print(f"[ratelimit] shared cooldown unreadable ({type(exc).__name__}); using this worker's copy",
              flush=True)
        return None


def _write_store(cooldown: Cooldown) -> None:
    try:
        from monitor import state

        state.save_worker_doc(COOLDOWN_DOC, cooldown.to_dict())
    except Exception as exc:  # noqa: BLE001
        print(f"::warning::BookMyShow cooldown not shared ({type(exc).__name__}); "
              "it still holds in this worker", flush=True)


def current(*, read: bool = True) -> Cooldown:
    """The cooldown as this worker knows it — refreshed from the shared
    document unless ``read`` is False."""
    global _memory
    if read:
        stored = _read_store()
        if stored is not None:
            _memory = _merge(_memory, stored)
    return _memory


def active_until(at: datetime | None = None, *, read: bool = True) -> datetime | None:
    """When the pause ends, if BookMyShow must not be asked at ``at``."""
    at = at or now_ist()
    until = current(read=read).until
    return until if until is not None and until > at else None


def cooldown_for(strikes: int, retry_after: float | None) -> tuple[timedelta, str]:
    """``(pause, why)`` for the ``strikes``-th 429 of an episode."""
    if retry_after is not None:
        try:
            seconds = float(retry_after)
        except (TypeError, ValueError):
            seconds = -1.0
        if seconds > 0 and seconds == seconds and seconds != float("inf"):
            asked = timedelta(seconds=seconds)
            return min(max(asked, RETRY_AFTER_MIN), RETRY_AFTER_MAX), f"Retry-After {int(seconds)}s"
    pause = BASE_COOLDOWN * (2 ** max(0, min(int(strikes) - 1, 8)))
    return min(pause, MAX_BACKOFF), f"backoff, 429 #{max(1, int(strikes))}"


def record(at: datetime | None = None, *, retry_after: float | None = None, where: str = "",
           persist: bool = True) -> datetime:
    """BookMyShow answered 429 at ``at``: start (or extend) the shared pause.
    Returns when it ends. Never shortens a pause already in force."""
    global _memory
    at = at or now_ist()
    known = current(read=persist)
    same_episode = known.last_429_at is not None and at - known.last_429_at <= STRIKE_WINDOW
    strikes = known.strikes + 1 if same_episode else 1
    pause, why = cooldown_for(strikes, retry_after)
    until = max(at + pause, known.until or at)
    _memory = Cooldown(until=until, strikes=strikes, last_429_at=at,
                       reason=f"HTTP 429{f' ({where})' if where else ''}; {why}")
    print(f"::warning::BookMyShow answered HTTP 429{f' ({where})' if where else ''}: no BookMyShow "
          f"request until {fmt_time(until)} ({why}, pause {int(pause.total_seconds())}s). "
          "Monitors stay due; nothing is recorded as sold out.", flush=True)
    if persist:
        # Re-read just before writing: another worker may have recorded a
        # longer pause meanwhile. Keep the later end.
        stored = _read_store()
        if stored is not None and stored.until is not None and stored.until > _memory.until:
            _memory.until = stored.until
        _write_store(_memory)
    return _memory.until


def note_success(at: datetime | None = None, *, persist: bool = True) -> None:
    """A BookMyShow read answered: once the pause is over, the episode is
    over and the next 429 starts again from :data:`BASE_COOLDOWN`. Writes
    only when there is an episode to close (no write per check)."""
    global _memory
    at = at or now_ist()
    if _memory.strikes <= 0 or (_memory.until is not None and _memory.until > at):
        return
    _memory = Cooldown(until=_memory.until, strikes=0, last_429_at=_memory.last_429_at,
                       reason=_memory.reason)
    if persist:
        _write_store(_memory)


def parse_retry_after(value, *, now: datetime | None = None) -> float | None:
    """Seconds from a ``Retry-After`` header — delta-seconds or an HTTP
    date — or None when it is missing or not a positive, finite wait."""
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


class RetryAfterProbe:
    """A pass-through around a provider's HTTP session. Every call goes to
    the real session with exactly the arguments it was given and its answer
    is returned untouched; the only addition is that a 429's ``Retry-After``
    is noted here for :func:`record`. The adapter is not changed at all."""

    def __init__(self, inner):
        self._inner = inner
        self.last_retry_after: float | None = None

    def get(self, *args, **kwargs):
        resp = self._inner.get(*args, **kwargs)
        if getattr(resp, "status_code", None) == 429:
            headers = getattr(resp, "headers", None) or {}
            self.last_retry_after = parse_retry_after(headers.get("Retry-After"))
        return resp

    def __getattr__(self, name):
        return getattr(self._inner, name)


def watch_retry_after(provider) -> "RetryAfterProbe | None":
    """Put a :class:`RetryAfterProbe` around ``provider``'s session (once)
    and clear what it noted. None when the provider has no session."""
    session = getattr(provider, "_session", None)
    if session is None:
        return None
    if not isinstance(session, RetryAfterProbe):
        session = RetryAfterProbe(session)
        provider._session = session
    session.last_retry_after = None
    return session


def is_rate_limited(text: str) -> bool:
    """Does an error text say BookMyShow answered 429?"""
    return "HTTP 429" in (text or "")


__all__ = [
    "BASE_COOLDOWN",
    "COOLDOWN_DOC",
    "Cooldown",
    "MAX_BACKOFF",
    "RETRY_AFTER_MAX",
    "RETRY_AFTER_MIN",
    "STRIKE_WINDOW",
    "active_until",
    "cooldown_for",
    "current",
    "is_rate_limited",
    "note_success",
    "parse_retry_after",
    "record",
    "RetryAfterProbe",
    "watch_retry_after",
    "reset_memory",
]
