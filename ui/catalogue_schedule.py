"""When the next automatic catalogue sync is expected — for display only.

Nothing here schedules, dispatches or decides anything. It reads the two
things that do:

* the crons of ``.github/workflows/catalogue-sync.yml`` (each six-hour slot
  has several opportunities: the first is the slot's *scheduled* run, the
  rest are *recovery* opportunities for when GitHub drops or delays it), and
* the due rule of ``tools/catalogue_due.py``, applied to the catalogue's own
  ``sync`` records: an opportunity syncs only if no completed sync is
  recorded in its slot yet and the last attempt is at least ``MIN_GAP`` old.

So the time shown is the first opportunity that would actually sync if
GitHub delivers it — an opportunity whose slot already synced is never shown
as "next". GitHub may still run it late or not at all, and while a ticket
monitor runs, its worker may start the sync earlier in a slot's first hour.
Both are said in words, never as a promised time.
"""

from __future__ import annotations

import importlib.util
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from types import ModuleType
from typing import Any, Iterable

from config.timezone import to_ist

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "catalogue-sync.yml"
DUE_TOOL = ROOT / "tools" / "catalogue_due.py"

#: ``cron: "M H[,H…] * * *"`` — the only shape the catalogue workflow uses.
CRON_RE = re.compile(r'cron:\s*"(\d{1,2})\s+(\d{1,2}(?:,\d{1,2})*)\s+\*\s+\*\s+\*"')


@lru_cache(maxsize=1)
def due_rule() -> ModuleType:
    """The workflow's own due rule, loaded from its file (it is a script, not
    a package), so this display can never drift from what the workflow does."""
    spec = importlib.util.spec_from_file_location("catalogue_due_for_display", DUE_TOOL)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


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


def sync_times(records: Any) -> tuple[datetime | None, datetime | None]:
    """(newest completed sync, newest attempt) over the catalogue's ``sync``
    records — the same reading as ``tools/catalogue_due.sync_times``."""
    failed = due_rule().FAILED
    done, tried = [], []
    for record in (records or {}).values() if isinstance(records, dict) else ():
        if not isinstance(record, dict):
            continue
        try:
            at = datetime.fromisoformat(str(record.get("at")))
        except (TypeError, ValueError):
            continue
        if at.tzinfo is None:
            continue
        tried.append(at)
        if str(record.get("status", "")) not in failed:
            done.append(at)
    return (max(done) if done else None), (max(tried) if tried else None)


def would_sync(at: datetime, done: datetime | None, tried: datetime | None) -> bool:
    """Would a scheduled run at ``at`` sync, with the records as they are?"""
    rule = due_rule()
    if done is not None and done >= rule.slot_start(at):
        return False
    return tried is None or at - tried >= rule.MIN_GAP


@dataclass(frozen=True)
class NextSync:
    at: datetime                      # the first opportunity that would sync (UTC)
    recovery: bool                    # True: not its slot's first opportunity
    missed: tuple[datetime, ...]      # its slot's earlier opportunities that passed without a sync
    scheduled: datetime               # the next slot-first opportunity that would sync
    recovery_next: tuple[datetime, ...]  # recovery opportunities after ``at`` in its slot
    last_success: datetime | None
    worker_window: tuple[datetime, datetime] | None  # a slot's first hour, if still ahead or under way


def next_sync(records: Any, now: datetime,
              crons: Iterable[tuple[int, tuple[int, ...]]] | None = None) -> NextSync | None:
    crons = tuple(workflow_crons() if crons is None else crons)
    if not crons:
        return None
    rule = due_rule()
    now = now.astimezone(timezone.utc)
    done, tried = sync_times(records)
    ahead = opportunities(crons, rule.slot_start(now), now + timedelta(days=2))

    def slot_firsts(times):
        firsts = {}
        for t in times:
            firsts.setdefault(rule.slot_start(t), t)
        return firsts

    firsts = slot_firsts(ahead)
    upcoming = [t for t in ahead if t > now]
    target = next((t for t in upcoming if would_sync(t, done, tried)), None)
    if target is None:
        return None
    slot = rule.slot_start(target)
    in_slot = [t for t in ahead if rule.slot_start(t) == slot]
    scheduled = next((t for t in upcoming if firsts.get(rule.slot_start(t)) == t and would_sync(t, done, tried)),
                     target)
    # The worker dispatches only from a segment ending in a slot's first hour
    # (monitor/worker.py, CATALOGUE_HOURS): relevant while that hour is ahead
    # or under way for the slot that would sync.
    hour_end = slot + timedelta(hours=1)
    window = (max(slot, now), hour_end) if now < hour_end else None
    return NextSync(
        at=target,
        recovery=target != firsts[slot],
        missed=tuple(t for t in in_slot if t < target and t <= now),
        scheduled=scheduled,
        recovery_next=tuple(t for t in in_slot if t > target),
        last_success=done,
        worker_window=window,
    )


# ── words ──────────────────────────────────────────────────────────────────
def clock(at: datetime, now: datetime) -> str:
    """'6:47 PM IST', with the date when it is not today in India:
    '6:47 AM IST, Sat 5 Dec'."""
    local, today = to_ist(at), to_ist(now)
    text = f"{local.strftime('%I:%M %p').lstrip('0')} IST"
    if local.date() != today.date():
        text += f", {local.strftime('%a')} {local.day} {local.strftime('%b')}"
    return text


def short(at: datetime, now: datetime) -> str:
    return clock(at, now).replace(" IST", "", 1) if to_ist(at).date() == to_ist(now).date() else clock(at, now)


def lines(info: NextSync | None, now: datetime) -> list[tuple[str, str]]:
    """(kind, text) for ``components.status_line``, in order."""
    if info is None:
        return [("info", "Next catalogue sync: not available — the schedule could not be read here.")]
    # An opportunity, never a promise: GitHub may run it late or not at all
    # (4 Dec: it created none of the 07 UTC slot's three runs).
    out = [("wait", f"Next catalogue sync: {clock(info.at, now)} — "
                    f"{'recovery' if info.recovery else 'scheduled'} opportunity, not a guaranteed time")]
    if info.recovery:
        missed = ", ".join(short(t, now) for t in info.missed) or "earlier"
        out.append(("info", f"Next recovery opportunity: {clock(info.at, now)} — this slot's scheduled run "
                            f"({missed}) has not synced"
                    + (f"; another recovery at {', '.join(short(t, now) for t in info.recovery_next)}"
                       if info.recovery_next else "") + "."))
        out.append(("info", f"Next scheduled opportunity: {clock(info.scheduled, now)} (the following slot)."))
    else:
        out.append(("info", f"Next scheduled opportunity: {clock(info.at, now)}"
                    + (f" · recovery if GitHub misses it: {', '.join(short(t, now) for t in info.recovery_next)}"
                       if info.recovery_next else "") + "."))
    if info.worker_window is not None:
        start, end = info.worker_window
        out.append(("info", f"While a ticket monitor is running, its worker can also start this sync when a "
                            f"monitor segment ends between {short(start, now)} and {short(end, now)} — "
                            "the exact time isn't fixed."))
    out.append(("ok" if info.last_success else "info",
                f"Last successful catalogue sync: {clock(info.last_success, now)}" if info.last_success
                else "Last successful catalogue sync: none recorded yet."))
    out.append(("info", "Every six hours, on GitHub's scheduler, which can run late or skip a run — "
                        "this is separate from ticket-monitor checks."))
    return out


__all__ = ["NextSync", "clock", "lines", "next_sync", "opportunities", "read_crons", "sync_times",
           "workflow_crons", "would_sync"]
