"""What became of requests, sent or not, on this runner.

Numbers only: no film, no theatre, no person. The worker and the sync are two
processes; each writes a file of its own beside the kept answers
(``monitor.handoff``), so nothing is locked and nothing counted twice.

A request that was not needed is never an answer: ``reused_*`` say how often
an answer that was there already was used, and nothing here counts as a check.
"""

from __future__ import annotations

import json
import os
from collections import Counter

#: name -> what it counts, as the owner's page says it.
NAMES = {
    "sent": "requests sent to BookMyShow",
    "reused_by_watches": "not sent: another watch had just read the same",
    "reused_dates": "not sent: a version's own list of dates said the date is not on sale",
    "reused_by_sync": "not sent: the catalogue used what a watch had read",
    "reused_listing": "not sent: the city had been listed already",
    "already_fresh": "not needed: read recently enough",
    "deferred": "put off for want of room under the limits",
    "blocked": "held back by a refusal, a pause or a state nobody could verify",
    "failed": "sent and not answered with data",
    "partial": "checks answered only in part",
}

_mine: Counter = Counter()
_written: Counter = Counter()


def add(name: str, n: int = 1) -> None:
    if name not in NAMES:
        raise KeyError(name)
    if n > 0:
        _mine[name] += n


def flush() -> None:
    """Write this process's counts. Best effort: they decide nothing."""
    from monitor import handoff

    where = handoff.folder()
    if where is None or _mine == _written:
        return
    try:
        where.mkdir(parents=True, exist_ok=True)
        tmp = where / f"count-{os.getpid()}.tmp"
        tmp.write_text(json.dumps(_mine), encoding="utf-8")
        os.replace(tmp, where / f"count-{os.getpid()}.json")
        _written.clear()
        _written.update(_mine)
    except OSError:
        pass


def total() -> dict[str, int]:
    """Of every process on this runner."""
    from monitor import handoff

    flush()
    where, out = handoff.folder(), Counter()
    files = list(where.glob("count-*.json")) if where is not None and where.is_dir() else []
    for path in files:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            out.update({k: v for k, v in raw.items() if k in NAMES and type(v) is int and v >= 0})
        except (OSError, ValueError, AttributeError):
            continue
    return {name: out[name] for name in NAMES} if files else {name: _mine[name] for name in NAMES}


def reset() -> None:
    _mine.clear()
    _written.clear()


def summary() -> str:
    return " ".join(f"{name}={n}" for name, n in total().items())


__all__ = ["NAMES", "add", "flush", "reset", "summary", "total"]
