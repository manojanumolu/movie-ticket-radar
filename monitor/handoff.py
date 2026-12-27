"""One answer, used by everybody it answers.

BookMyShow is asked for one event on one date. Within one tick of the worker
(:class:`Tick`) two watches of a film whose dates overlap share the dates they
have in common. It ends with the tick, and an answer older than
:data:`SAME_TICK` is not used, so a watch is never judged by an old one.

The worker also keeps the newest list of the city's films it asked for
(:func:`keep_listing`) in the runner's temporary folder: its next listing is
timed by it. Public listings only; lost with the runner, it is asked again.

The catalogue's sync runs on another runner and has no part in this.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from config.timezone import now_ist, parse_iso, to_iso
from monitor import metrics

#: ``TICKETRADAR_ANSWERS`` (or, in Actions, a folder in RUNNER_TEMP); "off" for none.
FOLDER_ENV = "TICKETRADAR_ANSWERS"
#: An answer is this tick's own for so long.
SAME_TICK = timedelta(minutes=2)
#: A list of the city's films that needs no newer one before this.
LISTING_FOR = timedelta(hours=1)
#: The oldest list anybody looks at.
KEPT = timedelta(hours=3)

_NAME = re.compile(r"[A-Za-z0-9_-]{1,40}")


def folder() -> Path | None:
    explicit = os.environ.get(FOLDER_ENV)
    if explicit:
        return None if explicit == "off" else Path(explicit)
    runner = os.environ.get("RUNNER_TEMP")
    if os.environ.get("GITHUB_ACTIONS") != "true" or not runner:
        return None
    return Path(runner) / "ticketradar-answers"


class Tick:
    """The answers of one worker tick. The adapter asks it before BookMyShow
    and tells it what it was answered (``BookMyShowProvider.tick``).

    Every answer carries its version's own list of the dates on sale. A date
    that list leaves out is not on sale, whichever date was asked: BookMyShow
    would answer for another day, with the same list. So a watch on three
    dates of an unreleased film needs one request, not three."""

    def __init__(self) -> None:
        self._held: dict[tuple[str, str], dict[str, tuple[datetime, dict[str, Any], frozenset[str] | None]]] = {}
        self.saved = 0

    def _find(self, region: str, event: str, date: str) -> dict[str, Any] | None:
        now, answers = now_ist(), self._held.get((region, event), {})
        held = {d: a for d, a in answers.items() if timedelta(0) <= now - a[0] <= SAME_TICK}
        if date in held:
            return held[date][1]
        for _, payload, on_sale in held.values():
            if date and on_sale is not None and date not in on_sale:
                # The list, without the other day's shows.
                return {**payload, "data": {**payload["data"], "showtimeWidgets": []}}
        return None

    def get(self, region: str, event: str, date: str) -> dict[str, Any] | None:
        payload = self._find(region, event, date)
        if payload is not None:
            self.saved += 1
            metrics.add("reused_by_watches" if date in self._held[(region, event)] else "reused_dates")
        return payload

    def has(self, region: str, event: str, date: str) -> bool:
        return self._find(region, event, date) is not None

    def put(self, region: str, event: str, date: str, payload: dict[str, Any],
            on_sale: frozenset[str] | None = None) -> None:
        """``on_sale``: the dates its list names as on sale; None: it has no list."""
        self._held.setdefault((region, event), {})[date] = (now_ist(), payload, on_sale)


def _write(name: str, content: dict[str, Any], at: datetime) -> None:
    """Best effort: an answer that is not passed on is asked for again."""
    where = folder()
    if where is None:
        return
    try:
        where.mkdir(parents=True, exist_ok=True)
        tmp = where / f"{name}.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(content), encoding="utf-8")
        os.utime(tmp, (at.timestamp(), at.timestamp()))        # its age, without opening it
        os.replace(tmp, where / f"{name}.json")
    except (OSError, TypeError, ValueError) as exc:
        print(f"::warning::the list of films was not kept ({type(exc).__name__})", flush=True)


def _read(path: Path) -> tuple[datetime, dict[str, Any]] | None:
    """``(when, content)``, or None when it is damaged or from the future."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        at = parse_iso(raw.get("at"))
    except (OSError, ValueError, AttributeError):
        return None
    return (at, raw) if at is not None and at.tzinfo is not None and at <= now_ist() + timedelta(minutes=1) else None


def keep_listing(region: str, movies: list, dimensions: dict[str, str] | None, at: datetime) -> None:
    from dataclasses import asdict

    if movies and _NAME.fullmatch(region):
        _write(f"city-{region}", {"at": to_iso(at), "movies": [asdict(m) for m in movies], "dimensions": dimensions or {}}, at)


def listing(region: str, within: timedelta = LISTING_FOR) -> tuple[datetime, list, dict[str, str]] | None:
    """The city's films as somebody on this runner last listed them."""
    from monitor.models import MovieRef

    where = folder()
    read = _read(where / f"city-{region}.json") if where is not None and _NAME.fullmatch(region) else None
    if read is None or now_ist() - read[0] > within:
        return None
    try:
        movies = [MovieRef(**m) for m in read[1]["movies"]]
        dimensions = {str(k): str(v) for k, v in read[1]["dimensions"].items()}
    except (KeyError, TypeError, AttributeError):
        return None
    return (read[0], movies, dimensions) if movies else None


__all__ = ["FOLDER_ENV", "KEPT", "LISTING_FOR", "SAME_TICK", "Tick", "folder", "keep_listing", "listing"]
