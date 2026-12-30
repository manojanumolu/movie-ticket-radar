"""When the next automatic catalogue sync is expected — for display only.

Nothing here schedules, dispatches or decides anything. It reads the crons of
``.github/workflows/catalogue-sync.yml``: every one of them is a full sync of
its own. GitHub may run it late or not at all, which is said in words, never
as a promised time.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

from config.timezone import to_ist
from platforms import access

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "catalogue-sync.yml"

#: ``cron: "M H[,H…] * * *"`` — the only shape the catalogue workflow uses.
CRON_RE = re.compile(r'cron:\s*"(\d{1,2})\s+(\d{1,2}(?:,\d{1,2})*)\s+\*\s+\*\s+\*"')


def read_crons(text: str) -> list[tuple[int, tuple[int, ...]]]:
    """(minute, hours) for each cron line; empty when none can be read."""
    out = []
    for minute, hours in CRON_RE.findall(text or ""):
        out.append((int(minute), tuple(int(h) for h in hours.split(","))))
    return out


@lru_cache(maxsize=1)
def workflow_crons() -> tuple[tuple[int, tuple[int, ...]], ...]:
    try:
        return tuple(read_crons(WORKFLOW.read_text(encoding="utf-8")))
    except OSError:
        return ()


def opportunities(crons: Iterable[tuple[int, tuple[int, ...]]], start: datetime, end: datetime) -> list[datetime]:
    """Every cron instant (UTC) in ``[start, end)``."""
    start, end = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
    day = start.replace(hour=0, minute=0, second=0, microsecond=0)
    out = []
    while day < end:
        for minute, hours in crons:
            out += [t for t in (day.replace(hour=h, minute=minute) for h in hours) if start <= t < end]
        day += timedelta(days=1)
    return sorted(set(out))


def last_complete(records: Any) -> datetime | None:
    """When a sync last read the whole catalogue: every film, event and date."""
    found = []
    for record in (records or {}).values() if isinstance(records, dict) else ():
        if not isinstance(record, dict):
            continue
        # Only a sync that read everything writes it. "OK" in an older record
        # said that a small batch had ended.
        try:
            at = datetime.fromisoformat(str(record.get("completed_at")))
        except (TypeError, ValueError):
            continue
        if at.tzinfo is not None:
            found.append(at)
    return max(found, default=None)


@dataclass(frozen=True)
class NextSync:
    at: datetime                      # the next scheduled full sync (UTC)
    last_complete: datetime | None    # the last one that read everything


def next_sync(records: Any, now: datetime,
              crons: Iterable[tuple[int, tuple[int, ...]]] | None = None) -> NextSync | None:
    crons = tuple(workflow_crons() if crons is None else crons)
    now = now.astimezone(timezone.utc)
    ahead = [t for t in opportunities(crons, now, now + timedelta(days=2)) if t > now]
    return NextSync(ahead[0], last_complete(records)) if ahead else None


# ── words ──────────────────────────────────────────────────────────────────
def clock(at: datetime, now: datetime) -> str:
    """'6:47 PM IST', with the date when it is not today in India:
    '6:47 AM IST, Sat 5 Dec'."""
    local, today = to_ist(at), to_ist(now)
    text = f"{local.strftime('%I:%M %p').lstrip('0')} IST"
    if local.date() != today.date():
        text += f", {local.strftime('%a')} {local.day} {local.strftime('%b')}"
    return text


def lines(info: NextSync | None, now: datetime, held: str = "") -> list[tuple[str, str]]:
    """(kind, text) for ``components.status_line``, in order. ``held``: why
    BookMyShow is not being asked (``catalogue_health.held``)."""
    if info is None:
        return [("info", "Next catalogue sync: not available — the schedule could not be read here.")]
    return [
        ("info", "No catalogue sync is expected: BookMyShow refused our requests, and none is sent until the owner "
                 "allows it.") if held == "BLOCKED" else
        ("info", "No catalogue sync is expected: " + access.CATALOGUE_WAITS + ".") if not access.CATALOGUE_MAY_ASK else
        ("wait", f"Next full catalogue sync: {clock(info.at, now)}"),
        ("ok" if info.last_complete else "info",
         f"Last complete catalogue sync: {clock(info.last_complete, now)}" if info.last_complete
         else "Last complete catalogue sync: none recorded yet."),
        ("info", ("Every film is read" if access.CITY_LIST_VERIFIED else "The films known are read a few at a time,")
                 + " four times a day on GitHub's scheduler, which can run late or skip a run, "
                 "and only while the workflow is switched on there. "
                 "This is separate from ticket-monitor checks."),
    ]


__all__ = ["NextSync", "clock", "last_complete", "lines", "next_sync", "opportunities", "read_crons", "workflow_crons"]
