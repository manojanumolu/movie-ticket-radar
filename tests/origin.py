"""A bare ``origin`` holding this checkout's code, for the tests that run a
workflow's own commands in real clones. No network."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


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
