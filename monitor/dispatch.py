"""Who may start a GitHub workflow from the app — decided on the server.

The app holds a token that can dispatch workflows. Hiding a button is not
authorisation, so every dispatch the app makes goes through here, and
``config.store.dispatch_workflow`` refuses any that did not (outside
GitHub Actions):

* **A check of every monitor** (Settings → "Run a ticket check now") and a
  **catalogue refresh** — the administrator only: the ``admin`` custom
  claim from Firebase's account record, held in the session's
  server-side scope. Nothing on a page can supply it.
* **A check of one monitor** — its owner, for one of their own *running*
  monitors (starting one, Retry, Extend), at most once a minute per
  monitor for an ordinary account. The worker then checks only that
  monitor early; everything else keeps its own interval.

Whose monitor it is comes from the store, which only ever reads the
signed-in person's own documents — never from the id alone.
"""

from __future__ import annotations

import threading
import time
from typing import Callable

from config import store
from monitor import state

#: Seconds between two on-demand checks of the same monitor by an ordinary
#: account. Enough to stop a Retry button being hammered; short enough that
#: nobody waiting on a real problem notices.
MEMBER_COOLDOWN = 60.0

CATALOGUE_WORKFLOW = "catalogue-sync.yml"


class DispatchNotAllowed(PermissionError):
    """The signed-in person may not start this."""


_lock = threading.Lock()
_last: dict[tuple[str, str], float] = {}
_clock: Callable[[], float] = time.monotonic


def _scope() -> state.Scope:
    scope = state._signed_in_scope()
    if scope is None:
        raise DispatchNotAllowed("Sign in first.")
    return scope


#: Above this many remembered requests, the ones whose cooldown has passed are
#: forgotten — they no longer matter — so the table cannot grow without end
#: in a long-lived app process (audit SEC-08f).
_PRUNE_ABOVE = 1000


def _cooldown(uid: str, monitor_id: str) -> None:
    with _lock:
        now = _clock()
        if len(_last) > _PRUNE_ABOVE:
            for key in [k for k, at in _last.items() if now - at >= MEMBER_COOLDOWN]:
                del _last[key]
        last = _last.get((uid, monitor_id))
        if last is not None and now - last < MEMBER_COOLDOWN:
            wait = int(MEMBER_COOLDOWN - (now - last)) + 1
            raise DispatchNotAllowed(f"A check was just requested. Try again in {wait} seconds.")
        _last[(uid, monitor_id)] = now


def check_now(monitor_id: str = "", *, force: bool = True) -> tuple[bool, str]:
    """Ask the worker to check now. Raises :class:`DispatchNotAllowed`."""
    scope = _scope()
    if not monitor_id:
        if not scope.admin:
            raise DispatchNotAllowed("Only the admin account can run a check of every monitor.")
        from monitor import engine

        if engine.enabled():
            return engine.wake()
    else:
        owned = state.get_monitor(monitor_id)   # the store reads this person's own only
        if owned is None or not owned.is_running():
            raise DispatchNotAllowed("That isn't one of your running monitors.")
        if owned.on_engine:
            from monitor import engine

            if not scope.admin:
                _cooldown(scope.uid, monitor_id)
            watch_engine()
            return engine.wake(monitor_id)
    if monitor_id:
        if not scope.admin:
            _cooldown(scope.uid, monitor_id)
    with store.dispatch_grant():
        return store.request_check_now(monitor_id, force=force)


def refresh_catalogue(city: str) -> tuple[bool, str]:
    """Re-sync the movie catalogue. The administrator only."""
    scope = _scope()
    if not scope.admin:
        raise DispatchNotAllowed("Only the admin account can refresh the catalogue.")
    with store.dispatch_grant():
        return store.dispatch_workflow(CATALOGUE_WORKFLOW, {"city": city})


WATCHDOG_WORKFLOW = "engine-watchdog.yml"
#: GitHub keeps one waiting run beside the one at work; more are of no use.
WATCHDOG_COOLDOWN = 240.0


def watch_engine() -> bool:
    """Have the watchdog on GitHub look from now on, because a monitor began:
    its schedule alone may be hours away. Only a hint, never waited for, and
    nothing of the monitor is told. Without a GitHub token here the schedule
    remains."""
    _scope()                                               # somebody is signed in
    with _lock:
        last, now = _last.get(("", WATCHDOG_WORKFLOW)), _clock()
        if last is not None and now - last < WATCHDOG_COOLDOWN:
            return False
        _last[("", WATCHDOG_WORKFLOW)] = now
    if not store.github_token():
        return False

    def go() -> None:
        with store.dispatch_grant():
            ok, _ = store.dispatch_workflow(WATCHDOG_WORKFLOW, {"dry_run": "false", "by": "website"})
        print(f"[dispatch] engine watchdog {'asked to look' if ok else 'not started; its schedule remains'}", flush=True)

    threading.Thread(target=go, name="tr-watchdog", daemon=True).start()
    return True


def sync_engine_catalogue() -> tuple[bool, str]:
    """Ask the Apps Script engine for one more round of its catalogue. The
    administrator only; the engine has limits of its own."""
    from monitor import engine

    if not _scope().admin:
        raise DispatchNotAllowed("Only the admin account can ask for a catalogue round.")
    return engine.request_sync()


def add_film(link: str) -> tuple[bool, str]:
    """Have the catalogue job add one film by its BookMyShow link. The
    administrator only. The link is checked here and taken apart again there."""
    from monitor.catalogue import link_parts
    from platforms.base import PlatformError

    scope = _scope()
    if not scope.admin:
        raise DispatchNotAllowed("Only the admin account can add a film.")
    try:
        url = link_parts(link)["url"]
    except PlatformError as exc:
        return False, str(exc)
    with store.dispatch_grant():
        return store.dispatch_workflow(CATALOGUE_WORKFLOW, {"link": url})


__all__ = ["CATALOGUE_WORKFLOW", "DispatchNotAllowed", "MEMBER_COOLDOWN", "add_film", "check_now", "refresh_catalogue", "sync_engine_catalogue", "watch_engine"]
