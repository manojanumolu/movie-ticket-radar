"""The monitoring engine.

One entry point, :func:`run_once`, is everything the GitHub Actions workflow
does. It is deliberately platform-agnostic: it asks ``platforms.get_provider``
for a snapshot and reasons entirely in ``monitor.models`` terms, so adding a
second ticketing site later means adding a provider, not editing this file.

Order of operations, and why:

1. Expire anything past its end time — *before* checking, so an expired
   monitor never gets one last check it shouldn't have had.
2. Skip monitors that aren't due yet (the workflow ticks faster than the
   slowest interval).
3. Re-list the city for any due monitor that still hasn't found its theatre
   or format (``monitor.discovery``) — rate-limited, one request per city —
   so a sibling event BookMyShow created *after* the monitor was saved is
   swept in this very tick, not after the next catalogue sync.
4. Collapse the running monitors into the listing reads they actually need
   (``monitor.sharing``) and fetch every read that anyone is due for, once.
   Several people waiting on the same film, city, dates and event share one
   read of BookMyShow — the venue and the format never reached the network
   in the first place, they filter the answer — and a monitor whose own
   clock was a few minutes behind the others' is evaluated against that
   read too, so their clocks agree from then on. A failure here becomes an
   ERROR record for every monitor waiting on it, never an availability.
5. Evaluate each theatre+format target independently, per monitor, against
   that read. Sharing the read changes no verdict.
6. Detect changes, send mail, and only then mark as notified — per monitor
   and per owner, so two accounts waiting on one read each get their own
   email, their own state and their own history.
7. Persist.
"""

from __future__ import annotations

import copy
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Callable, Iterable, Iterator

from config import publiclog, readonly, timezone
from config.firestore import FirestoreError
from config.store import load_discovery
from config.timezone import fmt_datetime, fmt_time, now_ist
from monitor.changes import Change, apply_outcome, detect_changes, mark_notified
from monitor.discovery import DiscoveryReport, discover_siblings, last_listed_at, pin_stored_identity, watch_identity
from monitor import allowance
from monitor import failure_alerts
from monitor import handoff
from monitor import capacity, reservations
from monitor import metrics
from monitor import ratelimit
from monitor import reads
from monitor.models import (
    Availability,
    CheckOutcome,
    Monitor,
    MovieRef,
    ReadFailure,
    SeatCategory,
    Showtime,
    Snapshot,
    TargetResult,
    TheatreTarget,
)
from monitor import policy
from monitor.sharing import SharingReport, describe, fetch_identity, select_for_fetch
from monitor.state import (
    worker_store,
    MonitorState,
    backend_name,
    expire_due_monitors,
    load_monitors_for_checking,
    load_state,
    record_history,
    save_monitors,
    save_state,
)
from monitor.models import ANY_FORMAT
from monitor.state import DUE_TOLERANCE_SECONDS
from platforms import get_provider, is_enabled, platform_name
from platforms.base import PlatformBlocked, PlatformError, PlatformNotFound, PlatformRateLimited
from platforms.request_gate import held_text


MAX_ALIGNMENT_WAIT = timedelta(seconds=60)


#: The longest a segment goes without reading the ACTIVE monitors themselves
#: (``_unchanged_monitors``).
ACTIVE_REREAD_EVERY = timedelta(minutes=5)


@dataclass(frozen=True)
class ActiveSnapshot:
    """The ACTIVE monitors exactly as one tick read them, before the policy
    normalized anything, and when."""

    monitors: tuple[Monitor, ...]
    read_at: datetime


@dataclass
class RunReport:
    """What one worker tick did — printed to the Actions log and asserted in tests."""

    started_at: datetime
    checked: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    expired: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    changes: list[Change] = field(default_factory=list)
    emails_sent: int = 0
    email_errors: list[str] = field(default_factory=list)
    #: What sibling-event discovery did before the checks (see ``monitor.discovery``).
    discovery: DiscoveryReport = field(default_factory=DiscoveryReport)
    #: How the due monitors collapsed into listing reads (``monitor.sharing``).
    sharing: SharingReport = field(default_factory=SharingReport)
    #: Listing reads this tick actually made — one per unique target, not one
    #: per monitor. ``len(checked) - fetches`` is the duplication avoided.
    fetches: int = 0
    #: The monitors and observed state this tick read and, where it changed
    #: them, wrote back — handed to the segment so deciding when to wake next
    #: does not read the same two collections a second time. Valid for this
    #: tick only; the next tick reads afresh.
    monitors: list[Monitor] = field(default_factory=list)
    state: dict[str, MonitorState] = field(default_factory=dict)
    #: What the next tick may reuse while the ACTIVE monitors stay the same
    #: (``_unchanged_monitors``). None: it must read them.
    active: ActiveSnapshot | None = None
    #: True when this tick reused ``known_state``: it read no state document,
    #: or only those of the monitors that were due (see ``run_once``).
    state_read_skipped: bool = False
    #: Monitor id → why ``monitor.policy`` refused it this tick. A refused
    #: monitor is never checked, never emailed, and never keeps a segment
    #: alive.
    rejected: dict[str, str] = field(default_factory=dict)
    #: Running monitors whose owners could not be looked up this tick: not
    #: checked, retried on the next tick.
    deferred: list[str] = field(default_factory=list)
    #: Listing reads that were due but did not fit this tick's request budget
    #: (``policy.TICK_REQUEST_BUDGET``). Untouched: still due, read first next tick.
    budget_deferred: list = field(default_factory=list)
    #: BookMyShow requests this tick's reads were expected to cost.
    budgeted_requests: int = 0
    #: Fast watches not checked this tick so that the others get whole answers
    #: (``reads.spacing``). Still due.
    gave_way: list[str] = field(default_factory=list)
    #: One due monitor held until its matching watch is due. Valid for this tick only.
    alignment_wait: tuple[str, datetime] | None = None
    #: BookMyShow is paused after HTTP 429 until then (``monitor.ratelimit``);
    #: the worker sleeps until it rather than ticking for due monitors.
    rate_limited_until: datetime | None = None
    #: A dry run (``run_once(dry_run=True)``): everything was evaluated and
    #: nothing was sent or written. ``would_send`` is every alert a real run
    #: would have emailed this tick; ``would_expire`` every monitor it would
    #: have marked EXPIRED.
    dry_run: bool = False
    would_send: list[Change] = field(default_factory=list)
    would_expire: list[str] = field(default_factory=list)
    #: Monitors confirmed deleted during this tick (by discovery, by the
    #: re-read before evaluation, or by a refused state write). Never
    #: checked, recorded, carried or parked again.
    gone: set[str] = field(default_factory=set)
    #: Monitor id → why the re-read just before evaluation withheld it:
    #: "missing", "not_running", "changed" or "unverified" (the store could
    #: not be read; nothing about it is accepted this tick).
    withheld: dict[str, str] = field(default_factory=dict)
    #: "<short id>: <reason>" for each alert not sent because, at its
    #: reservation or at the last look before SMTP, the monitor was no longer
    #: the running watch that was checked (or could not be read).
    withheld_alerts: list[str] = field(default_factory=list)
    #: Monitor id → why a checked monitor's observation was thrown away
    #: (its watch changed, stopped, lost an event the read used… after the
    #: result was accepted). Nothing of that check — availability,
    #: ``last_check_at``, alert marks — is kept or written.
    discarded: dict[str, str] = field(default_factory=dict)
    #: State documents of deleted monitors removed by the orphan sweep.
    orphans_swept: list[str] = field(default_factory=list)

    def summary(self) -> str:
        text = (
            f"checked={len(self.checked)} skipped={len(self.skipped)} "
            f"expired={len(self.expired)} failed={len(self.failed)} "
            f"changes={len(self.changes)} emails={self.emails_sent}"
        )
        if self.fetches:
            text += f" fetches={self.fetches}"
        if self.sharing.saved:
            text += f" saved={self.sharing.saved}"
        if self.alignment_wait:
            text += f' alignment_wait_until={self.alignment_wait[1].isoformat()}'
        if self.rate_limited_until:
            text += f" bookmyshow_paused_until={self.rate_limited_until.isoformat()}"
        if self.discovery.ran:
            text += f" discovery[{self.discovery.summary()}]"
        if self.dry_run:
            text += (f" DRY-RUN would_email={len(self.would_send)}"
                     f" would_expire={len(self.would_expire)} (nothing sent or written)")
        return text


def _watched_names(monitors: Iterable[Monitor]) -> list[tuple[str, str]]:
    """Every name that would tell a reader of the log what is waited for:
    film, events, theatres and the dates wanted."""
    names: list[tuple[str, str]] = []
    for m in monitors:
        names += [("watch", m.id), ("watch", short_id(m.id)), ("film", m.movie.title), *(("event", c) for c in (m.movie.event_code, *m.movie.variant_codes)),
                  *(("day", d) for d in m.date_codes)]
        for t in m.targets:
            names += [("theatre", t.venue_name), ("theatre", t.venue_name.split(":")[0]), ("theatre", t.venue_code),
                      *([("format", t.fmt)] if t.fmt and t.fmt != ANY_FORMAT else [])]
    return names


def short_id(monitor_id: str) -> str:
    """A monitor id as it appears in a log line. The repository — and so
    every Actions log — is public; eight characters still tell two monitors
    apart when reading a run, without publishing the whole identifier."""
    return monitor_id[:8]


# ──────────────────────────────────────────────────────────────────────────
# Evaluating one target against one snapshot
# ──────────────────────────────────────────────────────────────────────────
def evaluate_target(monitor: Monitor, target: TheatreTarget, snapshot: Snapshot) -> TargetResult:
    """Turn a snapshot into a verdict for one theatre+format.

    The ladder of "no" answers matters: not knowing the theatre exists, the
    theatre existing without this format, the format existing without an open
    sale, and the sale being sold out are four different situations, and the
    UI says four different things about them.

    Every one of those "no" answers is a claim about the *whole* listing, so
    none of them can be made from a partial read (``Snapshot.failures``). A
    request that did not answer may be the one that carries this theatre —
    a premium-format sibling event is precisely where a Dolby or IMAX screen
    is listed — and which theatres an unread event holds is not knowable
    from its name. So when a failed request could concern the dates this
    monitor watches, the only verdict that survives is the one a partial
    read can still prove: AVAILABLE, from a bookable show that *was* read.
    Anything else becomes UNKNOWN, which is not an answer: the target keeps
    its last real observation, nothing is re-armed and nothing is emailed.
    """
    result = _evaluate(monitor, target, snapshot)
    if result.availability is Availability.AVAILABLE:
        return result
    missing = snapshot.failures_for(monitor.date_codes)
    if not missing:
        return result
    print(f"    [partial] {target.venue_name} · {target.fmt}: {len(missing)} request(s) of this listing "
          f"did not answer ({', '.join(f.where for f in missing[:4])}{'…' if len(missing) > 4 else ''}) — "
          f"not recording '{result.availability.value}'; keeping the last observation")
    return TargetResult(
        target_key=target.key,
        venue_name=target.venue_name,
        fmt=target.fmt,
        availability=Availability.UNKNOWN,
        date_code=result.date_code,
        booking_url=result.booking_url,
        detail=describe_failures(missing),
    )


def describe_failures(failures: list[ReadFailure]) -> str:
    """One sentence for a read that came back in part."""
    if all(f.message == reads.UNREAD for f in failures):
        return (f"{len({f.event_code for f in failures})} other version(s) of this film are still to be read, "
                "so this check can't say what is or isn't listed. Not a 'no tickets' answer.")
    refused = sum(1 for f in failures if f.blocked)
    how = ("refused" if refused == len(failures)
           else "did not answer for" if not refused else "refused or did not answer for")
    return (f"BookMyShow {how} {len(failures)} part(s) of this listing, so this check "
            "can't say what is or isn't listed. Not a 'no tickets' answer.")


def _evaluate(monitor: Monitor, target: TheatreTarget, snapshot: Snapshot) -> TargetResult:
    """The verdict the snapshot's contents give, taken at face value.
    :func:`evaluate_target` decides whether a partial read may give it."""
    shows = [s for s in snapshot.showtimes if _same_venue(s, target)]
    wanted_dates = set(monitor.date_codes)

    if not shows:
        known_venue = any(_same_venue_code(v.code, v.name, target) for v in snapshot.venues)
        return TargetResult(
            target_key=target.key,
            venue_name=target.venue_name,
            fmt=target.fmt,
            availability=(
                Availability.THEATRE_NOT_AVAILABLE
                if not known_venue
                else Availability.SHOW_NOT_AVAILABLE
            ),
            detail=(
                "This theatre isn't listed for the movie yet."
                if not known_venue
                else "Theatre is listed, but no showtimes are published yet."
            ),
            booking_url=_booking_url(monitor, snapshot, "", target),
        )

    if wanted_dates:
        on_other_dates = [s for s in shows if s.date_code not in wanted_dates]
        shows = [s for s in shows if s.date_code in wanted_dates]
        if on_other_dates:
            print(f"    [filter] {target.venue_name}: ignoring {len(on_other_dates)} show(s) on "
                  f"{sorted({s.date_code for s in on_other_dates})} — watching {sorted(wanted_dates)} only")
        if not shows:
            return TargetResult(
                target_key=target.key,
                venue_name=target.venue_name,
                fmt=target.fmt,
                availability=Availability.SHOW_NOT_AVAILABLE,
                detail=f"No showtimes on the dates you're watching ({', '.join(sorted(wanted_dates))}).",
                booking_url=_booking_url(monitor, snapshot, sorted(wanted_dates)[0], target),
            )

    matching = [s for s in shows if target.matches_show(s)]
    if not matching:
        seen = sorted({label for s in shows for label in (s.format_labels or ("(no format)",))})
        print(f"    [filter] {target.venue_name}: {len(shows)} show(s) but none in '{target.fmt}' "
              f"— formats listed: {seen}")
        return TargetResult(
            target_key=target.key,
            venue_name=target.venue_name,
            fmt=target.fmt,
            availability=Availability.SHOW_NOT_AVAILABLE,
            detail=f"Shows are listed, but none in {target.fmt} (listed: {', '.join(seen)}).",
            date_code=shows[0].date_code,
            booking_url=_booking_url(monitor, snapshot, shows[0].date_code, target),
        )

    if monitor.is_category_watch:
        return _evaluate_categories(monitor, target, snapshot, matching)

    bookable = [s for s in matching if s.availability is Availability.AVAILABLE]
    if bookable:
        date_code = _earliest_date(bookable)
        return TargetResult(
            target_key=target.key,
            venue_name=target.venue_name,
            fmt=target.fmt,
            availability=Availability.AVAILABLE,
            showtimes=bookable,
            date_code=date_code,
            booking_url=_booking_url(monitor, snapshot, date_code, target),
            detail=f"{len(bookable)} showtime(s) bookable.",
        )

    # SOLD_OUT is a claim about everything this target watches, so every
    # matching show has to say so — and a show only says so when every one
    # of its seat categories does (``BookMyShowProvider._availability``).
    # One show that has not opened for sale, or whose status could not be
    # read, means the data cannot prove "no seats left": that is
    # NOT_BOOKABLE, the same rule the category watch below holds itself to.
    sold_out = [s for s in matching if s.availability is Availability.SOLD_OUT]
    date_code = _earliest_date(matching)
    if sold_out and len(sold_out) == len(matching):
        return TargetResult(
            target_key=target.key,
            venue_name=target.venue_name,
            fmt=target.fmt,
            availability=Availability.SOLD_OUT,
            showtimes=sold_out,
            date_code=date_code,
            booking_url=_booking_url(monitor, snapshot, date_code, target),
            detail="Every seat category is sold out.",
        )

    return TargetResult(
        target_key=target.key,
        venue_name=target.venue_name,
        fmt=target.fmt,
        availability=Availability.NOT_BOOKABLE,
        showtimes=matching,
        date_code=date_code,
        booking_url=_booking_url(monitor, snapshot, date_code, target),
        detail=(f"{len(sold_out)} of {len(matching)} showtime(s) are sold out; the rest "
                "haven't opened for booking or sent no status we can read."
                if sold_out else "Showtimes are listed but booking hasn't opened."),
    )


def _evaluate_categories(monitor: Monitor, target: TheatreTarget, snapshot: Snapshot,
                         shows: list[Showtime]) -> TargetResult:
    """The category watch's verdict for shows already narrowed to the
    theatre, the dates and the format: AVAILABLE only when one of the
    watched seat categories is bookable in one of them. Reads nothing the
    ordinary verdict did not — the categories came with the same response."""
    shows = [s for s in shows if monitor.matches_show_time(s)]
    if not shows:
        return TargetResult(
            target_key=target.key, venue_name=target.venue_name, fmt=target.fmt,
            availability=Availability.SHOW_NOT_AVAILABLE,
            detail=f"No show at {monitor.show_time} is listed yet.",
            booking_url=_booking_url(monitor, snapshot, "", target),
        )

    def watched(show: Showtime) -> list[SeatCategory]:
        # every BookMyShow block the watch names at this show — a logical
        # section can be more than one, and is matched with the show itself
        return [c for c in show.categories if monitor.watches_category(c, show)]

    live = [s for s in shows if any(c.availability is Availability.AVAILABLE for c in watched(s))]
    if live:
        date_code = _earliest_date(live)
        names = sorted({c.label for s in live for c in watched(s) if c.availability is Availability.AVAILABLE})
        return TargetResult(
            target_key=target.key, venue_name=target.venue_name, fmt=target.fmt,
            availability=Availability.AVAILABLE, showtimes=live, date_code=date_code,
            booking_url=_booking_url(monitor, snapshot, date_code, target),
            detail=f"{', '.join(names)} bookable at {len(live)} showtime(s).",
        )

    # SOLD_OUT only when every watched block BookMyShow lists says so: one
    # whose status could not be read is "we don't know", never "no seats
    # left" — and it keeps the whole verdict at "we don't know".
    listed = [s for s in shows if watched(s)]
    blocks = [c for s in listed for c in watched(s)]
    date_code = _earliest_date(shows)
    # …and only when no show in scope is still to open: a show that has
    # published no seat categories at all is not on sale yet, and its seats
    # are not "gone". (A show that *has* published its categories and simply
    # does not have this section is not waiting on anything.)
    unopened = [s for s in shows if not s.categories]
    if blocks and not unopened and all(c.availability is Availability.SOLD_OUT for c in blocks):
        return TargetResult(
            target_key=target.key, venue_name=target.venue_name, fmt=target.fmt,
            availability=Availability.SOLD_OUT, showtimes=listed, date_code=date_code,
            booking_url=_booking_url(monitor, snapshot, date_code, target),
            detail=f"{monitor.category_label}: no seats left at the shows listed.",
        )
    seen = sorted({c.label for s in shows for c in s.categories})
    if blocks and unopened and all(c.availability is Availability.SOLD_OUT for c in blocks):
        detail = (f"{monitor.category_label}: no seats left at {len(listed)} showtime(s); "
                  f"{len(unopened)} more haven't opened for booking.")
    elif any(watched(s) for s in shows):
        detail = f"{monitor.category_label} is listed, but BookMyShow sent no status we can read for it."
    elif seen:
        detail = f"{monitor.category_label} not listed for these shows (listed: {', '.join(seen)})."
    else:
        detail = "Shows are listed but no seat categories are published yet."
    return TargetResult(
        target_key=target.key, venue_name=target.venue_name, fmt=target.fmt,
        availability=Availability.NOT_BOOKABLE, showtimes=shows, date_code=date_code,
        booking_url=_booking_url(monitor, snapshot, date_code, target),
        detail=detail,
    )


def with_current_variants(movie: MovieRef) -> MovieRef:
    """The movie with its sibling events as the catalogue knows them today,
    unioned with the ones saved on the monitor. Never removes a sibling.

    Asked some thirty times a tick, so the answer is kept until the
    catalogue's file changes; the file was parsed anew each time."""
    from config.store import catalogue_file
    from monitor import catalogue

    path = catalogue_file(movie.platform)
    try:
        stat = path.stat()
        version = (str(path), stat.st_mtime_ns, stat.st_size, stat.st_ino, catalogue.find_entry)
    except OSError:
        version = None
    if version is None or _variants_of[0] != version:
        _variants_of[:] = [version, {}]
    known: dict[MovieRef, MovieRef] = _variants_of[1]
    if movie not in known:
        entry = catalogue.find_entry(movie.id)
        current = catalogue.movie_from_entry(entry).variants if entry else ()
        merged = tuple(dict.fromkeys((*movie.variants, *current)))
        known[movie] = movie if merged == movie.variants else replace(movie, variants=merged)
    return known[movie]


#: ``[the catalogue file's version, {film: the film with its events}]``
_variants_of: list = [None, {}]


def _hint_other_rows(monitor: Monitor, target: TheatreTarget | None) -> None:
    """Say so when the theatre *is* listed for this film — under another language.

    A film is one row per language, and each row sweeps only its own
    language's events. A Telugu monitor can therefore watch a theatre for
    hours that BookMyShow is already selling under the English row. That is
    the correct answer for the row, but it is the first thing to check when
    a "not listed yet" looks wrong, so the log says it outright.
    """
    if target is None:
        return
    from monitor import catalogue

    movie = monitor.movie
    mine = catalogue.find_entry(movie.id)
    title = (catalogue.movie_from_entry(mine).title if mine else movie.title).strip().lower()
    for entry in catalogue.list_entries(movie.region_slug, platform=movie.platform):
        other = catalogue.movie_from_entry(entry)
        if other.id == movie.id or other.title.strip().lower() != title:
            continue
        venue = next((v for v in catalogue.venues_from_entry(entry)
                      if _same_venue_code(v.code, v.name, target)), None)
        if venue is None:
            continue
        print(f"    [hint] {target.venue_name} is listed for '{other.title} · {other.language}' "
              f"({other.event_code}; formats: {', '.join(venue.formats) or 'unknown'}) — this "
              f"monitor watches the {movie.language or 'other'} row ({movie.event_code}) and "
              f"only sweeps that language's events")


def _same_venue(show: Showtime, target: TheatreTarget) -> bool:
    return _same_venue_code(show.venue_code, show.venue_name, target)


def _same_venue_code(code: str, name: str, target: TheatreTarget) -> bool:
    """Match on venue code, falling back to the name.

    Venue codes are stable, but a monitor saved months ago can outlive one, so
    a name match is kept as a safety net rather than dropping the theatre.
    """
    if code and target.venue_code and code == target.venue_code:
        return True
    return bool(name) and name.strip().lower() == target.venue_name.strip().lower()


def _earliest_date(shows: list[Showtime]) -> str:
    codes = sorted({s.date_code for s in shows if s.date_code})
    return codes[0] if codes else ""


def _booking_url(monitor: Monitor, snapshot: Snapshot, date_code: str,
                 target: TheatreTarget | None = None) -> str:
    """The link an alert carries: the *theatre's* booking page when the
    provider has one for this venue, else the movie's date page."""
    try:
        provider = get_provider(monitor.movie.platform)
    except PlatformError:
        return monitor.movie.source_url
    venue_page = getattr(provider, "venue_booking_url", None)
    if target is not None and target.venue_code and venue_page is not None:
        return venue_page(snapshot.movie, target.venue_code, date_code)
    return provider.booking_url(snapshot.movie, date_code)


# ──────────────────────────────────────────────────────────────────────────
# Reading the listing, and reading a monitor out of it
# ──────────────────────────────────────────────────────────────────────────
@dataclass
class Listing:
    """One read of a platform listing — or the reason there isn't one.

    Separated from the monitor it was read for so that several monitors
    waiting on the same listing can share it (``monitor.sharing``). A
    failure is carried here rather than raised, so every monitor in a shared
    group records the same honest ERROR instead of one of them swallowing it.
    """

    snapshot: Snapshot | None = None
    error: str = ""
    blocked: bool = False
    #: BookMyShow rate-limited the read (``platforms.request_gate``):
    #: ``refused`` — the gate held it, nothing was sent (a pause in force, a
    #: recovery probe elsewhere, or state it could not verify): not a check
    #: at all. Otherwise BookMyShow answered 429: a failed check.
    rate_limited: bool = False
    refused: bool = False
    retry_after: float | None = None
    until: datetime | None = None
    #: BookMyShow answered that the film's event does not exist (HTTP 404).
    gone: bool = False

    @property
    def ok(self) -> bool:
        return self.snapshot is not None


#: A listing read longer ago than this is not this check's own.
OWN_ANSWER = timedelta(minutes=5)


def fetch_listing(movie: MovieRef, date_codes: list[str] | None = None, venue_codes: list[str] | None = None,
                  skip: frozenset[tuple[str, str]] = frozenset(),
                  last: frozenset[tuple[str, str]] = frozenset()) -> Listing:
    """Read one platform listing. Never raises. ``skip``: ``(event, date)``
    left for a later check (``reads.choose``); ``last``: asked last.

    ``movie`` is taken as given — already resolved through the catalogue by
    the caller — so a shared read is made once with one reference rather than
    re-resolved per subscriber.

    ``venue_codes`` reaches only a provider that reads per cinema
    (``reads_per_venue``, PVR INOX); BookMyShow reads a whole city per event
    and is called exactly as before. A platform that is not enabled is never
    read at all: a monitor on it records an honest ERROR.
    """
    if not is_enabled(movie.platform):
        return Listing(error=f"{platform_name(movie.platform)} is not enabled in TicketRadar; "
                             "nothing was checked.")
    try:
        provider = get_provider(movie.platform)
        if getattr(provider, "reads_per_venue", False):
            snapshot = provider.fetch(movie, date_codes or None, venue_codes=list(venue_codes or []))
        else:
            if _tick is not None and hasattr(provider, "tick"):
                provider.tick = _tick
            try:
                snapshot = provider.fetch(movie, date_codes or None, **({"skip": skip} if skip else {}),
                                          **({"last": last} if last else {}))
            finally:
                if _tick is not None and hasattr(provider, "tick"):
                    provider.tick = None
    except PlatformBlocked as exc:
        return Listing(error=str(exc), blocked=True)
    except PlatformRateLimited as exc:
        return Listing(error=str(exc), rate_limited=True, refused=exc.refused,
                       retry_after=exc.retry_after, until=exc.until)
    except PlatformError as exc:
        return Listing(error=str(exc), gone=isinstance(exc, PlatformNotFound))
    except Exception as exc:  # noqa: BLE001 - a parser bug must not kill the run
        return Listing(
            error=f"Unexpected failure while reading the listing: {type(exc).__name__}: {exc}",
        )
    return Listing(snapshot=snapshot)


def _in_turn(dates: list[str], at: datetime) -> list[str]:
    """Beginning with another one at each check: of dates not on sale only the
    first is really asked for, and each is to be, now and then."""
    turn = int(at.timestamp() // 300) % len(dates) if dates else 0
    return [*dates[turn:], *dates[:turn]]


def _own(listing: Listing) -> Listing:
    """The listing, if it was read for this check and says what was asked.

    What was answered about something else (``Snapshot.unsettled``) counts as
    not answered. A listing from some time ago is none at all: whatever hands
    one over, no alert and no "not available" comes of it."""
    snapshot = listing.snapshot if listing is not None else None
    if snapshot is None:
        return listing
    if timezone.now_ist() - snapshot.fetched_at > OWN_ANSWER:         # by the clock the adapter reads
        return Listing(error=f"The listing read is from {fmt_time(snapshot.fetched_at)}, not from this check.")
    if snapshot.unsettled:
        return replace(listing, snapshot=replace(snapshot, failures=[*snapshot.failures, *snapshot.unsettled]))
    return listing


def _rate_limited(listing: Listing) -> bool:
    """Did this read meet HTTP 429 — the whole read, or any part of it?"""
    if listing is None:
        return False
    if getattr(listing, "rate_limited", False) or ratelimit.is_rate_limited(getattr(listing, "error", "")):
        return True
    failures = getattr(listing.snapshot, "failures", None) or []
    return any(ratelimit.is_rate_limited(getattr(f, "message", "")) for f in failures)


def reads_per_venue(platform: str) -> bool:
    """Does this platform's provider read per cinema (PVR INOX)? BookMyShow
    does not, and its read is made exactly as it always was."""
    try:
        return bool(getattr(get_provider(platform), "reads_per_venue", False))
    except PlatformError:
        return False


def outcome_for(monitor: Monitor, listing: Listing, *, at: datetime | None = None,
                rests_on: datetime | None = None) -> CheckOutcome:
    """Evaluate one monitor's targets against a listing already read.

    Pure with respect to the network: every monitor sharing a listing is
    evaluated independently here, against its own targets, its own dates and
    its own format rules, so sharing the read changes no verdict.
    """
    at = at or now_ist()
    if not listing.ok:
        return CheckOutcome(monitor.id, at, ok=False, error=listing.error, blocked=listing.blocked)
    snapshot = listing.snapshot
    results = [evaluate_target(monitor, t, snapshot) for t in monitor.targets]
    missing = snapshot.failures_for(monitor.date_codes)
    if missing and results and not any(r.availability.is_answer for r in results):
        # A partial read that could answer for none of this monitor's
        # targets is, for this monitor, a check that did not happen. Recorded
        # as one (state untouched, "couldn't check" on the page) rather than
        # as a successful check that learned nothing.
        return CheckOutcome(monitor.id, at, ok=False, error=describe_failures(missing),
                            blocked=all(f.blocked for f in missing), partial=True)
    return CheckOutcome(monitor.id, at, ok=True, results=results, partial=bool(missing), rests_on=rests_on)


def _choose(group, seen, running: list[Monitor], state: dict[str, MonitorState], at: datetime, everything: bool,
            have: reads.Have = lambda _e, _d: False, pace: tuple[timedelta, timedelta] | None = None,
            slower: reads.Slower = reads.Slower(), answered_for: bool = False):
    """``reads.choose`` with the room there is now. It only saves requests: if
    it cannot decide, the whole family is read, when that fits."""
    def extra(kept: int) -> int:
        if answered_for:
            return 0
        ahead = reads.ahead(running, state, at, seen, resolve=with_current_variants, begun=[m.id for m in group.monitors],
                            slower=slower)
        return allowance.extra([(at, reads.least(group, seen, have)), *ahead], at, kept=kept)

    try:
        refresh, relied = pace or (reads.REFRESH, reads.RELIED_ON)
        # When the films take turns, what this one leaves is lost, not saved for another.
        waiting = [] if slower.times > 1 else reads.others_waiting(group, running, seen, at, refresh=refresh,
                                                                   resolve=with_current_variants)
        return reads.choose(group, seen, at, extra=extra, refresh=refresh, waiting=waiting, everything=everything,
                            free_now=lambda: (allowance.left(at) or 0) - reads.least(group, seen, have),
                            have=have, relied=relied, again=reads.due_again(running, seen, at, relied,
                                                                                    resolve=with_current_variants))
    except Exception as exc:  # noqa: BLE001 - never worth a check
        print(f"::warning::{group.key.label}: reading every event ({type(exc).__name__})", flush=True)
        return group


def _have(tick: handoff.Tick | None, group) -> reads.Have:
    """Which parts of this film were answered in this very tick already."""
    region = group.key.region_slug
    return lambda event, date: tick is not None and tick.has(region, event, date)


#: The answers of the read being made (:func:`fetch_listing`).
_tick: handoff.Tick | None = None


@contextmanager
def _answers_shared(platform: str, tick: handoff.Tick | None) -> Iterator[None]:
    """While a watch is read, the adapter passes answers on (``monitor.handoff``)."""
    global _tick
    _tick = tick if platform == "bookmyshow" else None
    try:
        yield
    finally:
        _tick = None


def _waited_long(group, state: dict[str, MonitorState], at: datetime) -> bool:
    """Is a check of this group late by an interval of its own, or was it
    never made? Before, small ones may pass: they take little, and a large
    one would hold them all up for minutes although there is room for them."""
    for m in group.monitors:
        last = getattr(state.get(m.id), "last_check_at", None)
        if last is None or at - last >= 2 * timedelta(minutes=m.interval_minutes):
            return True
    return False


def _listed_at(group, clock: Callable[[], dict]) -> datetime | None:
    """When the city was last listed, and with it this film's versions.
    ``clock``: reads the discovery clock."""
    if group.movie.platform != "bookmyshow":
        return None
    try:
        when, ok = last_listed_at(f"{group.movie.platform}:{group.movie.region_slug}", clock(), sure=True)
    except Exception:  # noqa: BLE001 - then it is not known, and said so
        return None
    return when if ok else None


def _room_given(running: list[Monitor], present: set[str], state: dict[str, MonitorState], at: datetime,
                dry_run: bool) -> reservations.Given:
    """``reservations.decide`` with what the worker knows."""
    def checked(m: Monitor) -> bool:
        last = getattr(state.get(m.id), "last_check_at", None)
        return last is not None and timedelta(0) <= at - last < timedelta(hours=3)

    def ran(m: Monitor) -> bool:
        ms = state.get(m.id)
        return getattr(ms, "last_check_at", None) is not None and (not ms.held or ms.held_minutes > 0)
    missed = [ms.unanswered for m in running if (ms := state.get(m.id)) is not None and ms.check_count]
    try:
        shut = capacity.not_on_sale(at)
    except Exception:  # noqa: BLE001 - then every date counts as on sale
        shut = lambda _code, _day: False  # noqa: E731
    try:
        store = worker_store()
    except Exception:  # noqa: BLE001 - decide() then finds no document it can read
        store = None
    return reservations.decide(running, checked, at, store, ran=ran, present=present, resolve=with_current_variants,
                               fails=round(sum(missed) / len(missed), 1) if missed else 0.0, shut=shut, write=not dry_run)


def _say_who_waits(running: list[Monitor], given: reservations.Given, state: dict[str, MonitorState], at: datetime) -> bool:
    """Tell the owners, in their monitors' own records. True: something to save."""
    dirty = False
    for m in running:
        ms = state[m.id]
        why = given.waits.get(m.id, reservations.SLOWER if m.id in given.at_most else None)
        if why is None:
            if ms.held:
                ms.held, ms.held_minutes, ms.held_at, dirty = "", 0, None, True
        elif why and (given.fresh or ms.held != why):
            # What others take, for its owner's next estimate: a number only.
            ms.beside = _beside([o for o in running if o.id == m.id or o.id not in given.waits], at).get(m.owner_uid, ms.beside)
            ms.held, ms.held_minutes, ms.held_at, dirty = why, given.at_most.get(m.id, 0), at, True
    return dirty


def _beside(running: list[Monitor], at: datetime) -> dict[str, int]:
    """``reads.beside``; an estimate is never worth a check."""
    try:
        return reads.beside(running, at, resolve=with_current_variants, seen=allowance.events(at))
    except Exception as exc:  # noqa: BLE001
        print(f"[checker] not known what others take: {type(exc).__name__}", flush=True)
        return {}


def _unanswered(group, listing: Listing) -> float:
    """Of the requests of this check, the share that got no answer."""
    if not listing.ok:
        return 1.0
    asked = max(1, group.requests)
    return min(1.0, sum(f.message != reads.UNREAD for f in listing.snapshot.failures) / asked)


def _count_answers(group, listing: Listing) -> None:
    """For the owner (``monitor.metrics``)."""
    whole = (group.whole or group).key.request_count
    metrics.add("already_fresh", whole - group.requests)
    if listing is None or listing.refused:
        return
    metrics.add("failed", len(listing.snapshot.failures) if listing.ok else 1)


def _covers(before, group) -> bool:
    """Was a read of the same film made in this tick for all these dates? It
    chose which other events to add, and they are this group's as well
    (``handoff.Tick``). Choosing others here would be paid for twice."""
    a, b = (before.whole or before).key, (group.whole or group).key
    return (a.region_slug, a.event_code) == (b.region_slug, b.event_code) and bool(b.date_codes) and (
        set(a.date_codes) >= set(b.date_codes))


def _room_for_listing(running: list[Monitor], due: list[Monitor], at: datetime) -> bool:
    """Does a city listing leave the checks due now the requests they cannot
    do without? They come first (``discovery.RELIST_AT_LATEST`` bounds that)."""
    room = allowance.left(at)
    if room is None:
        return True
    seen = allowance.events(at)
    need = [reads.least(g, seen) for g in select_for_fetch(running, (m.id for m in due), resolve=with_current_variants)]
    return room > sum(n for n in need if n <= allowance.CAP)


#: "Listed", whatever could be bought there.
_LISTED = frozenset({Availability.SHOW_NOT_AVAILABLE, Availability.SOLD_OUT, Availability.NOT_BOOKABLE})


def _spacing(running: list[Monitor], at: datetime) -> reads.Slower:
    try:
        return reads.spacing(running, at, resolve=with_current_variants, seen=allowance.events(at))
    except Exception as exc:  # noqa: BLE001 - never worth a check
        print(f"::warning::the watches' spacing could not be worked out ({type(exc).__name__})", flush=True)
        return reads.Slower()


def _pace(running: list[Monitor], at: datetime) -> tuple[timedelta, timedelta]:
    """``reads.pace``, worked out once for a tick: the same for every film."""
    try:
        return reads.pace(running, at, resolve=with_current_variants, seen=allowance.events(at))
    except Exception as exc:  # noqa: BLE001 - never worth a check
        print(f"::warning::the watches' pace could not be worked out ({type(exc).__name__})", flush=True)
        return reads.REFRESH, reads.RELIED_ON


def _learned(group, listing: Listing, seen, at: datetime,
             relied: timedelta = reads.RELIED_ON) -> tuple[Listing, dict | None]:
    """The listing to judge the monitors by, and the film's record of what
    has been read (``reads.learn``; stored for this runner's later checks)."""
    try:
        snapshot, record = reads.learn(group, listing.snapshot, seen, at, gone=listing.gone, relied=relied)
    except Exception as exc:  # noqa: BLE001 - one film's answer is never worth the tick
        print(f"::warning::{group.key.label}: the answer could not be placed ({type(exc).__name__})", flush=True)
        if group.whole is None:
            return listing, None
        # Part of the film was read and it is not known which: no answer.
        return Listing(error="Only part of this film was read, so this check can't say what is listed."), None
    if record is not None:
        allowance.note_events(reads.film_key(group), record, at)
    return (listing if snapshot is listing.snapshot else replace(listing, snapshot=snapshot)), record


def _aimed_movie(group) -> MovieRef:
    """The film as the adapter is asked for it. When the read starts with a
    premium event, that event's own booking page stands behind its shows, as
    when it is read as a sibling."""
    if group.whole is None or group.movie.event_code == group.whole.movie.event_code:
        return group.movie
    page = getattr(get_provider(group.movie.platform), "_sibling_url", None)
    return replace(group.movie, source_url=page(group.whole.movie, group.movie.event_code)) if page else group.movie


def _keep_theatre_seen(outcome: CheckOutcome, ms: MonitorState, venues: Iterable[str] = (),
                       monitor: Monitor | None = None) -> None:
    """After a read that left out other events of the film
    (``reads.choose``), "this theatre isn't listed" cannot be said of one an
    earlier read found under them (``venues``: on this runner): it stays
    "listed, not in this format"."""
    for result in outcome.results:
        before = ms.targets.get(result.target_key)
        target = monitor.target(result.target_key) if monitor is not None else None
        if result.availability is Availability.THEATRE_NOT_AVAILABLE and (
                (before is not None and before.availability in _LISTED)
                or (target is not None and target.venue_code in venues)):
            result.availability = Availability.SHOW_NOT_AVAILABLE
            result.detail = f"Theatre is listed, but not in {result.fmt} yet."


def check_monitor(monitor: Monitor, *, at: datetime | None = None) -> CheckOutcome:
    """Read the platform once and evaluate every target. Never raises.

    The single-monitor path, unchanged in behaviour: a theatre often releases
    a film under a *new* premium-format event (a "Dolby Cinema 2D" sibling
    that did not exist when the monitor was saved), so the sweep is the film
    as the catalogue knows it now, not as of the day the monitor was created.
    """
    at = at or now_ist()
    movie = with_current_variants(monitor.movie)
    if reads_per_venue(movie.platform):
        listing = fetch_listing(movie, monitor.date_codes, venue_codes=[t.venue_code for t in monitor.targets])
    else:
        listing = fetch_listing(movie, monitor.date_codes)
    return outcome_for(monitor, listing, at=at)


# ──────────────────────────────────────────────────────────────────────────
# The worker tick
# ──────────────────────────────────────────────────────────────────────────
#: Availabilities that mean "this theatre was in the listing when we looked".
_SEEN_LISTED = frozenset({Availability.AVAILABLE, Availability.SOLD_OUT, Availability.NOT_BOOKABLE,
                          Availability.SHOW_NOT_AVAILABLE})


def _warn_if_listing_vanished(group, listing: Listing, state: dict[str, MonitorState]) -> None:
    """A canary, not a verdict: one warning when a listing that monitors had
    seen theatres in comes back *complete and with no theatres at all*.

    A film leaving cinemas looks like this too, so nothing is held back or
    changed — the read is recorded as it stands. But it is also exactly what
    a response-format change that slipped past validation would look like,
    and that must not be silent. It fires on the transition only: once the
    empty read is recorded the monitors no longer count as having seen the
    theatre, so a film that has genuinely gone warns once, not every tick.
    """
    snapshot = listing.snapshot
    if snapshot is None or snapshot.venues or snapshot.failures:
        return
    had = [m for m in group.monitors
           if any(ts.availability in _SEEN_LISTED
                  for ts in (state.get(m.id) or MonitorState()).targets.values())]
    if had:
        print(f"::warning::{group.key.label} came back with no theatres at all, though "
              f"{len(had)} monitor(s) had seen theatres listed there. If the film is still "
              "showing, BookMyShow's response format may have changed.", flush=True)


def _record_history_safely(monitor: Monitor, kind: str, message: str, **kwargs) -> None:
    """The activity log is a convenience; a check and its alert are not.
    A history write that fails is logged and dropped — it must never undo a
    check, lose the record that an email went out, or end the tick."""
    try:
        record_history(monitor, kind, message, **kwargs)
    except Exception as exc:  # noqa: BLE001 - never worth a tick
        print(f"    history not written for {short_id(monitor.id)} ({type(exc).__name__})", flush=True)


def _persist_now(state: dict[str, MonitorState], carry: dict[str, MonitorState] | None,
                 monitor_id: str, *, mirror: bool, park: bool = True,
                 gone: set[str] | None = None,
                 require: Callable[[Monitor | None], str] | None = None,
                 expect: bool = False) -> str:
    """Write one monitor's state record now. Never raises. Returns
    "stored", "failed" (the store could not be written) or why the record
    was refused ("missing", or ``require``'s reason).

    Used to prepare an alert, record a possible SMTP attempt, or take
    back an unsent alert. Only that monitor's record:
    the ones the tick has not reached yet are still blank and are not worth
    a write. The store client already retries passing failures. If the store
    still refuses and ``park`` is set, the record is parked in ``carry`` —
    a ``--loop`` segment's own memory.
    """
    try:
        refused = save_state(state, mirror=mirror, only=[monitor_id], missing=gone,
                             require={monitor_id: require} if require is not None else None,
                             expect=[monitor_id] if expect else None)
    except Exception as exc:  # noqa: BLE001 - reported; the caller decides
        print(f"::warning::monitoring state could not be saved ({type(exc).__name__})", flush=True)
        if park and carry is not None and monitor_id not in (gone or ()) and monitor_id in state:
            carry[monitor_id] = state[monitor_id]
        return "failed"
    if refused and monitor_id in refused:
        # Not written: the monitor was deleted (never recreated), or — for an
        # alert's reservation — is no longer the running watch that was
        # checked. Whatever the caller was about to send is not sent.
        if refused[monitor_id] == "missing" and gone is not None:
            _forget(monitor_id, state, carry, gone)
        return refused[monitor_id]
    if carry is not None:
        carry.pop(monitor_id, None)
    return "stored"


def _unmark(ms: MonitorState, target_key: str, previous) -> None:
    """Undo :func:`mark_notified` for one target: the alert did not go out."""
    if previous is None:
        ms.targets.pop(target_key, None)
    else:
        ms.targets[target_key] = previous


def _keep_notification(before: MonitorState, current: MonitorState, target_key: str) -> None:
    target = before.target(target_key)
    delivered = current.targets[target_key]
    target.notified_at = delivered.notified_at
    target.notified_availability = delivered.notified_availability
    target.notified_showtime_keys = list(delivered.notified_showtime_keys)
    target.new_showtime_notice_at = delivered.new_showtime_notice_at
    target.delivery = delivered.delivery
    target.delivery_at = delivered.delivery_at
    target.observations = copy.deepcopy(delivered.observations)


#: A ``sending``/``submitting`` mark older than this was left by a worker
#: that died mid-delivery. A live attempt takes well under two minutes (two
#: 30-second SMTP connections, a 3-second pause and two store writes), and
#: one worker segment runs at a time, so ten minutes cannot be a live one.
DELIVERY_STALE = timedelta(minutes=10)


def reconcile_deliveries(ms: MonitorState, now: datetime) -> list[tuple[str, str]]:
    """Settle alert deliveries a dead worker left in flight. Returns
    ``[(target_key, "rearmed" | "uncertain"), …]``.

    * ``sending`` — the worker died before logging in to Gmail and handing
      the message over: nothing left it, so the alert is owed again. The
      next check that sees tickets sends it (the reservation and guarded
      writes run again, so two workers still cannot both send it).
    * ``submitting`` — the worker died after logging in, with the message
      possibly handed over: Gmail may have accepted it. It is *not* resent
      (that could duplicate it); it becomes ``uncertain`` and the caller
      raises the GitHub fallback so a person can check.
    """
    from monitor.models import Availability

    settled = []
    for key, ts in ms.targets.items():
        if ts.delivery not in ("sending", "submitting"):
            continue
        if ts.delivery_at is not None and now - ts.delivery_at < DELIVERY_STALE:
            continue                                   # in flight in a live worker
        if ts.delivery == "sending":
            ts.notified_availability = Availability.UNKNOWN if \
                ts.notified_availability is Availability.AVAILABLE else ts.notified_availability
            ts.new_showtime_notice_at = None
            ts.delivery, ts.delivery_at = "", now
            ts.release_carried()                       # owed again, each as it was
            settled.append((key, "rearmed"))
        else:
            ts.delivery, ts.delivery_at = "uncertain", now
            ts.uncertain_carried()                     # never resent; each owes its fallback
            settled.append((key, "uncertain"))
    return settled


class _LostRace(Exception):
    """Another worker changed this alert's record first: this one must not
    send, and must not write over what the other one recorded."""


def _unconfirmed(monitor: Monitor, key: str, seen: dict, fallback) -> str:
    """What the public issue leaves out, for the owner's own history."""
    target = monitor.target(key)
    where = f" at {target.venue_name} ({target.fmt})" if target else ""
    times = [fmt_datetime(t) for t in map(timezone.parse_iso, (seen.get("detected_at"), *(seen.get("earlier") or ()))) if t]
    return (f"The alert email{where} did not surely arrive. Seen {', '.join(times) or 'earlier'} IST. "
            f"GitHub reference {fallback.reference(monitor, key, seen)}.")


def _settle_fallbacks(monitor: Monitor, ms: MonitorState) -> None:
    """Publish every GitHub fallback a stored observation still owes. Each is
    cleared only once GitHub itself confirmed the issue (see
    fallback.publish_alert_status), so a GitHub outage, a closed issue, or a
    worker dying before the record is saved leaves it owed to the next
    check. An uncertain observation is dropped once its fallback is out: it
    is never resent."""
    from notifications import fallback

    for key, ts in ms.targets.items():
        group = ts.fallback_group()
        if group is not None and fallback.publish_alert_status(monitor, key, group[0], group[1],
                                                               ms.last_email_error):
            ts.fallback_published()
            _record_history_safely(
                monitor, "EMAIL", _unconfirmed(monitor, key, group[0], fallback), mirror=False, at=now_ist())
        # An uncertain observation whose fallback is out is never resent.
        ts.observations = [o for o in ts.observations
                           if not (o.get("status") == "uncertain" and not o.get("fallback"))]


def _owed_observations(ms: MonitorState, changes: list[Change]) -> list[Change]:
    """Observed ticket alerts still owed whose target this check did not
    alert again (the tickets were gone, or the check failed): one dated
    email per target, the newest observation as the record and every older
    one named with its time. Never while one is in flight; never an
    uncertain one."""
    from monitor.changes import ChangeKind

    have = {c.target_key for c in changes}
    owed = []
    for key, ts in ms.targets.items():
        pending = [o for o in ts.owed_observations()
                   if o["change"].get("kind") == ChangeKind.TICKETS_LIVE.value]
        if not pending or key in have or ts.delivery in ("sending", "submitting"):
            continue
        record = Change.from_dict(pending[-1]["change"], historical=True)
        record.earlier = [o["change"].get("detected_at") for o in pending[:-1] if o["change"].get("detected_at")]
        owed.append(record)
    return owed


def _notify(notifier, monitor: Monitor, change: Change, before_submit: Callable[[], None]) -> None:
    """Call the notifier with the pre-submit hook when it takes one. A
    notifier that cannot report the moment it hands the message over is
    treated as handing it over at once — the conservative side: a worker
    dying during it leaves the alert ``uncertain``, never resent twice."""
    import inspect

    try:
        params = inspect.signature(notifier).parameters
    except (TypeError, ValueError):
        params = {}
    if "before_submit" in params or any(p.kind is p.VAR_KEYWORD for p in params.values()):
        notifier(monitor, change, before_submit=before_submit)
    else:
        before_submit()
        notifier(monitor, change)


def _park(state: dict[str, MonitorState], carry: dict[str, MonitorState] | None,
          gone: set[str] = frozenset()) -> None:
    """Keep unsaved records for the next tick — never a deleted monitor's."""
    if carry is not None:
        carry.update({mid: ms for mid, ms in state.items() if ms.is_dirty() and mid not in gone})
        for mid in gone:
            carry.pop(mid, None)


def _forget(monitor_id: str, state: dict[str, MonitorState],
            carry: dict[str, MonitorState] | None, gone: set[str]) -> None:
    """A monitor confirmed deleted: out of this tick's state, out of the
    segment's carry, and remembered so nothing parks or writes it again."""
    gone.add(monitor_id)
    state.pop(monitor_id, None)
    if carry is not None:
        carry.pop(monitor_id, None)


#: The clock that measures time passing *during* a tick. Replaced by tests
#: that need a monitor to expire while its request is in flight.
_monotonic = time.monotonic
#: ``(at, monotonic reading)`` taken when the current tick began.
_tick_origin: tuple[datetime, float] | None = None


def _decision_time(at: datetime) -> datetime:
    """The moment a decision is taken: the tick's ``at`` plus the time that
    has passed since the tick began. ``at`` is when the tick *began*; a
    monitor that expired while its showtimes were being read must be judged
    by the time its result is accepted, not by the time the request went
    out. Measured on a monotonic clock, so it is exactly the elapsed time
    whatever the wall clock (or a replay's ``at``) says."""
    origin = _tick_origin
    if origin is None or origin[0] != at:
        return at
    return at + timedelta(seconds=max(0.0, _monotonic() - origin[1]))


def _event_codes(movie: MovieRef) -> frozenset[str]:
    """The film's own event and its sibling events, normalised as a fetch key
    normalises them (``sharing.fetch_identity``)."""
    return frozenset(c.strip().upper() for c in (movie.event_code, *movie.variant_codes) if c and c.strip())


def read_codes(movie: MovieRef) -> frozenset[str]:
    """Every event a listing read for ``movie`` (already resolved through the
    catalogue) asked for — the events that can support its results."""
    return _event_codes(movie)


def _removed_events(fresh: Monitor, monitor: Monitor, read: frozenset[str]) -> frozenset[str]:
    """Events the listing was read with that ``fresh`` no longer watches:
    removed from the stored document since the tick read it, or no longer
    among the events the monitor resolves to now (its own and the
    catalogue's). Showtimes do not say which event carried them, so a read
    that used *any* removed event is not trusted for that monitor."""
    removed = _event_codes(monitor.movie) - _event_codes(fresh.movie)
    current = _event_codes(with_current_variants(fresh.movie))
    return (read & removed) | (read - current)


def _ineligible(fresh: Monitor | None, monitor: Monitor, when: datetime,
                read: frozenset[str] = frozenset()) -> str:
    """'' when ``fresh`` (the monitor as stored now) is still the running
    watch ``monitor`` was checked as, and still watches every event of the
    listing read (``read``) behind the result; otherwise why not."""
    if fresh is None:
        return "missing"
    if not fresh.is_running(when):
        return "not_running"
    if watch_identity(fresh) != watch_identity(monitor):
        return "changed"
    if read and _removed_events(fresh, monitor, read):
        return "event_removed"
    return ""


def _discard_observation(monitor_id: str, state: dict[str, MonitorState],
                         carry: dict[str, MonitorState] | None, report: "RunReport", why: str) -> None:
    """A stale observation is thrown away whole: the record leaves this
    tick's memory (and the segment's carry), so neither the end-of-tick save
    nor a later tick writes its availability, ``last_check_at`` or alert
    marks. The store keeps what it held; the monitor is still due."""
    state.pop(monitor_id, None)
    if carry is not None:
        carry.pop(monitor_id, None)
    report.discarded[monitor_id] = why
    if monitor_id in report.checked:
        report.checked.remove(monitor_id)


def _drop_refused(state: dict[str, MonitorState], carry: dict[str, MonitorState] | None,
                  report: RunReport, refused: dict[str, str]) -> None:
    for monitor_id, why in refused.items():
        if monitor_id in report.checked:
            report.withheld[monitor_id] = why
        if why == "missing":
            _forget(monitor_id, state, carry, report.gone)
            if monitor_id in report.checked:
                report.checked.remove(monitor_id)
        else:
            _discard_observation(monitor_id, state, carry, report, why)


def _revalidate(monitor: Monitor, at: datetime, read: frozenset[str] = frozenset()) -> str:
    """Re-read the monitor and judge it at the decision time. '' when it is
    still there, running and the same watch; otherwise why not. A store that
    cannot be read answers "unverified": an unverified monitor is not
    checked, recorded or alerted this tick (it is still due on the next)."""
    from monitor.state import fetch_monitor

    try:
        fresh = fetch_monitor(monitor.id)
    except Exception as exc:  # noqa: BLE001 - a read failure withholds, never accepts
        print(f"::warning::monitor {short_id(monitor.id)} could not be re-read before its result was "
              f"accepted ({type(exc).__name__}); not accepted this tick", flush=True)
        return "unverified"
    return _ineligible(fresh, monitor, _decision_time(at), read)


def _within_budget(groups: list, state: dict[str, MonitorState],
                   room: int | None = None) -> tuple[list, list]:
    """The reads this tick can afford, most overdue first, and the rest.

    Each read costs ``FetchKey.request_count`` BookMyShow requests. Reads
    are taken in order of how long their longest-waiting monitor has gone
    unchecked — never checked first — until :data:`policy.TICK_REQUEST_BUDGET`
    would be exceeded; the first is always taken, so a read can never be
    starved. What is left is not checked and not touched: it is still due,
    and the next tick (thirty seconds on) reaches it first, because it has
    now waited longest. One account's expensive monitors therefore delay
    their own checks, not everybody else's.
    """
    def waited(group) -> tuple[float, int]:
        # Since when it is due by its own interval, not since when it was
        # checked: ten minutes are late for one watch and nothing for another.
        seen = [state.get(m.id).last_check_at + timedelta(minutes=m.interval_minutes) for m in group.monitors
                if state.get(m.id) is not None and state.get(m.id).last_check_at is not None]
        if not seen or len(seen) < len(group.monitors):
            return float("inf"), 0           # a member never checked waits longest
        # As long as each other: whoever has been checked less often goes first.
        return -min(seen).timestamp(), -min(state[m.id].check_count for m in group.monitors)

    ordered = sorted(groups, key=waited, reverse=True)
    taken, left, spent = [], [], 0
    for group in ordered:
        cost = group.key.request_count
        if taken and spent + cost > policy.TICK_REQUEST_BUDGET:
            left.append(group)
            continue
        taken.append(group)
        spent += cost
    if left:
        print(f"[checker] request budget: {len(taken)} read(s) this tick ({spent} requests); "
              f"{len(left)} wait for the next tick", flush=True)
    if room is not None and spent > room:
        # Not all of them fit on this runner: whoever waited longest goes
        # first, or the same one would be left out on every runner.
        return taken, left
    # Keep the original order among the reads taken, so a tick with room
    # for everything behaves exactly as it always has.
    # Only among the watches of one film the one with the most dates goes
    # first: what it reads answers for the others (``handoff.Tick``).
    first: dict[tuple, int] = {}
    for i, g in enumerate(groups):
        first.setdefault((g.key.region_slug, g.key.event_code), i)
    order = {id(g): (first[(g.key.region_slug, g.key.event_code)], -len(g.key.date_codes), i)
             for i, g in enumerate(groups)}
    return sorted(taken, key=lambda g: order[id(g)]), left


def _wait_for_matching_watch(running: list[Monitor], due: list[Monitor],
                             state: dict[str, MonitorState], at: datetime,
                             align_before: datetime) -> tuple[str, datetime] | None:
    if len(running) != 2 or len(due) != 1:
        return None
    first = due[0]
    peer = next(m for m in running if m.id != first.id)
    if ({first.interval_minutes, peer.interval_minutes} != {5, 10}
            or first.movie.platform != "bookmyshow" or peer.movie.platform != "bookmyshow"):
        return None
    first_due = state[first.id].next_check_at(first.interval_minutes)
    peer_due = state[peer.id].next_check_at(peer.interval_minutes)
    # Bound the delay from the original deadline, even after a restart.
    if (first_due is None or peer_due is None or state[first.id].last_email_error
            or not first_due <= at < peer_due <= first_due + MAX_ALIGNMENT_WAIT
            or peer_due >= min(first.monitor_until, peer.monitor_until, align_before)):
        return None
    first_key = fetch_identity(with_current_variants(first.movie), first.date_codes)
    peer_key = fetch_identity(with_current_variants(peer.movie), peer.date_codes)
    if first_key == peer_key:
        return first.id, peer_due
    return None


def _no_mail_in_a_dry_run(monitor, change):
    raise AssertionError("a dry run must never reach the notifier")


def run_once(*, at: datetime | None = None, force: bool = False, monitor_id: str = "",
             mirror: bool = False, notifier=None,
             known_state: dict[str, MonitorState] | None = None,
             carry: dict[str, MonitorState] | None = None,
             dry_run: bool = False, align_before: datetime | None = None,
             known_active: ActiveSnapshot | None = None) -> RunReport:
    """Check every monitor that is due (see :func:`_run_once`).

    A segment passes ``align_before`` to use exact due times and allow a
    bounded hold before that handover cutoff. Forced and targeted runs
    bypass the hold. The scheduler recalculates it on each tick.

    ``dry_run`` evaluates exactly what a real tick would — the same reads,
    the same verdicts, the same change detection — and then sends nothing
    and writes nothing: no email, no "sent" mark, no observed state, no
    history, no monitor marked EXPIRED, no end date clamped, no sibling
    discovery (a city re-listing whose result would have to be stored). The
    alerts a real tick would send are in ``report.would_send``. The whole
    tick runs under :func:`config.readonly.read_only`, so any write that is
    reached anyway is refused rather than performed. A later real run sees
    the store exactly as it was, and alerts exactly as it would have.
    """
    if not dry_run:
        return _run_once(at=at, force=force, monitor_id=monitor_id, mirror=mirror, notifier=notifier,
                         known_state=known_state, carry=carry, dry_run=False, align_before=align_before,
                         known_active=known_active)
    with readonly.read_only():
        return _run_once(at=at, force=force, monitor_id=monitor_id, mirror=False,
                         notifier=_no_mail_in_a_dry_run, known_state=known_state, carry=None,
                         dry_run=True)


def _run_once(*, at: datetime | None, force: bool, monitor_id: str, mirror: bool, notifier,
              known_state: dict[str, MonitorState] | None,
              carry: dict[str, MonitorState] | None, dry_run: bool,
              align_before: datetime | None = None,
              known_active: ActiveSnapshot | None = None) -> RunReport:
    """Check every monitor that is due. This is what the workflow calls.

    ``mirror`` is False by default because inside Actions the workflow makes
    one commit of the whole data directory at the end; mirroring each write
    through the API as well would race it.

    ``known_state`` is the segment's own copy of the observed state from
    its previous tick — the records this same process last wrote. The
    worker is the only writer of state, and the workflow runs one segment
    at a time, so for a monitor that was running then and is running now
    that copy *is* what the store holds. When every running monitor is in
    it and none is due, this tick reads no state document: nothing would be
    checked, so nothing would be written. Anything else — a monitor that is
    new, extended, due, or was never checked; a forced tick; a tick for a
    named monitor — reads the state it needs. A monitor stopped or created
    in the app is noticed every tick (``known_active``), and expiry runs as
    it always has.

    ``known_active`` is what the previous tick read of the monitors. A tick
    with nothing to check asks Firestore only whether they are still the same
    and reuses it if so; see :func:`_unchanged_monitors`.

    ``carry`` is the segment's memory of state records a previous tick
    changed but could not save (the store was failing). They are laid over
    whatever this tick reads, still marked as changed, so a monitor already
    emailed is not emailed again and a monitor already checked is not
    checked again every tick for as long as the store is down. This tick
    empties ``carry`` when its own save succeeds and refills it when it does
    not. Repeated emails do not depend on it: each alert's "sent" mark is
    written to the store before the email goes out (``_check_one``), so a
    run with no memory of an earlier one — the single-pass workflow — does
    not send the same alert again.

    One monitor failing — an exception anywhere in its evaluation, its alert
    or its bookkeeping — is recorded against that monitor and the tick moves
    on to the next. An alert's state is saved before it is sent, not only at
    the end of the tick.
    """
    at = at or now_ist()
    global _tick_origin
    _tick_origin = (at, _monotonic())
    report = RunReport(started_at=at, dry_run=dry_run)

    if notifier is None:
        from notifications.email import send_change_email

        notifier = send_change_email

    # Only what can still be checked. On Firestore that is the ACTIVE
    # documents alone — a stopped or expired monitor is never read again by
    # the worker, and never written back by it either.
    if dry_run:
        # Read only. What *would* expire is reported; nothing is flipped —
        # a monitor past its end time is not running either way.
        stored, newly_expired = load_monitors_for_checking(), []
        report.would_expire = [m.id for m in stored if m.status.is_running and m.is_expired(at)]
    else:
        stored = None if force or monitor_id or carry else _unchanged_monitors(
            known_active, known_state, at, exact=align_before is not None)
        if stored is None:
            stored = load_monitors_for_checking()
            known_active = ActiveSnapshot(tuple(copy.deepcopy(stored)), at)
        report.active = known_active
        stored, newly_expired = expire_due_monitors(stored, at=at, mirror=mirror)
    report.expired = [m.id for m in newly_expired]

    # Nothing printed from here on names what is watched: the log is public.
    publiclog.protect(_watched_names(stored))

    # The worker is a security boundary of its own: a stored monitor is
    # data, not an instruction. ``monitor.policy`` binds each alert to its
    # owner's verified account address, enforces the intervals, the end-date
    # cap, admin-only features and the active-monitor limit, and refuses
    # anything malformed — whatever the document, the rules or the app said.
    # Pin each watch's identity as stored *before* the policy normalizes it in
    # memory: the store is compared with what it held, never with the
    # normalized copy (which would look "changed" on every attempt).
    pin_stored_identity(stored)
    screened = policy.screen(stored, at=at, resolver=policy.worker_resolver(backend_name()))
    report.rejected = dict(screened.rejected)
    report.deferred = [m.id for m in screened.deferred]
    for monitor_ref in screened.deferred:
        report.skipped.append(f"{short_id(monitor_ref.id)} (owner not verified yet)")
    for rejected_id in screened.rejected:
        report.skipped.append(f"{short_id(rejected_id)} (refused)")
    if screened.clamped and not dry_run:
        # The whole list: the JSON store rewrites its file from what it is
        # given, so a subset would drop every other monitor.
        save_monitors(stored, mirror=mirror, changed=screened.clamped)
        report.active = None                     # the store holds something newer now
    monitors = screened.eligible

    # One that waits for room is not due: its record need not be read again
    # every thirty seconds.
    remembered = reservations.remembered([m for m in monitors if m.is_running(at)], at)
    waits = remembered.waits if remembered is not None else {}
    slow = remembered.at_most if remembered is not None else {}

    def is_due(monitor: Monitor, current: MonitorState) -> bool:
        if monitor.id in waits:
            return False
        return _is_due(monitor, current, at, exact=align_before is not None,
                       **({"minutes": slow[monitor.id]} if monitor.id in slow else {}))

    sweeping = False
    confirmed_hold = ratelimit.current_hold(at)
    if known_state is not None and confirmed_hold is not None and not force and not monitor_id:
        state = known_state
        report.state_read_skipped = True
    elif known_state is not None and not force and not monitor_id and all(
        m.id in known_state and not is_due(m, known_state[m.id])
        for m in monitors if m.is_running(at)
    ):
        state = known_state
        report.state_read_skipped = True
    else:
        sweeping = not dry_run and _sweep_due(at)
        if sweeping or backend_name() != "firestore":
            state = load_state()
        else:
            # Only the records of monitors that can be checked: a finished
            # monitor's is kept for its owner and never needed here. Of those,
            # only the due ones when this process already holds the rest. The
            # guarded state write still checks the live monitor definition
            # before any consequential action.
            from monitor.state import load_states_for

            reuse = known_state is not None and not force and not monitor_id
            state = dict(known_state) if reuse else {}
            state.update(load_states_for([m.id for m in monitors if m.is_running(at) and
                                          (m.id not in state or is_due(m, state[m.id]))]))
            report.state_read_skipped = reuse
    if carry:
        # Records an earlier tick could not save: newer than the store's —
        # for the monitors still being checked. One stopped or deleted in
        # the app meanwhile is dropped, so no state is written for it.
        live_ids = {m.id for m in monitors}
        for stale in [mid for mid in carry if mid not in live_ids]:
            carry.pop(stale)
        state.update(carry)
    dirty = bool(newly_expired) or bool(carry)
    if sweeping:
        _sweep_orphans(state, {m.id for m in stored}, carry, report)
    running: list[Monitor] = []
    due: list[Monitor] = []
    #: Due on their own interval — as opposed to checked now only because the
    #: run was forced ("Check now"). Discovery lists the city more often only for these.
    naturally_due: set[str] = set()
    for monitor in monitors:
        if not monitor.is_running(at):
            if not monitor_id or monitor.id == monitor_id:
                report.skipped.append(f"{short_id(monitor.id)} ({monitor.status.value.lower()})")
            continue
        ms: MonitorState = state.setdefault(monitor.id, MonitorState())
        running.append(monitor)
        if monitor_id and monitor.id != monitor_id:
            continue
        if is_due(monitor, ms):
            naturally_due.add(monitor.id)
        if force or monitor.id in naturally_due:
            due.append(monitor)

    given = _room_given(running, {m.id for m in stored if m.is_running(at)}, state, at, dry_run)
    if given.waits or given.at_most or any(state[m.id].held for m in running):
        dirty = _say_who_waits(running, given, state, at) and not dry_run or dirty
        report.skipped += [f"{short_id(i)} (waits for room)" for i in given.waits]
        # Whoever waits takes no part in anything below. A shorter interval
        # that there is no room for yet is as if it had not been asked for.
        running = [replace(m, interval_minutes=given.at_most[m.id]) if m.id in given.at_most else m
                   for m in running if m.id not in given.waits]
        by_id = {m.id: m for m in running}
        due = [by_id[m.id] for m in due if m.id in by_id and (
            force or m.id not in given.at_most or _is_due(by_id[m.id], state[m.id], at, exact=align_before is not None))]
        naturally_due &= {m.id for m in due}

    if align_before is not None and not force and not monitor_id:
        report.alignment_wait = _wait_for_matching_watch(running, due, state, at, align_before)
        if report.alignment_wait:
            due.clear()

    # Too much is watched for everybody's whole answer: watches give way
    # (``reads.spacing``). They stay due, as set.
    slower = _spacing(running, at)
    if slower and not force and not monitor_id:
        now_due = {m.id for m in reads.turns(due, running, state, at, slower,
                                             tolerance=timedelta(seconds=DUE_TOLERANCE_SECONDS))}
        report.gave_way = [m.id for m in due if m.id not in now_due]
        due = [m for m in due if m.id in now_due]
        naturally_due &= now_due

    # BookMyShow answered 429 recently (this worker or another): no request
    # to it at all until the shared pause ends (``monitor.ratelimit``) — not
    # the city listing (discovery) and not a showtimes read (below). The
    # monitors stay due, nothing is recorded for them, and they are checked
    # on the first tick after it. The shared document is read once, and only
    # when a BookMyShow read is about to happen: an idle tick costs nothing.
    pause, pause_reason = None, ""
    watched = [m for m in running if m.movie.platform == "bookmyshow"]
    if not dry_run:
        # When these monitors' next checks fall due and what they take of the
        # shared request allowance; the catalogue sync may use only the rest.
        allowance.expect(lambda seen: reads.ahead(watched, state, at, seen, resolve=with_current_variants,
                                                  slower=slower), at)
    if any(m.movie.platform == "bookmyshow" for m in due):
        gate = ratelimit.install(clock=lambda: _decision_time(at))
        # The tick's permit: a write to the shared cooldown (a store that
        # cannot record a pause is never requested past), then the state.
        gate.role = allowance.MONITOR
        held = gate.begin(at)
        if held is not None:
            pause, pause_reason = held
            report.rate_limited_until = pause
            print(f"[checker] BookMyShow held {held_text(pause, pause_reason, fmt_time)}", flush=True)

    # A theatre that is "not listed yet" may be listed under a sibling event
    # BookMyShow created after the monitor was saved. Learn of such events
    # *before* fetching, so this tick's sweep is the film as it is now.
    # (Not in a dry run: what it learns has to be stored to be of any use,
    # and a dry run stores nothing. It evaluates on the siblings known now.)
    # Discovery stores what it learns itself — only ``movie.variants``, via
    # ``state.update_monitor_variants`` — so nothing here writes the tick's
    # stale copy of a monitor back over a stop, an expiry change or a
    # deletion made in the app since the tick began.
    if not dry_run:
        report.discovery = discover_siblings(monitors, due, state, at=at, mirror=mirror,
                                             naturally_due=naturally_due, decide=_decision_time,
                                             room=lambda: _room_for_listing(running, due, at),
                                             every=lambda: reads.list_every(running, at, seen=allowance.events(at),
                                                                            resolve=with_current_variants))
    if report.discovery.withdrawn:
        # Found deleted, stopped, expired or changed in the store while its
        # new events were being saved: not checked, emailed or recorded this
        # tick. A deleted monitor's record is dropped from this tick's state
        # *and* from ``carry`` — the segment's memory of unsaved records, laid
        # over the state above — or the end-of-tick save (or a later tick's)
        # would write a state document for a monitor that no longer exists.
        # A monitor that still exists keeps its carried record; only one this
        # tick created for it (never loaded) is dropped.
        for withdrawn_id, why in report.discovery.withdrawn.items():
            running = [m for m in running if m.id != withdrawn_id]
            due = [m for m in due if m.id != withdrawn_id]
            if why == "missing":
                _forget(withdrawn_id, state, carry, report.gone)
            elif state.get(withdrawn_id) is not None and state[withdrawn_id].loaded_as is None:
                state.pop(withdrawn_id)
            report.skipped.append(f"{short_id(withdrawn_id)} ({why.replace('_', ' ')} in the store)")

    # A listing read serves only monitors that are due now. Each is evaluated
    # independently against the fresh response from this tick.
    groups = select_for_fetch(running, (m.id for m in due), resolve=with_current_variants)
    room = allowance.left(at)
    # A read that may never be made takes no place in this tick's budget; it
    # is named below, after the ones that can be made.
    never = [g for g in groups if room is not None and g.movie.platform == "bookmyshow"
             and reads.least(g, allowance.events(at)) > allowance.CAP]
    groups, report.budget_deferred = _within_budget([g for g in groups if g not in never], state, room)
    groups += never
    checked_ids = {m.id for g in groups for m in g.monitors}
    deferred_ids = {m.id for g in report.budget_deferred for m in g.monitors}
    for monitor in running:
        if monitor.id in deferred_ids:
            report.skipped.append(f"{short_id(monitor.id)} (waiting for the next tick: request budget)")
        elif report.alignment_wait and monitor.id == report.alignment_wait[0]:
            report.skipped.append(f"{short_id(monitor.id)} (waiting for a matching due check)")
        elif monitor.id in report.gave_way:
            report.skipped.append(f"{short_id(monitor.id)} (gives way: too much is watched)")
        elif monitor.id not in checked_ids and (not monitor_id or monitor.id == monitor_id):
            report.skipped.append(f"{short_id(monitor.id)} (not due)")
    report.sharing = describe(groups)
    defer_validation = not dry_run and not force and not monitor_id and backend_name() == "firestore"
    if report.sharing.saved or report.sharing.aligned:
        print(f"[checker] sharing: {report.sharing.summary()}")

    queued = False
    read_before: list = []
    pace = _pace(running, at) if groups else (reads.REFRESH, reads.RELIED_ON)
    tick = handoff.Tick(pass_on=not dry_run) if any(g.movie.platform == "bookmyshow" for g in groups) else None
    beside = _beside(running, at)
    clock = lru_cache(maxsize=1)(lambda: load_discovery())                    # read once, and only if needed
    for group in groups:
        if group.shared:
            print(f"[checker] one read for {len(group.monitors)} monitors "
                  f"({len(group.subscribers)} account(s)) — {group.key.label}")
        if group.riders:
            print(f"[checker] aligned {', '.join(short_id(r) for r in group.riders)} "
                  f"to this read; due together from now on")
        if group.movie.platform == "bookmyshow" and pause is None:
            # The gate's view as of the start of the tick (or of this tick's
            # last answer): a 429 an earlier read met holds every later one.
            held = ratelimit.current_hold(_decision_time(at))
            if held is not None:
                pause, pause_reason = held
        if group.movie.platform == "bookmyshow" and pause is not None:
            report.rate_limited_until = pause
            for monitor in group.monitors:
                report.skipped.append(f"{short_id(monitor.id)} (BookMyShow held "
                                      f"{held_text(pause, pause_reason, fmt_time)}; still due)")
            continue
        if group.movie.platform == "bookmyshow":
            seen = allowance.events(at)
            have = _have(tick, group)
            room, need = allowance.left(at), reads.least(group, seen, have)
            if room is not None and (room < need or queued):
                # No room for this check yet. It stays due. A smaller one may go
                # first, until this one is late by its whole interval: then
                # nobody overtakes it. (One that needs more
                # than may ever be sent at once can never be made:
                # ``reads.too_large`` says so on the pages.)
                possible = need <= allowance.CAP
                queued = queued or possible and _waited_long(group, state, at)
                why = f"needs {need} requests, room for {room} now"
                metrics.add("deferred", need)
                print(f"[checker] {group.key.label}: {why}", flush=True)
                if possible:
                    report.rate_limited_until = report.rate_limited_until or max(
                        allowance.free_at(need, at), at + timedelta(seconds=30))
                for monitor in group.monitors:
                    report.skipped.append(f"{short_id(monitor.id)} ({why}; still due)")
                continue
            group = _choose(group, seen, running, state, at, force or bool(monitor_id), have, pace, slower,
                            any(_covers(g, group) for g in read_before))
            read_before.append(group)
        with allowance.counted_at(at):
            if reads_per_venue(group.movie.platform):
                listing = fetch_listing(group.movie, group.date_codes, venue_codes=group.venue_codes)
            else:
                with _answers_shared(group.movie.platform, tick):
                    listing = _own(fetch_listing(_aimed_movie(group), _in_turn(group.date_codes, at) if group.last else
                                                 group.date_codes, **({"skip": group.skip} if group.skip else {}),
                                                 **({"last": group.last} if group.last else {})))
        if group.movie.platform == "bookmyshow" and listing is not None and listing.refused:
            # The gate held the read before anything was sent: not a check.
            # Nothing is recorded for these monitors; they stay due.
            pause = listing.until or _decision_time(at) + ratelimit.UNVERIFIED_RETRY
            pause_reason = listing.error
            report.rate_limited_until = pause
            for monitor in group.monitors:
                report.skipped.append(f"{short_id(monitor.id)} (BookMyShow held until "
                                      f"{fmt_time(pause)}; still due)")
            continue
        if group.movie.platform == "bookmyshow" and _rate_limited(listing):
            # BookMyShow answered 429 (the adapter has told the gate): this
            # read is a failed check, and every later read waits.
            held = ratelimit.current_hold(_decision_time(at))
            pause, pause_reason = held if held is not None else (
                _decision_time(at) + ratelimit.BASE_COOLDOWN, "HTTP 429")
            report.rate_limited_until = pause
        _count_answers(group, listing)
        report.fetches += 1
        report.budgeted_requests += group.requests
        if not group.narrowed:
            _warn_if_listing_vanished(group, listing, state)

        listing, record = _learned(group, listing, allowance.events(at), at, pace[1])
        read = read_codes(group.movie)
        for monitor in group.monitors:
            # One monitor is one unit of failure. Whatever goes wrong inside
            # it — a parser surprise in its evaluation, its alert, its
            # bookkeeping — is this monitor's problem this tick, and the
            # next monitor is still checked.
            try:
                if _check_one(monitor, listing, state, report, at=at, mirror=mirror,
                              notifier=notifier, carry=carry, dry_run=dry_run, read=read,
                              defer_validation=defer_validation, whole=not group.narrowed,
                              venues=(record or {}).get("venues", ()),
                              rests_on=reads.rests_on(group, record, at),
                              coverage=reads.coverage(group, record, listing.snapshot, at) if listing.ok and
                              group.movie.platform == "bookmyshow" else None,
                              unanswered=_unanswered(group, listing), versions=reads.details(group, record)
                              if record is not None else [], listed_at=_listed_at(group, clock),
                              beside=beside.get(monitor.owner_uid)):
                    dirty = True
            except Exception as exc:  # noqa: BLE001 - isolate, report, move on
                dirty = True
                if monitor.id not in report.failed:
                    report.failed.append(monitor.id)
                print(f"::warning::monitor {short_id(monitor.id)} could not be processed this tick "
                      f"({type(exc).__name__}); the others continue", flush=True)

    if dirty and not dry_run:
        refused: dict[str, str] = {}
        try:
            save_state(state, mirror=mirror, missing=report.gone, rejected=refused)
        except Exception:
            _drop_refused(state, carry, report, refused)
            for monitor_id in list(report.gone):
                _forget(monitor_id, state, carry, report.gone)
            _park(state, carry, report.gone)
            raise
        _drop_refused(state, carry, report, refused)
        if carry is not None:
            carry.clear()

    if report.active is not None:
        held = {m.id: m.movie.variants for m in report.active.monitors}
        if any(m.movie.variants != held.get(m.id) for m in stored):
            report.active = None                 # discovery added a sibling event
    report.monitors = monitors
    report.state = state
    print(f"[checker] {report.summary()}")
    metrics.flush()
    return report


def _check_one(monitor: Monitor, listing: Listing, state: dict[str, MonitorState],
               report: RunReport, *, at: datetime, mirror: bool, notifier,
               carry: dict[str, MonitorState] | None, dry_run: bool = False,
               read: frozenset[str] = frozenset(), defer_validation: bool = False,
               whole: bool = True, venues: Iterable[str] = (), rests_on: datetime | None = None,
               coverage: tuple[int, int, int] | None = None, unanswered: float | None = None,
               versions: list[list] | None = None, listed_at: datetime | None = None,
               beside: int | None = None) -> bool:
    """Evaluate one monitor against a listing already read, alert on what
    changed and record it. Returns True when its state record changed.

    Reserve the alert in the store before contacting SMTP. A definitive
    failure allows a later eligible check to retry. Process loss before
    SMTP acceptance can leave an unsent alert reserved, and losing the
    SMTP reply can leave acceptance unknown.
    """
    ms = state[monitor.id]
    # Events left out on purpose, to be read by a later check, are no outage
    # to email about.
    unread = [f.message for f in listing.snapshot.failures_for(monitor.date_codes)] if listing.ok else []
    alerting_failures = (not dry_run and failure_alerts.watched(monitor)
                         and not (unread and set(unread) == {reads.UNREAD}))
    outcome = outcome_for(monitor, listing, at=at, **({"rests_on": rests_on} if rests_on is not None else {}))
    outcome.coverage, outcome.unanswered = coverage, unanswered
    outcome.versions, outcome.listed_at, outcome.beside = versions or [], listed_at, beside
    metrics.add("partial", int(outcome.partial))
    if not whole:
        _keep_theatre_seen(outcome, ms, venues, monitor)
    # The app may have changed the watch or removed an event during the read.
    # Validate before history, delivery or fallback work. A successful check
    # with only a state update can use the same transaction that saves it.
    validate_on_save = (
        defer_validation and outcome.ok and not alerting_failures
        and all(not target.observations and target.delivery not in ("sending", "submitting")
                for target in ms.targets.values())
        and not detect_changes(monitor, outcome, ms)
    )
    if not validate_on_save:
        withheld = _revalidate(monitor, at, read)
        if withheld:
            report.withheld[monitor.id] = withheld
            if withheld == "missing":
                _forget(monitor.id, state, carry, report.gone)
            elif withheld != "unverified" and ms.loaded_as is None:
                state.pop(monitor.id)
            report.skipped.append(f"{short_id(monitor.id)} ({withheld.replace('_', ' ')} "
                                  "when re-read; result not accepted)")
            return False
    accepted_at = _decision_time(at)
    ms.observation_guard = lambda fresh: _ineligible(
        fresh, monitor, _decision_time(at) if validate_on_save else accepted_at, read)
    #: The record as it was before this check: what a refused alert's
    #: reservation is taken back to.
    before = MonitorState.from_dict(ms.loaded_as or {})
    before.prepared_alert = ""
    ms.prepared_alert = ""
    from notifications import fallback
    from notifications.email import DeliveryUncertain, NotificationError
    print(f"[checker] {short_id(monitor.id)} — {monitor.movie.title} "
          f"({len(monitor.targets)} target(s))")
    if not dry_run:
        # An alert a dead worker left in flight: owed again, or uncertain.
        # Settled in both copies so no rollback below can restore the stale mark.
        now = now_ist()
        reconcile_deliveries(before, now)
        for key, how in reconcile_deliveries(ms, now):
            target = monitor.target(key)
            where = f"{target.venue_name} · {target.fmt}" if target else "a target"
            if how == "rearmed":
                print(f"::warning::monitor {short_id(monitor.id)}: an alert for {where} was interrupted "
                      "before it reached Gmail; it is owed again and goes out on the next check that "
                      "sees tickets", flush=True)
            else:
                print(f"::error::monitor {short_id(monitor.id)}: an alert for {where} was interrupted while "
                      "being handed to Gmail; it may or may not have arrived and is not resent", flush=True)
        _settle_fallbacks(monitor, ms)
    changes = [] if validate_on_save else detect_changes(monitor, outcome, ms)
    if not dry_run:
        changes += _owed_observations(ms, changes)
    apply_outcome(outcome, ms)
    if alerting_failures:
        failure_alerts.track(ms, outcome.ok, outcome.checked_at)

    if outcome.ok:
        report.checked.append(monitor.id)
        for result in outcome.results:
            print(f"    {result.venue_name} · {result.fmt} -> {result.availability.value}"
                  f"{' — ' + result.detail if result.detail else ''}")
            if result.availability is Availability.THEATRE_NOT_AVAILABLE:
                _hint_other_rows(monitor, monitor.target(result.target_key))
    else:
        report.failed.append(monitor.id)
        print(f"    check failed: {outcome.error}")
        if not dry_run:
            _record_history_safely(
                monitor, "ERROR",
                outcome.error if "still to be read" in outcome.error else
                "Couldn't check BookMyShow — connection problem, not a 'no tickets' answer.",
                mirror=mirror, at=at,
            )

    for change in changes:
        report.changes.append(change)
        if dry_run:
            # Reported, never sent and never marked: the next real run finds
            # this alert still owed and sends it.
            report.would_send.append(change)
            print(f"    [dry-run] would email: {change.headline} ({change.venue_name} · {change.fmt})")
            continue
        # Prepare without advancing the observation or marking delivery. If
        # the last look and cleanup both fail, a fresh worker still sees
        # the old observation and can safely make a new attempt.
        prepared = copy.deepcopy(before)
        prepared.loaded_as = ms.loaded_as
        prepared.prepared_alert = change.target_key
        state[monitor.id] = prepared
        require = lambda fresh: _ineligible(fresh, monitor, _decision_time(at), read)
        reserved = _persist_now(state, carry, monitor.id, mirror=mirror, park=False,
                                gone=report.gone, require=require, expect=True)
        if reserved != "stored":
            if reserved == "failed":
                state[monitor.id] = ms
                report.email_errors.append(f"{short_id(monitor.id)}: alert preparation failed; will retry")
                continue
            report.withheld_alerts.append(f"{short_id(monitor.id)}: {reserved}")
            _discard_observation(monitor.id, state, carry, report, reserved)
            return False

        last_look = _revalidate(monitor, at, read)
        if not last_look:
            # After this guarded write the email may go out. Its mark
            # protects against repeats after a crash or a lost SMTP reply.
            # There is no further Firestore read between this write and SMTP.
            ms.loaded_as = prepared.loaded_as
            state[monitor.id] = ms
            previous = copy.deepcopy(ms.targets.get(change.target_key))
            mark_notified(change, ms, at)
            armed_ts = ms.target(change.target_key)
            armed_ts.delivery, armed_ts.delivery_at = "sending", now_ist()
            # Every owed observation of this target rides on this email (a
            # live one adds itself), durably: if this worker dies, or the send
            # fails, and the tickets are gone by the next check, each can still
            # be sent as a dated record of what was seen. Older ones are named
            # in this email with their times.
            earlier = armed_ts.carry(None if change.historical else change.to_dict())
            if not change.historical:
                change.earlier = [o.get("detected_at") for o in earlier if o.get("detected_at")]
            carried = copy.deepcopy(armed_ts.observations)
            armed = _persist_now(state, carry, monitor.id, mirror=mirror, park=False,
                                 gone=report.gone, require=require, expect=True)
            if armed == "changed":
                # Another worker armed it first: it sends, this one does not.
                report.withheld_alerts.append(f"{short_id(monitor.id)}: changed")
                _discard_observation(monitor.id, state, carry, report, "changed")
                return False
            if armed != "stored":
                _unmark(ms, change.target_key, previous)
                last_look = armed
        if last_look:
            report.withheld_alerts.append(f"{short_id(monitor.id)}: {last_look}")
            if last_look == "missing":
                _forget(monitor.id, state, carry, report.gone)
                return False
            # The baseline retains notification marks for other targets that
            # already sent. This rollback must not publish this observation.
            before.loaded_as = prepared.loaded_as
            if last_look == "failed":
                # The final write may have landed without an acknowledgement.
                # Force an explicit cleanup even if the baseline looks clean.
                before.loaded_as = None
            state[monitor.id] = before
            _persist_now(state, carry, monitor.id, mirror=mirror, gone=report.gone)
            report.discarded[monitor.id] = last_look
            if monitor.id in report.checked:
                report.checked.remove(monitor.id)
            return False
        def before_submit(key=change.target_key) -> None:
            # Logged in to Gmail; nothing handed over yet. Record that it is
            # about to be, durably and guarded, or do not send at all.
            ms.target(key).delivery = "submitting"
            ms.target(key).delivery_at = now_ist()
            recorded = _persist_now(state, carry, monitor.id, mirror=mirror, park=False,
                                    gone=report.gone, require=require, expect=True)
            if recorded == "changed":
                raise _LostRace()
            if recorded != "stored":
                raise NotificationError("the alert's delivery could not be recorded; not sent, will retry")

        try:
            _notify(notifier, monitor, change, before_submit)
        except _LostRace:
            report.withheld_alerts.append(f"{short_id(monitor.id)}: changed")
            _discard_observation(monitor.id, state, carry, report, "changed")
            return False
        except DeliveryUncertain as exc:
            ms.last_email_error = str(exc)
            ms.target(change.target_key).delivery = "uncertain"
            ms.target(change.target_key).delivery_at = now_ist()
            print(f"::warning::monitor {short_id(monitor.id)}: {exc}; delivery will not be retried", flush=True)
            ms.target(change.target_key).uncertain_carried()
            _keep_notification(before, ms, change.target_key)
            # Not re-sent (it may have arrived), but not left to chance either:
            # the GitHub fallback is owed — recorded first, then published,
            # and cleared only once GitHub has it.
            _persist_now(state, carry, monitor.id, mirror=mirror, gone=report.gone)
            _settle_fallbacks(monitor, ms)
            continue
        except Exception as exc:  # noqa: BLE001 - retried on the next tick
            # Rearm for the next eligible check. A lost SMTP reply can leave acceptance ambiguous.
            _unmark(ms, change.target_key, previous)
            report.email_errors.append(f"{short_id(monitor.id)}: {exc}")
            ms.last_email_error = f"{type(exc).__name__}: {exc}"[:300]
            print(f"    email failed ({exc}) — will retry next check")
            # Owed again, with its observation kept (a dated record can still
            # go out if the tickets are gone by then), and the GitHub fallback
            # owed until GitHub has it.
            failed_ts = ms.target(change.target_key)
            failed_ts.observations = copy.deepcopy(carried)
            failed_ts.fail_carried()
            if _persist_now(state, carry, monitor.id, mirror=mirror, gone=report.gone) != "stored":
                print("::error::an alert that failed to send could not be re-queued in the store; "
                      "the end-of-run save retries it", flush=True)
            _settle_fallbacks(monitor, ms)
            continue
        sent_ts = ms.target(change.target_key)
        sent_ts.delivery, sent_ts.delivery_at = "sent", now_ist()
        sent_ts.settle_carried()                       # exactly the observations it carried
        _keep_notification(before, ms, change.target_key)
        report.emails_sent += 1
        ms.last_email_error = ""
        # Accepted by Gmail: say so in the store now, not at the end of the
        # tick, so a worker dying from here never leaves it looking unsent.
        if _persist_now(state, carry, monitor.id, mirror=mirror, gone=report.gone) != "stored":
            print("::warning::a delivered alert's confirmation could not be saved yet; "
                  "the end-of-run save retries it (it is not resent either way)", flush=True)
        _record_history_safely(
            monitor,
            change.kind.value,
            f"{change.venue_name} · {change.fmt} — {change.kind.value.replace('_', ' ').title()}",
            mirror=mirror, at=at,
            extra={"booking_url": change.booking_url},
        )
    if alerting_failures and state.get(monitor.id) is ms:
        # After any ticket alert: the failure/recovery email for the ALLU
        # Dolby watch (monitor.failure_alerts). Marked before SMTP; never raises.
        done = failure_alerts.handle(monitor, ms, persist=lambda: _persist_now(
            state, carry, monitor.id, mirror=mirror, park=False, gone=report.gone))
        if done:
            print(f"    [alert] {done}", flush=True)
    return True


#: How often the state of deleted monitors is looked for. The app removes a
#: monitor's state itself when it deletes one; this only catches what it could
#: not. It is the one job that reads every stored state record, so on
#: Firestore it runs once a day (``worker_runtime/orphan_sweep`` remembers it
#: between runners), not once a segment.
ORPHAN_SWEEP_EVERY = timedelta(days=1)
#: How soon a process looks again whether a sweep is due.
ORPHAN_SWEEP_RECHECK = timedelta(minutes=30)
ORPHAN_SWEEP_DOC = "orphan_sweep"
#: Monotonic time of this process's last look (None: not yet).
_orphan_swept_at: float | None = None


def _is_due(monitor: Monitor, current: MonitorState, at: datetime, *, exact: bool, minutes: int = 0) -> bool:
    """``minutes``: the interval it is checked at, when not its own."""
    if not exact:
        return current.is_due(minutes or monitor.interval_minutes, at)
    deadline = current.next_check_at(minutes or monitor.interval_minutes)
    return deadline is None or deadline <= at


def _unchanged_monitors(known: ActiveSnapshot | None, known_state: dict[str, MonitorState] | None,
                        at: datetime, *, exact: bool) -> list[Monitor] | None:
    """The previous read of the ACTIVE monitors, when this tick may use it
    again; None when it has to read them.

    A segment looks every thirty seconds so that a monitor created in the app
    is checked at once. Fetching every monitor each time cost one billed read
    per monitor per look. Asking whether they are still the same ones,
    unchanged, costs two in all (:meth:`_FirestoreStore.active_unchanged`),
    so it is worth asking from three monitors up.

    Used only for a tick that will check nothing: each running monitor's
    state is known and none is due, or BookMyShow's pause is in force. A tick
    that checks always reads the monitors themselves, so no check, alert or
    expiry rests on an old copy. A monitor created, resumed, stopped, deleted,
    extended or asked to check now is seen by this very look, whatever else
    changed with it. ``ACTIVE_REREAD_EVERY`` is only a backstop for a record
    edited outside the app.
    """
    if (known is None or known_state is None or len(known.monitors) < 3 or backend_name() != "firestore"
            or not timedelta(0) <= at - known.read_at < ACTIVE_REREAD_EVERY):
        return None
    if any(not m.is_running(at) for m in known.monitors):
        return None                              # one to mark EXPIRED, or expired by us
    if ratelimit.current_hold(at) is None and any(
            m.id not in known_state or _is_due(m, known_state[m.id], at, exact=exact) for m in known.monitors):
        return None
    from monitor.state import active_unchanged

    try:
        if not active_unchanged(list(known.monitors)):
            return None
    except FirestoreError as exc:
        if exc.status != 400:
            raise                                # the store is failing: a failed tick, as for any read
        # Firestore will not answer the question: read the monitors, as before.
        print(f"[checker] ACTIVE monitors read in full: the count was refused ({exc.reason or exc.status})",
              flush=True)
        return None
    return copy.deepcopy(list(known.monitors))


def _sweep_due(at: datetime) -> bool:
    """Is it time to look for orphaned state? Never raises: a store that
    cannot say is asked again later, and monitoring goes on."""
    global _orphan_swept_at
    now = _monotonic()
    if _orphan_swept_at is not None and now - _orphan_swept_at < ORPHAN_SWEEP_RECHECK.total_seconds():
        return False
    if backend_name() != "firestore":
        return True
    from monitor.state import load_worker_doc

    _orphan_swept_at = now
    try:
        last = (load_worker_doc(ORPHAN_SWEEP_DOC) or {}).get("swept_at")
    except Exception as exc:  # noqa: BLE001 - housekeeping never stops a check
        print(f"::warning::the last orphan sweep could not be read ({type(exc).__name__}); asked again later",
              flush=True)
        return False
    try:
        since = at - datetime.fromisoformat(last)
    except (TypeError, ValueError):
        return True                              # never swept, or an unreadable record
    return not timedelta(0) <= since < ORPHAN_SWEEP_EVERY


def _sweep_orphans(state: dict[str, MonitorState], live_ids: set[str],
                   carry: dict[str, MonitorState] | None, report: RunReport) -> None:
    """Remove state documents of monitors that no longer exist — the ones the
    app's post-delete sweep could not (a terminal failure, a closed tab).

    Candidates are the state records this tick read whose monitor is not
    among the ACTIVE ones (stopped and expired monitors keep their state and
    are candidates too); :func:`monitor.state.sweep_orphan_states` deletes a
    record only after proving, in the same transaction, that its monitor
    document is absent, so a monitor that exists never loses its state.
    Called when :func:`_sweep_due` says so. Never raises.
    """
    global _orphan_swept_at
    candidates = sorted(mid for mid, ms in state.items()
                        if mid not in live_ids and ms.loaded_as is not None)
    _orphan_swept_at = _monotonic()
    from monitor.state import save_worker_doc, sweep_orphan_states

    try:
        swept = sweep_orphan_states(candidates) if candidates else []
        if backend_name() == "firestore":
            save_worker_doc(ORPHAN_SWEEP_DOC, {"swept_at": report.started_at.isoformat()})
    except Exception as exc:  # noqa: BLE001 - retried by the next sweep
        # Retried by the next sweep (this process's next interval, or the
        # next segment): the records are inert meanwhile — nothing writes a
        # deleted monitor's state again.
        print(f"::warning::orphaned state could not be swept ({type(exc).__name__}); retried by "
              "the next sweep", flush=True)
        return
    for monitor_id in swept:
        state.pop(monitor_id, None)
        if carry is not None:
            carry.pop(monitor_id, None)
    report.orphans_swept = list(swept)
    if swept:
        print(f"[checker] removed {len(swept)} state record(s) of deleted monitors", flush=True)


__all__ = ["Listing", "RunReport", "check_monitor", "describe_failures", "evaluate_target",
           "fetch_listing", "outcome_for", "reads_per_venue", "run_once", "short_id"]
