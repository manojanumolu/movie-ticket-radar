"""The GitHub read-through and mirror across real process boundaries.

Every step that matters runs in its own Python process
(``tests/_store_child.py``) on one shared data directory, with a shared
file-backed "GitHub" (``tests/fake_github_fs.py``). Nothing a parent process
remembers can help: what protects a local write is on disk, under the data
file's OS lock.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning")

HERE = Path(__file__).resolve().parent
CHILD = HERE / "_store_child.py"

OLD = [{"id": "mon-1", "status": "ACTIVE", "monitor_until": "2026-12-20T22:00:00+05:30"}]
STOPPED = [{"id": "mon-1", "status": "STOPPED", "monitor_until": "2026-12-20T22:00:00+05:30"}]
EXTENDED = [{"id": "mon-1", "status": "ACTIVE", "monitor_until": "2026-12-27T22:00:00+05:30"}]


def body(payload) -> str:
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


class World:
    """A data directory, a GitHub root and a control directory, shared by
    every child process."""

    def __init__(self, tmp_path: Path):
        self.root = tmp_path / "local"
        self.data = self.root / "data"
        self.data.mkdir(parents=True)
        self.github = tmp_path / "github"
        (self.github / "data").mkdir(parents=True)
        self.control = tmp_path / "control"
        self.control.mkdir()
        self.state = tmp_path / "state"                        # the markers: outside the data directory
        self.env = {**os.environ, "FAKE_GITHUB_ROOT": str(self.github), "FAKE_GITHUB_CONTROL": str(self.control),
                    "GITHUB_ACTIONS": "", "PYTHONDONTWRITEBYTECODE": "1", "TICKETRADAR_STATE_DIR": str(self.state)}

    # ── processes ─────────────────────────────────────────────────────
    def start(self, op: str, arg=None) -> subprocess.Popen:
        argv = [sys.executable, str(CHILD), str(self.root), op]
        if arg is not None:
            argv.append(arg if isinstance(arg, str) else json.dumps(arg))
        return subprocess.Popen(argv, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def run(self, op: str, arg=None, *, expect: int = 0) -> str:
        child = self.start(op, arg)
        out, err = child.communicate(timeout=60)
        assert child.returncode == expect, (op, child.returncode, out, err)
        lines = out.strip().splitlines()
        return lines[-1] if lines else ""                      # the op's own answer (logs come first)

    def write(self, payload, *, mirror=True, expect=0) -> str:
        return self.run("write", {"name": "monitors.json", "payload": payload, "mirror": mirror}, expect=expect)

    # ── GitHub and local state ────────────────────────────────────────
    def remote(self) -> str:
        return (self.github / "data" / "monitors.json").read_text(encoding="utf-8")

    def set_remote(self, payload) -> None:
        (self.github / "data" / "monitors.json").write_text(body(payload), encoding="utf-8")

    def local(self) -> str:
        return (self.data / "monitors.json").read_text(encoding="utf-8")

    def marker_path(self) -> Path:
        [path] = (self.state / "markers").glob("monitors.json.*.json")
        return path

    def marker(self) -> dict:
        return json.loads(self.marker_path().read_text(encoding="utf-8"))

    def switch(self, name: str, on: bool = True) -> None:
        path = self.control / name
        if on:
            path.write_text("1")
        else:
            path.unlink(missing_ok=True)

    def wait_for(self, name: str, child: subprocess.Popen | None = None, timeout: float = 30) -> None:
        deadline = time.monotonic() + timeout
        while not (self.control / name).exists():
            if child is not None and child.poll() is not None:
                raise AssertionError(f"child exited before {name}: {child.communicate()}")
            assert time.monotonic() < deadline, f"timed out waiting for {name}"
            time.sleep(0.02)


def test_markers_live_outside_the_data_directory_and_any_repository(world):
    assert not any(p.name.endswith(".local.json") or "mirror" in p.name for p in world.data.iterdir())
    assert world.state in world.marker_path().parents


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.write(OLD)                               # published: local and GitHub agree, nothing pending
    assert w.remote() == w.local() == body(OLD) and w.marker()["pending"] is None
    return w


# ── A. A restart never forgets an unmirrored local write ─────────────────
@pytest.mark.parametrize("how", ["mirror-failed", "mirror-skipped"])
def test_a_restarted_process_keeps_an_unmirrored_local_write(world, how):
    if how == "mirror-failed":
        world.switch("fail")
        world.write(STOPPED)                   # process A: local write, GitHub refuses; A exits
    else:
        world.write(STOPPED, mirror=False)     # process A: local write, mirror skipped; A exits
        world.switch("fail")                   # GitHub keeps refusing: its copy stays stale
    assert world.remote() == body(OLD)                                    # GitHub still has the old copy
    assert world.marker()["pending"] is not None                          # durable, on disk
    assert world.run("sync").strip() == "synced"                          # process B: a new process
    assert world.local() == body(STOPPED)                                 # the stale snapshot was refused
    assert world.marker()["pending"] is not None


# ── B. Separate processes interleaving a write and a stale fetch ─────────
@pytest.mark.parametrize("change", ["stop", "extension"])
def test_a_write_in_another_process_during_a_fetch_is_never_overwritten(world, change):
    """Deterministic: process B's read-through has taken GitHub's (old) copy
    and is paused mid-fetch; process A then writes locally and exits; B is
    released. A's write stands, and a later read-through in a third process
    refuses the stale copy too."""
    payload = STOPPED if change == "stop" else EXTENDED
    world.switch("fail")                                        # GitHub's copy stays the stale one
    world.switch("hold-read.monitors.json")
    b = world.start("sync")
    world.wait_for("reading.monitors.json", b)                  # B holds the stale copy
    world.write(payload, mirror=False)                          # A: local write, separate process
    world.switch("hold-read.monitors.json", on=False)           # B resumes with its stale copy
    out, err = b.communicate(timeout=60)
    assert b.returncode == 0, err
    assert "changed locally during the fetch" in out or "not in the repository yet" in out
    assert world.local() == body(payload)
    world.run("sync")                                           # a third process, later
    assert world.local() == body(payload) and world.remote() == body(OLD)


def test_interleaved_processes_many_times_never_lose_the_local_write(world):
    """Many rounds of a local write in one process racing read-throughs in
    others, with GitHub permanently stale: the newest local write survives
    every round."""
    world.switch("fail")
    for n in range(6):
        payload = [{**STOPPED[0], "round": n}]
        syncs = [world.start("sync") for _ in range(2)]
        world.write(payload)
        for s in syncs:
            s.communicate(timeout=60)
            assert s.returncode == 0
        assert world.local() == body(payload), n
    assert world.remote() == body(OLD)


# ── C. Publications cannot land out of order ─────────────────────────────
def test_an_older_publication_paused_cannot_overwrite_a_newer_one(world):
    """Process A's publication of STOPPED is paused inside GitHub's update.
    Process B writes EXTENDED locally and publishes. Then A resumes. GitHub
    must end with EXTENDED — never A's older STOPPED."""
    world.switch("hold.monitors.json")
    a = world.start("write", {"name": "monitors.json", "payload": STOPPED, "mirror": True})
    world.wait_for("waiting.monitors.json", a)                   # A is mid-publication
    b = world.start("write", {"name": "monitors.json", "payload": EXTENDED, "mirror": True})
    deadline = time.monotonic() + 30
    while world.local() != body(EXTENDED):                       # B's local write lands at once
        assert time.monotonic() < deadline and b.poll() is None
        time.sleep(0.02)
    time.sleep(0.3)
    assert b.poll() is None                                      # B's publication waits its turn
    world.switch("hold.monitors.json", on=False)                 # A resumes
    for child in (a, b):
        out, err = child.communicate(timeout=60)
        assert child.returncode == 0, err
    assert world.remote() == body(EXTENDED)                      # never the older one
    assert world.local() == body(EXTENDED)
    assert world.marker()["pending"] is None                     # verified, so cleared


def test_a_publication_whose_file_changes_meanwhile_publishes_the_newer_version(world):
    """A's publication is paused; the file is changed by a process that does
    not publish. When A resumes it does not clear pending for a body that is
    no longer the file — it publishes the newer version too."""
    world.switch("hold.monitors.json")
    a = world.start("write", {"name": "monitors.json", "payload": STOPPED, "mirror": True})
    world.wait_for("waiting.monitors.json", a)
    world.write(EXTENDED, mirror=False)
    world.switch("hold.monitors.json", on=False)
    out, err = a.communicate(timeout=60)
    assert a.returncode == 0, err
    assert world.remote() == body(EXTENDED) and world.marker()["pending"] is None


# ── D. Crashes and failures midway keep the protection ───────────────────
def test_a_crash_inside_publication_keeps_the_marker_and_a_later_publish_clears_it(world):
    world.switch("crash")
    world.write(STOPPED, expect=9)                               # dies inside the GitHub update
    world.switch("crash", on=False)
    assert world.local() == body(STOPPED) and world.marker()["pending"] is not None
    world.run("sync")                                            # a restarted process: stale copy refused
    assert world.local() == body(STOPPED)
    assert world.run("publish", "monitors.json").strip() == "published"
    assert world.remote() == body(STOPPED) and world.marker()["pending"] is None
    world.set_remote(EXTENDED)                                   # the worker commits newer data
    world.run("sync")
    assert world.local() == body(EXTENDED)                       # ordinary read-through resumes


def _publications(world) -> list[str]:
    log = world.github / "publications.log"
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def test_a_crash_after_the_marker_before_the_data_write_never_publishes_the_old_body(world):
    """The exact sequence: GitHub holds a newer value; a writer records the
    hash of a different intended value in the pending marker and dies before
    replacing the data file; a separate, restarted process runs publication
    recovery. The old local body must not be published, GitHub must keep its
    newer value, and the mismatched marker must stay as it was."""
    import hashlib

    world.set_remote(EXTENDED)                                   # 1. GitHub holds a newer value
    world.run("crash-after-marker", {"name": "monitors.json", "payload": STOPPED}, expect=9)   # 2-3.
    assert world.local() == body(OLD)                            # the data file was never replaced
    marker_before = world.marker()
    assert marker_before["pending"] == hashlib.sha256(body(STOPPED).encode("utf-8")).hexdigest()
    published_before = _publications(world)

    assert world.run("publish", "monitors.json") == "inconsistent"   # 4-5. a restarted process recovers

    assert world.remote() == body(EXTENDED)                      # 6. GitHub keeps the newer value
    assert world.marker() == marker_before                       # 7. the marker is not cleared or rewritten
    assert _publications(world) == published_before              # 8. nothing was published at all
    assert world.local() == body(OLD)                            # the evidence is left for recovery
    world.run("sync")                                            # and the read-through still refuses
    assert world.local() == body(OLD) and world.marker() == marker_before


def test_a_matching_marker_still_publishes_normally_after_a_restart(world):
    """Control: marker hash and local body agree (mirror skipped, process
    exits) — a restarted process publishes, verifies and clears."""
    world.write(STOPPED, mirror=False)
    published_before = len(_publications(world))
    assert world.run("publish", "monitors.json") == "published"
    assert world.remote() == body(STOPPED) and world.marker()["pending"] is None
    assert len(_publications(world)) == published_before + 1


def test_a_failed_publication_leaves_the_marker_until_one_succeeds(world):
    world.switch("fail")
    world.write(STOPPED)
    assert world.run("publish", "monitors.json").strip() == "pending"
    assert world.marker()["pending"] is not None
    world.switch("fail", on=False)
    assert world.run("publish", "monitors.json").strip() == "published"
    assert world.remote() == body(STOPPED) and world.marker()["pending"] is None


def test_an_unreadable_marker_is_treated_as_pending(world):
    world.write(STOPPED, mirror=False)
    world.marker_path().write_text("{not json")
    world.run("sync")
    assert world.local() == body(STOPPED)


# ── Control: genuinely current GitHub data still reads through ───────────
def test_a_genuinely_newer_github_copy_reads_through_in_a_new_process(world):
    world.set_remote(EXTENDED)
    assert world.run("sync").strip() == "synced"
    assert world.local() == body(EXTENDED) and world.marker()["pending"] is None


def test_a_pending_write_github_already_holds_is_cleared_by_the_read_through(world):
    world.write(STOPPED, mirror=False)
    world.set_remote(STOPPED)                                    # GitHub got it some other way
    world.run("sync")
    assert world.marker()["pending"] is None and world.local() == body(STOPPED)
