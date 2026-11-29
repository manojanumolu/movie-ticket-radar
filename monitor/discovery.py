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
  The clock lives in ``data/discovery.json`` so it survives across worker
  segments, and nothing is listed while nothing is being watched.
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

* **Expedited for one exact watch.** :data:`EXPEDITED_WATCHES` names the
  monitor documents — by ID and owner, and by the exact watch they hold —
  whose release must not wait a quarter hour (Avengers: Doomsday · ALLU
  Cinemas · Dolby Cinema, every five minutes). While one is *naturally* due
  (not merely forced by "Check now") and its target unresolved, a successful
  listing is trusted for :data:`EXPEDITED_TTL` (4 min 30 s) instead of
  :data:`DISCOVERY_TTL`; every other watch, and that one once resolved, keeps
  the quarter hour. Failed listings keep :data:`DISCOVERY_RETRY` either way.
* **Stored safely, then counted.** New siblings are stored with
  :func:`monitor.state.update_monitor_variants`, which writes ``movie.variants``
  and nothing else, merged with the store's current list, conditioned on the
  version it read, and only onto a monitor that — as the store holds it at
  that moment — is still running and still the same watch
  (:func:`still_the_watch`). Only when every new sibling is stored is the
  listing recorded as fresh. What could not be stored is pending work for its
  own monitor (:data:`PENDING_KEY`), retried first on every later tick; the
  unsaved events are never swept or alerted on until stored.

New siblings are merged onto the monitor and persisted, so the very next fetch
— in the same tick — sweeps them, and the ordinary state-transition rules in
``monitor.changes`` decide whether that is worth an email. Nothing here writes
the catalogue: the sync notices the changed family on its own
(``catalogue.siblings_changed``) and re-reads the movie's theatre detail.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable

from config.store import load_discovery, save_discovery
import os
from config.timezone import now_ist, parse_iso, to_iso
from monitor import policy
from monitor.models import Availability, Monitor, MovieRef, normalise_format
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

    @property
    def configured(self) -> bool:
        return bool(self.monitor_id.strip()) and bool(self.owner_uid.strip())

    def matches(self, monitor: Monitor) -> tuple[bool, list]:
        """``(is this the monitor, its matching targets)``."""
        movie = monitor.movie
        if (not self.configured
                or monitor.id != self.monitor_id or monitor.owner_uid != self.owner_uid
                or movie.platform != self.platform
                or (movie.region_slug or "").strip().lower() != self.region_slug
                or (movie.event_code or "").strip().upper() != self.event_code
                or monitor.interval_minutes != self.interval_minutes):
            return False, []
        targets = [t for t in monitor.targets
                   if (t.venue_code or "").strip().upper() == self.venue_code
                   and normalise_format(t.fmt) == self.fmt]
        return bool(targets), targets


#: The production watch this exists for (Doomsday release, Dec 2026):
#: Avengers: Doomsday (English row, ET00439706) in Hyderabad at ALLU Cinemas
#: (ALUC), Dolby Cinema, every five minutes.
#:
#: NOT YET CONFIGURED. The worker's public logs show only the first eight
#: characters of the monitor's ID (``07e462ba``) and never its owner, and the
#: run that started it was cancelled before it logged its input, so neither
#: value can be read from anything in this repository or its Actions history.
#: Both must be copied from the Firebase console (Firestore → ``monitors`` →
#: the document whose ID starts ``07e462ba``: its document ID and its
#: ``owner_uid`` field). Until they are filled in this entry matches nothing
#: and every watch keeps the quarter-hour policy.
EXPEDITED_WATCHES: tuple[ExpeditedWatch, ...] = (
    ExpeditedWatch(monitor_id="", owner_uid="",
                   platform="bookmyshow", region_slug="hyderabad", event_code="ET00439706",
                   venue_code="ALUC", fmt=normalise_format("Dolby Cinema"), interval_minutes=5),
)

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

#: Where the clock document keeps sibling events a listing named but that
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


def watch_identity(monitor: Monitor) -> str:
    """A stable fingerprint of :data:`_IDENTITY_FIELDS` for one monitor."""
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


def still_the_watch(identity: str, at: datetime) -> Callable[[Monitor], str]:
    """The check :func:`monitor.state.update_monitor_variants` applies to the
    monitor as the store holds it at the moment of writing: still running at
    ``at`` (not expired since), and still exactly the watch ``identity`` was
    taken from — not a different film, city, cinema, format, interval or
    owner under the same ID."""
    def check(fresh: Monitor) -> str:
        if not fresh.is_running(at):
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


def expedited_reason(monitor: Monitor, ms: MonitorState | None) -> str:
    """Why this monitor's due check calls for :data:`EXPEDITED_TTL` — '' when
    it does not: it is not one of :data:`EXPEDITED_WATCHES`, or every one of
    its matching targets has resolved (found its event: bookable, sold out or
    waiting to open). Its other targets, if any, never qualify it."""
    for watch in EXPEDITED_WATCHES:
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


def last_listed_at(region_key: str, clock: dict[str, Any]) -> tuple[datetime | None, bool]:
    """``(when, ok)`` for the most recent listing of a city, from either the
    worker's own clock or the catalogue sync — whichever is later."""
    raw = clock.get(region_key)
    raw = raw if isinstance(raw, dict) else {}
    when, ok = parse_iso(raw.get("at")), bool(raw.get("ok", False))

    from monitor import catalogue  # local: catalogue imports platforms too

    _platform, _, slug = region_key.partition(":")
    sync = catalogue.sync_state(slug, platform=_platform)
    if sync["at"] is not None and not sync["status"].is_failure:
        if when is None or sync["at"] > when:
            when, ok = sync["at"], True
    return when, ok


def is_fresh(region_key: str, clock: dict[str, Any], at: datetime, *,
             ttl: timedelta | None = None) -> tuple[bool, str]:
    """Is the city's last listing still trusted at ``at``?

    ``ttl`` is how long a *successful* listing is trusted (default
    :data:`DISCOVERY_TTL`); a failed one is always retried after
    :data:`DISCOVERY_RETRY`, whatever ``ttl`` says.
    """
    when, ok = last_listed_at(region_key, clock)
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
                      naturally_due: Iterable[str] | None = None) -> DiscoveryReport:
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
    kept for *that monitor* under :data:`PENDING_KEY` in the clock document,
    with the watch's identity, and the city's listing is not recorded as
    fresh. Every later tick with anything due retries pending work first —
    before, and regardless of, the freshness and unresolved-target gates, so
    neither a newer catalogue sync nor another monitor resolving can postpone
    it — and only while the monitor is still running and still the same watch;
    otherwise the work is discarded. The pending record and the listing time
    are written in one document at one moment, so a worker segment that ends
    before a retry hands both to the next (the worker commits ``data/`` after
    every tick that checked anything, and the workflow's last step commits
    again); if that document is lost, both are, and the stale listing time
    makes the next due tick list the city again and find the event anew.
    Never raises.
    """
    at = at or now_ist()
    provider_for = provider_for or get_provider
    report = DiscoveryReport()
    if not due:
        return report
    natural = {m.id for m in due} if naturally_due is None else set(naturally_due)

    clock = _load_clock()
    raw_pending = clock.get(PENDING_KEY)
    pending: dict[str, Any] = dict(raw_pending) if isinstance(raw_pending, dict) else {}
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
        codes = list(_pairs(record.get("codes")))
        outcome = _store_siblings(monitor, codes, codes, report, mirror=mirror, at=at, retry=True)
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
    for monitor in due:
        if monitor.id in report.withdrawn or not is_enabled(monitor.movie.platform):
            continue                       # a disabled platform is never read, not even listed
        ms = state.get(monitor.id)
        why = needs_discovery(monitor, ms)
        if why:
            reasons.setdefault(_region_key(monitor), f"{monitor.movie.title}: {why}")
        fast = expedited_reason(monitor, ms) if monitor.id in natural else ""
        if fast:
            expedite.setdefault(_region_key(monitor), f"{monitor.movie.title}: {fast}")

    dirty = False
    for region_key, why in reasons.items():
        platform, _, slug = region_key.partition(":")
        ttl = DISCOVERY_TTL
        if region_key in expedite:
            ttl, why = EXPEDITED_TTL, expedite[region_key]
            report.expedited.append(slug)
        fresh, age = is_fresh(region_key, clock, at, ttl=ttl)
        if fresh:
            report.skipped.append(f"{slug} ({age})")
            print(f"[discover] {slug}: {age}; not re-listing ({why})")
            continue

        watched = [m for m in running.values()
                   if _region_key(m) == region_key and m.id not in report.withdrawn]
        titles = sorted({m.movie.title for m in watched})
        print(f"[discover] {slug}: re-listing the city for {len(watched)} monitor(s) on "
              f"{len(titles)} movie(s) — {why}; {age}")
        try:
            listed = provider_for(platform).list_movies(slug)
        except PlatformBlocked as exc:
            report.failed.append(f"{slug}: {exc}")
            print(f"[discover] {slug}: listing refused ({exc}) — keeping known siblings, "
                  f"retry in {int(DISCOVERY_RETRY.total_seconds() // 60)} min")
            clock[region_key] = {"at": to_iso(at), "ok": False, "message": str(exc)[:300]}
            dirty = True
            continue
        except PlatformError as exc:
            report.failed.append(f"{slug}: {exc}")
            print(f"[discover] {slug}: listing failed ({exc}) — keeping known siblings, "
                  f"retry in {int(DISCOVERY_RETRY.total_seconds() // 60)} min")
            clock[region_key] = {"at": to_iso(at), "ok": False, "message": str(exc)[:300]}
            dirty = True
            continue
        except Exception as exc:  # noqa: BLE001 - a parser bug must not stop the checks
            report.failed.append(f"{slug}: unexpected {type(exc).__name__}: {exc}")
            print(f"[discover] {slug}: unexpected {type(exc).__name__}: {exc} — keeping known siblings")
            clock[region_key] = {"at": to_iso(at), "ok": False,
                                 "message": f"{type(exc).__name__}: {exc}"[:300]}
            dirty = True
            continue

        report.listed.append(slug)
        print(f"[discover] {slug}: {len(listed)} movie(s) listed")

        stored_all = True
        for monitor in watched:
            if monitor.id in blocked:
                stored_all = False          # its pending work stands; not written twice
                continue
            outcome, new = _merge_into(monitor, listed, report, mirror=mirror, at=at)
            if outcome == "failed":
                stored_all = False
                pending[monitor.id] = {"region": region_key, "codes": [list(p) for p in new],
                                       "identity": watch_identity(monitor), "at": to_iso(at)}
                pending_dirty = True

        # The listing counts as done only once everything it taught us is
        # stored. What could not be is pending work for its own monitor
        # (retried first, every tick); the listing time is left as it was —
        # already stale, or this listing would not have been made — so a
        # lost pending record still leads to a fresh listing.
        if stored_all:
            clock[region_key] = {"at": to_iso(at), "ok": True, "message": "", "movies": len(listed)}
            dirty = True
        else:
            print(f"::warning::{slug}: a newly listed sibling event could not be stored; it is kept "
                  "as pending work for that monitor and retried on the next tick", flush=True)

    if pending_dirty:
        if pending:
            clock[PENDING_KEY] = pending
        else:
            clock.pop(PENDING_KEY, None)
    if dirty or pending_dirty:
        _save_clock(clock, mirror=mirror)
    return report


def _merge_into(monitor: Monitor, listed: list[MovieRef], report: DiscoveryReport, *,
                mirror: bool = False, at: datetime | None = None) -> tuple[str, list[tuple[str, str]]]:
    """Store the listing's new siblings on one monitor, then sweep them.

    Returns ``(outcome, new)``: ``new`` the events the listing named that this
    monitor did not know, and ``outcome`` what :func:`_store_siblings` made of
    them — ``"stored"`` (or nothing to store), ``"withdrawn"`` or ``"failed"``.
    """
    from monitor.checker import with_current_variants  # local: checker imports us

    movie = monitor.movie
    family = family_for(movie, listed)
    label = f"{movie.title} · {movie.language}" if movie.language else movie.title
    if family is None:
        print(f"[discover]   {label} ({movie.event_code}): not in the listing — keeping "
              f"{len(movie.variant_codes)} known sibling(s)")
        return "stored", []

    known = with_current_variants(movie)  # monitor ∪ catalogue, as the checker sees it
    known_codes = {*known.variant_codes, movie.event_code}
    new = [(code, fmt) for code, fmt in _pairs(family) if code and code not in known_codes]
    if not new:
        print(f"[discover]   {label} ({movie.event_code}): no new sibling events "
              f"({len(known.variant_codes)} known)")
        return "stored", []
    return _store_siblings(monitor, list(_pairs(family)), new, report, mirror=mirror,
                           at=at or now_ist()), new


def _store_siblings(monitor: Monitor, family: list[tuple[str, str]], new: list[tuple[str, str]],
                    report: DiscoveryReport, *, mirror: bool, at: datetime, retry: bool = False) -> str:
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
        result = update_monitor_variants(monitor.id, merge, mirror=mirror,
                                         check=still_the_watch(watch_identity(monitor), at))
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
    "EXPEDITED_TTL",
    "EXPEDITED_WATCHES",
    "DiscoveryReport",
    "ExpeditedWatch",
    "PENDING_KEY",
    "UNRESOLVED",
    "discover_siblings",
    "expedited_reason",
    "still_the_watch",
    "watch_identity",
    "family_for",
    "is_fresh",
    "last_listed_at",
    "merge_variants",
    "needs_discovery",
]
