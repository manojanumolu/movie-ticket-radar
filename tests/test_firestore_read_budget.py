"""History reads stay inside Firestore's free daily read quota.

Production, 15 Dec 2026: the site went down with ``429 RESOURCE_EXHAUSTED``
— the free plan's 50,000 reads a day were spent. Every Home page load and
every history write (its one-hour de-duplication) read *all* of the
account's history, then kept 50 (or 8). Every document a query returns is a
billed read, and history only grows.

Now the app reads the last 14 days and the de-duplication the last 2 hours,
by a range on the document id (ids start with the entry's own timestamp),
which rides the owner filter's single-field index. And when the quota is
spent anyway, the page says so instead of crashing.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from config import firestore as fs
from config.timezone import now_ist, to_iso
from monitor import state as state_mod
from tests.test_isolation import cloud  # noqa: F401 - fixture

UID = "uid-history"


def seed(cloud, days_ago: float, n: int, monitor_id: str = "m1", kind: str = "ERROR"):  # noqa: F811
    for i in range(n):
        at = now_ist() - timedelta(days=days_ago, minutes=i)
        stamp = to_iso(at).replace(":", "").replace("-", "")[:15]
        cloud.docs.setdefault("history", {})[f"{stamp}-{monitor_id}-{i:06x}"] = {
            "monitor_id": monitor_id, "kind": kind, "message": f"line {days_ago} {i}", "at": to_iso(at),
            fs.OWNER: UID}


def returned(cloud, before: int) -> int:  # noqa: F811
    """History documents the store's queries returned since ``before`` calls."""
    return sum(1 for c in cloud.calls[before:] if ":runQuery" in str(c))


def test_the_activity_list_reads_only_recent_history(cloud):  # noqa: F811
    seed(cloud, 60, 300)                  # old lines: kept, never re-read on a page
    seed(cloud, 1, 20)
    cloud.as_user(UID)
    state_mod.invalidate_cache()
    history = state_mod.load_history()
    assert len(history) == 20 and all("line 1 " in h["message"] for h in history)
    assert len(cloud.docs["history"]) == 320                    # nothing deleted


def test_history_query_is_limited_to_newest_fifty(cloud, monkeypatch):  # noqa: F811
    seed(cloud, 1, 100)
    cloud.as_user(UID)
    state_mod.invalidate_cache()
    seen = []
    real = fs.FirestoreClient.query

    def recording(self, collection, **kwargs):
        if collection == "history":
            seen.append(kwargs)
        return real(self, collection, **kwargs)

    monkeypatch.setattr(fs.FirestoreClient, "query", recording)
    history = state_mod.load_history()
    assert len(history) == 50
    assert seen[-1]["limit"] == 50
    assert seen[-1]["newest_first"] is True


def test_the_query_asks_firestore_for_the_id_range(monkeypatch):
    sent = []

    def transport(method, url, token, body):
        sent.append(body)
        return 200, []

    client = fs.FirestoreClient("p", lambda: "t", transport=transport)
    client.query("history", equals={fs.OWNER: UID}, id_from="20261201T000000")
    filters = sent[0]["structuredQuery"]["where"]["compositeFilter"]["filters"]
    [name] = [f["fieldFilter"] for f in filters if f["fieldFilter"]["field"]["fieldPath"] == "__name__"]
    assert name["op"] == "GREATER_THAN_OR_EQUAL"
    assert name["value"] == {"referenceValue": "projects/p/databases/(default)/documents/history/20261201T000000"}
    assert "orderBy" not in sent[0]["structuredQuery"]                  # no composite index needed


def test_a_history_write_reads_only_the_last_two_hours(cloud, make_monitor):  # noqa: F811
    seed(cloud, 3, 200, monitor_id="")
    cloud.as_user(UID)
    monitor = make_monitor()
    monitor.owner_uid = UID
    rows = state_mod._backend().recent_history_for(monitor)
    assert rows == []                                                    # three days old: not read
    state_mod.record_history(monitor, "ERROR", "same", mirror=False)
    state_mod.record_history(monitor, "ERROR", "same", mirror=False)     # within the hour: de-duplicated
    mine = [d for d in cloud.docs["history"].values() if d.get("monitor_id") == monitor.id]
    assert len(mine) == 1


def test_a_refused_range_falls_back_to_the_whole_history(cloud, monkeypatch):  # noqa: F811
    seed(cloud, 1, 3)
    cloud.as_user(UID)
    real = fs.FirestoreClient.query

    def needs_index(self, collection, *, equals=None, limit=0, id_from="", newest_first=False):
        if id_from:
            raise fs.FirestoreError("The query requires an index.", 400, "FAILED_PRECONDITION")
        return real(self, collection, equals=equals, limit=limit)

    monkeypatch.setattr(fs.FirestoreClient, "query", needs_index)
    state_mod.invalidate_cache()
    assert len(state_mod.load_history()) == 3                            # never an empty list instead


AppTest = pytest.importorskip("streamlit.testing.v1").AppTest


@pytest.fixture(autouse=True)
def no_scope_left_behind():
    yield
    state_mod.set_scope_provider(None)
    state_mod.invalidate_cache()


def test_a_spent_quota_shows_a_message_not_an_error_page(monkeypatch):
    from tests.test_app import run

    def spent(*kinds):
        raise fs.FirestoreError("Quota exceeded.", 429, "RESOURCE_EXHAUSTED")

    monkeypatch.setattr(state_mod, "load_many", spent)
    app = run()
    assert not app.exception, [str(e) for e in app.exception]
    assert any("free daily limit" in e.value and "1:30 PM IST" in e.value for e in app.error)
