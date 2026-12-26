"""One answer, used by everybody it answers.

BookMyShow is asked for one event on one date. That is what a watch asks, and
it is what the catalogue's sync asks. So an answer is passed on, never asked
for twice:

* **within one tick** (:class:`Tick`): two watches of a film whose dates
  overlap share the dates they have in common. It ends with the tick, and an
  answer older than :data:`SAME_TICK` is not used, so a watch is never judged
  by an old one;
* **from the watches to the catalogue** (:func:`keep`, :func:`kept`): the
  runner keeps the newest answer of every event and date its checks read, and
  the newest list of the city's films. The sync takes them in before it sends
  anything (``monitor.catalogue``), each with the time it was read. Nothing is
  made younger by being passed on.

Only whole, valid answers get here: what failed, was refused or was a block
page is no answer. Nothing here sends a request, and nothing here can allow
one. The files lie in the runner's temporary folder and hold public listings
only. Lost with the runner, they are read again, that is all.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from config.timezone import now_ist, parse_iso, to_iso
from monitor import metrics

#: ``TICKETRADAR_ANSWERS`` (or, in Actions, a folder in RUNNER_TEMP); "off" for none.
FOLDER_ENV = "TICKETRADAR_ANSWERS"
#: An answer is this tick's own for so long.
SAME_TICK = timedelta(minutes=2)
#: The city's films, listed for the watches or by the sync this recently, are
#: not listed again for the sync. The watches ask for a younger list.
LISTING_FOR = timedelta(hours=1)
#: What is older is no news to the catalogue, and is deleted.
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

    def __init__(self, *, pass_on: bool = True) -> None:
        self._held: dict[tuple[str, str], dict[str, tuple[datetime, dict[str, Any], frozenset[str] | None]]] = {}
        self._pass_on = pass_on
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
        at = now_ist()
        self._held.setdefault((region, event), {})[date] = (at, payload, on_sale)
        if self._pass_on:
            keep(region, event, date, payload, at)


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
        print(f"::warning::an answer was not kept for the catalogue ({type(exc).__name__})", flush=True)


def _read(path: Path) -> tuple[datetime, dict[str, Any]] | None:
    """``(when, content)``, or None when it is damaged or from the future."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        at = parse_iso(raw.get("at"))
    except (OSError, ValueError, AttributeError):
        return None
    return (at, raw) if at is not None and at.tzinfo is not None and at <= now_ist() + timedelta(minutes=1) else None


def keep(region: str, event: str, date: str, payload: dict[str, Any], at: datetime) -> None:
    if all(_NAME.fullmatch(x) for x in (region, event, date or "first")):
        _write(f"show-{region}-{event}-{date or 'first'}",
               {"at": to_iso(at), "region": region, "event": event, "date": date, "payload": payload}, at)


def kept(region: str, after: datetime | None = None) -> Iterator[tuple[datetime, str, str, dict[str, Any]]]:
    """``(read at, event, date, payload)`` of the kept answers for a city, the
    oldest first; only those read since ``after`` when it is given."""
    where = folder()
    if where is None or not where.is_dir():
        return
    found = []
    for path in where.glob("show-*.json"):
        try:
            if after is not None and path.stat().st_mtime < after.timestamp():
                continue
        except OSError:
            continue
        read = _read(path)
        if read is None or now_ist() - read[0] > KEPT:
            path.unlink(missing_ok=True)
            continue
        at, raw = read
        if raw.get("region") == region and isinstance(raw.get("payload"), dict) and all(
                isinstance(raw.get(k), str) for k in ("event", "date")):
            found.append((at, raw["event"], raw["date"], raw["payload"]))
    yield from sorted(found, key=lambda f: f[:3])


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


__all__ = ["FOLDER_ENV", "KEPT", "LISTING_FOR", "SAME_TICK", "Tick", "folder", "keep", "keep_listing", "kept", "listing"]
