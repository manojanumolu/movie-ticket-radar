"""The suite cannot write the repository's ``data/`` files, which are
production's: the barrier of ``tests/conftest.py``, tried from each side."""

from __future__ import annotations

import os

import pytest

from config import store
from monitor.state import load_monitors, upsert_monitor
from tests import conftest
from tests.test_app import run

REAL = conftest.REAL_DATA


def test_the_barrier_stands_before_the_real_folder():
    """Asked with something that does nothing even if it did not: removing a
    folder that is not there."""
    assert conftest.GUARDED == REAL and REAL.is_dir()
    with pytest.raises(PermissionError, match="a test tried"):
        os.rmdir(REAL / "no-such-folder")
    assert conftest._WRITES
    conftest._WRITES.clear()


@pytest.mark.parametrize("attempt", [
    lambda d: open(d / "monitors.json", "w"),
    lambda d: open(d / "monitors.json", "r+"),
    lambda d: (d / "new.json").write_text("[]"),
    lambda d: os.open(d / "state.json", os.O_WRONLY),
    lambda d: os.replace(d / "state.json", d / "x.json"),
    lambda d: os.remove(d / "history.json"),
    lambda d: store.write_json(d / "history.json", [], mirror=False),
], ids=["write", "update", "create", "descriptor", "move", "delete", "the store"])
def test_every_way_to_write_is_refused(attempt, tmp_path, monkeypatch):
    """Against a copy, so that a barrier that fails costs nothing."""
    copy = tmp_path / "stand-in"
    copy.mkdir()
    for name in ("monitors.json", "state.json", "history.json"):
        (copy / name).write_text("[1]")
    monkeypatch.setattr(conftest, "GUARDED", copy)
    with pytest.raises(PermissionError, match="a test tried"):
        attempt(copy)
    assert conftest._WRITES
    conftest._WRITES.clear()
    assert {p.name: p.read_text() for p in copy.glob("*.json")} == dict.fromkeys(("monitors.json", "state.json", "history.json"), "[1]")


def test_reading_and_writing_elsewhere_go_on(tmp_path):
    assert (REAL / "monitors.json").read_text()
    (tmp_path / "x").write_text("ok")


def test_a_source_file_saved_during_the_suite_does_not_undo_the_isolation(make_monitor, monkeypatch):
    """What wrote three made-up monitors into the repository."""
    run()
    path = REAL.parent / "ui" / "detail.py"
    was = path.stat()
    try:
        os.utime(path, ns=(was.st_atime_ns, was.st_mtime_ns + 5_000_000_000))
        run()
        from monitor import state

        assert state.upsert_monitor is upsert_monitor, "the same module, with its patched paths"
        upsert_monitor(make_monitor(), mirror=False)
        run("My Monitors")
        assert len(load_monitors()) == 1
    finally:
        os.utime(path, ns=(was.st_atime_ns, was.st_mtime_ns))
