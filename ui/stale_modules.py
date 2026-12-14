"""Drop this app's own modules when their files changed under a running server.

Streamlit re-reads ``app.py`` from disk whenever any session notices a source
change, but it only removes the *other* project modules from ``sys.modules``
in the sessions whose file watcher saw the change, and only when one of those
sessions runs again. On Community Cloud a deploy is a ``git pull`` into the
running server: if no open session reruns after the pull, every later visitor
gets the new ``app.py`` running against the old ``ui.home`` (and the rest) —
``AttributeError: module 'ui.home' has no attribute 'live_status'`` after the
PR that added ``live_status`` — until the app is rebooted.

:func:`drop_stale` runs at the top of ``app.py``, before any project import.
It remembers, per loaded module object, the modification time its file had
when it was loaded; if any project file has changed since, every project
module is dropped together (the same all-at-once eviction Streamlit's own
watcher does, so no class is ever mixed from two versions) and the imports
that follow load the deployed code. Nothing is dropped while the files are
unchanged, so an ordinary rerun costs one ``stat`` per project module.
"""

from __future__ import annotations

import os
import sys
import types

#: Where the remembered times live: a synthetic module with no file, so
#: neither Streamlit's eviction nor :func:`drop_stale` ever removes it.
REGISTRY = "_ticketradar_module_times"
#: Directories under the project root that are not the app's own code.
NOT_PROJECT = frozenset({"tests", "venv", ".venv", "site-packages", "node_modules"})


def _root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _registry(modules: dict) -> dict:
    holder = modules.get(REGISTRY)
    if holder is None:
        holder = modules[REGISTRY] = types.ModuleType(REGISTRY)
    return holder.__dict__.setdefault("times", {})


def _mtime(path: str) -> int | None:
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return None


def project_modules(root: str | None = None, modules: dict | None = None) -> dict[str, str]:
    """``{module name: source path}`` for the loaded modules that are this
    project's own code (under ``root``, outside tests and environments)."""
    root = os.path.abspath(root or _root())
    modules = sys.modules if modules is None else modules
    out = {}
    for name, mod in list(modules.items()):
        path = getattr(mod, "__file__", None)
        if name == "__main__" or not isinstance(path, str):
            continue
        path = os.path.abspath(path)
        rel = os.path.relpath(path, root)
        if rel.startswith(os.pardir) or NOT_PROJECT.intersection(rel.split(os.sep)[:-1]):
            continue
        out[name] = path
    return out


def remember(root: str | None = None, modules: dict | None = None) -> None:
    """Record the file time of every project module not yet recorded under
    its current module object — called right after the imports, so the time
    is the one the module was loaded with."""
    modules = sys.modules if modules is None else modules
    times = _registry(modules)
    for name, path in project_modules(root, modules).items():
        ident = id(modules[name])
        if times.get(name, (None,))[0] != ident:
            times[name] = (ident, _mtime(path))


def drop_stale(root: str | None = None, modules: dict | None = None) -> list[str]:
    """Drop every project module if any one's file changed since it was
    loaded. Returns the names dropped (empty when nothing changed)."""
    modules = sys.modules if modules is None else modules
    times = _registry(modules)
    loaded = project_modules(root, modules)
    stale = any(
        name in times and times[name][0] == id(modules[name]) and times[name][1] != _mtime(path)
        for name, path in loaded.items()
    )
    if not stale:
        remember(root, modules)
        return []
    for name in loaded:                     # this module too: it is re-imported like the rest
        modules.pop(name, None)
        times.pop(name, None)
    dropped = sorted(loaded)
    print(f"[app] project files changed on disk: reloading {len(dropped)} module(s)", flush=True)
    return dropped
