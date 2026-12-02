"""Is a catalogue sync due? Used by the "due" job of catalogue-sync.yml.

Prints ``due=true`` or ``due=false`` (a GitHub Actions step output) and the
reason on stderr. A manual dispatch is always due. Anything else — the
segment-driven trigger, or the fallback cron, which GitHub may deliver hours
late — is due only when the newest recorded city sync (``sync.<city>.at`` in
the catalogue file) is at least ``MIN_GAP`` old, or when there is none or it
cannot be read. So one slot never syncs twice, and an unreadable file never
stops the sync.

Standard library only: the job runs it before any dependency is installed.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

#: The slots are six hours apart; five leaves room for a slot's run to start
#: late in its hour while still refusing a second sync for the same slot.
MIN_GAP = timedelta(hours=5)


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


def is_due(path: Path, event: str, now: datetime | None = None) -> tuple[bool, str]:
    if event == "workflow_dispatch":
        return True, "manual dispatch"
    last = last_sync(path)
    if last is None:
        return True, "no readable previous sync"
    age = (now or datetime.now(timezone.utc)) - last
    if age >= MIN_GAP:
        return True, f"last sync {age} ago"
    return False, f"last sync only {age} ago (< {MIN_GAP}); this slot is already synced"


def main(argv: list[str]) -> int:
    path, event = Path(argv[1]), argv[2] if len(argv) > 2 else ""
    due, why = is_due(path, event)
    print(f"[catalogue] event={event or '?'}: {'due' if due else 'not due'} — {why}", file=sys.stderr)
    print(f"due={'true' if due else 'false'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
