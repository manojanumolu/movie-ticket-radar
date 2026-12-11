"""A file-backed stand-in for PyGithub's contents API, shared by separate
processes (``tests/test_read_through_processes.py``). It is installed as the
``github`` module inside child processes; nothing here reaches the network.

Controlled by environment variables (read on every call, so a test can
steer a running child through files):

* ``FAKE_GITHUB_ROOT`` — the "repository": ``<root>/<path>`` holds each file.
* ``FAKE_GITHUB_CONTROL`` — a directory of switches:
  ``hold.<name>`` pauses the first update of ``<name>`` to reach it (after
  writing ``waiting.<name>``) until the switch is removed; ``hold-read.<name>``
  pauses a read of it the same way (after writing ``reading.<name>``); ``fail`` makes every
  update raise; ``apply-then-fail`` applies an update, then raises (an
  ambiguous outcome); ``crash`` ends the process inside an update;
  ``readback-mismatch.<name>`` makes reads of ``<name>`` answer differently.
"""

from __future__ import annotations

import os
import time
from pathlib import Path


class GithubException(Exception):
    pass


def _root() -> Path:
    return Path(os.environ["FAKE_GITHUB_ROOT"])


def _control() -> Path:
    return Path(os.environ.get("FAKE_GITHUB_CONTROL", "/nonexistent"))


def _nth_read(name: str, hold: Path) -> bool:
    """Whether this read of ``name`` is the one the switch names: an empty
    switch pauses every read; one holding N pauses only the Nth read since
    the switch was set (counted across processes)."""
    wanted = hold.read_text(encoding="utf-8").strip() if hold.exists() else ""
    if not wanted.isdigit():
        return True
    counter = _control() / f"reads.{name}"
    count = int(counter.read_text()) + 1 if counter.exists() else 1
    counter.write_text(str(count))
    return count == int(wanted)


def _claim(path: Path) -> bool:
    try:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        return True
    except FileExistsError:
        return False


class _Content:
    def __init__(self, body: str):
        self.decoded_content = body.encode("utf-8")
        self.sha = str(hash(body))


class _Repo:
    full_name = "fake/repo"

    def get_contents(self, rel: str) -> _Content:
        path = _root() / rel
        if not path.exists():
            raise GithubException("404 Not Found")
        text = path.read_text(encoding="utf-8")
        name = Path(rel).name
        if (_control() / f"readback-mismatch.{name}").exists():
            text += " "                                   # GitHub answers with something else
        content = _Content(text)                          # the copy, as GitHub served it
        hold = _control() / f"hold-read.{name}"
        if hold.exists() and _nth_read(name, hold):
            # Paused after the copy was taken, before it is handed back: the
            # read-through is mid-fetch holding what is about to be stale.
            (_control() / f"reading.{name}").write_text("1")
            deadline = time.monotonic() + 30
            while hold.exists():
                if time.monotonic() > deadline:
                    raise GithubException("held too long")
                time.sleep(0.02)
        return content

    def _store(self, rel: str, body: str) -> None:
        name = Path(rel).name
        control = _control()
        if (control / "crash").exists():
            os._exit(9)                                   # the process dies mid-publication
        if (control / "fail").exists():
            raise GithubException("503 fixture GitHub refuses the update")
        hold = control / f"hold.{name}"
        if hold.exists() and _claim(control / f"claimed.{name}"):
            # One-shot: only the first update to reach the switch pauses.
            (control / f"waiting.{name}").write_text("1")
            deadline = time.monotonic() + 30
            while hold.exists():
                if time.monotonic() > deadline:
                    raise GithubException("held too long")
                time.sleep(0.02)
        target = _root() / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + f".{os.getpid()}.tmp")
        tmp.write_text(body, encoding="utf-8")
        os.replace(tmp, target)
        log = _root() / "publications.log"
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(f"{name} {os.getpid()} {body.strip()[:200]!r}\n")
        if (control / "apply-then-fail").exists():
            raise GithubException("504 the update landed but the answer was lost")

    def update_file(self, rel, message, body, sha):
        self._store(rel, body)
        return {}

    def create_file(self, rel, message, body):
        self._store(rel, body)
        return {}


class Github:
    def __init__(self, token):
        self.token = token

    def get_repo(self, name):
        return _Repo()
