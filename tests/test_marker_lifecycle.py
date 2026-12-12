"""The pending-marker lifecycle across real processes: no operation may clear
a marker it did not validate, an inconsistent marker is never cleared or
rewritten, and no failure path clears one.

Each interleaving is staged with file barriers in the fake GitHub
(``hold.<name>`` / ``hold-read.<name>``: a child pauses at an exact point and
says so), never with sleeps. Markers are compared byte for byte.
"""

from __future__ import annotations

import time

import pytest

from config import filelock
from tests.test_read_through_processes import EXTENDED, OLD, STOPPED, World, body

pytestmark = pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning")

NEWER = [{"id": "mon-1", "status": "ACTIVE", "monitor_until": "2027-01-03T22:00:00+05:30"}]


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.write(OLD)                                   # published and verified: nothing pending
    assert w.remote() == w.local() == body(OLD) and w.marker()["pending"] is None
    return w


def raw(world) -> bytes:
    return world.marker_path().read_bytes()


def publications(world) -> list[str]:
    log = world.github / "publications.log"
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def finish(child, *, expect=0) -> str:
    out, err = child.communicate(timeout=60)
    assert child.returncode == expect, (out, err)
    lines = out.strip().splitlines()
    return lines[-1] if lines else ""


# ── A. A crashed writer's marker recorded during a publication survives ──
def test_a_publication_never_clears_a_marker_recorded_during_its_network_call(world):
    """A validates STOPPED and starts publishing; while A is inside GitHub's
    update, B records the hash of EXTENDED and dies before replacing the
    file. A's push and read-back succeed — and A must still not clear B's
    marker: it reports inconsistent, the marker byte for byte as B left it."""
    world.write(STOPPED, mirror=False)                          # consistent pending write
    world.switch("hold.monitors.json")
    a = world.start("publish", "monitors.json")
    world.wait_for("waiting.monitors.json", a)                  # A: validated, mid-network
    world.run("crash-after-marker", {"name": "monitors.json", "payload": EXTENDED}, expect=9)   # B
    left_by_b = raw(world)
    world.switch("hold.monitors.json", on=False)                # A's push and read-back succeed
    assert finish(a) == "inconsistent"
    assert raw(world) == left_by_b                              # never cleared, never rewritten
    assert world.local() == body(STOPPED)


# ── B. Read-through never clears an inconsistent marker ──────────────────
def test_a_read_through_never_clears_a_marker_naming_a_different_body(world):
    """The marker names EXTENDED (its writer died); the file and GitHub both
    hold OLD. GitHub matching the old body is no evidence about EXTENDED."""
    world.run("crash-after-marker", {"name": "monitors.json", "payload": EXTENDED}, expect=9)
    before = raw(world)
    assert world.remote() == world.local() == body(OLD)
    world.run("sync")
    assert raw(world) == before and world.local() == body(OLD)


# ── C. A marker changed after a publication validated it ─────────────────
@pytest.mark.parametrize("change", ["same-body-rewritten", "different-body"])
def test_a_marker_changed_during_publication_is_judged_afresh_not_cleared(world, change):
    world.write(STOPPED, mirror=False)
    world.switch("hold.monitors.json")
    a = world.start("publish", "monitors.json")
    world.wait_for("waiting.monitors.json", a)
    world.write(STOPPED if change == "same-body-rewritten" else EXTENDED, mirror=False)   # B: a full write
    changed = world.marker()
    world.switch("hold.monitors.json", on=False)
    assert finish(a) == "published"                             # only after revalidating B's marker
    expected = STOPPED if change == "same-body-rewritten" else EXTENDED
    assert world.remote() == world.local() == body(expected)
    assert world.marker() == {"generation": changed["generation"], "pending": None}


# ── D. A marker changed after a read-through took its snapshot ───────────
@pytest.mark.parametrize("change", ["crashed-writer", "completed-write"])
def test_a_marker_changed_during_read_through_is_left_alone(world, change):
    world.switch("hold-read.monitors.json")
    sync = world.start("sync")
    world.wait_for("reading.monitors.json", sync)               # snapshot taken, copy in flight
    if change == "crashed-writer":
        world.run("crash-after-marker", {"name": "monitors.json", "payload": EXTENDED}, expect=9)
    else:
        world.write(EXTENDED, mirror=False)
    after_change = raw(world)
    world.switch("hold-read.monitors.json", on=False)
    finish(sync)
    assert raw(world) == after_change                           # untouched by the read-through
    assert world.local() == body(OLD if change == "crashed-writer" else EXTENDED)


def test_a_publication_clearing_the_marker_during_a_read_through_never_lets_the_stale_copy_in(world):
    """R's read-through takes its snapshot of history.json while a pending
    marker is there (written by W after R's retry phase, so R never tried to
    publish it), then fetches GitHub's stale copy; while R is mid-fetch, A
    publishes and clears the marker (same generation). R must not take the
    cleared marker as licence to replace the newer local file."""
    h0, h1 = [{"kind": "CHECK", "at": "10:00"}], [{"kind": "CHECK", "at": "10:05"}]
    world.run("write", {"name": "history.json", "payload": h0, "mirror": True})
    world.run("write", {"name": "state.json", "payload": {}, "mirror": True})
    history_local = world.data / "history.json"
    history_remote = world.github / "data" / "history.json"
    world.switch("hold-read.state.json")                        # R pauses fetching state.json
    sync = world.start("sync")
    world.wait_for("reading.state.json", sync)                  # R: retry phase done, history not reached
    world.run("write", {"name": "history.json", "payload": h1, "mirror": False})   # W: pending, unpublished
    (world.control / "hold-read.history.json").write_text("1")  # R's fetch of history: the next read
    world.switch("hold-read.state.json", on=False)
    world.wait_for("reading.history.json", sync)                # R snapshotted the pending marker, holds stale h0
    assert world.run("publish", "history.json") == "published"  # A: h1 published, marker cleared
    world.switch("hold-read.history.json", on=False)
    finish(sync)
    assert history_local.read_text(encoding="utf-8") == body(h1)     # the stale copy was refused
    assert history_remote.read_text(encoding="utf-8") == body(h1)


# ── E. A fresh process recognises and keeps another's inconsistent marker ─
def test_a_fresh_process_keeps_an_inconsistent_marker_left_by_another(world):
    world.set_remote(NEWER)
    world.run("crash-after-marker", {"name": "monitors.json", "payload": EXTENDED}, expect=9)
    before, log = raw(world), publications(world)
    assert world.run("publish", "monitors.json") == "inconsistent"     # a new process
    world.run("sync")                                                   # another new process
    assert raw(world) == before and publications(world) == log
    assert world.remote() == body(NEWER) and world.local() == body(OLD)


# ── F. Ordinary success still clears ─────────────────────────────────────
def test_a_matching_marker_publishes_and_clears(world):
    world.write(STOPPED, mirror=False)
    assert world.run("publish", "monitors.json") == "published"
    assert world.remote() == body(STOPPED) and world.marker()["pending"] is None


def test_a_safe_read_through_clears_a_matching_marker(world):
    world.write(STOPPED, mirror=False)
    world.set_remote(STOPPED)
    world.run("sync")
    assert world.marker()["pending"] is None


def test_a_read_through_retries_an_owed_publication(world):
    """A mirror that failed is retried by the next read-through, through the
    same guarded publication — not only by a later write of that file."""
    world.switch("fail")
    world.write(STOPPED)                                        # mirror failed: owed
    world.switch("fail", on=False)
    world.run("sync")
    assert world.remote() == body(STOPPED) and world.marker()["pending"] is None


def test_the_read_through_retry_never_publishes_an_inconsistent_file(world):
    world.run("crash-after-marker", {"name": "monitors.json", "payload": EXTENDED}, expect=9)
    before, log = raw(world), publications(world)
    world.run("sync")
    assert raw(world) == before and publications(world) == log


# ── G. No failure path clears a pending marker ───────────────────────────
@pytest.mark.parametrize("failure", ["fail", "readback-mismatch.monitors.json", "apply-then-fail"])
def test_network_readback_and_ambiguous_failures_keep_the_marker(world, failure):
    world.write(STOPPED, mirror=False)
    before = raw(world)
    world.switch(failure)
    assert world.run("publish", "monitors.json") == "pending"
    assert raw(world) == before
    world.switch(failure, on=False)
    assert world.run("publish", "monitors.json") == "published"        # recovers once GitHub agrees
    assert world.remote() == body(STOPPED) and world.marker()["pending"] is None


def test_a_malformed_marker_is_kept_and_never_published(world):
    world.write(STOPPED, mirror=False)
    world.marker_path().write_bytes(b"{not json")
    log = publications(world)
    assert world.run("publish", "monitors.json") == "inconsistent"
    world.run("sync")
    assert world.marker_path().read_bytes() == b"{not json" and publications(world) == log


@pytest.mark.parametrize("pending_before", [False, True])
def test_a_failed_data_write_puts_the_marker_back_exactly(world, pending_before):
    if pending_before:
        world.write(STOPPED, mirror=False)
    before, local = raw(world), world.local()
    assert world.run("fail-data-write", {"name": "monitors.json", "payload": EXTENDED}) == "write-failed"
    assert raw(world) == before and world.local() == local      # as if the write never began


def test_a_failed_marker_write_changes_nothing(world):
    before, local = raw(world), world.local()
    assert world.run("fail-marker-write", {"name": "monitors.json", "payload": EXTENDED}) == "write-failed"
    assert raw(world) == before and world.local() == local


def test_a_publish_lock_timeout_keeps_the_marker(world):
    world.write(STOPPED, mirror=False)
    world.switch("hold.monitors.json")
    a = world.start("publish", "monitors.json")                 # holds the publish lock, paused
    world.wait_for("waiting.monitors.json", a)
    before = raw(world)
    assert world.run("publish-short-timeout", "monitors.json") == "lock-timeout"
    assert raw(world) == before
    world.switch("hold.monitors.json", on=False)
    assert finish(a) == "published"


# ── The lock order: no publication while holding the data lock ───────────
def test_a_write_under_the_data_lock_never_waits_for_the_publish_lock_while_holding_it(world):
    """A publisher holds the publish lock and needs the data lock for its
    post-network check; a store read-modify-write holds the data lock and
    writes with mirroring. If the writer waited for the publish lock while
    still holding the data lock, both would stall until timeout. The data
    lock must be free while the writer's publication waits."""
    world.write(STOPPED, mirror=False)
    world.switch("hold.monitors.json")
    a = world.start("publish", "monitors.json")
    world.wait_for("waiting.monitors.json", a)                  # A holds the publish lock
    x = world.start("locked-write", {"name": "monitors.json", "payload": NEWER})
    deadline = time.monotonic() + 30
    while world.local() != body(NEWER):                         # X's local write lands
        assert time.monotonic() < deadline and x.poll() is None
        time.sleep(0.02)
    # The data lock is free although X still owes its publication.
    with filelock.locked(world.data / "monitors.json", timeout=5):
        pass
    world.switch("hold.monitors.json", on=False)
    finish(a)
    out = finish(x)
    assert "failed" not in out
    assert world.remote() == body(NEWER) and world.marker()["pending"] is None
