"""One operation of the real ``config.store`` in its own process, for
``tests/test_read_through_processes.py``. Usage:

    python tests/_store_child.py <data-root> <op> [json-arg]

``<data-root>/data`` is the data directory; GitHub is ``fake_github_fs``
(its root and switches come from the environment). Ops:

* ``write <json>`` — write ``{"name": …, "payload": …, "mirror": bool}``
* ``sync`` — one forced read-through
* ``publish <name>`` — publish one file
* ``crash-after-marker <json>`` — a write that dies after recording itself
  as pending, before the data file is replaced
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import fake_github_fs  # noqa: E402

sys.modules["github"] = fake_github_fs

from config import store  # noqa: E402

root = Path(sys.argv[1])
op = sys.argv[2]
arg = json.loads(sys.argv[3]) if len(sys.argv) > 3 and sys.argv[3].startswith("{") else (
    sys.argv[3] if len(sys.argv) > 3 else None)
store.REPO_ROOT = root
store.DATA_DIR = root / "data"
store.running_in_actions = lambda: False
store.github_token = lambda: "fixture-token"
store._mirror_broken = False

if op == "write":
    store.write_json(store.DATA_DIR / arg["name"], arg["payload"], mirror=arg.get("mirror", True))
elif op == "crash-after-marker":
    real = store._replace
    target = store.DATA_DIR / arg["name"]

    def replace(tmp, path):
        if Path(path) == target:
            os._exit(9)                                   # marker written; data never replaced
        return real(tmp, path)
    store._replace = replace
    store.write_json(target, arg["payload"], mirror=False)
elif op == "locked-write":
    # As the JSON store does: write while holding the data lock (re-entrant),
    # publication deferred until the lock is released.
    from config import filelock

    target = store.DATA_DIR / arg["name"]
    with filelock.locked(target):
        store.write_json(target, arg["payload"], mirror=True)
        print("wrote-under-lock", flush=True)
    store.flush_deferred_publications()
elif op == "fail-data-write":
    real = store._replace
    target = store.DATA_DIR / arg["name"]

    def replace(tmp, path):
        if Path(path) == target:
            raise OSError(28, "No space left on device")
        return real(tmp, path)
    store._replace = replace
    try:
        store.write_json(target, arg["payload"], mirror=False)
    except OSError:
        print("write-failed")
elif op == "fail-marker-write":
    def broken(path, marker):
        raise OSError(28, "No space left on device")
    store._write_marker = broken
    try:
        store.write_json(store.DATA_DIR / arg["name"], arg["payload"], mirror=False)
    except OSError:
        print("write-failed")
elif op == "publish-short-timeout":
    import functools

    from config import filelock

    filelock.locked = functools.partial(filelock.locked, timeout=0.5)
    try:
        print(store.publish_status(store.DATA_DIR / arg, f"chore: update {arg}"))
    except filelock.LockTimeout:
        print("lock-timeout")
elif op == "sync":
    print("synced" if store.sync_from_github(force=True) else "not-synced")
elif op == "publish":
    status = store.publish_status(store.DATA_DIR / arg, f"chore: update {arg}")
    print({"published": "published", "nothing-pending": "published"}.get(status, status if status == "inconsistent"
                                                                          else "pending"))
else:
    raise SystemExit(f"unknown op {op}")
