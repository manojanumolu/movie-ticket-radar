"""Is a catalogue sync due? Used by the "due" job of catalogue-sync.yml.

Prints ``due=true`` or ``due=false`` (a GitHub Actions step output) and the
reason on stderr. A manual dispatch is always due. Anything else — a
segment's dispatch, or the fallback cron, which GitHub may deliver hours
late — is due when the newest recorded city sync (``sync.<city>.at`` in the
catalogue file) is older than the start of the current slot (the latest
01, 07, 13 or 19 UTC hour) and at least ``MIN_GAP`` old, or when there is
none or it cannot be read. So one slot never syncs twice; a late cron run
that synced the previous slot does not take the next slot's sync away; and
an unreadable file never stops the sync.

Standard library only: the job runs it before any dependency is installed.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

#: The four slots start at these UTC hours (catalogue-sync.yml's cron and
#: monitor/worker.py's CATALOGUE_HOURS).
SLOT_HOURS = (1, 7, 13, 19)

#: Never two BookMyShow reads back to back: a previous slot's cron run that
#: GitHub delivered just before this slot already left the data fresh.
MIN_GAP = timedelta(hours=1)


def last_sync(path: Path) -> datetime | None:
    """The newest ``sync.<city>.at`` in the catalogue file, or None."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    times = []
    for record in (data.get("sync") or {}).values() if isinstance(data, dict) else ():
        try:
            at = datetime.fromisoformat(str(record.get("at")))
        except (AttributeError, TypeError, ValueError):
            continue
        if at.tzinfo is None:
            continue
        times.append(at)
    return max(times) if times else None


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
    last = last_sync(path)
    if last is None:
        return True, "no readable previous sync"
    now = now or datetime.now(timezone.utc)
    start, age = slot_start(now), now - last
    if last >= start:
        return False, f"last sync {age} ago, inside the slot that began {start:%H:%M}Z; this slot is already synced"
    if age < MIN_GAP:
        return False, f"last sync only {age} ago (< {MIN_GAP}); the data is still fresh"
    return True, f"last sync {age} ago, before the slot that began {start:%H:%M}Z"


def main(argv: list[str]) -> int:
    path, event = Path(argv[1]), argv[2] if len(argv) > 2 else ""
    due, why = is_due(path, event)
    print(f"[catalogue] event={event or '?'}: {'due' if due else 'not due'} — {why}", file=sys.stderr)
    print(f"due={'true' if due else 'false'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
