"""Regression tests for the final review of PR #32:

* HIGH-2 — every writer of the local JSON data files takes one
  cross-platform lock (``config.filelock``) across its whole fresh
  read-modify-write; ``write_json`` itself takes it too.
* HIGH-3B — a process-local cache is never proof that a GitHub fallback
  issue exists: GitHub is asked every time.
* HIGH-3C — several owed observations of one target are kept, each with
  its time, and settled only by an email that carried it.

(HIGH-1, the supervisor's running-successor shortcut, is in
``tests/test_supervisor.py``.)

Concurrency is genuine: real threads held inside a locked read-modify-write,
and a real second *process* holding the OS lock. No network, no real email.
"""

from __future__ import annotations

import contextlib
import json
import subprocess
import sys
import textwrap
import threading
import time
import types
from datetime import timedelta
from pathlib import Path

import pytest

from config import filelock
from config.firestore import FirestoreError  # noqa: F401 - re-exported for readers
from config.timezone import now_ist
from monitor import checker
from monitor import state as state_mod
from monitor.changes import Change, ChangeKind
from monitor.models import Availability, MonitorStatus
from tests.smtp_protocol import install_smtp
from tests.test_expedited_dolby_discovery import (  # noqa: F401 - fixtures (two autouse)
    ALLU_DOLBY, DOLBY, LIVE, BookMyShow, _allu_with_prior_state, bound_watch, firestore, github_issues, show,
    watch, worker_view)
from tests.test_high_reliability import crash_on, later

KEY = ALLU_DOLBY.key
REPO = Path(__file__).resolve().parents[1]

#: A thread that fails (an exception in a helper thread) fails its test.
pytestmark = pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning")


# ══════════════════════════════════════════════════════════════════════════
# HIGH-2 (a): the lock itself
# ══════════════════════════════════════════════════════════════════════════
def test_lock_files_live_outside_the_repository(tmp_path):
    lock = filelock.lock_path_for(REPO / "data" / "monitors.json")
    assert REPO not in lock.parents and lock.parent == filelock.LOCK_DIR
    assert filelock.lock_path_for(tmp_path / "a.json") != filelock.lock_path_for(tmp_path / "b.json")


def test_the_lock_is_reentrant_in_one_thread(tmp_path):
    path = tmp_path / "monitors.json"
    with filelock.locked(path):
        with filelock.locked(path):                       # a locked helper calling another
            assert filelock.held(path)
        assert filelock.held(path)
    assert not filelock.held(path)


def test_a_second_thread_waits_for_the_lock(tmp_path):
    path = tmp_path / "monitors.json"
    order = []
    inside = threading.Event()

    def holder():
        with filelock.locked(path):
            inside.set()
            time.sleep(0.3)
            order.append("holder-done")

    t = threading.Thread(target=holder)
    t.start()
    assert inside.wait(5)
    with filelock.locked(path):
        order.append("waiter-in")
    t.join(5)
    assert order == ["holder-done", "waiter-in"]


def test_a_lock_not_obtained_in_time_raises_instead_of_hanging(tmp_path):
    path = tmp_path / "monitors.json"
    inside, release = threading.Event(), threading.Event()

    def holder():
        with filelock.locked(path):
            inside.set()
            release.wait(5)

    t = threading.Thread(target=holder)
    t.start()
    assert inside.wait(5)
    try:
        with pytest.raises(filelock.LockTimeout):
            with filelock.locked(path, timeout=0.2):
                pass
    finally:
        release.set()
        t.join(5)


@pytest.mark.skipif(sys.platform == "win32", reason="the POSIX cross-process case; Windows below")
def test_another_process_holding_the_lock_blocks_this_one(tmp_path):
    """A genuinely separate process (its own interpreter) holds the OS lock:
    this process must wait for it."""
    path = tmp_path / "monitors.json"
    ready = tmp_path / "ready"
    script = textwrap.dedent(f"""
        import sys, time
        sys.path.insert(0, {str(REPO)!r})
        from pathlib import Path
        from config import filelock
        with filelock.locked({str(path)!r}):
            Path({str(ready)!r}).write_text("1")
            time.sleep(0.8)
    """)
    child = subprocess.Popen([sys.executable, "-c", script])
    try:
        deadline = time.monotonic() + 10
        while not ready.exists():
            assert time.monotonic() < deadline and child.poll() is None, "child never took the lock"
            time.sleep(0.02)
        started = time.monotonic()
        with filelock.locked(path, timeout=10):
            waited = time.monotonic() - started
        assert waited >= 0.3                                # it really waited for the other process
        with pytest.raises(filelock.LockTimeout):           # and a short timeout is honoured
            child2 = subprocess.Popen([sys.executable, "-c", script.replace("0.8", "2")])
            ready.unlink()
            while not ready.exists():
                time.sleep(0.02)
            with filelock.locked(path, timeout=0.2):
                pass
    finally:
        child.wait(10)
        with contextlib.suppress(NameError):
            child2.wait(10)


class FakeMsvcrt:
    """``msvcrt`` as the Windows C runtime behaves: ``locking`` on a region
    already locked through another handle fails at once with LK_NBLCK
    (OSError, EACCES), LK_UNLCK releases it. Shared by every handle, as the
    OS lock table is."""

    LK_UNLCK, LK_LOCK, LK_NBLCK, LK_RLCK, LK_NBRLCK = 0, 1, 2, 3, 4

    def __init__(self):
        self.owner: dict[int, int] = {}                      # byte offset -> fd holding it
        self.calls: list[tuple[str, int, int]] = []
        self.offsets: dict[int, int] = {}

    def locking(self, fd, mode, nbytes):
        import os

        offset = os.lseek(fd, 0, os.SEEK_CUR)
        self.calls.append((("unlock", "lock", "nblock", "rlock", "nbrlock")[mode], offset, nbytes))
        assert nbytes == 1 and offset == 0, "the lock is byte 0 of the lock file"
        if mode == self.LK_NBLCK:
            if offset in self.owner and self.owner[offset] != fd:
                raise PermissionError(13, "Permission denied")
            self.owner[offset] = fd
        elif mode == self.LK_UNLCK:
            assert self.owner.get(offset) == fd, "unlocking a region this handle does not hold"
            del self.owner[offset]
        else:
            raise AssertionError("only the non-blocking lock and unlock are used")


@pytest.fixture
def windows_lock(monkeypatch):
    """The Windows code path of config.filelock, chosen as on Windows
    (sys.platform == "win32"), over the msvcrt contract above."""
    fake = FakeMsvcrt()
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    monkeypatch.setattr(filelock, "_backend", filelock._select_backend("win32"))
    monkeypatch.setattr(filelock, "_registry", {})
    return fake


def test_windows_backend_is_selected_on_win32(monkeypatch):
    fake = FakeMsvcrt()
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    try_lock, unlock = filelock._select_backend("win32")
    assert try_lock.__qualname__.startswith("_windows_backend")
    fake_fcntl = types.SimpleNamespace(
        flock=lambda *args, **kwargs: None,
        LOCK_EX=1,
        LOCK_NB=2,
        LOCK_UN=8,
    )
    monkeypatch.setitem(sys.modules, "fcntl", fake_fcntl)
    assert filelock._select_backend("linux")[0].__qualname__.startswith("_posix_backend")


def test_windows_lock_and_unlock_byte_zero(windows_lock, tmp_path):
    path = tmp_path / "monitors.json"
    with filelock.locked(path):
        with filelock.locked(path):                          # re-entrant: no second OS lock
            pass
    assert [c[0] for c in windows_lock.calls] == ["nblock", "unlock"]
    assert windows_lock.owner == {}


def test_windows_contention_between_two_handles_waits_then_succeeds(windows_lock, tmp_path):
    """Two independent lock objects (as two processes would have) on one
    file: the second retries LK_NBLCK until the first unlocks."""
    path = tmp_path / "monitors.json"
    first = filelock._FileLock(filelock.lock_path_for(path))
    second = filelock._FileLock(filelock.lock_path_for(path))
    held, errors = threading.Event(), []

    def holder():
        # Acquired and released on this one thread — its owner.
        try:
            first.acquire(5)
            held.set()
            time.sleep(0.3)
            first.release()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
            held.set()

    t = threading.Thread(target=holder)
    t.start()
    assert held.wait(5)
    started = time.monotonic()
    second.acquire(5)                                        # retries LK_NBLCK until the holder lets go
    waited = time.monotonic() - started
    second.release()
    t.join(5)
    assert not errors and not t.is_alive()
    assert waited >= 0.2
    nblocks = [c for c in windows_lock.calls if c[0] == "nblock"]
    assert len(nblocks) >= 3                                 # retried while held
    assert windows_lock.owner == {}


def test_windows_contention_times_out(windows_lock, tmp_path):
    path = tmp_path / "monitors.json"
    first = filelock._FileLock(filelock.lock_path_for(path))
    second = filelock._FileLock(filelock.lock_path_for(path))
    first.acquire(5)
    try:
        with pytest.raises(filelock.LockTimeout):
            second.acquire(0.2)
    finally:
        first.release()


def test_windows_store_writes_go_through_the_lock(windows_lock, json_store, at):
    """The JSON store, on the Windows code path, writes under the lock."""
    monitor = watch(at, monitor_id="mon-w")
    state_mod._JsonStore().save_monitors([monitor], mirror=False)
    state_mod.record_retry(monitor.id, ok=True, at=at, mirror=False)
    assert ("nblock", 0, 1) in windows_lock.calls and windows_lock.owner == {}


# ══════════════════════════════════════════════════════════════════════════
# HIGH-2 (b): every JSON monitor-file writer under the same lock
# ══════════════════════════════════════════════════════════════════════════
def _plain_write(path, payload, *, mirror=True, message=""):
    # The real atomic writer, never mirrored to GitHub.
    from config import store

    store.write_json(Path(path), payload, mirror=False, message=message)


@pytest.fixture
def json_store(tmp_path, monkeypatch):
    from config import store

    monkeypatch.setattr(state_mod, "MONITORS_FILE", tmp_path / "monitors.json")
    monkeypatch.setattr(state_mod, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(state_mod, "SETTINGS_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(state_mod, "_HISTORY_FILE", tmp_path / "history.json")
    monkeypatch.setattr(store, "HISTORY_FILE", tmp_path / "history.json")
    monkeypatch.setattr(state_mod, "_backend", lambda: state_mod._JsonStore())
    monkeypatch.setattr(state_mod, "write_json", _plain_write)
    monkeypatch.setattr(store, "push_to_github", lambda *a, **k: None)
    state_mod.invalidate_cache()
    return tmp_path


def _file(json_store):
    return {m["id"]: m for m in json.loads((json_store / "monitors.json").read_text())}


def _hold_next_read(monkeypatch):
    """Pause the next strict read of the monitors file — taken under the
    lock — until released: the gap between read and write, held open."""
    entered, release = threading.Event(), threading.Event()
    real = state_mod._read_strict
    armed = [True]

    def read(path, kind):
        data = real(path, kind)
        if armed[0] and str(path) == str(state_mod.MONITORS_FILE):
            armed[0] = False
            entered.set()
            assert release.wait(10)
        return data
    monkeypatch.setattr(state_mod, "_read_strict", read)
    return entered, release


def _race(monkeypatch, first, second):
    """Run ``first`` until it has read the file under the lock, then start
    ``second``; ``second`` must not finish until ``first`` lets go."""
    entered, release = _hold_next_read(monkeypatch)
    errors, b_done = [], threading.Event()

    def run(fn, done=None):
        try:
            fn()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        if done is not None:
            done.set()

    a = threading.Thread(target=run, args=(first,))
    a.start()
    assert entered.wait(10)
    b = threading.Thread(target=run, args=(second, b_done))
    b.start()
    blocked = not b_done.wait(0.3)
    release.set()
    a.join(10); b.join(10)
    assert not errors, errors
    assert blocked, "the second writer did not wait for the lock"


@pytest.fixture
def pair(json_store, at):
    monitor, other = watch(at, monitor_id="mon-a"), watch(at, monitor_id="mon-b")
    monitor.set_problem("FIRST_CHECK_NOT_STARTED", "fixture")
    state_mod._JsonStore().save_monitors([monitor, other], mirror=False)
    state_mod.invalidate_cache()
    return monitor, other


def _edit_from_stale_page(monitor_id, **fields):
    """An alternate writer: the app saving its (now stale) page copy with
    one field edited — the ordinary ``upsert_monitor`` path."""
    def run():
        page = next(m for m in state_mod._JsonStore().load_monitors() if m.id == monitor_id)
        for key, value in fields.items():
            setattr(page, key, value)
        state_mod.upsert_monitor(page, mirror=False)
    return run


def test_retry_racing_an_alternate_writer_keeps_both(pair, at, monkeypatch):
    monitor, _ = pair
    _race(monkeypatch,
          lambda: state_mod.record_retry(monitor.id, ok=True, at=at, mirror=False),
          _edit_from_stale_page(monitor.id, interval_minutes=15))
    row = _file_of(monitor)
    assert row["interval_minutes"] == 15 and row.get("problem") is None and row["first_check_requested_at"]


def _file_of(monitor):
    return {m["id"]: m for m in json.loads(Path(state_mod.MONITORS_FILE).read_text())}[monitor.id]


def test_stop_racing_an_alternate_writer_keeps_both(pair, at, monkeypatch):
    monitor, _ = pair
    _race(monkeypatch,
          lambda: state_mod.stop_monitor(monitor.id, at=at, mirror=False),
          _edit_from_stale_page(monitor.id, interval_minutes=15))
    row = _file_of(monitor)
    assert row["status"] == MonitorStatus.STOPPED.value and row["interval_minutes"] == 15


def test_extension_racing_retry_keeps_both(pair, at, monkeypatch):
    monitor, _ = pair
    seen = monitor.monitor_until
    _race(monkeypatch,
          lambda: state_mod.extend_monitor_by(monitor.id, 3, seen_until=seen, at=at, mirror=False),
          lambda: state_mod.record_retry(monitor.id, ok=True, at=at, mirror=False))
    row = _file_of(monitor)
    assert row["monitor_until"] == (seen + timedelta(days=3)).isoformat()
    assert row.get("problem") is None and row["first_check_requested_at"]


def _discover_sibling(monitor_id):
    def run():
        state_mod.update_monitor_variants(
            monitor_id, lambda current: tuple(current) + (("ET00999999", "Dolby Cinema"),), mirror=False)
    return run


@pytest.mark.parametrize("operation", ["stop", "retry"])
@pytest.mark.parametrize("first", ["sibling", "operation"])
def test_sibling_discovery_racing_stop_or_retry_keeps_both(pair, at, monkeypatch, operation, first):
    monitor, _ = pair
    op = ((lambda: state_mod.stop_monitor(monitor.id, at=at, mirror=False)) if operation == "stop"
          else (lambda: state_mod.record_retry(monitor.id, ok=True, at=at, mirror=False)))
    sibling = _discover_sibling(monitor.id)
    _race(monkeypatch, *((sibling, op) if first == "sibling" else (op, sibling)))
    row = _file_of(monitor)
    if operation == "stop" and first == "operation":
        # Discovery judged the record as it is now — stopped — and wrote nothing.
        assert ["ET00999999", "Dolby Cinema"] not in row["movie"]["variants"]
    else:
        assert ["ET00999999", "Dolby Cinema"] in row["movie"]["variants"]
    if operation == "stop":
        assert row["status"] == MonitorStatus.STOPPED.value
    else:
        assert row.get("problem") is None


def test_two_unrelated_monitor_updates_from_stale_lists_keep_both(pair, at, monkeypatch):
    monitor, other = pair
    _race(monkeypatch,
          _edit_from_stale_page(monitor.id, interval_minutes=15),
          _edit_from_stale_page(other.id, interval_minutes=30))
    rows = _file(Path(state_mod.MONITORS_FILE).parent)
    assert rows[monitor.id]["interval_minutes"] == 15 and rows[other.id]["interval_minutes"] == 30


def test_a_worker_save_of_its_stale_list_does_not_undo_a_stop(pair, at):
    """The checker's own whole-list save (``save_monitors(stored, changed=…)``)
    writes only what it changed, onto the file as it is now."""
    monitor, other = pair
    tick = state_mod._JsonStore().load_monitors()                     # the worker's copy
    state_mod.stop_monitor(monitor.id, at=at, mirror=False)           # the app, meanwhile
    clamped = next(m for m in tick if m.id == other.id)
    clamped.interval_minutes = 10
    state_mod.save_monitors(tick, mirror=False, changed=[clamped])
    rows = _file(Path(state_mod.MONITORS_FILE).parent)
    assert rows[monitor.id]["status"] == MonitorStatus.STOPPED.value
    assert rows[other.id]["interval_minutes"] == 10


def test_expiry_never_expires_a_monitor_extended_meanwhile(json_store, at):
    monitor = watch(at, monitor_id="mon-e")
    monitor.monitor_until = at - timedelta(minutes=1)                  # past its end in this copy
    state_mod._JsonStore().save_monitors([monitor], mirror=False)
    stale = state_mod._JsonStore().load_monitors()
    raw = json.loads(Path(state_mod.MONITORS_FILE).read_text())
    raw[0]["monitor_until"] = (at + timedelta(days=2)).isoformat()    # extended in another tab
    Path(state_mod.MONITORS_FILE).write_text(json.dumps(raw))
    _, expired = state_mod.expire_due_monitors(stale, at=at, mirror=False)
    assert expired == [] and _file_of(monitor)["status"] == MonitorStatus.ACTIVE.value


@pytest.mark.parametrize("writer", ["save", "upsert", "variants", "expire"])
def test_a_deleted_monitor_is_never_recreated(pair, at, writer):
    monitor, other = pair
    page = next(m for m in state_mod._JsonStore().load_monitors() if m.id == monitor.id)
    Path(state_mod.MONITORS_FILE).write_text(json.dumps([other.to_dict()]))   # deleted elsewhere
    state_mod.invalidate_cache()
    if writer == "save":
        page.interval_minutes = 15
        state_mod.save_monitors([page], mirror=False, changed=[page])
    elif writer == "upsert":
        page.interval_minutes = 15
        state_mod.upsert_monitor(page, mirror=False)
    elif writer == "variants":
        assert _discover_sibling(monitor.id)() is None
    else:
        page.monitor_until = at - timedelta(minutes=1)
        state_mod.expire_due_monitors([page], at=at, mirror=False)
    assert set(_file(Path(state_mod.MONITORS_FILE).parent)) == {other.id}


def test_a_new_monitor_is_still_created(json_store, at):
    monitor = watch(at, monitor_id="mon-new")
    state_mod.upsert_monitor(monitor, mirror=False)
    assert monitor.id in _file(json_store)


@pytest.mark.parametrize("writer", ["save", "variants", "delete", "retry", "stop", "expire"])
def test_a_malformed_file_raises_and_is_never_overwritten(pair, at, writer):
    monitor, _ = pair
    page = next(m for m in state_mod._JsonStore().load_monitors() if m.id == monitor.id)
    Path(state_mod.MONITORS_FILE).write_text("[{broken")
    state_mod.invalidate_cache()
    with pytest.raises(state_mod.StoreWriteError):
        if writer == "save":
            state_mod.save_monitors([page], mirror=False, changed=[page])
        elif writer == "variants":
            _discover_sibling(monitor.id)()
        elif writer == "delete":
            state_mod._JsonStore().delete_monitor(monitor.id, mirror=False)
        elif writer == "retry":
            state_mod.record_retry(monitor.id, ok=True, at=at, mirror=False)
        elif writer == "stop":
            state_mod.stop_monitor(monitor.id, at=at, mirror=False)
        else:
            page.monitor_until = at - timedelta(minutes=1)
            state_mod.expire_due_monitors([page], at=at, mirror=False)
    assert Path(state_mod.MONITORS_FILE).read_text() == "[{broken"


@pytest.mark.parametrize("writer", ["save", "variants", "retry"])
def test_a_write_failure_raises_never_a_silent_success(pair, at, monkeypatch, writer):
    monitor, _ = pair
    before = Path(state_mod.MONITORS_FILE).read_text()

    def disk_full(*_a, **_k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(state_mod, "write_json", disk_full)
    page = next(m for m in state_mod._JsonStore().load_monitors() if m.id == monitor.id)
    page.interval_minutes = 15
    with pytest.raises(state_mod.StoreWriteError):
        if writer == "save":
            state_mod.save_monitors([page], mirror=False, changed=[page])
        elif writer == "variants":
            _discover_sibling(monitor.id)()
        else:
            state_mod.record_retry(monitor.id, ok=True, at=at, mirror=False)
    assert Path(state_mod.MONITORS_FILE).read_text() == before


def test_write_json_itself_waits_for_a_read_modify_write(pair, at, monkeypatch):
    """A writer that does not read first (any ``write_json`` caller, e.g. the
    GitHub read-through's replacement) still waits for the lock."""
    from config import store

    monitor, _ = pair
    _race(monkeypatch,
          lambda: state_mod.record_retry(monitor.id, ok=True, at=at, mirror=False),
          lambda: store.write_json(Path(state_mod.MONITORS_FILE), [], mirror=False))


def test_the_github_read_through_takes_the_same_lock(json_store, monkeypatch):
    from config import store

    seen = []
    real = filelock.locked

    @contextlib.contextmanager
    def spy(path, **kw):
        seen.append(Path(path).name)
        with real(path, **kw):
            yield
    monkeypatch.setattr(filelock, "locked", spy)
    src = Path(store.__file__).read_text()
    assert src.count("filelock.locked(path)") >= 2                     # write_json + read-through
    store.write_json(json_store / "monitors.json", [], mirror=False)
    assert "monitors.json" in seen


def test_every_monitor_file_write_in_the_json_store_is_locked():
    """Source audit: in _JsonStore, nothing writes the monitors file except
    through the locked, checked helper."""
    src = Path(state_mod.__file__).read_text()
    start = src.index("class _JsonStore:")
    end = src.index("_JSON = _JsonStore()")
    body = src[start:end]
    assert "write_json(MONITORS_FILE" not in body                       # only _write_checked, under the lock
    assert body.count("_write_checked(MONITORS_FILE") == body.count("_read_strict(MONITORS_FILE")


# ══════════════════════════════════════════════════════════════════════════
# HIGH-3B: GitHub is asked every time
# ══════════════════════════════════════════════════════════════════════════
SNAP = Change(ChangeKind.TICKETS_LIVE, "m", KEY, ALLU_DOLBY.venue_name, ALLU_DOLBY.fmt, "Avengers: Doomsday",
              Availability.SHOW_NOT_AVAILABLE, Availability.AVAILABLE, detected_at=now_ist()).to_dict()


@pytest.fixture
def gh(monkeypatch):
    from notifications import fallback
    from tests.test_email_fallback import FakeGitHub

    api = FakeGitHub()
    monkeypatch.setattr(fallback, "_published", {})
    return api


def _monitor(at):
    return watch(at)


def test_a_closed_issue_is_never_taken_for_a_live_one(gh, at):
    from notifications import fallback

    monitor = _monitor(at)
    assert fallback.publish_alert_status(monitor, KEY, SNAP, "uncertain", api=gh)
    gh.issues[0]["state"] = "closed"                                    # closed during this process
    assert fallback.publish_alert_status(monitor, KEY, SNAP, "uncertain", api=gh)
    assert len(gh.posts) == 2                                           # a new, open issue confirmed
    assert [i["state"] for i in gh.issues] == ["closed", "open"]


def test_the_process_cache_alone_never_answers(gh, at, monkeypatch):
    from notifications import fallback

    monitor = _monitor(at)
    assert fallback.publish_alert_status(monitor, KEY, SNAP, "uncertain", api=gh)
    gh.fail = True                                                      # GitHub now unreachable
    assert not fallback.publish_alert_status(monitor, KEY, SNAP, "uncertain", api=gh)


def test_an_unreadable_issue_list_is_ambiguous_not_absent(gh, at):
    from notifications import fallback

    def garbled(path, *, method="GET", data=None):
        if method == "GET":
            return {"message": "rate limited"}                          # not a list
        return gh(path, method=method, data=data)
    assert not fallback.publish_alert_status(_monitor(at), KEY, SNAP, "uncertain", api=garbled)
    assert gh.posts == []                                               # never a blind second issue


@pytest.mark.parametrize("step", ["POST", "PATCH"])
def test_a_create_or_update_failure_is_not_success(gh, at, step):
    from notifications import fallback

    monitor = _monitor(at)
    if step == "PATCH":
        assert fallback.publish_alert_status(monitor, KEY, SNAP, "failed", api=gh)

    def broken(path, *, method="GET", data=None):
        if method == step:
            raise TimeoutError("GitHub timed out")
        return gh(path, method=method, data=data)
    assert not fallback.publish_alert_status(monitor, KEY, SNAP, "uncertain", api=broken)


def test_an_unconfirmed_answer_is_not_success(gh, at):
    from notifications import fallback

    def vague(path, *, method="GET", data=None):
        if method == "POST":
            return {"message": "accepted?"}                             # no issue number
        return gh(path, method=method, data=data)
    assert not fallback.publish_alert_status(_monitor(at), KEY, SNAP, "uncertain", api=vague)


def test_repeated_publication_creates_no_duplicates(gh, at):
    from notifications import fallback

    monitor = _monitor(at)
    for _ in range(4):
        assert fallback.publish_alert_status(monitor, KEY, SNAP, "uncertain", api=gh)
    assert len(gh.posts) == 1 and gh.patches == []


@pytest.fixture
def tickets(monkeypatch, firestore, at):  # noqa: F811
    bms = BookMyShow(monkeypatch)
    bms.publish_dolby()
    allu, _ = _allu_with_prior_state(firestore, at)
    allu.bms = bms
    return allu


def target(firestore, monitor_id):  # noqa: F811
    return dict(firestore.docs[("monitor_state", monitor_id)]["targets"][KEY])


def observations(firestore, monitor_id):  # noqa: F811
    return target(firestore, monitor_id).get("observations", [])


def test_a_closed_issue_leaves_the_obligation_owed_until_a_live_one_is_confirmed(
        monkeypatch, firestore, at, tickets, github_issues):  # noqa: F811
    """End to end: the issue is published, then closed in the same worker
    process; the next obligation for it is not cleared from memory — a new
    open issue is created and confirmed first."""
    install_smtp(monkeypatch, ["auth_reject_close", "auth_reject_close"])
    checker.run_once(at=at, mirror=False)
    assert len(github_issues.posts) == 1
    github_issues.issues[0]["state"] = "closed"
    checker.run_once(at=at + timedelta(minutes=5), mirror=False)       # failed again, same observation
    assert len(github_issues.posts) == 2 and github_issues.issues[-1]["state"] == "open"
    assert all(not o["fallback"] for o in observations(firestore, tickets.id))


def test_a_lookup_failure_keeps_the_obligation(monkeypatch, firestore, at, tickets, github_issues):  # noqa: F811
    install_smtp(monkeypatch, ["auth_reject_close"])
    github_issues.fail = True
    checker.run_once(at=at, mirror=False)
    assert [o["fallback"] for o in observations(firestore, tickets.id)] == ["failed"]


# ══════════════════════════════════════════════════════════════════════════
# HIGH-3C: several owed observations of one target
# ══════════════════════════════════════════════════════════════════════════
def relist(monkeypatch, time_label, code):
    """BookMyShow now lists a different showtime for the watched target."""
    entry = dict(show(ALLU_DOLBY, "DOLBY CINEMA"), time=time_label, time_code=code)
    monkeypatch.setitem(LIVE, DOLBY, [entry])


def test_two_observations_of_one_target_are_both_kept_and_both_delivered(monkeypatch, firestore, at, tickets):  # noqa: F811
    smtp = install_smtp(monkeypatch, "confirmed")
    crash_on(monkeypatch, smtp, "CONNECT")                              # 1st observation, worker dies
    with pytest.raises(SystemExit):
        checker.run_once(at=at, mirror=False)
    first = observations(firestore, tickets.id)
    assert len(first) == 1
    relist(monkeypatch, "09:30 PM", "2130")                             # a different listing
    smtp = install_smtp(monkeypatch, "confirmed")
    crash_on(monkeypatch, smtp, "CONNECT")                              # 2nd observation before recovery completes
    later(monkeypatch, 11)
    with pytest.raises(SystemExit):
        checker.run_once(at=at + timedelta(minutes=5), mirror=False)
    both = observations(firestore, tickets.id)
    assert len(both) == 2                                               # the first is not overwritten
    assert both[0]["change"]["detected_at"] == first[0]["change"]["detected_at"]
    assert both[0]["change"]["time_labels"] != both[1]["change"]["time_labels"]
    # Restart with a fresh worker; tickets gone by now.
    state_mod.invalidate_cache()
    tickets_gone(tickets.bms)
    smtp = install_smtp(monkeypatch, "confirmed")
    later(monkeypatch, 25)
    checker.run_once(at=at + timedelta(minutes=10), mirror=False)
    assert smtp.accepted == 1
    body = smtp.message.decode("utf-8", "replace").replace("=\r\n", "")
    assert "WERE available" in body and "also seen here earlier" in body
    assert "observations" not in target(firestore, tickets.id)          # both settled by the email that carried both
    later(monkeypatch, 60)
    checker.run_once(at=at + timedelta(minutes=15), mirror=False)
    assert smtp.accepted == 1                                           # never again


def tickets_gone(bms):
    bms.dolby_published = bms.dolby_on_sale = False


def test_a_live_email_names_the_earlier_undelivered_observation(monkeypatch, firestore, at, tickets):  # noqa: F811
    smtp = install_smtp(monkeypatch, "confirmed")
    crash_on(monkeypatch, smtp, "CONNECT")
    with pytest.raises(SystemExit):
        checker.run_once(at=at, mirror=False)
    relist(monkeypatch, "09:30 PM", "2130")
    smtp = install_smtp(monkeypatch, "confirmed")
    later(monkeypatch, 11)
    checker.run_once(at=at + timedelta(minutes=5), mirror=False)
    body = smtp.message.decode("utf-8", "replace").replace("=\r\n", "")
    assert smtp.accepted == 1 and "TICKETS ARE LIVE" in body and "also seen here earlier" in body
    assert "observations" not in target(firestore, tickets.id)


def test_confirmed_delivery_settles_only_what_it_carried():
    ts = state_mod.TargetState()
    a = dict(SNAP, detected_at="2026-12-01T10:00:00+05:30")
    b = dict(SNAP, detected_at="2026-12-01T10:30:00+05:30", time_labels=["09:30 PM"])
    ts.observations = [{"change": a, "status": "uncertain", "fallback": "uncertain"}]
    ts.carry(b)                                                         # a is uncertain: never carried
    ts.settle_carried()
    assert [o["change"]["detected_at"] for o in ts.observations] == [a["detected_at"]]
    assert ts.observations[0]["status"] == "uncertain"                 # not marked delivered


def test_the_same_listing_seen_again_is_coalesced_keeping_its_first_sighting():
    ts = state_mod.TargetState()
    a = dict(SNAP, detected_at="2026-12-01T10:00:00+05:30")
    ts.carry(a)
    ts.fail_carried()
    again = dict(a, detected_at="2026-12-01T10:05:00+05:30")
    earlier = ts.carry(again)
    assert len(ts.observations) == 1 and earlier[0]["detected_at"] == a["detected_at"]
    assert ts.observations[0]["change"]["detected_at"] == a["detected_at"]         # first sighting kept
    assert ts.observations[0]["change"]["last_seen_at"] == again["detected_at"]    # latest recorded


def test_an_ambiguous_submission_is_never_resent_with_several_observations(
        monkeypatch, firestore, at, tickets, github_issues):  # noqa: F811
    smtp = install_smtp(monkeypatch, "confirmed")
    crash_on(monkeypatch, smtp, "CONNECT")
    with pytest.raises(SystemExit):
        checker.run_once(at=at, mirror=False)
    relist(monkeypatch, "09:30 PM", "2130")
    smtp = install_smtp(monkeypatch, "confirmed")
    crash_on(monkeypatch, smtp, "DATA")                                 # carried both; maybe handed over
    later(monkeypatch, 11)
    with pytest.raises(SystemExit):
        checker.run_once(at=at + timedelta(minutes=5), mirror=False)
    tickets_gone(tickets.bms)
    smtp = install_smtp(monkeypatch, "confirmed")
    for minutes in (25, 40):
        later(monkeypatch, minutes)
        checker.run_once(at=at + timedelta(minutes=minutes), mirror=False)
    assert smtp.accepted == 0 and "MAIL" not in smtp.commands          # never resent
    [issue] = github_issues.posts                                       # one issue naming both sightings
    assert "Email status: uncertain" in issue["body"] and "Also seen" in issue["body"]
    assert "observations" not in target(firestore, tickets.id)


def test_observations_survive_serialisation_and_a_new_process():
    ts = state_mod.TargetState()
    a = dict(SNAP, detected_at="2026-12-01T10:00:00+05:30")
    b = dict(SNAP, detected_at="2026-12-01T10:30:00+05:30", time_labels=["09:30 PM"])
    ts.carry(a)
    ts.fail_carried()
    ts.carry(b)
    ts.release_carried()                                               # the worker died before SMTP
    ms = state_mod.MonitorState()
    ms.targets[KEY] = ts
    raw = json.loads(json.dumps(ms.to_dict()))                         # through storage
    back = state_mod.MonitorState.from_dict(raw).targets[KEY]
    assert [o["change"]["detected_at"] for o in back.observations] == [a["detected_at"], b["detected_at"]]
    assert [o["status"] for o in back.observations] == ["owed", "owed"]
    assert [o["fallback"] for o in back.observations] == ["failed", ""]
    [record] = checker._owed_observations(state_mod.MonitorState(targets={KEY: back}), [])
    assert record.historical and record.detected_at.isoformat() == b["detected_at"]
    assert record.earlier == [a["detected_at"]]


def test_a_single_alert_record_from_an_earlier_build_is_read_as_one_observation():
    raw = {"availability": "AVAILABLE", "alert": dict(SNAP), "fallback": "failed"}
    [o] = state_mod.TargetState.from_dict(raw).observations
    assert o["status"] == "owed" and o["fallback"] == "failed" and o["change"]["venue_name"] == ALLU_DOLBY.venue_name
    assert state_mod.TargetState.from_dict({"availability": "UNKNOWN"}).observations == []   # main's records


def test_a_normal_live_alert_is_unchanged(monkeypatch, firestore, at, tickets):  # noqa: F811
    smtp = install_smtp(monkeypatch, "confirmed")
    checker.run_once(at=at, mirror=False)
    body = smtp.message.decode("utf-8", "replace").replace("=\r\n", "")
    assert smtp.accepted == 1 and "Subject: TICKETS ARE LIVE" in body
    assert "also seen here earlier" not in body and "WERE available" not in body
    assert target(firestore, tickets.id)["delivery"] == "sent"
    assert "observations" not in target(firestore, tickets.id)


# ══════════════════════════════════════════════════════════════════════════
# Final round · the GitHub read-through never overwrites a newer local write
# ══════════════════════════════════════════════════════════════════════════
class _Repo:
    """GitHub's contents API for ``data/*.json``: the copy it holds, and a
    hook run *during* the fetch — after the read-through has started, before
    it takes the local lock (the window in which a local write lands)."""

    def __init__(self, files):
        self.files = files
        self.during_fetch = {}

    def get_contents(self, rel):
        name = rel.rsplit("/", 1)[-1]
        hook = self.during_fetch.pop(name, None)
        body = self.files[name]
        if hook is not None:
            hook()
        return type("C", (), {"decoded_content": body.encode("utf-8"), "sha": "x"})()


@pytest.fixture
def read_through(tmp_path, monkeypatch, at):
    """A local data directory with one monitor, the repository holding the
    same files, and the real read-through and JSON store pointed at them."""
    from config import store

    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    monkeypatch.setattr(store, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(store, "DATA_DIR", data)
    monkeypatch.setattr(store, "running_in_actions", lambda: False)
    monkeypatch.setattr(store, "github_token", lambda: "token")
    monkeypatch.setattr(store, "_mirror_broken", False)
    monkeypatch.setattr(store, "_last_sync_at", 0.0)
    repo = _Repo({"state.json": "{}\n", "history.json": "[]\n"})

    def mirrored(path, body, message):                                     # GitHub accepts the write
        repo.files[path.name] = body
        return True
    monkeypatch.setattr(store, "push_to_github", mirrored)
    github = type(sys)("github")
    github.Github = lambda token: type("G", (), {"get_repo": lambda self, name: repo})()
    github.GithubException = Exception
    monkeypatch.setitem(sys.modules, "github", github)
    monkeypatch.setattr(state_mod, "MONITORS_FILE", data / "monitors.json")
    monkeypatch.setattr(state_mod, "STATE_FILE", data / "state.json")
    monkeypatch.setattr(state_mod, "_backend", lambda: state_mod._JsonStore())
    monkeypatch.setattr(state_mod, "write_json", lambda path, payload, *, mirror=True, message="":
                        store.write_json(Path(path), payload, mirror=mirror, message=message))
    state_mod.invalidate_cache()
    monitor = watch(at, monitor_id="mon-rt")
    state_mod._JsonStore().save_monitors([monitor], mirror=True)          # published and verified
    assert repo.files["monitors.json"] == (data / "monitors.json").read_text(encoding="utf-8")
    assert not store.local_pending(data / "monitors.json")
    (data / "state.json").write_text("{}\n")
    (data / "history.json").write_text("[]\n")
    return monitor, repo, data


def _row(data, monitor_id):
    return {m["id"]: m for m in json.loads((data / "monitors.json").read_text())}[monitor_id]


def test_a_stop_landing_during_the_fetch_survives_the_read_through(read_through, at):
    from config import store

    monitor, repo, data = read_through
    repo.during_fetch["monitors.json"] = lambda: state_mod.stop_monitor(monitor.id, at=at, mirror=True)
    store.sync_from_github(force=True)
    assert _row(data, monitor.id)["status"] == MonitorStatus.STOPPED.value      # not the stale ACTIVE copy


def test_an_extension_landing_during_the_fetch_survives_the_read_through(read_through, at):
    from config import store

    monitor, repo, data = read_through
    seen = monitor.monitor_until
    repo.during_fetch["monitors.json"] = lambda: state_mod.extend_monitor_by(
        monitor.id, 3, seen_until=seen, at=at, mirror=True)
    store.sync_from_github(force=True)
    assert _row(data, monitor.id)["monitor_until"] == (seen + timedelta(days=3)).isoformat()


def test_a_stop_racing_the_read_through_in_another_thread_survives(read_through, at):
    """Genuine threads: the read-through is held mid-fetch while the app's
    stop runs in another thread and completes; then the fetch finishes."""
    from config import store

    monitor, repo, data = read_through
    fetching, stopped = threading.Event(), threading.Event()

    def hold():
        fetching.set()
        assert stopped.wait(10)
    repo.during_fetch["monitors.json"] = hold
    sync = threading.Thread(target=lambda: store.sync_from_github(force=True))
    sync.start()
    assert fetching.wait(10)
    state_mod.stop_monitor(monitor.id, at=at, mirror=True)            # lands while the copy is in flight
    stopped.set()
    sync.join(10)
    assert not sync.is_alive()
    assert _row(data, monitor.id)["status"] == MonitorStatus.STOPPED.value


def test_a_local_change_not_yet_in_the_repository_is_never_replaced(read_through, at, monkeypatch):
    from config import store

    monitor, repo, data = read_through
    monkeypatch.setattr(store, "push_to_github", lambda path, body, message: False)   # mirror failed
    monkeypatch.setattr(store, "_mirror_broken", False)
    state_mod.stop_monitor(monitor.id, at=at, mirror=True)
    store.sync_from_github(force=True)                                  # the repository is still ACTIVE
    assert _row(data, monitor.id)["status"] == MonitorStatus.STOPPED.value
    repo.files["monitors.json"] = (data / "monitors.json").read_text()  # the repository catches up
    monkeypatch.setattr(store, "push_to_github", lambda path, body, message: True)    # GitHub works again
    store.sync_from_github(force=True)                                  # the retry verifies and clears
    assert not store.local_pending(data / "monitors.json")              # pending cleared


def test_a_genuinely_newer_repository_copy_still_reads_through(read_through, at):
    """The ordinary case is unchanged: the worker committed newer data and
    nothing local is pending — the local file takes the repository copy."""
    from config import store

    monitor, repo, data = read_through
    newer = json.loads(repo.files["monitors.json"])
    newer[0]["status"] = MonitorStatus.EXPIRED.value                    # the worker expired it
    repo.files["monitors.json"] = json.dumps(newer, indent=2) + "\n"
    repo.files["state.json"] = json.dumps({monitor.id: {"targets": {}}}) + "\n"
    assert store.sync_from_github(force=True) is True
    assert _row(data, monitor.id)["status"] == MonitorStatus.EXPIRED.value
    assert monitor.id in json.loads((data / "state.json").read_text())


# ══════════════════════════════════════════════════════════════════════════
# Final round · a fallback issue write needs explicit proof
# ══════════════════════════════════════════════════════════════════════════
@pytest.mark.parametrize("drop", ["state", "user", "body", "title"])
@pytest.mark.parametrize("step", ["POST", "PATCH"])
def test_a_partial_write_answer_with_only_an_issue_number_is_not_proof(gh, at, step, drop):
    from notifications import fallback

    monitor = _monitor(at)
    if step == "PATCH":
        assert fallback.publish_alert_status(monitor, KEY, SNAP, "failed", api=gh)

    def partial(path, *, method="GET", data=None):
        answer = gh(path, method=method, data=data)
        if method == step:
            answer = {k: v for k, v in answer.items() if k != drop}       # number kept, one field missing
        return answer
    assert not fallback.publish_alert_status(monitor, KEY, SNAP, "uncertain", api=partial)


@pytest.mark.parametrize("wrong", [("state", "closed"), ("user", {"login": "someone"}), ("body", "other")])
def test_a_write_answer_showing_the_wrong_value_is_not_proof(gh, at, wrong):
    from notifications import fallback

    def lying(path, *, method="GET", data=None):
        answer = gh(path, method=method, data=data)
        if method == "POST":
            answer = {**answer, wrong[0]: wrong[1]}
        return answer
    assert not fallback.publish_alert_status(_monitor(at), KEY, SNAP, "uncertain", api=lying)


@pytest.mark.parametrize("fresh", ["closed", "error", "other-body"])
def test_the_fresh_read_after_the_write_must_confirm_it(gh, at, fresh):
    from notifications import fallback

    def reread(path, *, method="GET", data=None):
        answer = gh(path, method=method, data=data)
        if method == "GET" and path.startswith("/issues/"):
            if fresh == "error":
                raise TimeoutError("GitHub timed out")
            answer = {**answer, **({"state": "closed"} if fresh == "closed" else {"body": "edited"})}
        return answer
    assert not fallback.publish_alert_status(_monitor(at), KEY, SNAP, "uncertain", api=reread)


def test_a_confirmed_write_is_verified_by_a_fresh_read(gh, at):
    from notifications import fallback

    reads = []

    def watching(path, *, method="GET", data=None):
        if method == "GET" and path.startswith("/issues/"):
            reads.append(path)
        return gh(path, method=method, data=data)
    assert fallback.publish_alert_status(_monitor(at), KEY, SNAP, "uncertain", api=watching)
    assert reads == ["/issues/1"]                                       # proof read back from GitHub


def test_a_partial_answer_keeps_the_stored_obligation(monkeypatch, firestore, at, tickets, github_issues):  # noqa: F811
    real = github_issues.__class__.__call__

    class Partial(github_issues.__class__):
        def __call__(self, path, *, method="GET", data=None):
            answer = real(self, path, method=method, data=data)
            return {"number": answer["number"]} if method == "POST" else answer
    github_issues.__class__ = Partial
    install_smtp(monkeypatch, ["auth_reject_close"])
    checker.run_once(at=at, mirror=False)
    assert [o["fallback"] for o in observations(firestore, tickets.id)] == ["failed"]   # still owed
