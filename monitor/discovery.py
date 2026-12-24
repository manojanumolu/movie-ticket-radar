"""Sibling-event discovery for running monitors.

Why this exists
---------------
A theatre releases a film on BookMyShow as an *event*, and a premium format
("Dolby Cinema 2D", "Barco Laser", "4DX 3D") very often arrives as a brand-new
sibling event of the film rather than as showtimes inside an existing one. The
checker sweeps every sibling it knows about: the ones saved on the monitor when
it was created, plus the ones the catalogue has recorded since
(:func:`monitor.checker.with_current_variants`).

Neither of those sources learns about a sibling BookMyShow created *after* the
monitor was saved. The monitor is a snapshot of the catalogue row, and the
catalogue only re-lists the city when the sync workflow runs — a loose
four-times-a-day schedule, or **Settings → Refresh catalogue** by hand. Between
those, a running monitor could read the same, incomplete family of events for
hours and honestly report the theatre as "not listed yet" while BookMyShow was
already selling it under an event nobody had told the worker about.

So while something is being watched, the worker re-lists the city itself.

* **Targeted.** One QUICKBOOK request per city — the very request the catalogue
  sync starts with — not a full catalogue sync. No per-movie detail reads.
* **Only when it can matter.** It runs when a *due* monitor still has a target
  it hasn't found (``UNRESOLVED``). A target that is already bookable, sold out
  or waiting for booking to open has found its event; a new sibling changes
  nothing for it.
* **Shared and rate-limited.** Every monitor in the city shares the one
  listing, and a city is re-listed at most once per :data:`DISCOVERY_TTL`
  (a failed attempt retries after :data:`DISCOVERY_RETRY`). A catalogue sync
  counts as a listing too, so a manual refresh doesn't trigger a redundant one.
  The clock lives in ``data/discovery.json``. The worker publishes changes to
  its re-list flags promptly and defers routine listing telemetry to the end
  of the segment. Nothing is listed while nothing is being watched.
* **Never destructive.** Siblings are only ever *added* to a monitor. A listing
  strategy that answers with fewer siblings, a movie missing from the listing,
  or a blocked request leaves every monitor exactly as it was.
* **Bounded.** A stored monitor carries at most :data:`monitor.policy.MAX_VARIANTS`
  (12) sibling events — the limit the app, the worker's screen and the Firestore
  rules all enforce. Discovery keeps every sibling the monitor already has, adds
  new ones in the listing's order, and stops at the limit; a sibling past it is
  logged, not stored. It is still swept: every fetch reads the monitor's siblings
  *and* the catalogue's (:func:`monitor.checker.with_current_variants`), and the
  next catalogue sync records it there. Before the cap, a thirteenth sibling made
  the stored monitor one the worker's screen refuses outright — no checks at all
  — and one its owner could no longer stop under the Phase 5 rules.

* **Expedited for one exact watch.** :data:`EXPEDITED_WATCH` is the watch
  whose release must not wait a quarter hour (Avengers: Doomsday · ALLU
  Cinemas · Dolby Cinema, every five minutes); :func:`expedited_watches`
  binds it to one monitor document — its ID and owner — named only in the
  private, worker-only Firestore document :data:`EXPEDITED_CONFIG_DOC`.
  Without a valid configuration it is bound to the exact watch itself
  (``ExpeditedWatch.by_content``). While the bound
  monitor is *naturally* due (not merely forced by "Check now") and its
  target unresolved, a successful listing is trusted for
  :data:`EXPEDITED_TTL` (4 min 30 s) instead of :data:`DISCOVERY_TTL`; every
  other watch, and that one once resolved, keeps the quarter hour. A failed
  listing by the worker is retried after :data:`DISCOVERY_RETRY` whatever
  else has listed the city since.
* **Stored safely, then counted.** New siblings are stored through a
  ``persist`` hook — in production :func:`monitor.state.update_monitor_variants`,
  which writes ``movie.variants`` and nothing else, merged with the store's
  current list, conditioned on the version it read, and only onto a monitor
  that, as the store holds it at that moment, is still running and still
  the same watch (:func:`still_the_watch`). Only when every new sibling is
  stored is the listing recorded as fresh. What could not be stored is
  pending work for its own monitor, kept in the private worker-only document
  :data:`PENDING_DOC` and retried first on every later tick; the unsaved
  events are never swept or alerted on until stored.

New siblings are merged onto the monitor and persisted, so the very next fetch
— in the same tick — sweeps them, and the ordinary state-transition rules in
``monitor.changes`` decide whether that is worth an email. Nothing here writes
the catalogue: the sync notices the changed family on its own
(``catalogue.siblings_changed``) and re-reads the movie's theatre detail.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable

from config.store import load_discovery, save_discovery
import os
from config.timezone import now_ist, parse_iso, to_iso
from monitor import policy
from monitor.models import Availability, Monitor, MovieRef, is_monitor_id, normalise_format
from monitor.state import DUE_TOLERANCE_SECONDS, MonitorState, update_monitor_variants
from platforms import get_provider, is_enabled
from platforms.base import PlatformBlocked, PlatformError

#: How long one city listing is trusted before a watching worker re-lists it.
#: Shorter than the catalogue's six-hour detail TTL by design: this is the
#: path a release takes to a *running* monitor, and one request every quarter
#: hour — only while something is watched and unresolved — is cheap.
DISCOVERY_TTL = timedelta(minutes=15)

#: Back-off after a failed listing (BookMyShow's bot check is intermittent).
#: The same for every watch, expedited or not: a refusal is not retried
#: faster because the watch is urgent.
DISCOVERY_RETRY = timedelta(minutes=5)


@dataclass(frozen=True)
class ExpeditedWatch:
    """One exact production watch whose release must not wait for the
    quarter-hour re-listing.

    Why it exists: a premium format usually arrives on BookMyShow as a *new*
    sibling event. Under :data:`DISCOVERY_TTL` a five-minute monitor learns of
    it only at the next quarter-hour listing, so for up to fifteen minutes it
    reads only the events it already knew while the new one is on sale.

    It is bound to one monitor *document* — its ID and its owner — and to the
    watch that document holds: platform, city, film row, cinema, format and
    interval. A second monitor with the same film, cinema and format (another
    account's, or a copy) does not match, and neither does this one if any of
    those is changed. An entry whose ``monitor_id`` or ``owner_uid`` is empty
    is not configured and matches nothing: the expedited policy is never
    applied on a guess.
    """

    monitor_id: str
    owner_uid: str
    platform: str
    region_slug: str
    event_code: str
    venue_code: str
    fmt: str               # as normalise_format renders it
    interval_minutes: int
    #: Bound to the watch itself rather than to one document: any monitor
    #: holding exactly this platform, city, film row, cinema, format and
    #: interval. What :func:`expedited_watches` falls back to when no valid
    #: private configuration names a document (see there).
    by_content: bool = False
    #: Other intervals the same watch may hold. The admin-only two-minute
    #: interval is the same release-day watch checked more often: it keeps
    #: the expedited discovery (still on its own five-minute clock,
    #: EXPEDITED_TTL) and the failure/recovery emails.
    also_intervals: tuple[int, ...] = ()

    @property
    def configured(self) -> bool:
        return self.by_content or (bool(self.monitor_id.strip()) and bool(self.owner_uid.strip()))

    def matches(self, monitor: Monitor) -> tuple[bool, list]:
        """``(is this the monitor, its matching targets)``."""
        movie = monitor.movie
        if (not self.configured
                or (not self.by_content
                    and (monitor.id != self.monitor_id or monitor.owner_uid != self.owner_uid))
                or movie.platform != self.platform
                or (movie.region_slug or "").strip().lower() != self.region_slug
                or (movie.event_code or "").strip().upper() != self.event_code
                or monitor.interval_minutes not in (self.interval_minutes, *self.also_intervals)):
            return False, []
        targets = [t for t in monitor.targets
                   if (t.venue_code or "").strip().upper() == self.venue_code
                   and normalise_format(t.fmt) == self.fmt]
        return bool(targets), targets


#: The production watch this exists for (Doomsday release, Dec 2026):
#: Avengers: Doomsday (English row, ET00439706) in Hyderabad at ALLU Cinemas
#: (ALUC), Dolby Cinema, every five minutes. Only the *watch* is public; the
#: document it is bound to — its monitor ID and owner UID — is private and
#: lives in the worker-only Firestore document :data:`EXPEDITED_CONFIG_DOC`
#: (see :func:`expedited_watches`). Nothing here names a monitor or a person.
EXPEDITED_WATCH = ExpeditedWatch(monitor_id="", owner_uid="",
                                 platform="bookmyshow", region_slug="hyderabad", event_code="ET00439706",
                                 venue_code="ALUC", fmt=normalise_format("Dolby Cinema"), interval_minutes=5,
                                 also_intervals=(2,))

#: ``worker_runtime/expedited_discovery``: ``{"monitor_id": "<12 hex>",
#: "owner_uid": "<Firebase UID>"}`` and nothing else. Denied to every client
#: by the rules' final ``match /{document=**}``; read only with the worker's
#: service account. Missing, unreadable or malformed → no watch is expedited.
EXPEDITED_CONFIG_DOC = "expedited_discovery"
#: A Firebase UID as this application sees them: letters, digits, ``_`` and
#: ``-``, 1–128 characters. Matched against the *whole* string
#: (``fullmatch``): an anchored ``match`` would accept a trailing newline.
_OWNER_UID = re.compile(r"[A-Za-z0-9_-]{1,128}")


def expedited_watches(loader: Callable[[str], Any] | None = None) -> tuple[ExpeditedWatch, ...]:
    """The expedited watch: bound to the document the private configuration
    names, or — when there is no valid configuration — to the watch itself.

    A valid ``{monitor_id, owner_uid}`` document narrows the watch to that
    one monitor document, as before. Without one — missing (production
    never had it: the 5-minute re-listing was never on), unreadable or
    malformed — the watch is bound by content (``by_content``): a monitor
    holding exactly Avengers: Doomsday's English row in Hyderabad, ALLU
    Cinemas, Dolby Cinema, every five minutes. That is not a guess: the
    whole watch must match, and it changes only how often the city listing
    — one request per city per tick, shared by every monitor in it — is
    re-read while that target is unresolved. The values are never logged.
    """
    try:
        raw = (loader or _load_worker_doc)(EXPEDITED_CONFIG_DOC)
    except Exception as exc:  # noqa: BLE001 - an unreadable config never stops a tick
        print(f"[discover] expedited discovery: its configuration could not be read "
              f"({type(exc).__name__}); using the watch itself", flush=True)
        return (replace(EXPEDITED_WATCH, by_content=True),)
    if raw is None:
        return (replace(EXPEDITED_WATCH, by_content=True),)
    if (not isinstance(raw, dict) or set(raw) != {"monitor_id", "owner_uid"}
            or not is_monitor_id(raw["monitor_id"])
            or not isinstance(raw["owner_uid"], str) or not _OWNER_UID.fullmatch(raw["owner_uid"])):
        print("[discover] expedited discovery: its configuration is malformed; using the watch itself",
              flush=True)
        return (replace(EXPEDITED_WATCH, by_content=True),)
    return (replace(EXPEDITED_WATCH, monitor_id=raw["monitor_id"], owner_uid=raw["owner_uid"]),)


def is_expedited_watch(monitor: Monitor) -> bool:
    """Does the monitor hold the expedited watch (by content, whatever
    document it is)? The ALLU Dolby watch, for ``monitor.failure_alerts``."""
    return replace(EXPEDITED_WATCH, by_content=True).matches(monitor)[0]


def _load_worker_doc(name: str) -> Any:
    from monitor.state import load_worker_doc

    return load_worker_doc(name)


def _signature_matches(monitor: Monitor) -> bool:
    """Does the monitor hold the expedited watch at all (ignoring which
    document it is)? Used only to avoid reading the private configuration
    on ticks where nothing could match it."""
    probe = replace(EXPEDITED_WATCH, monitor_id=monitor.id, owner_uid=monitor.owner_uid or "-")
    return probe.matches(monitor)[0]

#: How long a *successful* listing is trusted while an expedited watch is due
#: and unresolved: its interval less the early-check tolerance
#: (``MonitorState.is_due`` accepts a check up to ``DUE_TOLERANCE_SECONDS``
#: early), so a five-minute check that lands 30 s early still re-lists — 4 min
#: 30 s. Failed listings keep :data:`DISCOVERY_RETRY`.
EXPEDITED_TTL = timedelta(minutes=5) - timedelta(seconds=DUE_TOLERANCE_SECONDS)

#: A target in one of these states has not found its theatre+format yet — the
#: only situation a newly created sibling event can change.
UNRESOLVED = frozenset(
    {
        Availability.UNKNOWN,
        Availability.NOT_FOUND,
        Availability.THEATRE_NOT_AVAILABLE,
        Availability.SHOW_NOT_AVAILABLE,
    }
)

#: The key pending work was kept under in the clock document before it moved
#: to the private store (:data:`PENDING_DOC`); stripped from any clock read.
#: Where the clock document used to keep sibling events a listing named but that
#: could not be stored on a monitor: ``{monitor_id: {"region", "codes",
#: "identity", "at"}}``. Kept beside the per-city listing times, so it is
#: written in the same document, at the same moment, as the listing time it
#: qualifies — and lost only together with it (see :func:`discover_siblings`).
PENDING_KEY = "pending_siblings"

#: What a monitor is, for the purpose of applying something discovered about
#: it: the document, its owner, the film row (platform, city, event, source —
#: everything but the sibling list, which is what discovery changes), the
#: dates, the interval and the exact targets and category watch.
_IDENTITY_FIELDS = ("id", "owner_uid", "targets", "date_codes", "interval_minutes",
                    "categories", "show_time")


#: Where :func:`pin_stored_identity` keeps the identity of the document as it
#: was read, on the tick's own monitor object (not a dataclass field: never
#: serialised, never compared).
_PINNED = "_stored_watch_identity"


def pin_stored_identity(monitors: Iterable[Monitor]) -> None:
    """Remember each monitor's identity *as stored*, before the worker's
    policy normalizes it in memory (``policy.screen`` turns a demoted
    owner's 5-minute category watch into an ordinary 10-minute one). Every
    comparison with the store — the re-read before accepting a result, the
    alert's reservation, the last look, discovery's writes and pending work —
    then compares stored document with stored document, so a normalized
    watch is not mistaken for a changed one, and its normalized interval
    is still what schedules and evaluates it."""
    for monitor in monitors:
        monitor.__dict__.pop(_PINNED, None)
        monitor.__dict__[_PINNED] = watch_identity(monitor)


def watch_identity(monitor: Monitor) -> str:
    """A stable fingerprint of :data:`_IDENTITY_FIELDS` for one monitor — of
    the document as stored, for a monitor :func:`pin_stored_identity` pinned."""
    pinned = monitor.__dict__.get(_PINNED)
    if pinned:
        return pinned
    import hashlib
    import json

    raw = monitor.to_dict()
    picked = {k: raw.get(k) for k in _IDENTITY_FIELDS}
    movie = dict(raw.get("movie") or {})
    movie.pop("variants", None)
    picked["movie"] = movie
    picked["date_codes"] = sorted(picked.get("date_codes") or [])
    blob = json.dumps(picked, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:20]


def still_the_watch(identity: str, at: datetime,
                    decide: Callable[[datetime], datetime] | None = None) -> Callable[[Monitor], str]:
    """The check :func:`monitor.state.update_monitor_variants` applies to the
    monitor as the store holds it at the moment of writing: still running at
    the decision time (``decide(at)``, judged when the check runs — not the
    tick's start), and still exactly the watch ``identity`` was taken from —
    not a different film, city, cinema, format, interval or owner under the
    same ID."""
    def check(fresh: Monitor) -> str:
        if not fresh.is_running(decide(at) if decide is not None else at):
            return "it has expired"
        if watch_identity(fresh) != identity:
            return "it is no longer the same watch"
        return ""
    return check


@dataclass
class DiscoveryReport:
    """What one tick's discovery did — printed to the Actions log, asserted in tests."""

    listed: list[str] = field(default_factory=list)     # cities re-listed this tick
    skipped: list[str] = field(default_factory=list)    # "hyderabad (listed 6 min ago)"
    failed: list[str] = field(default_factory=list)     # "hyderabad: refused (HTTP 403)"
    #: cities whose freshness this tick was judged by :data:`EXPEDITED_TTL`
    expedited: list[str] = field(default_factory=list)
    #: monitor id -> why its newly discovered events could not be stored. The
    #: events are not swept (nothing un-stored is ever alerted on); they are
    #: kept as pending work for that monitor (:data:`PENDING_KEY`) and the
    #: city's listing is not recorded as fresh, so the next tick retries.
    save_failed: dict[str, str] = field(default_factory=dict)
    #: monitor id -> "missing" (deleted), "not_running" (stopped) or
    #: "ineligible" (expired since, or no longer the same watch), found when
    #: storing its new events. Not checked, emailed or recorded this tick.
    withdrawn: dict[str, str] = field(default_factory=dict)
    #: monitor id -> pending sibling events stored by a retry this tick.
    retried: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    #: monitor id -> why its pending work was dropped (the watch is gone or changed).
    discarded: dict[str, str] = field(default_factory=dict)
    #: monitor id -> the sibling events it did not know about until now.
    updated: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    #: monitor id -> new sibling events not stored because the monitor is at
    #: the sibling limit (still swept through the catalogue once it has them).
    capped: dict[str, list[tuple[str, str]]] = field(default_factory=dict)

    @property
    def ran(self) -> bool:
        return bool(self.listed or self.failed)

    def summary(self) -> str:
        new = sum(len(v) for v in self.updated.values())
        text = f"listed={len(self.listed)} failed={len(self.failed)} new_siblings={new}"
        over = sum(len(v) for v in self.capped.values())
        if over:
            text += f" over_limit={over}"
        if self.expedited:
            text += " expedited=1"
        if self.save_failed:
            text += f" save_failed={len(self.save_failed)}"
        if self.withdrawn:
            text += f" withdrawn={len(self.withdrawn)}"
        if self.retried:
            text += f" retried={len(self.retried)}"
        if self.discarded:
            text += f" discarded={len(self.discarded)}"
        return text


# ──────────────────────────────────────────────────────────────────────────
# Deciding whether to look
# ──────────────────────────────────────────────────────────────────────────
def needs_discovery(monitor: Monitor, ms: MonitorState | None) -> str:
    """Why this monitor could benefit from a fresh listing — '' when it can't."""
    for target in monitor.targets:
        ts = ms.targets.get(target.key) if ms is not None else None
        availability = ts.availability if ts is not None else Availability.UNKNOWN
        if availability in UNRESOLVED:
            return f"{target.label} is {availability.value}"
    return ""


def expedited_reason(monitor: Monitor, ms: MonitorState | None,
                     watches: tuple[ExpeditedWatch, ...] | None = None) -> str:
    """Why this monitor's due check calls for :data:`EXPEDITED_TTL` — '' when
    it does not: it is not the configured expedited watch (``watches``,
    default :func:`expedited_watches`), or every one of its matching targets
    has resolved (found its event: bookable, sold out or waiting to open).
    Its other targets, if any, never qualify it."""
    for watch in (expedited_watches() if watches is None else watches):
        matched, targets = watch.matches(monitor)
        if not matched:
            continue
        for target in targets:
            ts = ms.targets.get(target.key) if ms is not None else None
            availability = ts.availability if ts is not None else Availability.UNKNOWN
            if availability in UNRESOLVED:
                return f"{target.label} is {availability.value} (expedited watch)"
    return ""


def _region_key(monitor: Monitor) -> str:
    return f"{monitor.movie.platform}:{monitor.movie.region_slug}"


def last_listed_at(region_key: str, clock: dict[str, Any], *,
                   own_only: bool = False) -> tuple[datetime | None, bool]:
    """``(when, ok)`` for the most recent listing of a city, from either the
    worker's own clock or the catalogue sync — whichever is later.
    ``own_only``: the worker's own listing alone (the expedited watch: a
    catalogue listing stores no sibling events on monitors, so it must not
    stand in for the five-minute re-listing)."""
    raw = clock.get(region_key)
    raw = raw if isinstance(raw, dict) else {}
    when, ok = parse_iso(raw.get("at")), bool(raw.get("ok", False))
    if own_only:
        return when, ok

    from monitor import catalogue  # local: catalogue imports platforms too

    _platform, _, slug = region_key.partition(":")
    sync = catalogue.sync_state(slug, platform=_platform)
    if sync["at"] is not None and not sync["status"].is_failure:
        if when is None or sync["at"] > when:
            when, ok = sync["at"], True
    return when, ok


#: Cities whose last listing's discoveries could not all be stored, kept in
#: this process as well as in the clock (``"relist": True``): if the clock
#: itself cannot be written, the process still re-lists. Cleared by a fully
#: stored listing.
_RELIST: set[str] = set()


def _relist_marked(region_key: str, clock: dict[str, Any]) -> bool:
    own = clock.get(region_key)
    return bool(isinstance(own, dict) and own.get("relist")) or region_key in _RELIST


def is_fresh(region_key: str, clock: dict[str, Any], at: datetime, *,
             ttl: timedelta | None = None, own_only: bool = False) -> tuple[bool, str]:
    """Is the city's last listing still trusted at ``at``?

    ``ttl`` is how long a *successful* listing is trusted (default
    :data:`DISCOVERY_TTL`); a failed one is always retried after
    :data:`DISCOVERY_RETRY`, whatever ``ttl`` says.
    """
    # The worker's own failed attempt is a back-off of its own: a catalogue
    # sync that succeeded since (another process, another IP) says nothing
    # about whether *this* worker's listing request will be refused again,
    # so it never shortens the retry wait.
    own = clock.get(region_key)
    own = own if isinstance(own, dict) else {}
    failed_at = parse_iso(own.get("at")) if own and not own.get("ok", False) else None
    if failed_at is not None and at - failed_at < DISCOVERY_RETRY:
        minutes = int((at - failed_at).total_seconds() // 60)
        left = max(int((DISCOVERY_RETRY - (at - failed_at)).total_seconds() // 60), 1)
        return True, f"last attempt failed {minutes} min ago — retry in {left} min"
    # A listing whose discoveries could not all be stored is not a listing
    # anyone may lean on — not the worker, and not a catalogue sync that
    # happened since (it does not store siblings on monitors): re-list.
    if own.get("relist") or region_key in _RELIST:
        return False, "events from the last listing are still to be stored"
    when, ok = last_listed_at(region_key, clock, own_only=own_only)
    if when is None:
        return False, "never listed by the worker"
    age = at - when
    limit = (ttl if ttl is not None else DISCOVERY_TTL) if ok else DISCOVERY_RETRY
    minutes = int(age.total_seconds() // 60)
    if age < limit:
        left = max(int((limit - age).total_seconds() // 60), 1)
        return True, (f"listed {minutes} min ago — next re-list in {left} min" if ok
                      else f"last attempt failed {minutes} min ago — retry in {left} min")
    return False, (f"last listing {minutes} min ago" if ok
                   else f"last attempt failed {minutes} min ago")


# ──────────────────────────────────────────────────────────────────────────
# Reading the family off a fresh listing
# ──────────────────────────────────────────────────────────────────────────
def family_for(movie: MovieRef, listed: Iterable[MovieRef]) -> tuple[tuple[str, str], ...] | None:
    """The sibling events the listing names for this movie, or None if the
    listing does not mention it at all.

    Matches the movie's own row first. Failing that, the event may have become
    a sibling of a *different* primary — BookMyShow re-picks which child is
    the plain screening — in which case the family is that primary plus its
    other siblings, minus ourselves.
    """
    rows = list(listed)
    row = next((m for m in rows if m.id == movie.id), None)
    if row is not None:
        return row.variants
    for m in rows:
        if m.platform == movie.platform and movie.event_code in m.variant_codes:
            return ((m.event_code, ""), *((c, l) for c, l in m.variants if c != movie.event_code))
    return None


def _pairs(items: Iterable[Any]) -> Iterable[tuple[str, str]]:
    """``(code, label)`` from each well-formed item; anything else is skipped.

    A listing parser bug or a hand-edited document can hand this a ``None``, a
    bare string, a one-item list or a non-string code. None of those is a
    sibling, and none of them may stop the merge."""
    for item in items or ():
        if isinstance(item, (str, bytes)) or not isinstance(item, (list, tuple)) or not item:
            continue
        code = item[0]
        label = item[1] if len(item) > 1 else ""
        if not isinstance(code, str):
            continue
        yield code.strip(), label if isinstance(label, str) else ""


def merge_variants(known: tuple[tuple[str, str], ...], extra: Iterable[tuple[str, str]],
                   *, own_code: str, limit: int = policy.MAX_VARIANTS,
                   valid: Callable[[str], Any] | None = None) -> tuple[tuple[str, str], ...]:
    """Union by event code, keeping known labels, at most ``limit`` siblings.

    Deterministic: every ``known`` sibling first, in its stored order, then each
    new one in ``extra``'s order, until ``limit``. A known sibling is never
    displaced by a new one; only a list that is already over the limit (which
    nothing in this application writes) is cut back, keeping its first
    ``limit``. The movie's own event, duplicates, empty codes and — when
    ``valid`` is given — codes it rejects are never stored.
    """
    merged: dict[str, str] = {}
    for code, label in (*_pairs(known), *_pairs(extra)):
        if not code or code == own_code or (valid is not None and not valid(code)):
            continue
        if code in merged:
            if not merged[code] and label:
                merged[code] = label
            continue
        if len(merged) >= limit:
            continue
        merged[code] = label
    return tuple(merged.items())


def _code_check(platform: str) -> Callable[[str], Any] | None:
    """The event-code shape the worker's screen accepts for this platform
    (``policy.shape_problem``): a code it would refuse is never stored."""
    return policy.EVENT_CODE.match if platform == "bookmyshow" else None


# ──────────────────────────────────────────────────────────────────────────
# The step the checker runs before checking
# ──────────────────────────────────────────────────────────────────────────
#: A single-pass worker run starts from a fresh checkout, so the city-listing
#: clock in data/discovery.json would be forgotten and the city re-listed on
#: every run. With RADAR_DISCOVERY_CLOCK=firestore the clock is kept in the
#: worker-only document below instead (no repository commits). Any failure
#: falls back to the file, which at worst re-lists once.
CLOCK_DOC = ("worker_runtime", "legacy_discovery")


def _clock_client():
    if os.environ.get("RADAR_DISCOVERY_CLOCK", "") != "firestore":
        return None
    from monitor import state

    store = state._backend()
    client = getattr(store, "client", None)
    if client is None or getattr(store, "uid", "signed-in") is not None:
        return None          # only the worker's own (unscoped) Firestore store
    return client


def _load_clock() -> dict:
    try:
        client = _clock_client()
        if client is not None:
            clock = (client.get(*CLOCK_DOC) or {}).get("clock")
            return clock if isinstance(clock, dict) else {}
    except Exception as exc:  # noqa: BLE001 - never stop a check over the clock
        print(f"[discover] clock unavailable ({type(exc).__name__}); using the file")
    return load_discovery()


def _save_clock(clock: dict, *, mirror: bool) -> None:
    try:
        client = _clock_client()
        if client is not None:
            client.set(*CLOCK_DOC, {"clock": clock})
            return
    except Exception as exc:  # noqa: BLE001
        print(f"[discover] clock not saved ({type(exc).__name__}); using the file")
    save_discovery(clock, mirror=mirror)


def discover_siblings(monitors: list[Monitor], due: list[Monitor], state: dict[str, MonitorState],
                      *, at: datetime | None = None, mirror: bool = False,
                      provider_for: Callable[[str], Any] | None = None,
                      naturally_due: Iterable[str] | None = None,
                      persist: "Persist | None" = None,
                      load_pending: Callable[[], dict[str, Any]] | None = None,
                      save_pending: Callable[[dict[str, Any]], None] | None = None,
                      decide: Callable[[datetime], datetime] | None = None) -> DiscoveryReport:
    """Re-list each city a due, unresolved monitor is watching, and store any
    sibling events the listing names that the monitors don't know yet.

    ``monitors`` is every monitor the tick may check; ``due`` the ones this
    tick will check; ``naturally_due`` the IDs among them whose own interval
    has elapsed (default: all of ``due``). Only a naturally due watch earns
    :data:`EXPEDITED_TTL` — a forced "Check now" a few seconds early still
    checks, and still discovers on the ordinary policy, but never shortens it.

    New siblings are stored on *every* running monitor of that movie — the
    listing is shared — with :func:`monitor.state.update_monitor_variants`,
    which writes ``movie.variants`` only and re-validates the monitor as the
    store holds it at that moment (:func:`still_the_watch`). A monitor found
    deleted, stopped, expired or changed is reported in ``withdrawn`` and must
    not be checked this tick.

    Pending work. When a sibling cannot be stored on a monitor, the events are
    kept for *that monitor*, with the watch's identity, in the private
    worker-only document :data:`PENDING_DOC` (``load_pending`` /
    ``save_pending`` replace it for a caller with its own private storage),
    and the city's listing is not recorded as fresh. Every later tick with
    anything due retries pending work first — before, and regardless of, the
    freshness and unresolved-target gates, so neither a newer catalogue sync
    nor another monitor resolving can postpone it — and only while the
    monitor is still running and still the same watch; otherwise the work is
    discarded. It lives in Firestore, not the worker's checkout, so a new
    worker invocation reads exactly what the last one wrote. If it cannot be
    read, freshness is not trusted for that tick (every due city is listed
    again) and the unread records are never overwritten. If it cannot be
    written, the unadvanced listing time makes the next due tick list the
    city again and find the events anew.

    ``persist`` stores one monitor's merged siblings and reports what the
    store did (default: :func:`monitor.state.update_monitor_variants`); the
    fenced worker candidate passes its own transactional write, so the clock
    and pending work follow what was *actually* stored.

    ``decide(at)`` is the decision time: each write judges expiry at the
    moment it is made (the checker passes its tick clock), not at ``at``.

    A city marked ``relist`` (its last listing's events could be stored
    neither on their monitors nor as pending work) is listed again on the next
    tick with anything due there — whether or not a due watch is unresolved —
    subject to the failure back-off; the mark is cleared once the listing's
    events are stored or durably pending.
    Never raises.
    """
    at = at or now_ist()
    provider_for = provider_for or get_provider
    report = DiscoveryReport()
    if not due:
        return report
    natural = {m.id for m in due} if naturally_due is None else set(naturally_due)

    clock = _load_clock()
    clock.pop(PENDING_KEY, None)          # never kept in the (public) clock
    persist = persist or _persist_to_store(mirror)
    load_pending = load_pending or _load_pending
    save_pending = save_pending or _save_pending
    try:
        pending = load_pending()
        pending_known = True
    except PermissionError:
        # Not the worker (a signed-in page): there is no private store here,
        # so there is no pending work to know about, and none is written.
        pending, pending_known = {}, True
        save_pending = _no_save
    except Exception as exc:  # noqa: BLE001 - reported; discovery must not trust a stale freshness
        pending, pending_known = {}, False
        print(f"::warning::pending discovery work could not be read ({type(exc).__name__}); every "
              "due city is re-listed this tick instead of trusting its listing time", flush=True)
    pending_dirty = False
    running = {m.id: m for m in monitors if m.is_running(at)}
    #: monitors whose pending retry failed again this tick: not written twice
    blocked: set[str] = set()

    # 1 · Pending work first. A record is applied only to the watch it was
    # recorded for, and only while that watch still runs.
    for monitor_id, record in list(pending.items()):
        monitor = running.get(monitor_id)
        why = ""
        if monitor is None:
            why = "it is no longer running"
        elif not isinstance(record, dict) or record.get("identity") != watch_identity(monitor):
            why = "it is no longer the same watch"
        if why:
            pending.pop(monitor_id)
            pending_dirty = True
            report.discarded[monitor_id] = why
            print(f"[discover] pending sibling event(s) for {monitor_id[:8]} dropped: {why}")
            continue
        codes = _decode_codes(record.get("codes"))
        outcome = _store_siblings(monitor, codes, codes, report, persist=persist, at=at, retry=True,
                                  decide=decide)
        if outcome == "failed":
            blocked.add(monitor_id)
        else:
            pending.pop(monitor_id)
            pending_dirty = True

    # 2 · Which cities need a fresh listing, and the first reason why. A city
    # is judged by EXPEDITED_TTL only while an expedited watch in it is
    # naturally due *and* unresolved this tick; any other reason keeps
    # DISCOVERY_TTL.
    reasons: dict[str, str] = {}
    expedite: dict[str, str] = {}
    # The private configuration is read only on a tick where a naturally due,
    # unresolved monitor holds the expedited watch at all.
    candidates = [m for m in due if m.id in natural and m.id not in report.withdrawn
                  and _signature_matches(m) and needs_discovery(m, state.get(m.id))]
    watches = expedited_watches() if candidates else ()
    for monitor in due:
        if monitor.id in report.withdrawn or not is_enabled(monitor.movie.platform):
            continue                       # a disabled platform is never read, not even listed
        ms = state.get(monitor.id)
        why = needs_discovery(monitor, ms)
        if why:
            reasons.setdefault(_region_key(monitor), f"{monitor.movie.title}: {why}")
        fast = expedited_reason(monitor, ms, watches) if monitor.id in natural else ""
        if fast:
            expedite.setdefault(_region_key(monitor), f"{monitor.movie.title}: {fast}")
        # A durable recovery mark enqueues its city on its own: the events
        # its last listing named were never stored, and a watch that resolved
        # from the events it already knows is no reason to forget them.
        if _relist_marked(_region_key(monitor), clock):
            reasons.setdefault(_region_key(monitor),
                               f"{monitor.movie.title}: events from an earlier listing are still to be stored")

    dirty = False
    #: cities whose listing's events were not all stored this tick
    unstored: set[str] = set()
    for region_key, why in reasons.items():
        platform, _, slug = region_key.partition(":")
        ttl = DISCOVERY_TTL
        if region_key in expedite:
            ttl, why = EXPEDITED_TTL, expedite[region_key]
            report.expedited.append(slug)
        fresh, age = is_fresh(region_key, clock, at, ttl=ttl, own_only=region_key in expedite)
        if fresh and not pending_known and not age.startswith("last attempt failed"):
            fresh, age = False, f"{age}; re-listing anyway: pending work is unreadable"
        if fresh:
            report.skipped.append(f"{slug} ({age})")
            print(f"[discover] {slug}: {age}; not re-listing ({why})")
            continue

        if platform == "bookmyshow":
            # BookMyShow is held (a 429's pause, recovery, or a state the gate
            # cannot verify): the city listing waits too. Not re-listed, not
            # recorded as tried — the next tick after it lists the city.
            from monitor import ratelimit

            held = ratelimit.current_hold(at)
            if held is not None:
                report.skipped.append(f"{slug} (BookMyShow held until {to_iso(held[0])})")
                print(f"[discover] {slug}: BookMyShow held until {to_iso(held[0])} ({held[1]}); "
                      "not re-listing")
                continue
        watched = [m for m in running.values()
                   if _region_key(m) == region_key and m.id not in report.withdrawn]
        titles = sorted({m.movie.title for m in watched})
        print(f"[discover] {slug}: re-listing the city for {len(watched)} monitor(s) on "
              f"{len(titles)} movie(s) — {why}; {age}")
        from monitor import allowance
        from platforms.base import PlatformRateLimited

        try:
            with allowance.uncounted():
                listed = provider_for(platform).list_movies(slug)
        except PlatformRateLimited as exc:
            if exc.refused:
                # Held by the gate before anything was sent: not an attempt.
                report.skipped.append(f"{slug} (BookMyShow held: {exc.reason or exc})")
                print(f"[discover] {slug}: BookMyShow held ({exc.reason or exc}); not re-listing")
                continue
            report.failed.append(f"{slug}: {exc}")
            print(f"[discover] {slug}: listing rate-limited ({exc}) — keeping known siblings, "
                  f"retry in {int(DISCOVERY_RETRY.total_seconds() // 60)} min")
            clock[region_key] = _carry_relist(clock, region_key,
                                              {"at": to_iso(at), "ok": False, "message": str(exc)[:300]})
            dirty = True
            continue
        except PlatformBlocked as exc:
            report.failed.append(f"{slug}: {exc}")
            print(f"[discover] {slug}: listing refused ({exc}) — keeping known siblings, "
                  f"retry in {int(DISCOVERY_RETRY.total_seconds() // 60)} min")
            clock[region_key] = _carry_relist(clock, region_key,
                                              {"at": to_iso(at), "ok": False, "message": str(exc)[:300]})
            dirty = True
            continue
        except PlatformError as exc:
            report.failed.append(f"{slug}: {exc}")
            print(f"[discover] {slug}: listing failed ({exc}) — keeping known siblings, "
                  f"retry in {int(DISCOVERY_RETRY.total_seconds() // 60)} min")
            clock[region_key] = _carry_relist(clock, region_key,
                                              {"at": to_iso(at), "ok": False, "message": str(exc)[:300]})
            dirty = True
            continue
        except Exception as exc:  # noqa: BLE001 - a parser bug must not stop the checks
            report.failed.append(f"{slug}: unexpected {type(exc).__name__}: {exc}")
            print(f"[discover] {slug}: unexpected {type(exc).__name__}: {exc} — keeping known siblings")
            clock[region_key] = _carry_relist(clock, region_key, {
                "at": to_iso(at), "ok": False, "message": f"{type(exc).__name__}: {exc}"[:300]})
            dirty = True
            continue

        report.listed.append(slug)
        print(f"[discover] {slug}: {len(listed)} movie(s) listed")

        stored_all = True
        for monitor in watched:
            if monitor.id in blocked:
                # Its pending retry failed again this tick: not written twice,
                # but anything *else* this listing names is added to its work.
                stored_all = False
                extra = _new_codes(monitor, listed)
                if extra:
                    pending = _merge_pending(pending, {monitor.id: _pending_record(monitor, region_key, extra, at)})
                    pending_dirty = True
                continue
            outcome, new = _merge_into(monitor, listed, report, persist=persist, at=at, decide=decide)
            if outcome == "failed":
                stored_all = False
                pending = _merge_pending(pending, {monitor.id: _pending_record(monitor, region_key, new, at)})
                pending_dirty = True

        # The listing counts as done only once everything it taught us is
        # stored. What could not be is pending work for its own monitor
        # (retried first, every tick); the listing time is left as it was —
        # already stale, or this listing would not have been made — so a
        # lost pending record still leads to a fresh listing.
        if stored_all:
            clock[region_key] = {"at": to_iso(at), "ok": True, "message": "", "movies": len(listed)}
            _RELIST.discard(region_key)
            dirty = True
        else:
            unstored.add(region_key)
            print(f"::warning::{slug}: a newly listed sibling event could not be stored; it is kept "
                  "as pending work for that monitor and retried on the next tick", flush=True)

    durable = (_keep_pending(pending, pending_known, load_pending, save_pending) if pending_dirty
               else pending_known)
    if not durable:
        # The events could be stored neither on their monitors nor as pending
        # work. Mark the cities (in the clock and in this process) so that
        # nothing — a catalogue sync included — makes them look fresh until a
        # listing's events are all stored: the next due check lists the city
        # again and finds the same events.
        for region_key in unstored:
            clock[region_key] = {**(clock.get(region_key) or {}), "relist": True}
            _RELIST.add(region_key)
            dirty = True
    else:
        # What this listing could not store on its monitors is durably
        # pending work now (retried first, every tick): an earlier mark has
        # done its job.
        for region_key in unstored:
            if _relist_marked(region_key, clock):
                record = dict(clock.get(region_key) or {})
                if record.pop("relist", None) is not None:
                    clock[region_key] = record
                    dirty = True
                _RELIST.discard(region_key)
    if dirty:
        _save_clock(clock, mirror=mirror)
    return report


#: ``persist(monitor, merge, check) -> VariantUpdate`` — store the result of
#: ``merge`` (applied to the stored sibling list) on ``monitor`` if ``check``
#: accepts the monitor as stored. Raises when it could not be stored.
Persist = Callable[[Monitor, Callable, Callable[[Monitor], str]], Any]

#: ``worker_runtime/discovery_pending``: ``{"records": {monitor_id: {"region",
#: "codes": [{"code", "label"}], "identity", "at"}}}``. Private (worker-only),
#: one document, no file fallback: what the worker cannot read here it does
#: not guess at (see ``pending_known`` above).
PENDING_DOC = "discovery_pending"


def _persist_to_store(mirror: bool) -> Persist:
    def persist(monitor: Monitor, merge, check):
        return update_monitor_variants(monitor.id, merge, mirror=mirror, check=check)
    return persist


def _load_pending() -> dict[str, Any]:
    raw = _load_worker_doc(PENDING_DOC)
    records = raw.get("records") if isinstance(raw, dict) else None
    return dict(records) if isinstance(records, dict) else {}


def _save_pending(pending: dict[str, Any]) -> None:
    from monitor.state import save_worker_doc

    save_worker_doc(PENDING_DOC, {"records": pending})


def _no_save(_pending: dict[str, Any]) -> None:
    raise PermissionError("pending work is the worker's")


def _keep_pending(pending: dict[str, Any], known: bool, load, save) -> bool:
    """Write the pending records back. If they could not be read this tick,
    read them again and only *add* this tick's new records — never write a
    list that might have dropped someone else's work. Failing that, keep
    nothing: the city's listing time was not advanced, so the next due tick
    lists the city again and finds the same events."""
    try:
        if not known:
            pending = _merge_pending(load(), pending)
        save(pending)
        return True
    except Exception as exc:  # noqa: BLE001 - the re-list mark is the fallback
        print(f"::warning::pending discovery work could not be saved ({type(exc).__name__}); the "
              "city is listed again on its next due check", flush=True)
        return False


def _pending_record(monitor: Monitor, region_key: str, codes: list[tuple[str, str]],
                    at: datetime) -> dict[str, Any]:
    return {"region": region_key, "codes": _encode_codes(codes),
            "identity": watch_identity(monitor), "at": to_iso(at)}


def _merge_pending(base: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    """``base`` with ``new`` added — never replaced by it.

    For a monitor in both, recorded for the same watch, the codes are the
    union (``base``'s first, in order; nothing dropped). A record for a
    *different* watch under the same ID is obsolete either way (a retry
    applies work only to the watch it was recorded for), so the newer one is
    kept. Records for other monitors are untouched."""
    out = dict(base)
    for monitor_id, record in new.items():
        old = out.get(monitor_id)
        if (isinstance(old, dict) and isinstance(record, dict)
                and old.get("identity") == record.get("identity")):
            codes = _decode_codes(old.get("codes"))
            known = {code for code, _ in codes}
            codes += [(c, label) for c, label in _decode_codes(record.get("codes")) if c not in known]
            out[monitor_id] = {**old, "codes": _encode_codes(codes)}
        else:
            out[monitor_id] = record
    return out


def _carry_relist(clock: dict[str, Any], region_key: str, record: dict[str, Any]) -> dict[str, Any]:
    """A new clock record for a city that keeps its ``relist`` mark."""
    previous = clock.get(region_key)
    if isinstance(previous, dict) and previous.get("relist"):
        return {**record, "relist": True}
    return record


def _encode_codes(pairs: Iterable[tuple[str, str]]) -> list[dict[str, str]]:
    """Firestore takes no array inside an array: pairs travel as maps."""
    return [{"code": code, "label": label} for code, label in pairs]


def _decode_codes(raw: Any) -> list[tuple[str, str]]:
    out = []
    for item in raw or ():
        if isinstance(item, dict):
            code, label = item.get("code"), item.get("label", "")
            if isinstance(code, str) and code:
                out.append((code, label if isinstance(label, str) else ""))
        else:
            out.extend(_pairs([item]))
    return out


def _merge_into(monitor: Monitor, listed: list[MovieRef], report: DiscoveryReport, *,
                persist: Persist | None = None, at: datetime | None = None,
                mirror: bool = False,
                decide: Callable[[datetime], datetime] | None = None) -> tuple[str, list[tuple[str, str]]]:
    """Store the listing's new siblings on one monitor, then sweep them.

    Returns ``(outcome, new)``: ``new`` the events the listing named that this
    monitor did not know, and ``outcome`` what :func:`_store_siblings` made of
    them — ``"stored"`` (or nothing to store), ``"withdrawn"`` or ``"failed"``.
    """
    movie = monitor.movie
    family = family_for(movie, listed)
    label = f"{movie.title} · {movie.language}" if movie.language else movie.title
    if family is None:
        print(f"[discover]   {label} ({movie.event_code}): not in the listing — keeping "
              f"{len(movie.variant_codes)} known sibling(s)")
        return "stored", []

    new = _new_codes(monitor, listed)
    if not new:
        print(f"[discover]   {label} ({movie.event_code}): no new sibling events")
        return "stored", []
    return _store_siblings(monitor, list(_pairs(family)), new, report,
                           persist=persist or _persist_to_store(mirror), at=at or now_ist(),
                           decide=decide), new


def _new_codes(monitor: Monitor, listed: list[MovieRef]) -> list[tuple[str, str]]:
    """The sibling events the listing names for this monitor's film that it
    does not know yet (neither stored on it nor in the catalogue)."""
    from monitor.checker import with_current_variants  # local: checker imports us

    family = family_for(monitor.movie, listed)
    if family is None:
        return []
    known = with_current_variants(monitor.movie)
    known_codes = {*known.variant_codes, monitor.movie.event_code}
    return [(code, fmt) for code, fmt in _pairs(family) if code and code not in known_codes]


def _store_siblings(monitor: Monitor, family: list[tuple[str, str]], new: list[tuple[str, str]],
                    report: DiscoveryReport, *, persist: Persist, at: datetime, retry: bool = False,
                    decide: Callable[[datetime], datetime] | None = None) -> str:
    """Write ``family``'s events onto one monitor's ``movie.variants``.

    The write is :func:`monitor.state.update_monitor_variants`: only
    ``movie.variants``, merged with what the store holds *now*, conditioned on
    that version, and only onto the monitor :func:`still_the_watch` accepts
    as the store holds it then. On success the in-memory monitor follows the
    store, so this tick sweeps the events; otherwise it is left exactly as it
    was, so nothing un-stored is ever swept or alerted on.

    Returns ``"stored"``, ``"withdrawn"`` (deleted, stopped, expired or
    changed — not to be checked this tick) or ``"failed"``.
    """
    movie = monitor.movie
    label = f"{movie.title} · {movie.language}" if movie.language else movie.title
    valid = _code_check(movie.platform)

    def merge(current: tuple[tuple[str, str], ...]) -> tuple[tuple[str, str], ...]:
        return merge_variants(current, family, own_code=movie.event_code, valid=valid)

    try:
        result = persist(monitor, merge, still_the_watch(watch_identity(monitor), at, decide))
    except Exception as exc:  # noqa: BLE001 - a failed save is retried, never a stopped tick
        report.save_failed[monitor.id] = f"{type(exc).__name__}{f' HTTP {exc.status}' if getattr(exc, 'status', 0) else ''}"
        print(f"::warning::monitor {monitor.id[:8]}: {len(new)} new sibling event(s) could not be "
              f"stored ({report.save_failed[monitor.id]}) — not swept this tick; kept as pending "
              "work and retried on the next tick", flush=True)
        return "failed"

    if not result.stored:
        # Deleted, stopped, expired or changed since this tick read it.
        # Nothing was written (a deleted monitor is never recreated) and it is
        # not checked this tick.
        report.withdrawn[monitor.id] = result.outcome
        print(f"[discover]   monitor {monitor.id[:8]} is {result.outcome.replace('_', ' ')} in the "
              f"store now{f' ({result.reason})' if result.reason else ''} — nothing written, "
              "not checked this tick")
        return "withdrawn"

    stored = {code for code, _ in result.variants}
    added = [(code, fmt) for code, fmt in new if code in stored and code not in movie.variant_codes]
    over = [(code, fmt) for code, fmt in new
            if code not in stored and (valid is None or valid(code))]
    if over:
        report.capped[monitor.id] = over
        print(f"[discover]   {label} ({movie.event_code}): {len(over)} new sibling event(s) not "
              f"stored — monitor {monitor.id[:8]} is at the {policy.MAX_VARIANTS}-event limit; "
              "they are swept once the catalogue records them")
    # Follow the store: its list is this tick's list from here on.
    monitor.movie = replace(movie, variants=result.variants)
    if not added:
        if not over:
            print(f"[discover]   {label} ({movie.event_code}): no new sibling events "
                  f"({len(movie.variant_codes)} known)")
        return "stored"
    report.updated[monitor.id] = added
    if retry:
        report.retried[monitor.id] = added
    print(f"[discover]   {label} ({movie.event_code}): +{len(added)} new sibling event(s) "
          + ("(pending, retried) " if retry else "") + "— "
          + ", ".join(f"{code} '{fmt or '?'}'" for code, fmt in added)
          + f" — monitor {monitor.id[:8]} will sweep them from this check on")
    return "stored"


__all__ = [
    "DISCOVERY_RETRY",
    "DISCOVERY_TTL",
    "EXPEDITED_CONFIG_DOC",
    "EXPEDITED_TTL",
    "is_expedited_watch",
    "EXPEDITED_WATCH",
    "DiscoveryReport",
    "ExpeditedWatch",
    "PENDING_KEY",
    "UNRESOLVED",
    "discover_siblings",
    "expedited_reason",
    "expedited_watches",
    "pin_stored_identity",
    "still_the_watch",
    "watch_identity",
    "family_for",
    "is_fresh",
    "last_listed_at",
    "merge_variants",
    "needs_discovery",
]
