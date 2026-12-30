"""Deciding when something actually changed.

The whole value of this module is restraint. BookMyShow gets polled every ten
minutes for hours; almost every one of those reads is identical to the last
one and must produce silence. Exactly three things are worth an email:

1. A target became bookable when it previously was not   -> TICKETS_LIVE
2. A target came back from sold out                      -> TICKETS_LIVE
3. A target that was already live grew new showtimes     -> NEW_SHOWTIME

Everything else — including every failed check — is recorded and stays quiet.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import Any

from monitor.models import (
    Availability,
    CheckOutcome,
    Monitor,
    NOTIFIABLE_FROM,
    TargetResult,
)
from monitor.state import MonitorState, TargetState


class ChangeKind(str, Enum):
    TICKETS_LIVE = "TICKETS_LIVE"
    NEW_SHOWTIME = "NEW_SHOWTIME"


@dataclass
class Change:
    kind: ChangeKind
    monitor_id: str
    target_key: str
    venue_name: str
    fmt: str
    movie_title: str
    previous: Availability
    current: Availability
    date_code: str = ""
    booking_url: str = ""
    time_labels: list[str] = field(default_factory=list)
    new_time_labels: list[str] = field(default_factory=list)
    new_showtime_keys: list[str] = field(default_factory=list)
    #: ``[[label, url], …]`` for every showtime in ``time_labels``. The email
    #: renders each label as a link to its url.
    time_links: list[list[str]] = field(default_factory=list)
    #: Every show date behind ``time_labels`` (``date_code`` is the earliest).
    date_codes: list[str] = field(default_factory=list)
    detected_at: datetime | None = None
    #: The watched seat categories that became bookable (a category watch);
    #: empty for an ordinary monitor.
    categories: list[str] = field(default_factory=list)
    #: A category watch's first read found the category already bookable:
    #: the email says so rather than calling it a release.
    already_open: bool = False
    #: Re-sent from the durable record of an earlier observation (its worker
    #: died before the email went out, or the send failed) after the tickets
    #: were no longer seen: the email says when they *were* seen, never that
    #: they are available now.
    historical: bool = False
    #: Earlier observations of this same target carried by this email (their
    #: own alerts were never delivered): ISO detection times, oldest first.
    #: The email lists them; its confirmed delivery settles them too.
    earlier: list[str] = field(default_factory=list)

    @property
    def headline(self) -> str:
        if self.kind is ChangeKind.TICKETS_LIVE:
            if self.categories and self.already_open:
                return f"{', '.join(self.categories)} ALREADY AVAILABLE — {self.movie_title}"
            if self.categories:
                return f"{', '.join(self.categories)} AVAILABLE — {self.movie_title}"
            return f"TICKETS ARE LIVE — {self.movie_title}"
        return f"NEW SHOWTIME — {self.movie_title}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "monitor_id": self.monitor_id,
            "target_key": self.target_key,
            "venue_name": self.venue_name,
            "fmt": self.fmt,
            "movie_title": self.movie_title,
            "previous": self.previous.value,
            "current": self.current.value,
            "date_code": self.date_code,
            "booking_url": self.booking_url,
            "time_labels": self.time_labels,
            "new_time_labels": self.new_time_labels,
            "time_links": [list(pair) for pair in self.time_links],
            "date_codes": list(self.date_codes),
            "categories": list(self.categories),
            "already_open": self.already_open,
            "detected_at": self.detected_at.isoformat() if self.detected_at else None,
            **({"earlier": list(self.earlier)} if self.earlier else {}),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any], *, historical: bool = False) -> "Change":
        """A change from :meth:`to_dict` (a stored observation)."""
        from config.timezone import parse_iso

        def avail(key: str) -> Availability:
            try:
                return Availability(raw.get(key, "UNKNOWN"))
            except ValueError:
                return Availability.UNKNOWN

        return cls(
            kind=ChangeKind(raw.get("kind", ChangeKind.TICKETS_LIVE.value)),
            monitor_id=str(raw.get("monitor_id", "")), target_key=str(raw.get("target_key", "")),
            venue_name=str(raw.get("venue_name", "")), fmt=str(raw.get("fmt", "")),
            movie_title=str(raw.get("movie_title", "")),
            previous=avail("previous"), current=avail("current"),
            date_code=str(raw.get("date_code", "") or ""), booking_url=str(raw.get("booking_url", "") or ""),
            time_labels=[str(x) for x in raw.get("time_labels", []) or []],
            new_time_labels=[str(x) for x in raw.get("new_time_labels", []) or []],
            time_links=[[str(p[0]), str(p[1])] for p in raw.get("time_links", []) or []
                        if isinstance(p, (list, tuple)) and len(p) == 2],
            date_codes=[str(x) for x in raw.get("date_codes", []) or [] if x],
            detected_at=parse_iso(raw.get("detected_at")),
            categories=[str(x) for x in raw.get("categories", []) or []],
            already_open=bool(raw.get("already_open", False)),
            historical=historical,
            earlier=[str(x) for x in raw.get("earlier", []) or [] if x],
        )


def detect_changes(monitor: Monitor, outcome: CheckOutcome, state: MonitorState) -> list[Change]:
    """Compare this check against stored state. Pure — mutates nothing.

    State is only advanced by :func:`apply_outcome`, and notification markers
    only by :func:`mark_notified`, so a crash between detecting and sending
    leaves the monitor ready to retry rather than silently "done".
    """
    changes: list[Change] = []
    if not outcome.ok:
        # A failed check tells us nothing about availability. It must not be
        # able to produce, or suppress, a notification.
        return changes

    for result in outcome.results:
        if not result.availability.is_answer:
            continue
        prior = state.targets.get(result.target_key, TargetState())
        change = _change_for(monitor, result, prior, outcome.checked_at)
        if change is not None:
            changes.append(change)
    return changes


def _live_categories(monitor: Monitor, result: TargetResult) -> list[str]:
    """The watched categories bookable in the result's shows, first-seen order."""
    if not monitor.is_category_watch:
        return []
    out: dict[str, None] = {}
    for show in result.showtimes:
        for c in show.categories:
            if monitor.watches_category(c, show) and c.availability is Availability.AVAILABLE:
                out.setdefault(c.label, None)
    return list(out)


def _change_for(monitor: Monitor, result: TargetResult, prior: TargetState,
                at: datetime) -> Change | None:
    if result.availability is not Availability.AVAILABLE:
        return None

    # Compare against what we last *told the user*, not merely what we last
    # saw. If an email failed to send, notified_availability stayed behind and
    # this run retries it — which is the behaviour you want at 2am.
    already_announced = prior.notified_availability is Availability.AVAILABLE

    # Two ways this deserves an email: a genuine transition into bookable, or
    # a previous transition whose email never made it out.
    is_transition = prior.availability in NOTIFIABLE_FROM
    is_retry = prior.availability is Availability.AVAILABLE and not already_announced
    # A category watch (admin) whose category is already bookable the first
    # time it is read is told so — once, in words that say it was already
    # open, not that it just opened. Nothing has ever been announced for it
    # (``notified_availability`` is still UNKNOWN), which is also how the
    # retry of a failed send knows to keep those words.
    already_open = monitor.is_category_watch and prior.notified_availability is Availability.UNKNOWN

    if not already_announced and (is_transition or is_retry):
        return Change(
            kind=ChangeKind.TICKETS_LIVE,
            monitor_id=monitor.id,
            target_key=result.target_key,
            venue_name=result.venue_name,
            fmt=result.fmt,
            movie_title=monitor.movie.title,
            previous=prior.availability,
            current=result.availability,
            date_code=result.date_code,
            booking_url=result.booking_url,
            time_labels=result.time_labels,
            time_links=result.time_links,
            date_codes=result.date_codes,
            detected_at=at,
            categories=_live_categories(monitor, result),
            already_open=already_open,
        )

    if not already_announced or monitor.is_category_watch:
        # A category watch is about its categories opening, not about new
        # screenings: once announced it stays quiet until it re-arms.
        return None

    # Already live and already announced: the only remaining news is a
    # screening we have not told the user about.
    #
    # Compared against *notified* keys only, never against merely-observed
    # ones: a showtime held back by the cooldown must still be announced when
    # the cooldown lifts, not quietly absorbed into "already seen".
    known = set(prior.notified_showtime_keys)
    fresh = [k for k in result.showtime_keys if k not in known]
    if not fresh or not prior.may_announce_new_showtimes(at):
        return None

    fresh_set = set(fresh)
    new_labels = [result._label(s) for s in result.showtimes if s.key in fresh_set]
    return Change(
        kind=ChangeKind.NEW_SHOWTIME,
        monitor_id=monitor.id,
        target_key=result.target_key,
        venue_name=result.venue_name,
        fmt=result.fmt,
        movie_title=monitor.movie.title,
        previous=prior.availability,
        current=result.availability,
        date_code=result.date_code,
        booking_url=result.booking_url,
        time_labels=result.time_labels,
        time_links=result.time_links,
        date_codes=result.date_codes,
        new_time_labels=sorted(set(new_labels)),
        new_showtime_keys=fresh,
        detected_at=at,
    )


def apply_outcome(outcome: CheckOutcome, state: MonitorState) -> MonitorState:
    """Fold a check result into stored state.

    Failures update the run counters and the error message but deliberately
    leave every target's availability untouched: the last thing we actually
    observed stays the last thing we know.
    """
    if state.last_check_at is not None and outcome.checked_at > state.last_check_at:
        gap = (outcome.checked_at - state.last_check_at) / timedelta(minutes=1)
        # A pause of hours is no pace; it is shown as what it was elsewhere.
        if gap <= 180:
            state.pace = round(gap if not state.pace else state.pace + (gap - state.pace) / 12, 1)
    state.check_count += 1
    state.last_check_at = outcome.checked_at
    state.coverage = outcome.coverage
    if outcome.versions:
        state.versions = outcome.versions
    state.listed_at = outcome.listed_at or state.listed_at
    if outcome.unanswered is not None:
        state.unanswered = round(state.unanswered + (outcome.unanswered - state.unanswered) / 12, 2)

    if not outcome.ok:
        state.consecutive_errors += 1
        state.last_error = outcome.error
        state.last_error_kind = "BLOCKED" if outcome.blocked else "ERROR"
        return state

    if state.last_success_at and outcome.checked_at > state.last_success_at:
        state.success_gap_minutes = round((outcome.checked_at - state.last_success_at).total_seconds() / 60, 2)
    state.success_count += 1
    state.last_success_at = outcome.checked_at
    state.consecutive_errors = 0
    state.last_error = ""
    state.last_error_kind = ""

    for result in outcome.results:
        if not result.availability.is_answer:
            continue
        ts = state.target(result.target_key)
        ts.seen_at = outcome.checked_at
        ts.rests_on = None if result.availability is Availability.AVAILABLE else outcome.rests_on
        if ts.availability is not result.availability:
            ts.since = outcome.checked_at
            ts.availability = result.availability
            if result.availability is not Availability.AVAILABLE:
                # Dropping out of AVAILABLE re-arms the alert: a later return
                # to AVAILABLE is genuine news and should email again.
                ts.notified_availability = result.availability
                ts.notified_showtime_keys = []
        elif ts.since is None:
            ts.since = outcome.checked_at

        ts.showtime_keys = result.showtime_keys
        ts.time_labels = result.time_labels
        ts.time_links = result.time_links
        ts.date_codes = result.date_codes
        ts.date_code = result.date_code or ts.date_code
        ts.booking_url = result.booking_url or ts.booking_url

    return state


def mark_notified(change: Change, state: MonitorState, at: datetime) -> None:
    """Record that an email for this change actually went out.

    Only called after a successful send. This is the single line of defence
    against duplicate mail, and the reason an SMTP outage produces a retry
    rather than a silent drop.
    """
    ts = state.target(change.target_key)
    ts.notified_at = at
    if change.historical:
        # A dated report of an earlier observation: it never claims the
        # tickets are available now, so it must not stand for having
        # announced them — their genuine return still emails.
        return
    if change.kind is ChangeKind.TICKETS_LIVE:
        ts.notified_availability = Availability.AVAILABLE
        ts.notified_showtime_keys = sorted(set(ts.notified_showtime_keys) | set(ts.showtime_keys))
    else:
        ts.new_showtime_notice_at = at
        ts.notified_showtime_keys = sorted(
            set(ts.notified_showtime_keys) | set(change.new_showtime_keys) | set(ts.showtime_keys)
        )


__all__ = ["Change", "ChangeKind", "apply_outcome", "detect_changes", "mark_notified"]
