"""One runner's allowance of BookMyShow showtime requests.

Measured from the worker's own logs (Dec 2026): BookMyShow answers about 20
showtime requests from one runner, refuses the next with ``Retry-After:
86400``, and that pause stops every monitor for a day. The city listing is
not part of that count: it was answered on runners whose showtime requests
were being refused. The monitoring segment and the catalogue sync share a
runner, so neither can keep under the limit alone; this ledger is what they
share.

* **Cap.** At most :data:`CAP` showtime requests per runner. The gate
  (``monitor.ratelimit``) spends one per request and holds the rest: nothing
  is sent, monitors stay due, and no refusal is provoked.
* **Monitors first.** The worker records what its running monitors need for
  the segment (:func:`reserve`, counted by ``monitor.reads``); the sync may
  use only what that leaves. When they need more than the cap, it may use
  only what no combination of their whole reads could: three reads of 5
  leave 3 requests that a fourth cannot be made with.
* **Pace.** When monitors need more than the cap, their checks are spread
  over the segment (:func:`pace`) instead of being spent early and followed
  by a long gap. Monitors that fit keep their exact interval. Requests made
  once per runner (``reads.aimed``) are set aside first, or the checks after
  them would wait until the rest of the segment had made up for them.

The ledger never makes a request possible that the shared cooldown holds; it
only holds more. It lives beside the gate's spool in ``RUNNER_TEMP``, so it
is off outside GitHub Actions. An unreadable ledger holds (fail closed).
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Iterator, Sequence

#: Showtime requests one runner may send: two under the 20 BookMyShow answers.
CAP = 18
#: The segment the allowance is spread over (``run_monitor.py --max-minutes``).
WINDOW = timedelta(minutes=50)
#: When the allowance is spent: hold, and look again after this. The segment
#: still runs to its normal end; it is never cut short to reach a new runner.
RECHECK = timedelta(minutes=5)
#: How long the sync waits for the worker to say what its monitors need.
RESERVE_WAIT_S = 60.0
#: ``TICKETRADAR_ALLOWANCE_LEDGER`` (or, in Actions, a file in RUNNER_TEMP); "off" for none.
LEDGER_ENV = "TICKETRADAR_ALLOWANCE_LEDGER"

MONITOR, SYNC, OTHER = "monitor", "sync", "other"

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


def _load(path: Path, now: datetime) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"started": now.isoformat(), "spent": {}, "needed": None}
    if not isinstance(raw, dict) or not isinstance(raw.get("spent"), dict):
        raise ValueError("not an allowance ledger")
    if not all(type(n) is int and n >= 0 for n in raw["spent"].values()):
        raise ValueError("a spent count is not a count")
    if raw.get("needed") is not None and type(raw["needed"]) is not int:
        raise ValueError("the monitors' need is not a count")
    if raw.get("kept") is not None and type(raw["kept"]) is not int:
        raise ValueError("what is kept for the monitors is not a count")
    if datetime.fromisoformat(raw["started"]).tzinfo is None:
        raise ValueError("the start has no time zone")
    if not all(isinstance(r, dict) for r in _dict(raw.get("events", {})).values()):
        raise ValueError("the events read are not records")
    return raw


def _dict(value) -> dict:
    if not isinstance(value, dict):
        raise ValueError("not a record")
    return value


def _update(now: datetime, change: Callable[[dict], bool]) -> dict | None:
    """Apply ``change`` under the ledger's lock; stored when it returns True.
    None: no ledger here (not a runner)."""
    from config import filelock

    path = _path()
    if path is None:
        return None
    with filelock.locked(path):
        led = _load(path, now)
        if change(led):
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(led), encoding="utf-8")
            os.replace(tmp, path)
        return led


def _room(led: dict, role: str) -> int:
    room = CAP - sum(led["spent"].values())
    if role == SYNC:
        others = sum(n for who, n in led["spent"].items() if who != MONITOR)
        kept = led["needed"] if led.get("kept") is None else led["kept"]
        room = min(room, CAP - (kept or 0) - others)
    return max(0, room)


def spend(role: str, now: datetime) -> str:
    """Take one showtime request, or return why it is held (``""``: taken)."""
    if getattr(_local, "uncounted", False):
        return ""
    taken = [False]

    def change(led: dict) -> bool:
        if _room(led, role) <= 0:
            return False
        led["spent"][role] = led["spent"].get(role, 0) + 1
        taken[0] = True
        return True

    try:
        led = _update(now, change)
    except Exception as exc:  # noqa: BLE001 - unknown spending is unsafe
        return f"this runner's request allowance could not be read ({type(exc).__name__})"
    if led is None or taken[0]:
        return ""
    if role == SYNC and sum(led["spent"].values()) < CAP:
        return "the rest of this runner's request allowance is kept for the running monitors"
    return f"this runner's allowance of {CAP} showtime requests is used"


def most(reads: Sequence[Sequence[int]], room: int) -> int:
    """The most requests any choice of these reads could take of ``room``;
    each is made whole, in one of its sizes, or not at all."""
    sums = {0}
    for sizes in reads:
        sums |= {s + n for s in sums for n in sizes if s + n <= room}
    return max(sums)


def reserve(needed: int | Callable[[datetime], int | Sequence[Sequence[int]]], now: datetime) -> None:
    """What the running monitors need of this runner, in requests: a number,
    or a function of the segment's end giving what they *still* need — what
    they have already sent is added — as a number or as the sizes of each
    read (``reads.segment_reads``). Said again on every tick, so requests
    kept for a monitor that stops, ends or waits are released."""
    def change(led: dict) -> bool:
        kept = None
        if callable(needed):
            since = led.setdefault("monitors_since", now.isoformat())
            try:
                sent, room = led["spent"].get(MONITOR, 0), max(0, CAP - sum(led["spent"].values()))
                still = needed(datetime.fromisoformat(since) + WINDOW)
                if isinstance(still, int):
                    total = sent + still
                else:
                    total = sent + sum(sizes[0] for sizes in still)
                    if total - sent > room:
                        kept = sent + most(still, room)
            except Exception as exc:  # noqa: BLE001 - an unknown need is not a need of nothing
                print(f"::warning::the monitors' requests could not be counted ({type(exc).__name__}); "
                      "the whole allowance is kept for them", flush=True)
                total = max(CAP, led.get("needed") or 0)
        else:
            total = needed
        if (led.get("needed"), led.get("kept")) == (total, kept):
            return False
        led["needed"], led["kept"] = total, kept
        return True

    try:
        _update(now, change)
    except Exception as exc:  # noqa: BLE001 - spend() holds on the same failure
        print(f"::warning::this runner's request allowance could not be written ({type(exc).__name__})", flush=True)


def room_for_sync(now: datetime, *, sleeper: Callable[[float], None] = time.sleep) -> int | None:
    """Showtime requests the sync may still send here (None: no ledger).
    Waits briefly for the worker's first word on what its monitors need."""
    waited = 0.0
    while True:
        try:
            led = _update(now, lambda _led: False)
        except Exception:  # noqa: BLE001 - spend() would hold every request
            return 0
        if led is None:
            return None
        if led.get("needed") is not None or waited >= RESERVE_WAIT_S:
            return _room(led, SYNC)
        sleeper(5.0)
        waited += 5.0


def left(now: datetime) -> int | None:
    """Showtime requests a monitor's read may still send here (None: no
    ledger). A read that needs more is not begun: the gate would refuse its
    last requests, and what the first ones answered would be thrown away."""
    try:
        led = _update(now, lambda _led: False)
    except Exception:  # noqa: BLE001 - spend() would hold every request
        return 0
    return None if led is None else _room(led, MONITOR)


def events(now: datetime) -> dict[str, dict] | None:
    """Which events of each film this runner has read, and what they held
    (``reads.learn``). None: no ledger, so nothing is known."""
    try:
        led = _update(now, lambda _led: False)
    except Exception:  # noqa: BLE001 - spend() would hold every request
        return None
    return None if led is None else led.get("events", {})


def note_events(key: str, record: dict, now: datetime) -> None:
    """Keep one film's record for the later reads of this runner. Lost when
    it cannot be written: the next check then reads every event again."""
    def change(led: dict) -> bool:
        led.setdefault("events", {})[key] = record
        return True

    try:
        _update(now, change)
    except Exception as exc:  # noqa: BLE001 - spend() holds on the same failure
        print(f"::warning::the events read could not be recorded ({type(exc).__name__})", flush=True)


def _over(led: dict) -> tuple[int, int, bool]:
    """The monitors' requests so far, their share, and: do they need more?"""
    used = led["spent"].get(MONITOR, 0)
    share = CAP - (sum(led["spent"].values()) - used)
    return used, share, (led.get("needed") or 0) > share


def short(now: datetime) -> bool:
    """Do the monitors need more than this runner may send for them?"""
    try:
        led = _update(now, lambda _led: False)
    except Exception:  # noqa: BLE001 - spend() would hold every request
        return False
    return led is not None and _over(led)[2]


def pace(now: datetime) -> tuple[datetime, str] | None:
    """``(until, reason)`` when a monitor check must wait, else None."""
    try:
        led = _update(now, lambda _led: False)
    except Exception as exc:  # noqa: BLE001
        return now + RECHECK, f"this runner's request allowance could not be read ({type(exc).__name__})"
    if led is None:
        return None
    if _room(led, MONITOR) <= 0:
        return now + RECHECK, f"this runner's allowance of {CAP} showtime requests is used"
    used, share, over = _over(led)
    if not over:
        return None
    once = min(sum(int(r.get("once", 0)) for r in led.get("events", {}).values()), used, share - 1)
    ready = datetime.fromisoformat(led["started"]) + WINDOW * ((used - once) / (share - once))
    if now >= ready:
        return None
    return ready, f"checks are spread out to stay within {CAP} showtime requests per run"
