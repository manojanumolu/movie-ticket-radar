"""Real Windows validation of config.filelock (run by the ``windows-filelock``
CI job on ``windows-latest``; skipped elsewhere).

Nothing here is simulated: the lock is ``msvcrt.locking`` on a real file,
contention comes from a second Python *process*, and the store write goes
through the real ``config.store.write_json`` and ``monitor.state`` JSON store.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.skipif(sys.platform != "win32", reason="real Windows locking; runs on the Windows CI job"),
    pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning"),
]

REPO = Path(__file__).resolve().parents[1]


def _holder(path: Path, ready: Path, hold: float) -> subprocess.Popen:
    """Another process that takes ``path``'s lock, says so, holds it for
    ``hold`` seconds, then releases it and exits."""
    script = textwrap.dedent(f"""
        import sys, time
        sys.path.insert(0, {str(REPO)!r})
        from pathlib import Path
        from config import filelock
        with filelock.locked({str(path)!r}):
            Path({str(ready)!r}).write_text("1")
            time.sleep({hold})
    """)
    child = subprocess.Popen([sys.executable, "-c", script])
    deadline = time.monotonic() + 20
    while not ready.exists():
        assert child.poll() is None, "the other process exited before taking the lock"
        assert time.monotonic() < deadline, "the other process never took the lock"
        time.sleep(0.02)
    return child


def test_the_windows_backend_is_the_one_in_use():
    from config import filelock

    try_lock, _ = filelock._os_backend()
    assert try_lock.__qualname__.startswith("_windows_backend")


def test_contention_with_another_process_then_release(tmp_path):
    from config import filelock

    path = tmp_path / "monitors.json"
    child = _holder(path, tmp_path / "ready", hold=1.5)
    try:
        started = time.monotonic()
        with filelock.locked(path, timeout=20):             # waits for the other process
            waited = time.monotonic() - started
        assert waited >= 0.5
    finally:
        assert child.wait(20) == 0
    with filelock.locked(path, timeout=1):                  # released: free at once
        pass


def test_timeout_while_another_process_holds_it(tmp_path):
    from config import filelock

    path = tmp_path / "monitors.json"
    child = _holder(path, tmp_path / "ready", hold=3)
    try:
        started = time.monotonic()
        with pytest.raises(filelock.LockTimeout):
            with filelock.locked(path, timeout=0.5):
                pass
        assert time.monotonic() - started < 2.5
    finally:
        assert child.wait(20) == 0


def test_reentrant_in_one_thread(tmp_path):
    from config import filelock

    path = tmp_path / "monitors.json"
    with filelock.locked(path):
        with filelock.locked(path):
            assert filelock.held(path)
    assert not filelock.held(path)


def test_a_real_store_write_waits_for_another_process_and_lands(tmp_path, monkeypatch):
    from config import store
    from monitor import state as state_mod
    from monitor.models import Monitor, MovieRef, TheatreTarget

    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    monkeypatch.setattr(state_mod, "MONITORS_FILE", data / "monitors.json")
    monkeypatch.setattr(state_mod, "STATE_FILE", data / "state.json")
    monkeypatch.setattr(state_mod, "_backend", lambda: state_mod._JsonStore())
    monkeypatch.setattr(store, "push_to_github", lambda *a, **k: False)
    monkeypatch.setattr(state_mod, "write_json",
                        lambda path, payload, *, mirror=True, message="": store.write_json(
                            Path(path), payload, mirror=False, message=message))
    state_mod.invalidate_cache()
    monitor = Monitor(movie=MovieRef(platform="bookmyshow", event_code="ET00000001", title="Film",
                                     region_code="HYD", region_slug="hyderabad"),
                      targets=[TheatreTarget("VEN1", "Venue", "Area", "Dolby Cinema")],
                      interval_minutes=10, monitor_until=datetime.now().astimezone() + timedelta(days=2),
                      notify_email="watcher@example.com")
    monitor.id = "mon-win"
    monitor.set_problem("FIRST_CHECK_NOT_STARTED", "fixture")
    state_mod._JsonStore().save_monitors([monitor], mirror=False)

    child = _holder(data / "monitors.json", tmp_path / "ready", hold=1.5)
    try:
        started = time.monotonic()
        stored = state_mod.record_retry(monitor.id, ok=True, mirror=False)
        waited = time.monotonic() - started
    finally:
        assert child.wait(20) == 0
    assert stored is not None and waited >= 0.5                       # it waited for the other process
    saved = json.loads((data / "monitors.json").read_text(encoding="utf-8"))
    assert saved[0]["id"] == "mon-win" and saved[0].get("problem") is None
    assert saved[0]["first_check_requested_at"]
