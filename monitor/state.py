"""Persistent monitoring state — the memory that survives between runs.

Every GitHub Actions run is a cold start. Without this the checker would
have nothing to compare against and would email on every single run, which
is the failure mode this application exists to avoid.

Three kinds of record, two owners:

* monitors      — what a person asked for (owned by the UI)
* monitor state — what the worker observed (owned by the worker)
* history       — the activity log both of them append to

…and two places they can live, behind one set of functions so the checker
and the worker never know which:

* **Firestore**, keyed on the Firebase UID that created each monitor. The
  app reads and writes as the signed-in person (their ID token; the rules
  in ``firestore.rules`` allow only ``owner_uid == uid``), and the worker
  reads everything with a service account. This is what a deployment uses.
* **``data/*.json``** in the repository — the original compatibility store,
  still what tests and a machine without Firebase use. Command-line use sees
  the legacy global view; a signed-in browser is restricted to records stamped
  with its UID.

The app registers a *scope provider* (:func:`set_scope_provider`) that
answers "who is this call for?" from Streamlit's own session, so nothing in
this module ever holds a user in a module-level variable. With no provider
answer and a service account in the environment, calls are the worker's;
with neither, they hit the JSON files.
"""

from __future__ import annotations

import contextlib
import json
import secrets
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable

from config import firestore as fs
from config.store import (
    DEFAULTS,
    MONITORS_FILE,
    SETTINGS_FILE,
    STATE_FILE,
    HISTORY_FILE as _HISTORY_FILE,
    load_history as _json_load_history,
    load_settings as _json_load_settings,
    read_json,
    save_history as _json_save_history,
    save_settings as _json_save_settings,
    write_json,
)
from config.timezone import now_ist, parse_iso, to_iso
from monitor import policy
from monitor.models import ENGINE_V3, Availability, Monitor, MonitorStatus

#: Never send more than one "new showtime" notice per target inside this
#: window, regardless of how many showtimes appear. Ticket releases arrive in
#: bursts; without this a staggered release becomes an inbox full of mail.
NEW_SHOWTIME_COOLDOWN = timedelta(minutes=45)

#: How early a check may run and still count as "on the interval". Absorbs
#: scheduler jitter; without it a run landing 8 seconds early would skip and
#: the effective interval would drift outwards run after run.
DUE_TOLERANCE_SECONDS = 30


def due_tolerance(interval_minutes: int) -> float:
    """The early-run tolerance for one interval: :data:`DUE_TOLERANCE_SECONDS`
    (30 s) for every interval of five minutes or more — unchanged — and a
    tenth of the interval below that, so the two-minute admin interval may
    run at most 12 s early, never 30 s (a quarter of its interval) early."""
    return float(min(DUE_TOLERANCE_SECONDS, max(0, int(interval_minutes or 0)) * 6))


# ──────────────────────────────────────────────────────────────────────────
# Which store, for whom
# ──────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Scope:
    """One signed-in person's view of Firestore: the project, the UID that
    owns what they may see, and a way to get their current ID token."""

    project_id: str
    uid: str
    token: Callable[[], str]
    #: Firestore is only used after the deployment opts in. Before then the
    #: legacy JSON compatibility store is still scoped to this UID, never
    #: shared with every signed-in person.
    firestore_enabled: bool = True
    #: The account carries Firebase's ``admin: true`` custom claim, as read
    #: from its account record at sign-in (``auth.session.is_admin``). It
    #: lifts the application's active-monitor limit and nothing else: not
    #: what this UID may read or write, which the rules alone decide.
    admin: bool = False
    #: The account's email address as Firebase's own record reports it
    #: (verified — an unverified account is never signed in). Every running
    #: monitor this scope writes is addressed to it and to nothing else.
    email: str = ""
    #: This scope belongs to a real deployment — Firebase sign-in is
    #: configured on this host. A deployment keeps user data in Firestore
    #: only: if Firestore is not usable, user-data calls fail with
    #: :class:`StorageUnavailable` instead of falling back to the JSON files.
    deployment: bool = False


class StorageUnavailable(RuntimeError):
    """A signed-in person's data has nowhere safe to live: the deployment
    has Firebase sign-in but no usable Firestore. Refused, never redirected
    to the repository's JSON files (which are public)."""


ScopeProvider = Callable[[], "Scope | None"]
_scope_provider: ScopeProvider | None = None
#: The worker's client, built once from the environment.
_admin: "_FirestoreStore | None" = None
#: Injected by tests to stand in for the service.
_transport: Callable[..., tuple[int, Any]] | None = None


def set_scope_provider(provider: ScopeProvider | None) -> None:
    """The app calls this once at import with a function that reads the
    signed-in user out of Streamlit's session (thread-correct by Streamlit's
    own design). ``None`` — from the provider or as the provider — means
    "nobody", and the JSON files are used."""
    global _scope_provider
    _scope_provider = provider


def backend_name() -> str:
    """``"firestore"`` or ``"json"`` — what the *next* call would use."""
    return "firestore" if isinstance(_backend(), _FirestoreStore) else "json"


@dataclass(frozen=True)
class BackendReport:
    """Which store was selected and, when it is not the expected one, why.

    Every field here is safe to print. ``project_configured`` says only
    whether ``FIREBASE_PROJECT_ID`` holds something, never what;
    ``service_account_configured`` says only whether the credential was
    structurally usable, never any part of it.
    """

    name: str
    project_configured: bool
    service_account_configured: bool
    problem: str = ""


def backend_report() -> BackendReport:
    """What :func:`_backend` decided, and what to say about it.

    The worker falls back to the legacy JSON files when its credentials are
    unusable. That is right for a laptop and wrong for production, and from
    the outside the two are identical — a green run that checked nothing. So
    the reason is worked out here, in terms that can be logged.
    """
    info, problem = fs.service_account_status()
    project = fs.project_from_env()
    if not project:
        problem = problem or "FIREBASE_PROJECT_ID is not set"
    try:
        name = backend_name()
    except Exception as exc:  # noqa: BLE001 - a key Google itself refuses
        # Structurally complete but unusable: a truncated private key, say.
        # Report it as configuration rather than a traceback; the worker's
        # preflight still turns it into a hard failure.
        name = "json"
        problem = problem or f"the service account was rejected ({type(exc).__name__})"
    return BackendReport(
        name=name,
        project_configured=bool(project),
        service_account_configured=info is not None,
        problem="" if name == "firestore" else problem,
    )


def _backend() -> "_Store":
    global _admin
    if _scope_provider is not None:
        scope = _scope_provider()
        if scope is not None and scope.uid:
            if scope.firestore_enabled and scope.project_id:
                client = fs.FirestoreClient(scope.project_id, scope.token, transport=_transport or fs._http)
                return _FirestoreStore(client, uid=scope.uid)
            if scope.deployment:
                # Never the JSON files for a real person on a real host: they
                # live in a public repository.
                raise StorageUnavailable("Firestore is not enabled for this deployment")
            # A developer's machine (no Firebase sign-in configured): the
            # per-UID view of the local files, which never leave the machine.
            return _JsonStore(uid=scope.uid)
    info = fs.service_account_from_env()
    project = fs.project_from_env()
    if info and project and _scope_provider is not None:
        # The app registered a scope provider, so this is the Streamlit app —
        # and nobody is signed in for this call. The service account reads
        # and writes every account's data; it is the worker's credential and
        # must never answer for a page, whatever the host's environment
        # holds (audit SEC-06). Refused, never "fall back" to it.
        raise StorageUnavailable("no signed-in account for this request")
    if info and project:
        if _admin is None or _admin.client.project_id != project:
            client = fs.FirestoreClient(project, fs.service_account_token_getter(info),
                                        transport=_transport or fs._http)
            _admin = _FirestoreStore(client, uid=None)
        return _admin
    return _JSON


# ──────────────────────────────────────────────────────────────────────────
# The JSON store — the original, unchanged in behaviour
# ──────────────────────────────────────────────────────────────────────────
#: ``(code, label)`` sibling events, as ``MovieRef.variants`` holds them.
Variants = tuple[tuple[str, str], ...]
#: What :func:`update_monitor_variants` does to the stored list: it is given
#: the list *as the store holds it now* and returns the list to store.
VariantMerge = Callable[[Variants], Variants]
#: Asked about the monitor *as the store holds it now*, on every read
#: (including each re-read after a conflict): '' when it is still the watch,
#: in a state, the caller's change was computed for; otherwise why not.
VariantCheck = Callable[[Monitor], str]


def _judge(raw: dict[str, Any], monitor_id: str, check: "VariantCheck | None") -> "VariantUpdate | None":
    """The early answer for a freshly read document, or None to go on."""
    movie = raw.get("movie")
    if not isinstance(movie, dict):
        raise ValueError("a monitor document has no readable movie")
    current = _as_variants(movie.get("variants"))
    if raw.get("status") != MonitorStatus.ACTIVE.value:
        return VariantUpdate("not_running", current)
    if policy.unknown_fields(raw):
        # Not a document this application wrote: never written to, never checked.
        return VariantUpdate("ineligible", current, "the stored document carries unknown fields")
    if check is not None:
        try:
            fresh = Monitor.from_dict({**raw, "id": monitor_id})
        except (KeyError, TypeError, ValueError) as exc:
            return VariantUpdate("ineligible", current, f"unreadable ({type(exc).__name__})")
        reason = check(fresh)
        if reason:
            return VariantUpdate("ineligible", current, reason)
    return None


#: The extensions the app offers, in days.
EXTENSION_DAYS = (1, 2, 3, 4, 5)
#: The fields an extension may write. An ACTIVE monitor gets only its end
#: time; a finished one is also made ACTIVE again (what Monitor.extend does).
EXTEND_RUNNING_FIELDS = ("monitor_until",)
EXTEND_RESTART_FIELDS = ("monitor_until", "status", "stopped_at", "stopped_reason")


@dataclass(frozen=True)
class Extension:
    """What :func:`extend_monitor_by` found and did.

    ``outcome`` is one of:

    * ``"extended"`` — the monitor was running; only ``monitor_until`` was
      written. Nothing else about it changed and no worker was started.
    * ``"restarted"`` — it had expired or was stopped; it is ACTIVE again
      with the new end time, and the caller starts a check.
    * ``"changed"`` — its end time is no longer the one the person saw
      (another tab, a double click, another extension): nothing written.
    * ``"missing"`` — the monitor no longer exists: nothing written.

    ``until`` is the end time the store holds after the call.
    """

    outcome: str
    monitor: "Monitor | None" = None
    was_running: bool = False
    until: datetime | None = None


ExtensionGuard = Callable[["Monitor", bool, datetime], None]


def _plan_extension(monitor: Monitor, *, hours: int, seen_until: datetime | None, at: datetime,
                    guard: ExtensionGuard) -> tuple[dict[str, Any] | None, Extension]:
    """Decide one extension against the record as the store holds it now:
    ``(fields to write, result)``; no fields means nothing is written.

    New end = max(stored end, now) + duration, so a later stored end is
    never shortened, and the stored end must still be the one the person
    confirmed (``seen_until``), so a repeat of the same confirmation — a
    double click, two tabs, a retried request — extends once, not twice.
    """
    if seen_until is not None and monitor.monitor_until != seen_until:
        return None, Extension("changed", monitor, monitor.is_running(at), monitor.monitor_until)
    was_running = monitor.is_running(at)
    new_until = max(monitor.monitor_until, at) + timedelta(hours=hours)
    guard(monitor, was_running, new_until)
    monitor.extend(hours, at)
    data = monitor.to_dict()
    keys = EXTEND_RUNNING_FIELDS if was_running else EXTEND_RESTART_FIELDS + (("paused_at",) if monitor.on_engine else ())
    return ({key: data.get(key) for key in keys},
            Extension("extended" if was_running else "restarted", monitor, was_running, monitor.monitor_until))


@dataclass(frozen=True)
class VariantUpdate:
    """What :func:`update_monitor_variants` found and did.

    ``outcome`` is one of:

    * ``"updated"`` — the merged list was written; ``variants`` is it.
    * ``"unchanged"`` — the store already held everything; nothing written.
    * ``"missing"`` — the monitor no longer exists (deleted since the tick
      read it). Nothing written, and nothing recreated.
    * ``"not_running"`` — it exists but is no longer ACTIVE (stopped or
      expired since the tick read it). Nothing written.
    * ``"ineligible"`` — it exists and is ACTIVE, but the caller's ``check``
      refused the definition the store holds *now* (it expired, or it is no
      longer the watch the discovery was made for). Nothing written;
      ``reason`` says why.

    ``variants`` is always the list the store holds after the call (empty for
    ``missing``), so the caller's in-memory copy can follow the store rather
    than its own stale read.
    """

    outcome: str
    variants: Variants = ()
    reason: str = ""

    @property
    def stored(self) -> bool:
        """Does the store now hold the caller's events (written or already there)?"""
        return self.outcome in ("updated", "unchanged")


def _as_variants(raw: Any) -> Variants:
    """The stored list as ``((code, label), …)``. Firestore hands back lists."""
    out = []
    for item in raw or ():
        if isinstance(item, (list, tuple)) and len(item) == 2:
            out.append((str(item[0]), str(item[1])))
    return tuple(out)


def _stored_monitor(monitor_id: str, raw: dict[str, Any]) -> Monitor | None:
    """A stored document as a monitor — None if it is not one this
    application wrote (unknown fields) or cannot be read."""
    if policy.unknown_fields(raw):
        return None
    try:
        return Monitor.from_dict({**raw, "id": monitor_id})
    except (KeyError, TypeError, ValueError):
        return None


class StoreWriteError(RuntimeError):
    """A local (JSON) store write that did not happen: a malformed file, a
    lock that could not be taken, or a failed write. Never a silent success."""


@contextlib.contextmanager
def _file_lock(path):
    """The one lock every writer of a local data file takes (see
    :mod:`config.filelock`: cross-platform, re-entrant, bounded). Held across
    a whole fresh read-modify-write; ``write_json`` takes the same lock, so a
    writer that does not read first still waits its turn."""
    from config import filelock

    stack = contextlib.ExitStack()
    try:
        stack.enter_context(filelock.locked(path))
    except OSError as exc:
        raise StoreWriteError(f"could not lock {Path(path).name} ({type(exc).__name__})") from None
    try:
        with stack:
            yield
    finally:
        # Publications deferred while the lock was held run now, outside it.
        from config import store as config_store

        config_store.flush_deferred_publications()


#: Where a JSON-loaded Monitor keeps its record as stored (see _JsonStore).
_JSON_BASELINE = "_json_baseline"


def _remember_stored(monitor: Monitor, stored: dict[str, Any]) -> Monitor:
    monitor.__dict__[_JSON_BASELINE] = json.loads(json.dumps(stored))
    return monitor


def _read_strict(path, kind: type):
    """The file as it is now, or StoreWriteError — never the silent default
    ``read_json`` falls back to, which a read-modify-write would then write
    back over every record."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return kind()
    except (OSError, ValueError) as exc:
        raise StoreWriteError(f"{Path(path).name} is unreadable ({type(exc).__name__}); not changed") from None
    if not isinstance(data, kind):
        raise StoreWriteError(f"{Path(path).name} is malformed; not changed")
    return data


def _write_checked(path, payload, *, mirror: bool, message: str) -> None:
    try:
        write_json(path, payload, mirror=mirror, message=message)
    except OSError as exc:
        raise StoreWriteError(f"{Path(path).name} could not be written ({type(exc).__name__})") from None


def _comparable_state(raw: Any) -> dict[str, Any] | None:
    """A stored state record as :meth:`MonitorState.to_dict` renders it (the
    form ``loaded_as`` holds), without the owner stamp; None when absent."""
    if not isinstance(raw, dict):
        return None
    return MonitorState.from_dict({k: v for k, v in raw.items() if k != fs.OWNER}).to_dict()


class _JsonStore:
    name = "json"

    def __init__(self, uid: str | None = None):
        # ``None`` is the worker / legacy command-line view (all monitors).
        # A UID is the browser fallback view: old ownerless records and every
        # other account's records are deliberately invisible.
        self.uid = uid

    def _mirror(self, mirror: bool) -> bool:
        """Whether a write may be mirrored to the GitHub repository.

        Never for a signed-in person's view. The repository is public; a
        person's monitors carry their UID and the address their alerts go
        to. Only the ownerless command-line view (the operator's own legacy
        files) may mirror, as it always has.
        """
        return bool(mirror) and self.uid is None

    def _owns(self, item: dict[str, Any]) -> bool:
        return self.uid is None or str(item.get("owner_uid", "")) == self.uid

    def load_monitors(self) -> list[Monitor]:
        raw = read_json(MONITORS_FILE)
        if not isinstance(raw, list):
            return []
        monitors: list[Monitor] = []
        for item in raw:
            try:
                if self._owns(item):
                    monitors.append(_remember_stored(Monitor.from_dict(item), item))
            except (KeyError, TypeError, ValueError) as exc:
                print(f"[state] skipping unreadable monitor: {exc}")
        return monitors

    def load_monitors_for_checking(self) -> list[Monitor]:
        """What a worker tick starts from: here, the whole file, as before.

        A file costs the same to read whatever it holds, and this store writes
        the list back *whole* (``save_monitors`` with no UID replaces the
        file), so handing the tick a subset would drop every other record on
        the next save. ``run_once`` skips the stopped ones itself, exactly as
        it always has on this store.
        """
        return self.load_monitors()

    def save_monitors(self, monitors: list[Monitor], *, mirror: bool = True,
                      changed: list[Monitor] | None = None) -> None:
        """Under the file lock, on the file as it is now (read strictly).

        ``changed`` (every production caller): only those records are
        written, and of each only the fields the caller changed since it was
        loaded (its stored baseline) — so an extension, retry, stop or
        sibling event saved meanwhile by anyone else stands. A record that
        was loaded but is gone now was deleted meanwhile and is never
        recreated; a monitor never loaded (a new one) is added.

        ``changed=None`` replaces this view's records wholesale (fixtures and
        the explicit delete-all paths), still under the same lock."""
        if self.uid is not None:
            for monitor in (monitors if changed is None else changed):
                if monitor.owner_uid and monitor.owner_uid != self.uid:
                    raise PermissionError("a monitor cannot be written under another account")
                monitor.owner_uid = self.uid
        with _file_lock(MONITORS_FILE):
            items = _read_strict(MONITORS_FILE, list)
            if changed is None:
                others = [] if self.uid is None else [i for i in items if isinstance(i, dict) and not self._owns(i)]
                payload = others + [m.to_dict() for m in monitors]
                written = monitors
            else:
                payload, written = items, []
                for monitor in changed:
                    if self._merge_into(payload, monitor):
                        written.append(monitor)
            _write_checked(MONITORS_FILE, payload, mirror=self._mirror(mirror), message="chore: update monitors")
        for monitor in written:
            _remember_stored(monitor, monitor.to_dict())

    def _merge_into(self, items: list, monitor: Monitor) -> bool:
        """Write ``monitor``'s own changes into the fresh ``items``. False:
        nothing written (deleted meanwhile, or not this account's)."""
        new = monitor.to_dict()
        index = next((n for n, i in enumerate(items) if isinstance(i, dict) and i.get("id") == monitor.id), None)
        baseline = monitor.__dict__.get(_JSON_BASELINE)
        if index is None:
            if baseline is not None:
                return False                               # deleted meanwhile: never recreated
            items.insert(0, new)                           # a new monitor
            return True
        if not self._owns(items[index]):
            raise PermissionError("a monitor cannot be written under another account")
        if baseline is None:
            items[index] = new                             # no baseline: the caller's whole record
            return True
        current = items[index]
        for key in set(new) | set(baseline):
            if new.get(key) != baseline.get(key):          # this caller changed it
                if key in new:
                    current[key] = new[key]
                else:
                    current.pop(key, None)
        return True

    def taking_turns(self) -> contextlib.AbstractContextManager:
        """Held, nobody else reads or writes the monitors (``_admitted``)."""
        return _file_lock(MONITORS_FILE)

    def update_monitor_fields(self, monitor_id: str, decide: Callable[[Monitor], dict[str, Any] | None], *,
                              mirror: bool = True, message: str = "chore: update monitor") -> tuple[Monitor | None, bool]:
        """The JSON store's conditional field update: under one file lock for
        the whole read-modify-write, read the file *now* (strictly — a
        malformed file raises rather than being written over), let ``decide``
        judge this account's record and return the fields to change (None:
        nothing), and write back only those fields of that one record; every
        other record and field stays as the file holds it. A record that is
        gone is never recreated: ``(None, False)``."""
        with _file_lock(MONITORS_FILE):
            items = _read_strict(MONITORS_FILE, list)
            item = next((i for i in items if isinstance(i, dict) and i.get("id") == monitor_id
                         and self._owns(i)), None)
            if item is None:
                return None, False
            try:
                monitor = Monitor.from_dict(item)
            except (KeyError, TypeError, ValueError):
                raise StoreWriteError("that monitor's record is malformed; not changed") from None
            fields = decide(monitor)
            if fields is None:
                return monitor, False
            item.update(fields)
            _write_checked(MONITORS_FILE, items, mirror=self._mirror(mirror), message=message)
            return _remember_stored(monitor, item), True

    def extend_monitor_until(self, monitor_id: str, *, hours: int, seen_until: datetime | None,
                             at: datetime, guard: ExtensionGuard, mirror: bool = True) -> Extension:
        """Change only the extension's fields of one record (locked, fresh)."""
        outcome: list[Extension] = []

        def decide(monitor: Monitor) -> dict[str, Any] | None:
            fields, result = _plan_extension(monitor, hours=hours, seen_until=seen_until, at=at, guard=guard)
            outcome.append(result)
            return fields

        stored, _ = self.update_monitor_fields(monitor_id, decide, mirror=mirror, message="chore: extend monitor")
        return outcome[0] if outcome else Extension("missing")

    def update_monitor_variants(self, monitor_id: str, merge: VariantMerge, *,
                                mirror: bool = True, check: VariantCheck | None = None) -> VariantUpdate:
        """Re-read the file and change only ``movie.variants`` of one record.

        The file is read now, not taken from the tick's copy, so every other
        record and every other field of this one is written back exactly as
        the file holds it at this moment — and ``check`` judges that record,
        not the tick's copy.
        """
        with _file_lock(MONITORS_FILE):
            items = _read_strict(MONITORS_FILE, list)
            item = next((i for i in items if isinstance(i, dict) and i.get("id") == monitor_id
                         and self._owns(i)), None)
            if item is None:
                return VariantUpdate("missing")
            early = _judge(item, monitor_id, check)
            if early is not None:
                return early
            movie = item["movie"]
            current = _as_variants(movie.get("variants"))
            merged = tuple(merge(current))
            if merged == current:
                return VariantUpdate("unchanged", current)
            movie["variants"] = [list(pair) for pair in merged]
            _write_checked(MONITORS_FILE, items, mirror=self._mirror(mirror), message="chore: update monitors")
        return VariantUpdate("updated", merged)

    def delete_monitor(self, monitor_id: str, *, mirror: bool = True) -> None:
        # Clear state while the monitor is still visible to this UID.  Once the
        # monitor is removed, ``load_state`` quite properly cannot establish
        # that the now-orphaned state document belonged to this browser.
        self.clear_monitor_state(monitor_id, mirror=mirror)
        with _file_lock(MONITORS_FILE):
            items = _read_strict(MONITORS_FILE, list)
            keep = [i for i in items if not (isinstance(i, dict) and i.get("id") == monitor_id and self._owns(i))]
            if len(keep) != len(items):
                _write_checked(MONITORS_FILE, keep, mirror=self._mirror(mirror), message="chore: update monitors")

    def delete_all_monitors(self, *, mirror: bool = True) -> int:
        """Every monitor this UID owns, and their state. Refused for the
        ownerless view: "all" would then mean every account's, and no caller
        of this store has that authority. Returns how many went."""
        if self.uid is None:
            raise PermissionError("delete all needs a signed-in account")
        mine = self.load_monitors()
        if not mine:
            return 0
        self.save_state({}, mirror=mirror)          # drops only this UID's entries
        with _file_lock(MONITORS_FILE):             # keeps every other account's, as the file holds them now
            items = _read_strict(MONITORS_FILE, list)
            keep = [i for i in items if isinstance(i, dict) and not self._owns(i)]
            _write_checked(MONITORS_FILE, keep, mirror=self._mirror(mirror), message="chore: update monitors")
        return len(mine)

    def load_state(self) -> dict[str, MonitorState]:
        raw = read_json(STATE_FILE)
        if not isinstance(raw, dict):
            return {}
        owned_ids = {m.id for m in self.load_monitors()} if self.uid else None
        return {k: MonitorState.from_dict(v) for k, v in raw.items()
                if (owned_ids is None or k in owned_ids) and isinstance(v, dict)}

    def save_state(self, state: dict[str, MonitorState], *, mirror: bool = True,
                   only: Iterable[str] | None = None, missing: set[str] | None = None,
                   require: dict[str, Callable[[Monitor | None], str]] | None = None,
                   rejected: dict[str, str] | None = None,
                   expect: set[str] | None = None) -> dict[str, str]:
        """Under one file lock for the whole read-modify-write, so two writers
        take turns. ``expect``: those records are written only if the file
        still holds what each record's ``loaded_as`` says ("changed" if not)."""
        with _file_lock(STATE_FILE):
            refused = self._save_state_locked(state, mirror=mirror, only=only, missing=missing,
                                              require=require, rejected=rejected, expect=expect)
        for monitor_id, ms in state.items():
            if monitor_id not in refused:
                ms.mark_clean()
        return refused

    def _save_state_locked(self, state, *, mirror, only, missing, require, rejected, expect) -> dict[str, str]:
        # ``only`` narrows a Firestore write to named records; this store's
        # file is written whole from ``state`` whatever it names. ``require``
        # (an alert's reservation) is checked against the file as it is now;
        # a refused check writes nothing.
        refused: dict[str, str] = {}
        if expect:
            held_now = _read_strict(STATE_FILE, dict)
            for monitor_id in expect:
                if monitor_id in state and _comparable_state(held_now.get(monitor_id)) != state[monitor_id].loaded_as:
                    refused[monitor_id] = "changed"
            if rejected is not None:
                rejected.update(refused)
        if require:
            for monitor_id, check in require.items():
                reason = check(self.fetch_monitor(monitor_id))
                if reason:
                    refused[monitor_id] = reason
            if missing is not None:
                missing.update(mid for mid, why in refused.items() if why == "missing")
            if rejected is not None:
                rejected.update(refused)
        if refused and only is not None:
            return refused
        if self.uid is None:
            payload = {k: v.to_dict() for k, v in state.items()}
            if refused:
                # A refused record keeps exactly what the file holds for it.
                raw = read_json(STATE_FILE)
                held = raw if isinstance(raw, dict) else {}
                for monitor_id in refused:
                    if monitor_id in held:
                        payload[monitor_id] = held[monitor_id]
                    else:
                        payload.pop(monitor_id, None)
        else:
            raw = read_json(STATE_FILE)
            payload = raw if isinstance(raw, dict) else {}
            owned_ids = {m.id for m in self.load_monitors()}
            payload = {k: v for k, v in payload.items() if k not in owned_ids}
            payload.update({k: v.to_dict() for k, v in state.items() if k in owned_ids})
            for monitor_id in refused:
                if isinstance(raw, dict) and monitor_id in raw:
                    payload[monitor_id] = raw[monitor_id]
                else:
                    payload.pop(monitor_id, None)
        write_json(STATE_FILE, payload, mirror=self._mirror(mirror),
                   message="chore: update monitoring state")
        return refused

    def fetch_monitor(self, monitor_id: str) -> Monitor | None:
        return next((m for m in self.load_monitors() if m.id == monitor_id), None)

    def sweep_orphan_states(self, candidates: list[str]) -> list[str]:
        """The worker's view: drop state entries whose monitor is gone."""
        if self.uid is not None:
            raise PermissionError("the orphan sweep is the worker's")
        existing = {m.id for m in self.load_monitors()}
        with _file_lock(STATE_FILE):
            held = _read_strict(STATE_FILE, dict)
            doomed = [mid for mid in candidates if mid not in existing and mid in held]
            if doomed:
                _write_checked(STATE_FILE, {k: v for k, v in held.items() if k not in doomed},
                               mirror=False, message="chore: update monitoring state")
        return doomed

    @staticmethod
    def _worker_file(name: str):
        # A developer's machine only (the worker refuses this store inside
        # Actions). ``*.local.json`` is git-ignored: never committed, never pushed.
        from config import store as config_store

        return config_store.DATA_DIR / f"worker_runtime.{name}.local.json"

    def load_worker_doc(self, name: str) -> dict[str, Any] | None:
        if self.uid is not None:
            raise PermissionError("worker-only document")
        raw = read_json(self._worker_file(name))
        return raw if isinstance(raw, dict) else None

    def load_worker_doc_strict(self, name: str) -> dict[str, Any] | None:
        """The document, or None when it has never been written. Unlike
        :meth:`load_worker_doc` a damaged file is an error, never "empty":
        the BookMyShow cooldown must not read a corrupt record as "no pause"."""
        if self.uid is not None:
            raise PermissionError("worker-only document")
        import json

        path = self._worker_file(name)
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        raw = json.loads(text)                     # ValueError on a damaged file
        if not isinstance(raw, dict):
            raise ValueError(f"{path.name} is not a JSON object")
        return raw

    def save_worker_doc(self, name: str, fields: dict[str, Any]) -> None:
        if self.uid is not None:
            raise PermissionError("worker-only document")
        import json
        import os
        import tempfile

        from config import filelock, readonly

        path = self._worker_file(name)
        readonly.refuse(path.name)                  # a dry run writes nothing
        path.parent.mkdir(parents=True, exist_ok=True)
        with filelock.locked(path):                 # re-entrant inside update_worker_doc
            # Atomic: a reader sees the old file or the new one, never half of it.
            fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps(fields, indent=2, sort_keys=True))
                os.replace(tmp, path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise

    def update_worker_doc(self, name: str,
                          change: Callable[[dict[str, Any] | None], dict[str, Any] | None]) -> dict[str, Any] | None:
        """Read-modify-write one worker-only document under the file's lock
        (other processes on this machine wait for it): ``change(current)``
        returns the new fields (None: leave it). A damaged file raises.
        Returns the document as stored afterwards."""
        if self.uid is not None:
            raise PermissionError("worker-only document")
        from config import filelock

        path = self._worker_file(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        with filelock.locked(path):
            current = self.load_worker_doc_strict(name)
            new = change(current)
            if new is None:
                return current
            self.save_worker_doc(name, new)
            return new

    def clear_monitor_state(self, monitor_id: str, *, mirror: bool = True) -> None:
        if self.uid is not None and monitor_id not in {m.id for m in self.load_monitors()}:
            return                                  # not this account's
        with _file_lock(STATE_FILE):
            held = _read_strict(STATE_FILE, dict)
            if monitor_id in held:
                _write_checked(STATE_FILE, {k: v for k, v in held.items() if k != monitor_id},
                               mirror=self._mirror(mirror), message="chore: update monitoring state")

    def states_for(self, monitor_ids: list[str]) -> dict[str, MonitorState]:
        wanted = set(monitor_ids)
        return {k: v for k, v in self.load_state().items() if k in wanted}

    def load_history(self) -> list[dict[str, Any]]:
        history = _json_load_history()
        return [item for item in history if isinstance(item, dict) and self._owns(item)]

    def append_history(self, monitor: Monitor, item: dict[str, Any], *, mirror: bool = True) -> None:
        with _file_lock(_HISTORY_FILE):
            self._append_history_locked(monitor, item, mirror=mirror)

    def _append_history_locked(self, monitor: Monitor, item: dict[str, Any], *, mirror: bool) -> None:
        history = _json_load_history()
        # Stamp the owner so the record is visible to exactly that account.
        # The worker (``self.uid is None``) processes every owner's monitors,
        # so it takes the owner from the monitor it is recording for — without
        # this, worker-written history was invisible to the person who owns it.
        owner = self.uid or monitor.owner_uid
        history.insert(0, {**item, "owner_uid": owner} if owner else item)
        _json_save_history(history, mirror=self._mirror(mirror))

    def recent_history_for(self, monitor: Monitor) -> list[dict[str, Any]]:
        return self.load_history()[:8]

    def load_settings(self) -> dict[str, Any]:
        if self.uid is None:
            return _json_load_settings()
        raw = read_json(SETTINGS_FILE)
        users = raw.get("users", {}) if isinstance(raw, dict) else {}
        mine = users.get(self.uid, {}) if isinstance(users, dict) else {}
        return {**DEFAULTS["settings.json"], **(mine if isinstance(mine, dict) else {})}

    def save_settings(self, settings: dict[str, Any], *, mirror: bool = True) -> None:
        if self.uid is None:
            _json_save_settings(settings, mirror=self._mirror(mirror))
            return
        with _file_lock(SETTINGS_FILE):
            raw = read_json(SETTINGS_FILE)
            payload = raw if isinstance(raw, dict) else {}
            users = payload.get("users") if isinstance(payload.get("users"), dict) else {}
            payload = {"users": {**users, self.uid: dict(settings)}}
            _write_checked(SETTINGS_FILE, payload, mirror=self._mirror(mirror), message="chore: update settings")

    def purge_user_data(self, *, mirror: bool = True) -> dict[str, int]:
        """Remove everything this UID owns: monitors, their observed state,
        history and settings. Other owners' records, and the shared catalogue,
        are left exactly as they were."""
        if not self.uid:
            return {"monitors": 0, "history": 0, "settings": 0}
        mine = {m.id for m in self.load_monitors()}

        with _file_lock(MONITORS_FILE):
            raw = _read_strict(MONITORS_FILE, list)
            keep = [i for i in raw if isinstance(i, dict) and not self._owns(i)]
            _write_checked(MONITORS_FILE, keep, mirror=self._mirror(mirror), message="chore: update monitors")

        with _file_lock(STATE_FILE):
            raw_state = _read_strict(STATE_FILE, dict)
            _write_checked(STATE_FILE, {k: v for k, v in raw_state.items() if k not in mine},
                           mirror=self._mirror(mirror), message="chore: update monitoring state")

        with _file_lock(_HISTORY_FILE):
            history = _json_load_history()
            kept_history = [i for i in history if isinstance(i, dict) and not self._owns(i)]
            removed_history = len(history) - len(kept_history)
            _json_save_history(kept_history, mirror=self._mirror(mirror))

        with _file_lock(SETTINGS_FILE):
            raw_settings = read_json(SETTINGS_FILE)
            users = raw_settings.get("users") if isinstance(raw_settings, dict) else None
            had_settings = isinstance(users, dict) and self.uid in users
            if had_settings:
                _write_checked(SETTINGS_FILE, {"users": {k: v for k, v in users.items() if k != self.uid}},
                               mirror=self._mirror(mirror), message="chore: update settings")
        return {"monitors": len(mine), "history": removed_history, "settings": int(had_settings)}


_JSON = _JsonStore()


# ──────────────────────────────────────────────────────────────────────────
# The Firestore store — every record carries owner_uid
# ──────────────────────────────────────────────────────────────────────────
MONITORS, STATES, HISTORY, USERS = "monitors", "monitor_state", "history", "users"
#: The Apps Script engine's (``engine/``, ``monitor.engine``): one revision per
#: account that this application writes, what the engine writes for the pages,
#: and the theatres the administrator adds.
CONFIG_REV, ENGINE_STATUS, ENGINE_CATALOGUE = "config_rev", "engine_status", "engine_catalogue"
ENGINE_EVENTS, ENGINE_OUTBOX, ENGINE_VENUES = "engine_events", "engine_outbox", "engine_venues"
#: Worker-only documents: denied to every client by the rules' final
#: ``match /{document=**}``; only the worker's service account reads them.
WORKER_RUNTIME = "worker_runtime"
HISTORY_LIMIT = 50
#: How far back the app's activity list reads (Firestore). Older entries are
#: kept, just not re-read on every page.
HISTORY_WINDOW = timedelta(days=14)
#: monitor id → owner, remembered from the last load so the worker (which
#: has no UID of its own) can write each state document to its owner.
_owner_of: dict[str, str] = {}


def _retry_transaction(exc: "fs.FirestoreError") -> bool:
    """Whether a failed worker transaction is begun again: a conflict or a
    transient failure — but never ``RESOURCE_EXHAUSTED``. A spent daily
    quota does not come back within the seconds of backoff, and every retry
    is more billed reads; the caller sees the error at once (the worker loop
    then waits, :func:`monitor.worker.run_loop`; the BookMyShow gate fails
    closed)."""
    return (exc.conflict or exc.transient) and exc.reason != "RESOURCE_EXHAUSTED"


class _FirestoreStore:
    """``uid`` set: the signed-in person's store — queries are filtered on
    their UID *and* every document that comes back is re-checked, so even a
    misdeployed rule set could not show one person another's data through
    this code. ``uid`` None: the worker, every owner."""

    name = "firestore"

    def __init__(self, client: fs.FirestoreClient, uid: str | None):
        self.client = client
        self.uid = uid

    # -- helpers ----------------------------------------------------------
    def _mine(self) -> dict[str, Any] | None:
        return {fs.OWNER: self.uid} if self.uid else None

    def _owned(self, doc: dict[str, Any]) -> bool:
        return self.uid is None or doc.get(fs.OWNER) == self.uid

    def _news(self, *monitors: Monitor) -> list[tuple[str, str, dict[str, Any], str]]:
        """What tells the engine, in the same commit, that one of its monitors
        changed: this account's revision, stamped with Firestore's own time.
        Nothing for the worker's monitors, and nothing from the worker."""
        if not self.uid or not any(m.on_engine for m in monitors):
            return []
        return [(CONFIG_REV, self.uid, {fs.OWNER: self.uid}, "at")]

    def _stamp(self, monitor: Monitor) -> str:
        """The owner a monitor is written under. A person can only ever
        write their own; the worker keeps whatever owner a monitor has."""
        if self.uid:
            if monitor.owner_uid and monitor.owner_uid != self.uid:
                raise PermissionError("a monitor cannot be written under another account")
            monitor.owner_uid = self.uid
        return monitor.owner_uid

    # -- monitors ---------------------------------------------------------
    def load_monitors(self) -> list[Monitor]:
        return self._monitors(self._mine())

    def load_monitors_for_checking(self) -> list[Monitor]:
        """Only the documents whose ``status`` is ``ACTIVE``.

        The worker reads monitors twice a tick, every thirty seconds, for as
        long as anything is being watched — and until now that read returned
        every monitor anyone had ever created, STOPPED and EXPIRED ones
        included, forever. Each of those was a billed document read that the
        tick then threw away. Filtering on the stored status is a single-field
        equality Firestore indexes on its own, so no index has to be created.

        The filter is on the stored *field*, not on ``is_running()``: a monitor
        past its end time is still ``ACTIVE`` in the store until a tick flips
        it, and it has to be read for that flip to happen. ``expire_due_monitors``
        therefore sees exactly what it saw before.

        With a UID the owner filter stays in place as well, so the query is
        one the rules would accept from a signed-in person too — though the
        app never calls this: My Monitors and History still show everything.
        """
        return self._monitors({**(self._mine() or {}), "status": MonitorStatus.ACTIVE.value})

    def count_monitors(self, *, active: bool = False) -> int:
        """How many monitors are stored (``active``: how many are ACTIVE).
        One billed read, whatever the answer; no document is returned."""
        only = {"status": MonitorStatus.ACTIVE.value} if active else {}
        return self.client.count(MONITORS, equals={**(self._mine() or {}), **only})

    def active_unchanged(self, monitors: list[Monitor]) -> bool:
        """Are ``monitors`` still exactly the ACTIVE ones, each as it was read?

        Two counts, no document (one more per further 20 monitors): how many of them are ACTIVE with the end
        time, interval and "check now" request they had, and how many are
        ACTIVE in all. Both match only when none was stopped, deleted or
        changed and none was started, so one stopped and another started
        between two looks is seen although the total is the same.
        """
        held = []
        for m in monitors:
            doc = m.to_dict()
            held.append({"id": m.id, "status": MonitorStatus.ACTIVE.value,
                         **{key: doc[key] for key in self.APP_CHANGES}})
        step = min(self.client.MAX_ALTERNATIVES, self.client.MAX_FILTERS // (2 + len(self.APP_CHANGES)))
        for start in range(0, len(held), step):
            chunk = held[start:start + step]
            if self.client.count(MONITORS, any_of=chunk) != len(chunk):
                return False
        return self.count_monitors(active=True) == len(held)

    #: What the app can change on a monitor that stays ACTIVE.
    APP_CHANGES = ("monitor_until", "interval_minutes", "first_check_requested_at")

    def _monitors(self, equals: dict[str, Any] | None) -> list[Monitor]:
        monitors: list[Monitor] = []
        for doc_id, doc in self.client.query(MONITORS, equals=equals).items():
            if not self._owned(doc):
                continue
            if self.uid is None:
                # The worker reads every owner's documents with a credential
                # that bypasses the rules. A document carrying a field this
                # application never writes did not come from it: skip it
                # whole rather than guess which parts to trust.
                extra = policy.unknown_fields(doc)
                if extra:
                    # Counted, not named: the names are the writer's text and
                    # this log is public.
                    print(f"[state] skipping monitor {doc_id[:8]}: {len(extra)} field(s) "
                          "the application never writes", flush=True)
                    continue
                if doc.get("engine"):
                    continue                              # the engine's to check, not the worker's
            try:
                monitor = Monitor.from_dict({**doc, "id": doc_id})
            except (KeyError, TypeError, ValueError) as exc:
                print(f"[state] skipping unreadable monitor {doc_id}: {exc}")
                continue
            _owner_of[monitor.id] = monitor.owner_uid
            monitors.append(monitor)
        monitors.sort(key=lambda m: m.created_at, reverse=True)
        return monitors

    def save_monitors(self, monitors: list[Monitor], *, mirror: bool = True,
                      changed: list[Monitor] | None = None) -> None:
        writes = []
        for monitor in (monitors if changed is None else changed):
            owner = self._stamp(monitor)
            _owner_of[monitor.id] = owner
            writes.append((MONITORS, monitor.id, monitor.to_dict()))
        news = self._news(*(monitors if changed is None else changed))
        self.client.commit(writes, *([news] if news else []))

    #: Conflicting writers re-read and retry this many times before the
    #: update is reported as failed (and retried on a later tick).
    VARIANT_UPDATE_ATTEMPTS = 3

    #: Conflicting writers re-read and decide again this many times.
    EXTEND_ATTEMPTS = 3

    def taking_turns(self) -> contextlib.AbstractContextManager:
        """Nothing to hold here: a signed-in account has no lock on Firestore.
        ``_admitted`` therefore looks again after it has written."""
        return contextlib.nullcontext()

    def update_monitor_fields(self, monitor_id: str, decide: Callable[[Monitor], dict[str, Any] | None], *,
                              mirror: bool = True, message: str = "") -> tuple[Monitor | None, bool]:
        """The same contract as the JSON store's: ``decide`` judges the record
        as it is stored now and names the fields to write; only those are
        written, on the version that was judged."""
        for attempt in range(1, self.EXTEND_ATTEMPTS + 1):
            try:
                doc, version = self.client.get_versioned(MONITORS, monitor_id)
            except fs.FirestoreError as exc:
                if self.uid is not None and exc.status == 403:
                    return None, False          # to an account "gone" and "not yours" are one answer
                raise
            if doc is None or not self._owned(doc):
                return None, False
            monitor = Monitor.from_dict({**doc, "id": monitor_id})
            fields = decide(monitor)
            if fields is None:
                return monitor, False
            try:
                self.client.update_fields(MONITORS, monitor_id, fields, mask=list(fields), update_time=version,
                                          stamps=self._news(monitor))
            except fs.FirestoreError as exc:
                if not exc.conflict:
                    raise
                print(f"[state] a monitor changed while it was being saved ({exc.reason}); reading it again "
                      f"({attempt}/{self.EXTEND_ATTEMPTS})", flush=True)
                continue
            return Monitor.from_dict({**doc, **fields, "id": monitor_id}), True
        raise fs.FirestoreError("a monitor kept changing while it was being saved", 409, "ABORTED")

    #: The only fields a retry request writes (``record_retry``).
    RETRY_FIELDS = ("first_check_requested_at", "problem")

    def update_retry_fields(self, monitor_id: str, apply: Callable[[Monitor], None]) -> Monitor | None:
        """Write only :data:`RETRY_FIELDS`, on the version just read.

        The app's retry used to save the card's copy of the whole monitor: an
        extension, a stop or a sibling event stored since the page was drawn
        was undone, and a monitor deleted meanwhile was recreated. Here the
        document is re-read with its version, ``apply`` changes the retry
        fields of that fresh record, and only those are written, conditioned
        on that version (a conflict is read and decided again). A monitor
        that is gone, or not this account's, is left alone (None).
        """
        for attempt in range(1, self.EXTEND_ATTEMPTS + 1):
            doc, version = self.client.get_versioned(MONITORS, monitor_id)
            if doc is None or not self._owned(doc):
                return None
            try:
                monitor = Monitor.from_dict({**doc, "id": monitor_id})
            except (KeyError, TypeError, ValueError):
                return None
            apply(monitor)
            data = monitor.to_dict()
            fields = {key: data.get(key) for key in self.RETRY_FIELDS}
            try:
                self.client.update_fields(MONITORS, monitor_id, fields, mask=list(fields), update_time=version,
                                          stamps=self._news(monitor))
            except fs.FirestoreError as exc:
                if not exc.conflict:
                    raise
                print(f"[state] a monitor changed while its retry was recorded ({exc.reason}); reading it "
                      f"again ({attempt}/{self.EXTEND_ATTEMPTS})", flush=True)
                continue
            return monitor
        raise fs.FirestoreError("a monitor kept changing while its retry was recorded", 409, "ABORTED")

    #: The only fields a stop or an expiry writes (Firestore's rules allow a
    #: stop or expiry to change exactly these: ``isStopOrExpiry``).
    FINISH_FIELDS = ("status", "stopped_at", "stopped_reason")

    def finish_monitor(self, monitor_id: str, *, at: datetime, expired: bool) -> tuple[Monitor | None, bool]:
        """Stop or expire one monitor, judged on the record as stored *now*.

        The old way wrote the whole document from the caller's copy — for the
        worker, the copy it read at the start of its tick. An extension made
        in the app in between (now possible before expiry) was then undone:
        the stale copy put back the old end time with status EXPIRED. And a
        sibling event the worker stored in between was lost the same way.

        Here the document is re-read with its version; an expiry is written
        only if the stored record is still running and past its end; and only
        :data:`FINISH_FIELDS` are written, conditioned on that version. A
        conflicting write meanwhile is re-read and decided again.
        Returns ``(record as stored, whether this call changed it)``.
        """
        for attempt in range(1, self.EXTEND_ATTEMPTS + 1):
            doc, version = self.client.get_versioned(MONITORS, monitor_id)
            if doc is None or not self._owned(doc):
                return None, False
            try:
                monitor = Monitor.from_dict({**doc, "id": monitor_id})
            except (KeyError, TypeError, ValueError):
                return None, False
            if not monitor.status.is_running or (expired and not monitor.is_expired(at)):
                # Already finished, or extended since the caller's read.
                return monitor, False
            if expired:
                monitor.expire(at)
            else:
                monitor.stop(at)
            data = monitor.to_dict()
            fields = {key: data.get(key) for key in self.FINISH_FIELDS}
            try:
                self.client.update_fields(MONITORS, monitor_id, fields, mask=list(fields), update_time=version,
                                          stamps=self._news(monitor))
            except fs.FirestoreError as exc:
                if not exc.conflict:
                    raise
                print(f"[state] a monitor changed while it was being "
                      f"{'expired' if expired else 'stopped'} ({exc.reason}); reading it again "
                      f"({attempt}/{self.EXTEND_ATTEMPTS})", flush=True)
                continue
            return monitor, True
        raise fs.FirestoreError("a monitor kept changing while it was being finished", 409, "ABORTED")

    def extend_monitor_until(self, monitor_id: str, *, hours: int, seen_until: datetime | None,
                             at: datetime, guard: ExtensionGuard, mirror: bool = True) -> Extension:
        """Extend one monitor without touching anything else about it.

        The document is read now with its version; only the extension's
        fields are written (an update mask: targets, dates, recipient,
        discovered events and the rest keep what the store holds, whatever
        the page's copy says); and the write is conditioned on that version,
        so a change made meanwhile — the worker storing a sibling event,
        another tab extending — makes Firestore refuse it, and it is decided
        again from a fresh read. A repeat of a confirmation already applied
        then finds a different end time and writes nothing (``"changed"``).
        """
        for attempt in range(1, self.EXTEND_ATTEMPTS + 1):
            try:
                doc, version = self.client.get_versioned(MONITORS, monitor_id)
            except fs.FirestoreError as exc:
                if self.uid is not None and exc.status == 403:
                    return Extension("missing")     # to an account "gone" and "not yours" are one answer
                raise
            if doc is None or not self._owned(doc):
                return Extension("missing")
            monitor = Monitor.from_dict({**doc, "id": monitor_id})
            fields, result = _plan_extension(monitor, hours=hours, seen_until=seen_until, at=at, guard=guard)
            if fields is None:
                return result
            try:
                self.client.update_fields(MONITORS, monitor_id, fields, mask=list(fields), update_time=version,
                                          stamps=self._news(monitor))
            except fs.FirestoreError as exc:
                if not exc.conflict:
                    raise
                print(f"[state] a monitor changed while it was being extended ({exc.reason}); "
                      f"reading it again ({attempt}/{self.EXTEND_ATTEMPTS})", flush=True)
                continue
            return result
        raise fs.FirestoreError("a monitor kept changing while it was being extended", 409, "ABORTED")

    def update_monitor_variants(self, monitor_id: str, merge: VariantMerge, *,
                                mirror: bool = True, check: VariantCheck | None = None) -> VariantUpdate:
        """Change only ``movie.variants`` of one monitor document, safely.

        :meth:`save_monitors` writes a whole document from the caller's copy,
        which for the worker is the copy it read at the start of the tick. A
        sibling discovered mid-tick used to be saved that way, so a stop, an
        expiry change or a deletion made in the app in between was undone:
        the stale copy put the old status and end date back, and recreated a
        deleted document. This write cannot do any of that:

        * the document is read again *now*, with its version (``updateTime``);
        * only the field path ``movie.variants`` is written (an update mask),
          so status, ``monitor_until``, targets, owner, address and every
          other field keep whatever the store holds;
        * the write carries the version it was based on as a precondition,
          so a change or a deletion made between this read and this write
          makes Firestore refuse it — and a refused write creates nothing.

        Every read — the first and each re-read after a conflict — is judged
        afresh: a document that is gone, no longer ACTIVE, carries fields this
        application never writes, or that ``check`` refuses (expired since,
        or no longer the watch the discovery was made for) is left untouched
        and reported. A change computed for one definition is therefore never
        applied to another under the same ID, and because the write is
        conditioned on the version that was judged, what was judged is
        exactly what the write lands on.

        A refusal (:attr:`config.firestore.FirestoreError.conflict`) is
        answered by reading again and deciding again, up to
        :data:`VARIANT_UPDATE_ATTEMPTS` times. Any other failure is raised.
        """
        for attempt in range(1, self.VARIANT_UPDATE_ATTEMPTS + 1):
            doc, version = self.client.get_versioned(MONITORS, monitor_id)
            if doc is None or not self._owned(doc):
                return VariantUpdate("missing")
            early = _judge(doc, monitor_id, check)
            if early is not None:
                return early
            current = _as_variants(doc["movie"].get("variants"))
            merged = tuple(merge(current))
            if merged == current:
                return VariantUpdate("unchanged", current)
            try:
                self.client.update_fields(
                    MONITORS, monitor_id,
                    {"movie": {"variants": [list(pair) for pair in merged]}},
                    mask=["movie.variants"], update_time=version,
                )
            except fs.FirestoreError as exc:
                if not exc.conflict:
                    raise
                print(f"[state] a monitor changed while its events were being saved "
                      f"({exc.reason}); reading it again ({attempt}/{self.VARIANT_UPDATE_ATTEMPTS})",
                      flush=True)
                continue
            return VariantUpdate("updated", merged)
        raise fs.FirestoreError(
            "a monitor kept changing while its events were being saved", 409, "ABORTED")

    def delete_monitor(self, monitor_id: str, *, mirror: bool = True) -> None:
        # A direct document read of somebody else's monitor is rightly denied
        # by Firestore before we can inspect ``owner_uid``.  From the UI this
        # is indistinguishable from an id that does not exist in this user's
        # collection, so make deletion the same harmless no-op as stop/extend
        # instead of surfacing a permission error.
        try:
            doc = self.client.get(MONITORS, monitor_id, absent_if_denied=self.uid is not None)
            if doc is None:
                # Already deleted (an earlier Delete whose state sweep failed,
                # or another tab): deleting again retries that cleanup. The
                # rules only let this account remove its *own* state record.
                self._sweep_states([monitor_id])
                return
            if not self._owned(doc):
                return
            writes: list[tuple[str, str, dict[str, Any] | None]] = [(MONITORS, monitor_id, None)]
            # Only delete the state document if there *is* one. ``allow
            # delete: if ownsExisting()`` reads the existing document, so
            # deleting one that was never written is refused — and a commit is
            # atomic, which would take the monitor's own deletion down with
            # it. A monitor stopped before its first check ever landed has no
            # state document, and that is exactly when people delete one.
            if self.client.get(STATES, monitor_id, absent_if_denied=self.uid is not None) is not None:
                writes.append((STATES, monitor_id, None))
            news = self._news(Monitor.from_dict({**doc, "id": monitor_id})) if doc.get("engine") else []
            self.client.commit(writes, *([news] if news else []))
        except fs.FirestoreError as exc:
            if self.uid is not None and exc.status in (401, 403):
                return
            raise
        self._sweep_states([monitor_id])
        _owner_of.pop(monitor_id, None)

    def _sweep_states(self, monitor_ids: list[str]) -> None:
        """Delete any state document of these (just deleted) monitors that
        exists *now*.

        The check above ran before the delete committed: the worker could
        have written the first state record in between (its write proves the
        monitor exists inside its own transaction, so it lands either before
        the monitor's deletion or not at all). After the deletion has
        committed no new record can be created, so one more look closes the
        window. Best effort and quiet: the monitor itself is gone either way."""
        for monitor_id in monitor_ids:
            try:
                if self.client.get(STATES, monitor_id, absent_if_denied=self.uid is not None) is not None:
                    self.client.commit([(STATES, monitor_id, None)])
            except fs.FirestoreError:
                print("[state] a deleted monitor's state document could not be swept now; it is never "
                      "written again (the monitor is gone), and deleting again or the worker's orphan "
                      "sweep removes it", flush=True)

    def delete_all_monitors(self, *, mirror: bool = True) -> int:
        """Every monitor this UID owns, with its state document, in one
        atomic commit. Both collections are queried on ``owner_uid`` and every
        document re-checked, so nothing of anybody else's is in the batch. A
        state document is deleted only when it exists: the rules read the
        existing document to allow the delete, and one write refused would
        take the whole commit down with it. History is kept — it is the
        record of what happened, exactly as a single Delete leaves it."""
        if not self.uid:
            raise PermissionError("delete all needs a signed-in account")
        found = {doc_id: doc for doc_id, doc in self.client.query(MONITORS, equals=self._mine()).items()
                 if self._owned(doc)}
        monitors = list(found)
        if not monitors:
            return 0
        states = {doc_id for doc_id, doc in self.client.query(STATES, equals=self._mine()).items()
                  if self._owned(doc)}
        writes: list[tuple[str, str, dict[str, Any] | None]] = []
        for monitor_id in monitors:
            writes.append((MONITORS, monitor_id, None))
            if monitor_id in states:
                writes.append((STATES, monitor_id, None))
        news = [(CONFIG_REV, self.uid, {fs.OWNER: self.uid}, "at")] if any(d.get("engine") for d in found.values()) else []
        self.client.commit(writes, *([news] if news else []))
        self._sweep_states([m for m in monitors if m not in states])
        for monitor_id in monitors:
            _owner_of.pop(monitor_id, None)
        return len(monitors)

    # -- observed state ---------------------------------------------------
    def load_state(self) -> dict[str, MonitorState]:
        out: dict[str, MonitorState] = {}
        for doc_id, doc in self.client.query(STATES, equals=self._mine()).items():
            if self._owned(doc):
                out[doc_id] = MonitorState.from_dict(doc)
                # Remember the owner this document already carries. The worker
                # writes the whole state back each dirty tick, and for a
                # monitor it did not load this tick — a stopped one, now that
                # it reads only ACTIVE monitors — ``save_state`` would
                # otherwise fetch this very document again just to read this
                # field. The monitor's own record, when loaded, still wins.
                if doc.get(fs.OWNER):
                    _owner_of.setdefault(doc_id, str(doc[fs.OWNER]))
        return out

    def save_state(self, state: dict[str, MonitorState], *, mirror: bool = True,
                   only: Iterable[str] | None = None, missing: set[str] | None = None,
                   require: dict[str, "Callable[[Monitor | None], str]"] | None = None,
                   rejected: dict[str, str] | None = None,
                   expect: set[str] | None = None) -> dict[str, str]:
        """Write the records that changed since they were read — and only
        those. A tick that checked one monitor used to rewrite every state
        document it had loaded, finished monitors' included: a document
        write each, for records that were byte-for-byte what the store
        already held. A record never loaded (a first check) is always
        written; a record loaded and untouched is not. Nothing about *what*
        is written changes, and the JSON store still writes its file whole.

        ``only`` names the records to consider at all: the worker saves one
        monitor's record the moment its alert has gone out, without also
        writing the still-blank records of monitors it has yet to reach.
        """
        wanted = None if only is None else set(only)
        dirty = [(monitor_id, ms) for monitor_id, ms in state.items()
                 if ms.is_dirty() and (wanted is None or monitor_id in wanted)]
        if self.uid is None:
            return self._save_state_guarded(dirty, missing=missing, require=require, rejected=rejected,
                                            expect=expect)
        writes = []
        for monitor_id, ms in dirty:
            owner = self.uid or _owner_of.get(monitor_id, "")
            if not owner:
                existing = self.client.get(STATES, monitor_id) or self.client.get(MONITORS, monitor_id) or {}
                owner = str(existing.get(fs.OWNER, ""))
            writes.append((STATES, monitor_id, {**ms.to_dict(), fs.OWNER: owner}))
        if not writes:
            return {}
        self.client.commit(writes)
        for _, ms in dirty:
            ms.mark_clean()
        return {}

    #: A refused (contended) state transaction is begun again this many times.
    STATE_SAVE_ATTEMPTS = 3

    def _save_state_guarded(self, dirty: list[tuple[str, MonitorState]], *,
                            missing: set[str] | None = None,
                            require: dict[str, Callable[[Monitor | None], str]] | None = None,
                            rejected: dict[str, str] | None = None,
                            expect: set[str] | None = None) -> dict[str, str]:
        """The worker's state save: a record is written only together with
        proof, inside one read-write transaction, that its monitor exists —
        and, for a record in ``require`` (an alert's reservation), that the
        monitor as stored right now still passes that check (running, the
        same watch). Firestore refuses the commit (ABORTED) if any monitor it
        read changes or is deleted before it lands, and the transaction is
        begun again.

        Returns ``{monitor_id: reason}`` for every record *not* written:
        ``"missing"`` (the monitor is gone — never recreated, however stale
        the caller's copy) or the check's reason. Monitors found missing are
        also added to ``missing`` *as soon as they are read*, before the
        commit — so a commit that then fails (a terminal 503 on a live
        sibling's record) still tells the caller which monitors are gone.
        The owner written is the monitor document's own.
        """
        if not dirty:
            return {}
        ids = [monitor_id for monitor_id, _ in dirty]
        refused: dict[str, str] = {}
        for attempt in range(1, self.STATE_SAVE_ATTEMPTS + 1):
            tx = self.client.begin_transaction()
            try:
                found = self.client.get_many_in(tx, MONITORS, ids)
                for mid, _ms in dirty:
                    if mid in refused:
                        continue
                    doc = found.get(mid)
                    if doc is None:
                        refused[mid] = "missing"
                        continue
                    check = (require or {}).get(mid)
                    if check is not None:
                        reason = check(_stored_monitor(mid, doc))
                        if reason:
                            refused[mid] = reason
                # An alert's own writes are a compare-and-set on the state
                # document: read here, in this transaction, and written only
                # if it is still what this worker loaded. A concurrent writer
                # either changed it already ("changed") or makes Firestore
                # abort this commit, and the retry reads it changed.
                compare = [mid for mid, _ms in dirty if expect and mid in expect and mid not in refused]
                if compare:
                    held = self.client.get_many_in(tx, STATES, compare)
                    loaded = dict(dirty)
                    for mid in compare:
                        if _comparable_state(held.get(mid)) != loaded[mid].loaded_as:
                            refused[mid] = "changed"
                if missing is not None:
                    missing.update(mid for mid, why in refused.items() if why == "missing")
                if rejected is not None:
                    rejected.update(refused)
                alive = [(mid, ms) for mid, ms in dirty if mid not in refused]
                writes = [(STATES, mid, {**ms.to_dict(), fs.OWNER: str(found[mid].get(fs.OWNER, ""))})
                          for mid, ms in alive]
                if writes:
                    self.client.commit_in(tx, writes)
                else:
                    self.client.rollback(tx)
            except fs.FirestoreError as exc:
                self.client.rollback(tx)
                if attempt < self.STATE_SAVE_ATTEMPTS and _retry_transaction(exc):
                    fs._sleep(fs.backoff_delay(attempt))
                    continue
                raise
            for _, ms in alive:
                ms.mark_clean()
            if refused:
                print(f"[state] {len(refused)} state record(s) not written: "
                      + ", ".join(sorted(set(refused.values()))), flush=True)
            return refused
        raise AssertionError("unreachable")  # pragma: no cover

    #: Monitors proven absent per orphan-sweep transaction.
    ORPHAN_SWEEP_BATCH = 100

    def sweep_orphan_states(self, candidates: list[str]) -> list[str]:
        """Delete the state documents among ``candidates`` whose monitor
        document does not exist — each proven absent *in the same read-write
        transaction* that deletes its state, so a monitor (re)written
        meanwhile aborts the commit instead of losing its state. Worker only.
        Returns the IDs whose state was deleted; raises when the store fails."""
        if self.uid is not None:
            raise PermissionError("the orphan sweep is the worker's")
        swept: list[str] = []
        ids = list(dict.fromkeys(candidates))
        for start in range(0, len(ids), self.ORPHAN_SWEEP_BATCH):
            chunk = ids[start:start + self.ORPHAN_SWEEP_BATCH]
            for attempt in range(1, self.STATE_SAVE_ATTEMPTS + 1):
                tx = self.client.begin_transaction()
                try:
                    monitors = self.client.get_many_in(tx, MONITORS, chunk)
                    absent = [mid for mid in chunk if monitors.get(mid) is None]
                    states = self.client.get_many_in(tx, STATES, absent) if absent else {}
                    doomed = [mid for mid in absent if states.get(mid) is not None]
                    if doomed:
                        self.client.commit_in(tx, [(STATES, mid, None) for mid in doomed])
                    else:
                        self.client.rollback(tx)
                except fs.FirestoreError as exc:
                    self.client.rollback(tx)
                    if attempt < self.STATE_SAVE_ATTEMPTS and _retry_transaction(exc):
                        fs._sleep(fs.backoff_delay(attempt))
                        continue
                    raise
                swept.extend(doomed)
                for mid in doomed:
                    _owner_of.pop(mid, None)
                break
        return swept

    def fetch_monitor(self, monitor_id: str) -> Monitor | None:
        """The monitor as the store holds it right now — None when it is
        gone, not this store's to see, or not a document this application
        wrote. Never cached."""
        doc = self.client.get(MONITORS, monitor_id)
        if doc is None or not self._owned(doc):
            return None
        if self.uid is None and policy.unknown_fields(doc):
            return None
        return Monitor.from_dict({**doc, "id": monitor_id})

    def load_worker_doc(self, name: str) -> dict[str, Any] | None:
        """A worker-only document (``worker_runtime/<name>``). The rules deny
        every client; only the worker's service account reaches it."""
        if self.uid is not None:
            raise PermissionError("worker-only document")
        return self.client.get(WORKER_RUNTIME, name)

    def save_worker_doc(self, name: str, fields: dict[str, Any]) -> None:
        if self.uid is not None:
            raise PermissionError("worker-only document")
        self.client.set(WORKER_RUNTIME, name, fields)

    def load_worker_doc_strict(self, name: str) -> dict[str, Any] | None:
        """As :meth:`load_worker_doc`: a Firestore read either answers (the
        document, or None if it was never written) or raises."""
        return self.load_worker_doc(name)

    #: A contended worker-document transaction is begun again this many times.
    WORKER_DOC_ATTEMPTS = 4

    def update_worker_doc(self, name: str,
                          change: Callable[[dict[str, Any] | None], dict[str, Any] | None]) -> dict[str, Any] | None:
        """Read-modify-write one worker-only document in a Firestore
        read-write transaction: ``change(current)`` returns the new fields
        (None: leave it). Firestore aborts the commit if anyone wrote the
        document after it was read, and the change is re-applied to what
        they wrote — so two workers can never overwrite each other's view.
        Raises when the store cannot be read or written (the caller decides
        what that means; the BookMyShow gate fails closed)."""
        if self.uid is not None:
            raise PermissionError("worker-only document")
        for attempt in range(1, self.WORKER_DOC_ATTEMPTS + 1):
            tx = self.client.begin_transaction()
            try:
                current = self.client.get_many_in(tx, WORKER_RUNTIME, [name]).get(name)
                new = change(current)
                if new is None:
                    self.client.rollback(tx)
                    return current
                self.client.commit_in(tx, [(WORKER_RUNTIME, name, new)])
                return new
            except fs.FirestoreError as exc:
                self.client.rollback(tx)
                if attempt < self.WORKER_DOC_ATTEMPTS and _retry_transaction(exc):
                    fs._sleep(fs.backoff_delay(attempt))
                    continue
                raise
            except BaseException:
                # ``change`` itself raised. Not rolled back, the transaction
                # would keep its lock and block whoever writes here next.
                self.client.rollback(tx)
                raise
        raise AssertionError("unreachable")  # pragma: no cover

    def clear_monitor_state(self, monitor_id: str, *, mirror: bool = True) -> None:
        # Absent and not-ours are one answer here (see ``states_for``), and
        # both mean there is nothing of this person's to clear.
        doc = self.client.get(STATES, monitor_id, absent_if_denied=self.uid is not None)
        if doc is not None and self._owned(doc):
            self.client.delete(STATES, monitor_id)

    def states_for(self, monitor_ids: list[str]) -> dict[str, MonitorState]:
        """The observed state of named monitors, one document read each.

        A direct read rather than the collection query :meth:`load_state`
        makes, because the caller is the live status panel showing one
        monitor: it wants that monitor's document and nothing else.
        Ownership is re-checked here as everywhere, and a document belonging
        to somebody else is refused by the rules before we ever see it —
        which from here is indistinguishable from one that does not exist,
        and is treated the same way.

        So is a document that has *never been written*, and that is the common
        case rather than the odd one: between saving a monitor and its first
        check landing, this panel ticks every thirty seconds against a
        document id that has nothing behind it yet. ``allow read: if
        ownsExisting()`` dereferences ``resource.data`` on a null ``resource``
        and Firestore answers 403, not 404 — hence ``absent_if_denied``, which
        is the client saying it knows that and means None either way. Without
        it every one of those ticks logged a permission error against the
        owner's own monitor.
        """
        out: dict[str, MonitorState] = {}
        for monitor_id in monitor_ids:
            try:
                doc = self.client.get(STATES, monitor_id, absent_if_denied=self.uid is not None)
            except fs.FirestoreError as exc:
                # 403 is folded into "absent" above; this is a token that has
                # stopped being accepted, which the next full rerun re-reads.
                if self.uid is not None and exc.status == 401:
                    continue
                raise
            if doc is not None and self._owned(doc):
                out[monitor_id] = MonitorState.from_dict(doc)
        return out

    # -- history ----------------------------------------------------------
    def _history_docs(self, owner: str | None, *, since: timedelta | None = None,
                      limit: int = 0) -> list[dict[str, Any]]:
        """The owner's history, newest first. With ``since``, only entries
        whose id (it starts with the entry's own timestamp, ``append_history``)
        is that recent: every document a query returns is a billed read, and
        reading all of an account's history on every page and every write
        spent Firestore's free daily quota (15 Dec 2026)."""
        equals = {fs.OWNER: owner} if owner else None
        id_from = ""
        if since is not None:
            id_from = (now_ist() - since).strftime("%Y%m%dT%H%M%S")
        try:
            rows = self.client.query(HISTORY, equals=equals, id_from=id_from,
                                     limit=limit, newest_first=bool(limit))
        except fs.FirestoreError as exc:
            if not id_from or exc.reason != "FAILED_PRECONDITION":
                raise
            # A descending query can require an index that the range alone
            # does not. Keep the time bound if possible before falling back.
            try:
                rows = self.client.query(HISTORY, equals=equals, id_from=id_from)
            except fs.FirestoreError as range_exc:
                if range_exc.reason != "FAILED_PRECONDITION":
                    raise
                print("[state] history range needs an index; reading the whole history", flush=True)
                rows = self.client.query(HISTORY, equals=equals)
        docs = [d for d in rows.values() if self._owned(d)]
        docs.sort(key=lambda d: str(d.get("at", "")), reverse=True)
        return docs

    def load_history(self) -> list[dict[str, Any]]:
        return self._history_docs(self.uid, since=HISTORY_WINDOW, limit=HISTORY_LIMIT)[:HISTORY_LIMIT]

    def recent_history_for(self, monitor: Monitor) -> list[dict[str, Any]]:
        # record_history de-duplicates within one hour: two is plenty.
        return self._history_docs(self.uid or monitor.owner_uid or None,
                                  since=timedelta(hours=2), limit=8)[:8]

    def append_history(self, monitor: Monitor, item: dict[str, Any], *, mirror: bool = True) -> None:
        owner = self.uid or monitor.owner_uid
        if not owner:
            print(f"[state] history for {monitor.id[:8]} has no owner; not written", flush=True)
            return
        stamp = str(item.get("at", "")).replace(":", "").replace("-", "")[:15] or "0"
        self.client.set(HISTORY, f"{stamp}-{monitor.id[:8]}-{secrets.token_hex(3)}",
                        {**item, fs.OWNER: owner})

    # -- settings (users/{uid}) -------------------------------------------
    def load_settings(self) -> dict[str, Any]:
        if not self.uid:
            return dict(DEFAULTS["settings.json"])
        doc = self.client.get(USERS, self.uid) or {}
        return {**DEFAULTS["settings.json"], **{k: v for k, v in doc.items() if k != fs.OWNER}}

    def save_settings(self, settings: dict[str, Any], *, mirror: bool = True) -> None:
        if not self.uid:
            return
        self.client.set(USERS, self.uid, {**settings, fs.OWNER: self.uid})

    def purge_user_data(self, *, mirror: bool = True) -> dict[str, int]:
        """Delete every document this UID owns — monitors, their state, history
        and the user record. Each is re-checked against the owner before it is
        deleted, so nothing belonging to anybody else can be caught up in it.
        The shared catalogue lives outside these collections and is untouched."""
        if not self.uid:
            return {"monitors": 0, "history": 0, "settings": 0}
        writes: list[tuple[str, str, dict[str, Any] | None]] = []
        monitors = 0
        for collection in (MONITORS, STATES):
            for doc_id, doc in self.client.query(collection, equals=self._mine()).items():
                if self._owned(doc):
                    writes.append((collection, doc_id, None))
                    monitors += int(collection == MONITORS)
                    _owner_of.pop(doc_id, None)
        history = 0
        for doc_id, doc in self.client.query(HISTORY, equals=self._mine()).items():
            if self._owned(doc):
                writes.append((HISTORY, doc_id, None))
                history += 1
        for collection in (ENGINE_EVENTS, ENGINE_OUTBOX, CONFIG_REV):
            try:
                mine = self.client.query(collection, equals=self._mine())
            except fs.FirestoreError as exc:
                if exc.status != 403:                      # rules from before the engine: nothing is there
                    raise
                continue
            writes += [(collection, doc_id, None) for doc_id, doc in mine.items() if self._owned(doc)]
        writes.append((USERS, self.uid, None))
        self.client.commit(writes)
        return {"monitors": monitors, "history": history, "settings": 1}

    # -- the engine's (read by the pages) ---------------------------------
    def load_engine_status(self) -> dict[str, Any] | None:
        return self.client.get(ENGINE_STATUS, "main", absent_if_denied=self.uid is not None)

    def load_engine_catalogue(self) -> dict[str, dict[str, Any]]:
        return self.client.query(ENGINE_CATALOGUE, limit=100)

    def load_open_mail(self) -> list[dict[str, Any]]:
        """This account's alert emails that are not settled yet."""
        return [d for d in self.client.query(ENGINE_OUTBOX, equals={**(self._mine() or {}), "open": True}, limit=20).values()
                if self._owned(d)]

    def load_engine_venues(self) -> dict[str, dict[str, Any]]:
        return self.client.query(ENGINE_VENUES, limit=100)

    def save_engine_venue(self, code: str, fields: dict[str, Any]) -> None:
        self.client.commit([(ENGINE_VENUES, code, {**fields, fs.OWNER: self.uid})],
                           [(CONFIG_REV, self.uid, {fs.OWNER: self.uid}, "at")])


def _local_engine_file(name: str) -> Any:
    """The engine's records on a developer's machine: a file of the local data
    folder, when somebody put one there. There is no engine for JSON files."""
    from config import store as config_store

    raw = read_json(config_store.DATA_DIR / name) if (config_store.DATA_DIR / name).exists() else None
    return raw if isinstance(raw, (dict, list)) else None


_JsonStore.load_engine_status = lambda self: _local_engine_file("engine_status.local.json")
_JsonStore.load_engine_catalogue = lambda self: _local_engine_file("engine_catalogue.local.json") or {}
_JsonStore.load_open_mail = lambda self: [d for d in _local_engine_file("engine_outbox.local.json") or [] if self._owns(d)]
_JsonStore.load_engine_venues = lambda self: _local_engine_file("engine_venues.local.json") or {}


def _save_local_engine_venue(self, code: str, fields: dict[str, Any]) -> None:
    from config import store as config_store

    config_store.write_json(config_store.DATA_DIR / "engine_venues.local.json", {**self.load_engine_venues(), code: fields}, mirror=False)


_JsonStore.save_engine_venue = _save_local_engine_venue
_Store = _JsonStore  # the protocol both stores follow



# ──────────────────────────────────────────────────────────────────────────
# A short-lived read cache, per signed-in account
# ──────────────────────────────────────────────────────────────────────────
#: Where the cache lives. ``st.session_state`` is per browser session, so one
#: person's cache is not even in the same mapping as another's; the UID is
#: part of every key as well, so switching accounts inside one session cannot
#: reuse the previous person's entries either. ``auth.session`` wipes every
#: key outside its keep-list on sign-in and sign-out, which takes this with
#: it — there is no path by which a cached read outlives its owner.
CACHE_KEY = "_tr_read_cache"

#: How long a read may be reused. It exists to collapse the reads of a single
#: interaction — a wizard click is two script runs milliseconds apart, because
#: ``flow.goto`` has to rerun for the new step to render — not to hold data.
#: Monitors and state are written by the worker every ten minutes at the
#: fastest, and anything the person themselves changes invalidates the cache
#: outright, so a few seconds cannot show a stale answer to the person who
#: caused the change.
CACHE_SECONDS = 5.0


def _cache_scope_uid() -> str | None:
    """The UID a cached read belongs to, or None when caching is not allowed.

    The worker has no Streamlit session and must never cache: it runs for
    fifty minutes and has to see each tick's writes.
    """
    if _scope_provider is None:
        return None
    scope = _scope_provider()
    return scope.uid if scope is not None and scope.uid else None


def _cache_store() -> dict[str, Any] | None:
    """The session's cache mapping, or None where there is no session.

    Only the app registers a scope provider (``set_scope_provider`` in
    ``app.py``). Without one — the worker on GitHub Actions, the command
    line, a test — there is no Streamlit session to keep a cache in, so
    this answers None *before* touching Streamlit at all. The worker used
    to reach ``st.session_state`` here on every write (through
    ``invalidate_cache``), which imported Streamlit into the worker process
    and logged "missing ScriptRunContext" eight times a segment — noise,
    and a dependency the worker must not have.
    """
    if _scope_provider is None:
        return None
    try:
        import streamlit as st

        cache = st.session_state.get(CACHE_KEY)
        if not isinstance(cache, dict):
            cache = {}
            st.session_state[CACHE_KEY] = cache
        return cache
    except Exception:  # noqa: BLE001 - no Streamlit session: the worker, or a test
        return None


#: Tells "nothing cached" apart from a cached empty answer.
_MISS = object()


def _cache_peek(cache: dict[str, Any] | None, uid: str | None, kind: str) -> Any:
    if cache is None or uid is None:
        return _MISS
    entry = cache.get(f"{uid}:{kind}")
    if entry is not None and (now_ist().timestamp() - entry[0]) < CACHE_SECONDS:
        return entry[1]
    return _MISS


def _cache_put(cache: dict[str, Any] | None, uid: str | None, kind: str, value: Any) -> None:
    if cache is not None and uid is not None:
        cache[f"{uid}:{kind}"] = (now_ist().timestamp(), value)


def _cached(kind: str, load: Callable[[], Any]) -> Any:
    """``load()``, reused for :data:`CACHE_SECONDS` within one account."""
    uid = _cache_scope_uid()
    cache = _cache_store() if uid else None
    if cache is None or uid is None:
        return load()
    hit = _cache_peek(cache, uid, kind)
    if hit is not _MISS:
        return hit
    value = load()
    _cache_put(cache, uid, kind, value)
    return value


def invalidate_cache(*kinds: str) -> None:
    """Forget cached reads, so a change the person just made is never hidden.

    With no arguments every kind goes, which is what erasing an account wants.
    Naming kinds forgets only those: appending one history line is no reason
    for the next rerun to re-read monitors, state *and* settings over the
    network, and that broad eviction was most of what made saving a monitor
    expensive — it left the rerun after every write completely cold.
    """
    cache = _cache_store()
    if cache is None:
        return
    if not kinds:
        cache.clear()
        return
    uid = _cache_scope_uid()
    for kind in kinds:
        cache.pop(f"{uid}:{kind}", None)


# ──────────────────────────────────────────────────────────────────────────
# Reading several kinds at once
# ──────────────────────────────────────────────────────────────────────────
#: The independent reads a page makes, by name. No one of them depends on
#: another, which is what makes the fan-out below possible at all.
READERS: dict[str, Callable[[Any], Any]] = {
    "monitors": lambda store: store.load_monitors(),
    "state": lambda store: store.load_state(),
    "history": lambda store: store.load_history(),
    "settings": lambda store: store.load_settings(),
    "engine": lambda store: store.load_engine_status(),
}


def _detached(store: Any) -> "_FirestoreStore | None":
    """A copy of a Firestore store that a worker thread may safely use.

    The live store's client asks ``auth.session.id_token()`` for a token, and
    that reads — and, near expiry, writes — ``st.session_state``. A thread
    other than Streamlit's script thread sees that state as **empty, with no
    error at all**: the scope provider would find nobody signed in, and
    :func:`_backend` would quietly fall through to the unscoped JSON store,
    which answers with *every* account's records. Resolving the token here, on
    the script thread, and handing the worker a client that can only hand that
    one token back, is what keeps the fan-out from ever reaching Streamlit.

    Returns None for the JSON store: file reads gain nothing from threads, so
    the compatibility path stays sequential and exactly as it was.
    """
    if not isinstance(store, _FirestoreStore):
        return None
    token = store.client.token()                      # script thread only
    client = fs.FirestoreClient(store.client.project_id, lambda: token,
                                transport=store.client.transport)
    return _FirestoreStore(client, uid=store.uid)


def load_many(*kinds: str) -> dict[str, Any]:
    """``{kind: records}`` for several kinds at once, in one round trip.

    A page needs monitors, observed state, history and settings, and asking
    for them one after another cost four sequential round trips for data with
    no order between it. Everything that decides *whose* data this is — the
    scope, the backend, the ID token — is resolved here, before any thread
    starts; the workers only run the reads, against a store already bound to
    one UID. Firestore's rules still apply to every request, and every
    document that comes back is re-checked against that UID as before.
    """
    uid = _cache_scope_uid()
    cache = _cache_store() if uid else None
    out: dict[str, Any] = {}
    missing: list[str] = []
    for kind in kinds:
        hit = _cache_peek(cache, uid, kind)
        if hit is _MISS:
            missing.append(kind)
        else:
            out[kind] = hit
    if not missing:
        return out

    store = _backend()                                # script thread only
    detached = _detached(store) if len(missing) > 1 else None
    if detached is None:
        for kind in missing:
            out[kind] = READERS[kind](store)
    else:
        with ThreadPoolExecutor(max_workers=len(missing),
                                thread_name_prefix="tr-read") as pool:
            futures = {kind: pool.submit(READERS[kind], detached) for kind in missing}
            for kind, future in futures.items():
                # Raises here, on the script thread, exactly as the sequential
                # read it replaces would have.
                out[kind] = future.result()
    for kind in missing:
        _cache_put(cache, uid, kind, out[kind])
    return out


# ──────────────────────────────────────────────────────────────────────────
# How many monitors one person may have running
# ──────────────────────────────────────────────────────────────────────────
#: The most ACTIVE monitors an ordinary account may have at once. Only
#: running ones count: a STOPPED or EXPIRED monitor holds no slot, and every
#: past monitor stays in My Monitors and History regardless.
ACTIVE_MONITOR_LIMIT = policy.ACTIVE_MONITOR_LIMIT

CREATE_MESSAGE = ("New monitors are set up by the TicketRadar admin. "
                  "Your existing monitors stay available to view, extend, stop or delete.")
#: The fields that make a monitor *this* watch. An ordinary account may never
#: change them (firestore.rules keepsWatchIdentity): doing so would amount to
#: creating a new monitor in an old document.
WATCH_IDENTITY_FIELDS = ("movie", "targets", "date_codes", "categories", "show_time", "created_at", "engine", "watch")

LIMIT_MESSAGE = ("Active monitor limit reached — you can have up to {limit} active monitors "
                 "at a time. Stop an existing monitor to start another.")


class MonitorLimitError(Exception):
    """Making this monitor ACTIVE would take the account past its limit."""

    def __init__(self, limit: int):
        super().__init__(LIMIT_MESSAGE.format(limit=limit))
        self.limit = limit


def active_monitor_limit() -> int | None:
    """How many ACTIVE monitors the current caller may have; None = no limit.

    The limit is an *application* guard on the signed-in person, so it is
    read from the scope the app registered — and lifted only by the
    ``admin`` claim Firebase's account record reported for that session,
    which nothing in the browser or on a page can supply. With no signed-in
    scope there is nobody to limit: the worker never creates monitors, and
    the command line is the operator's own machine.

    "No limit" means no limit *here*. Firebase's project quotas are what
    they are for every account, this one included.
    """
    if _scope_provider is None:
        return None
    scope = _scope_provider()
    if scope is None or not scope.uid:
        return None
    return None if scope.admin else ACTIVE_MONITOR_LIMIT


def active_monitor_count(monitors: list[Monitor], *, at: datetime | None = None) -> int:
    return sum(1 for m in monitors if m.is_running(at))


def monitor_limit_reached(monitors: list[Monitor], *, at: datetime | None = None) -> bool:
    """Would one more running monitor go over the limit? For the page to
    say so before the person fills in a wizard — the write below refuses
    regardless."""
    limit = active_monitor_limit()
    return limit is not None and active_monitor_count(monitors, at=at) >= limit


def _assert_may_run(monitor: Monitor, monitors: list[Monitor], *, at: datetime | None = None) -> None:
    """Refuse a write that would make ``monitor`` running while ``limit``
    others already are. Counts the *other* monitors, so re-saving one that
    is already running (a retry, a cleared problem) is never refused, and
    a monitor that is not running (stopped, or being stopped) never is.
    """
    limit = active_monitor_limit()
    if limit is None or not monitor.is_running(at):
        return
    others = sum(1 for m in monitors if m.id != monitor.id and m.is_running(at))
    if others >= limit:
        raise MonitorLimitError(limit)


def _assert_interval_allowed(monitor: Monitor) -> None:
    """Enforce the admin-only intervals (two and five minutes) at the write boundary.

    The worker may read existing monitors without a user scope, while a
    signed-in UI write has the Firebase claim available through the scope
    provider. This keeps old 10/15/30 monitors unchanged and prevents a
    member from manufacturing a five-minute monitor through widget or API
    input.
    """
    scope = _signed_in_scope()
    if scope is None:
        return
    if monitor.interval_minutes not in (policy.ENGINE_INTERVALS if monitor.on_engine else policy.ADMIN_INTERVALS):
        raise policy.MonitorNotAllowed("That check interval isn't one TicketRadar offers.")
    if monitor.on_engine and not scope.admin:
        if monitor.interval_minutes not in policy.MEMBER_INTERVALS:
            raise ValueError(f"Only the admin account may use a {monitor.interval_minutes}-minute interval")
        return
    if monitor.interval_minutes in policy.ADMIN_ONLY_INTERVALS and not scope.admin:
        raise ValueError(f"Only the admin account may use a {monitor.interval_minutes}-minute interval")


def _signed_in_scope() -> "Scope | None":
    if _scope_provider is None:
        return None
    scope = _scope_provider()
    return scope if scope is not None and scope.uid else None


def _prepare_for_write(monitors: list[Monitor]) -> None:
    """Make every running monitor a signed-in person writes one the policy
    (and Firestore's rules) accept — before anything leaves the app.

    * Its alerts go to the account's own verified address. Whatever an older
      document or a widget carried, the recipient is the person's own.
    * An ordinary account cannot hold an admin-only interval (an account
      whose claim was revoked keeps its monitors, as ordinary ones; their
      category watch is kept as stored and only the worker ignores it).
    * An end date beyond :data:`policy.MAX_MONITOR_DAYS` is pulled back.

    The store writes the person's whole list on every save, so one older
    document the rules would now refuse would otherwise make every save —
    stopping a monitor included — fail. Stopped and expired monitors are
    left exactly as they are: the rules only constrain running ones.
    Ownership is untouched: the store stamps the UID, as before.
    """
    scope = _signed_in_scope()
    if scope is None:
        return
    bound = policy.normalise_recipient(scope.email) if scope.email else ""
    for monitor in monitors:
        if not monitor.is_running():
            continue
        if bound:
            monitor.notify_email = bound
        else:
            # A scope without an address only exists outside a deployment
            # (tests, a developer's machine): the address must still be one.
            monitor.notify_email = policy.normalise_recipient(monitor.notify_email)
        if not scope.admin:
            if monitor.interval_minutes not in policy.MEMBER_INTERVALS:
                monitor.interval_minutes = 10
            # A category watch is left exactly as stored: it is part of the
            # watch's identity, which an ordinary account may neither add nor
            # change (``_assert_may_create_or_keep``; firestore.rules), and
            # clearing it would be such a change — Extend and Retry on a
            # monitor whose owner lost the admin claim were refused for it.
            # The worker still watches it as an ordinary monitor (policy).
        if not policy.until_allowed(monitor.monitor_until):
            monitor.monitor_until = policy.max_until()


# ──────────────────────────────────────────────────────────────────────────
# Monitors — the functions the UI, the checker and the worker call
# ──────────────────────────────────────────────────────────────────────────
def load_monitors() -> list[Monitor]:
    return _cached("monitors", lambda: _backend().load_monitors())


def load_monitors_for_checking() -> list[Monitor]:
    """The worker's read: on Firestore, only ACTIVE monitors (see the store);
    on JSON, the file. Never cached — the worker has no session to cache in,
    and must see a monitor stopped, created or expired since the last tick."""
    return _backend().load_monitors_for_checking()


def count_monitors(*, active: bool = False) -> int:
    """Firestore only: how many monitors are stored, for one billed read."""
    return _backend().count_monitors(active=active)


def active_unchanged(monitors: list[Monitor]) -> bool:
    """Firestore only: are these still exactly the ACTIVE monitors, as read?"""
    return _backend().active_unchanged(monitors)


def save_monitors(monitors: list[Monitor], *, mirror: bool = True,
                  changed: list[Monitor] | None = None) -> None:
    """``changed`` names the monitors this call altered (None: all of them).
    Firestore writes each document on its own and writes only those, so a
    stop, delete or edit made in the app since ``monitors`` was read is not
    overwritten with the worker's stale copy; the JSON store rewrites its
    whole file and still needs the full list."""
    invalidate_cache("monitors")
    _prepare_for_write(monitors)
    _backend().save_monitors(monitors, mirror=mirror, changed=changed)


def _assert_may_create_or_keep(monitor: Monitor, monitors: list[Monitor]) -> None:
    """Admin-only creation, at the write boundary (firestore.rules enforces
    the same on the server). An ordinary signed-in account may save changes
    to a monitor it already has — extend, re-check, stop — but may not add a
    new one, nor change an existing one's watch identity. The worker and other
    unscoped callers are not users and are not affected."""
    scope = _signed_in_scope()
    if scope is None or scope.admin:
        return
    if not any(m.id == monitor.id for m in monitors):
        raise policy.MonitorNotAllowed(CREATE_MESSAGE)
    # Compared with what is stored, read afresh: the session cache hands out
    # the same objects the page edits, so it cannot show what changed.
    stored = next((m for m in _backend().load_monitors() if m.id == monitor.id), None)
    if stored is None:
        raise policy.MonitorNotAllowed(CREATE_MESSAGE)
    before, after = stored.to_dict(), monitor.to_dict()
    if any(before.get(k) != after.get(k) for k in WATCH_IDENTITY_FIELDS):
        raise policy.MonitorNotAllowed(CREATE_MESSAGE)


def may_create_monitors() -> bool:
    """Whether the signed-in account may start new monitors (the admin claim)."""
    scope = _signed_in_scope()
    return scope is None or bool(scope.admin)


def upsert_monitor(monitor: Monitor, *, mirror: bool = True) -> list[Monitor]:
    """Save a monitor — refusing, before anything is written, a new monitor
    from an ordinary account, or one that would put the account over
    :data:`ACTIVE_MONITOR_LIMIT`."""
    monitors = load_monitors()
    _assert_may_create_or_keep(monitor, monitors)
    _assert_interval_allowed(monitor)
    if _signed_in_scope() is not None and monitor.is_running():
        # Refused with a reason, not silently shortened: this is the
        # person's own choice being saved.
        policy.assert_until_allowed(monitor.monitor_until)
        # The same shape and cost bounds the worker enforces, said here,
        # before saving, rather than discovered as a silent refusal later.
        policy.assert_affordable(monitor)
        problem = policy.shape_problem(monitor)
        if problem:
            raise policy.MonitorNotAllowed(f"That monitor can't be saved: {problem}.")
    _assert_may_run(monitor, monitors)
    for i, existing in enumerate(monitors):
        if existing.id == monitor.id:
            monitors[i] = monitor
            break
    else:
        monitors.insert(0, monitor)
    # Only this monitor's document is written (Firestore; the JSON store
    # still rewrites its file whole). Rewriting every monitor the person owns
    # made one older document that the rules now refuse fail every save they
    # made — creating, stopping or extending anything else included.
    save_monitors(monitors, mirror=mirror, changed=[monitor])
    return monitors


def change_interval(monitor_id: str, minutes: int, *, seen: int, mirror: bool = True) -> str:
    """Set another interval on a running monitor, and change nothing else
    about it. ``seen``: the interval the person was shown. Returns "changed",
    "missing", "finished", or "other" when it was not that any more."""
    said: list[str] = []

    def decide(monitor: Monitor) -> dict[str, Any] | None:
        said.append("finished" if not monitor.is_running() else "other" if monitor.interval_minutes != seen else "changed")
        if said[-1] != "changed":
            return None
        planned = deepcopy(monitor)
        planned.interval_minutes = minutes
        _assert_interval_allowed(planned)
        if _signed_in_scope() is not None:
            policy.assert_affordable(planned)
        return {"interval_minutes": minutes}

    invalidate_cache("monitors")
    try:
        _backend().update_monitor_fields(monitor_id, decide, mirror=mirror)
    finally:
        invalidate_cache("monitors")
    return said[-1] if said else "missing"


def load_engine_status() -> dict[str, Any] | None:
    """What the engine last said of itself, or None: it never ran, or its
    rules are not published."""
    return _cached("engine", lambda: _backend().load_engine_status())


def load_engine_catalogue() -> dict[str, dict[str, Any]]:
    return _backend().load_engine_catalogue()


def load_open_mail() -> list[dict[str, Any]]:
    return _backend().load_open_mail()


def load_engine_venues() -> dict[str, dict[str, Any]]:
    return _backend().load_engine_venues()


def save_engine_venue(code: str, fields: dict[str, Any]) -> None:
    scope = _signed_in_scope()
    if scope is not None and not scope.admin:
        raise policy.MonitorNotAllowed("Only the admin account may add a theatre.")
    _backend().save_engine_venue(code, fields)


def get_monitor(monitor_id: str) -> Monitor | None:
    return next((m for m in load_monitors() if m.id == monitor_id), None)


def expire_due_monitors(monitors: list[Monitor] | None = None, *, at: datetime | None = None,
                        mirror: bool = True) -> tuple[list[Monitor], list[Monitor]]:
    """Flip every past-its-end-time monitor to EXPIRED and persist.

    Called at the start of every worker run *and* every UI render, so a
    forgotten monitor cannot outlive its end time in either place.
    """
    at = at or now_ist()
    monitors = load_monitors() if monitors is None else monitors
    candidates = [m for m in monitors if m.status.is_running and m.is_expired(at)]
    if not candidates:
        return monitors, []
    store = _backend()
    if not isinstance(store, _FirestoreStore):
        # Each expiry is judged on the record as the file holds it now, under
        # the file lock: a monitor extended (or stopped) since this list was
        # read is not expired from the stale copy.
        newly: list[Monitor] = []
        current: dict[str, Monitor | None] = {}
        for m in candidates:
            def decide(fresh: Monitor) -> dict[str, Any] | None:
                if not (fresh.status.is_running and fresh.is_expired(at)):
                    return None
                fresh.expire(at)
                data = fresh.to_dict()
                return {key: data.get(key) for key in _FirestoreStore.FINISH_FIELDS}
            stored, changed = store.update_monitor_fields(m.id, decide, mirror=mirror,
                                                          message="chore: expire monitor")
            current[m.id] = stored
            if changed and stored is not None:
                newly.append(stored)
                record_history(stored, "EXPIRED", "Monitoring expired — reached the end time you set.")
        invalidate_cache("monitors")
        monitors = [stored for m in monitors if (stored := current.get(m.id, m)) is not None]
        return monitors, newly
    # Firestore: each expiry is decided on the stored record and writes only
    # the lifecycle fields (see _FirestoreStore.finish_monitor), so a monitor
    # extended since this list was read stays running with its new end time.
    current: dict[str, Monitor | None] = {}
    newly_expired: list[Monitor] = []
    for candidate in candidates:
        try:
            stored, changed = store.finish_monitor(candidate.id, at=at, expired=True)
        except fs.FirestoreError as exc:
            # Not written; the record past its end is not checked anyway, and
            # the next tick or page view tries again.
            print(f"::warning::a monitor's expiry could not be saved ({exc.status} {exc.reason})", flush=True)
            continue
        current[candidate.id] = stored
        if changed and stored is not None:
            newly_expired.append(stored)
            record_history(stored, "EXPIRED", "Monitoring expired — reached the end time you set.")
    invalidate_cache("monitors")
    monitors = [stored for m in monitors if (stored := current.get(m.id, m)) is not None]
    return monitors, newly_expired


def update_monitor_variants(monitor_id: str, merge: VariantMerge, *,
                            mirror: bool = True, check: VariantCheck | None = None) -> VariantUpdate:
    """Store newly discovered sibling events on one monitor — that field only.

    The worker's way to persist what :mod:`monitor.discovery` learned. Unlike
    :func:`save_monitors`, it never writes the caller's copy of a monitor:
    the store's current ``movie.variants`` is handed to ``merge`` and the
    result written back with nothing else, and a monitor that was stopped,
    expired or deleted meanwhile is left exactly as it is (see the stores).
    Raises when the store cannot be written; the caller decides what that
    means for the tick.
    """
    invalidate_cache("monitors")
    return _backend().update_monitor_variants(monitor_id, merge, mirror=mirror, check=check)


def stop_monitor(monitor_id: str, *, at: datetime | None = None, mirror: bool = True) -> Monitor | None:
    """Mark a monitor stopped *in the store*.

    Hiding it in the UI would not be enough — the worker reads the store, so
    stopping has to change what the worker sees.
    """
    store = _backend()
    if isinstance(store, _FirestoreStore):
        monitors = load_monitors()
        if not any(m.id == monitor_id for m in monitors):
            # Not this account's (or gone): a harmless no-op, as always.
            return None
        # Only the lifecycle fields, on the stored version: a sibling event the
        # worker stored meanwhile is kept, a deletion is not undone.
        stored, changed = store.finish_monitor(monitor_id, at=at or now_ist(), expired=False)
        invalidate_cache("monitors")
        if stored is None or not changed:
            return stored
        target = stored
    else:
        # The JSON store reads the file itself, under its lock and strictly:
        # never the cached list, which hides a malformed file as "not here".
        def decide(monitor: Monitor) -> dict[str, Any] | None:
            if not monitor.status.is_running:
                return None                            # already finished
            monitor.stop(at)
            data = monitor.to_dict()
            return {key: data.get(key) for key in _FirestoreStore.FINISH_FIELDS}

        stored, changed = store.update_monitor_fields(monitor_id, decide, mirror=mirror,
                                                      message="chore: stop monitor")
        invalidate_cache("monitors")
        if stored is None or not changed:
            return stored
        target = stored
    record_history(target, "STOPPED", "Monitoring stopped — you stopped this alert.")
    return target


def pause_monitor(monitor_id: str, *, at: datetime | None = None, mirror: bool = True) -> str:
    """Stop an engine monitor so that it can go on later with what it knows.
    "paused", "missing" or "finished" (it was not running)."""
    said: list[str] = []

    def decide(monitor: Monitor) -> dict[str, Any] | None:
        if not monitor.on_engine or not monitor.is_running(at):
            said.append("finished")
            return None
        monitor.pause(at)
        said.append("paused")
        data = monitor.to_dict()
        return {key: data.get(key) for key in (*_FirestoreStore.FINISH_FIELDS, "paused_at")}

    return _changed(monitor_id, decide, said, "PAUSED", "Paused — nothing is checked until you resume it.", mirror)


def resume_monitor(monitor_id: str, *, at: datetime | None = None, mirror: bool = True) -> str:
    """Let a paused monitor go on. "resumed", "missing", "ended" (its end time
    has passed meanwhile: extend it) or "running"."""
    at = at or now_ist()
    said: list[str] = []

    def decide(monitor: Monitor) -> dict[str, Any] | None:
        if not monitor.is_paused:
            said.append("running")
            return None
        if monitor.is_expired(at):
            said.append("ended")
            return None
        monitor.resume()
        limit = active_monitor_limit()
        if limit is not None and active_monitor_count(load_monitors(), at=at) >= limit:
            raise MonitorLimitError(limit)
        monitor.first_check_requested_at = at
        said.append("resumed")
        data = monitor.to_dict()
        return {key: data.get(key) for key in (*_FirestoreStore.FINISH_FIELDS, "paused_at", "first_check_requested_at")}

    return _changed(monitor_id, decide, said, "RESUMED", "Resumed — it is checked again.", mirror)


#: What ``edit_monitor`` may change. The film and the theatres make another
#: monitor of it.
EDITABLE_FIELDS = ("interval_minutes", "date_codes", "categories", "show_time", "watch")


def edit_monitor(monitor_id: str, changes: dict[str, Any], *, seen: dict[str, Any], mirror: bool = True) -> str:
    """Change what an engine monitor looks for. ``seen`` is what the person was
    shown: if the stored values are others by now, nothing is written. For the
    administrator. "changed", "same", "missing", "other" or "finished"."""
    if set(changes) - set(EDITABLE_FIELDS):
        raise ValueError("that cannot be edited")
    scope = _signed_in_scope()
    if scope is not None and not scope.admin:
        raise policy.MonitorNotAllowed("Only the admin account may edit what a monitor looks for.")
    said: list[str] = []

    def decide(monitor: Monitor) -> dict[str, Any] | None:
        before = monitor.to_dict()
        if not monitor.on_engine or not (monitor.is_running() or monitor.is_paused):
            said.append("finished")
            return None
        if any(before.get(k) != v for k, v in seen.items()):
            said.append("other")
            return None
        fields = {k: v for k, v in changes.items() if before.get(k) != v}
        if not fields:
            said.append("same")
            return None
        planned = Monitor.from_dict({**before, **fields})
        problem = policy.shape_problem(planned)
        if problem:
            raise policy.MonitorNotAllowed(f"That can't be saved: {problem}.")
        said.append("changed")
        return fields

    return _changed(monitor_id, decide, said, "EDITED", "Changed what this monitor looks for.", mirror)


def move_to_engine(monitor_id: str, *, at: datetime | None = None, mirror: bool = True) -> str:
    """Hand one of the worker's running monitors to the Apps Script engine. Its
    film, theatres, dates and end time stay. "moved", "missing", "finished"."""
    scope = _signed_in_scope()
    if scope is not None and not scope.admin:
        raise policy.MonitorNotAllowed("Only the admin account may do that.")
    said: list[str] = []

    def decide(monitor: Monitor) -> dict[str, Any] | None:
        if monitor.engine or not monitor.is_running(at):
            said.append("finished")
            return None
        monitor.engine, monitor.watch = ENGINE_V3, {}
        monitor.interval_minutes = min(monitor.interval_minutes, max(policy.ENGINE_INTERVALS))
        monitor.first_check_requested_at = at or now_ist()
        problem = policy.shape_problem(monitor)
        if problem:
            raise policy.MonitorNotAllowed(f"That monitor can't be moved: {problem}.")
        said.append("moved")
        data = monitor.to_dict()
        return {key: data[key] for key in ("engine", "watch", "paused_at", "interval_minutes", "first_check_requested_at")}

    return _changed(monitor_id, decide, said, "MOVED", "Moved to the new monitoring engine.", mirror)


def _changed(monitor_id: str, decide, said: list[str], kind: str, line: str, mirror: bool) -> str:
    invalidate_cache("monitors")
    try:
        stored, changed = _backend().update_monitor_fields(monitor_id, decide, mirror=mirror)
    finally:
        invalidate_cache("monitors")
    if changed and stored is not None:
        record_history(stored, kind, line, mirror=mirror)
    return said[-1] if said else "missing"


def record_retry(monitor_id: str, *, ok: bool, message: str = "", at: datetime | None = None,
                 mirror: bool = True) -> Monitor | None:
    """Record the app's "check again": on success the request time is set and
    the problem cleared; on failure a RETRY_FAILED problem is set. Only those
    fields are written, on the stored record (never the page's copy), so an
    extension, stop or sibling event saved meanwhile stands and a deleted
    monitor is not recreated. Returns the stored monitor, or None when it is
    gone or not this account's."""
    at = at or now_ist()

    def apply(monitor: Monitor) -> None:
        if ok:
            monitor.first_check_requested_at = at
            monitor.clear_problem()
        else:
            monitor.set_problem("RETRY_FAILED", f"Starting the worker on demand failed — {message}", at)

    def allowed(target: Monitor) -> None:
        if _signed_in_scope() is not None and target.is_running():
            # Firestore's rules judge the whole running monitor on any update:
            # a monitor saved before today's limits would be refused. Say why
            # here, as a message, the way saving it whole always did.
            policy.assert_affordable(target)
            problem = policy.shape_problem(target)
            if problem:
                raise policy.MonitorNotAllowed(f"That monitor can't be saved: {problem}.")

    store = _backend()
    if isinstance(store, _FirestoreStore):
        # Fresh, never the page's cached list: the ownership check must be current.
        invalidate_cache("monitors")
        target = next((m for m in load_monitors() if m.id == monitor_id), None)
        if target is None:
            return None                                # not this account's, or gone
        allowed(target)
        stored = store.update_retry_fields(monitor_id, apply)
        invalidate_cache("monitors")
        return stored

    # The JSON store judges the record it reads under its lock (strictly: a
    # malformed file raises StoreWriteError instead of reading as "gone").
    def decide(monitor: Monitor) -> dict[str, Any]:
        allowed(monitor)
        apply(monitor)
        data = monitor.to_dict()
        return {key: data.get(key) for key in _FirestoreStore.RETRY_FIELDS}

    stored, _ = store.update_monitor_fields(monitor_id, decide, mirror=mirror, message="chore: record retry")
    invalidate_cache("monitors")
    return stored


def record_first_check_problem(monitor_id: str, message: str, *, at: datetime | None = None, mirror: bool = True) -> None:
    """The first check of a monitor just saved could not be started. Written
    like a retry: these fields, on the stored record, and nothing for one that
    is gone."""
    def apply(monitor: Monitor) -> None:
        monitor.first_check_requested_at = None
        monitor.set_problem("FIRST_CHECK_NOT_STARTED", message, at or now_ist())

    def decide(monitor: Monitor) -> dict[str, Any]:
        apply(monitor)
        data = monitor.to_dict()
        return {key: data.get(key) for key in _FirestoreStore.RETRY_FIELDS}
    _backend().update_monitor_fields(monitor_id, decide, mirror=mirror)
    invalidate_cache("monitors")


def extend_monitor(monitor_id: str, hours: int = 24, *, mirror: bool = True) -> Monitor | None:
    """Extending a finished monitor makes it ACTIVE again, so it is a slot
    like any other and the same limit applies — checked before the flip."""
    monitors = load_monitors()
    target = next((m for m in monitors if m.id == monitor_id), None)
    if target is None:
        return None
    if not target.is_running():
        # It holds no slot now and would after: the same test as a new one.
        limit = active_monitor_limit()
        if limit is not None and active_monitor_count(monitors) >= limit:
            raise MonitorLimitError(limit)
    if _signed_in_scope() is not None:
        # Checked before the flip: the list may be the page's cached read.
        policy.assert_until_allowed(max(target.monitor_until, now_ist()) + timedelta(hours=hours))
        # A monitor saved before Phase 5's request limit may exceed it; the
        # rules refuse to make such a monitor running again, so say why here
        # (as a message) rather than let Firestore's refusal reach the page.
        policy.assert_affordable(target)
    target.extend(hours)
    save_monitors(monitors, mirror=mirror, changed=[target])
    return target


def extend_monitor_by(monitor_id: str, days: int, *, seen_until: datetime | None = None,
                      at: datetime | None = None, mirror: bool = True) -> Extension:
    """Extend a monitor by ``days`` (one of :data:`EXTENSION_DAYS`), from its
    current end or from now, whichever is later.

    A running monitor keeps running: only its end time is written — no
    restart, no new worker, no change to what it watches, its recipient or
    its check state. A finished one is made ACTIVE again (the caller then
    starts a check, as the 24-hour extension always did). Decided against
    the store's current record, never the page's copy; ``seen_until`` is the
    end time the person confirmed, so a repeated confirmation is a no-op.
    """
    if days not in EXTENSION_DAYS:
        raise ValueError(f"an extension is {', '.join(map(str, EXTENSION_DAYS))} days")
    at = at or now_ist()

    def guard(monitor: Monitor, was_running: bool, new_until: datetime) -> None:
        if not was_running:
            # It holds no slot now and would after: the same test as a new one.
            limit = active_monitor_limit()
            if limit is not None and active_monitor_count(load_monitors(), at=at) >= limit:
                raise MonitorLimitError(limit)
        if _signed_in_scope() is not None:
            policy.assert_until_allowed(new_until, at)
            policy.assert_affordable(monitor)

    invalidate_cache("monitors")
    try:
        return _backend().extend_monitor_until(monitor_id, hours=24 * days, seen_until=seen_until,
                                               at=at, guard=guard, mirror=mirror)
    finally:
        invalidate_cache("monitors")


def delete_monitor(monitor_id: str, *, mirror: bool = True) -> None:
    # The monitor and its observed state both go.
    invalidate_cache("monitors", "state")
    _backend().delete_monitor(monitor_id, mirror=mirror)


def delete_all_monitors(*, mirror: bool = True) -> int:
    """Delete every monitor the signed-in account owns — active ones too —
    and their observed state. Whose they are comes from the scope provider,
    never from an argument. Returns how many were deleted; 0 is a fine
    answer, and calling it again is harmless."""
    invalidate_cache("monitors", "state")
    return _backend().delete_all_monitors(mirror=mirror)


# ──────────────────────────────────────────────────────────────────────────
# Settings — per person in Firestore, the one file in JSON
# ──────────────────────────────────────────────────────────────────────────
def load_settings() -> dict[str, Any]:
    return _cached("settings", lambda: _backend().load_settings())


def save_settings(settings: dict[str, Any], *, mirror: bool = True) -> None:
    invalidate_cache("settings")
    _backend().save_settings(settings, mirror=mirror)


def purge_user_data(*, mirror: bool = True) -> dict[str, int]:
    """Erase everything the *currently scoped* account owns.

    Whose data this is comes from the scope provider — the signed-in Firebase
    UID — never from an argument, so no caller can point it at another
    account. Returns counts of what was removed.
    """
    invalidate_cache()          # every kind: all of it is going
    return _backend().purge_user_data(mirror=mirror)


# ──────────────────────────────────────────────────────────────────────────
# Observed state
# ──────────────────────────────────────────────────────────────────────────
#: A target's alert email, durably, across workers:
#:
#: * ``""`` — nothing in flight: eligible when a check finds it owed (this is
#:   also where a *definite* SMTP failure returns, so the next check retries);
#: * ``"sending"`` — reserved and marked; nothing has been handed to Gmail yet;
#: * ``"submitting"`` — logged in to Gmail and about to hand the message over:
#:   from here acceptance may be unknowable;
#: * ``"sent"`` — Gmail accepted it (250): never sent again;
#: * ``"uncertain"`` — the connection dropped after the message was handed
#:   over (or a worker died then): never resent automatically — it may have
#:   arrived — and surfaced through the GitHub fallback instead.
#:
#: A ``sending`` or ``submitting`` mark older than
#: :data:`monitor.checker.DELIVERY_STALE` was left by a worker that died: the
#: next check re-arms the first (nothing left the worker) and settles the
#: second as ``uncertain``.
DELIVERY_STATES = ("", "sending", "submitting", "sent", "uncertain")


def _same_listing(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Two observations of one target showing the same thing on sale."""
    keys = ("kind", "time_labels", "date_codes", "date_code", "categories")
    return all(a.get(k) == b.get(k) for k in keys)


@dataclass
class TargetState:
    """What we last *observed* for one theatre+format target.

    ``availability`` is the last real answer. ``notified_availability`` is the
    last answer we successfully emailed about. They are separate so that a
    failed send is retried next run instead of being silently swallowed.
    """

    availability: Availability = Availability.UNKNOWN
    since: datetime | None = None
    #: When a check last answered for this screen, and the oldest read a "not
    #: available" of it rests on (``monitor.evidence``).
    seen_at: datetime | None = None
    rests_on: datetime | None = None
    showtime_keys: list[str] = field(default_factory=list)
    time_labels: list[str] = field(default_factory=list)
    #: ``[[label, url], …]`` — the per-showtime links behind ``time_labels``.
    time_links: list[list[str]] = field(default_factory=list)
    date_code: str = ""
    #: Every show date behind the current showtimes (``date_code`` is the first).
    date_codes: list[str] = field(default_factory=list)
    booking_url: str = ""
    notified_availability: Availability = Availability.UNKNOWN
    notified_at: datetime | None = None
    notified_showtime_keys: list[str] = field(default_factory=list)
    new_showtime_notice_at: datetime | None = None
    #: Where this target's alert email stands (see :data:`DELIVERY_STATES`).
    delivery: str = ""
    #: When ``delivery`` last changed — how a later worker tells an attempt
    #: still in flight from one whose worker died.
    delivery_at: datetime | None = None
    #: Every observed ticket alert of this target not yet settled, oldest
    #: first — each ``{"change": Change.to_dict(), "status": …, "fallback": …}``:
    #:
    #: * ``status`` "owed": its email has not gone out (worker died before
    #:   handing it over, or the send definitely failed); "inflight": carried
    #:   by the email being sent now; "uncertain": carried by an email Gmail
    #:   may have accepted — never resent, kept only until its fallback is out.
    #: * ``fallback``: a GitHub issue it still owes ("failed"/"uncertain"),
    #:   cleared only once GitHub confirmed it.
    #:
    #: Each email carries every owed observation of its target (the newest
    #: as the alert, older ones named with their times) and its confirmed
    #: delivery settles exactly those; one never stands in for another it
    #: did not carry. Private: it lives only in the state store.
    observations: list[dict[str, Any]] = field(default_factory=list)

    # ── observation bookkeeping ────────────────────────────────────────
    def owed_observations(self) -> list[dict[str, Any]]:
        return [o for o in self.observations if o.get("status") == "owed"]

    def carry(self, change: dict[str, Any] | None) -> list[dict[str, Any]]:
        """Mark every owed observation as carried by the email about to go
        out, adding ``change`` (a new live observation) to them. Returns
        the earlier ones' snapshots (oldest first) for the email to name."""
        owed = self.owed_observations()
        earlier = [o["change"] for o in owed]
        for o in owed:
            o["status"] = "inflight"
        if change is not None:
            snap = {k: v for k, v in change.items() if k != "earlier"}
            same = owed[-1] if owed and _same_listing(owed[-1]["change"], snap) else None
            if same is not None:
                # Coalesced: the same listing seen again (a retry while the
                # tickets stay up). Its first sighting and details are kept;
                # only when it was last seen moves.
                same["change"]["last_seen_at"] = snap.get("detected_at")
            elif not any(o["change"].get("detected_at") == snap.get("detected_at") for o in self.observations):
                self.observations.append({"change": snap, "status": "inflight", "fallback": ""})
        return earlier

    def settle_carried(self) -> None:
        """Confirmed delivered: drop exactly the observations it carried."""
        self.observations = [o for o in self.observations if o.get("status") != "inflight"]

    def fail_carried(self) -> None:
        """Definitely not sent: owed again, with the GitHub fallback owed."""
        for o in self.observations:
            if o.get("status") == "inflight":
                o["status"], o["fallback"] = "owed", "failed"

    def release_carried(self) -> None:
        """The worker died before handing it over: owed again, as it was."""
        for o in self.observations:
            if o.get("status") == "inflight":
                o["status"] = "owed"

    def uncertain_carried(self) -> None:
        """Possibly delivered: never resent; each owes its fallback."""
        for o in self.observations:
            if o.get("status") == "inflight":
                o["status"], o["fallback"] = "uncertain", "uncertain"

    def fallback_group(self) -> tuple[dict[str, Any], str] | None:
        """The one GitHub issue this target owes, or None: named after its
        oldest observation still owing a fallback, listing when every one was
        seen, and saying "uncertain" if any of them is."""
        owing = [o for o in self.observations if o.get("fallback")]
        if not owing:
            return None
        snap = dict(owing[0]["change"])
        times = []
        for o in owing:
            times += [o["change"].get("detected_at"), o["change"].get("last_seen_at")]
        snap["earlier"] = [t for t in dict.fromkeys(times) if t and t != snap.get("detected_at")]
        status = "uncertain" if any(o["fallback"] == "uncertain" for o in owing) else "failed"
        return snap, status

    def fallback_published(self) -> None:
        for o in self.observations:
            o["fallback"] = ""
        self.observations = [o for o in self.observations if o.get("status") != "uncertain"]

    @staticmethod
    def _read_observations(raw: dict[str, Any]) -> list[dict[str, Any]]:
        out = []
        for o in raw.get("observations", []) or []:
            if isinstance(o, dict) and isinstance(o.get("change"), dict):
                status = o.get("status") if o.get("status") in ("owed", "inflight", "uncertain") else "owed"
                fb = o.get("fallback") if o.get("fallback") in ("failed", "uncertain") else ""
                out.append({"change": dict(o["change"]), "status": status, "fallback": fb})
        legacy = raw.get("alert")
        if not out and isinstance(legacy, dict) and legacy:
            # A single-alert record from an earlier build: one observation.
            fb = raw.get("fallback") if raw.get("fallback") in ("failed", "uncertain") else ""
            delivery = raw.get("delivery")
            status = ("inflight" if delivery in ("sending", "submitting")
                      else "uncertain" if fb == "uncertain" or delivery == "uncertain" else "owed")
            out.append({"change": dict(legacy), "status": status, "fallback": fb})
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            **({"delivery": self.delivery, "delivery_at": to_iso(self.delivery_at)} if self.delivery else {}),
            **({"observations": [{"change": dict(o["change"]), "status": o["status"],
                                  "fallback": o.get("fallback", "")} for o in self.observations]}
               if self.observations else {}),
            **({"seen_at": to_iso(self.seen_at)} if self.seen_at else {}),
            **({"rests_on": to_iso(self.rests_on)} if self.rests_on else {}),
            "availability": self.availability.value,
            "since": to_iso(self.since),
            "showtime_keys": self.showtime_keys,
            "time_labels": self.time_labels,
            "time_links": [list(pair) for pair in self.time_links],
            "date_code": self.date_code,
            "date_codes": list(self.date_codes),
            "booking_url": self.booking_url,
            "notified_availability": self.notified_availability.value,
            "notified_at": to_iso(self.notified_at),
            "notified_showtime_keys": self.notified_showtime_keys[-200:],
            "new_showtime_notice_at": to_iso(self.new_showtime_notice_at),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> TargetState:
        def avail(key: str) -> Availability:
            try:
                return Availability(raw.get(key, "UNKNOWN"))
            except ValueError:
                return Availability.UNKNOWN

        return cls(
            availability=avail("availability"),
            since=parse_iso(raw.get("since")),
            seen_at=parse_iso(raw.get("seen_at")),
            rests_on=parse_iso(raw.get("rests_on")),
            showtime_keys=list(raw.get("showtime_keys", [])),
            time_labels=list(raw.get("time_labels", [])),
            time_links=[
                [str(pair[0]), str(pair[1])]
                for pair in raw.get("time_links", [])
                if isinstance(pair, (list, tuple)) and len(pair) == 2
            ],
            date_code=raw.get("date_code", ""),
            date_codes=[str(c) for c in raw.get("date_codes", []) if c],
            booking_url=raw.get("booking_url", ""),
            notified_availability=avail("notified_availability"),
            notified_at=parse_iso(raw.get("notified_at")),
            notified_showtime_keys=list(raw.get("notified_showtime_keys", [])),
            new_showtime_notice_at=parse_iso(raw.get("new_showtime_notice_at")),
            delivery=str(raw.get("delivery") or "") if raw.get("delivery") in DELIVERY_STATES else "",
            delivery_at=parse_iso(raw.get("delivery_at")),
            observations=cls._read_observations(raw),
        )

    def may_announce_new_showtimes(self, at: datetime) -> bool:
        if self.new_showtime_notice_at is None:
            return True
        return at - self.new_showtime_notice_at >= NEW_SHOWTIME_COOLDOWN


def _three(raw: Any) -> tuple[int, int, int] | None:
    ok = isinstance(raw, (list, tuple)) and len(raw) == 3 and all(type(n) is int and n >= 0 for n in raw)
    return tuple(raw) if ok else None


def _versions(raw: Any) -> list[list]:
    out = []
    for text in raw if isinstance(raw, list) else ():
        try:
            label, day, read_at, shut = json.loads(text)
        except (TypeError, ValueError):
            continue
        if all(isinstance(x, str) for x in (label, day, read_at)):
            out.append([label, day, read_at, bool(shut)])
    return out


def _share(raw: Any, most: float) -> float:
    return float(raw) if type(raw) in (int, float) and 0 <= raw <= most else 0.0


#: Why a monitor that is due is not being checked (``MonitorState.held``):
#: BookMyShow refused; every request stopped for another reason that only the
#: owner ends; a pause that ends by itself.
HELD_REFUSED, HELD_STOPPED, HELD_PAUSED = "refused", "stopped", "paused"

#: In every reason of a check that got part of its answer.
PARTLY = "can't say what is or isn't listed"


@dataclass
class MonitorState:
    """Run bookkeeping for one monitor."""

    last_check_at: datetime | None = None
    last_success_at: datetime | None = None
    check_count: int = 0
    success_count: int = 0
    consecutive_errors: int = 0
    last_error: str = ""
    #: "BLOCKED" when the platform refused us, "ERROR" for anything else, ""
    #: when the last check succeeded. Lets the UI say which one happened.
    last_error_kind: str = ""
    #: Of the film's versions on the dates watched, at the last check: read by
    #: it, known from earlier reads, not known (``reads.coverage``).
    coverage: tuple[int, int, int] | None = None
    #: ``[version, date, read at, not on sale]`` of each of them
    #: (``reads.details``), and when BookMyShow's list of the film's versions
    #: was last made: one it opened since is not among them.
    versions: list[list] = field(default_factory=list)
    listed_at: datetime | None = None
    #: Minutes between checks as they really were, and the share of what the
    #: checks asked that got no answer: running averages of the last dozen or so.
    pace: float = 0.0
    unanswered: float = 0.0
    #: The last email delivery failure, until a send succeeds. Retried
    #: automatically; surfaced as a problem so it is never silent.
    last_email_error: str = ""
    #: Requests are held, so this monitor is due and not checked: why
    #: (``HELD_*``), since when, and until when if it ends by itself. No check
    #: took place, so nothing is counted. The next check clears it.
    held: str = ""
    held_since: datetime | None = None
    held_until: datetime | None = None
    targets: dict[str, TargetState] = field(default_factory=dict)
    #: What this record looked like when it was read from the store, as
    #: :meth:`to_dict` renders it — so a store can tell an untouched record
    #: from a changed one and write only the latter. Not part of the record
    #: (``to_dict`` never emits it) and not part of equality. None for a
    #: record that was never loaded, which is always written.
    loaded_as: dict[str, Any] | None = field(default=None, repr=False, compare=False)
    # Preparation never changes observation or delivery state. A fresh worker can
    # recompute this alert from the previous observation and normal due time.
    prepared_alert: str = ""
    #: The engine's own part of the record (``engine/src/41_results.js``):
    #: how often it really checks and why, its high-priority window, its last
    #: email. Empty for a monitor of the worker.
    engine: dict[str, Any] = field(default_factory=dict)
    #: Failure-episode bookkeeping for the ALLU Dolby watch only
    #: (``monitor.failure_alerts``); written only when set, so no other
    #: monitor's record changes. When the current run of failed checks began,
    #: how long it is, whether its failure email is marked sent ("sent"), and
    #: the SMTP attempts for the email currently owed.
    failing_since: datetime | None = None
    episode_failures: int = 0
    failure_alert: str = ""
    failure_alert_tries: int = 0
    # Unsaved observations stay guarded when carried to another tick. A new
    # process starts from committed state and has no unsaved records to replay.
    observation_guard: Callable[[Monitor | None], str] | None = field(default=None, repr=False, compare=False)

    def is_dirty(self) -> bool:
        """Has this record changed since it was loaded (or was it never loaded)?"""
        return self.loaded_as is None or self.to_dict() != self.loaded_as

    def mark_clean(self) -> None:
        self.loaded_as = self.to_dict()

    @property
    def is_blocked(self) -> bool:
        return bool(self.consecutive_errors) and self.last_error_kind == "BLOCKED"

    def held_at(self, at: datetime) -> str:
        """Why this monitor is not being checked at ``at``, "" when it is."""
        return self.held if self.held_until is None or at < self.held_until else ""

    def hold(self, why: str, since: datetime | None, until: datetime | None) -> bool:
        """Note the hold, or with "" that there is none. True when that is news."""
        new = (why, since, until)
        if new == (self.held, self.held_since, self.held_until):
            return False
        self.held, self.held_since, self.held_until = new
        return True

    @property
    def is_partial(self) -> bool:
        """BookMyShow answered, but not for all of the film's listings: what
        was found is known, "not available" is not (``checker.describe_failures``)."""
        return bool(self.consecutive_errors) and not self.is_blocked and PARTLY in self.last_error

    def target(self, key: str) -> TargetState:
        return self.targets.setdefault(key, TargetState())

    def is_due(self, interval_minutes: int, at: datetime | None = None) -> bool:
        """Has enough time passed since the last attempt?

        The workflow ticks more often than any monitor's interval and this is
        what decides whether a tick actually does work. A small tolerance
        absorbs GitHub's scheduling jitter — without it a run that lands 8
        seconds early would skip, and the effective interval would drift
        outwards run after run.
        """
        if self.last_check_at is None:
            return True
        at = at or now_ist()
        elapsed = (at - self.last_check_at).total_seconds()
        return elapsed >= interval_minutes * 60 - due_tolerance(interval_minutes)

    def next_check_at(self, interval_minutes: int) -> datetime | None:
        if self.last_check_at is None:
            return None
        return self.last_check_at + timedelta(minutes=interval_minutes)

    def to_dict(self) -> dict[str, Any]:
        return {
            "last_check_at": to_iso(self.last_check_at),
            "last_success_at": to_iso(self.last_success_at),
            "check_count": self.check_count,
            "success_count": self.success_count,
            "consecutive_errors": self.consecutive_errors,
            "last_error": self.last_error,
            "last_error_kind": self.last_error_kind,
            "last_email_error": self.last_email_error,
            "targets": {k: v.to_dict() for k, v in self.targets.items()},
            **({"held": self.held} if self.held else {}),
            **({"held_since": to_iso(self.held_since)} if self.held_since else {}),
            **({"held_until": to_iso(self.held_until)} if self.held_until else {}),
            **({"coverage": list(self.coverage)} if self.coverage else {}),
            # A list in a list is nothing Firestore stores: one text each.
            **({"versions": [json.dumps(v) for v in self.versions]} if self.versions else {}),
            **({"listed_at": to_iso(self.listed_at)} if self.listed_at else {}),
            **({"pace": self.pace} if self.pace else {}),
            **({"unanswered": self.unanswered} if self.unanswered else {}),
            **({"prepared_alert": self.prepared_alert} if self.prepared_alert else {}),
            **({"engine": self.engine} if self.engine else {}),
            **({"failing_since": to_iso(self.failing_since)} if self.failing_since else {}),
            **({"episode_failures": self.episode_failures} if self.episode_failures else {}),
            **({"failure_alert": self.failure_alert} if self.failure_alert else {}),
            **({"failure_alert_tries": self.failure_alert_tries} if self.failure_alert_tries else {}),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> MonitorState:
        if not isinstance(raw, dict):
            return cls()
        targets = raw.get("targets")
        state = cls(
            last_check_at=parse_iso(raw.get("last_check_at")),
            last_success_at=parse_iso(raw.get("last_success_at")),
            check_count=int(raw.get("check_count", 0) or 0),
            success_count=int(raw.get("success_count", 0) or 0),
            consecutive_errors=int(raw.get("consecutive_errors", 0) or 0),
            last_error=raw.get("last_error", "") or "",
            last_error_kind=str(raw.get("last_error_kind", "") or ""),
            last_email_error=str(raw.get("last_email_error", "") or ""),
            held=str(raw.get("held", "") or ""),
            held_since=parse_iso(raw.get("held_since")),
            held_until=parse_iso(raw.get("held_until")),
            coverage=_three(raw.get("coverage")),
            versions=_versions(raw.get("versions")),
            listed_at=parse_iso(raw.get("listed_at")),
            pace=_share(raw.get("pace"), 1e4),
            unanswered=_share(raw.get("unanswered"), 1.0),
            prepared_alert=str(raw.get("prepared_alert", "") or ""),
            engine=dict(raw["engine"]) if isinstance(raw.get("engine"), dict) else {},
            failing_since=parse_iso(raw.get("failing_since")),
            episode_failures=int(raw.get("episode_failures", 0) or 0),
            failure_alert=str(raw.get("failure_alert", "") or ""),
            failure_alert_tries=int(raw.get("failure_alert_tries", 0) or 0),
            targets={
                k: TargetState.from_dict(v)
                for k, v in (targets.items() if isinstance(targets, dict) else [])
                if isinstance(v, dict)
            },
        )
        state.mark_clean()
        return state


def check_every(monitor: Monitor, state: MonitorState) -> int:
    """Minutes between checks as they really are: the chosen interval, or what
    the engine says it keeps for one of its monitors (its high-priority window
    is shorter, a spent quota longer)."""
    minutes = state.engine.get("effective_minutes") if monitor.on_engine else None
    return minutes if type(minutes) is int and minutes > 0 else monitor.interval_minutes


def load_state() -> dict[str, MonitorState]:
    return _cached("state", lambda: _backend().load_state())


def save_state(state: dict[str, MonitorState], *, mirror: bool = True,
               only: Iterable[str] | None = None, missing: set[str] | None = None,
               require: dict[str, Callable[[Monitor | None], str]] | None = None,
               rejected: dict[str, str] | None = None,
               expect: Iterable[str] | None = None) -> dict[str, str]:
    """``only`` (Firestore): write just these monitors' records, if changed.
    The JSON store writes its whole file from ``state`` either way.

    Returns ``{monitor_id: reason}`` for records *not* written: "missing"
    (the monitor no longer exists — the worker's Firestore store proves
    existence in the same transaction as the write) or a ``require`` check's
    reason (``require[id](monitor as stored now)`` returns '' to allow).
    Refusals are added to ``rejected`` as soon as they are known, even if a
    later write fails. Missing IDs are also added to ``missing``.

    ``expect`` (an alert's own writes): those records are written only if the
    store still holds exactly what each record's ``loaded_as`` says — read
    and written in one transaction (Firestore) or under one file lock
    (JSON). Otherwise "changed": another worker got there first, and the
    caller must not send."""
    invalidate_cache("state")
    wanted = None if only is None else set(only)
    guards = {mid: ms.observation_guard for mid, ms in state.items()
              if ms.observation_guard is not None and ms.is_dirty()
              and (wanted is None or mid in wanted)}
    guards.update(require or {})
    return _backend().save_state(state, mirror=mirror, only=wanted, missing=missing,
                                 require=guards or None, rejected=rejected,
                                 expect=set(expect) if expect else None) or {}


def sweep_orphan_states(candidates: list[str]) -> list[str]:
    """Worker only: delete the state records among ``candidates`` whose
    monitor no longer exists (proven absent in the deleting transaction).
    Returns the swept IDs."""
    invalidate_cache("state")
    return _backend().sweep_orphan_states(candidates)


def fetch_monitor(monitor_id: str) -> Monitor | None:
    """The monitor as the store holds it at this moment (None: gone). The
    worker reads it again before it accepts a check's result. Raises when
    the store cannot be read — an unverified monitor is not checked."""
    return _backend().fetch_monitor(monitor_id)


def load_worker_doc(name: str) -> dict[str, Any] | None:
    """A private, worker-only document (Firestore ``worker_runtime/<name>``)."""
    return _backend().load_worker_doc(name)


def save_worker_doc(name: str, fields: dict[str, Any]) -> None:
    _backend().save_worker_doc(name, fields)


def update_worker_doc(name: str, change: Callable[[dict[str, Any] | None], dict[str, Any] | None]
                      ) -> dict[str, Any] | None:
    """Atomic read-modify-write of a worker-only document (a Firestore
    transaction; a file lock locally). See the stores' own methods."""
    return _backend().update_worker_doc(name, change)


def worker_store() -> "_Store":
    """Where worker-only documents live for this process: the worker's own
    store. On a developer's machine (the local JSON files) that is the
    unscoped files whoever is signed in; a signed-in *Firestore* store is
    returned as it is — and refuses worker documents, so nothing in the app
    can read or write them (the BookMyShow gate then fails closed)."""
    store = _backend()
    if isinstance(store, _JsonStore) and store.uid is not None:
        return _JSON
    return store


def get_monitor_state(monitor_id: str) -> MonitorState:
    return load_state().get(monitor_id, MonitorState())


def load_states_for(monitor_ids: list[str]) -> dict[str, MonitorState]:
    """The freshest observed state of just these monitors.

    This is the live status panel's read, and it is deliberately none of the
    things a page load is. The worker writes a monitor's state minutes after
    the page was drawn — the first check lands, a theatre goes AVAILABLE —
    and an open browser has to show that without the person pressing refresh.
    A Streamlit fragment replays with the arguments it was *first* given, so
    re-rendering alone would show the same state forever; it has to ask.

    It is therefore not cached, and it does not disturb the cache: nothing
    here evicts monitors, history or settings, and the next full rerun reads
    what it always did. On Firestore this is one document read per displayed
    monitor — one request every thirty seconds for the rail's single active
    monitor, against the same pooled connection as everything else.
    """
    ids = [i for i in dict.fromkeys(monitor_ids) if i]
    if not ids:
        return {}
    return _backend().states_for(ids)


def clear_monitor_state(monitor_id: str, *, mirror: bool = True) -> None:
    invalidate_cache("state")
    _backend().clear_monitor_state(monitor_id, mirror=mirror)


# ──────────────────────────────────────────────────────────────────────────
# History (the right-rail "Recent history" list)
# ──────────────────────────────────────────────────────────────────────────
def load_history() -> list[dict[str, Any]]:
    """The signed-in person's history (Firestore), or the one global list (JSON)."""
    return _cached("history", lambda: _backend().load_history())


def record_history(monitor: Monitor, kind: str, message: str, *, mirror: bool = True,
                   at: datetime | None = None, extra: dict[str, Any] | None = None) -> None:
    """Append one line to the activity log — the monitor's owner's log.

    De-duplicated on (monitor, kind, message) within the last hour so a
    flapping check cannot flood the rail.
    """
    at = at or now_ist()
    invalidate_cache("history")
    store = _backend()
    for item in store.recent_history_for(monitor):
        if (
            item.get("monitor_id") == monitor.id
            and item.get("kind") == kind
            and item.get("message") == message
        ):
            seen = parse_iso(item.get("at"))
            if seen and (at - seen) < timedelta(hours=1):
                return
    store.append_history(monitor, {
        "monitor_id": monitor.id,
        "kind": kind,
        "message": message,
        "movie": monitor.movie.title,
        "language": monitor.movie.language,
        "poster_url": monitor.movie.poster_url,
        "targets": [t.label for t in monitor.targets],
        "at": to_iso(at),
        **(extra or {}),
    }, mirror=mirror)


__all__ = [
    "DUE_TOLERANCE_SECONDS",
    "HISTORY_LIMIT",
    "BackendReport",
    "MonitorState",
    "NEW_SHOWTIME_COOLDOWN",
    "READERS",
    "Scope",
    "TargetState",
    "VariantUpdate",
    "backend_name",
    "backend_report",
    "clear_monitor_state",
    "delete_all_monitors",
    "delete_monitor",
    "expire_due_monitors",
    "edit_monitor",
    "move_to_engine",
    "pause_monitor",
    "resume_monitor",
    "record_retry",
    "StoreWriteError",
    "EXTENSION_DAYS",
    "Extension",
    "extend_monitor_by",
    "extend_monitor",
    "record_first_check_problem",
    "may_create_monitors",
    "get_monitor",
    "get_monitor_state",
    "load_history",
    "load_many",
    "ACTIVE_MONITOR_LIMIT",
    "LIMIT_MESSAGE",
    "MonitorLimitError",
    "active_monitor_count",
    "active_monitor_limit",
    "load_monitors",
    "load_monitors_for_checking",
    "monitor_limit_reached",
    "load_settings",
    "load_state",
    "load_states_for",
    "purge_user_data",
    "invalidate_cache",
    "record_history",
    "save_monitors",
    "save_settings",
    "save_state",
    "set_scope_provider",
    "stop_monitor",
    "update_monitor_variants",
    "fetch_monitor",
    "sweep_orphan_states",
    "load_worker_doc",
    "save_worker_doc",
    "update_worker_doc",
    "worker_store",
    "upsert_monitor",
]
