"""Is a catalogue sync due? Used by the "due" job of catalogue-sync.yml.

Prints ``due=true`` or ``due=false`` (a GitHub Actions step output) and the
reason on stderr. A manual dispatch is always due. Anything else — one of
the cron's opportunities, which GitHub may deliver hours late or not at all,
or a monitor segment's dispatch — is due when both hold:

* the newest *completed* city sync (``sync.<city>.at`` with a status other
  than ERROR or BLOCKED) is older than the start of the current slot (the
  latest odd UTC hour), and
* the newest attempt of any outcome is at least ``MIN_GAP`` old.

A sync that read all it might send while more of the catalogue is due is not
the end of its pass: the next worker run goes on with it, ``UNFINISHED_GAP``
later. Otherwise one slot never syncs twice; a late cron run that synced the previous slot
does not take the next slot's sync away; a slot whose attempt failed (the
listing refused, say) is tried again at its next opportunity, not before an
hour has passed; and a missing or unreadable file never stops the sync.

Standard library only: the job runs it before any dependency is installed.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

#: The twelve two-hour slots start at these UTC hours (catalogue-sync.yml's cron and
#: monitor/worker.py's CATALOGUE_HOURS).
SLOT_HOURS = tuple(range(1, 24, 2))      # twelve two-hour slots: 01, 03, … 23 UTC

#: Never two BookMyShow reads back to back: a previous slot's cron run that
#: GitHub delivered just before this slot already left the data fresh. Under
#: an hour, so a slot's second opportunity (an hour after its first) can
#: still retry a failed first attempt, and a recovery read at a slot's second
#: opportunity does not push the next slot off its first.
MIN_GAP = timedelta(minutes=45)


#: ...but a sync that merely found no more room beside the running monitors
#: goes on in the next worker run. A run is 50 minutes and a sync may take 20
#: of them: with the gap above every third run had none, and those are the
#: times the catalogue needs it most. The request limits hold all the same.
UNFINISHED_GAP = timedelta(minutes=25)
#: ...unless the monitors left it next to nothing: with fewer requests than this
#: they need the limit themselves, and it does not come back so soon.
STARVED = 4


#: Statuses of an attempt that read nothing: it does not complete its slot.
FAILED = frozenset({"ERROR", "BLOCKED"})
#: monitor.catalogue.RATE_LIMIT_COOLDOWN: after BookMyShow refused a sync,
#: the next run inside this window would read only the listing — no use.
RATE_LIMIT_COOLDOWN = timedelta(hours=2)


def completed(record: dict) -> bool:
    """Did this attempt complete its slot? Not when it failed, and not when
    it recorded itself ``incomplete`` (interrupted, refused, failed or
    partly read details — what it read is kept, the rest is still owed).
    An older record without ``outcome`` that read no detail while films
    waited is incomplete too."""
    if str(record.get("status", "")) in FAILED:
        return False
    outcome = record.get("outcome")
    if outcome is not None:
        return outcome == "complete"
    if record.get("status") == "PARTIAL" and not record.get("details_refreshed") \
            and (record.get("details_waiting") or record.get("details_overdue")):
        return False
    return True


def sync_times(path: Path) -> tuple[datetime | None, datetime | None]:
    """(newest completed sync, newest attempt) over the file's
    ``sync.<city>`` records; None where there is none or it cannot be read."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, None
    done, tried = [], []
    for record in (data.get("sync") or {}).values() if isinstance(data, dict) else ():
        try:
            at = datetime.fromisoformat(str(record.get("at")))
        except (AttributeError, TypeError, ValueError):
            continue
        if at.tzinfo is None:
            continue
        tried.append(at)
        if completed(record):
            done.append(at)
    return (max(done) if done else None), (max(tried) if tried else None)


def _ran_out_of_room(path: Path) -> bool:
    """Did every city's newest attempt read what it could and end for want of
    room (``outcome_why``), not because BookMyShow failed or refused?"""
    try:
        records = list((json.loads(path.read_text(encoding="utf-8")).get("sync") or {}).values())
        if any(type(r.get("requests_sent")) is int and r["requests_sent"] < STARVED for r in records):
            return False
        return any(r.get("outcome_why") == "no room" for r in records) and all(
            completed(r) or r.get("outcome_why") == "no room" for r in records)
    except (OSError, ValueError, AttributeError):
        return False


def _behind(path: Path) -> bool:
    """Did a city's newest sync do all it might send, with more still due? One
    run cannot read the whole catalogue: a pass goes on in the next worker
    run, not in the next slot, or six hours become a day."""
    try:
        records = (json.loads(path.read_text(encoding="utf-8")).get("sync") or {}).values()
        return any(r.get("outcome") == "complete" and type(r.get("parts_waiting")) is int
                   and r["parts_waiting"] > 0 for r in records)
    except (OSError, ValueError, AttributeError):
        return False


def cooldown_until(path: Path) -> datetime | None:
    """The end of the latest catalogue cooldown after a BookMyShow refusal
    (``sync.<city>.rate_limited_at`` + RATE_LIMIT_COOLDOWN), or None."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    ends = []
    for record in (data.get("sync") or {}).values() if isinstance(data, dict) else ():
        try:
            at = datetime.fromisoformat(str(record.get("rate_limited_at")))
        except (AttributeError, TypeError, ValueError):
            continue
        if at.tzinfo is not None:
            ends.append(at + RATE_LIMIT_COOLDOWN)
    return max(ends) if ends else None


def last_sync(path: Path) -> datetime | None:
    """The newest completed ``sync.<city>.at`` in the catalogue file, or None."""
    return sync_times(path)[0]


def slot_start(now: datetime) -> datetime:
    """The start of the slot ``now`` is in: the latest whole SLOT_HOURS hour
    (UTC) at or before it."""
    at = now.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    while at.hour not in SLOT_HOURS:
        at -= timedelta(hours=1)
    return at


def is_due(path: Path, event: str, now: datetime | None = None) -> tuple[bool, str]:
    if event == "workflow_dispatch":
        return True, "manual dispatch"
    done, tried = sync_times(path)
    now = now or datetime.now(timezone.utc)
    start = slot_start(now)
    behind = _behind(path)
    if done is not None and done >= start and not behind:
        return False, (f"last sync {now - done} ago, inside the slot that began {start:%H:%M}Z; "
                       "this slot is already synced")
    gap = UNFINISHED_GAP if behind or _ran_out_of_room(path) else MIN_GAP
    if tried is not None and now - tried < gap:
        return False, f"last attempt only {now - tried} ago (< {gap}); not reading BookMyShow again yet"
    cooled = cooldown_until(path)
    if cooled is not None and now < cooled:
        return False, (f"BookMyShow refused a sync; its cooldown runs to {cooled.astimezone(timezone.utc):%H:%M}Z, "
                       "and a run before then would read nothing but the listing")
    if done is None:
        return True, "no readable completed sync"
    if done >= start:
        return True, f"last sync {now - done} ago left part of the catalogue due; this run goes on with it"
    return True, f"last sync {now - done} ago, before the slot that began {start:%H:%M}Z"


def main(argv: list[str]) -> int:
    path, event = Path(argv[1]), argv[2] if len(argv) > 2 else ""
    due, why = is_due(path, event)
    print(f"[catalogue] event={event or '?'}: {'due' if due else 'not due'} — {why}", file=sys.stderr)
    print(f"due={'true' if due else 'false'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
