"""Billed Firestore operations of the dashboard, history, discovery and
command-line entry points, measured on the rule-enforcing in-memory
Firestore (``tests.test_isolation.MemoryFirestore``).

Counting: every document a query returns is one read (an empty query one),
every document GET one read, every document in a transaction's batchGet one
read; writes count committed documents. These are the units Firestore bills.
They are offline counts of what this code asks for — not production usage,
which depends on how often people open the page.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from config.timezone import now_ist, to_iso
from config import firestore as fs
from monitor import state as state_mod
from tests.test_isolation import cloud  # noqa: F401 - fixture
from tests.test_performance import _monitor

UID = "uid-capacity"


class Counter:
    """Wraps the fake service's transport and tallies billed operations."""

    def __init__(self, inner):
        self.inner = inner
        self.reads = self.writes = 0

    def __call__(self, method, url, token, body):
        status, payload = self.inner(method, url, token, body)
        if status != 200:
            return status, payload
        if url.endswith(":runQuery"):
            self.reads += max(1, sum(1 for r in payload if isinstance(r, dict) and r.get("document")))
        elif url.endswith(":batchGet"):
            self.reads += len(body.get("documents") or [])
        elif url.endswith(":commit"):
            self.writes += len(body.get("writes") or [])
        elif method == "GET":
            self.reads += 1
        elif method in ("PATCH", "DELETE"):
            self.writes += 1
        return status, payload

    def take(self):
        out = (self.reads, self.writes)
        self.reads = self.writes = 0
        return out


@pytest.fixture
def counted(cloud, monkeypatch):  # noqa: F811
    counter = Counter(state_mod._transport)
    monkeypatch.setattr(state_mod, "_transport", counter)
    return cloud, counter


def five_monitors_with_history(cloud, history=200):  # noqa: F811
    cloud.as_user(UID)
    ids = []
    for i in range(5):
        m = _monitor(UID, f"Film {i}")
        state_mod.upsert_monitor(m, mirror=False)
        ids.append(m.id)
        cloud.docs.setdefault("monitor_state", {})[m.id] = {
            **state_mod.MonitorState(check_count=1).to_dict(), fs.OWNER: UID}
    for n in range(history):
        at = now_ist() - timedelta(hours=n)
        stamp = to_iso(at).replace(":", "").replace("-", "")[:15]
        cloud.docs.setdefault("history", {})[f"{stamp}-{ids[n % 5]}-{n:06x}"] = {
            "monitor_id": ids[n % 5], "kind": "STATUS", "message": f"line {n}", "at": to_iso(at),
            fs.OWNER: UID}
    state_mod.save_settings({"notify_email": "", "default_interval": 10}, mirror=False)
    state_mod.invalidate_cache()
    return ids


def test_a_dashboard_page_load(counted, capsys):
    cloud, c = counted
    five_monitors_with_history(cloud)
    c.take()
    state_mod.load_many("monitors", "state", "history", "settings")
    reads, writes = c.take()
    with capsys.disabled():
        print(f"ACCOUNTING page_load reads={reads} writes={writes}")
    assert (reads, writes) == (61, 0)        # 5 monitors + 5 states + 50 newest history + 1 settings


def test_a_cached_rerun_in_the_same_interaction_reads_nothing_more(counted):
    cloud, c = counted
    five_monitors_with_history(cloud)
    state_mod.load_many("monitors", "state", "history", "settings")
    c.take()
    state_mod.load_many("monitors", "state", "history", "settings")
    assert c.take() == (0, 0)


def test_the_live_panel_tick(counted, capsys):
    cloud, c = counted
    ids = five_monitors_with_history(cloud)
    c.take()
    state_mod.load_states_for(ids)
    reads, writes = c.take()
    with capsys.disabled():
        print(f"ACCOUNTING live_tick reads={reads} writes={writes}")
    assert (reads, writes) == (5, 0)


def test_a_history_line_with_its_deduplication(counted, capsys):
    cloud, c = counted
    five_monitors_with_history(cloud)
    monitor = state_mod.load_monitors()[0]
    c.take()
    state_mod.record_history(monitor, "ALERT", "Tickets are live", mirror=False)
    reads, writes = c.take()
    with capsys.disabled():
        print(f"ACCOUNTING history_write reads={reads} writes={writes}")
    assert (reads, writes) == (3, 1)          # the last two hours of this monitor's lines (here 3)


def test_the_history_index_fallback_reads_the_whole_history(counted, monkeypatch, capsys):
    cloud, c = counted
    five_monitors_with_history(cloud, history=200)
    real = fs.FirestoreClient.query

    def refuse_ranges(self, collection, **kwargs):
        if collection == "history" and (kwargs.get("id_from") or kwargs.get("newest_first")):
            raise fs.FirestoreError("index missing", 400, "FAILED_PRECONDITION")
        return real(self, collection, **kwargs)

    monkeypatch.setattr(fs.FirestoreClient, "query", refuse_ranges)
    state_mod.invalidate_cache()
    c.take()
    state_mod.load_history()
    reads, _ = c.take()
    with capsys.disabled():
        print(f"ACCOUNTING history_fallback reads={reads} (history size 200)")
    assert reads >= 200                       # grows with the account's history


def test_a_command_line_entry_points_permit(firestore_worker, capsys):  # noqa: F811
    from monitor import ratelimit

    w = firestore_worker
    ratelimit.reset_memory()
    w.reset()
    ratelimit.require("catalogue sync")
    reads = sum(max(1, n) for _, n, _ in w.queries()) + w.gets() + w.transaction_reads()
    with capsys.disabled():
        print(f"ACCOUNTING cli_permit reads={reads} writes={w.writes()}")
    assert (reads, w.writes()) == (2, 1)       # the very first: were requests ever counted?


def test_discovery_worker_documents(firestore_worker, capsys):  # noqa: F811
    from monitor import discovery

    w = firestore_worker
    w.reset()
    pending = discovery._load_pending()
    discovery._save_pending(pending)
    reads = w.gets() + w.transaction_reads()
    with capsys.disabled():
        print(f"ACCOUNTING discovery_docs reads={reads} writes={w.writes()}")
    assert (reads, w.writes()) == (1, 1)


from tests.test_worker_reads import firestore_worker  # noqa: E402,F401 - fixture
