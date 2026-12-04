"""The catalogue's hourly heartbeat — a clock that needs neither GitHub's
scheduler nor a running ticket monitor.

Why: GitHub creates few of this repository's scheduled runs (since 1 Dec
about two a day across every workflow, against the ~300 a day the crons name).
On 4 Dec it created none of the 07 UTC slot's three opportunities (07:17,
08:47, 10:37); only the monitor worker's dispatch synced that slot, and the
13:17 run came 16 min late. The worker's dispatch ends when the monitors
do. What GitHub does deliver every time is a ``workflow_dispatch``
made with the run's own ``GITHUB_TOKEN``.

How: ``catalogue-heartbeat.yml`` has one job in the ``catalogue-heartbeat``
environment, whose *wait timer* (set once in the repository's Settings →
Environments) holds it for an hour before it starts — no runner is used
while it waits. When it starts, ``tick``:

1. checks the wait really happened (the run is at least ``MIN_WAIT`` old). If
   the environment has no wait timer, the job starts at once, and the chain
   stops right here instead of looping;
2. dispatches ``catalogue-sync.yml`` with ``scheduled: true`` — its own due
   check decides, so a slot still syncs once;
3. dispatches the next heartbeat.

``seed`` (run by every catalogue run's due job) starts a heartbeat when none
is queued, waiting or running, so a broken chain restarts at the next
catalogue run of any kind.

Standard library only; every call is best-effort and never fails its job.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

HEARTBEAT = "catalogue-heartbeat.yml"
CATALOGUE = "catalogue-sync.yml"
#: The environment's wait timer is set to 60 minutes; anything under this
#: means it is not in force.
MIN_WAIT = timedelta(minutes=50)
#: A run in any of these states is the chain's next tick already.
ALIVE = ("queued", "waiting", "pending", "requested", "in_progress")

Api = Callable[[str, str, dict | None], tuple[int, Any]]


def github(token: str, repo: str) -> Api:
    def call(method: str, path: str, body: dict | None = None) -> tuple[int, Any]:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{repo}{path}", method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28"})
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read()
                return resp.status, json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            return exc.code, None
        except (urllib.error.URLError, OSError, ValueError) as exc:
            return 0, str(exc)
    return call


def dispatch(api: Api, workflow: str, inputs: dict[str, str] | None = None) -> bool:
    status, _ = api("POST", f"/actions/workflows/{workflow}/dispatches",
                    {"ref": "main", **({"inputs": inputs} if inputs else {})})
    return status == 204


def tick(api: Api, run_id: str, now: datetime | None = None) -> str:
    """One heartbeat. Returns what it did, for the log."""
    status, run = api("GET", f"/actions/runs/{run_id}", None)
    try:
        created = datetime.fromisoformat(str(run["created_at"]).replace("Z", "+00:00"))
    except (TypeError, KeyError, ValueError):
        return f"stopped: could not read this run's creation time (HTTP {status}); the next catalogue run restarts it"
    waited = (now or datetime.now(timezone.utc)) - created
    if waited < MIN_WAIT:
        return (f"stopped: this run started {waited} after it was created, under {MIN_WAIT} — the "
                "'catalogue-heartbeat' environment has no wait timer, so the chain does not continue")
    synced = dispatch(api, CATALOGUE, {"scheduled": "true"})
    nxt = dispatch(api, HEARTBEAT)
    return (f"waited {waited}; catalogue due check {'dispatched' if synced else 'NOT dispatched'}; "
            f"next heartbeat {'dispatched' if nxt else 'NOT dispatched (the next catalogue run restarts it)'}")


def seed(api: Api) -> str:
    for state in ALIVE:
        status, body = api("GET", f"/actions/workflows/{HEARTBEAT}/runs?status={state}&per_page=1", None)
        if status != 200:
            return f"not checked (HTTP {status}); left alone"
        if (body or {}).get("total_count"):
            return f"alive (a run is {state})"
    return "started" if dispatch(api, HEARTBEAT) else "could not be started"


def main(argv: list[str]) -> int:
    command = argv[1] if len(argv) > 1 else ""
    if (os.environ.get("GITHUB_REF_NAME") or "") != "main":
        print("[heartbeat] not on main: nothing to do")
        return 0
    try:
        api = github(os.environ.get("GH_TOKEN", ""), os.environ.get("GITHUB_REPOSITORY", ""))
        if command == "tick":
            print(f"[heartbeat] {tick(api, os.environ.get('GITHUB_RUN_ID', ''))}")
        elif command == "seed":
            print(f"[heartbeat] {seed(api)}")
        else:
            print(f"[heartbeat] unknown command {command!r}")
    except Exception as exc:  # noqa: BLE001 - a heartbeat never fails its job
        print(f"::warning::[heartbeat] {type(exc).__name__}: {exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
