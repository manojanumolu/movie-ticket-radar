"""One permitted, bounded local catalogue pass followed by atomic publication.

Schedule separately from monitoring after provider and deployment approval.
No GitHub Actions runner or Git push is needed for publication.
"""

import argparse
import json
import os
from pathlib import Path

from config.filelock import LockTimeout, locked
from monitor import ratelimit
from monitor.catalogue import sync_region
from tools.catalogue_publish import publish_current, require_remote_baseline

CHECKPOINT = Path(__file__).resolve().parent / ".personal" / "catalogue-baseline.json"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--authorized", action="store_true")
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args(argv)
    if not args.authorized or not args.publish or os.environ.get("GITHUB_ACTIONS"):
        parser.error("Personal host only; --authorized and --publish required")
    if os.environ.get("TICKETRADAR_PUBLISH_ENABLED") != "1":
        parser.error("TICKETRADAR_PUBLISH_ENABLED=1 required")
    if not os.environ.get("TICKETRADAR_PUBLISH_TOKEN"):
        parser.error("TICKETRADAR_PUBLISH_TOKEN required")
    try:
        with locked(Path.home() / ".ticket-radar-personal-catalogue", timeout=0.1):
            baseline = require_remote_baseline(checkpoint=CHECKPOINT)
            CHECKPOINT.parent.mkdir(exist_ok=True)
            pending = CHECKPOINT.with_suffix(".tmp")
            pending.write_text(json.dumps(baseline), encoding="utf-8")
            pending.replace(CHECKPOINT)
            try:
                ratelimit.require("personal catalogue")
            except SystemExit as held:
                return held.code or 3
            result = sync_region("hyderabad", "bookmyshow", mirror=False, incremental=True)
            if not result.get("complete"):
                print("Catalogue incomplete; hosted copy retained")
                return 3
            commit = publish_current(expected_remote=baseline)
            CHECKPOINT.unlink(missing_ok=True)
            print(f"Catalogue published at {commit}")
            return 0
    except LockTimeout:
        print("Catalogue lock unavailable. No second sync started.")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
