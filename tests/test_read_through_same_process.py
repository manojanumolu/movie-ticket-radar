"""One running process: a failing publication of one data file must not stop
the read-through from refreshing the others (the worker's state and history).

Everything here happens in this single process, through the real
``push_to_github``, ``publish_status`` and ``sync_from_github``, against an
in-memory GitHub whose updates of chosen files fail while reads keep working.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from config import store

pytestmark = pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning")

#: The real mirror, captured at import (collection) time: tests/conftest.py
#: replaces it with a no-op for every test; here it runs against the fake.
REAL_PUSH = store.push_to_github


class GitHub:
    """Readable throughout; updates of the files in ``refuse`` fail."""

    class Error(Exception):
        pass

    def __init__(self):
        self.files: dict[str, str] = {}
        self.refuse: set[str] = set()
        self.updates: list[str] = []

    # PyGithub's surface as config.store uses it
    def module(self):
        github = type(sys)("github")
        outer = self

        class Repo:
            full_name = "fake/repo"

            def get_contents(self, rel):
                name = rel.rsplit("/", 1)[-1]
                if name not in outer.files:
                    raise outer.Error("404 Not Found")
                return type("C", (), {"decoded_content": outer.files[name].encode("utf-8"), "sha": "s"})()

            def update_file(self, rel, message, body, sha):
                self._store(rel, body)

            def create_file(self, rel, message, body):
                self._store(rel, body)

            def _store(self, rel, body):
                name = rel.rsplit("/", 1)[-1]
                if name in outer.refuse:
                    raise outer.Error("503 fixture GitHub refuses the update")
                outer.files[name] = body
                outer.updates.append(name)

        github.Github = lambda token: type("G", (), {"get_repo": lambda s, n: Repo()})()
        github.GithubException = self.Error
        return github


def text(payload) -> str:
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


@pytest.fixture
def setup(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    gh = GitHub()
    monkeypatch.setitem(sys.modules, "github", gh.module())
    monkeypatch.setattr(store, "push_to_github", REAL_PUSH)
    monkeypatch.setattr(store, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(store, "DATA_DIR", data)
    monkeypatch.setattr(store, "running_in_actions", lambda: False)
    monkeypatch.setattr(store, "github_token", lambda: "fixture-token")
    monkeypatch.setattr(store, "_mirror_broken", False)
    monkeypatch.setattr(store, "_last_sync_at", 0.0)
    monkeypatch.setattr(store, "_publish_failing", set())
    # Everything published and in agreement to begin with.
    for name, payload in (("monitors.json", [{"id": "m", "status": "ACTIVE"}]),
                          ("state.json", {"m": {"last_check_at": "2026-12-11T10:00:00+05:30"}}),
                          ("history.json", [{"kind": "CHECK", "at": "10:00"}])):
        store.write_json(data / name, payload, mirror=True)
        assert gh.files[name] == text(payload) and not store.local_pending(data / name)
    return gh, data


def test_a_failing_publication_does_not_freeze_the_other_files(setup):
    gh, data = setup
    monitors = data / "monitors.json"
    # 1. A local monitors.json write lands; its publication fails.
    gh.refuse.add("monitors.json")
    stopped = [{"id": "m", "status": "STOPPED"}]
    store.write_json(monitors, stopped, mirror=True)
    assert store._mirror_broken is True and store.local_pending(monitors)
    marker_before = store._marker_path(monitors).read_bytes()
    # 2. GitHub stays readable; the worker commits newer state and history.
    newer_state = {"m": {"last_check_at": "2026-12-11T10:05:00+05:30"}}
    newer_history = [{"kind": "CHECK", "at": "10:05"}, {"kind": "CHECK", "at": "10:00"}]
    gh.files["state.json"] = text(newer_state)
    gh.files["history.json"] = text(newer_history)
    # 3. Same process: the read-through retries monitors.json (fails again).
    assert store.sync_from_github(force=True) is True
    # The worker's observations are refreshed …
    assert (data / "state.json").read_text() == text(newer_state)
    assert (data / "history.json").read_text() == text(newer_history)
    # … and monitors.json stays protected, its marker intact.
    assert monitors.read_text() == text(stopped)
    assert gh.files["monitors.json"] == text([{"id": "m", "status": "ACTIVE"}])
    assert store._marker_path(monitors).read_bytes() == marker_before
    assert store._mirror_broken is True                          # the failure is still reported


def test_a_successful_retry_publishes_and_clears_and_reads_through(setup):
    gh, data = setup
    monitors = data / "monitors.json"
    gh.refuse.add("monitors.json")
    store.write_json(monitors, [{"id": "m", "status": "STOPPED"}], mirror=True)
    gh.refuse.clear()                                           # GitHub accepts updates again
    gh.files["state.json"] = text({"m": {"last_check_at": "later"}})
    assert store.sync_from_github(force=True) is True
    assert gh.files["monitors.json"] == monitors.read_text()    # the retry published it
    assert not store.local_pending(monitors) and store._mirror_broken is False
    assert json.loads((data / "state.json").read_text()) == {"m": {"last_check_at": "later"}}


def test_a_failing_publication_still_never_lets_the_stale_copy_in(setup):
    """Existing behaviour: GitHub's (stale) monitors.json never replaces the
    pending local write, sync after sync."""
    gh, data = setup
    monitors = data / "monitors.json"
    gh.refuse.add("monitors.json")
    store.write_json(monitors, [{"id": "m", "status": "STOPPED"}], mirror=True)
    for _ in range(3):
        store.sync_from_github(force=True)
        assert json.loads(monitors.read_text())[0]["status"] == "STOPPED"
        assert store.local_pending(monitors)


def test_an_inconsistent_marker_is_kept_while_the_other_files_refresh(setup):
    """A marker naming a body that never landed (a writer that died midway):
    kept byte for byte and never published, while state.json refreshes."""
    gh, data = setup
    monitors = data / "monitors.json"
    from config import filelock

    with filelock.locked(monitors):                             # what a writer dying midway leaves
        store._write_marker(monitors, {"generation": 99, "pending": store._sha(text([{"id": "x"}]))})
    marker_before = store._marker_path(monitors).read_bytes()
    gh.files["state.json"] = text({"m": {"last_check_at": "later"}})
    updates_before = list(gh.updates)
    store.sync_from_github(force=True)
    assert store._marker_path(monitors).read_bytes() == marker_before
    assert gh.updates == updates_before                         # nothing published
    assert json.loads((data / "state.json").read_text()) == {"m": {"last_check_at": "later"}}


# ── A failed attempt recorded late never overrides a newer success ───────
def test_a_late_failure_record_cannot_mark_a_successfully_published_file_failing(setup, monkeypatch):
    """Thread A's publication fails and A pauses exactly before recording
    that result; thread B publishes the same pending body successfully and
    records success; A resumes. The file must not end up marked failing,
    and a later read-through must refresh it from GitHub."""
    import threading

    from config import filelock

    gh, data = setup
    monitors = data / "monitors.json"
    stopped = [{"id": "m", "status": "STOPPED"}]
    store.write_json(monitors, stopped, mirror=False)            # pending, consistent
    key = store._file_key(monitors)

    real_push = store.push_to_github

    def push(path, body, message):                               # A's attempt fails, B's succeeds
        if threading.current_thread().name == "A":
            return False
        return real_push(path, body, message)
    monkeypatch.setattr(store, "push_to_github", push)

    a_paused, a_release = threading.Event(), threading.Event()

    class Tracking(set):
        """The failure record. Thread A pauses at the precise point: its
        failure is known and about to be recorded, not yet recorded."""

        def add(self, item):
            if threading.current_thread().name == "A":
                a_paused.set()
                assert a_release.wait(30)
            super().add(item)
    monkeypatch.setattr(store, "_publish_failing", Tracking())

    b_waiting, b_done = threading.Event(), threading.Event()
    real_locked = filelock.locked
    publish_lock = Path(str(monitors) + ".publish")

    def locked(path, **kw):
        if threading.current_thread().name == "B" and Path(path) == publish_lock:
            b_waiting.set()                                      # B is asking for the publish lock
        return real_locked(path, **kw)
    monkeypatch.setattr(filelock, "locked", locked)

    results, errors = {}, []

    def run(name):
        try:
            results[name] = store.publish_status(monitors, "chore: update monitors.json")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        if name == "B":
            b_done.set()

    a = threading.Thread(target=run, args=("A",), name="A")
    a.start()
    assert a_paused.wait(30)                                     # A failed; its record not yet written
    b = threading.Thread(target=run, args=("B",), name="B")
    b.start()
    assert b_waiting.wait(30)
    # Release A once B has either finished (A no longer holds the publish
    # lock) or is waiting on the publish lock A still holds.
    lock = filelock._lock_for(publish_lock)
    while not b_done.is_set() and lock.depth == 0:
        b_done.wait(0.01)
    a_release.set()
    a.join(30)
    b.join(30)
    assert not errors and not a.is_alive() and not b.is_alive()
    assert results == {"A": store.PUBLISH_FAILED, "B": store.PUBLISHED} or results["B"] == store.NOTHING_PENDING

    assert not store.local_pending(monitors)
    assert key not in store._publish_failing                     # the late failure did not win
    assert gh.files["monitors.json"] == text(stopped)
    # The worker commits newer data: the read-through refreshes the file.
    newer = [{"id": "m", "status": "EXPIRED"}]
    gh.files["monitors.json"] = text(newer)
    monkeypatch.setattr(filelock, "locked", real_locked)
    store.sync_from_github(force=True)
    assert monitors.read_text() == text(newer)


def test_a_stale_failing_entry_is_dropped_once_nothing_is_pending(setup):
    """Another process published the file (its marker cleared) after this
    process recorded a failure: the entry no longer protects anything and
    must not keep the file from reading through."""
    gh, data = setup
    monitors = data / "monitors.json"
    store._publish_failing.add(store._file_key(monitors))          # a failure recorded earlier
    assert not store.local_pending(monitors)                     # but nothing is pending now
    newer = [{"id": "m", "status": "EXPIRED"}]
    gh.files["monitors.json"] = text(newer)
    store.sync_from_github(force=True)
    assert monitors.read_text() == text(newer)
    assert store._file_key(monitors) not in store._publish_failing


def test_a_genuine_failure_is_still_tracked_and_protected(setup):
    gh, data = setup
    monitors = data / "monitors.json"
    gh.refuse.add("monitors.json")
    store.write_json(monitors, [{"id": "m", "status": "STOPPED"}], mirror=True)
    assert store._file_key(monitors) in store._publish_failing
    gh.files["state.json"] = text({"m": {"last_check_at": "later"}})
    store.sync_from_github(force=True)                           # retry fails again
    assert store._file_key(monitors) in store._publish_failing
    assert json.loads(monitors.read_text())[0]["status"] == "STOPPED" and store.local_pending(monitors)
    assert json.loads((data / "state.json").read_text()) == {"m": {"last_check_at": "later"}}
