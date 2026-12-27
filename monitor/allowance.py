"""How many requests may be sent to BookMyShow, and when.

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

There is one count for everybody: the worker document :data:`REQUESTS_DOC`.
Every request, a city listing or a retry included, is written there in a
transaction before it is sent (:func:`take`, called by the shared gate), at
the time it is sent. A second worker, another branch or a new runner adds to
the same count, and a runner that is killed leaves nothing to guess. When the
count cannot be read or written, nothing is sent.

An entry stays *open* until what became of the request is recorded too
(:func:`settle`). While one is open nobody else sends (:class:`UnderWay`), so
one request at a time is under way for all workers together. One left open
for :data:`IN_FLIGHT` lost its process, perhaps with a refusal in hand: the
shared gate then stops everything until the owner has looked.

Beside it, each runner keeps a small file: the plan. Monitors come first, so
the worker writes down when its next checks fall due (:func:`expect`), and the
sync, like a monitor's extra reads, may only send what leaves room for them
(:func:`spare`). The plan can hold a request; it can never allow one that the
shared count or the shared cooldown holds. It is off outside GitHub Actions.
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Iterable, Iterator, Sequence

#: (window, requests that may be sent within it).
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
#: The sync's turn (:func:`begin_turn`): how long the watches' extra reads,
#: never their checks, step aside for it, and it waits for room.
TURN_S = 1200.0
#: ...and the requests of a turn it gets even before a watch's reads of events
#: nobody has read for an hour. Without them that watch may say what it found,
#: but not "not available"; without these the catalogue would go blank.
TURN_FLOOR = 2
#: ``TICKETRADAR_ALLOWANCE_LEDGER`` (or, in Actions, a file in RUNNER_TEMP); "off" for none.
LEDGER_ENV = "TICKETRADAR_ALLOWANCE_LEDGER"
#: Beside running watches the sync takes at most half of any ten minutes and a
#: third of any thirty: a check needs more than planned the moment tickets, a new
#: version or a new watch turn up, and must not wait then, or be answered only
#: in part, for what the catalogue has just used up.
BESIDE_WATCHES = ((LIMITS[0][0], CAP // 2), (HORIZON, dict(LIMITS)[HORIZON] // 3))
#: How long a runner's ledger is worth taking over: a whole segment and more.
KEPT = timedelta(minutes=90)
#: The worker document that carries what each film's events held to the next runner.
DOC = "bookmyshow_allowance"
#: The worker document with every request sent of late: the one shared count.
REQUESTS_DOC = "bookmyshow_requests"
#: A request reaches BookMyShow a moment after it is counted, not always the
#: same moment: the shared count looks back this much further.
MARGIN = timedelta(seconds=5)
#: A request whose outcome is not recorded after this long has lost its
#: process: connecting and reading take 20 seconds each at most.
IN_FLIGHT = timedelta(minutes=3)

MONITOR, SYNC, OTHER = "monitor", "sync", "other"
#: Why a request waits when the limit is reached.
SPENT = "waiting for the request limit"
#: ...and when what is left belongs to the running watches' next checks.
KEPT_FOR_CHECKS = "the request limit is kept for the running monitors"

#: ``(when, requests)``
Load = Sequence[tuple[datetime, int]]

_local = threading.local()


class UnderWay(Exception):
    """Somebody's request (``token``, since ``since``) has no recorded outcome."""

    def __init__(self, token: str, since: datetime):
        super().__init__(f"another request is under way since {since.isoformat()}")
        self.token, self.since = token, since


def _path() -> Path | None:
    explicit = os.environ.get(LEDGER_ENV)
    if explicit:
        return None if explicit == "off" else Path(explicit)
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return None
    runner = os.environ.get("RUNNER_TEMP")
    return Path(runner) / "ticketradar-allowance.json" if runner else None


@contextlib.contextmanager
def counted_at(at: datetime) -> Iterator[None]:
    """Requests made in this block (on this thread) are planned as sent at
    ``at``, the time of their check, not some seconds later. Checks every five
    minutes would otherwise seem to be seven in thirty minutes. Only the plan:
    the shared count has the time each was really sent, and a request that is
    some seconds early for it waits (``SharedGate``)."""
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
    return {"sent": [], "ahead": None, "events": {}, "turn": None}


def _parse(raw) -> dict:
    """The ledger as stored, checked; ValueError or TypeError when damaged."""
    if not isinstance(raw, dict) or not isinstance(raw.get("sent"), list) or not isinstance(raw.get("events"), dict):
        raise ValueError("not an allowance ledger")
    sent = [(datetime.fromisoformat(t), str(who)) for t, who in raw["sent"]]
    ahead = raw.get("ahead")
    if ahead is not None:
        ahead = [(datetime.fromisoformat(t), int(n)) for t, n in ahead]
    turn = raw.get("turn")
    turn = datetime.fromisoformat(turn) if turn is not None else None
    if any(t.tzinfo is None for t, _ in [*sent, *(ahead or []), *([(turn, 0)] if turn else [])]):
        raise ValueError("a time has no zone")
    if not all(isinstance(r, dict) for r in raw["events"].values()):
        raise ValueError("the events read are not records")
    return {"sent": sent, "ahead": ahead, "events": raw["events"], "turn": turn}


def _dump(led: dict, now: datetime) -> str:
    return json.dumps({
        "sent": [[t.isoformat(), who] for t, who in led["sent"] if t > now - HORIZON],
        "ahead": None if led["ahead"] is None else [[t.isoformat(), n] for t, n in led["ahead"]],
        "events": led["events"], "turn": led["turn"].isoformat() if led["turn"] else None})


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
    if role != SYNC:
        return spare(_times(led), [], now)
    if not led["ahead"]:
        return spare(_times(led), [], now)
    had = [t for t, who in led["sent"] if who == SYNC]
    share = min(most - sum(t > now - window for t in had) for window, most in BESIDE_WATCHES)
    return max(0, min(share, spare(_times(led), led["ahead"], now)))


def _planned(now: datetime) -> datetime:
    at = getattr(_local, "at", None)
    return at if at is not None and timedelta(0) <= now - at < timedelta(minutes=2) else now


def spend(role: str, now: datetime, take: Callable[[datetime], datetime | None] | None = None,
          ) -> tuple[datetime, str] | None:
    """Take one request (None), or ``(until, reason)`` it is held. ``take``
    enters it in the shared count, or says when there will be room there."""
    held: list[tuple[datetime, str]] = []
    at = _planned(now)

    def shared() -> bool:
        until = take(at) if take is not None else None
        if until is not None:
            held.append((until, SPENT))
        return until is None

    def change(led: dict) -> bool:
        if _room(led, role, at) > 0:
            if shared():
                led["sent"].append((at, role))
            return not held
        until = _free_at(_times(led), at, 1)
        held.append((until, SPENT) if until > at else
                    (at + timedelta(minutes=1), KEPT_FOR_CHECKS))
        return False

    try:
        if _update(at, change) is None:
            shared()                                # no plan here: the shared count alone
    except UnderWay:
        raise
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
    """Showtime requests a check may add now without delaying ``ahead``.
    ``kept``: requests to leave to the sync; with any, the read is one that
    can wait, and waits while the sync has its turn. One that cannot
    (``kept`` 0) waits only for the first :data:`TURN_FLOOR` of a turn."""
    try:
        led = _read(now)
    except Exception:  # noqa: BLE001 - spend() would hold every request
        return 0
    if led is not None and led["turn"] is not None and now < led["turn"] <= now + timedelta(seconds=TURN_S):
        began = led["turn"] - timedelta(seconds=TURN_S)
        if kept or sum(who == SYNC and t >= began for t, who in led["sent"]) < TURN_FLOOR:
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


def begin_turn(now: datetime) -> datetime | None:
    """The sync has something to read. Beside large films the watches' extra
    reads, every ten minutes, took nearly all that their checks left, and the
    catalogue went stale. Now they leave it to the sync for its turn, and go
    on afterwards. Returns when the turn is over; None: no ledger."""
    return _set_turn(now, now + timedelta(seconds=TURN_S))


def end_turn(now: datetime) -> None:
    _set_turn(now, None)


def _set_turn(now: datetime, until: datetime | None) -> datetime | None:
    def change(led: dict) -> bool:
        led["turn"] = until
        return True

    try:
        return until if _update(now, change) is not None else None
    except Exception:  # noqa: BLE001 - only the plan; without a turn the sync takes what is left
        return None


def room_for_sync(now: datetime, *, sleeper: Callable[[float], None] = time.sleep,
                  worth: int = KEPT_FOR_SYNC) -> int | None:
    """Showtime requests the sync may send now (None: no ledger). Waits a
    little for the worker's first word on what its monitors need, and for a
    moment at which they leave it enough to be worth starting (``worth``)."""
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
        if waited >= (RESERVE_WAIT_S if silent else SYNC_WAIT_S) or not silent and room >= worth:
            return room
        sleeper(5.0)
        waited += 5.0


def watched(now: datetime) -> bool:
    """Are there watches on this runner? Yes when it is not known."""
    try:
        led = _read(now)
    except Exception:  # noqa: BLE001 - spend() would hold every request
        return True
    return led is None or led["ahead"] is None or bool(led["ahead"])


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


# ── the shared count ──────────────────────────────────────────────────────
@dataclass(frozen=True)
class Request:
    at: datetime                # when it was sent
    planned: datetime           # the time of the check it belongs to
    by: str
    open: str = ""              # its token, until its outcome is recorded


def _parse_requests(raw) -> list[Request]:
    """The requests of late; raises when damaged. Never written: none sent."""
    if raw is None:
        return []
    if not isinstance(raw, dict) or not isinstance(raw.get("sent"), list):
        raise ValueError("not a count of requests")
    out = [Request(datetime.fromisoformat(r["at"]), datetime.fromisoformat(r["for"]), str(r["by"]),
                   r.get("open", "")) for r in raw["sent"]]
    if any(r.at.tzinfo is None or r.planned.tzinfo is None for r in out):
        raise ValueError("a time has no zone")
    if not all(isinstance(r.open, str) for r in out):
        raise ValueError("a request is neither open nor closed")
    return out


def _dump_requests(sent: Iterable[Request]) -> dict:
    return {"sent": [{"at": r.at.isoformat(), "for": r.planned.isoformat(), "by": r.by,
                      **({"open": r.open} if r.open else {})} for r in sent]}


def take(store, role: str, now: datetime, planned: datetime, token: str = "") -> datetime | None:
    """Count one request sent ``now``, in the store's own transaction (None),
    or say when one may be sent. With a ``token`` it is open until
    :func:`settle`. Raises :class:`UnderWay` while another is open, and
    something else when the count cannot be read, is damaged or cannot be
    written: the caller then sends nothing."""
    full: list[datetime] = []

    def change(raw):
        full.clear()                                # applied again when another process wrote first
        sent = _parse_requests(raw)
        for r in sent:
            if r.open and r.open == token:
                return None                         # this very entry: its answer was lost, not its write
            if r.open:
                raise UnderWay(r.open, r.at)
        times = sorted(r.at for r in sent)
        for window, limit in LIMITS:
            close = [t for t in times if t > now - window - MARGIN]
            if len(close) >= limit:
                full.append(close[len(close) - limit] + window + MARGIN)
        if full:
            return None
        recent = [r for r in sent if r.at > now - HORIZON - MARGIN]
        return _dump_requests([*recent, Request(now, planned, role, token)])

    store.update_worker_doc(REQUESTS_DOC, change)
    return max(full) if full else None


def settle(store, token: str) -> None:
    """The outcome of the request ``token`` is known, and recorded where it
    matters. It stays counted. Raises when that cannot be written."""
    def change(raw):
        sent = _parse_requests(raw)
        if not any(r.open == token for r in sent):
            return None
        return _dump_requests(replace(r, open="") if r.open == token else r for r in sent)

    store.update_worker_doc(REQUESTS_DOC, change)


def adopt(store, now: datetime) -> None:
    """Plan with what everybody really sent, not only this runner."""
    sent = [(r.planned, r.by) for r in _parse_requests(store.load_worker_doc_strict(REQUESTS_DOC))]

    def change(led: dict) -> bool:
        led["sent"] = sent
        return True

    _update(now, change)


# ── from one runner to the next ───────────────────────────────────────────
def hand_on(store, now: datetime) -> None:
    """Save what each film's events held for the next runner. Never raises."""
    path = _path()
    if path is None or not path.exists():
        return                              # nothing was read here
    try:
        led = _read(now)
        if led is not None:
            store.save_worker_doc(DOC, {"at": now.isoformat(), "ledger": _dump(led, now)})
    except Exception as exc:  # noqa: BLE001 - the next runner then reads every event again
        print(f"::warning::what was read was not handed on ({type(exc).__name__})", flush=True)


def resume(store, now: datetime) -> None:
    """Begin with what everybody sent of late, and with what the last runner
    knew of the events, if that is recent. Never raises."""
    if _path() is None:
        return
    before: dict = {}
    try:
        doc = store.load_worker_doc(DOC)
        if doc and timedelta(0) <= now - datetime.fromisoformat(doc["at"]) < KEPT:
            before = _parse(json.loads(doc["ledger"]))["events"]
    except Exception as exc:  # noqa: BLE001
        print(f"::warning::what the last run read could not be taken over ({type(exc).__name__})", flush=True)

    def change(led: dict) -> bool:
        led["events"] = {**before, **led["events"]}
        return True

    try:
        _update(now, change)
        adopt(store, now)
    except Exception as exc:  # noqa: BLE001 - the gate holds every request on the same failure
        print(f"::warning::the requests sent of late could not be read ({type(exc).__name__})", flush=True)
