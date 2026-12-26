"""What the worker reads from Firestore, tick by tick — and what it must not.

Every thirty seconds, for as long as anything is being watched, the worker
read the entire ``monitors`` collection twice and the entire ``monitor_state``
collection twice: once for the tick and once more to decide when to wake.
Every STOPPED and EXPIRED monitor anyone had ever created came back each
time, was billed as a document read, and was thrown away. With half a dozen
people making monitors that never get deleted, that grows without bound.

Two changes, pinned here:

1. The worker's monitors read is filtered to ``status == ACTIVE`` on
   Firestore. Finished monitors are still in the store, still in My
   Monitors, still in History — the worker just never asks for them again.
2. The tick's monitors and state are handed to ``seconds_until_next_due``
   instead of being read a second time. Within one tick only: the next tick
   reads afresh, so nothing here is a cache.

The JSON fallback is deliberately untouched: a file costs the same to read
whatever it holds, and that store writes the list back whole.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from config import firestore as fs
from config.timezone import now_ist
from monitor import checker
from monitor import state as state_mod
from monitor import worker
from monitor.discovery import DiscoveryReport
from monitor.models import (ANY_FORMAT, CheckOutcome, Monitor, MonitorStatus, MovieRef, Snapshot,
                            TheatreTarget)
from monitor.state import MonitorState, Scope
from tests.test_isolation import MemoryFirestore, PROJECT
from tests.test_scheduling import Clock
from monitor.ratelimit import COOLDOWN_DOC

#: What reservations read and write is counted in ``test_reservations``.
pytestmark = pytest.mark.usefixtures("let_in")

GATE_DOC = f"/worker_runtime/{COOLDOWN_DOC}"

OWNER = "uid-friend-1"


#: When orphaned state was last looked for (once a day, across runners).
SWEEP_DOC = "/worker_runtime/orphan_sweep"
COUNT_DOC = "/worker_runtime/bookmyshow_requests"


def _monitor(title: str, *, until: datetime, owner: str = OWNER, interval: int = 10) -> Monitor:
    return Monitor(
        movie=MovieRef(platform="bookmyshow", event_code="ET1", title=title,
                       region_code="HYD", region_slug="hyderabad", city="Hyderabad"),
        targets=[TheatreTarget("ALLU", "ALLU Cinemas", "Kokapet", ANY_FORMAT)],
        interval_minutes=interval, monitor_until=until,
        notify_email="w@example.com", owner_uid=owner)


@pytest.fixture
def firestore_worker(monkeypatch):
    """The Actions worker against the rules-enforcing fake, with a tally of
    what each request cost: documents returned per query, GETs, writes."""
    store = MemoryFirestore()
    tally = {"queries": [], "gets": 0, "writes": 0, "get_paths": [], "tx_reads": [], "counts": 0}

    def counting(method, url, token, body):
        status, payload = store(method, url, token, body)
        if url.endswith(":runQuery"):
            collection = body["structuredQuery"]["from"][0]["collectionId"]
            docs = sum(1 for r in payload if isinstance(r, dict) and r.get("document"))
            tally["queries"].append((collection, docs, body["structuredQuery"].get("where")))
        elif url.endswith(":runAggregationQuery"):
            tally["counts"] += 1                 # one billed read per 1,000 matches
        elif method == "GET":
            tally["gets"] += 1
            tally["get_paths"].append(url.split("/documents", 1)[1])
        elif url.endswith(":batchGet"):
            tally["tx_reads"] += [d.split("/documents", 1)[1] for d in body["documents"]]
        elif url.endswith(":commit"):
            tally["writes"] += len(body["writes"])
            tally["gate_writes"] = tally.get("gate_writes", 0) + sum(
                1 for x in body["writes"] if GATE_DOC in (x.get("update") or {}).get("name", ""))
        return status, payload

    monkeypatch.setattr(state_mod, "_transport", counting)
    monkeypatch.setattr(state_mod, "_admin", None)
    monkeypatch.setattr(state_mod, "_owner_of", {})
    monkeypatch.setattr(fs, "service_account_token_getter", lambda info: (lambda: "admin"))
    monkeypatch.setenv("FIREBASE_PROJECT_ID", PROJECT)
    monkeypatch.setenv("FIREBASE_SERVICE_ACCOUNT",
                       '{"client_email": "worker@test", "type": "service_account"}')
    state_mod.set_scope_provider(None)

    # No BookMyShow and no city listing: the platform answers at once, so the
    # only network in these tests is Firestore's.
    # The listing read is the only thing here that would touch BookMyShow;
    # it answers at once, with nothing on. Everything the worker does with
    # that answer — evaluate, record, notify — runs for real.
    monkeypatch.setattr(checker, "fetch_listing",
                        lambda movie, date_codes=None: checker.Listing(
                            snapshot=Snapshot(movie=movie, venues=[], showtimes=[])))
    monkeypatch.setattr(checker, "discover_siblings", lambda *a, **k: DiscoveryReport())

    at = now_ist().replace(microsecond=0)

    class Worker:
        docs = store.docs
        now = at

        @staticmethod
        def seed(monitor: Monitor, *, status: str = "ACTIVE", checked: bool = True) -> Monitor:
            """A monitor as the UI left it, and the state doc the worker wrote."""
            if status == "STOPPED":
                monitor.stop(at - timedelta(hours=1))
            elif status == "EXPIRED":
                monitor.expire(at - timedelta(hours=1))
            store.docs.setdefault("monitors", {})[monitor.id] = monitor.to_dict()
            if checked:
                store.docs.setdefault("monitor_state", {})[monitor.id] = {
                    **MonitorState(check_count=1, last_check_at=at - timedelta(hours=1)).to_dict(),
                    fs.OWNER: monitor.owner_uid}
            return monitor

        @staticmethod
        def app_stops(monitor_id: str) -> None:
            """What Stop monitoring does: as the signed-in owner, through the store."""
            state_mod.set_scope_provider(lambda: Scope(PROJECT, OWNER, lambda: f"id.{OWNER}", admin=True))
            try:
                state_mod.stop_monitor(monitor_id, mirror=False)
            finally:
                state_mod.set_scope_provider(None)

        @staticmethod
        def app_creates(title: str) -> Monitor:
            state_mod.set_scope_provider(lambda: Scope(PROJECT, OWNER, lambda: f"id.{OWNER}", admin=True))
            try:
                monitor = _monitor(title, until=at + timedelta(days=2))
                state_mod.upsert_monitor(monitor, mirror=False)
            finally:
                state_mod.set_scope_provider(None)
            return monitor

        @staticmethod
        def reset() -> None:
            tally["queries"].clear()
            tally["gets"] = 0
            tally["writes"] = 0
            tally["get_paths"].clear()
            tally["tx_reads"].clear()
            tally["gate_writes"] = 0
            tally["counts"] = 0

        @staticmethod
        def counts() -> int:
            """Count queries: one billed read each."""
            return tally["counts"]

        @staticmethod
        def docs_read(collection: str) -> int:
            return sum(n for c, n, _ in tally["queries"] if c == collection)

        @staticmethod
        def queries(collection: str | None = None) -> list:
            return [q for q in tally["queries"] if collection is None or q[0] == collection]

        @staticmethod
        def writes() -> int:
            return tally["writes"]

        @staticmethod
        def gets() -> int:
            return tally["gets"]

        @staticmethod
        def get_paths() -> list[str]:
            return list(tally["get_paths"])

        @staticmethod
        def gate_writes() -> int:
            return tally.get("gate_writes", 0)

        @staticmethod
        def gate_reads() -> int:
            """Transactional reads of the shared HTTP 429 pause document."""
            return tally["tx_reads"].count(GATE_DOC)

        @staticmethod
        def transaction_reads() -> int:
            return len(tally["tx_reads"])

    yield Worker
    state_mod.set_scope_provider(None)


def _active_plus_finished(w) -> tuple[Monitor, list[Monitor]]:
    active = w.seed(_monitor("Active one", until=w.now + timedelta(days=2)))
    finished = [w.seed(_monitor(f"Stopped {i}", until=w.now + timedelta(days=2)), status="STOPPED")
                for i in range(4)]
    finished += [w.seed(_monitor(f"Expired {i}", until=w.now + timedelta(days=2)), status="EXPIRED")
                 for i in range(3)]
    return active, finished


# ──────────────────────────────────────────────────────────────────────────
# Change 1: the worker asks Firestore for ACTIVE monitors only
# ──────────────────────────────────────────────────────────────────────────
def test_the_worker_query_filters_on_status_active(firestore_worker):
    w = firestore_worker
    active, finished = _active_plus_finished(w)

    w.reset()
    got = state_mod.load_monitors_for_checking()

    assert [m.id for m in got] == [active.id]
    (collection, docs, where), = w.queries()
    assert collection == "monitors"
    assert docs == 1, "finished monitors came back from the query"
    assert where == {"fieldFilter": {"field": {"fieldPath": "status"}, "op": "EQUAL",
                                     "value": {"stringValue": "ACTIVE"}}}
    # …and it is a single-field equality — nothing Firestore needs an index for.


def test_stopped_and_expired_monitors_never_reach_the_monitoring_path(firestore_worker):
    """They are not read, not skipped, not checked and — this matters just as
    much for cost — not written back."""
    w = firestore_worker
    active, finished = _active_plus_finished(w)
    before = {m.id: dict(w.docs["monitors"][m.id]) for m in finished}

    w.reset()
    report = checker.run_once(at=w.now, force=True, mirror=False, notifier=lambda m, c: None)

    assert report.checked == [active.id]
    assert report.skipped == []                       # nothing finished was even seen
    assert w.docs_read("monitors") == 1
    assert [m.id for m in report.monitors] == [active.id]
    # Still there, byte for byte: nothing is deleted and nothing rewritten.
    assert {m.id: w.docs["monitors"][m.id] for m in finished} == before
    assert all(w.docs["monitors"][m.id]["status"] in ("STOPPED", "EXPIRED") for m in finished)


def test_a_signed_in_persons_variant_keeps_the_owner_filter(firestore_worker, monkeypatch):
    """The app never calls this, but if it did the query would still be one
    the rules accept: owner *and* status, never status alone."""
    w = firestore_worker
    mine = w.seed(_monitor("Mine", until=w.now + timedelta(days=2)))
    w.seed(_monitor("Theirs", until=w.now + timedelta(days=2), owner="uid-friend-2"))
    state_mod.set_scope_provider(lambda: Scope(PROJECT, OWNER, lambda: f"id.{OWNER}", admin=True))

    w.reset()
    got = state_mod.load_monitors_for_checking()

    assert [m.id for m in got] == [mine.id]
    (_, _, where), = w.queries("monitors")
    paths = {f["fieldFilter"]["field"]["fieldPath"] for f in where["compositeFilter"]["filters"]}
    assert paths == {"owner_uid", "status"}


def test_expiry_still_happens_on_the_filtered_read(firestore_worker):
    """A monitor past its end time is still ACTIVE *in the store* until a tick
    flips it. The filter is on the stored field, so it is read and flipped."""
    w = firestore_worker
    overdue = w.seed(_monitor("Overdue", until=w.now - timedelta(minutes=5)))

    report = checker.run_once(at=w.now, force=True, mirror=False, notifier=lambda m, c: None)

    assert report.expired == [overdue.id]
    assert w.docs["monitors"][overdue.id]["status"] == "EXPIRED"
    # …and from the next tick on it is never read again.
    w.reset()
    assert state_mod.load_monitors_for_checking() == []
    assert w.docs_read("monitors") == 0


# ──────────────────────────────────────────────────────────────────────────
# Change 2: one read per collection per tick, and none carried across ticks
# ──────────────────────────────────────────────────────────────────────────
def test_one_tick_reads_each_collection_once(firestore_worker):
    """Before: run_once read monitors and state, then seconds_until_next_due
    read both again. 1 ACTIVE + 4 STOPPED + 3 EXPIRED cost 32 document reads
    per tick; it now costs 1 monitor read and the state collection once."""
    w = firestore_worker
    active, _ = _active_plus_finished(w)

    w.reset()
    report = checker.run_once(at=w.now, force=True, mirror=False, notifier=lambda m, c: None)
    wait = worker.seconds_until_next_due(w.now + timedelta(seconds=1), 30,
                                         monitors=report.monitors, state=report.state)

    assert wait is not None
    assert [c for c, _, _ in w.queries()] == ["monitors", "monitor_state"]
    assert w.docs_read("monitors") == 1
    # One document GET: the checked monitor, re-read just before its result
    # is accepted (deleted, stopped or changed meanwhile → not accepted).
    # Never one per stored or finished monitor. The shared HTTP 429 pause
    # (monitor.ratelimit) is read inside transactions, never by a bare GET.
    # The other GET asks when orphaned state was last looked for.
    # Nor does the last: whether requests were ever counted, asked once,
    # while the shared pause has no record yet.
    assert w.get_paths() == [SWEEP_DOC, COUNT_DOC, f"/monitors/{active.id}"]
    assert w.gate_reads() >= 1


def test_the_wake_up_decision_uses_the_state_the_tick_just_wrote(firestore_worker):
    """The reused state is what run_once committed — the check that just
    happened is in it, so the next wake is one interval away, not 'now'."""
    w = firestore_worker
    active = w.seed(_monitor("Active one", until=w.now + timedelta(days=2), interval=10), checked=False)

    report = checker.run_once(at=w.now, force=True, mirror=False, notifier=lambda m, c: None)
    assert report.state[active.id].check_count == 1

    wait = worker.seconds_until_next_due(w.now, 30, monitors=report.monitors, state=report.state)
    assert wait == 30.0                               # capped at the poll; not 1.0 ("due now")
    # Identical to what a fresh read would have decided.
    fresh = worker.seconds_until_next_due(w.now, 30)
    assert fresh == wait


def test_monitors_are_read_every_tick_and_state_only_when_something_can_be_due(firestore_worker):
    """Two ticks of the real loop, thirty seconds apart, one 10-minute
    monitor. The monitors collection is read on both (a monitor stopped or
    created in the app must be seen at once). The state collection is read
    on the first — the segment has nothing of its own yet — and *not* on the
    second: the segment wrote that monitor's state itself twenty-nine seconds
    ago, it is the only writer, and nothing is due. Nothing is checked or
    written on that tick either way, so nothing about the monitor changes."""
    w = firestore_worker
    w.seed(_monitor("Active one", until=w.now + timedelta(days=2)), checked=False)
    clock = Clock(w.now)

    w.reset()
    loop = worker.run_loop(max_minutes=1, poll_seconds=30, use_git=False, chain=False,
                           clock=clock, sleeper=clock.sleep, notifier=lambda m, c: None)

    assert loop.ticks == 2
    monitors_queries = w.queries("monitors")
    # preflight (unfiltered, once per segment) + one filtered read per tick
    assert len(monitors_queries) == 1 + loop.ticks
    assert len(w.queries("monitor_state")) == 1
    assert [r.state_read_skipped for r in loop.reports] == [False, True]
    assert [len(r.checked) for r in loop.reports] == [1, 0]
    # The first tick verifies the monitor in the transaction that saves
    # its check, alongside the separate shared cooldown permit transaction.
    # The second checks nothing and reads no individual documents at all —
    # not even the shared HTTP 429 pause, which only a tick that reads
    # BookMyShow consults.
    assert w.get_paths() == [SWEEP_DOC, COUNT_DOC]          # once, on the first tick
    assert w.transaction_reads() == 2


def test_the_state_hint_never_outlives_its_segment(firestore_worker):
    """A new segment starts from a fresh read, whatever the last one held."""
    w = firestore_worker
    active = w.seed(_monitor("Active one", until=w.now + timedelta(days=2)), checked=False)
    clock = Clock(w.now)
    worker.run_loop(max_minutes=1, poll_seconds=30, use_git=False, chain=False,
                    clock=clock, sleeper=clock.sleep, notifier=lambda m, c: None)
    w.reset()
    loop = worker.run_loop(max_minutes=1, poll_seconds=30, use_git=False, chain=False,
                           clock=clock, sleeper=clock.sleep, notifier=lambda m, c: None)
    assert loop.reports[0].state_read_skipped is False
    # That monitor's own record, not the collection: today's orphan sweep is done.
    assert w.get_paths()[0] == f"/monitor_state/{active.id}"
    assert w.queries("monitor_state") == []


def test_a_due_monitor_is_checked_on_time_across_skipped_ticks(firestore_worker):
    """Twenty-five ticks over twelve minutes for a 10-minute monitor: the
    first checks, the next nineteen skip the state read and check nothing,
    the tick at ten minutes reads state and checks, and the count of checks
    is exactly what it was before the hint existed."""
    w = firestore_worker
    active = w.seed(_monitor("Active one", until=w.now + timedelta(days=2)), checked=False)
    clock = Clock(w.now)
    w.reset()
    loop = worker.run_loop(max_minutes=12, poll_seconds=30, use_git=False, chain=False,
                           clock=clock, sleeper=clock.sleep, notifier=lambda m, c: None)
    checks = [r.started_at for r in loop.reports if r.checked]
    assert len(checks) == 2
    assert timedelta(minutes=9, seconds=30) <= checks[1] - checks[0] <= timedelta(minutes=10, seconds=30)
    assert w.docs["monitor_state"][active.id]["check_count"] == 2
    skipped = [r.state_read_skipped for r in loop.reports]
    assert skipped[0] is False and skipped[-1] is True
    assert len(w.queries("monitor_state")) == 1
    assert any(r.state_read_skipped for r in loop.reports if r.checked)
    assert any(p.startswith("/monitor_state/") for p in w.get_paths())


def test_a_monitor_never_checked_is_read_and_checked_even_when_the_hint_says_nothing(firestore_worker):
    """The hint only speaks for monitors it holds. A running monitor it has
    never seen — created, or extended back to ACTIVE, since the last tick —
    always means a full read."""
    w = firestore_worker
    first = w.seed(_monitor("First", until=w.now + timedelta(days=2), interval=30), checked=False)
    tick1 = checker.run_once(at=w.now, mirror=False, notifier=lambda m, c: None)
    assert tick1.checked == [first.id]
    second = w.app_creates("Second")
    w.reset()
    tick2 = checker.run_once(at=w.now + timedelta(seconds=30), mirror=False,
                             notifier=lambda m, c: None, known_state=tick1.state)
    assert tick2.state_read_skipped is True
    assert len(w.queries("monitor_state")) == 0
    assert f"/monitor_state/{second.id}" in w.get_paths()
    # Second is due; First was checked 30 seconds ago and is not checked
    # early just because it shares the listing (each keeps its own interval).
    assert tick2.checked == [second.id]
    assert tick2.fetches == 1


def test_expiry_and_a_stop_still_happen_on_a_tick_that_skips_the_state_read(firestore_worker):
    w = firestore_worker
    soon = w.seed(_monitor("Ends soon", until=w.now + timedelta(minutes=3)), checked=False)
    other = w.seed(_monitor("Other", until=w.now + timedelta(days=2)), checked=False)
    tick1 = checker.run_once(at=w.now, mirror=False, notifier=lambda m, c: None)
    assert sorted(tick1.checked) == sorted([soon.id, other.id])
    w.app_stops(other.id)
    w.reset()
    tick2 = checker.run_once(at=w.now + timedelta(minutes=4), mirror=False,
                             notifier=lambda m, c: None, known_state=tick1.state)
    assert tick2.state_read_skipped is True             # nothing running is due
    assert tick2.expired == [soon.id]                   # expiry ran on the fresh monitors read
    assert w.docs["monitors"][soon.id]["status"] == "EXPIRED"
    assert [m.id for m in tick2.monitors if m.is_running(w.now + timedelta(minutes=4))] == []
    assert len(w.queries("monitor_state")) == 0
    assert worker.seconds_until_next_due(w.now + timedelta(minutes=4), 30,
                                         monitors=tick2.monitors, state=tick2.state) is None


def test_a_forced_or_named_tick_always_reads_state(firestore_worker):
    w = firestore_worker
    active = w.seed(_monitor("Active one", until=w.now + timedelta(days=2)), checked=False)
    tick1 = checker.run_once(at=w.now, mirror=False, notifier=lambda m, c: None)
    for kw in ({"force": True}, {"monitor_id": active.id}):
        w.reset()
        tick = checker.run_once(at=w.now + timedelta(seconds=30), mirror=False,
                                notifier=lambda m, c: None, known_state=tick1.state, **kw)
        assert tick.state_read_skipped is False
        assert f"/monitor_state/{active.id}" in w.get_paths()


def test_a_monitor_the_app_stops_is_gone_from_the_next_tick(firestore_worker, monkeypatch):
    w = firestore_worker
    active = w.seed(_monitor("Active one", until=w.now + timedelta(days=2)), checked=False)
    clock = Clock(w.now)
    ticks = []

    def sleeper(seconds):
        clock.sleep(seconds)
        if len(ticks) == 1:
            w.app_stops(active.id)                    # between tick 1 and tick 2

    real_run_once = checker.run_once

    def spy(**kw):
        report = real_run_once(**kw)
        ticks.append(report)
        return report

    monkeypatch.setattr(worker, "run_once", spy)
    loop = worker.run_loop(max_minutes=5, poll_seconds=30, use_git=False, chain=False,
                           clock=clock, sleeper=sleeper, notifier=lambda m, c: None)

    assert ticks[0].checked == [active.id]
    assert [m.id for m in ticks[1].monitors] == []    # not read: it is STOPPED now
    assert ticks[1].checked == []
    assert loop.stopped_reason == "nothing running"
    assert loop.handed_over is False


@pytest.mark.parametrize("edit", ["stop", "delete"])
def test_quiet_observation_checks_monitor_in_state_transaction(firestore_worker, monkeypatch, edit):
    w = firestore_worker
    monitor = w.seed(_monitor("Changed during fetch", until=w.now + timedelta(days=2)), checked=False)
    fetch = checker.fetch_listing

    def fetch_then_edit(*args, **kwargs):
        listing = fetch(*args, **kwargs)
        if edit == "stop":
            w.app_stops(monitor.id)
        else:
            del w.docs["monitors"][monitor.id]
        return listing

    monkeypatch.setattr(checker, "fetch_listing", fetch_then_edit)
    report = checker.run_once(at=w.now, notifier=lambda *_: pytest.fail("unexpected notification"))

    assert report.checked == []
    assert report.withheld == {monitor.id: "not_running" if edit == "stop" else "missing"}
    assert monitor.id not in report.state
    assert monitor.id not in w.docs.get("monitor_state", {})
    assert w.transaction_reads() >= 2  # gate and guarded monitor validation


def test_a_monitor_the_app_creates_is_checked_on_the_next_tick(firestore_worker, monkeypatch):
    w = firestore_worker
    first = w.seed(_monitor("First", until=w.now + timedelta(days=2), interval=30), checked=False)
    clock = Clock(w.now)
    ticks = []
    created = []

    def sleeper(seconds):
        clock.sleep(seconds)
        if len(ticks) == 1:
            created.append(w.app_creates("Second"))   # between tick 1 and tick 2

    real_run_once = checker.run_once

    def spy(**kw):
        report = real_run_once(**kw)
        ticks.append(report)
        return report

    monkeypatch.setattr(worker, "run_once", spy)
    worker.run_loop(max_minutes=1, poll_seconds=30, use_git=False, chain=False,
                    clock=clock, sleeper=sleeper, notifier=lambda m, c: None)

    assert ticks[0].checked == [first.id]
    # The new monitor is checked at once, on its own; First is not due and
    # is not checked early because it shares the listing.
    assert created and ticks[1].checked == [created[0].id]
    assert ticks[1].fetches == 1
    assert {m.id for m in ticks[1].monitors} == {first.id, created[0].id}


def test_the_reuse_is_this_ticks_data_and_nothing_older(firestore_worker):
    """Belt and braces on the 'not a cache' claim: hand seconds_until_next_due
    a stale list and it believes it — which is exactly why run_loop only ever
    hands it the report of the tick that just ran."""
    w = firestore_worker
    active = w.seed(_monitor("Active one", until=w.now + timedelta(days=2)))
    stale = [active]
    w.app_stops(active.id)

    assert worker.seconds_until_next_due(w.now, 30, monitors=stale, state={}) is not None
    assert worker.seconds_until_next_due(w.now, 30) is None   # a fresh read knows


# ──────────────────────────────────────────────────────────────────────────
# The JSON fallback is exactly as it was
# ──────────────────────────────────────────────────────────────────────────
def test_the_json_worker_still_reads_and_writes_the_whole_file(monkeypatch, isolated_data):
    """That store replaces the file on save, so the worker must keep handing
    it the whole list — a stopped monitor must survive a tick that expires
    another."""
    state_mod.set_scope_provider(None)
    monkeypatch.delenv("FIREBASE_PROJECT_ID", raising=False)
    monkeypatch.delenv("FIREBASE_SERVICE_ACCOUNT", raising=False)
    at = now_ist()
    stopped = _monitor("Stopped", until=at + timedelta(days=1), owner="")
    stopped.stop(at - timedelta(hours=1))
    overdue = _monitor("Overdue", until=at - timedelta(minutes=1), owner="")
    state_mod.save_monitors([stopped, overdue], mirror=False)
    # The listing read is the only thing here that would touch BookMyShow;
    # it answers at once, with nothing on. Everything the worker does with
    # that answer — evaluate, record, notify — runs for real.
    monkeypatch.setattr(checker, "fetch_listing",
                        lambda movie, date_codes=None: checker.Listing(
                            snapshot=Snapshot(movie=movie, venues=[], showtimes=[])))
    monkeypatch.setattr(checker, "discover_siblings", lambda *a, **k: DiscoveryReport())

    assert [m.id for m in state_mod.load_monitors_for_checking()] == [stopped.id, overdue.id]
    report = checker.run_once(at=at, force=True, mirror=False, notifier=lambda m, c: None)

    assert report.expired == [overdue.id]
    assert any("stopped" in s for s in report.skipped)          # seen and skipped, as before
    kept = {m.id: m.status for m in state_mod.load_monitors()}
    assert kept == {stopped.id: MonitorStatus.STOPPED, overdue.id: MonitorStatus.EXPIRED}


# ──────────────────────────────────────────────────────────────────────────
# owner_uid on state documents the worker no longer loads the monitor for
# ──────────────────────────────────────────────────────────────────────────
def test_finished_monitors_state_keeps_its_owner_without_a_second_read(firestore_worker):
    """Finished monitors' state documents are read with the collection and
    left exactly as they were: a tick that checked one monitor writes that
    one document. (It used to rewrite every loaded record, owner and all;
    the owner still comes from the document itself, never from a GET.)"""
    w = firestore_worker
    active, finished = _active_plus_finished(w)
    owners_before = {m.id: w.docs["monitor_state"][m.id][fs.OWNER] for m in finished}
    docs_before = {m.id: dict(w.docs["monitor_state"][m.id]) for m in finished}
    assert all(owners_before.values())

    w.reset()
    checker.run_once(at=w.now, force=True, mirror=False, notifier=lambda m, c: None)

    # The one monitor GET is the checked monitor's re-read before its result
    # is accepted — never an owner lookup (the guarded save takes the owner
    # from the monitor document it reads in its own transaction).
    assert w.get_paths() == [SWEEP_DOC, COUNT_DOC, f"/monitors/{active.id}"]
    # The checked monitor's record, the date of the orphan sweep, and the
    # shared HTTP 429 gate's own worker_runtime record — never a finished
    # monitor's state.
    assert w.gate_writes() == 1                        # one per tick: the permit
    assert w.writes() == 2 + w.gate_writes()
    assert {m.id: dict(w.docs["monitor_state"][m.id]) for m in finished} == docs_before
    assert {m.id: w.docs["monitor_state"][m.id][fs.OWNER] for m in finished} == owners_before
    assert w.docs["monitor_state"][active.id][fs.OWNER] == OWNER
    # …and the owner's own live read of a finished monitor's state still works.
    theirs = fs.FirestoreClient(PROJECT, lambda: f"id.{OWNER}", transport=state_mod._transport)
    assert theirs.get("monitor_state", finished[0].id) is not None


# ──────────────────────────────────────────────────────────────────────────
# Finished monitors, and idle looks at several running ones, cost nothing
# ──────────────────────────────────────────────────────────────────────────
def _segment(w, clock, minutes=50):
    w.reset()
    return worker.run_loop(max_minutes=minutes, poll_seconds=30, use_git=False, chain=False,
                           clock=clock, sleeper=clock.sleep, notifier=lambda m, c: None)


def _reads(w) -> int:
    return sum(max(1, n) for _, n, _ in w.queries()) + w.gets() + w.transaction_reads() + w.counts()


@pytest.fixture
def swept_today(firestore_worker):
    w = firestore_worker
    w.docs.setdefault("worker_runtime", {})["orphan_sweep"] = {"swept_at": w.now.isoformat()}
    return w


@pytest.mark.parametrize("running", [0, 1, 5])
def test_finished_monitors_do_not_add_a_read_to_a_segment(swept_today, monkeypatch, running):
    w = swept_today
    monkeypatch.setattr(checker, "_monotonic", lambda: clock().timestamp())
    for i in range(running):
        w.seed(_monitor("Film", until=w.now + timedelta(days=2), interval=5, owner=f"uid-{i}"), checked=False)
    clock = Clock(w.now)
    _segment(w, clock)
    without = _reads(w)

    kept = [w.seed(_monitor(f"Old {i}", until=w.now + timedelta(days=2)), status="STOPPED") for i in range(72)]
    before = {m.id: (dict(w.docs["monitors"][m.id]), dict(w.docs["monitor_state"][m.id])) for m in kept}
    checker._orphan_swept_at = None                    # a new runner
    for state in w.docs["monitor_state"].values():
        state["last_check_at"] = (clock() - timedelta(hours=1)).isoformat()
    before = {m.id: (dict(w.docs["monitors"][m.id]), dict(w.docs["monitor_state"][m.id])) for m in kept}
    loop = _segment(w, clock)

    assert loop.failed_ticks == 0
    # A segment that starts with records already written reads each once.
    assert _reads(w) <= without + running
    assert {m.id: (w.docs["monitors"][m.id], w.docs["monitor_state"][m.id]) for m in kept} == before


def test_idle_ticks_count_the_running_monitors_instead_of_reading_them(swept_today):
    w = swept_today
    for i in range(20):
        w.seed(_monitor("Film", until=w.now + timedelta(days=2), interval=5, owner=f"uid-{i}"), checked=False)
    loop = _segment(w, Clock(w.now))
    checking = [r for r in loop.reports if r.checked]
    assert len(checking) == 10 and all(len(r.checked) == 20 for r in checking)
    # Preflight and every checking tick read the monitors; the others count.
    assert w.docs_read("monitors") == 20 * (1 + len(checking))
    assert w.counts() == 1 + 2 * (loop.ticks - len(checking))


@pytest.mark.parametrize("change", ["create", "stop", "delete"])
def test_a_change_in_the_app_is_seen_by_the_next_idle_tick(swept_today, change):
    w = swept_today
    held = [w.seed(_monitor("Film", until=w.now + timedelta(days=2), owner=f"uid-{i}"), checked=False)
            for i in range(3)]
    clock = Clock(w.now)
    created = []

    def sleep(seconds):
        clock.sleep(seconds)
        if clock() == w.now + timedelta(seconds=60) and not created:
            if change == "create":
                created.append(w.app_creates("New one").id)
            else:
                created.append(held[0].id)
                if change == "stop":
                    w.docs["monitors"][held[0].id]["status"] = "STOPPED"
                else:
                    del w.docs["monitors"][held[0].id]

    loop = worker.run_loop(max_minutes=3, poll_seconds=30, use_git=False, chain=False,
                           clock=clock, sleeper=sleep, notifier=lambda m, c: None)
    seen = next(r for r in loop.reports if r.started_at == w.now + timedelta(seconds=60))
    if change == "create":
        assert seen.checked == created
    else:
        assert created[0] not in {m.id for m in seen.monitors} and len(seen.monitors) == 2


def _extend(doc):
    doc["monitor_until"] = (datetime.fromisoformat(doc["monitor_until"]) + timedelta(hours=24)).isoformat()


#: What people do in the app between two looks: (name, acting on the three
#: running monitors' documents, the number of monitors started).
def _swap(w, held):
    w.docs["monitors"][held[0].id]["status"] = "STOPPED"
    return [w.app_creates("Swapped in").id]


def _delete_and_create(w, held):
    del w.docs["monitors"][held[0].id]
    return [w.app_creates("Swapped in").id]


def _several_people_at_once(w, held):
    for m in held:
        w.docs["monitors"][m.id]["status"] = "STOPPED"
    return [w.app_creates(f"New {i}").id for i in range(3)]


def _create_and_stop_the_new_one(w, held):
    w.docs["monitors"][w.app_creates("Changed my mind").id]["status"] = "STOPPED"
    return _swap(w, held)


@pytest.mark.parametrize("act", [_swap, _delete_and_create, _several_people_at_once, _create_and_stop_the_new_one])
@pytest.mark.parametrize("second", [1, 29, 30])
def test_a_new_monitor_is_checked_at_the_next_look_though_the_count_is_the_same(swept_today, act, second):
    """The number of ACTIVE monitors never changes here, only which they are."""
    w = swept_today
    held = [w.seed(_monitor("Film", until=w.now + timedelta(days=2), interval=10, owner=f"uid-{i}"), checked=False)
            for i in range(3)]
    clock, new, acted = Clock(w.now), [], []

    def sleep(seconds):
        due = w.now + timedelta(seconds=60 + second)           # between two looks
        clock.sleep(seconds)
        if not new and clock() >= due:
            acted.append(due)
            new.extend(act(w, held))

    loop = worker.run_loop(max_minutes=4, poll_seconds=30, use_git=False, chain=False,
                           clock=clock, sleeper=sleep, notifier=lambda m, c: None)
    for monitor_id in new:
        first = next(r.started_at for r in loop.reports if monitor_id in r.checked)
        assert first - acted[0] <= timedelta(seconds=30)
    after = [r for r in loop.reports if r.started_at > acted[0]]
    assert all(held[0].id not in {m.id for m in r.monitors} for r in after)
    assert loop.failed_ticks == 0


@pytest.mark.parametrize("change", ["extended", "interval", "check now"])
def test_a_change_to_a_running_monitor_is_seen_at_the_next_look(swept_today, change):
    w = swept_today
    held = [w.seed(_monitor("Film", until=w.now + timedelta(days=2), interval=10, owner=f"uid-{i}"), checked=False)
            for i in range(3)]
    clock, done = Clock(w.now), []

    def sleep(seconds):
        clock.sleep(seconds)
        if clock() == w.now + timedelta(seconds=120) and not done:
            doc = w.docs["monitors"][held[1].id]
            if change == "extended":
                _extend(doc)
            elif change == "interval":
                doc["interval_minutes"] = 2
            else:
                doc["first_check_requested_at"] = clock().isoformat()
            done.append(doc)

    loop = worker.run_loop(max_minutes=4, poll_seconds=30, use_git=False, chain=False,
                           clock=clock, sleeper=sleep, notifier=lambda m, c: None)
    seen = next(r for r in loop.reports if r.started_at == w.now + timedelta(seconds=120))
    got = next(m for m in seen.monitors if m.id == held[1].id).to_dict()
    assert all(got[k] == done[0][k] for k in ("monitor_until", "interval_minutes", "first_check_requested_at"))
    assert (held[1].id in seen.checked) is (change == "interval")            # due at once under its new interval


def test_a_swap_during_a_handover_is_checked_by_the_next_runner_at_once(swept_today):
    w = swept_today
    held = [w.seed(_monitor("Film", until=w.now + timedelta(days=2), interval=10, owner=f"uid-{i}"), checked=False)
            for i in range(3)]
    clock = Clock(w.now)
    _segment(w, clock, minutes=4)
    new = _swap(w, held)
    clock.sleep(35)
    checker._orphan_swept_at = None
    assert _segment(w, clock, minutes=2).reports[0].checked == new


def test_an_unanswerable_count_reads_the_monitors_as_before(swept_today, monkeypatch, capsys):
    """Firestore refusing the question (400) costs reads, never a check."""
    w = swept_today
    held = [w.seed(_monitor("Film", until=w.now + timedelta(days=2), interval=10, owner=f"uid-{i}"), checked=False)
            for i in range(3)]

    def refuse(monitors):
        raise fs.FirestoreError("no index", 400, "FAILED_PRECONDITION")

    monkeypatch.setattr(state_mod, "active_unchanged", refuse)
    loop = _segment(w, Clock(w.now), minutes=11)
    assert loop.failed_ticks == 0 and w.docs_read("monitors") == len(held) * (1 + loop.ticks)
    assert [len(r.checked) for r in loop.reports if r.checked] == [3, 3]
    assert "the count was refused (FAILED_PRECONDITION)" in capsys.readouterr().out


def test_a_refused_count_falls_back_to_a_failed_tick_not_a_stale_check(swept_today, monkeypatch):
    """The store being down on an idle look is a failed tick like any other:
    the next one reads the monitors themselves."""
    w = swept_today
    for i in range(3):
        w.seed(_monitor("Film", until=w.now + timedelta(days=2), owner=f"uid-{i}"), checked=False)
    real, calls = state_mod.active_unchanged, []

    def ask(monitors):
        calls.append(1)
        if len(calls) == 1:
            raise fs.FirestoreError("unavailable", 503, "UNAVAILABLE")
        return real(monitors)

    monkeypatch.setattr(state_mod, "active_unchanged", ask)
    loop = _segment(w, Clock(w.now), minutes=3)
    assert loop.failed_ticks == 1
    assert len([r for r in loop.reports if r.checked]) == 1       # the 10-minute check, once


def test_orphaned_state_is_looked_for_once_a_day_across_runners(firestore_worker):
    w = firestore_worker
    w.seed(_monitor("Active one", until=w.now + timedelta(days=9)))
    gone = w.seed(_monitor("Deleted", until=w.now + timedelta(days=9)))

    def delete():
        w.docs["monitors"].pop(gone.id, None)
        w.docs["monitor_state"][gone.id] = {**MonitorState(check_count=1).to_dict(), fs.OWNER: OWNER}

    def tick(after):
        checker._orphan_swept_at = None                # a new runner each time
        return checker.run_once(at=w.now + after, force=True, mirror=False,
                                notifier=lambda m, c: None).orphans_swept

    delete()
    assert tick(timedelta()) == [gone.id]
    delete()
    assert tick(timedelta(hours=23)) == [] and gone.id in w.docs["monitor_state"]
    assert tick(timedelta(hours=24)) == [gone.id]


def test_five_minutes_hold_across_three_runners_and_a_stop_ends_the_checks(firestore_worker, monkeypatch):
    """Two hours and a half beside 72 finished monitors, each segment on a new
    runner that starts 35 seconds after the last one ended (production, 11-12
    Dec: 26 to 43). The check that falls in a handover waits only for that."""
    w = firestore_worker
    clock = Clock(w.now)
    monkeypatch.setattr(checker, "_monotonic", lambda: clock().timestamp())
    watch = w.seed(_monitor("Dolby", until=w.now + timedelta(days=2), interval=5), checked=False)
    other = w.seed(_monitor("Other", until=w.now + timedelta(days=2), interval=10, owner="uid-2"), checked=False)
    for i in range(72):
        w.seed(_monitor(f"Old {i}", until=w.now + timedelta(days=2)), status="STOPPED")
    checks = []
    for _ in range(3):
        checker._orphan_swept_at = None
        loop = _segment(w, clock)
        assert loop.failed_ticks == 0
        checks += [r.started_at for r in loop.reports if watch.id in r.checked]
        clock.sleep(35)
    gaps = [(b - a).total_seconds() for a, b in zip(checks, checks[1:])]
    assert len(checks) == 30 and set(gaps[:9] + gaps[10:19] + gaps[20:]) == {300}
    assert all(300 <= gaps[i] <= 335 for i in (9, 19))

    w.app_stops(watch.id)
    loop = _segment(w, clock)
    assert not any(watch.id in r.checked for r in loop.reports)
    assert any(other.id in r.checked for r in loop.reports)
