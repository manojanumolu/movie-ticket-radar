"""Catalogue sync, URL resolution and diagnostics through the worker job's gate.

The three workflows hold no production secret (``test_phase7_environments``),
and the shared BookMyShow rate-limit gate is reachable only with the
worker's service account. So they request the work (``tools/bms_requests.py
request``), and the worker job runs it (``serve``) through the same gate as
every monitor check.

These run the production architecture end to end, with no network:

* a bare ``origin`` and a clone of it as the worker's checkout, from the
  repository's own files;
* the runner's real clone of ``main`` (refs of its own), its real commits and pushes;
* each entry point (``sync_catalogue.py``, ``resolve_movie.py``,
  ``tools/bms_diagnose.py``) as its own OS process, from that worktree
  (``tests/bms_request_child.py``), against a gate store every process of
  the test shares — the local JSON store here; the Firestore emulator in
  ``tests/test_rate_limit_emulator.py``;
* worker monitor reads as separate OS processes (``tests/rate_limit_procs.py``).

BookMyShow is an in-memory answer that logs every request that reaches it.
"""
from __future__ import annotations

import ast
import json
import multiprocessing
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from monitor import ratelimit
from platforms import request_gate as rg
from tests import rate_limit_procs
from tools import bms_requests as br

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


# ── the repository, as origin and the worker's checkout ────────────────────
def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "safe.bareRepository=all", *args],
        cwd=cwd,
        check=True,
        text=True,
        encoding="utf-8",
        capture_output=True,
    ).stdout


@pytest.fixture(scope="session")
def template(tmp_path_factory) -> Path:
    """A bare repository holding this checkout's code (data/ left out: each
    test writes its own), built once."""
    base = tmp_path_factory.mktemp("bms-origin")
    src = base / "src"
    tracked = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                             cwd=ROOT, check=True, capture_output=True).stdout.decode().split("\0")
    for rel in filter(None, tracked):
        if rel.startswith(("data/", "worker_candidate/", "docs/")) or not (ROOT / rel).is_file():
            continue
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / rel, src / rel)
    (src / "data").mkdir()
    (src / "data" / ".keep").write_text("", encoding="utf-8")
    _git(src, "init", "-q", "-b", "main")
    _git(src, "-c", "user.name=t", "-c", "user.email=t@localhost", "add", "-A")
    _git(src, "-c", "user.name=t", "-c", "user.email=t@localhost", "commit", "-q", "-m", "base")
    _git(base, "clone", "-q", "--bare", str(src), "origin.git")
    return base / "origin.git"


class Clock:
    def __init__(self, at):
        self.at = at

    def __call__(self):
        return self.at


class World:
    """origin, the worker's checkout, the shared gate store, BookMyShow's log."""

    def __init__(self, tmp: Path, template: Path):
        self.tmp = tmp
        self.origin = tmp / "origin.git"
        _git(tmp, "clone", "-q", "--bare", "--shared", str(template), str(self.origin))
        self.workspace = tmp / "workspace"
        _git(tmp, "clone", "-q", str(self.origin), str(self.workspace))
        self.gate_dir = tmp / "gate"                    # the shared store (JSON): every process's
        self.gate_dir.mkdir()
        self.log = tmp / "bookmyshow.log"
        self.log.touch()
        self.script = tmp / "script.json"
        self.answers()
        self.kind = "json"
        self.where = ""

    def answers(self, *statuses: int) -> None:
        self.script.write_text(json.dumps({"statuses": list(statuses)}), encoding="utf-8")

    def sent(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines()

    # -- the shared gate ---------------------------------------------------
    def _store(self):
        from monitor import state

        class Store(state._JsonStore):
            def _worker_file(_self, name):
                return self.gate_dir / f"worker_runtime.{name}.local.json"
        return Store()

    def seed(self, cooldown: rg.Cooldown) -> None:
        self._store().save_worker_doc(ratelimit.COOLDOWN_DOC, cooldown.to_dict())

    def stored(self) -> rg.Cooldown:
        return rg.Cooldown.parse(self._store().load_worker_doc_strict(ratelimit.COOLDOWN_DOC))

    # -- requests and the runner ------------------------------------------
    def request(self, kind: str, **fields) -> br.Request:
        """What the credential-free workflow's step does: in a clone of main."""
        clone = self.tmp / f"requester-{len(list(self.tmp.glob('requester-*')))}"
        _git(self.tmp, "clone", "-q", str(self.origin), str(clone))
        return br.request(kind, fields, root=clone, run_id="4242", attempt="1",
                          now=datetime.now(timezone.utc))

    def execute(self, argv, cwd, timeout):
        """The runner's own subprocess, with BookMyShow and the store swapped."""
        env = {k: v for k, v in __import__("os").environ.items() if not k.startswith("GMAIL_")}
        env.update({br.PAUSE_EXIT_ENV: str(br.PAUSED), br.UNVERIFIED_EXIT_ENV: str(br.UNVERIFIED),
                    br.INCOMPLETE_EXIT_ENV: str(br.INCOMPLETE), "PYTHONUNBUFFERED": "1"})
        where = self.where if self.kind == "emulator" else str(self.gate_dir)
        return subprocess.run([sys.executable, str(Path(cwd) / "tests" / "bms_request_child.py"), self.kind,
                               where, str(self.script), str(self.log), *argv],
                              cwd=cwd, env=env, timeout=timeout).returncode

    def runner(self, *, mode: str = "drain", now: datetime | None = None) -> br.Runner:
        stop = self.tmp / "stop"
        stop.write_text(mode, encoding="utf-8")
        clock = Clock(now or datetime.now(timezone.utc))
        return br.Runner(workspace=self.workspace, worktree=self.tmp / "bms-requests", stop_file=stop,
                         started=clock(), clock=clock, sleep=lambda _s: None, execute=self.execute)

    def serve(self, *, scheduled: bool = True, **kw) -> tuple[int, br.Runner]:
        _git(self.workspace, "pull", "-q", "--ff-only", "origin", "main")    # the worker's own pull
        runner = self.runner(**kw)
        if not scheduled:
            runner.scheduled_tried = True       # this test is about the requests alone
        return runner.serve(), runner

    def on_main(self, path: str) -> str | None:
        out = subprocess.run(
            ["git", "-c", "safe.bareRepository=all", "show", f"main:{path}"],
            cwd=self.origin,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        return out.stdout if out.returncode == 0 else None

    def requests_on_main(self) -> list[str]:
        out = subprocess.run(
            ["git", "-c", "safe.bareRepository=all", "ls-tree", "--name-only", "main", f"{br.REQUESTS_DIR}/"],
            cwd=self.origin,
            capture_output=True,
            text=True,
            encoding="utf-8",
        ).stdout
        return [Path(p).stem for p in out.split()]


@pytest.fixture
def world(tmp_path, template, monkeypatch) -> World:
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    return World(tmp_path, template)


def _pause(until: datetime, *, strikes: int = 1, pause_s: float = 120) -> rg.Cooldown:
    return rg.Cooldown(until=until, strikes=strikes, open=True, last_429_at=until - timedelta(seconds=pause_s),
                       pause_s=pause_s, reason="HTTP 429 (another process)")


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ══════════════════════════════════════════════════════════════════════════
# 1 · 2 · The scheduled catalogue sync
# ══════════════════════════════════════════════════════════════════════════
def test_1_a_scheduled_sync_during_a_shared_pause_sends_nothing_and_stays_due(world):
    world.seed(_pause(_now() + timedelta(minutes=10)))
    code, runner = world.serve()
    assert code == 0 and world.sent() == []                     # held by the shared gate
    assert runner.scheduled_tried and world.on_main(br.CATALOGUE_FILE) is None   # nothing recorded: still due


def test_1b_a_scheduled_sync_runs_through_the_gate_and_commits_the_catalogue(world):
    code, _ = world.serve()
    assert code == 0 and world.sent()                            # the real sync, through the gate
    catalogue = json.loads(world.on_main(br.CATALOGUE_FILE))
    assert "Avengers: Doomsday" in json.dumps(catalogue)         # committed to main, as before
    code, runner = world.serve()                                 # the same slot again: not due
    assert len(world.sent()) and not runner.scheduled_tried


def test_2_a_catalogue_sync_with_firestore_unavailable_fails_closed_and_keeps_the_request(world):
    world.kind = "down"
    req = world.request("catalogue", city="hyderabad", no_detail=True)
    code, runner = world.serve()
    assert code == 1 and runner.failures >= 1                    # reported, visibly
    assert world.sent() == []                                    # nothing sent
    assert req.id in world.requests_on_main()                    # kept for the next run


# ══════════════════════════════════════════════════════════════════════════
# 3 · 4 · URL resolution
# ══════════════════════════════════════════════════════════════════════════
def test_3_url_resolution_during_a_shared_pause_waits(world):
    world.seed(_pause(_now() + timedelta(minutes=10)))
    req = world.request("resolve", url="ET00439706")
    code, _ = world.serve()
    assert code == 0 and world.sent() == [] and req.id in world.requests_on_main()


def test_4_url_resolution_when_the_gate_cannot_be_verified(world):
    world.kind = "down"
    req = world.request("resolve", url="ET00439706")
    code, _ = world.serve()
    assert code == 1 and world.sent() == [] and req.id in world.requests_on_main()


# ══════════════════════════════════════════════════════════════════════════
# 5 · 6 · Diagnostics
# ══════════════════════════════════════════════════════════════════════════
def test_5_diagnostics_during_a_shared_pause_send_nothing(world):
    world.seed(_pause(_now() + timedelta(minutes=10)))
    req = world.request("diagnose", city="hyderabad")
    code, _ = world.serve()
    assert code == 0 and world.sent() == [] and req.id in world.requests_on_main()


def test_6_diagnostics_when_the_gate_cannot_be_verified(world):
    world.kind = "down"
    req = world.request("diagnose", city="hyderabad")
    code, _ = world.serve()
    assert code == 1 and world.sent() == [] and req.id in world.requests_on_main()


def test_6b_diagnostics_run_and_the_request_is_completed(world):
    req = world.request("diagnose", city="hyderabad")
    code, _ = world.serve()
    assert world.sent() and req.id not in world.requests_on_main()
    assert code in (0, 1)                                        # a diagnostic may report failures itself


# ══════════════════════════════════════════════════════════════════════════
# 7 · 8 · Across processes: the worker's checks and the requested work
# ══════════════════════════════════════════════════════════════════════════
def _worker_reads(world: World, n: int, at: datetime, status: int = 200) -> list:
    ctx = multiprocessing.get_context("spawn")
    barrier, results = ctx.Barrier(n), ctx.Queue()
    procs = [ctx.Process(target=rate_limit_procs.read_once,
                         args=("json", str(world.gate_dir), f"W{i}", at.isoformat(), status, barrier, results))
             for i in range(n)]
    for p in procs:
        p.start()
    out = [results.get(timeout=180) for _ in procs]
    for p in procs:
        p.join(timeout=60)
    return out


def test_7_the_worker_and_a_catalogue_sync_at_the_recovery_boundary_send_one_request(world):
    """A prolonged pause has just ended. The worker's monitor reads (separate
    processes) and the requested sync (another) all try at once: exactly one
    request leaves — the probe — whoever takes it."""
    world.seed(_pause(_now() - timedelta(seconds=1), strikes=2, pause_s=240))
    world.request("catalogue", city="hyderabad", no_detail=True)
    ctx = multiprocessing.get_context("spawn")
    results = ctx.Queue()
    barrier = ctx.Barrier(1)                                     # kept referenced until the child has it
    worker = ctx.Process(target=rate_limit_procs.read_once,
                         args=("json", str(world.gate_dir), "W0", _now().isoformat(), 200, barrier, results))
    worker.start()
    world.serve()
    worker.join(timeout=120)
    out = results.get(timeout=60)
    total = len(world.sent()) + out[2]                           # the runner's and the worker's requests
    assert total == 1, (total, out)
    assert world.stored().ramp_until is not None                 # the probe answered: paced recovery


def test_8_a_429_met_by_the_requested_sync_holds_the_worker_and_the_next_request(world):
    world.answers(429)
    first = world.request("catalogue", city="hyderabad", no_detail=True)
    world.serve()
    assert len(world.sent()) == 1                                # the first 429: nothing more
    # The sync failed (its listing met the 429): the request stays queued,
    # one attempt recorded, retried no sooner than RETRY_GAP.
    assert world.stored().until is not None and first.id in world.requests_on_main()
    assert json.loads(world.on_main(first.path))["attempts"] == 1
    out = _worker_reads(world, 3, _now())                        # the worker's checks: held
    assert [r[2] for r in out] == [0, 0, 0] and {r[1] for r in out} == {"held"}
    second = world.request("resolve", url="ET00439706")
    world.serve()
    assert len(world.sent()) == 1 and second.id in world.requests_on_main()


def test_8b_a_429_met_by_the_worker_holds_the_requested_work(world):
    out = _worker_reads(world, 1, _now(), status=429)
    assert out[0][1] == "limited"
    req = world.request("resolve", url="ET00439706")
    world.serve()
    assert world.sent() == [] and req.id in world.requests_on_main()     # the worker's 429 holds it


def test_9_after_the_pause_expires_the_requested_work_recovers_through_the_probe(world):
    world.seed(_pause(_now() - timedelta(seconds=5)))           # a 2-minute pause, just over
    req = world.request("catalogue", city="hyderabad", no_detail=True)
    code, _ = world.serve()
    assert code == 0 and world.sent() and req.id not in world.requests_on_main()
    assert "Avengers: Doomsday" in world.on_main(br.CATALOGUE_FILE)
    assert world.stored().ramp_until is not None or not world.stored().open


# ══════════════════════════════════════════════════════════════════════════
# 10 · 11 · Authentication and authorisation; no permissive fallback
# ══════════════════════════════════════════════════════════════════════════
def _load(name):
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


REQUESTERS = {"catalogue-sync.yml": ("sync", "catalogue"), "resolve-movie.yml": ("resolve", "resolve"),
              "bms-diagnose.yml": ("diagnose", "diagnose")}


@pytest.mark.parametrize("name", sorted(REQUESTERS))
def test_10_each_requester_holds_no_secret_and_can_only_request(name):
    job_name, kind = REQUESTERS[name]
    text = (WORKFLOWS / name).read_text(encoding="utf-8")
    doc = _load(name)
    job = doc["jobs"][job_name]
    assert "secrets." not in text and "environment" not in job          # no production credential
    assert job["permissions"] == {"contents": "write", "actions": "write"}
    runs = [s.get("run", "") for s in job["steps"] if s.get("run")]
    assert runs[0] == f"python3 tools/bms_requests.py request {kind}"
    assert runs[1].startswith('gh api -X POST "repos/${GITHUB_REPOSITORY}/actions/workflows/'
                              'bookmyshow-monitor.yml/dispatches"')
    assert '"inputs[force]=false"' in runs[1]                    # never forces every monitor
    for forbidden in ("sync_catalogue.py", "resolve_movie.py", "bms_diagnose.py", "pip install"):
        assert forbidden not in text, (name, forbidden)            # no BookMyShow code runs here
    starts = [s for s in job["steps"] if s.get("name") == "Start the worker"]
    assert starts and starts[0]["env"] == {"GH_TOKEN": "${{ github.token }}"}
    checkout = job["steps"][0]
    assert checkout["uses"].startswith("actions/checkout@") and checkout["with"]["persist-credentials"] is False


def test_10e_the_request_push_never_stores_the_token(world, monkeypatch):
    clone = world.tmp / "requester-token"
    _git(world.tmp, "clone", "-q", str(world.origin), str(clone))
    env = br.token_env("ghs_secret_value")
    last = int(env["GIT_CONFIG_COUNT"]) - 1                               # appended to any existing
    assert env[f"GIT_CONFIG_KEY_{last}"] == "http.https://github.com/.extraheader"
    assert "ghs_secret_value" not in env[f"GIT_CONFIG_VALUE_{last}"]      # base64, in the env only
    req = br.request("resolve", {"url": "ET00439706"}, root=clone, run_id="7", git=br._git_in(clone, env))
    assert req.id in world.requests_on_main()
    assert "extraheader" not in (clone / ".git" / "config").read_text(encoding="utf-8")


def test_10b_only_the_worker_job_holds_the_gate_credential_and_its_runner_gets_no_mail_secret():
    [job] = _load("bookmyshow-monitor.yml")["jobs"].values()
    assert job["environment"] == "production"
    holders = [s["name"] for s in job["steps"] if "FIREBASE_SERVICE_ACCOUNT" in (s.get("env") or {})]
    assert holders == ["Start requested BookMyShow work", "Run monitor segment"]
    [start] = [s for s in job["steps"] if s["name"] == "Start requested BookMyShow work"]
    assert not any(k.startswith("GMAIL") or k == "GITHUB_TOKEN" for k in start["env"])


def test_10c_the_requester_imports_no_bookmyshow_code():
    tree = ast.parse((ROOT / "tools" / "bms_requests.py").read_text(encoding="utf-8"))
    imported = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | {
        a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert imported <= {"__future__", "argparse", "base64", "json", "shutil", "stat", "os", "re", "subprocess", "sys", "time",
                        "dataclasses", "datetime", "pathlib", "typing", "catalogue_due"}, imported


def test_10d_the_runner_strips_mail_secrets_from_the_work(monkeypatch, tmp_path):
    seen = {}

    def run(cmd, cwd, env, timeout):
        seen.update(env)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setenv("GMAIL_APP_PASSWORD", "x")
    monkeypatch.setenv("FIREBASE_PROJECT_ID", "p")
    monkeypatch.setattr(subprocess, "run", run)
    br.Runner(workspace=tmp_path, worktree=tmp_path, stop_file=tmp_path / "s")._execute(["x.py"], tmp_path, 5)
    assert "GMAIL_APP_PASSWORD" not in seen and seen["FIREBASE_PROJECT_ID"] == "p"
    assert seen[br.PAUSE_EXIT_ENV] == "75" and seen[br.UNVERIFIED_EXIT_ENV] == "76"


@pytest.mark.parametrize("kind, fields", [
    ("catalogue", {"city": "hyd; rm -rf /"}), ("catalogue", {"city": "$(id)"}),
    ("resolve", {}), ("resolve", {"url": "a\nb"}), ("resolve", {"url": "x" * 500}),
    ("diagnose", {"city": "hyderabad", "venue_url": "a b"}), ("diagnose", {"categories": "`id`"}),
    ("explode", {})])
def test_11_a_malformed_request_is_refused(kind, fields):
    with pytest.raises(br.RequestError):
        br.validate(kind, fields)


def test_11b_a_tampered_request_file_is_never_run(world):
    folder = world.workspace / br.REQUESTS_DIR
    folder.mkdir(parents=True)
    (folder / "20261214T000000Z-1-1.json").write_text(json.dumps(
        {"id": "20261214T000000Z-1-1", "kind": "resolve", "args": {"url": "a\nb"}}), encoding="utf-8")
    (folder / "evil.json").write_text(json.dumps({"id": "evil", "kind": "diagnose", "args": {}}), encoding="utf-8")
    assert br.pending(world.workspace) == []


def test_11c_requests_are_served_from_main_only(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_REF_NAME", "feature")
    assert br.main(["request", "resolve"]) == 2
    assert br.main(["serve", "--worktree", "/nonexistent", "--stop-file", "/nonexistent"]) == 2
    assert "main only" in capsys.readouterr().out


def test_11ca_runner_only_accepts_its_dedicated_temp_worktree(monkeypatch, tmp_path):
    runner_temp = tmp_path / "runner"
    runner_temp.mkdir()
    monkeypatch.setenv("RUNNER_TEMP", str(runner_temp))
    expected = runner_temp / "bms-requests"
    assert br._runner_worktree(expected) == expected

    for outside in (runner_temp, tmp_path / "outside", expected / ".." / "outside",
                    Path(expected.anchor), Path.home(), br.ROOT):
        with pytest.raises(br.RequestError, match="RUNNER_TEMP/bms-requests"):
            br._runner_worktree(outside)


def test_runner_refuses_existing_clone_and_unsafe_temp_root(monkeypatch, tmp_path):
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    path = tmp_path / "bms-requests"
    path.mkdir()
    marker = path / ".git"
    marker.write_text("keep", encoding="utf-8")
    runner = br.Runner(workspace=tmp_path / "checkout", worktree=path, stop_file=tmp_path / "stop")
    with pytest.raises(br.RequestError, match="already exists"):
        runner._claim_worktree()
    runner._clean_worktree()
    assert marker.read_text(encoding="utf-8") == "keep"

    for root in (Path(tmp_path.anchor), Path.home(), br.ROOT):
        monkeypatch.setenv("RUNNER_TEMP", str(root))
        with pytest.raises(br.RequestError, match="temporary directory|overlaps"):
            br._runner_worktree(root / "bms-requests")


def test_runner_cleans_only_its_own_clone(monkeypatch, tmp_path):
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    path = tmp_path / "bms-requests"
    runner = br.Runner(workspace=tmp_path / "checkout", worktree=path, stop_file=tmp_path / "stop")
    runner._claim_worktree()
    displaced = tmp_path / "displaced"
    path.rename(displaced)
    path.mkdir()
    marker = path / "keep"
    marker.touch()
    with pytest.raises(br.RequestError, match="replaced"):
        runner._clean_worktree()
    assert marker.is_file()
    marker.unlink()
    path.rmdir()
    displaced.rename(path)
    (path / "created-by-runner").touch()
    runner._clean_worktree()
    assert not path.exists()


def test_runner_refuses_linked_root_and_never_traverses_nested_links(monkeypatch, tmp_path):
    import os

    temp = tmp_path / "runner"
    temp.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    marker = outside / "keep"
    marker.touch()

    def link(path, target):
        if os.name == "nt":
            result = subprocess.run(["cmd", "/c", "mklink", "/J", str(path), str(target)],
                                    capture_output=True)
            assert result.returncode == 0, result.stderr
        else:
            path.symlink_to(target, target_is_directory=True)

    path = temp / "bms-requests"
    monkeypatch.setenv("RUNNER_TEMP", str(temp))
    link(path, outside)
    with pytest.raises(br.RequestError, match="without links"):
        br._runner_worktree(path)
    monkeypatch.setenv("RUNNER_TEMP", str(path))
    with pytest.raises(br.RequestError, match="without links"):
        br._runner_worktree(path / "bms-requests")
    monkeypatch.setenv("RUNNER_TEMP", str(temp))
    path.rmdir() if os.name == "nt" else path.unlink()
    runner = br.Runner(workspace=tmp_path / "checkout", worktree=path, stop_file=tmp_path / "stop")
    runner._claim_worktree()
    link(path / "nested-link", outside)
    runner._clean_worktree()
    assert not path.exists() and marker.is_file()


def test_11d_an_entry_point_in_a_credential_free_actions_job_sends_nothing(world, monkeypatch):
    """No permissive fallback: were an entry point ever run in a requester
    job (no worker store, a runner's local files only), it fails closed."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    world.kind = "json"
    for argv in (["sync_catalogue.py", "--city", "hyderabad", "--no-detail"], ["resolve_movie.py", "ET00439706"],
                 ["tools/bms_diagnose.py", "--city", "hyderabad"]):
        assert world.execute(argv, world.workspace, 120) == br.UNVERIFIED
    assert world.sent() == []


def test_11e_the_entry_points_without_the_runner_keep_their_exit_codes(world, monkeypatch):
    world.seed(_pause(_now() + timedelta(minutes=10)))
    env_free = subprocess.run([sys.executable, str(world.workspace / "tests" / "bms_request_child.py"), "json",
                               str(world.gate_dir), str(world.script), str(world.log), "resolve_movie.py",
                               "ET00439706"], cwd=world.workspace, capture_output=True, text=True,
                              env={k: v for k, v in __import__("os").environ.items()
                                   if not k.startswith("TICKETRADAR_")})
    assert env_free.returncode == 0 and world.sent() == []        # a pause: a normal skip


# ══════════════════════════════════════════════════════════════════════════
# 12 · Catalogue functionality, end to end
# ══════════════════════════════════════════════════════════════════════════
def test_12_a_persons_catalogue_request_is_synced_and_committed_like_before(world):
    req = world.request("catalogue", city="hyderabad", no_detail=True)
    assert req.id in world.requests_on_main()                    # the durable request
    code, _ = world.serve()
    assert code == 0 and world.sent()
    assert req.id not in world.requests_on_main()                # completed
    log = _git(world.origin, "log", "--format=%s", "main")
    assert "chore: sync movie catalogue [skip ci]" in log         # the old commit message
    assert "Avengers: Doomsday" in world.on_main(br.CATALOGUE_FILE)


def test_12b_a_probe_request_changes_nothing_but_completes(world):
    req = world.request("catalogue", city="hyderabad", probe=True)
    world.serve(scheduled=False)
    assert world.sent() and req.id not in world.requests_on_main()
    assert world.on_main(br.CATALOGUE_FILE) is None


def test_12c_a_superseded_dispatch_loses_nothing(world):
    """Two requests before any worker run (GitHub kept only the last
    dispatch): the next run serves both, oldest first."""
    a = world.request("resolve", url="ET00439706")
    b = world.request("catalogue", city="hyderabad", no_detail=True)
    world.serve()
    assert a.id not in world.requests_on_main() and b.id not in world.requests_on_main()


def test_12d_a_task_that_does_not_fit_before_the_segment_ends_waits_for_the_next(world):
    req = world.request("catalogue", city="hyderabad", no_detail=True)
    _git(world.workspace, "pull", "-q", "--ff-only", "origin", "main")
    runner = world.runner(mode="stop")
    runner.started = runner.clock() - timedelta(minutes=40)       # 10 minutes of segment left
    assert runner.serve() == 0 and world.sent() == [] and req.id in world.requests_on_main()


def test_12e_the_runner_never_touches_the_workers_checkout(world):
    before = _git(world.workspace, "status", "--porcelain")
    _git(world.workspace, "pull", "-q", "--ff-only", "origin", "main")
    tracking = _git(world.workspace, "rev-parse", "refs/remotes/origin/main")
    head = _git(world.workspace, "rev-parse", "HEAD")
    world.request("catalogue", city="hyderabad", no_detail=True)
    runner = world.runner()
    assert runner.serve() == 0 and world.sent()
    # Neither the worker's branch nor its remote-tracking ref moved: the
    # runner fetches and pushes from its own clone (refs of its own).
    assert _git(world.workspace, "rev-parse", "HEAD") == head
    assert _git(world.workspace, "rev-parse", "refs/remotes/origin/main") == tracking
    world.request("catalogue", city="hyderabad", no_detail=True)
    world.serve()
    assert _git(world.workspace, "status", "--porcelain") == before
    assert not (world.tmp / "bms-requests").exists()                     # the worktree is removed


# ══════════════════════════════════════════════════════════════════════════
# An unfinished catalogue sync: kept output, request still owed, slot still due
# ══════════════════════════════════════════════════════════════════════════
def _due(world, now):
    sys.path.insert(0, str(ROOT / "tools"))
    try:
        import catalogue_due
    finally:
        sys.path.pop(0)

    path = world.tmp / "catalogue-on-main.json"
    path.write_text(world.on_main(br.CATALOGUE_FILE) or "", encoding="utf-8")
    return catalogue_due.is_due(path, "worker", now)


def test_an_incomplete_sync_keeps_its_output_its_request_and_its_slot(world):
    # Listing and the film's base event answer; its first sibling fails
    # three times (503): the film is read only in part.
    world.answers(200, 200, 503, 503, 503)
    req = world.request("catalogue", city="hyderabad")
    start = datetime.now(timezone.utc)
    code, runner = world.serve(now=start)
    first = len(world.sent())
    assert code == 0 and runner.failures == 0                       # incomplete is not a failure…
    assert req.id in world.requests_on_main()                        # …but not done either
    kept = json.loads(world.on_main(req.path))
    assert kept["attempts"] == 1 and kept["last_attempt_at"]
    catalogue = json.loads(world.on_main(br.CATALOGUE_FILE))
    assert catalogue["sync"]["hyderabad"]["outcome"] == "incomplete"
    assert catalogue["movies"]                                       # what was read is kept
    assert _due(world, start + timedelta(minutes=5))[0] is False     # an attempt this hour: not yet
    assert _due(world, start + timedelta(minutes=70))[0] is True     # but the slot is still owed

    world.answers()                                                  # BookMyShow answers everything now
    code, _ = world.serve(now=start + timedelta(minutes=10))
    assert len(world.sent()) == first and req.id in world.requests_on_main()   # inside RETRY_GAP: untouched

    code, _ = world.serve(now=start + timedelta(minutes=70))
    assert code == 0 and req.id not in world.requests_on_main()     # finished: consumed
    catalogue = json.loads(world.on_main(br.CATALOGUE_FILE))
    record = catalogue["sync"]["hyderabad"]
    assert record["outcome"] == "complete"
    # Judged in the same six-hour slot as the completed run (the record's
    # own time: this test runs at whatever wall-clock time it is).
    assert _due(world, datetime.fromisoformat(record["at"]) + timedelta(seconds=1))[0] is False


def test_a_catalogue_request_that_never_finishes_is_given_up_and_reported(world):
    world.answers(*([503] * 60))                                     # the listing never answers
    req = world.request("catalogue", city="hyderabad", no_detail=True)
    start = datetime.now(timezone.utc)
    for attempt in range(br.MAX_ATTEMPTS):
        code, runner = world.serve(now=start + attempt * (br.RETRY_GAP + timedelta(minutes=1)), scheduled=False)
        assert runner.failures >= 1
        on_main = req.id in world.requests_on_main()
        assert on_main is (attempt + 1 < br.MAX_ATTEMPTS)
    assert req.id not in world.requests_on_main()


def test_a_finished_resolve_or_diagnose_request_is_consumed_as_before(world):
    world.answers(503, 503, 503)
    req = world.request("resolve", url="ET00439706")
    world.serve(scheduled=False)
    assert req.id not in world.requests_on_main()                    # only catalogue requests are retried
