"""The admin-only two-minute interval and the shared HTTP 429 pause.

Two minutes exists for one release-day watch (Avengers: Doomsday, ALLU
Cinemas, Dolby Cinema). It is offered to the administrator only, enforced
where monitors are written (monitor/state.py) and by firestore.rules
(tests/firestore_rules/rules.test.mjs), never a default, and the worker
checks it on its interval — not rounded to five.

The 429 pause (monitor/ratelimit.py): on 14 Dec 2026 BookMyShow rate-limited
the worker and every monitor kept asking, three attempts per read, so the
refusal was renewed. Now a 429 stops that read at once and pauses every
BookMyShow request in every worker until the pause ends: the server's
Retry-After when valid, otherwise a bounded backoff.

No test here reaches BookMyShow, Gmail or production: the worker runs over
the in-memory Firestore fake and BookMyShow over queued fake responses.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from config.timezone import now_ist
from monitor import checker, policy, ratelimit
from monitor import state as state_mod
from monitor.checker import run_once
from monitor.models import Availability, Monitor, MonitorStatus
from monitor.state import DUE_TOLERANCE_SECONDS, MonitorState, due_tolerance
from platforms.base import PlatformBlocked, PlatformError
from tests.conftest import FakeResponse
from tests.test_admin_only_creation import MEMBER, _monitor, as_account  # noqa: F401 - fixture
from tests.test_worker_reads import firestore_worker  # noqa: F401 - fixture
from tests.test_worker_resilience import _bookable, _monitor as _worker_monitor, live  # noqa: F401
from ui import flow

ADMIN = "uid-admin"


def _owners(*, admin: bool):
    """A worker identity resolver: every owner verified, admin or not."""
    return lambda uids: {u: policy.OwnerIdentity(email=f"{u}@example.com", email_verified=True,
                                                 admin=admin) for u in uids}


def _stored_interval(monitor_id: str) -> int:
    state_mod.invalidate_cache()
    return next(m for m in state_mod.load_monitors() if m.id == monitor_id).interval_minutes


# ══════════════════════════════════════════════════════════════════════════
# A · Who may hold two minutes
# ══════════════════════════════════════════════════════════════════════════
def test_1_an_admin_can_select_and_save_two_minutes(as_account):
    assert 2 in flow.ADMIN_INTERVALS and 2 in policy.ADMIN_INTERVALS
    assert policy.interval_allowed(2, admin=True)
    as_account(ADMIN, admin=True)
    monitor = _monitor(ADMIN)
    monitor.interval_minutes = 2
    state_mod.upsert_monitor(monitor, mirror=False)
    assert _stored_interval(monitor.id) == 2                    # stored as 2, never rounded to 5


def test_2_a_member_is_not_offered_and_cannot_save_two_minutes(as_account):
    assert 2 not in flow.INTERVALS and 2 not in policy.MEMBER_INTERVALS
    assert not policy.interval_allowed(2, admin=False)
    # A member's own existing monitor (created for them with the admin claim)…
    as_account(MEMBER, admin=True)
    monitor = _monitor(MEMBER)
    state_mod.upsert_monitor(monitor, mirror=False)
    as_account(MEMBER, admin=False)
    # …cannot be moved to two minutes through the app's write path.
    monitor.interval_minutes = 2
    with pytest.raises(ValueError, match="Only the admin account may use a 2-minute interval"):
        state_mod.upsert_monitor(monitor, mirror=False)
    as_account(MEMBER, admin=True)
    assert _stored_interval(monitor.id) == 10                   # nothing was written


@pytest.mark.parametrize("minutes", [2, 5])
def test_3_a_forged_admin_only_interval_is_refused_on_every_path(as_account, minutes):
    """A hand-made value — not from the picker — is refused at the write
    boundary for a member, and if such a document existed anyway the
    worker checks it at a member's pace, never two minutes."""
    as_account(MEMBER, admin=True)
    monitor = _monitor(MEMBER)
    state_mod.upsert_monitor(monitor, mirror=False)
    as_account(MEMBER, admin=False)
    forged = Monitor.from_dict({**monitor.to_dict(), "interval_minutes": minutes})
    with pytest.raises(ValueError, match="admin account"):
        state_mod.upsert_monitor(forged, mirror=False)
    # The worker's own screen, for a document written some other way.
    doc = Monitor.from_dict({**monitor.to_dict(), "interval_minutes": minutes})
    screened = policy.screen([doc], at=now_ist(), resolver=_owners(admin=False))
    assert [m.interval_minutes for m in screened.eligible] == [10]


@pytest.mark.parametrize("minutes", [0, 1, 3, 4, 7, 60, -2])
def test_3b_values_the_app_does_not_offer_are_refused_even_for_the_admin(as_account, minutes):
    as_account(ADMIN, admin=True)
    monitor = _monitor(ADMIN)
    monitor.interval_minutes = minutes
    with pytest.raises(policy.MonitorNotAllowed):
        state_mod.upsert_monitor(monitor, mirror=False)


def test_4_every_existing_interval_still_saves_for_who_had_it(as_account):
    as_account(ADMIN, admin=True)
    for minutes in (5, 10, 15, 30):
        monitor = _monitor(ADMIN, title=f"Film {minutes}")
        monitor.interval_minutes = minutes
        state_mod.upsert_monitor(monitor, mirror=False)
        assert _stored_interval(monitor.id) == minutes
    assert policy.MEMBER_INTERVALS == (10, 15, 30)
    assert flow.INTERVALS == [10, 15, 30]
    assert [m for m in flow.ADMIN_INTERVALS if m != 2] == [5, 10, 15, 30]
    for minutes in (10, 15, 30):
        assert policy.interval_allowed(minutes, admin=False)


def test_5_existing_monitors_keep_their_stored_interval(as_account):
    as_account(ADMIN, admin=True)
    ids = {}
    for minutes in (5, 10, 15, 30):
        monitor = _monitor(ADMIN, title=f"Old {minutes}")
        monitor.interval_minutes = minutes
        state_mod.upsert_monitor(monitor, mirror=False)
        ids[monitor.id] = minutes
    state_mod.invalidate_cache()
    assert {m.id: m.interval_minutes for m in state_mod.load_monitors()} == ids
    # …and the worker's screen leaves an admin's intervals as they are.
    screened = policy.screen(state_mod.load_monitors(), at=now_ist(), resolver=_owners(admin=True))
    assert {m.id: m.interval_minutes for m in screened.eligible} == ids


def test_6_the_default_interval_is_unchanged():
    assert Monitor.__dataclass_fields__["interval_minutes"].default == 10
    raw = _monitor(ADMIN).to_dict()
    raw.pop("interval_minutes")
    assert Monitor.from_dict(raw).interval_minutes == 10
    from config.store import DEFAULTS
    assert DEFAULTS["settings.json"]["default_interval"] == 10
    import inspect
    assert 'st.session_state.get("interval", 10)' in inspect.getsource(flow.step_monitoring)


# ══════════════════════════════════════════════════════════════════════════
# C · The worker honours two minutes — no more, no less
# ══════════════════════════════════════════════════════════════════════════
def _two_minute(live):
    monitor = _worker_monitor("ET2", live.now, interval=2)
    return live.seed(monitor, checked=False)


def test_7_the_worker_checks_a_two_minute_monitor_every_two_minutes(live):
    m = _two_minute(live)
    counts = []
    for seconds in range(0, 10 * 60 + 1, 30):                  # a pass every 30 s for 10 minutes
        run_once(at=live.now + timedelta(seconds=seconds), notifier=live.notify)
        counts.append(live.stored(m).check_count)
    # Checked at 0, 2, 4, 6, 8 and 10 minutes: six checks, never more.
    assert counts[-1] == 6
    assert [counts[i] for i in range(0, 21, 4)] == [1, 2, 3, 4, 5, 6]
    assert counts[1] == counts[2] == counts[3] == 1            # 30, 60, 90 s: not due


def test_7b_two_minutes_is_not_rounded_to_five_and_early_runs_are_bounded(live):
    m = _two_minute(live)
    run_once(at=live.now, notifier=live.notify)
    run_once(at=live.now + timedelta(seconds=100), notifier=live.notify)   # 20 s early: too early
    assert live.stored(m).check_count == 1
    run_once(at=live.now + timedelta(seconds=110), notifier=live.notify)   # within 12 s: due
    assert live.stored(m).check_count == 2
    assert live.stored(m).next_check_at(2) is not None
    # The tolerance is unchanged for every interval the app had.
    assert due_tolerance(2) == 12
    assert [due_tolerance(m) for m in (5, 10, 15, 30)] == [DUE_TOLERANCE_SECONDS] * 4 == [30] * 4


def test_7c_the_worker_sleeps_exactly_to_the_two_minute_mark(live):
    from monitor.worker import seconds_until_next_due

    m = _two_minute(live)
    report = run_once(at=live.now, notifier=live.notify)
    checked_at = live.stored(m).last_check_at
    assert seconds_until_next_due(checked_at + timedelta(seconds=10), 30,
                                  monitors=report.monitors, state=report.state) == 30.0
    wait = seconds_until_next_due(checked_at + timedelta(seconds=95), 30,
                                  monitors=report.monitors, state=report.state)
    assert wait == pytest.approx(25.0)                          # wakes on 120 s, not before


def test_8_restarts_and_overlapping_runs_do_not_add_checks(live):
    m = _two_minute(live)
    run_once(at=live.now, notifier=live.notify)
    # A new segment (a fresh process) starts 40 s later: nothing is due.
    ratelimit.reset_memory()
    run_once(at=live.now + timedelta(seconds=40), notifier=live.notify)
    assert live.stored(m).check_count == 1
    # Two runs at the same due moment (a duplicate job, an overlapping
    # worker): one check between them, never two.
    due = live.now + timedelta(minutes=2)
    run_once(at=due, notifier=live.notify)
    run_once(at=due, notifier=live.notify)
    run_once(at=due + timedelta(seconds=5), notifier=live.notify)
    assert live.stored(m).check_count == 2


def test_8b_the_expedited_allu_watch_still_holds_at_two_minutes():
    """Two minutes is the same release-day watch: it keeps the expedited
    discovery and the failure emails that five minutes has."""
    from monitor.discovery import EXPEDITED_WATCH, is_expedited_watch
    from tests.test_expedited_dolby_discovery import watch

    at = now_ist()
    assert is_expedited_watch(watch(at, interval=5))
    assert is_expedited_watch(watch(at, interval=2))
    assert not is_expedited_watch(watch(at, interval=10))
    assert EXPEDITED_WATCH.interval_minutes == 5


