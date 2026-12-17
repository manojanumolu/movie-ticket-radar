"""Run one unchanged BookMyShow entry point as the worker's request runner
does — a separate process, in the runner's worktree — for
``tests/test_bms_requests.py`` and ``tests/test_rate_limit_emulator.py``.

Only two things differ from production: BookMyShow is an in-memory answer
(never the network), and the shared gate's store is the test's (the local
JSON store in a directory every process of the test shares, or the Firestore
emulator). Everything else — ``ratelimit.require``, the adapter, the gate,
the catalogue writes — is the production code, run from the worktree.

Usage: python bms_request_child.py <store-kind> <store-where> <script.json> <log> <entry> [args...]

``script.json``: {"statuses": [429, ...]} — the HTTP status of each
BookMyShow request in turn (then 200). Every request sent is appended to
``log`` (one line each), so the parent counts what actually left.
"""

from __future__ import annotations

import json
import os
import runpy
import sys
from pathlib import Path


def main() -> None:
    kind, where, script, log, entry, *args = sys.argv[1:]
    worktree = Path.cwd()
    sys.path.insert(0, str(worktree))
    from tests import rate_limit_procs

    statuses = list(json.loads(Path(script).read_text(encoding="utf-8")).get("statuses", []))
    if kind == "json":
        # Only the shared gate's record moves to the shared directory; the
        # catalogue files stay this worktree's own (their paths are fixed at import).
        import config.store as store

        catalogue_files = {k: getattr(store, k) for k in dir(store) if k.endswith("_FILE")}
        rate_limit_procs._use_store("json", where)
        for k, v in catalogue_files.items():
            setattr(store, k, v)
    elif kind == "down":
        # The shared store cannot be reached at all (Firestore unavailable).
        from monitor import state

        def unavailable():
            raise ConnectionError("Firestore unavailable")

        rate_limit_procs._use_store("json", where)
        state.worker_store = unavailable
    else:
        rate_limit_procs._use_store(kind, where)

    from tests.conftest import FakeResponse, build_payload
    from tests.test_expedited_dolby_discovery import listing

    class BookMyShow:
        def get(self, url, headers=None, params=None, timeout=None, **_kw):
            with open(log, "a", encoding="utf-8") as fh:
                fh.write(f"{os.getpid()} {(params or {}).get('eventCode', 'listing')}\n")
            status = statuses.pop(0) if statuses else 200
            if status == 429:
                resp = FakeResponse(429)
                resp.headers = {"Retry-After": "600"}
                return resp
            if status != 200:
                return FakeResponse(status)
            return FakeResponse(200, build_payload([]) if (params or {}).get("eventCode") else listing(dolby=False))

    import platforms.bookmyshow as bms
    import requests

    fake = BookMyShow()
    bms.build_session = lambda *a, **k: fake
    import platforms
    platforms._PROVIDERS["bookmyshow"] = bms.BookMyShowProvider(session=fake)
    requests.get = BookMyShow().get
    requests.Session = lambda *a, **k: BookMyShow()
    try:  # the diagnostics' impersonating stack, when installed: never the network
        from curl_cffi import requests as creq

        creq.Session = lambda *a, **k: BookMyShow()
        creq.get = BookMyShow().get
    except ImportError:
        pass
    sys.argv = [entry, *args]
    runpy.run_path(str(worktree / entry), run_name="__main__")


if __name__ == "__main__":
    main()
