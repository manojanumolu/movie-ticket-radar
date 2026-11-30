"""The fenced candidate counts a discovery only once it is actually stored.

Discovery persists through ``Execution.update_monitor`` here. Its outcome —
not an in-memory merge — decides whether the city's listing is counted and
whether pending work is cleared: ALLU stored and Prasads refused (or the
run's deadline passing before Prasads' write) leaves Prasads' events as
pending work and the listing uncounted, and the next invocation stores them.
"""
from copy import deepcopy
from datetime import timedelta

import pytest

from monitor import checker, discovery, sharing
from monitor import state as state_mod
from tests.test_expedited_dolby_discovery import (
    ALLU_ID, ALLU_OWNER, DOLBY, EXPEDITED_CONFIG_DOC, PRASADS_PCX, BookMyShow, watch,
)

REGION = "bookmyshow:hyderabad"


class FakeExecution:
    """The fenced execution's surface the checker uses, with scripted writes."""

    def __init__(self, shared, *, refuse=(), deadline_after_writes=None):
        self.shared = shared                       # survives "invocations": the fenced store
        self.refuse = set(refuse)
        self.deadline_after_writes = deadline_after_writes
        self.writes = []

    def within_deadline(self):
        return self.deadline_after_writes is None or len(self.writes) < self.deadline_after_writes

    def verify(self):
        pass

    def discovery_clock(self):
        return deepcopy(self.shared.setdefault("clock", {}))

    def save_discovery_clock(self, clock, **_kwargs):
        self.shared["clock"] = deepcopy(clock)

    def discovery_pending(self):
        return deepcopy(self.shared.setdefault("pending", {}))

    def save_discovery_pending(self, records, **_kwargs):
        self.shared["pending"] = deepcopy(records)

    def update_monitor(self, original, monitor, *, expired=False):
        if original.id in self.refuse:
            return False
        state_mod.save_monitors([m if m.id != monitor.id else monitor
                                 for m in state_mod.load_monitors()], mirror=False)
        self.writes.append(monitor.id)
        return True

    def claim(self, original, observed, *, request_id=""):
        return None                                # this module is about discovery only


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    state_mod.set_scope_provider(None)
    state_mod.invalidate_cache()
    real = discovery._load_worker_doc
    monkeypatch.setattr(discovery, "_load_worker_doc", lambda name: (
        {"monitor_id": ALLU_ID, "owner_uid": ALLU_OWNER} if name == EXPEDITED_CONFIG_DOC else real(name)))
    yield
    state_mod.set_scope_provider(None)


def _invoke(execution, at):
    return checker.run_once(at=at, mirror=False, execution=execution,
                            within_deadline=execution.within_deadline)


def _variants(monitor_id):
    return {m.id: m for m in state_mod.load_monitors()}[monitor_id].movie.variant_codes


@pytest.mark.parametrize("second_write", ["refused", "deadline"])
def test_partial_success_keeps_the_rest_as_pending_work_and_the_listing_uncounted(monkeypatch, at, second_write):
    bms = BookMyShow(monkeypatch)
    allu, prasads = watch(at), watch(at, PRASADS_PCX, interval=10, owner="uid-b")
    state_mod.save_monitors([allu, prasads], mirror=False)
    shared = {}
    _invoke(FakeExecution(shared), at)                       # T: listed, nothing new
    listed_at = shared["clock"][REGION]["at"]
    bms.publish_dolby()
    run = (FakeExecution(shared, refuse={prasads.id}) if second_write == "refused"
           else FakeExecution(shared, deadline_after_writes=1))
    report = _invoke(run, at + timedelta(minutes=5))
    assert report.discovery.updated == {allu.id: [(DOLBY, "Dolby Cinema")]}
    assert prasads.id in report.discovery.save_failed
    assert DOLBY in _variants(allu.id) and DOLBY not in _variants(prasads.id)
    assert shared["clock"][REGION]["at"] == listed_at        # the listing is not counted
    assert shared["pending"][prasads.id]["codes"] == [{"code": DOLBY, "label": "Dolby Cinema"}]

    # The next invocation (a new execution over the same fenced store).
    state_mod.invalidate_cache()
    report = _invoke(FakeExecution(shared), at + timedelta(minutes=10))
    assert report.discovery.retried == {prasads.id: [(DOLBY, "Dolby Cinema")]}
    assert shared["pending"] == {}
    stored = {m.id: m for m in state_mod.load_monitors()}
    key = lambda m: sharing.fetch_identity(checker.with_current_variants(m.movie), m.date_codes)  # noqa: E731
    assert key(stored[allu.id]) == key(stored[prasads.id])   # one shared read again (PR #12)


def test_a_fully_stored_discovery_counts_the_listing_and_leaves_no_pending_work(monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    allu, prasads = watch(at), watch(at, PRASADS_PCX, interval=10, owner="uid-b")
    state_mod.save_monitors([allu, prasads], mirror=False)
    shared = {}
    _invoke(FakeExecution(shared), at)
    bms.publish_dolby()
    run = FakeExecution(shared)
    report = _invoke(run, at + timedelta(minutes=5))
    assert sorted(run.writes) == sorted([allu.id, prasads.id])
    assert set(report.discovery.updated) == {allu.id, prasads.id}
    assert shared["clock"][REGION]["at"] == (at + timedelta(minutes=5)).isoformat()
    assert shared.get("pending", {}) == {}


class FlakyPending(FakeExecution):
    """The fenced pending store fails: reads (``read_failures`` times) and/or every write."""

    def __init__(self, shared, *, read_failures=0, writes_fail=False, **kw):
        super().__init__(shared, **kw)
        self.read_failures = read_failures
        self.writes_fail = writes_fail

    def discovery_pending(self):
        if self.read_failures:
            self.read_failures -= 1
            raise RuntimeError("pending store unavailable")
        return super().discovery_pending()

    def save_discovery_pending(self, records, **kwargs):
        if self.writes_fail:
            raise RuntimeError("pending store unavailable")
        super().save_discovery_pending(records, **kwargs)


def test_a_double_failure_marks_the_city_and_the_next_execution_relists(monkeypatch, at):
    from monitor import catalogue

    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    state_mod.save_monitors([allu], mirror=False)
    shared = {}
    _invoke(FakeExecution(shared), at)
    bms.publish_dolby()
    _invoke(FlakyPending(shared, refuse={allu.id}, writes_fail=True), at + timedelta(minutes=5))
    assert shared.get("pending", {}) == {}                    # nothing could be kept …
    assert shared["clock"][REGION]["relist"] is True          # … so the city is marked
    monkeypatch.setattr(catalogue, "now_ist", lambda: at + timedelta(minutes=6))
    catalogue._record_sync("hyderabad", catalogue.SyncStatus.OK, "", 44, mirror=False)
    discovery._RELIST.clear()                                 # a new process
    report = _invoke(FakeExecution(shared), at + timedelta(minutes=10))
    assert report.discovery.listed == ["hyderabad"]           # not skipped as fresh
    assert report.discovery.updated == {allu.id: [(DOLBY, "Dolby Cinema")]}
    assert "relist" not in shared["clock"][REGION]


def test_an_unreadable_pending_store_that_recovers_is_merged_never_overwritten(monkeypatch, at):
    bms = BookMyShow(monkeypatch)
    allu = watch(at)
    state_mod.save_monitors([allu], mirror=False)
    shared = {}
    _invoke(FakeExecution(shared), at)
    older = {"code": "ET00599900", "label": "IMAX 3D"}
    shared["pending"] = {allu.id: {"region": REGION, "codes": [older],
                                   "identity": discovery.watch_identity(allu), "at": at.isoformat()}}
    bms.publish_dolby()
    _invoke(FlakyPending(shared, read_failures=1, refuse={allu.id}), at + timedelta(minutes=5))
    assert shared["pending"][allu.id]["codes"] == [older, {"code": DOLBY, "label": "Dolby Cinema"}]
