"""How many showtime requests may be sent to BookMyShow, and when.

A rolling window, not a fixed number per run. What the logs show (24 Oct to
25 Dec 2026):

* 558 monitoring runs of 50 minutes sent about 61 showtime requests each (at
  most about 79), a few every five minutes, without a refusal;
* catalogue runs that sent 21 or more within a minute were refused, those
  that sent 18 were not; three monitors that sent about 21 within ten
  minutes were refused on 14 December, for a day.

So it is requests close together that are refused. :data:`LIMITS` stays at
or under what was answered: 18 in any ten minutes, 36 in any thirty. This is
our own caution, not a limit BookMyShow has published.

The monitoring worker and the catalogue sync beside it share one ledger file
on the runner. The worker carries it over to the next one (:func:`resume`,
:func:`hand_on`), so a new runner is not a new allowance.

Monitors come first: the worker writes down when its next checks fall due
(:func:`expect`), and the sync, like a monitor's extra reads, may only send
what leaves room for them (:func:`spare`).

The ledger never makes a request possible that the shared cooldown holds; it
only holds more. It is off outside GitHub Actions. An unreadable ledger holds
(fail closed). City-listing requests are not counted (:func:`uncounted`).
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Iterable, Iterator, Sequence

#: (window, showtime requests that may be sent within it).
LIMITS = ((timedelta(minutes=10), 18), (timedelta(minutes=30), 36))
#: The most that can be sent at one time, so the most one read may take.
CAP = min(n for _, n in LIMITS)
#: How far ahead the monitors' next checks are planned.
HORIZON = max(w for w, _ in LIMITS)
#: Requests of every window a monitor's extra reads leave to the sync.
KEPT_FOR_SYNC = 6
#: Look again after this when it is not known when a request is free.
RECHECK = timedelta(minutes=5)
#: How long the sync waits for the worker to say what its monitors need.
RESERVE_WAIT_S = 60.0
#: ...and then for the monitors to leave it :data:`KEPT_FOR_SYNC` requests.
SYNC_WAIT_S = 720.0
#: ``TICKETRADAR_ALLOWANCE_LEDGER`` (or, in Actions, a file in RUNNER_TEMP); "off" for none.
LEDGER_ENV = "TICKETRADAR_ALLOWANCE_LEDGER"
#: How long a runner's ledger is worth taking over: a whole segment and more.
KEPT = timedelta(minutes=90)
#: Requests a runner that ended without saying is taken to have sent. With 18
#: that it may really have sent, the 8 left make 26 in ten minutes; 27 were
#: answered (see above and docs/ARCHITECTURE_RECOVERY_REPORT.md).
UNKNOWN = 10
#: The worker document that carries the ledger to the next runner.
DOC = "bookmyshow_allowance"

MONITOR, SYNC, OTHER = "monitor", "sync", "other"

#: ``(when, requests)``
Load = Sequence[tuple[datetime, int]]

_local = threading.local()


def _path() -> Path | None:
    explicit = os.environ.get(LEDGER_ENV)
    if explicit:
        return None if explicit == "off" else Path(explicit)
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return None
    runner = os.environ.get("RUNNER_TEMP")
    return Path(runner) / "ticketradar-allowance.json" if runner else None


@contextlib.contextmanager
def uncounted() -> Iterator[None]:
    """City-listing requests made in this block (on this thread) are not
    showtime requests. Everything not marked is counted."""
    before = getattr(_local, "uncounted", False)
    _local.uncounted = True
    try:
        yield
    finally:
        _local.uncounted = before


@contextlib.contextmanager
def counted_at(at: datetime) -> Iterator[None]:
    """Requests made in this block (on this thread) count as sent at ``at``,
    the time of their check, not some seconds later. Checks every five
    minutes would otherwise seem to be seven in thirty minutes."""
    before = getattr(_local, "at", None)
    _local.at = at
    try:
        yield
    finally:
        _local.at = before


# ── the arithmetic ────────────────────────────────────────────────────────
def spare(sent: Iterable[datetime], ahead: Load, now: datetime, *, kept: int = 0) -> int:
    """Requests that may be sent now so that no window exceeds its limit,
    neither now nor when the checks in ``ahead`` are made. ``kept``: leave
    this many of every window unused."""
    sent = [t for t in sent if t > now - HORIZON]
    ahead = [(max(t, now), n) for t, n in ahead]
    room = CAP
    for window, limit in LIMITS:
        limit -= kept
        for moment in {now, *(t for t, _ in ahead if t < now + window)}:
            used = sum(t > moment - window for t in sent)
            used += sum(n for t, n in ahead if moment - window < t <= moment)
            room = min(room, limit - used)
    return max(0, room)


def _free_at(sent: Iterable[datetime], now: datetime, wanted: int) -> datetime:
    """When ``wanted`` requests may be sent, if nothing else is sent first."""
    sent = sorted(t for t in sent if t > now - HORIZON)
    ready = now
    for window, limit in LIMITS:
        over = sum(t > now - window for t in sent) + min(wanted, limit) - limit
        if over > 0:
            ready = max(ready, [t for t in sent if t > now - window][over - 1] + window)
    return ready


# ── the ledger ────────────────────────────────────────────────────────────
def _new() -> dict:
    return {"sent": [], "ahead": None, "events": {}}


def _parse(raw) -> dict:
    """The ledger as stored, checked; ValueError or TypeError when damaged."""
    if not isinstance(raw, dict) or not isinstance(raw.get("sent"), list) or not isinstance(raw.get("events"), dict):
        raise ValueError("not an allowance ledger")
    sent = [(datetime.fromisoformat(t), str(who)) for t, who in raw["sent"]]
    ahead = raw.get("ahead")
    if ahead is not None:
        ahead = [(datetime.fromisoformat(t), int(n)) for t, n in ahead]
    if any(t.tzinfo is None for t, _ in [*sent, *(ahead or [])]):
        raise ValueError("a time has no zone")
    if not all(isinstance(r, dict) for r in raw["events"].values()):
        raise ValueError("the events read are not records")
    return {"sent": sent, "ahead": ahead, "events": raw["events"]}


def _dump(led: dict, now: datetime) -> str:
    return json.dumps({
        "sent": [[t.isoformat(), who] for t, who in led["sent"] if t > now - HORIZON],
        "ahead": None if led["ahead"] is None else [[t.isoformat(), n] for t, n in led["ahead"]],
        "events": led["events"]})


def _update(now: datetime, change: Callable[[dict], bool]) -> dict | None:
    """Apply ``change`` under the ledger's lock; stored when it returns True.
    None: no ledger here (not a runner)."""
    from config import filelock

    path = _path()
    if path is None:
        return None
    with filelock.locked(path):
        try:
            led = _parse(json.loads(path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            led = _new()
        if change(led):
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(_dump(led, now), encoding="utf-8")
            os.replace(tmp, path)
        return led


def _times(led: dict) -> list[datetime]:
    return [t for t, _ in led["sent"]]


def _room(led: dict, role: str, now: datetime) -> int:
    return spare(_times(led), (led["ahead"] or []) if role == SYNC else [], now)


def spend(role: str, now: datetime) -> tuple[datetime, str] | None:
    """Take one showtime request (None), or ``(until, reason)`` it is held."""
    if getattr(_local, "uncounted", False):
        return None
    held: list[tuple[datetime, str]] = []
    at = getattr(_local, "at", None)
    if at is not None and timedelta(0) <= now - at < timedelta(minutes=2):
        now = at

    def change(led: dict) -> bool:
        if _room(led, role, now) > 0:
            led["sent"].append((now, role))
            return True
        until = _free_at(_times(led), now, 1)
        held.append((until, "waiting for the request limit") if until > now else
                    (now + timedelta(minutes=1), "the request limit is kept for the running monitors"))
        return False

    try:
        _update(now, change)
    except Exception as exc:  # noqa: BLE001 - unknown spending is unsafe
        return now + RECHECK, f"the request allowance could not be read ({type(exc).__name__})"
    return held[0] if held else None


def _read(now: datetime) -> dict | None:
    return _update(now, lambda _led: False)


def left(now: datetime) -> int | None:
    """Showtime requests a check may send now (None: no ledger). A read that
    needs more is not begun: what its first requests answered would be lost."""
    try:
        led = _read(now)
    except Exception:  # noqa: BLE001 - spend() would hold every request
        return 0
    return None if led is None else _room(led, MONITOR, now)


def extra(ahead: Load, now: datetime, *, kept: int = 0) -> int:
    """Showtime requests a check may add now without delaying ``ahead``."""
    try:
        led = _read(now)
    except Exception:  # noqa: BLE001 - spend() would hold every request
        return 0
    return CAP if led is None else spare(_times(led), ahead, now, kept=kept)


def free_at(wanted: int, now: datetime) -> datetime:
    """When a check that needs ``wanted`` requests can be made."""
    try:
        led = _read(now)
    except Exception:  # noqa: BLE001 - spend() would hold every request
        return now + RECHECK
    return now if led is None else _free_at(_times(led), now, wanted)


def expect(ahead: Callable[[dict], Load], now: datetime) -> None:
    """The monitors' checks to come, said again on every tick, so that what
    is kept for one that stops, ends or waits is released. ``ahead`` gets the
    events read so far (:func:`events`)."""
    def change(led: dict) -> bool:
        try:
            told = list(ahead(led["events"]))
        except Exception as exc:  # noqa: BLE001 - an unknown need is not a need of nothing
            print(f"::warning::the monitors' next requests could not be counted ({type(exc).__name__}); "
                  "the whole allowance is kept for them", flush=True)
            told = [(now + timedelta(minutes=m), CAP) for m in range(0, 30, 10)]
        if led["ahead"] == told:
            return False
        led["ahead"] = told
        return True

    try:
        _update(now, change)
    except Exception as exc:  # noqa: BLE001 - spend() holds on the same failure
        print(f"::warning::the request allowance could not be written ({type(exc).__name__})", flush=True)


def room_for_sync(now: datetime, *, sleeper: Callable[[float], None] = time.sleep) -> int | None:
    """Showtime requests the sync may send now (None: no ledger). Waits a
    little for the worker's first word on what its monitors need, and for a
    moment at which they leave it enough to be worth starting."""
    waited = 0.0
    while True:
        try:
            led = _read(now + timedelta(seconds=waited))
        except Exception:  # noqa: BLE001 - spend() would hold every request
            return 0
        if led is None:
            return None
        room = _room(led, SYNC, now + timedelta(seconds=waited))
        silent = led["ahead"] is None
        if waited >= (RESERVE_WAIT_S if silent else SYNC_WAIT_S) or not silent and room >= KEPT_FOR_SYNC:
            return room
        sleeper(5.0)
        waited += 5.0


def events(now: datetime) -> dict[str, dict] | None:
    """What each film's events held when last read (``reads.learn``). None:
    no ledger, so nothing is known."""
    try:
        led = _read(now)
    except Exception:  # noqa: BLE001 - spend() would hold every request
        return None
    return None if led is None else led["events"]


def note_events(key: str, record: dict, now: datetime) -> None:
    """Keep one film's record for the later checks. Lost when it cannot be
    written: the next check then reads every event again."""
    def change(led: dict) -> bool:
        led["events"][key] = record
        return True

    try:
        _update(now, change)
    except Exception as exc:  # noqa: BLE001 - spend() holds on the same failure
        print(f"::warning::the events read could not be recorded ({type(exc).__name__})", flush=True)


# ── from one runner to the next ───────────────────────────────────────────
def hand_on(store, now: datetime, *, last: bool = False) -> None:
    """Save the ledger for the next runner. ``last``: nothing on this runner
    can send any more, so the ledger is complete. Never raises."""
    path = _path()
    if path is None or not path.exists():
        return                              # nothing was counted here
    try:
        led = _read(now)
        if led is not None:
            store.save_worker_doc(DOC, {"at": now.isoformat(), "complete": last, "ledger": _dump(led, now)})
    except Exception as exc:  # noqa: BLE001 - the next runner then allows for what it cannot know
        print(f"::warning::the request allowance was not handed on ({type(exc).__name__})", flush=True)


def complete() -> None:
    """The job's last word on what it sent (``tools/bms_requests.py``)."""
    from config.timezone import now_ist
    from monitor.state import worker_store

    hand_on(worker_store(), now_ist(), last=True)


def resume(store, now: datetime) -> None:
    """Take over the last runner's ledger, if it is recent. When that runner
    ended without completing it (cancelled, killed) or it cannot be read,
    :data:`UNKNOWN` requests more are taken to have been sent just now. This
    runner's own is stored at once, incomplete, in case it ends the same way.
    Never raises."""
    if _path() is None:
        return
    before, unknown = _new(), 0
    try:
        doc = store.load_worker_doc(DOC)
        if doc and timedelta(0) <= now - datetime.fromisoformat(doc["at"]) < KEPT:
            unknown = 0 if doc.get("complete") is True else UNKNOWN
            before = _parse(json.loads(doc["ledger"]))
    except Exception as exc:  # noqa: BLE001
        unknown = UNKNOWN
        print(f"::warning::the last run's request allowance could not be read ({type(exc).__name__})", flush=True)
    if unknown:
        print(f"[allowance] the last runner did not say all it sent; {unknown} requests are allowed for", flush=True)

    def change(led: dict) -> bool:
        led["sent"] = sorted([*(Counter(led["sent"]) | Counter(before["sent"])).elements(), *[(now, OTHER)] * unknown])
        led["events"] = {**before["events"], **led["events"]}
        return True

    try:
        led = _update(now, change)
        store.save_worker_doc(DOC, {"at": now.isoformat(), "complete": False, "ledger": _dump(led, now)})
    except Exception as exc:  # noqa: BLE001 - as after a runner that said nothing
        print(f"::warning::the request allowance was not stored ({type(exc).__name__})", flush=True)

