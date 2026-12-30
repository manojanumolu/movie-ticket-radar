"""One worker tick in a brand-new process, for tests/test_discovery_emulator.py.

Not a test module (pytest does not collect it). A test starts it with
``subprocess`` to prove that pending discovery work written by one worker
invocation is found and applied by the next — a different process sharing
nothing with the first but what production shares between segments: the
Firestore project (here the loopback emulator) and the data directory.

Input: the ``RADAR_TEST_INVOCATION`` environment variable, JSON
``{"data_dir", "at", "dolby"}`` plus optional fault injection for this
process (``fail_for``, ``fail_get_times``, ``fail_pending_writes``) and an optional
``smtp_protocol`` switch that delivers through the scripted SMTP transport.
Output: one JSON line on stdout.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main() -> int:
    args = json.loads(os.environ["RADAR_TEST_INVOCATION"])
    data = Path(args["data_dir"])

    from config import firestore as fs
    from config import store

    for attr, name in {"MONITORS_FILE": "monitors.json", "STATE_FILE": "state.json",
                       "CATALOGUE_FILE": "catalogue.json", "HISTORY_FILE": "history.json",
                       "SETTINGS_FILE": "settings.json", "DISCOVERY_FILE": "discovery.json"}.items():
        setattr(store, attr, data / name)
    store.DATA_DIR = data
    store.push_to_github = lambda *a, **k: False

    from monitor import checker, policy
    from monitor import state as state_mod

    state_mod.MONITORS_FILE = data / "monitors.json"
    state_mod.STATE_FILE = data / "state.json"
    state_mod.SETTINGS_FILE = data / "settings.json"
    policy.set_identity_resolver(policy.LOCAL)
    fs._sleep = lambda _s: None

    from _pytest.monkeypatch import MonkeyPatch

    from tests.test_discovery_emulator import PROJECT, Emulator
    from tests.test_expedited_dolby_discovery import BookMyShow

    service = Emulator()
    service.fail_for = set(args.get("fail_for", []))
    service.fail_get_times = dict(args.get("fail_get_times", {}))
    service.fail_pending_writes = bool(args.get("fail_pending_writes"))
    worker = state_mod._FirestoreStore(fs.FirestoreClient(PROJECT, lambda: "owner", transport=service), uid=None)
    state_mod._backend = lambda: worker
    from platforms import access

    access.CITY_LIST_VERIFIED = True        # how the list is read stays tested (tests/test_city_list_off.py)
    access.CITY_LIST_NOT_BY = ()
    access.CATALOGUE_MAY_ASK = True
    bms = BookMyShow(MonkeyPatch())
    if args.get("dolby"):
        bms.publish_dolby()

    sent: list[str] = []
    smtp = None
    notifier = lambda monitor, change: sent.append(change.kind.value)
    if args.get("smtp_protocol"):
        from tests.smtp_protocol import install_smtp

        smtp = install_smtp(MonkeyPatch(), "confirmed")
        notifier = None
    report = checker.run_once(at=datetime.fromisoformat(args["at"]), mirror=False, notifier=notifier)
    print(json.dumps({
        "pid": os.getpid(),
        "checked": report.checked,
        "listed": report.discovery.listed,
        "retried": {k: [list(p) for p in v] for k, v in report.discovery.retried.items()},
        "sent": sent,
        "emails_sent": report.emails_sent,
        "smtp_commands": smtp.commands if smtp is not None else [],
        "unused_get_failures": service.fail_get_times,
    }))
    return 0


if __name__ == "__main__":
    sys.exit(main())
