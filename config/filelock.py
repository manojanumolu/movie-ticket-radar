"""One cross-platform, re-entrant lock for the local JSON data files.

Every writer of a data file (``config.store.write_json`` itself, the GitHub
read-through, and every read-modify-write in ``monitor.state``) takes
:func:`locked` on that file, so they take turns — across threads of one
process and across processes on one machine.

* **Across processes:** an exclusive OS lock on a small lock file named after
  the data file's absolute path, in the machine's temp folder (never inside
  the repository, so nothing new appears for git to commit) —
  ``fcntl.flock`` on Linux/macOS, ``msvcrt.locking`` on Windows (both in the
  standard library; no dependency). The data file itself is never locked,
  so its atomic replacement (``os.replace``) is unaffected.
* **Across threads:** a per-file ``threading.RLock``; the OS lock is taken
  only by the outermost holder.
* **Re-entrant:** a locked helper that calls another locked helper on the
  same file in the same thread does not deadlock.
* **Bounded:** a lock not obtained within ``timeout`` seconds raises
  :class:`LockTimeout` instead of hanging forever.

Lock order, when two files are ever held at once: monitors before state
before settings. (Today no code path nests two different files.)
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import tempfile
import sys
import threading
import time
from pathlib import Path
from typing import Iterator

#: Seconds to wait for another writer before giving up.
DEFAULT_TIMEOUT = 30.0
_POLL = 0.02


class LockTimeout(OSError):
    """Another writer held the file's lock for longer than the timeout."""


# ── OS lock backends: (try_lock(handle) -> bool, unlock(handle)) ─────────
def _posix_backend():
    import fcntl

    def try_lock(handle) -> bool:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except (BlockingIOError, PermissionError):
            return False

    def unlock(handle) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    return try_lock, unlock


def _windows_backend(msvcrt=None):
    if msvcrt is None:
        import msvcrt  # noqa: PLC0415 - Windows only

    def try_lock(handle) -> bool:
        # Byte 0 of the lock file (Windows allows locking past end of file).
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:                 # EACCES / EDEADLOCK: someone else holds it
            return False

    def unlock(handle) -> None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)

    return try_lock, unlock


def _select_backend(platform: str = sys.platform):
    return _windows_backend() if platform == "win32" else _posix_backend()


_backend = None


def _os_backend():
    global _backend
    if _backend is None:
        _backend = _select_backend()
    return _backend


# ── The per-file lock ───────────────────────────────────────────────────
class _FileLock:
    def __init__(self, lock_path: Path):
        self.lock_path = lock_path
        self.thread_lock = threading.RLock()
        self.depth = 0                      # only touched while thread_lock is held
        self.handle = None

    def acquire(self, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        if not self.thread_lock.acquire(timeout=max(timeout, 0.0)):
            raise LockTimeout(f"timed out waiting for {self.lock_path.name}")
        try:
            if self.depth == 0:
                self._acquire_os(deadline)
            self.depth += 1
        except BaseException:
            self.thread_lock.release()
            raise

    def _acquire_os(self, deadline: float) -> None:
        try_lock, _ = _os_backend()
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.lock_path, "a+b")
        try:
            while not try_lock(handle):
                if time.monotonic() >= deadline:
                    raise LockTimeout(f"timed out waiting for {self.lock_path.name}")
                time.sleep(_POLL)
        except BaseException:
            handle.close()
            raise
        self.handle = handle

    def release(self) -> None:
        try:
            self.depth -= 1
            if self.depth == 0 and self.handle is not None:
                _, unlock = _os_backend()
                handle, self.handle = self.handle, None
                try:
                    unlock(handle)
                finally:
                    handle.close()
        finally:
            self.thread_lock.release()


_registry: dict[str, _FileLock] = {}
_registry_guard = threading.Lock()


#: Where lock files live; one per data file, shared by every process of
#: this machine that names the same data file.
LOCK_DIR = Path(tempfile.gettempdir()) / "ticketradar-locks"


def lock_path_for(path: Path | str) -> Path:
    key = os.path.normcase(os.path.abspath(str(path)))
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
    return LOCK_DIR / f"{Path(key).name}.{digest}.lock"


def _lock_for(path: Path | str) -> _FileLock:
    lock_path = lock_path_for(path)
    key = os.path.normcase(str(lock_path))
    with _registry_guard:
        lock = _registry.get(key)
        if lock is None:
            lock = _registry[key] = _FileLock(lock_path)
        return lock


@contextlib.contextmanager
def locked(path: Path | str, *, timeout: float = DEFAULT_TIMEOUT) -> Iterator[None]:
    """Hold ``path``'s exclusive lock for the ``with`` block (re-entrant)."""
    lock = _lock_for(path)
    lock.acquire(timeout)
    try:
        yield
    finally:
        lock.release()


def held(path: Path | str) -> bool:
    """Whether the calling thread holds ``path``'s lock (for assertions)."""
    lock = _lock_for(path)
    if not lock.thread_lock.acquire(blocking=False):
        return False
    try:
        return lock.depth > 0
    finally:
        lock.thread_lock.release()


__all__ = ["DEFAULT_TIMEOUT", "LOCK_DIR", "LockTimeout", "held", "lock_path_for", "locked"]
