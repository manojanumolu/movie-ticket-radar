"""The test suite can never reach a network Git remote — least of all the
real repository's — while local and temporary repositories keep working."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

from monitor import worker

ROOT = Path(__file__).resolve().parents[1]
REFUSED = "transport 'https' not allowed"


def git(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-c", "safe.bareRepository=all", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def real_url() -> str:
    """The real repository's remote, read (never contacted) from its config."""
    url = git("-C", str(ROOT), "remote", "get-url", "origin").stdout.strip()
    return url or "https://github.com/manojanumolu/movie-ticket-radar"


def snapshot() -> dict:
    """What a stray network Git command or a publication would change in the
    real checkout: HEAD, the remote-tracking ref, the remotes, the work tree,
    .git/config, and the worker's own state files in the Git directory."""
    git_dir = Path(git("-C", str(ROOT), "rev-parse", "--absolute-git-dir").stdout.strip())
    # In a worktree (CI's candidate job runs in one) the per-worktree Git
    # directory holds the worker's files; config lives in the common one.
    common = Path(git("-C", str(ROOT), "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip())
    return {
        "head": git("-C", str(ROOT), "rev-parse", "HEAD").stdout,
        "origin_main": git("-C", str(ROOT), "rev-parse", "--verify", "-q", "refs/remotes/origin/main").stdout,
        "remotes": git("-C", str(ROOT), "remote", "-v").stdout,
        "status": git("-C", str(ROOT), "status", "--porcelain").stdout,
        "config": hashlib.sha256((common / "config").read_bytes()).hexdigest(),
        "worker_files": sorted({str(p) for d in (git_dir, common) for p in d.glob("ticketradar-*")}),
    }


@pytest.fixture
def https_clone(tmp_path, monkeypatch):
    """A throwaway repository whose ``origin`` is the real https URL — the
    shape of the real checkout — with the worker pointed at it."""
    repo = tmp_path / "work"
    git("init", "-q", "-b", "main", str(repo))
    git("-C", str(repo), "config", "user.email", "t@example.com")
    git("-C", str(repo), "config", "user.name", "t")
    (repo / "data").mkdir()
    (repo / "data" / "discovery.json").write_text('{"bookmyshow:hyderabad": {"at": "2026-12-06T22:49:00+05:30", '
                                                  '"ok": true, "relist": true}}\n')
    git("-C", str(repo), "add", "data")
    git("-C", str(repo), "commit", "-q", "-m", "ahead of origin")
    git("-C", str(repo), "remote", "add", "origin", real_url())
    monkeypatch.setattr(worker, "REPO_ROOT", repo)
    monkeypatch.setenv("GITHUB_REF_NAME", "main")
    return repo


def test_the_guard_is_in_the_environment_every_process_inherits():
    assert os.environ["GIT_ALLOW_PROTOCOL"] == "file" and os.environ["GIT_TERMINAL_PROMPT"] == "0"


@pytest.mark.parametrize("args", [
    ("ls-remote", "{url}"),
    ("clone", "-q", "{url}", "{tmp}/clone"),
    ("-C", "{repo}", "push", "origin", "HEAD:refs/heads/never"),
    ("-C", "{repo}", "fetch", "origin", "main"),
    ("-C", "{repo}", "pull", "--rebase", "origin", "main"),
])
def test_raw_git_subprocesses_cannot_reach_the_network(https_clone, tmp_path, args):
    before = snapshot()
    filled = [a.format(url=real_url(), tmp=tmp_path, repo=https_clone) for a in args]
    result = git(*filled)
    assert result.returncode != 0 and REFUSED in result.stderr
    assert snapshot() == before


@pytest.mark.parametrize("args", [
    ("push", "--quiet", "origin", "HEAD:main"),
    ("fetch", "--quiet", "origin", "main"),
    ("pull", "--rebase", "origin", "main"),
    ("clone", "-q", "{url}", "{tmp}/clone"),
    ("ls-remote", "origin"),
])
def test_worker_git_cannot_reach_the_network(https_clone, tmp_path, args):
    before = snapshot()
    result = worker._git(*[a.format(url=real_url(), tmp=tmp_path) for a in args])
    assert result.returncode != 0 and REFUSED in result.stderr
    assert snapshot() == before


def test_a_child_process_inherits_the_guard(https_clone):
    before = snapshot()
    code = ("import sys; from pathlib import Path; from monitor import worker; "
            "worker.REPO_ROOT = Path(sys.argv[1]); r = worker._git('push', 'origin', 'HEAD:main'); "
            "print(r.returncode); print(r.stderr)")
    result = subprocess.run([sys.executable, "-c", code, str(https_clone)], cwd=ROOT, capture_output=True,
                            text=True, env={**os.environ, "PYTHONPATH": str(ROOT)})
    assert result.stdout.splitlines()[0] != "0" and REFUSED in result.stdout
    assert snapshot() == before


def test_publication_against_an_https_remote_fails_and_touches_nothing_real(https_clone):
    """The publication path end to end, in a temporary clone shaped like the
    real checkout (ahead of an https origin): it cannot push, reports
    failure, and the real checkout is unchanged."""
    before = snapshot()
    assert worker.git_pull() is False
    assert worker.publish_final_state(attempts=1) is False
    assert git("-C", str(https_clone), "rev-list", "--count", "HEAD").stdout.strip() == "1"
    assert snapshot() == before


def test_local_and_bare_repositories_still_work(tmp_path, monkeypatch):
    origin = tmp_path / "origin.git"
    git("init", "-q", "--bare", "-b", "main", str(origin))
    work = tmp_path / "work"
    assert git("clone", "-q", str(origin), str(work)).returncode == 0
    assert git("clone", "-q", f"file://{origin}", str(tmp_path / "via-file-url")).returncode == 0
    git("-C", str(work), "config", "user.email", "t@example.com")
    git("-C", str(work), "config", "user.name", "t")
    git("-C", str(work), "commit", "-q", "--allow-empty", "-m", "x")
    monkeypatch.setattr(worker, "REPO_ROOT", work)
    assert worker._git("push", "--quiet", "origin", "HEAD:main").returncode == 0
    assert worker._git("fetch", "--quiet", "origin", "main").returncode == 0
    assert worker._git("pull", "--quiet", "--rebase", "origin", "main").returncode == 0
    assert git("-C", str(origin), "rev-parse", "main").stdout == git("-C", str(work), "rev-parse", "HEAD").stdout


def test_read_only_git_on_the_real_checkout_is_not_blocked():
    remotes = worker._git("remote", "-v")
    assert remotes.returncode == 0 and "origin" in remotes.stdout
    assert worker._git("status", "--porcelain").returncode == 0
    assert worker._git("log", "-1", "--format=%H").returncode == 0


def test_the_handover_tests_never_depend_on_the_checkout_being_ahead():
    source = (ROOT / "tests" / "test_dry_run_handover.py").read_text(encoding="utf-8")
    assert 'monkeypatch.setattr(worker, "_ahead", lambda: False)' in source
