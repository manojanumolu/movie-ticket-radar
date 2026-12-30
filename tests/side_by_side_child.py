"""One of the two workflows as a process of its own, for
``tests/test_side_by_side.py``: ``python side_by_side_child.py sync|monitor
<shared dir>``, run in that workflow's own checkout.

Production code but for three things: BookMyShow is ``tests/city.py``, the
clock moves when something sleeps, and the worker's store is local files, of
which only the record of pauses and refusals (Firestore in production) is
shared. The two wait for each other's progress at a few points, so that every
run has them working at the same time.
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path.cwd()
sys.path.insert(0, str(ROOT))


class Progress:
    """How far each process is: a number in a file."""

    def __init__(self, shared: Path):
        self.shared = shared

    def set(self, name: str, n: int) -> None:
        tmp = self.shared / f"{name}.{os.getpid()}"
        tmp.write_text(str(n), encoding="utf-8")
        os.replace(tmp, self.shared / name)

    def wait(self, name: str, n: int) -> None:
        until = time.monotonic() + 90
        while time.monotonic() < until:
            try:
                if int((self.shared / name).read_text(encoding="utf-8")) >= n:
                    return
            except (OSError, ValueError):
                pass
            time.sleep(0.02)
        raise SystemExit(f"{name} never came to {n}")


def main() -> int:
    role, shared = sys.argv[1], Path(sys.argv[2])
    from config import timezone as tz
    from monitor import checker, discovery, ratelimit, state
    from platforms.bookmyshow import BookMyShowProvider
    from tests.city import Site
    from tests.conftest import as_pages

    state._JsonStore._worker_file = lambda _self, name: shared / f"worker_runtime.{name}.local.json"
    site, progress = Site(), Progress(shared)
    now = [site.at]

    class Meta(type):
        def __instancecheck__(cls, obj):
            return isinstance(obj, datetime)

    class Virtual(datetime, metaclass=Meta):
        @classmethod
        def now(cls, zone=None):
            return now[0].astimezone(zone) if zone is not None else now[0].replace(tzinfo=None)

    tz.datetime = Virtual

    def sleep(seconds: float) -> None:
        now[0] += timedelta(seconds=seconds)

    from platforms import access

    access.CITY_LIST_VERIFIED = True        # how the list is read stays tested (tests/test_city_list_off.py)
    access.CITY_LIST_NOT_BY = ()
    access.CATALOGUE_MAY_ASK = True
    provider = BookMyShowProvider(session=as_pages(site), sleeper=sleep)
    ratelimit.install().virtual_sleep = True
    refuse_at = int(os.environ.get("REFUSE_AT", "0"))

    if role == "sync":
        import sync_catalogue
        from monitor import catalogue
        from tests.conftest import FakeResponse

        catalogue.get_provider = lambda _slug: provider

        def answer(_event, _date, _nth):
            n = len(site.asked)
            progress.set("sync", n)
            if n in (40, 120):                  # not alone: the monitor has checked meanwhile
                progress.wait("monitor", n // 20)
            if refuse_at and n == refuse_at:
                response = FakeResponse(429)
                response.headers = {"Retry-After": "86400"}
                return response
            return None
        site.answer = answer
        code = sync_catalogue.main(["--city", "hyderabad"])
        progress.set("sync", 10_000)
        return code

    from monitor import worker

    checker.get_provider = discovery.get_provider = lambda _slug: provider
    mails, ticks = [], [0]

    def tick(seconds: float) -> None:
        sleep(seconds)
        ticks[0] += 1
        progress.set("monitor", ticks[0])
        if ticks[0] == 3:
            progress.wait("sync", 60)
        if ticks[0] == 8:                       # it ends before the monitor does
            progress.wait("sync", 10_000)

    loop = worker.run_loop(max_minutes=50, poll_seconds=30, clock=tz.now_ist, sleeper=tick, use_git=True, chain=False,
                           notifier=lambda monitor, change: mails.append([monitor.id, change.kind.value]))
    progress.set("monitor", 10_000)
    pushed = worker.publish_final_state()
    (shared / "monitor.json").write_text(json.dumps({
        "mails": mails, "ticks": loop.ticks, "failed_ticks": loop.failed_ticks, "push_failures": loop.push_failures,
        "commits": loop.commits, "pushed": pushed, "asked": len(site.asked),
        "checks": [[r.at.isoformat() if getattr(r, "at", None) else "", list(r.checked)] for r in loop.reports]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
