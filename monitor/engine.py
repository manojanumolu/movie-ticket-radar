"""The website's side of the Apps Script engine (``engine/``).

The engine checks the monitors whose ``engine`` is "v3". It finds them in
Firestore by itself, so everything here is a convenience on top:

* :func:`wake` asks it to look now instead of at the next minute. The message
  is signed, dated and used once; it can name a saved monitor and nothing else.
  When it does not get through, nothing is lost.
* :func:`overlay` puts what the engine says of itself over the stored records,
  so a page shows how things are now and not when a record was last written.
* The list of theatres the engine can ask for (``config/venue_registry.json``
  and those the administrator added).

Off until the deployment says otherwise: secrets ``[engine] enabled, url,
secret`` (or ``TICKETRADAR_ENGINE_ENABLED``, ``_URL``, ``_SECRET``). While it is
off, the application is exactly what it was without it.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit

from config.timezone import now_ist, parse_iso, to_iso
from monitor.models import Monitor
from monitor.policy import ENGINE_DEFAULT_INTERVAL, ENGINE_INTERVALS
from monitor.state import HELD_PAUSED, HELD_REFUSED, HELD_STOPPED, MonitorState, check_every

REGISTRY = Path(__file__).resolve().parent.parent / "config" / "venue_registry.json"
_URL = re.compile(r"^https://script\.google\.com/macros/s/[A-Za-z0-9_-]{20,200}/exec$")
VENUE_CODE = re.compile(r"^[A-Z0-9]{3,6}$")
SLUG = re.compile(r"^[a-z0-9-]{1,80}$")
#: The engine writes at least every two minutes; silent for this long, it is off.
OFFLINE_AFTER = timedelta(minutes=10)
#: Days read for "any date" (``anyDateSpan`` in ``engine/src/10_config.js``).
ANY_DATE_SPAN = 3
HIGH_WINDOW_HOURS = 4
WAKE_TIMEOUT = 40.0


# ── Settings ──────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Settings:
    enabled: bool = False
    url: str = ""
    secret: str = ""

    @property
    def can_wake(self) -> bool:
        return self.enabled and bool(_URL.match(self.url)) and len(self.secret) >= 32


def settings() -> Settings:
    def one(key: str) -> str:
        value = os.environ.get(f"TICKETRADAR_ENGINE_{key.upper()}", "").strip()
        if value:
            return value
        try:
            import streamlit as st
            from streamlit.runtime.scriptrunner import get_script_run_ctx

            if get_script_run_ctx(suppress_warning=True) is None:
                return ""       # a tool or a test, not a page: the environment decides
            return str(st.secrets.get("engine", {}).get(key, "")).strip()
        except Exception:  # noqa: BLE001 - no secrets file in tests and local runs
            return ""

    return Settings(one("enabled").lower() in {"1", "true", "yes", "on"}, one("url"), one("secret"))


def enabled() -> bool:
    return settings().enabled


# ── Theatres ──────────────────────────────────────────────────────────────
@lru_cache(maxsize=1)
def builtin_venues() -> dict[str, dict[str, str]]:
    return json.loads(REGISTRY.read_text(encoding="utf-8"))["venues"]


def venues(added: dict[str, dict[str, Any]] | None = None) -> dict[str, dict[str, Any]]:
    """Theatres with both codes, as the engine merges them itself."""
    out: dict[str, dict[str, Any]] = {code: dict(v) for code, v in builtin_venues().items()}
    for code, v in (added or {}).items():
        if (VENUE_CODE.match(code) and isinstance(v, dict) and VENUE_CODE.match(str(v.get("company_code") or ""))
                and v.get("enabled") is not False):
            out[code] = {**out.get(code, {}), **{k: v[k] for k in ("name", "company_code", "slug") if v.get(k)}}
    return out


#: How a theatre stands with the engine, and how it is said.
VENUE_STATES = {
    "verified": "Verified: it has answered with shows",
    "unverified": "Not verified yet: its codes are known, no answer with shows has been seen",
    "unavailable": "Not answering at the moment",
    "refused": "BookMyShow refuses requests",
    "unsupported": "Not supported: its company code is not known",
}


def venue_state(code: str, status: "EngineStatus | None", added: dict[str, dict[str, Any]] | None = None) -> str:
    if code not in venues(added):
        return "unsupported"
    said = str(((status.venues if status else {}).get(code) or {}).get("state") or "unverified")
    return said if said in VENUE_STATES else "unverified"


# ── What the engine says of itself ────────────────────────────────────────
@dataclass(frozen=True)
class EngineStatus:
    raw: dict[str, Any] = field(default_factory=dict)

    def _map(self, key: str) -> dict[str, Any]:
        value = self.raw.get(key)
        return value if isinstance(value, dict) else {}

    def _time(self, key: str) -> datetime | None:
        value = self.raw.get(key)
        return parse_iso(value) if isinstance(value, str) else None

    @property
    def heartbeat(self) -> datetime | None:
        return self._time("heartbeat_at")

    @property
    def last_ok_check(self) -> datetime | None:
        return self._time("last_ok_check_at")

    @property
    def mode(self) -> str:
        return str(self.raw.get("mode") or "")

    @property
    def source(self) -> dict[str, Any]:
        return self._map("source")

    @property
    def groups(self) -> dict[str, dict[str, Any]]:
        return {k: v for k, v in self._map("groups").items() if isinstance(v, dict)}

    @property
    def venues(self) -> dict[str, dict[str, Any]]:
        return {k: v for k, v in self._map("venues").items() if isinstance(v, dict)}

    @property
    def quota(self) -> dict[str, Any]:
        return self._map("quota")

    @property
    def catalogue(self) -> dict[str, Any]:
        return self._map("catalogue")

    def online(self, at: datetime) -> bool:
        beat = self.heartbeat
        return self.mode != "stopped" and (beat is not None and -timedelta(minutes=5) <= at - beat <= OFFLINE_AFTER)


def read_status(raw: Any) -> EngineStatus | None:
    return EngineStatus(raw) if isinstance(raw, dict) and raw else None


#: (tone, headline, what it means): the one line for the whole engine.
def headline(status: EngineStatus | None, active: int, at: datetime) -> tuple[str, str, str]:
    if status is None:
        return "bad", "Engine not running", "It has never reported. Monitors are saved, and nothing checks them until it is started."
    if status.mode == "stopped":
        return "warn", "Engine stopped", "Its owner stopped it. Nothing is being checked until it is started again."
    beat = status.heartbeat
    if not status.online(at):
        return "bad", "Engine offline", ("It last reported " + (beat.strftime("%d %b, %I:%M %p").lstrip("0") if beat else "at an unknown time")
                                         + ". Nothing is being checked.")
    source, state = status.source, str(status.source.get("state") or "")
    if status.mode == "quota":
        return "bad", "Paused for today's quota", "Google's daily allowance is nearly used up. Checks go on by themselves when it frees up."
    if status.mode == "offline":
        return "bad", "Settings unreachable", "The engine is alive but cannot read Firestore, so it checks nothing."
    if status.mode == "standby":
        return "warn", "Standing by", "Another copy of the engine is at work."
    if state == "refused":
        return "bad", "BookMyShow refuses requests", "Every check has stopped until the owner decides. This is not a “no tickets” answer."
    if state in ("not_authorised", "unverified"):
        return "warn", "Waiting for the owner", "The engine is alive. It asks BookMyShow nothing until the owner allows it."
    if state == "rate_limited":
        until = parse_iso(source.get("until")) if isinstance(source.get("until"), str) else None
        return "warn", "BookMyShow asked us to wait", "Checks go on" + (f" after {until.strftime('%I:%M %p').lstrip('0')}." if until else " later.")
    if state == "unavailable":
        return "warn", "BookMyShow is not answering", "It is tried again by itself. This is not a “no tickets” answer."
    if not active and not status.raw.get("active_monitors"):
        return "info", "Engine online, nothing to watch", "That is healthy: no monitor is running, so no ticket is being checked."
    ok = status.last_ok_check
    if ok is None:
        return "warn", "Engine online, no answer yet", "No check has had a valid answer so far."
    if at - ok > timedelta(minutes=30):
        return "warn", "Engine online, answers are old", f"The last valid answer came {ok.strftime('%d %b, %I:%M %p').lstrip('0')}."
    return "ok", "Engine online", f"Last valid answer {ok.strftime('%I:%M %p').lstrip('0')}."


def overlay(monitors: Iterable[Monitor], states: dict[str, MonitorState], status: EngineStatus | None,
            at: datetime | None = None) -> dict[str, MonitorState]:
    """The stored records with the engine's current word over them. A record is
    written when something changes or every ten minutes; the engine's own
    status, every two. Only times the engine really reported are used."""
    at = at or now_ist()
    out = dict(states)
    for monitor in monitors:
        if not monitor.on_engine:
            continue
        state = copy.deepcopy(out.get(monitor.id)) or MonitorState()
        out[monitor.id] = state
        state.listed_at = state.last_success_at            # one answer holds every version a theatre lists
        if not monitor.is_running(at) or state.engine.get("state") == "rejected":
            continue
        state.engine["online"] = bool(status and status.online(at))
        if status is None:
            continue
        mine = [status.groups[g] for g in state.engine.get("groups") or [] if g in status.groups]
        oks = [parse_iso(g.get("last_ok")) for g in mine]
        tries = [t for t in (parse_iso(g.get("last_try")) for g in mine) if t]
        if tries:
            state.last_check_at = max([*tries, *([state.last_check_at] if state.last_check_at else [])])
        if mine and all(oks):
            # As good as its oldest part: one theatre that answers does not
            # speak for another that does not.
            fresh = min(oks)
            if state.last_success_at is None or fresh > state.last_success_at:
                state.last_success_at = state.listed_at = fresh
                for target in state.targets.values():
                    if target.seen_at and not state.consecutive_errors:
                        target.seen_at = fresh
        if mine:
            state.engine["effective_minutes"] = min(int(g.get("effective_minutes") or 60) for g in mine)
            state.engine["wanted_minutes"] = min(int(g.get("wanted_minutes") or 60) for g in mine)
            state.engine["high_priority"] = any(g.get("high_priority") for g in mine)
            state.engine["next_at"] = to_iso(min(dues)) if (dues := [d for g in mine if (d := due_at(g))]) else ""
            # Each of its theatres by itself: one that answers does not speak
            # for another.
            heard: dict[str, list[datetime | None]] = {}
            for g in mine:
                heard.setdefault(str(g.get("venue") or ""), []).append(parse_iso(g.get("last_ok")))
            state.engine["heard"] = {k: to_iso(min(v)) if all(v) else "" for k, v in heard.items() if k}
        source = str(status.source.get("state") or "")
        if source in ("refused", "not_authorised", "unverified", "rate_limited", "unavailable"):
            until = parse_iso(status.source.get("until")) if isinstance(status.source.get("until"), str) else None
            why = HELD_REFUSED if source == "refused" else HELD_PAUSED if until else HELD_STOPPED
            state.hold(why, state.held_since or parse_iso(status.source.get("refused_at") or None), until)
        elif status.online(at):
            state.hold("", None, None)
    return out


def every(monitor: Monitor, state: MonitorState) -> int:
    """Minutes between checks as they really are."""
    return check_every(monitor, state)


def slower_because(monitor: Monitor, state: MonitorState) -> str:
    """Why it is checked less often than was chosen, or ""."""
    if not monitor.on_engine or every(monitor, state) <= chosen(monitor, state):
        return ""
    return str(state.engine.get("reason") or "daily quota")


def chosen(monitor: Monitor, state: MonitorState) -> int:
    """The interval the person asked for, as the engine took it: an ordinary
    account has ten minutes at least."""
    said = state.engine.get("chosen_minutes")
    return said if type(said) is int and said > monitor.interval_minutes else monitor.interval_minutes


@dataclass(frozen=True)
class Pace:
    """What was asked for and what is done, said apart."""

    chosen: int
    now: int
    why: str = ""          # "" when both are the same and nothing is held back
    more: str = ""         # what follows from it
    tone: str = ""         # "amber" while it is slower than chosen, "ok" while faster

    @property
    def differs(self) -> bool:
        return self.now != self.chosen


def minutes(n: int) -> str:
    return f"{n} minute{'s' if n != 1 else ''}"


def pace(monitor: Monitor, state: MonitorState) -> Pace:
    asked, now = chosen(monitor, state), every(monitor, state)
    if not monitor.on_engine:
        return Pace(asked, now)
    wanted, high = state.engine.get("wanted_minutes"), bool(state.engine.get("high_priority"))
    budget = "Daily request budget" if "request" in str(state.engine.get("reason") or "") else "Daily runtime budget"
    if now > asked:
        return Pace(asked, now, f"{budget} protection", "Checked again every few minutes; it speeds up by itself", "amber")
    if high and now < asked:
        return Pace(asked, now, "Pre-show priority", "A chosen show begins within hours", "ok")
    if high and isinstance(wanted, int) and now > wanted:
        return Pace(asked, now, "", f"The extra checks before a show wait for room in the {budget.lower()}")
    if now < asked:
        return Pace(asked, now, "Shared checks", "Another monitor of the same cinema and date asks more often", "ok")
    return Pace(asked, now)


#: The engine's minute comes once a minute, and its word is stored a moment
#: later: this long after a check was due, it is waited for, not "overdue".
DUE_GRACE = timedelta(seconds=150)


def due_at(group: dict[str, Any]) -> datetime | None:
    """When a theatre and date is asked again: as the engine says (3.2), or
    from its last request and its interval."""
    if said := parse_iso(group.get("next_at")) if isinstance(group.get("next_at"), str) else None:
        return said
    tried, every_ = parse_iso(group.get("last_try")) if isinstance(group.get("last_try"), str) else None, group.get("effective_minutes")
    return tried + timedelta(minutes=every_) if tried and type(every_) is int else None


# ── "Check now" ───────────────────────────────────────────────────────────
def signed(monitor_id: str, secret: str, *, now: float | None = None, nonce: str = "", action: str = "check") -> dict[str, str]:
    message = {"v": "1", "action": action, "monitor_id": monitor_id, "ts": str(int(now if now is not None else time.time())),
               "nonce": nonce or secrets.token_hex(16)}
    text = "\n".join(message[k] for k in ("v", "action", "monitor_id", "ts", "nonce"))
    return {**message, "sig": hmac.new(secret.encode(), text.encode(), hashlib.sha256).hexdigest()}


def _call(url: str, body: dict[str, str], timeout: float) -> dict[str, Any]:
    """Apps Script runs the call, then sends the browser elsewhere for the
    answer. That second address is followed once, only to Google's own."""
    import requests

    first = requests.post(url, data=json.dumps(body), headers={"Content-Type": "application/json"}, timeout=timeout,
                          allow_redirects=False)
    if first.status_code in (302, 303):
        where = first.headers.get("Location", "")
        parts = urlsplit(where)
        if parts.scheme != "https" or parts.hostname != "script.googleusercontent.com":
            return {}
        first = requests.get(where, timeout=timeout, allow_redirects=False)
    if first.status_code != 200:
        return {}
    answer = first.json()
    return answer if isinstance(answer, dict) else {}


def wake(monitor_id: str = "", *, call: Callable[[str, dict[str, str], float], dict[str, Any]] = _call,
         wait: float = 3.0) -> tuple[bool, str]:
    """Ask the engine to look now. True when it was asked, or may have been.

    The page does not wait for the check itself: the call goes on by itself
    after ``wait`` seconds and the result is read from Firestore like any
    other. A call that fails is no problem of the monitor: it is saved, and
    the engine finds it within three minutes."""
    at = settings()
    if not at.enabled:
        return False, "The monitoring engine is not switched on."
    later = "The engine finds it at its next look, within three minutes."
    if not at.can_wake:
        return True, later
    said: list[dict[str, Any]] = []

    def go() -> None:
        try:
            said.append(call(at.url, signed(monitor_id, at.secret), WAKE_TIMEOUT))
        except Exception as exc:  # noqa: BLE001 - never the page's problem
            print(f"[engine] the call did not get through ({type(exc).__name__})", flush=True)
            said.append({})

    thread = threading.Thread(target=go, name="tr-engine-wake", daemon=True)
    thread.start()
    thread.join(wait)
    if said and not said[0].get("ok"):
        return True, later
    return True, "The engine is checking now."


#: What the engine answers to a request for a round of its catalogue.
_SYNC_SAID = {
    "stopped": "The engine is stopped. Its owner starts it, not this page.",
    "catalogue_off": "The engine's catalogue is switched off.",
    "refused": "BookMyShow refuses the engine's requests, so none is sent.",
    "not_authorised": "The engine waits for its owner's permission.",
    "rate_limited": "BookMyShow asked the engine to wait, so none is sent now.",
    "unavailable": "BookMyShow is not answering the engine at the moment.",
    "busy": "The engine was called often just now. Try again in a minute.",
    "unknown": "The installed engine does not know this request yet. It needs the 3.1 update.",
}


def can_sync(status: EngineStatus | None) -> bool:
    """Does the installed engine take a request for a round (3.1 on)?"""
    able = status.raw.get("can") if status is not None else None
    return isinstance(able, list) and "sync" in able


def request_sync(*, call: Callable[[str, dict[str, str], float], dict[str, Any]] | None = None) -> tuple[bool, str]:
    """Ask the engine for one more round of its catalogue. It decides: behind
    its monitors, through its own gate, once in half an hour."""
    at = settings()
    if not at.can_wake:
        return False, "The engine cannot be called from here."
    try:
        answer = (call or _call)(at.url, signed("", at.secret, action="sync"), WAKE_TIMEOUT)
    except Exception as exc:  # noqa: BLE001 - said, not raised
        print(f"[engine] the call did not get through ({type(exc).__name__})", flush=True)
        answer = {}
    if answer.get("ok"):
        return True, ("A round is under way already." if answer.get("status") == "running" else
                      "Asked. The engine reads its cinemas over the next minutes; this page shows them as they come.")
    if answer.get("why") == "recent":
        return False, f"They were read a moment ago. Try again in {answer.get('minutes') or 30} minutes."
    return False, _SYNC_SAID.get(str(answer.get("why")), "The engine did not answer. Its next round runs by itself.")


# ── What it is doing, in one word ─────────────────────────────────────────
def activity(status: EngineStatus | None, active: int, at: datetime) -> str:
    """ONLINE, IDLE, CHECKING, DELAYED, STOPPED or OFFLINE. Idle is healthy:
    there is nothing to check."""
    if status is None or not status.heartbeat:
        return "OFFLINE"
    if status.mode == "stopped":
        return "STOPPED"
    if not status.online(at):
        return "OFFLINE"
    if headline(status, active, at)[0] in ("warn", "bad"):
        return "DELAYED"
    if not active and not status.groups:
        return "IDLE"
    return "CHECKING" if status.last_ok_check and at - status.last_ok_check < timedelta(minutes=2) else "ONLINE"


def next_check(status: EngineStatus | None) -> datetime | None:
    """When the first of the engine's theatre-dates is due again."""
    return min((due for group in (status.groups if status is not None else {}).values() if (due := due_at(group))), default=None)


__all__ = ["ANY_DATE_SPAN", "DUE_GRACE", "Pace", "activity", "chosen", "due_at", "minutes", "pace", "can_sync", "next_check", "request_sync", "ENGINE_DEFAULT_INTERVAL", "ENGINE_INTERVALS", "EngineStatus", "HIGH_WINDOW_HOURS", "Settings",
           "VENUE_STATES", "builtin_venues", "enabled", "every", "headline", "overlay", "read_status", "settings", "signed",
           "slower_because", "venue_state", "venues", "wake"]
