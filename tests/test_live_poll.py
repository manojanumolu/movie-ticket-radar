"""The Home rail's live panel reads only what can have changed (ui.live_poll).

Measured here, by simulating a day of the panel waking every minute against
a simulated worker that writes each monitor's state on its interval:

* reads per day per open tab, normal and while BookMyShow holds every check;
* how long after the worker writes a result the panel shows it.

Display only: the worker, its intervals, emails and alerts never read this.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import pytest

from ui import live_poll

T0 = datetime(2026, 12, 18, 0, 0, tzinfo=timezone.utc)
INTERVALS = [2, 5, 5, 10, 10]


@dataclass
class M:
    id: str
    interval_minutes: int
    created_at: datetime = T0 - timedelta(days=1)


@dataclass
class S:
    last_check_at: datetime | None


def fleet():
    return [M(f"m{i}", n) for i, n in enumerate(INTERVALS)]


# ── the schedule ───────────────────────────────────────────────────────────
def test_nothing_is_read_before_a_check_is_due():
    t, monitors = live_poll.Tracker(), fleet()
    live_poll.seed(t, monitors, {m.id: S(T0) for m in monitors})
    assert live_poll.due_ids(t, monitors, T0 + timedelta(seconds=90)) == []
    assert live_poll.due_ids(t, monitors, T0 + timedelta(minutes=2)) == ["m0"]
    assert live_poll.due_ids(t, monitors, T0 + timedelta(minutes=5)) == ["m0", "m1", "m2"]


def test_a_due_state_that_has_not_moved_is_read_again_after_1_2_then_5_minutes():
    t, (m,) = live_poll.Tracker(), [M("m", 5)]
    live_poll.seed(t, [m], {"m": S(T0)})
    at = T0 + timedelta(minutes=5)
    gaps = []
    for _ in range(5):
        assert live_poll.due_ids(t, [m], at) == ["m"]
        live_poll.record(t, [m], ["m"], {"m": S(T0)}, at)          # the worker has not written yet
        gaps.append(t.next_read["m"] - at)
        at = t.next_read["m"]
    assert gaps == [timedelta(minutes=1), timedelta(minutes=2), timedelta(minutes=5), timedelta(minutes=5),
                    timedelta(minutes=5)]


def test_a_new_check_reschedules_at_the_next_expected_one():
    t, (m,) = live_poll.Tracker(), [M("m", 10)]
    live_poll.seed(t, [m], {"m": S(T0)})
    at = T0 + timedelta(minutes=10, seconds=30)
    live_poll.record(t, [m], ["m"], {"m": S(T0 + timedelta(minutes=10, seconds=10))}, at)
    assert t.next_read["m"] == T0 + timedelta(minutes=20, seconds=10) and "m" not in t.misses


def test_refresh_reads_every_running_monitor():
    t, monitors = live_poll.Tracker(), fleet()
    live_poll.seed(t, monitors, {m.id: S(T0) for m in monitors})
    assert live_poll.due_ids(t, monitors, T0, force=True) == [m.id for m in monitors]


def test_a_failed_read_backs_off_instead_of_retrying_every_wake():
    t, (m,) = live_poll.Tracker(), [M("m", 2)]
    live_poll.seed(t, [m], {"m": S(T0)})
    live_poll.failed(t, ["m"], T0 + timedelta(minutes=2))
    assert live_poll.due_ids(t, [m], T0 + timedelta(minutes=2, seconds=59)) == []


def test_a_never_checked_monitor_is_read_until_its_first_check_lands():
    t, m = live_poll.Tracker(), M("new", 10, created_at=T0)
    live_poll.seed(t, [m], {})
    assert live_poll.due_ids(t, [m], T0) == ["new"]


def test_monitors_no_longer_running_are_forgotten():
    t, monitors = live_poll.Tracker(), fleet()
    live_poll.seed(t, monitors, {m.id: S(T0) for m in monitors})
    live_poll.forget_others(t, ["m0"])
    assert set(t.next_read) == {"m0"} and set(t.known) == {"m0"}


def test_a_page_load_s_newer_state_replaces_the_tracker_s():
    t, (m,) = live_poll.Tracker(), [M("m", 5)]
    live_poll.seed(t, [m], {"m": S(T0)})
    live_poll.seed(t, [m], {"m": S(T0 + timedelta(minutes=5))})
    assert t.known["m"].last_check_at == T0 + timedelta(minutes=5)
    assert t.next_read["m"] == T0 + timedelta(minutes=10)


# ── a simulated day ────────────────────────────────────────────────────────
def simulate(*, lag: timedelta | None, hours: int = 24, wake=timedelta(seconds=live_poll.POLL_SECONDS)):
    """The panel wakes every ``wake``; the worker writes each monitor's
    state ``lag`` after it falls due (None: BookMyShow holds every check,
    nothing is written). Returns (reads, longest delay from write to read)."""
    monitors = fleet()
    written = {m.id: T0 for m in monitors}           # the worker's last write
    t = live_poll.Tracker()
    live_poll.seed(t, monitors, {m.id: S(T0) for m in monitors})
    shown_at = {m.id: T0 for m in monitors}           # the page load showed the seeded states
    delays = []
    at = T0
    end = T0 + timedelta(hours=hours)
    while at < end:
        at += wake
        if lag is not None:
            for m in monitors:
                due = written[m.id] + timedelta(minutes=m.interval_minutes)
                if due + lag <= at:
                    written[m.id] = due + lag
        asked = live_poll.due_ids(t, monitors, at)
        fresh = {i: S(written[i]) for i in asked}
        live_poll.record(t, monitors, asked, fresh, at)
        for i in asked:
            if shown_at.get(i) != written[i]:
                delays.append(at - written[i])
                shown_at[i] = written[i]
    return t.reads, max(delays, default=timedelta(0))


@pytest.mark.parametrize("lag", [timedelta(seconds=5), timedelta(seconds=40), timedelta(seconds=90)])
def test_a_normal_day_reads_a_fraction_of_the_old_polling(lag, capsys):
    reads, delay = simulate(lag=lag)
    with capsys.disabled():
        print(f"LIVE_POLL normal lag={lag.total_seconds():.0f}s reads/day={reads} max_delay={delay}")
    assert reads <= 2_800                            # was 14,400 a tab (5 reads every 30 s)
    assert delay <= max(timedelta(seconds=live_poll.POLL_SECONDS), lag)   # shown within a wake of the write, or the backoff step it fell into


def test_a_day_held_by_bookmyshow_reads_about_once_per_monitor_every_five_minutes(capsys):
    reads, _ = simulate(lag=None)
    with capsys.disabled():
        print(f"LIVE_POLL held reads/day={reads}")
    assert reads <= 5 * (24 * 12 + 3)                 # ≈ 1,440 + the first backoff steps


def test_sixty_second_polling_alone_would_read_7200(capsys):
    reads = 5 * (24 * 60 * 60 // live_poll.POLL_SECONDS)
    assert reads == 7_200 and live_poll.POLL_SECONDS == 60


# ── the page ───────────────────────────────────────────────────────────────
def test_the_refresh_button_reads_the_running_monitors_now(make_monitor, monkeypatch):
    from monitor import state as state_mod
    from monitor.state import MonitorState, save_state, upsert_monitor
    from tests.test_app import run

    monitor = make_monitor()
    upsert_monitor(monitor, mirror=False)
    save_state({monitor.id: MonitorState(last_check_at=state_mod.now_ist(), check_count=1)}, mirror=False)
    asked = []
    real = state_mod.load_states_for
    monkeypatch.setattr(state_mod, "load_states_for", lambda ids: asked.append(list(ids)) or real(ids))
    app = run()
    assert not app.exception and asked == []                          # just checked: nothing due yet
    app.button(key=f"live_refresh_{monitor.id}").click().run()
    assert not app.exception and asked == [[monitor.id]]
