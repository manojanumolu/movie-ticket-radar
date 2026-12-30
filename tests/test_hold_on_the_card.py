"""A monitor that is due while requests are held says so on its own record and
card. On 30 December 2026 a new monitor read "Waiting for first check", zero
checks, for 22 minutes (run 1494) while every tick skipped it: BookMyShow had
refused, and nothing told the monitor or its owner."""

from __future__ import annotations

from datetime import timedelta

import pytest

from monitor import checker, ratelimit
from monitor import state as store
from monitor.checker import run_once
from monitor.state import HELD_PAUSED, HELD_REFUSED, HELD_STOPPED, MonitorState
from platforms import request_gate as rg
from tests.conftest import FakeResponse, build_payload
from tests.test_bookmyshow_rate_limit_gate import new_process, seed
from ui import components as C
from ui import detail, live_poll

SHOW = {"venue_code": "AMB", "venue_name": "AMB Cinemas", "area": "Gachibowli", "time": "10:00 PM",
        "time_code": "2200", "date": "20260925", "fmt": "DOLBY ATMOS", "status": "3"}


def refusal(at, reason="HTTP 403, refused by BookMyShow"):
    return rg.Cooldown(until=at + rg.REFUSED_FOR, strikes=1, open=True, last_429_at=at, pause_s=120.0,
                       reason=reason, hold_started_at=at, refused_at=at)


def pause(at, minutes=10):
    return rg.Cooldown(until=at + timedelta(minutes=minutes), strikes=1, open=True, last_429_at=at,
                       pause_s=minutes * 60.0, reason="HTTP 429", hold_started_at=at)


@pytest.fixture
def world(make_monitor, provider_factory, monkeypatch, at):
    class World:
        sent: list = []

        def __init__(self):
            self.sent = []
            self.monitor = make_monitor(interval=5, until=at + timedelta(hours=3))
            self.monitor.created_at = self.monitor.first_check_requested_at = at
            store.upsert_monitor(self.monitor, mirror=False)

        def answers(self, *responses):
            provider = provider_factory(list(responses))
            monkeypatch.setattr(checker, "get_provider", lambda _p: provider)
            self.requests = provider.session.calls

        def held_by(self, cooldown):
            new_process()
            seed(cooldown)
            new_process()

        def tick(self, when, **kw):
            def notify(*a, before_submit=lambda: None, **_k):
                before_submit()
                self.sent.append(a)
            return run_once(at=when, notifier=notify, **kw)

        def record(self) -> MonitorState:
            store.invalidate_cache()
            return store.load_state().get(self.monitor.id) or MonitorState()

    return World()


def test_a_new_monitor_under_a_refusal_reads_blocked_after_the_first_tick(world, at):
    world.answers()
    world.held_by(refusal(at - timedelta(days=2)))
    world.tick(at + timedelta(minutes=1), force=True, monitor_id=world.monitor.id)
    ms, later = world.record(), at + timedelta(minutes=12)
    assert world.requests == [] and world.sent == []
    assert ms.held == HELD_REFUSED and ms.held_since == at - timedelta(days=2) and ms.held_until is None
    assert (ms.check_count, ms.success_count, ms.consecutive_errors, ms.last_check_at) == (0, 0, 0, None)
    phase = C.phase_for(world.monitor, ms, at=later)
    assert (phase.key, phase.label) == ("blocked", "BLOCKED")
    assert C.next_check_text(world.monitor, ms, later) == ("stopped", "bad")
    (title, why), = C.problems_for(world.monitor, ms, at=later)
    assert "refuses" in title and "No check has run yet" in why and "GitHub" not in why
    rows = "".join(C.target_row_markup(world.monitor, ms, target) for target in world.monitor.targets)
    assert "Watching" not in rows and "waiting" not in rows and "Not checked now" in rows
    page = C._note(world.monitor, ms, phase, later) + detail.markup(world.monitor, ms, at=later)
    assert "Waiting for" not in page and "not picked up" not in page and "refuses TicketRadar" in page


def test_the_note_is_written_once_per_hold(world, at, monkeypatch):
    world.answers()
    world.held_by(refusal(at - timedelta(days=2, microseconds=77)))
    saves = []
    real = checker.save_state
    monkeypatch.setattr(checker, "save_state", lambda *a, **k: (saves.append(1), real(*a, **k))[1])
    for minute in range(1, 8):
        world.tick(at + timedelta(minutes=minute))
    assert len(saves) == 1


def test_a_dry_run_notes_nothing(world, at):
    world.answers()
    world.held_by(refusal(at))
    world.tick(at + timedelta(minutes=1), dry_run=True)
    assert world.record().held == ""


def test_a_note_that_cannot_be_saved_is_tried_again(world, at, monkeypatch):
    world.answers()
    world.held_by(refusal(at))
    real = checker.save_state
    monkeypatch.setattr(checker, "save_state", lambda *_a, **_k: (_ for _ in ()).throw(OSError("down")))
    world.tick(at + timedelta(minutes=1))
    monkeypatch.setattr(checker, "save_state", real)
    assert world.record().held == ""
    world.tick(at + timedelta(minutes=2))
    assert world.record().held == HELD_REFUSED


def test_after_the_hold_the_first_check_counts_clears_it_and_emails(world, at):
    world.answers(build_payload([SHOW]))
    world.held_by(pause(at))
    world.tick(at + timedelta(minutes=1))
    ms = world.record()
    assert ms.held == HELD_PAUSED and ms.held_until == at + timedelta(minutes=10)
    assert C.phase_for(world.monitor, ms, at=at + timedelta(minutes=2)).label == "PAUSED"
    assert C.next_check_text(world.monitor, ms, at + timedelta(minutes=2))[0].startswith("after ")
    # The pause ended and no worker has come: the ordinary card again.
    assert C.phase_for(world.monitor, ms, at=at + timedelta(minutes=11)).key == "waiting"
    world.tick(at + timedelta(minutes=11))
    ms = world.record()
    assert (ms.held, ms.check_count, ms.success_count, len(world.sent)) == ("", 1, 1, 1)


def test_a_stop_nobody_can_explain_is_not_called_a_refusal(world, at):
    world.answers()
    world.held_by(refusal(at, reason=rg.UNKNOWN_ANSWER))
    world.tick(at + timedelta(minutes=1))
    ms = world.record()
    assert ms.held == HELD_STOPPED
    assert C.phase_for(world.monitor, ms, at=at + timedelta(minutes=2)).label == "ON HOLD"
    assert "refuse" not in C.hold_text(world.monitor, ms, at + timedelta(minutes=2))[0]


def test_an_unreadable_shared_state_is_no_statement_about_bookmyshow(world, at, monkeypatch):
    new_process()
    gate = ratelimit.install(clock=lambda: at)
    gate.last_view = None
    assert ratelimit.hold_record(at) is None


def test_a_refused_check_is_counted_once_and_then_held(world, at):
    world.answers(FakeResponse(403))
    world.tick(at + timedelta(minutes=1))
    world.tick(at + timedelta(minutes=7))
    ms = world.record()
    assert len(world.requests) == 1
    assert (ms.check_count, ms.consecutive_errors, ms.held) == (1, 1, HELD_REFUSED)
    assert C.phase_for(world.monitor, ms, at=at + timedelta(hours=2)).label == "BLOCKED"   # not "CHECKS DELAYED"


def test_a_monitor_created_during_a_hold_never_replaces_a_stored_record(world, at, make_monitor):
    """A later tick of a segment goes on with the records it knows. One it does
    not know is read, never noted on a blank."""
    world.answers()
    world.held_by(refusal(at))
    report = world.tick(at + timedelta(minutes=1))
    resumed = make_monitor(interval=5, until=at + timedelta(hours=3))
    store.upsert_monitor(resumed, mirror=False)
    records = dict(store.load_state())
    records[resumed.id] = MonitorState(check_count=7, success_count=7, last_check_at=at - timedelta(hours=5),
                                       last_success_at=at - timedelta(hours=5))
    store.save_state(records, mirror=False)
    world.tick(at + timedelta(minutes=2), known_state=report.state)
    store.invalidate_cache()
    found = store.load_state()[resumed.id]
    assert (found.held, found.check_count) == (HELD_REFUSED, 7)


def test_the_live_panel_takes_the_hold_from_a_page_load(world, at):
    tracker = live_poll.Tracker()
    live_poll.seed(tracker, [world.monitor], {world.monitor.id: MonitorState()})
    held = MonitorState(held=HELD_REFUSED, held_since=at)
    live_poll.seed(tracker, [world.monitor], {world.monitor.id: held})
    assert tracker.known[world.monitor.id].held == HELD_REFUSED


def test_the_record_survives_the_store_and_an_ordinary_one_is_unchanged(at):
    ms = MonitorState(held=HELD_PAUSED, held_since=at, held_until=at + timedelta(minutes=5))
    again = MonitorState.from_dict(ms.to_dict())
    assert (again.held, again.held_since, again.held_until) == (HELD_PAUSED, at, at + timedelta(minutes=5))
    assert not {"held", "held_since", "held_until"} & set(MonitorState().to_dict())
