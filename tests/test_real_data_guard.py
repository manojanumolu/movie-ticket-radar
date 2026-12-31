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


@pytest.fixture
def forgiven():
    """These attempts are the test: take them off the list afterwards."""
    yield
    assert conftest._WRITES, "nothing was refused"
    conftest._WRITES.clear()


@pytest.mark.parametrize("attempt", [
    lambda: open(REAL / "monitors.json", "w"),
    lambda: open(REAL / "monitors.json", "r+"),
    lambda: (REAL / "new.json").write_text("[]"),
    lambda: os.open(REAL / "state.json", os.O_WRONLY),
    lambda: os.replace(REAL / "state.json", REAL / "x.json"),
    lambda: os.remove(REAL / "history.json"),
    lambda: store.write_json(REAL / "history.json", [], mirror=False),
])
def test_every_way_to_write_is_refused(attempt, forgiven):
    before = conftest._real_data()
    with pytest.raises(PermissionError):
        attempt()
    assert conftest._real_data() == before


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
