"""BookMyShow work requested by unprivileged workflows, done by the worker job.

Why
---
Every BookMyShow request must pass the one authoritative rate-limit gate,
``worker_runtime/bookmyshow_cooldown`` in Firestore (``monitor.ratelimit``).
Only the worker's service account can reach it: the Firestore rules deny
every client, Firestore has no per-document IAM, and the key is full admin.
By policy (``tests/test_phase7_environments.py``) that key lives only in the
``production`` environment's jobs — never in the catalogue sync, URL
resolution or diagnostics workflows. So those workflows no longer talk to
BookMyShow at all. They *request* the work, and the worker job — already
authorised, already holding the gate — does it, through the same gate as
every monitor check.

The two halves
--------------
``request`` (in ``catalogue-sync.yml``, ``resolve-movie.yml``,
``bms-diagnose.yml``; no secret, no environment) validates the dispatch's
inputs and commits one small file, ``data/bms_requests/<id>.json``, to
``main``. The workflow then dispatches the worker. The file is the durable
request: a dispatch that GitHub's concurrency group supersedes loses
nothing, because whichever worker run comes next finds the file. A
scheduled catalogue sync needs no file at all: its "due" rule is a function
of time and ``data/catalogue.json`` (``tools/catalogue_due.py``), which the
runner evaluates itself.

``serve`` (in the worker job, beside the monitor segment) finds pending
requests and a due scheduled sync, and runs each one with the unchanged
entry point — ``sync_catalogue.py``, ``resolve_movie.py``,
``tools/bms_diagnose.py`` — in a separate clone of ``main`` (its own refs), as its
own process. Each entry point calls ``ratelimit.require`` first: the shared
Firestore gate, or nothing is sent (exit 2). A 429 stops it and pauses the
monitor checks too, and the other way round. Results (the catalogue files)
and the request's removal are committed from that worktree exactly as the
old workflows committed them, so the worker's own working tree and Git state
are never touched.

Pacing: a task starts only if its time budget (the old workflows' timeouts)
fits before the segment's end, so it can never hold the next segment back.
After the segment, if it ended at once (nothing to monitor), pending work is
drained until the job's deadline.

No credential, token or secret is read or written here; inputs are data,
validated and passed as argument lists (never through a shell).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[1]
REQUESTS_DIR = "data/bms_requests"
CATALOGUE_FILE = "data/catalogue.json"
SHOWTIMES_FILE = "data/showtimes.json"
#: The old workflows' timeouts: a task's budget, and the most it may run.
BUDGET = {"catalogue": timedelta(minutes=25), "resolve": timedelta(minutes=10),
          "diagnose": timedelta(minutes=15)}
#: The segment's length (bookmyshow-monitor.yml: --max-minutes 50) and the
#: job's hard limit (timeout-minutes 65, less setup and the final commit).
SEGMENT = timedelta(minutes=50)
JOB = timedelta(minutes=60)
#: A segment that ended this soon had nothing to monitor: no successor waits.
SHORT_SEGMENT = timedelta(minutes=3)
POLL_SECONDS = 20.0
#: ``monitor.ratelimit.require`` exits with this (instead of 0) when it finds
#: a shared pause in force, so the request is kept rather than counted done.
PAUSE_EXIT_ENV = "TICKETRADAR_PAUSE_EXIT_CODE"
PAUSED = 75
#: ...and this when the shared gate cannot be verified (fail closed): nothing
#: was sent, the request is kept, and the run reports the failure.
UNVERIFIED_EXIT_ENV = "TICKETRADAR_UNVERIFIED_EXIT_CODE"
UNVERIFIED = 76
#: ...and this when a catalogue sync kept partial work but did not finish
#: (sync_catalogue.py): its output is committed, the request stays queued.
INCOMPLETE_EXIT_ENV = "TICKETRADAR_INCOMPLETE_EXIT_CODE"
INCOMPLETE = 77
#: A catalogue request that did not finish is tried again no sooner than
#: this, and given up (reported) after this many attempts.
RETRY_GAP = timedelta(hours=1)
MAX_ATTEMPTS = 4
PUSH_ATTEMPTS = 3


_CITY = re.compile(r"^[a-z][a-z0-9-]{1,40}$")
_SPEC = re.compile(r"^[A-Za-z0-9:_.-]{0,120}$")
_ID = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[0-9]{1,20}-[0-9]{1,6}$")


class RequestError(ValueError):
    """A dispatch input that is not a well-formed request."""


def _is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _runner_worktree(path: Path, *, workspace: Path = ROOT) -> Path:
    """Accept only the dedicated clone path beneath this Actions runner's temp."""
    runner_temp = os.environ.get("RUNNER_TEMP")
    if not runner_temp:
        raise RequestError("RUNNER_TEMP is not configured; refusing to remove a worktree")
    temp = Path(runner_temp)
    expected = temp / "bms-requests"
    if path != expected or not temp.is_absolute() or ".." in temp.parts:
        raise RequestError("the worker worktree must be RUNNER_TEMP/bms-requests")
    if temp in (Path(temp.anchor), Path.home().resolve()):
        raise RequestError("RUNNER_TEMP must be a dedicated temporary directory")
    for checkout in (ROOT, workspace.resolve()):
        if expected == checkout or expected in checkout.parents or checkout in expected.parents:
            raise RequestError("the runner worktree overlaps a repository checkout")
    for entry in reversed((expected, *expected.parents)):
        try:
            info = entry.lstat()
        except FileNotFoundError:
            if entry == expected:
                continue
            raise RequestError("RUNNER_TEMP must already exist") from None
        if _is_link(info) or not stat.S_ISDIR(info.st_mode):
            raise RequestError("the runner worktree and its parents must be directories without links")
    if expected.resolve() != expected:
        raise RequestError("the runner worktree must use its canonical temporary path")
    return expected


def _text(value: str, *, limit: int, name: str) -> str:
    value = (value or "").strip()
    if len(value) > limit or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise RequestError(f"{name} is not a short, single line of text")
    return value


def validate(kind: str, fields: dict[str, object]) -> dict[str, object]:
    """The request's arguments, checked. Raises :class:`RequestError`."""
    if kind == "catalogue":
        city = _text(str(fields.get("city") or ""), limit=41, name="city")
        if city and not _CITY.match(city):
            raise RequestError("city is not a city slug")
        return {"city": city, "probe": bool(fields.get("probe")), "no_detail": bool(fields.get("no_detail"))}
    if kind == "resolve":
        url = _text(str(fields.get("url") or ""), limit=400, name="url")
        refresh_all = bool(fields.get("refresh_all"))
        if not url and not refresh_all:
            raise RequestError("give a url, or tick refresh_all")
        return {"url": "" if refresh_all else url, "refresh_all": refresh_all}
    if kind == "diagnose":
        city = _text(str(fields.get("city") or "hyderabad"), limit=41, name="city") or "hyderabad"
        if not _CITY.match(city):
            raise RequestError("city is not a city slug")
        group = _text(str(fields.get("group") or ""), limit=100, name="group")
        venue_url = _text(str(fields.get("venue_url") or ""), limit=120, name="venue_url")
        categories = _text(str(fields.get("categories") or ""), limit=120, name="categories")
        for name, value in (("venue_url", venue_url), ("categories", categories)):
            if not _SPEC.match(value):
                raise RequestError(f"{name} has characters it never needs")
        return {"city": city, "group": group, "venue_url": venue_url, "categories": categories}
    raise RequestError(f"unknown request kind {kind!r}")


def argv_for(kind: str, args: dict[str, object]) -> list[str]:
    """The unchanged entry point and its arguments, as the old workflows ran it."""
    if kind == "catalogue":
        if args.get("probe"):
            return ["sync_catalogue.py", "--probe", "--city", str(args.get("city") or "hyderabad")]
        out = ["sync_catalogue.py"]
        if args.get("city"):
            out += ["--city", str(args["city"])]
        if args.get("no_detail"):
            out.append("--no-detail")
        return out
    if kind == "resolve":
        return ["resolve_movie.py", "--refresh-all"] if args.get("refresh_all") else ["resolve_movie.py", str(args["url"])]
    if kind == "diagnose":
        return ["tools/bms_diagnose.py", "--city", str(args["city"]), "--group", str(args["group"]),
                "--venue-url", str(args["venue_url"]), "--categories", str(args["categories"])]
    raise RequestError(f"unknown request kind {kind!r}")


@dataclass(frozen=True)
class Request:
    id: str
    kind: str
    args: dict
    requested_at: str = ""
    #: Unfinished attempts so far, and when the last one ended (ISO, UTC).
    attempts: int = 0
    last_attempt_at: str = ""

    @property
    def path(self) -> str:
        return f"{REQUESTS_DIR}/{self.id}.json"

    def to_json(self) -> str:
        body = {"id": self.id, "kind": self.kind, "args": self.args, "requested_at": self.requested_at}
        if self.attempts:
            body.update(attempts=self.attempts, last_attempt_at=self.last_attempt_at)
        return json.dumps(body, indent=2, sort_keys=True) + "\n"

    def last_attempt(self) -> datetime | None:
        try:
            at = datetime.fromisoformat(self.last_attempt_at)
        except ValueError:
            return None
        return at if at.tzinfo is not None else None


def parse_request(text: str, name: str) -> Request:
    """A stored request, re-validated: the file is untrusted input."""
    raw = json.loads(text)
    if not isinstance(raw, dict) or raw.get("id") != name or not _ID.match(name):
        raise RequestError("not a request file")
    kind = str(raw.get("kind") or "")
    args = raw.get("args")
    if not isinstance(args, dict):
        raise RequestError("a request has no arguments")
    attempts = raw.get("attempts", 0)
    if isinstance(attempts, bool) or not isinstance(attempts, int) or not 0 <= attempts <= 100:
        raise RequestError("attempts is not a small count")
    last = raw.get("last_attempt_at") or ""
    if not isinstance(last, str) or len(last) > 40:
        raise RequestError("last_attempt_at is not a time")
    return Request(id=name, kind=kind, args=validate(kind, args), requested_at=str(raw.get("requested_at") or ""),
                   attempts=attempts, last_attempt_at=last)


def pending(root: Path) -> list[Request]:
    """The well-formed requests under ``root``, oldest first. A malformed file
    is reported and skipped (it is never run)."""
    folder = root / REQUESTS_DIR
    out = []
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        try:
            out.append(parse_request(path.read_text(encoding="utf-8"), path.stem))
        except (RequestError, ValueError, OSError) as exc:
            print(f"::warning::BookMyShow request {path.name} ignored: {exc}", flush=True)
    return out


# ── git ────────────────────────────────────────────────────────────────────
Git = Callable[..., subprocess.CompletedProcess]


def _git_in(root: Path, env: dict[str, str] | None = None) -> Git:
    def git(*args: str, check: bool = True) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-c", "gc.auto=0", *args], cwd=root, check=check, text=True,
                              capture_output=True, env=env)
    return git


def token_env(token: str) -> dict[str, str]:
    """Git's environment with the job token as an HTTP header for github.com,
    for these git commands only: the requester checks out with
    ``persist-credentials: false``, so the token is never kept in
    ``.git/config`` (nor put on a command line)."""
    import base64

    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    env = dict(os.environ)
    count = int(env.get("GIT_CONFIG_COUNT", "0") or 0)
    env.update({"GIT_CONFIG_COUNT": str(count + 1),
                f"GIT_CONFIG_KEY_{count}": "http.https://github.com/.extraheader",
                f"GIT_CONFIG_VALUE_{count}": f"AUTHORIZATION: basic {basic}"})
    return env


def push_commit(git: Git, message: str, *, branch: str = "main", sleep=time.sleep, remote: str = "origin") -> bool:
    """Commit what is staged and push it to ``branch``: rebased on the
    remote, upstream winning any conflict (as the old workflows did)."""
    if git("diff", "--cached", "--quiet", check=False).returncode == 0:
        return True
    git("-c", "user.name=github-actions[bot]",
        "-c", "user.email=github-actions[bot]@users.noreply.github.com", "commit", "-q", "-m", message)
    for attempt in range(1, PUSH_ATTEMPTS + 1):
        if (git("fetch", "-q", remote, branch, check=False).returncode == 0
                and git("rebase", "-q", "-X", "ours", "FETCH_HEAD", check=False).returncode == 0
                and git("push", "-q", remote, f"HEAD:{branch}", check=False).returncode == 0):
            return True
        git("rebase", "--abort", check=False)
        if attempt < PUSH_ATTEMPTS:
            sleep(attempt * 5)
    print(f"::error::could not push to {branch} after {PUSH_ATTEMPTS} attempts", flush=True)
    return False


# ── the requester (unprivileged workflows) ─────────────────────────────────
def request(kind: str, fields: dict[str, object], *, root: Path = ROOT, run_id: str = "", attempt: str = "1",
            now: datetime | None = None, git: Git | None = None, branch: str = "main") -> Request:
    """Validate, write and push one request. Raises on a bad input or a push
    that did not land (the workflow then fails, visibly)."""
    args = validate(kind, fields)
    now = now or datetime.now(timezone.utc)
    rid = f"{now.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}-{int(run_id or 0)}-{int(attempt or 1)}"
    req = Request(id=rid, kind=kind, args=args, requested_at=now.astimezone(timezone.utc).isoformat())
    path = root / req.path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(req.to_json(), encoding="utf-8")
    git = git or _git_in(root)
    git("add", req.path)
    if not push_commit(git, f"chore: request BookMyShow {kind} from the gated worker [skip ci]", branch=branch):
        raise RuntimeError("the request could not be pushed")
    print(f"[bms-requests] requested {kind} as {rid}; the worker job runs it through the shared "
          "BookMyShow rate-limit gate", flush=True)
    return req


# ── the runner (inside the worker job) ─────────────────────────────────────
@dataclass
class Runner:
    """Runs requested and scheduled BookMyShow work beside a monitor segment."""

    workspace: Path                      # the worker's checkout (kept current by its pulls)
    worktree: Path                       # a separate clone of main, for this work only
    stop_file: Path
    started: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)
    sleep: Callable[[float], None] = time.sleep
    execute: Callable[[list[str], Path, float], int] | None = None
    branch: str = "main"
    #: Git's environment for the clone: the checkout's GitHub auth header,
    #: passed per command (never written to the clone's config).
    git_env: dict | None = None
    done: set[str] = field(default_factory=set)
    scheduled_tried: bool = False
    failures: int = 0
    _clone_identity: tuple[int, int] | None = field(default=None, init=False, repr=False)

    # -- the clone ---------------------------------------------------------
    # A separate repository (objects borrowed from the worker's checkout via
    # alternates, refs entirely its own): nothing the runner fetches, rebases
    # or pushes can move a ref, FETCH_HEAD or index the worker's Git uses,
    # whatever Git version maps a URL to a configured remote.
    def _git(self) -> Git:
        return _git_in(self.worktree, self.git_env)

    def _claim_worktree(self) -> None:
        path = _runner_worktree(self.worktree, workspace=self.workspace)
        try:
            path.mkdir()
        except FileExistsError:
            raise RequestError("the runner worktree already exists; refusing to reuse it") from None
        info = path.lstat()
        self._clone_identity = (info.st_dev, info.st_ino)

    def _clean_worktree(self) -> None:
        if self._clone_identity is None:
            return
        path = _runner_worktree(self.worktree, workspace=self.workspace)
        try:
            info = path.lstat()
        except FileNotFoundError:
            self._clone_identity = None
            return
        if _is_link(info) or (info.st_dev, info.st_ino) != self._clone_identity:
            raise RequestError("the runner worktree was replaced; refusing to remove it")
        if os.name == "nt":
            # rmtree unlinks symlinks and junctions. Refuse other Windows
            # reparse tags before allowing it to descend into the tree.
            pending = [path]
            while pending:
                for child in pending.pop().iterdir():
                    info = child.lstat()
                    if _is_link(info):
                        if info.st_reparse_tag not in (stat.IO_REPARSE_TAG_SYMLINK,
                                                        stat.IO_REPARSE_TAG_MOUNT_POINT):
                            raise RequestError("unrecognised reparse point in the runner worktree")
                    elif stat.S_ISDIR(info.st_mode):
                        pending.append(child)

        def make_writable(function, child, exc):
            if isinstance(exc[1], FileNotFoundError):
                return
            if os.name != "nt" or not isinstance(exc[1], PermissionError):
                raise exc[1]
            info = os.lstat(child)
            if (_is_link(info) or function not in (os.unlink, os.rmdir)
                    or (function is os.unlink and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1))):
                raise exc[1]
            os.chmod(child, info.st_mode | stat.S_IWRITE)
            function(child)

        shutil.rmtree(path, onerror=make_writable)
        self._clone_identity = None

    def prepare(self) -> None:
        ws = _git_in(self.workspace)

        url = ws("remote", "get-url", "origin").stdout.strip()
        header = ws("config", "--get", "http.https://github.com/.extraheader", check=False).stdout.strip()
        if header and self.git_env is None:
            env = dict(os.environ)
            count = int(env.get("GIT_CONFIG_COUNT", "0") or 0)
            env.update({"GIT_CONFIG_COUNT": str(count + 1),
                        f"GIT_CONFIG_KEY_{count}": "http.https://github.com/.extraheader",
                        f"GIT_CONFIG_VALUE_{count}": header})
            self.git_env = env
        clone_error = ""
        for attempt in range(3):
            if attempt:
                self._clean_worktree()
                time.sleep(0.05)
            self._claim_worktree()
            result = ws("clone", "-q", "--shared", "--no-checkout",
                        str(self.workspace), str(self.worktree), check=False)
            if result.returncode == 0:
                clone_error = ""
                break
            clone_error = result.stderr or f"git clone exited {result.returncode}"
        if clone_error:
            raise RuntimeError(f"could not prepare runner worktree: {clone_error}")
        self._git()("remote", "set-url", "origin", url)
        self.refresh()

    def refresh(self) -> None:
        git = self._git()
        git("fetch", "-q", "origin", self.branch)
        git("checkout", "-q", "--detach", "-f", "FETCH_HEAD")
        git("clean", "-q", "-fd", "--", "data")

    # -- what is due -------------------------------------------------------
    def _scheduled_due(self, root: Path) -> bool:
        if self.scheduled_tried:
            return False
        sys.path.insert(0, str(ROOT / "tools"))
        try:
            import catalogue_due
        finally:
            sys.path.pop(0)
        due, why = catalogue_due.is_due(root / CATALOGUE_FILE, "worker", self.clock())
        if due:
            print(f"[bms-requests] scheduled catalogue sync due — {why}", flush=True)
        return due

    def next_task(self) -> Request | None:
        """Requests first (oldest), then a due scheduled sync — evaluated on
        what this process last saw, then confirmed on a fresh ``main``."""
        candidates = [r for r in pending(self.workspace) + pending(self.worktree)
                      if r.id not in self.done and self._ready(r)]
        if not candidates and not self._scheduled_due(self.worktree):
            return None
        self.refresh()
        for req in pending(self.worktree):
            if req.id not in self.done and self._ready(req):
                return req
        if self._scheduled_due(self.worktree):
            return Request(id="", kind="catalogue", args={"city": "", "probe": False, "no_detail": False})
        self.done.update(r.id for r in candidates)        # already served (by an earlier run)
        return None

    def _ready(self, req: Request) -> bool:
        """An unfinished request waits ``RETRY_GAP`` after its last attempt."""
        last = req.last_attempt() if req.attempts else None
        return last is None or self.clock() - last >= RETRY_GAP

    # -- time --------------------------------------------------------------
    def stopped(self) -> bool:
        return self.stop_file.exists()

    def drain(self) -> bool:
        """After the segment: carry on only if it ended at once (nothing to
        monitor, so no successor is waiting behind this job)."""
        try:
            return self.stop_file.read_text(encoding="utf-8").strip() == "drain"
        except OSError:
            return False

    def may_start(self, kind: str) -> bool:
        now = self.clock()
        if self.stopped():
            limit = self.started + JOB if self.drain() else now     # stop: start nothing new
        else:
            limit = self.started + SEGMENT
        return now + BUDGET[kind] <= limit

    # -- doing it ----------------------------------------------------------
    def _execute(self, argv: list[str], cwd: Path, timeout: float) -> int:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GMAIL_")}
        env["PYTHONUNBUFFERED"] = "1"
        env[PAUSE_EXIT_ENV] = str(PAUSED)
        env[UNVERIFIED_EXIT_ENV] = str(UNVERIFIED)
        env[INCOMPLETE_EXIT_ENV] = str(INCOMPLETE)
        try:
            return subprocess.run([sys.executable, *argv], cwd=cwd, env=env, timeout=timeout).returncode
        except subprocess.TimeoutExpired:
            print(f"::warning::{argv[0]} ran out of its {timeout / 60:.0f}-minute budget", flush=True)
            return 124

    def run_one(self, req: Request) -> int:
        argv = argv_for(req.kind, req.args)
        what = req.id or "scheduled"
        print(f"::group::BookMyShow {req.kind} ({what}): {' '.join(argv[:1])}", flush=True)
        code = (self.execute or self._execute)(argv, self.worktree, BUDGET[req.kind].total_seconds())
        print("::endgroup::", flush=True)
        if code in (PAUSED, UNVERIFIED):
            # Nothing was sent: a shared pause was in force, or the shared
            # gate could not be verified (failed closed). Kept for the next run.
            if code == UNVERIFIED:
                self.failures += 1
                print(f"::error::BookMyShow {req.kind} ({what}) not run: the shared rate-limit gate could "
                      "not be verified (failed closed); it stays queued", flush=True)
            else:
                print(f"[bms-requests] BookMyShow {req.kind} ({what}) waits: the shared rate-limit pause "
                      "is in force; it stays queued", flush=True)
            if req.id:
                self.done.add(req.id)
            else:
                self.scheduled_tried = True
            return code
        git = self._git()
        if req.kind in ("catalogue", "resolve"):
            # Whatever was read is kept, finished or not.
            for path in (CATALOGUE_FILE, SHOWTIMES_FILE):
                if (self.worktree / path).exists():
                    git("add", path)
        # A catalogue sync that did not finish (or failed) is not counted
        # done: its request stays queued for a later attempt.
        unfinished = req.kind == "catalogue" and code != 0
        kept = False
        if req.id:
            self.done.add(req.id)            # not again in this job, either way
            if unfinished and req.attempts + 1 < MAX_ATTEMPTS:
                retry = Request(id=req.id, kind=req.kind, args=req.args, requested_at=req.requested_at,
                                attempts=req.attempts + 1, last_attempt_at=self.clock().isoformat())
                (self.worktree / req.path).write_text(retry.to_json(), encoding="utf-8")
                git("add", req.path)
                kept = True
            else:
                git("rm", "-q", "--ignore-unmatch", req.path)
        else:
            self.scheduled_tried = True
        message = {"catalogue": "chore: sync movie catalogue [skip ci]",
                   "resolve": "chore: update movie catalogue [skip ci]",
                   "diagnose": "chore: complete a BookMyShow diagnostics request [skip ci]"}[req.kind]
        if unfinished:
            message = "chore: sync movie catalogue (incomplete; kept what was read) [skip ci]"
        pushed = push_commit(git, message, branch=self.branch, sleep=self.sleep)
        if (code != 0 and code != INCOMPLETE) or not pushed:
            self.failures += 1
            print(f"::error::BookMyShow {req.kind} ({what}) ended with exit code {code}"
                  + ("" if pushed else "; its result could not be pushed")
                  + ("; it stays queued" if kept else ""), flush=True)
        elif code == INCOMPLETE:
            print(f"::warning::BookMyShow {req.kind} ({what}) incomplete: what was read is kept; "
                  + (f"the request stays queued (attempt {req.attempts + 1} of {MAX_ATTEMPTS})" if kept
                     else "the slot stays due" if not req.id
                     else f"given up after {MAX_ATTEMPTS} attempts"), flush=True)
        else:
            print(f"[bms-requests] BookMyShow {req.kind} ({what}) done", flush=True)
        if req.id and unfinished and not kept:
            self.failures += 1
            print(f"::error::BookMyShow {req.kind} ({what}) did not finish after {MAX_ATTEMPTS} attempts; "
                  "it is removed from the queue", flush=True)
        return code

    def serve(self) -> int:
        try:
            return self._serve()
        finally:
            self._clean_worktree()

    def _serve(self) -> int:
        self.prepare()
        while True:
            if self.clock() >= self.started + JOB:
                break
            task = self.next_task()
            if task is None:
                if self.stopped():
                    break
                self.sleep(POLL_SECONDS)
                continue
            if not self.may_start(task.kind):
                if self.stopped():
                    print(f"[bms-requests] BookMyShow {task.kind} ({task.id or 'scheduled'}) left for the "
                          "next run: its time budget does not fit in this one", flush=True)
                    break
                # Not before the segment ends: wait for it (no fetching meanwhile).
                while not self.stopped() and self.clock() < self.started + JOB:
                    self.sleep(POLL_SECONDS)
                continue
            self.run_one(task)
        self.pass_on()
        return 1 if self.failures else 0

    def pass_on(self) -> None:
        """At the end: what the segment's watches read, for the pages
        (``monitor.handoff``). It requests nothing. One commit at most, and
        none when there is no news. Never a failure of the run: what is lost
        here is read again by a sync."""
        answers = Path(os.environ.get("RUNNER_TEMP", "")) / "ticketradar-answers"
        if not os.environ.get("RUNNER_TEMP") or not any(answers.glob("show-*.json")):
            return
        try:
            self.refresh()
            if (self.execute or self._execute)(["sync_catalogue.py", "--from-watches"], self.worktree, 120.0) != 0:
                return
            git = self._git()
            for path in (CATALOGUE_FILE, SHOWTIMES_FILE):
                if (self.worktree / path).exists():
                    git("add", path)
            if git("diff", "--cached", "--quiet", check=False).returncode == 0:
                return
            done = push_commit(git, "chore: showtimes the watches read [skip ci]", branch=self.branch, sleep=self.sleep)
            print("[bms-requests] the watches' answers are written for the pages" if done else
                  "::warning::the watches' answers could not be pushed; a sync reads them again", flush=True)
        except Exception as exc:  # noqa: BLE001 - never worth the run
            print(f"::warning::the watches' answers were not written for the pages ({type(exc).__name__})", flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BookMyShow work through the worker's shared gate")
    sub = parser.add_subparsers(dest="command", required=True)
    req = sub.add_parser("request", help="(unprivileged) record one request on main")
    req.add_argument("kind", choices=sorted(BUDGET))
    srv = sub.add_parser("serve", help="(worker job) run requests beside the segment")
    srv.add_argument("--worktree", required=True, type=Path)
    srv.add_argument("--stop-file", required=True, type=Path)
    args = parser.parse_args(argv)

    branch = os.environ.get("GITHUB_REF_NAME") or "main"
    if branch != "main":
        # Requests are served from main only, by the worker's production job.
        print(f"::error::BookMyShow requests are served from main only (this run is on {branch!r})")
        return 2
    if args.command == "request":
        fields = {name: os.environ.get(f"INPUT_{name.upper()}", "") for name in
                  ("city", "url", "group", "venue_url", "categories")}
        for flag in ("probe", "no_detail", "refresh_all"):
            fields[flag] = os.environ.get(f"INPUT_{flag.upper()}", "").lower() == "true"
        token = os.environ.get("GH_TOKEN", "")
        try:
            request(args.kind, fields, run_id=os.environ.get("GITHUB_RUN_ID", "0"),
                    attempt=os.environ.get("GITHUB_RUN_ATTEMPT", "1"),
                    git=_git_in(ROOT, token_env(token)) if token else None)
        except RequestError as exc:
            print(f"::error::{exc}")
            return 1
        return 0
    try:
        worktree = _runner_worktree(args.worktree)
        runner = Runner(workspace=ROOT, worktree=worktree, stop_file=args.stop_file)
        return runner.serve()
    except RequestError as exc:
        print(f"::error::{exc}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
