"""JSON persistence, shared by the Streamlit UI and the GitHub Actions worker.

Design: the repository *is* the database. ``data/*.json`` is the single source
of truth; the worker reads it from its checkout and commits updates back, and
the UI mirrors its writes to GitHub through the API so a Streamlit Cloud
instance (which has an ephemeral filesystem) does not lose them.

This is the same shape as the job-tracker's ``config_store``, adapted: the
mirroring is centralised in one place here rather than repeated per file, and
writes are atomic so a crashed run can't leave a half-written monitor list.
"""

from __future__ import annotations

import contextvars
import json
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = REPO_ROOT / "data"

MONITORS_FILE = DATA_DIR / "monitors.json"
STATE_FILE = DATA_DIR / "state.json"
CATALOGUE_FILE = DATA_DIR / "catalogue.json"
HISTORY_FILE = DATA_DIR / "history.json"
SETTINGS_FILE = DATA_DIR / "settings.json"
#: When the worker last re-listed a city on its own (see ``monitor.discovery``).
#: Worker-owned, like ``state.json``; the catalogue sync never touches it.
DISCOVERY_FILE = DATA_DIR / "discovery.json"

GITHUB_REPO = os.environ.get("TICKETRADAR_REPO", "manojanumolu/movie-ticket-radar")

DEFAULTS: dict[str, Any] = {
    "monitors.json": [],
    "state.json": {},
    "catalogue.json": {"movies": [], "updated_at": None},
    "history.json": [],
    "settings.json": {"notify_email": "", "default_interval": 10},
    "discovery.json": {},
    # PVR INOX's catalogue, kept apart from BookMyShow's (``catalogue_file``).
    "catalogue_pvr_inox.json": {"movies": [], "updated_at": None},
}


# ──────────────────────────────────────────────────────────────────────────
# Local IO
# ──────────────────────────────────────────────────────────────────────────
def _default_for(path: Path) -> Any:
    return json.loads(json.dumps(DEFAULTS.get(path.name, {})))


def read_json(path: Path) -> Any:
    """Read a data file, falling back to its default.

    A corrupted file must not take the app down — a monitor list that fails to
    parse is reported as empty, and the next successful write repairs it.
    """
    try:
        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return _default_for(path)
    except (json.JSONDecodeError, OSError) as exc:
        print(f"[store] {path.name} unreadable ({exc}); using default")
        return _default_for(path)


# ──────────────────────────────────────────────────────────────────────────
# Local-write freshness, on disk (survives a restart; shared by processes)
# ──────────────────────────────────────────────────────────────────────────
# For each data file, a small marker in this user's state folder — outside
# any repository, so nothing new ever appears for git to commit, and kept
# across restarts and reboots (``_marker_dir``) — records, for that file:
#
# * ``generation`` — bumped by every local write and every read-through
#   replacement, so a read-through can tell a write that landed while it was
#   fetching, in this process or another;
# * ``pending`` — the SHA-256 of a local write GitHub is not verified to
#   hold, or null. The read-through never replaces a file while it is set,
#   unless GitHub's copy is exactly the local file (then it clears).
#
# It is read and written only under the data file's own OS lock. A local
# write records itself as pending *before* replacing the data file, so a
# process stopping at any point leaves the file protected; ``pending`` is
# cleared only once GitHub was read back holding exactly the current file.
def _marker_dir() -> Path:
    """Where markers live: ``TICKETRADAR_STATE_DIR`` if set; else this
    user's persistent state folder (Windows ``%LOCALAPPDATA%``, otherwise
    ``$XDG_STATE_HOME`` or ``~/.local/state``); else the temp folder."""
    override = os.environ.get("TICKETRADAR_STATE_DIR")
    if override:
        candidates = [Path(override)]
    elif os.name == "nt":
        candidates = [Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "ticketradar"]
    else:
        candidates = [Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "ticketradar"]
    candidates.append(Path(tempfile.gettempdir()) / "ticketradar-state")
    for base in candidates:
        folder = base / "markers"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            return folder
        except OSError:
            continue
    raise OSError("no writable folder for the local-write markers")


def _marker_path(path: Path) -> Path:
    import hashlib

    key = os.path.normcase(os.path.abspath(str(path)))
    return _marker_dir() / f"{Path(key).name}.{hashlib.sha256(key.encode('utf-8')).hexdigest()[:24]}.json"


def _sha(body: str) -> str:
    import hashlib

    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _read_marker(path: Path) -> dict[str, Any]:
    """The marker (caller holds the lock). An unreadable marker is treated as
    pending — the conservative side: the local file is kept."""
    marker = _marker_path(path)
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("generation"), int):
            return {"generation": data["generation"], "pending": data.get("pending")}
    except FileNotFoundError:
        return {"generation": 0, "pending": None}
    except (OSError, ValueError):
        pass
    return {"generation": 0, "pending": "unknown"}


def _write_marker(path: Path, marker: dict[str, Any]) -> None:
    """Durably (fsync, then atomic replace); caller holds the lock."""
    target = _marker_path(path)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(marker, fh)
            fh.flush()
            os.fsync(fh.fileno())
        _replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _local_body(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def local_pending(path: Path) -> bool:
    """Whether ``path`` holds a local write GitHub is not verified to hold."""
    from config import filelock

    with filelock.locked(path):
        return _read_marker(path)["pending"] is not None


def _replace(tmp: str, path: Path) -> None:
    """``os.replace``, retried briefly: on Windows a reader holding the file
    open makes the replacement fail with PermissionError for a moment."""
    for attempt in range(20):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if os.name != "nt" or attempt == 19:
                raise
            time.sleep(0.05)


def write_json(path: Path, payload: Any, *, mirror: bool = True, message: str = "") -> None:
    """Write atomically, then optionally mirror to GitHub.

    Under the file's lock (re-entrant: a caller already holding it for a
    read-modify-write keeps it): the on-disk marker first records this body
    as a pending local write and moves the generation on, then the data file
    is replaced — so no writer lands in another's middle, and the
    read-through (any process, before or after a restart) never replaces
    this write with an older repository copy. The mirror runs after the lock
    is released and clears ``pending`` only when GitHub verifiably holds it."""
    from config import filelock, readonly

    readonly.refuse(path.name)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"

    with filelock.locked(path):
        marker = _read_marker(path)
        _write_marker(path, {"generation": marker["generation"] + 1, "pending": _sha(body)})
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(body)
            _replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    if mirror:
        publish(path, message or f"chore: update {path.name}")


#: How many times one publication follows a file that keeps changing.
PUBLISH_ROUNDS = 3


#: ``publish_status`` answers: "published" (GitHub verifiably holds the
#: file; pending cleared), "nothing-pending", "failed" (GitHub refused or
#: could not be read back; still pending, retried later) and "inconsistent"
#: (the local file is not the body the pending marker recorded — see below).
PUBLISHED, NOTHING_PENDING, PUBLISH_FAILED, INCONSISTENT = "published", "nothing-pending", "failed", "inconsistent"


def publish(path: Path, message: str) -> bool:
    """True when nothing is owed to GitHub for ``path`` any more."""
    return publish_status(path, message) in (PUBLISHED, NOTHING_PENDING)


def publish_status(path: Path, message: str) -> str:
    """Mirror ``path``'s local content to GitHub and clear its pending marker
    once GitHub verifiably holds exactly that content.

    Publications of one file are serialized across processes by a separate
    publish lock (the data lock is never held across the network). Each
    round, under the data lock, reads the pending marker and the file and
    publishes only if the file's hash is the one the marker recorded: a
    process that died after recording a write but before replacing the file
    leaves the *old* body under a marker naming the new one, and that old
    body is never pushed (it could overwrite newer data on GitHub). Such a
    file is reported "inconsistent" with the marker kept exactly as found,
    for explicit recovery — nothing guesses which body was meant.

    Otherwise it pushes that exact body, reads it back from GitHub, and only
    then — under the data lock again, and only if the file is still that
    body — clears ``pending``. A file changed meanwhile is published again
    (the newer version). Any failure or doubt leaves ``pending`` set."""
    from config import filelock

    with filelock.locked(Path(str(path) + ".publish")):
        for _ in range(PUBLISH_ROUNDS):
            with filelock.locked(path):
                marker = _read_marker(path)
                body = _local_body(path)
                if marker["pending"] is None:
                    return NOTHING_PENDING
                if body is None or _sha(body) != marker["pending"]:
                    print(f"::warning::[store] {path.name}: the local file is not the write its pending marker "
                          "recorded (a writer stopped midway); not published, marker kept for recovery",
                          flush=True)
                    return INCONSISTENT
            if not push_to_github(path, body, message) or _remote_body(path) != body:
                return PUBLISH_FAILED                              # failed or unverified: still pending
            with filelock.locked(path):
                if _local_body(path) == body:
                    marker = _read_marker(path)
                    _write_marker(path, {"generation": marker["generation"], "pending": None})
                    return PUBLISHED
            # Changed while publishing: the newer version gets its turn now.
    return PUBLISH_FAILED


def _remote_body(path: Path) -> str | None:
    """GitHub's copy of ``path``, read back now; None when it cannot be read."""
    if running_in_actions():
        return None
    token = github_token()
    if not token:
        return None
    try:
        from github import Github

        rel = path.relative_to(REPO_ROOT).as_posix()
        return Github(token).get_repo(GITHUB_REPO).get_contents(rel).decoded_content.decode("utf-8")
    except Exception as exc:  # noqa: BLE001 - unverified: the marker stays pending
        print(f"[store] could not read {path.name} back from GitHub: {type(exc).__name__}")
        return None


# ──────────────────────────────────────────────────────────────────────────
# GitHub mirroring
# ──────────────────────────────────────────────────────────────────────────
def github_token() -> str:
    """Token from the environment, or from Streamlit secrets when in the UI."""
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    if token:
        return token.strip()
    try:  # only present when running inside Streamlit
        import streamlit as st

        return str(st.secrets.get("GH_TOKEN", "")).strip()
    except Exception:
        return ""


def running_in_actions() -> bool:
    return os.environ.get("GITHUB_ACTIONS", "").lower() == "true"


#: Bookkeeping for the UI's read-through (see ``sync_from_github``).
_last_sync_at = 0.0
_mirror_broken = False
#: What the most recent mirror attempt did — the UI reads this right after a
#: write to know whether a commit (and therefore a push-triggered worker run)
#: actually happened. ``{"ok", "committed", "error", "path"}``.
_last_mirror: dict[str, Any] = {"ok": False, "committed": False, "error": "", "path": ""}


def last_mirror() -> dict[str, Any]:
    return dict(_last_mirror)


def push_to_github(path: Path, body: str, message: str) -> bool:
    """Mirror one data file into the repo. Best effort — never raises.

    Skipped inside GitHub Actions: the workflow commits the whole data
    directory in one commit at the end of the run, and doing both would race.
    """
    global _last_sync_at, _mirror_broken, _last_mirror
    _last_mirror = {"ok": False, "committed": False, "error": "", "path": path.name}
    if running_in_actions():
        return False
    token = github_token()
    if not token:
        _last_mirror["error"] = "No GH_TOKEN configured."
        return False
    try:
        from github import Github, GithubException

        repo = Github(token).get_repo(GITHUB_REPO)
        rel = path.relative_to(REPO_ROOT).as_posix()
        try:
            existing = repo.get_contents(rel)
            if existing.decoded_content.decode("utf-8") == body:
                _mirror_broken = False
                _last_mirror["ok"] = True
                return True  # identical; skip the commit
            repo.update_file(rel, message, body, existing.sha)
        except GithubException:
            repo.create_file(rel, message, body)
        # The repo now matches what we just wrote; don't immediately pull it
        # back over ourselves.
        _last_sync_at = time.monotonic()
        _mirror_broken = False
        _last_mirror.update(ok=True, committed=True)
        return True
    except Exception as exc:  # noqa: BLE001 - mirroring is never fatal
        print(f"[store] GitHub mirror failed for {path.name}: {exc}")
        # A local write that never reached the repo must not be overwritten
        # by the next read-through, or a monitor could vanish from the UI.
        _mirror_broken = True
        _last_mirror["error"] = explain_github_error(exc)
        return False


def explain_github_error(exc: BaseException) -> str:
    """Turn PyGithub's JSON blob into the one sentence a person needs."""
    text = str(exc)
    if "Resource not accessible by personal access token" in text or "403" in text[:5]:
        return ("GitHub refused (403): the GH_TOKEN doesn't have permission for this. "
                "It should be a fine-grained PAT for this repository only, with "
                "Actions: read & write (nothing else is needed).")
    if "Bad credentials" in text or text.startswith("401"):
        return "GitHub rejected the GH_TOKEN (401): it is invalid or expired."
    if "Not Found" in text or text.startswith("404"):
        return "GitHub answered 404: the repository or workflow was not found for this token."
    # Anything else is GitHub's own error body. It goes to the log, where the
    # owner reads it; the page gets a sentence that names the kind of failure
    # and nothing GitHub said about the repository or the request.
    print(f"[github] {type(exc).__name__}: {text[:300]}", flush=True)
    return f"GitHub answered with an error ({type(exc).__name__}). Try again in a moment."


#: The files the UI reads that somebody else writes: the worker owns
#: ``state.json`` and appends to ``history.json``, and flips monitors to
#: EXPIRED in ``monitors.json``.
SYNCED_FILES = ("monitors.json", "state.json", "history.json")


def sync_from_github(*, ttl: float = 20.0, force: bool = False) -> bool:
    """Pull the worker's latest observations into the local data files.

    The worker commits every check to the repository; a Streamlit Cloud
    container only sees those commits when it is redeployed. Reading through
    to the repo (rate-limited by ``ttl``) is what keeps "Last checked" honest
    on any host. Returns True when a fetch actually happened.
    """
    global _last_sync_at
    if running_in_actions() or _mirror_broken:
        return False
    token = github_token()
    if not token:
        return False
    now = time.monotonic()
    if not force and now - _last_sync_at < ttl:
        return False
    _last_sync_at = now
    try:
        from github import Github

        repo = Github(token).get_repo(GITHUB_REPO)
        for name in SYNCED_FILES:
            path = DATA_DIR / name
            rel = path.relative_to(REPO_ROOT).as_posix()
            path.parent.mkdir(parents=True, exist_ok=True)
            from config import filelock

            # Noted before the fetch, from the on-disk marker: a local write
            # (by any process) landing while the copy is in flight makes it stale.
            with filelock.locked(path):
                seen_generation = _read_marker(path)["generation"]
            try:
                body = repo.get_contents(rel).decoded_content.decode("utf-8")
                json.loads(body)  # never replace a good file with a broken one
            except Exception as exc:  # noqa: BLE001
                print(f"[store] read-through skipped {name}: {exc}")
                continue
            # The same lock as every local writer: the read-through never
            # lands in the middle of a read-modify-write.
            with filelock.locked(path):
                marker = _read_marker(path)
                if marker["generation"] != seen_generation:
                    # Written locally while this copy was being fetched: the
                    # copy is older than the file. Never written over it.
                    print(f"[store] read-through skipped {name}: changed locally during the fetch")
                    continue
                local = _local_body(path)
                if marker["pending"] is not None:
                    if local is None or body != local:
                        # A local change GitHub does not hold (yet): kept.
                        print(f"[store] read-through skipped {name}: a local change is not in the repository yet")
                        continue
                    # GitHub holds exactly the local file: no longer pending.
                    _write_marker(path, {"generation": marker["generation"], "pending": None})
                    continue
                if local != body:
                    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fh.write(body)
                    _replace(tmp, path)
                    _write_marker(path, {"generation": marker["generation"] + 1, "pending": None})
        return True
    except Exception as exc:  # noqa: BLE001 - reading through is never fatal
        print(f"[store] read-through failed: {exc}")
        return False


def github_status() -> tuple[bool, str]:
    """(connected, human message) — surfaced in the UI's Settings page."""
    if running_in_actions():
        return True, "Running inside GitHub Actions."
    if not github_token():
        return False, "No GH_TOKEN configured — monitors are saved locally only."
    try:
        from github import Github

        repo = Github(github_token()).get_repo(GITHUB_REPO)
        return True, f"Connected to {repo.full_name}."
    except Exception as exc:  # noqa: BLE001
        return False, f"GitHub unreachable: {exc}"


MONITOR_WORKFLOW = "bookmyshow-monitor.yml"

#: Set only by ``monitor.dispatch`` once it has decided the signed-in person
#: may start this workflow. Outside GitHub Actions nothing else can dispatch:
#: a code path that forgot to ask is refused here, not trusted.
_DISPATCH_GRANT: contextvars.ContextVar[bool] = contextvars.ContextVar("tr_dispatch_grant", default=False)


@contextmanager
def dispatch_grant():
    """The authorisation layer's (``monitor.dispatch``) — and only its —
    way to say "this dispatch was checked"."""
    token = _DISPATCH_GRANT.set(True)
    try:
        yield
    finally:
        _DISPATCH_GRANT.reset(token)


def dispatch_workflow(workflow: str, inputs: dict[str, str] | None = None, ref: str = "") -> tuple[bool, str]:
    """Trigger a workflow_dispatch run. Never raises.

    Used by the UI to start a check the moment a monitor is created, and by
    the worker to hand over to its next segment. Inside Actions the token is
    the run's own ``GITHUB_TOKEN`` (needs ``permissions: actions: write``);
    from the UI it is the configured PAT — a fine-grained token for this one
    repository with *Actions: read and write* and nothing else (without it
    GitHub answers 403 and the monitor simply waits for the schedule, which
    the caller reports honestly). Outside Actions the call must come through
    ``monitor.dispatch`` (see :func:`dispatch_grant`).
    """
    if not running_in_actions() and not _DISPATCH_GRANT.get():
        # From the app, only through ``monitor.dispatch``, which checks who
        # is asking (an admin, or the owner of the one monitor named).
        print(f"[store] refused an unauthorised dispatch of {workflow}", flush=True)
        return False, "Not allowed: you can't start that from here."
    token = github_token()
    if not token:
        return False, "No GH_TOKEN configured."
    ref = ref or os.environ.get("GITHUB_REF_NAME", "") or "main"
    try:
        from github import Github

        repo = Github(token).get_repo(GITHUB_REPO)
        wf = repo.get_workflow(workflow)
        ok = wf.create_dispatch(ref, {k: str(v) for k, v in (inputs or {}).items()})
        return bool(ok), "Workflow started." if ok else "GitHub refused the dispatch."
    except Exception as exc:  # noqa: BLE001
        return False, f"Could not start workflow: {explain_github_error(exc)}"


def request_check_now(monitor_id: str = "", *, force: bool = True) -> tuple[bool, str]:
    """Ask the worker to run right now instead of waiting for the schedule.

    ``monitor_id`` narrows the *first* pass of the run to that monitor so a
    brand-new alert is checked within seconds of being saved; the run then
    keeps serving every active monitor at its own interval.
    """
    inputs = {"force": "true" if force else "false", "dry_run": "false",
              "monitor_id": monitor_id or ""}
    return dispatch_workflow(MONITOR_WORKFLOW, inputs)


# ──────────────────────────────────────────────────────────────────────────
# Typed accessors
# ──────────────────────────────────────────────────────────────────────────
def load_settings() -> dict[str, Any]:
    data = read_json(SETTINGS_FILE)
    return {**DEFAULTS["settings.json"], **(data if isinstance(data, dict) else {})}


def save_settings(settings: dict[str, Any], *, mirror: bool = True) -> None:
    write_json(SETTINGS_FILE, settings, mirror=mirror, message="chore: update settings")


def catalogue_file(platform: str = "bookmyshow") -> Path:
    """Where a platform's catalogue lives. BookMyShow keeps
    ``data/catalogue.json``; any other platform gets a file of its own, so
    one platform's movies, theatres and formats can never appear in the
    other's pickers."""
    if not platform or platform == "bookmyshow":
        return CATALOGUE_FILE
    return DATA_DIR / f"catalogue_{platform}.json"


def load_catalogue(platform: str = "bookmyshow") -> dict[str, Any]:
    path = catalogue_file(platform)
    data = read_json(path)
    if not isinstance(data, dict):
        return _default_for(path)
    data.setdefault("movies", [])
    return data


def save_catalogue(catalogue: dict[str, Any], *, mirror: bool = True, platform: str = "bookmyshow") -> None:
    write_json(catalogue_file(platform), catalogue, mirror=mirror, message="chore: update movie catalogue")


def load_discovery() -> dict[str, Any]:
    data = read_json(DISCOVERY_FILE)
    return data if isinstance(data, dict) else {}


def save_discovery(discovery: dict[str, Any], *, mirror: bool = True) -> None:
    write_json(DISCOVERY_FILE, discovery, mirror=mirror, message="chore: update discovery clock")


def load_history() -> list[dict[str, Any]]:
    data = read_json(HISTORY_FILE)
    return data if isinstance(data, list) else []


def save_history(history: list[dict[str, Any]], *, mirror: bool = True) -> None:
    write_json(HISTORY_FILE, history[:50], mirror=mirror, message="chore: update history")


__all__ = [
    "CATALOGUE_FILE",
    "DATA_DIR",
    "DISCOVERY_FILE",
    "GITHUB_REPO",
    "HISTORY_FILE",
    "MONITORS_FILE",
    "MONITOR_WORKFLOW",
    "REPO_ROOT",
    "SETTINGS_FILE",
    "STATE_FILE",
    "catalogue_file",
    "dispatch_workflow",
    "explain_github_error",
    "github_status",
    "last_mirror",
    "github_token",
    "load_catalogue",
    "load_discovery",
    "load_history",
    "load_settings",
    "read_json",
    "request_check_now",
    "running_in_actions",
    "save_catalogue",
    "save_discovery",
    "save_history",
    "save_settings",
    "sync_from_github",
    "write_json",
]
