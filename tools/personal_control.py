"""Personal worker control. Only start --authorized can launch a connected pass."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

from config.filelock import LockTimeout, locked

ROOT = Path(__file__).resolve().parents[1]
CONTROL = ROOT / ".personal"
OWNER = CONTROL / "owner"
STOP = CONTROL / "stop"


def stop_requested(token):
    return not OWNER.exists() or OWNER.read_text().strip() != token or STOP.exists()


def serve(token, minutes, preview):
    try:
        with locked(OWNER, timeout=0.1):
            STOP.unlink(missing_ok=True)
            OWNER.write_text(token)
            try:
                if preview:
                    end = time.monotonic() + minutes * 60
                    while not stop_requested(token) and time.monotonic() < end:
                        time.sleep(0.25)
                    return 0
                import personal_worker
                return personal_worker.main(["--authorized", "--minutes", str(minutes), "--control-id", token])
            finally:
                OWNER.unlink(missing_ok=True)
    except LockTimeout:
        return 2


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["start", "preview", "stop", "status"])
    parser.add_argument("--authorized", action="store_true")
    parser.add_argument("--minutes", type=int, default=60)
    args = parser.parse_args(argv)
    live = args.action == "start"
    if live and (not args.authorized or os.getenv("GITHUB_ACTIONS")):
        parser.error("Live start requires --authorized on a personal host.")
    if not 1 <= args.minutes <= 1440:
        parser.error("Select 1 to 1440 minutes.")
    CONTROL.mkdir(exist_ok=True)
    try:
        with locked(OWNER, timeout=0.1):
            if args.action in ("stop", "status"):
                print("Stopped")
                return 0
    except LockTimeout:
        if args.action == "stop":
            STOP.touch()
            print("Stop requested. Current check may finish first.")
        else:
            print("Running or starting. Provider health unconfirmed.")
        return 0 if args.action in ("status", "stop") else 2

    token = ("live-" if live else "preview-") + uuid.uuid4().hex
    code = "from tools.personal_control import serve; import sys; sys.exit(serve(sys.argv[1], int(sys.argv[2]), sys.argv[1].startswith('preview-')))"
    with (CONTROL / "worker.log").open("ab") as log:
        process = subprocess.Popen([sys.executable, "-u", "-c", code, token, str(args.minutes)], cwd=ROOT,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                                   stdin=subprocess.DEVNULL, stdout=log, stderr=log)
    for _ in range(200):
        if process.poll() is not None:
            print("Worker exited. Inspect .personal/worker.log.")
            return process.returncode
        if OWNER.exists() and OWNER.read_text().strip() == token:
            print(f"Started {args.action}, PID {process.pid}. Check .personal/worker.log for collection results.")
            return 0
        time.sleep(0.1)
    STOP.touch()
    print("Startup unconfirmed. Stop requested.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
