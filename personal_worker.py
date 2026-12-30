"""Run one bounded personal worker segment without Git or hosted handovers."""
import argparse
import os
from pathlib import Path

from config.filelock import LockTimeout, locked
from monitor import ratelimit, state, worker


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--authorized", action="store_true", help="confirm operator and provider approval")
    parser.add_argument("--minutes", type=int, default=60)
    parser.add_argument("--control-id", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if not args.authorized or os.environ.get("GITHUB_ACTIONS") or not 1 <= args.minutes <= 1440:
        parser.error("Personal machine only. Requires --authorized and 1 to 1440 minutes.")
    if state.backend_name() != "firestore":
        parser.error("Configured Firestore worker required. JSON fallback refused.")
    try:
        with locked(Path.home() / ".ticket-radar-personal-worker", timeout=0.1):
            try:
                ratelimit.require("personal worker")
            except SystemExit as held:
                return held.code or 3
            options = {}
            if args.control_id:
                from tools.personal_control import stop_requested
                options["should_stop"] = lambda: stop_requested(args.control_id)
            result = worker.run_loop(max_minutes=args.minutes, use_git=False, chain=False, **options)
            print(result.summary())
            if result.failed_ticks or result.stopped_reason in ("segment error", "store refused the worker"):
                return 1
            if result.stopped_reason == "local stop requested":
                return 0
            if not result.checks:
                print("No checks completed. No availability confirmed.")
                return 3
            return int(any(r.failed or r.email_errors for r in result.reports))
    except LockTimeout:
        print("Worker lock unavailable. No second worker started.")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
