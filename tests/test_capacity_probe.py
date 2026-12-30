"""Offline document-count probe using the worker's Firestore transport fake.

Each segment here is the first of its day: one read and one write of its
figures are the daily orphan sweep's own record."""

from dataclasses import replace
from datetime import timedelta

import pytest

from monitor import checker, state, supervisor, watchdog, worker
from monitor.discovery import is_release_watch
from monitor.ratelimit import COOLDOWN_DOC, reset_memory
from platforms.request_gate import Cooldown
from tests.test_scheduling import Clock
from tests.conftest import FakeResponse, build_payload
from tests.test_worker_reads import _monitor, firestore_worker  # noqa: F401
from monitor.checker import fetch_listing as real_fetch_listing
from monitor.models import ANY_FORMAT, TheatreTarget, normalise_format



def _read_total(store):
    return (sum(max(1, count) for _, count, _ in store.queries())
            + store.gets() + store.transaction_reads() + store.counts())


def _supervise(clock, *, after_run_id=1):
    baseline = (clock.now - timedelta(minutes=11)).isoformat()

    def api(path, **_kwargs):
        if path.startswith("/actions/runs/"):
            return {"status": "completed", "updated_at": baseline, "run_number": 1}
        if path.startswith("/issues?"):
            return []
        raise AssertionError(f"unexpected supervisor API request: {path}")

    return supervisor.supervise(
        after_run_id=after_run_id,
        api=api,
        read=lambda: watchdog._read_store(clock.now),
        notify=lambda *_args: None,
        operator=lambda: "",
        now=lambda: clock.now,
        sleep=clock.sleep,
        say=lambda _message: None,
    )


def _capacity_monitor(title, *, until, interval, index):
    monitor = _monitor(title, until=until, interval=interval)
    monitor.movie = replace(monitor.movie, event_code="ET00439706")
    targets = [
        TheatreTarget("AMB", "AMB Cinemas", "Gachibowli", ANY_FORMAT),
        TheatreTarget("ALUC", "ALLU Cinemas", "Kokapet", normalise_format("Dolby Cinema")),
        TheatreTarget("PVR", "PVR Cinemas", "Madhapur", ANY_FORMAT),
        TheatreTarget("INOX", "INOX", "Banjara Hills", ANY_FORMAT),
        TheatreTarget("CINEPOLIS", "Cinepolis", "Kukatpally", ANY_FORMAT),
    ]
    monitor.targets = [targets[index]]
    return monitor


def _assert_allu_dolby_is_five_minutes(monitors):
    watched = [
        monitor for monitor in monitors
        if any(target.venue_code == "ALUC" and target.fmt == normalise_format("Dolby Cinema")
               for target in monitor.targets)
    ]
    assert len(watched) == 1
    assert watched[0].interval_minutes == 5 and is_release_watch(watched[0])


def _fake_bms_provider(transient_failures=0):
    from platforms.bookmyshow import BookMyShowProvider

    class Session:
        def __init__(self):
            self.calls = []
            self.attempts = {}

        def get(self, url, headers=None, params=None, timeout=None):
            self.calls.append({"url": url, "params": params or {}})
            key = ((params or {}).get("eventCode"), (params or {}).get("dateCode"))
            self.attempts[key] = self.attempts.get(key, 0) + 1
            if self.attempts[key] <= transient_failures:
                return FakeResponse(503, {})
            self.attempts[key] = 0
            payload = build_payload([])
            payload["data"]["additionalData"]["eventCode"] = (params or {}).get("eventCode", "")
            payload["data"]["additionalData"]["dateCode"] = (params or {}).get("dateCode", "")
            return FakeResponse(200, payload)

    session = Session()
    provider = BookMyShowProvider(session=session, sleeper=lambda _seconds: None)
    return provider, session


@pytest.mark.parametrize(("intervals", "expected"), [
    ([5], (133, 21, 10, 90, 10, 2)),
    ([5, 5], (253, 31, 10, 90, 20, 4)),
    ([5, 5, 5], (283, 41, 10, 90, 30, 6)),
    ([5] * 5, (343, 61, 10, 90, 50, 10)),
    ([2, 5, 5, 10, 10], (413, 86, 30, 70, 55, 10)),
])
def test_segment_capacity_counts(firestore_worker, intervals, expected, monkeypatch, capsys):
    w = firestore_worker
    provider, session = _fake_bms_provider()
    monkeypatch.setattr(checker, "fetch_listing", real_fetch_listing)
    monkeypatch.setattr(checker, "get_provider", lambda _slug: provider)
    monkeypatch.setattr(worker, "require_worker_backend", lambda **_kwargs: "firestore")
    monitors = []
    for i, interval in enumerate(intervals):
        monitor = _capacity_monitor(f"Capacity {i}", until=w.now + timedelta(days=2),
                                    interval=interval, index=i)
        monitors.append(monitor)
        w.seed(monitor, checked=False)
    if intervals == [2, 5, 5, 10, 10]:
        _assert_allu_dolby_is_five_minutes(monitors)
    clock = Clock(w.now)
    reset_memory()
    w.reset()
    result = worker.run_loop(max_minutes=50, poll_seconds=30, use_git=False, chain=False,
                             clock=clock, sleeper=clock.sleep, notifier=lambda m, c: None)
    queries = sum(n for _, n, _ in w.queries())
    query_reads = sum(max(1, n) for _, n, _ in w.queries())
    reads = _read_total(w)
    fetches = sum(report.fetches for report in result.reports)
    due_ticks = sum(bool(report.checked) for report in result.reports)
    monitor_checks = sum(len(report.checked) for report in result.reports)
    state_gets = sum(path.startswith("/monitor_state/") for path in w.get_paths())
    gate_reads = sum(path == f"/worker_runtime/{COOLDOWN_DOC}" for path in w.get_paths())
    assert gate_reads == len(session.calls)          # once before each request

    # A worker handover starts the supervisor, whose first health snapshot
    # reads the ACTIVE query plus one state document for each active monitor.
    before_handover = _read_total(w)
    outcome = _supervise(clock)
    handover_reads = _read_total(w) - before_handover
    with capsys.disabled():
        print(f"CAPACITY intervals={intervals} ticks={result.ticks} query_docs={queries} "
              f"query_reads={query_reads} gets={w.gets()} transaction_reads={w.transaction_reads()} "
              f"reads={reads} writes={w.writes()} listing_fetches={fetches} "
              f"bms_http_requests={len(session.calls)} gate_reads={gate_reads} "
              f"handover_snapshot_reads={handover_reads} due_ticks={due_ticks} "
              f"monitor_checks={monitor_checks} state_gets={state_gets}")
    assert result.failed_ticks == 0
    assert outcome.verdict == "healthy"
    expected_reads, expected_writes, expected_fetches, expected_wakes, expected_checks, expected_handover = expected
    assert (reads, w.writes(), fetches, result.ticks, monitor_checks, handover_reads) == (
        expected_reads, expected_writes, expected_fetches, expected_wakes, expected_checks, expected_handover)
    assert gate_reads == len(session.calls) == fetches
    if intervals == [2, 5, 5, 10, 10]:
        before = _read_total(w)
        assert _supervise(clock, after_run_id=None).verdict == "healthy"
        assert _read_total(w) - before == 10
        before = _read_total(w)
        _, watched_states, unknown = watchdog._read_store(clock.now)
        assert len(watched_states) == 5 and not unknown
        assert _read_total(w) - before == 10
        before = _read_total(w)
        assert len(state.load_states_for([monitor.id for monitor in monitors])) == 5
        assert _read_total(w) - before == 5
        assert round((reads + handover_reads) * 28.8 + 14_400 + 61 + 960) == 27603


@pytest.mark.parametrize(("retries", "expected_reads", "expected_total"), [
    (0, 438, 28323),
    (1, 493, 29907),
    (2, 548, 31491),
])
def test_incompatible_mixed_keys_capacity_counts(firestore_worker, retries, expected_reads,
                                                 expected_total, monkeypatch, capsys):
    w = firestore_worker
    provider, session = _fake_bms_provider(transient_failures=retries)
    monkeypatch.setattr(checker, "fetch_listing", real_fetch_listing)
    monkeypatch.setattr(checker, "get_provider", lambda _slug: provider)
    monkeypatch.setattr(worker, "require_worker_backend", lambda **_kwargs: "firestore")
    monitors = []
    for i, interval in enumerate([2, 5, 5, 10, 10]):
        monitor = _capacity_monitor(f"Incompatible {i}", until=w.now + timedelta(days=2),
                                    interval=interval, index=i)
        if i != 1:
            monitor.movie = replace(monitor.movie, event_code=f"ET{i + 1:08d}")
        monitors.append(monitor)
        w.seed(monitor, checked=False)
    _assert_allu_dolby_is_five_minutes(monitors)
    clock = Clock(w.now)
    reset_memory()
    w.reset()
    result = worker.run_loop(max_minutes=50, poll_seconds=30, use_git=False, chain=False,
                             clock=clock, sleeper=clock.sleep, notifier=lambda m, c: None)
    reads = _read_total(w)
    fetches = sum(report.fetches for report in result.reports)
    monitor_checks = sum(len(report.checked) for report in result.reports)
    gate_reads = sum(path == f"/worker_runtime/{COOLDOWN_DOC}" for path in w.get_paths())
    assert fetches == 55
    assert gate_reads == len(session.calls) == fetches * (retries + 1)
    assert result.failed_ticks == 0

    before_handover = _read_total(w)
    outcome = _supervise(clock)
    handover_reads = _read_total(w) - before_handover
    with capsys.disabled():
        print(f"CAPACITY incompatible mixed retries={retries} ticks={result.ticks} reads={reads} writes={w.writes()} "
              f"listing_fetches={fetches} bms_http_requests={len(session.calls)} "
              f"gate_reads={gate_reads} handover_snapshot_reads={handover_reads} "
              f"monitor_checks={monitor_checks}")
    assert (reads, w.writes(), fetches, result.ticks, monitor_checks, handover_reads) == (
        expected_reads, 86, 55, 70, 55, 10)
    assert outcome.verdict == "healthy"
    assert round((reads + handover_reads) * 28.8 + 14_400 + 61 + 960) == expected_total
    # Inside the free 50,000 a day.
    assert expected_total + 2 * len(session.calls) * 28.8 < 50_000
    assert round(w.writes() * 28.8) == 2_477


@pytest.mark.parametrize(("retries", "expected_reads", "expected_http", "expected_total"), [
    (1, 443, 60, 28467),
    (2, 473, 90, 29331),
])
def test_mixed_retry_stress_capacity_counts(firestore_worker, retries, expected_reads,
                                             expected_http, expected_total, monkeypatch, capsys):
    w = firestore_worker
    provider, session = _fake_bms_provider(transient_failures=retries)
    monkeypatch.setattr(checker, "fetch_listing", real_fetch_listing)
    monkeypatch.setattr(checker, "get_provider", lambda _slug: provider)
    monkeypatch.setattr(worker, "require_worker_backend", lambda **_kwargs: "firestore")
    monitors = []
    for i, interval in enumerate([2, 5, 5, 10, 10]):
        monitor = _capacity_monitor(f"Retry stress {i}", until=w.now + timedelta(days=2),
                                    interval=interval, index=i)
        monitors.append(monitor)
        w.seed(monitor, checked=False)
    _assert_allu_dolby_is_five_minutes(monitors)
    clock = Clock(w.now)
    reset_memory()
    w.reset()
    result = worker.run_loop(max_minutes=50, poll_seconds=30, use_git=False, chain=False,
                             clock=clock, sleeper=clock.sleep, notifier=lambda m, c: None)
    reads = _read_total(w)
    fetches = sum(report.fetches for report in result.reports)
    monitor_checks = sum(len(report.checked) for report in result.reports)
    gate_reads = sum(path == f"/worker_runtime/{COOLDOWN_DOC}" for path in w.get_paths())
    assert result.failed_ticks == 0
    assert (reads, w.writes(), fetches, len(session.calls), gate_reads, monitor_checks) == (
        expected_reads, 86, 30, expected_http, expected_http, 55)

    before_handover = _read_total(w)
    outcome = _supervise(clock)
    handover_reads = _read_total(w) - before_handover
    with capsys.disabled():
        print(f"CAPACITY mixed transient_retries={retries} reads={reads} writes={w.writes()} "
              f"listing_fetches={fetches} bms_http_requests={len(session.calls)} "
              f"gate_reads={gate_reads} handover_snapshot_reads={handover_reads} "
              f"monitor_checks={monitor_checks}")
    assert handover_reads == 10
    assert outcome.verdict == "healthy"
    assert round((reads + handover_reads) * 28.8 + 14_400 + 61 + 960) == expected_total


def test_held_segment_capacity_counts(firestore_worker, monkeypatch, capsys):
    w = firestore_worker
    provider, session = _fake_bms_provider()
    monkeypatch.setattr(checker, "fetch_listing", real_fetch_listing)
    monkeypatch.setattr(checker, "get_provider", lambda _slug: provider)
    monkeypatch.setattr(worker, "require_worker_backend", lambda **_kwargs: "firestore")
    monitors = []
    for i, interval in enumerate([2, 5, 5, 10, 10]):
        monitor = _capacity_monitor(f"Held {i}", until=w.now + timedelta(days=2),
                                    interval=interval, index=i)
        monitors.append(monitor)
        w.seed(monitor, checked=True)
    _assert_allu_dolby_is_five_minutes(monitors)
    w.docs.setdefault("worker_runtime", {})[COOLDOWN_DOC] = Cooldown(
        until=w.now + timedelta(days=1), open=True, strikes=2, pause_s=86400,
        last_429_at=w.now, hold_started_at=w.now).to_dict()
    reset_memory()
    clock = Clock(w.now)
    w.reset()
    result = worker.run_loop(max_minutes=50, poll_seconds=30, use_git=False, chain=False,
                             clock=clock, sleeper=clock.sleep, notifier=lambda m, c: None)
    reads = sum(max(1, n) for _, n, _ in w.queries()) + w.gets() + w.transaction_reads() + w.counts()
    with capsys.disabled():
        print(f"CAPACITY held ticks={result.ticks} reads={reads} writes={w.writes()} "
              f"gate_writes={w.gate_writes()} listing_fetches={sum(r.fetches for r in result.reports)}")
    assert result.failed_ticks == 0
    assert (reads, w.writes(), w.gate_writes(), result.ticks) == (342, 1, 0, 100)
    assert not session.calls
    assert sum(r.fetches for r in result.reports) == sum(len(r.checked) for r in result.reports) == 0


def test_mixed_segment_with_real_discovery_capacity_counts(firestore_worker, monkeypatch, capsys):
    """The mixed workload with the real sibling discovery instead of the
    fixture's stub: what discovery adds to a segment's Firestore cost. The
    fake BookMyShow answers every request with an empty listing payload, so
    discovery finds nothing new — its bookkeeping reads are what is counted."""
    from monitor import discovery

    w = firestore_worker
    provider, session = _fake_bms_provider()
    monkeypatch.setattr(checker, "fetch_listing", real_fetch_listing)
    monkeypatch.setattr(checker, "get_provider", lambda _slug: provider)
    monkeypatch.setattr(discovery, "get_provider", lambda _slug: provider, raising=False)
    monkeypatch.setattr(checker, "discover_siblings", discovery.discover_siblings)
    monkeypatch.setattr(worker, "require_worker_backend", lambda **_kwargs: "firestore")
    for i, interval in enumerate([2, 5, 5, 10, 10]):
        w.seed(_capacity_monitor(f"Capacity {i}", until=w.now + timedelta(days=2), interval=interval, index=i),
               checked=False)
    clock = Clock(w.now)
    reset_memory()
    w.reset()
    result = worker.run_loop(max_minutes=50, poll_seconds=30, use_git=False, chain=False,
                             clock=clock, sleeper=clock.sleep, notifier=lambda m, c: None)
    reads = _read_total(w)
    worker_docs = sum(p.startswith("/worker_runtime/") and not p.endswith(COOLDOWN_DOC) for p in w.get_paths())
    with capsys.disabled():
        print(f"CAPACITY mixed+discovery reads={reads} writes={w.writes()} ticks={result.ticks} "
              f"bms_http_requests={len(session.calls)} discovery_doc_gets={worker_docs}")
    assert result.failed_ticks == 0
    assert (reads, w.writes()) == (473, 86)       # +60 reads a segment over the stubbed 413


@pytest.mark.parametrize("count", [1, 2, 3, 5])
def test_independent_five_minute_movies(firestore_worker, count, monkeypatch, capsys):
    from statistics import median, quantiles

    w = firestore_worker
    provider, session = _fake_bms_provider()
    monkeypatch.setattr(checker, "fetch_listing", real_fetch_listing)
    monkeypatch.setattr(checker, "get_provider", lambda slug: provider)
    monkeypatch.setattr(worker, "require_worker_backend", lambda **kw: "firestore")
    for i in range(count):
        monitor = _capacity_monitor(f"Film {i}", until=w.now + timedelta(days=2), interval=5, index=i)
        monitor.movie = replace(monitor.movie, event_code=f"ET{i+1:08d}", title=f"Film {i}")
        w.seed(monitor, checked=False)
    clock = Clock(w.now)
    reset_memory()
    w.reset()
    times = {}
    original = worker.run_once

    def observe(*args, **kwargs):
        report = original(*args, **kwargs)
        for mid in report.checked:
            times.setdefault(mid, []).append(clock.now)
        return report

    monkeypatch.setattr(worker, "run_once", observe)
    result = worker.run_loop(max_minutes=50, poll_seconds=30, use_git=False, chain=False,
                             clock=clock, sleeper=clock.sleep, notifier=lambda m, c: None)
    assert not result.failed_ticks and not any(r.failed for r in result.reports)
    assert len(times) == count and all(len(t) == 10 for t in times.values())
    gaps = [(b-a).total_seconds() for t in times.values() for a, b in zip(t, t[1:])]
    assert (median(gaps), quantiles(gaps, n=100)[94], max(gaps)) == (300, 300, 300)
    assert len(session.calls) == count * 10
    with capsys.disabled():
        print(f"{count} films, {len(session.calls)} requests, {_read_total(w)} reads, {w.writes()} writes")
