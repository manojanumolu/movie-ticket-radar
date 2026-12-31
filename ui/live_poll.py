"""When the Home rail's live panel reads monitor state (one document read per
monitor), and when it does not.

The panel used to read every running monitor's state every 30 seconds for as
long as a tab stayed open: with five running monitors, 14,400 Firestore reads a
day per tab, the largest single share of the free daily quota. A monitor's
state only changes when the worker checks it, and the worker checks it on its
own interval — so between checks there is nothing new to read.

So the panel now wakes every ``POLL_SECONDS`` and reads only the monitors whose
next check has come due (``last_check_at`` + its interval). If a due monitor's
state has not moved yet — the worker is a little late, held by BookMyShow, or
stopped — it is read again after ``BACKOFF`` (1, 2, then every 5 minutes) until
it does. The page itself reads every state on each full load, and the panel
starts from those (``seed``); the "Refresh status" button reads every running
monitor at once (``force``).

Display only: nothing here reaches the worker, its intervals, emails or alerts.
Pure functions over a small per-session record, so they are tested without
Streamlit.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Iterable

from monitor.state import check_every

#: How often the panel wakes (``st.fragment(run_every=…)``). A wake that has
#: nothing due reads nothing.
POLL_SECONDS = 60
#: Re-read delays for a due monitor whose state has not moved yet.
BACKOFF = (timedelta(minutes=1), timedelta(minutes=2), timedelta(minutes=5))
#: ``st.session_state`` keys.
TRACKER_KEY = "_tr_live_poll"
FORCE_KEY = "_tr_live_refresh"


@dataclass
class Tracker:
    """What this browser session last knew of each running monitor."""

    known: dict[str, Any] = field(default_factory=dict)          # id -> MonitorState
    next_read: dict[str, datetime] = field(default_factory=dict)
    misses: dict[str, int] = field(default_factory=dict)
    reads: int = 0                                                # documents read (diagnostics, tests)


def tracker(session_state: Any) -> Tracker:
    """This browser session's tracker (``st.session_state``), created once."""
    found = session_state.get(TRACKER_KEY)
    if not isinstance(found, Tracker):
        found = Tracker()
        session_state[TRACKER_KEY] = found
    return found


def _check_time(state: Any) -> datetime | None:
    return getattr(state, "last_check_at", None) if state is not None else None


def _due_at(monitor: Any, state: Any) -> datetime | None:
    """When the worker is next expected to write this monitor's state."""
    chosen = getattr(monitor, "interval_minutes", 0)
    if getattr(monitor, "on_engine", False) and state is not None:
        chosen = check_every(monitor, state)
    interval = timedelta(minutes=max(1, int(chosen or 0)))
    last = _check_time(state)
    if last is not None:
        return last + interval
    return getattr(monitor, "created_at", None)                  # never checked: its first check is due


def seed(t: Tracker, monitors: Iterable[Any], states: dict[str, Any]) -> None:
    """Take in what a full page load just read: a monitor the tracker has not
    seen, or a state newer than the one it holds, replaces its entry and
    schedules its next read at its next expected check."""
    for monitor in monitors:
        state = states.get(monitor.id)
        seen = monitor.id in t.known or monitor.id in t.next_read
        if seen and not (state is not None and _newer(state, t.known.get(monitor.id))):
            if state is not None and _check_time(state) == _check_time(t.known.get(monitor.id)):
                t.known[monitor.id] = state              # no newer check, but it may be held since
            continue
        if state is not None:
            t.known[monitor.id] = state
        due = _due_at(monitor, state)
        if due is not None:
            t.next_read[monitor.id] = due
        t.misses.pop(monitor.id, None)


def _newer(state: Any, held: Any) -> bool:
    """Was ``state`` written by a later check than ``held``?"""
    a, b = _check_time(state), _check_time(held)
    if a is None:
        return False
    return b is None or a > b


def due_ids(t: Tracker, monitors: Iterable[Any], at: datetime, *, force: bool = False) -> list[str]:
    """The monitors to read now: every one with ``force``; otherwise those
    whose scheduled read has come (or that the tracker has never scheduled)."""
    ids = []
    for monitor in monitors:
        when = t.next_read.get(monitor.id)
        if force or when is None or at >= when:
            ids.append(monitor.id)
    return ids


def record(t: Tracker, monitors: Iterable[Any], asked: list[str], fresh: dict[str, Any], at: datetime) -> None:
    """After a read of ``asked``: a monitor a later check has written is
    scheduled for its next expected check; one not written since (or with no
    document yet) is read again after the next ``BACKOFF`` step."""
    by_id = {m.id: m for m in monitors}
    t.reads += len(asked)
    for monitor_id in asked:
        state = fresh.get(monitor_id)
        moved = state is not None and _newer(state, t.known.get(monitor_id))
        if state is not None:
            t.known[monitor_id] = state
        monitor = by_id.get(monitor_id)
        due = _due_at(monitor, state) if moved and monitor is not None else None
        if moved and due is not None and due > at:
            t.misses.pop(monitor_id, None)
            t.next_read[monitor_id] = due
        else:
            miss = t.misses.get(monitor_id, 0)
            t.misses[monitor_id] = miss + 1
            t.next_read[monitor_id] = at + BACKOFF[min(miss, len(BACKOFF) - 1)]


def failed(t: Tracker, asked: list[str], at: datetime) -> None:
    """A read that raised: try those monitors again after the backoff, never
    on every wake."""
    for monitor_id in asked:
        miss = t.misses.get(monitor_id, 0)
        t.misses[monitor_id] = miss + 1
        t.next_read[monitor_id] = at + BACKOFF[min(miss, len(BACKOFF) - 1)]


def forget_others(t: Tracker, running_ids: Iterable[str]) -> None:
    """Drop monitors that are no longer running (stopped, expired, deleted)."""
    keep = set(running_ids)
    for table in (t.known, t.next_read, t.misses):
        for monitor_id in [k for k in table if k not in keep]:
            del table[monitor_id]


__all__ = ["BACKOFF", "FORCE_KEY", "POLL_SECONDS", "TRACKER_KEY", "Tracker", "due_ids", "failed",
           "forget_others", "record", "seed", "tracker"]
