"""Monitor worker progress on its own schedule using GitHub's API and runners.

Firestore access is read-only. A bot-owned GitHub issue stores the notification
episode across failed, cancelled and missing workflow runs. GitHub and SMTP
cannot atomically agree on delivery. If acceptance is ambiguous or a run stops
between the durable send intent and confirmation, report the uncertainty and
wait for mailbox reconciliation. Automatic retries apply to definite failures.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Callable
from uuid import uuid4

from config.timezone import now_ist

WORKER_WORKFLOW = "bookmyshow-monitor.yml"
ISSUE_TITLE = "TicketRadar watchdog notification state (managed)"
ISSUE_BOT = "github-actions[bot]"
ISSUE_PREFIX = (
    "Machine-managed TicketRadar watchdog state. Preserve this issue across runs.\n"
    "For a sending or uncertain notification, check the operator mailbox. "
    "Set that field to confirmed if received, or pending to authorize a retry.\n"
    "Do not copy monitor details into this issue.\n\n"
    "<!-- ticketradar-watchdog:v1\n"
)
ISSUE_SUFFIX = "\n-->"
DELIVERY = {"pending", "sending", "confirmed", "uncertain"}
REASONS = {"stale", "store_unavailable", "credentials_refused"}


class StateUnavailable(Exception):
    """A snapshot or state record could not be interpreted safely."""


@dataclass(frozen=True)
class Episode:
    started: str
    salt: str
    affected: dict[str, str]
    reason: str
    outage: str = "pending"
    recovery: str = "pending"
    phase: str = "active"

    @classmethod
    def start(cls, at: datetime, reason: str) -> Episode:
        return cls(at.isoformat(), uuid4().hex, {}, reason)

    def fingerprint(self, monitor_id: str) -> str:
        return hashlib.sha256(f"{self.salt}:{monitor_id}".encode()).hexdigest()


def _timestamp(value: str) -> datetime:
    timestamp = datetime.fromisoformat(value)
    if timestamp.utcoffset() is None:
        raise ValueError("missing timezone")
    return timestamp


def stale_after(interval_minutes: int) -> timedelta:
    return max(timedelta(minutes=20), timedelta(minutes=3 * max(1, int(interval_minutes or 0))))


Api = Callable[..., Any]


def github(token: str, repo: str) -> Api:
    def request(path: str, *, method: str = "GET", data: dict | None = None) -> Any:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{repo}{path}",
            data=json.dumps(data).encode() if data is not None else None,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                     "Content-Type": "application/json", "Cache-Control": "no-cache",
                     "X-GitHub-Api-Version": "2022-11-28"},
            method=method,
        )
        with urllib.request.urlopen(req, timeout=10) as response:
            return json.load(response)

    return request


def _episode_from_body(body: str) -> Episode:
    try:
        if not body.startswith(ISSUE_PREFIX) or not body.endswith(ISSUE_SUFFIX):
            raise ValueError
        episode = Episode(**json.loads(body[len(ISSUE_PREFIX):-len(ISSUE_SUFFIX)]))
        _timestamp(episode.started)
        if (re.fullmatch(r"[0-9a-f]{32}", episode.salt) is None
                or episode.phase not in {"active", "recovered", "ended"}
                or episode.reason not in REASONS
                or episode.outage not in DELIVERY or episode.recovery not in DELIVERY):
            raise ValueError
        for fingerprint, since in episode.affected.items():
            if re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None:
                raise ValueError
            _timestamp(since)
        return episode
    except (AttributeError, TypeError, ValueError) as exc:
        raise StateUnavailable("invalid episode record") from exc


class IssueStore:
    def __init__(self, api: Api):
        self.api = api
        self.number: int | None = None

    @staticmethod
    def _is_record(issue: dict) -> bool:
        return (issue.get("title") == ISSUE_TITLE and
                (issue.get("user") or {}).get("login") == ISSUE_BOT and "pull_request" not in issue)

    def load(self) -> Episode | None:
        matches = []
        # Use the repository issue list rather than the search index. Fail
        # closed if the capped scan cannot establish a unique record.
        for page in range(1, 4):
            issues = self.api(f"/issues?state=all&creator=github-actions%5Bbot%5D&per_page=100&page={page}")
            if not isinstance(issues, list):
                raise StateUnavailable("unknown issue list")
            matches.extend(issue for issue in issues if self._is_record(issue))
            if len(issues) < 100:
                break
        else:
            raise StateUnavailable("episode lookup exceeded its page limit")
        if not matches:
            return None
        if len(matches) != 1:
            raise StateUnavailable("multiple episode records")
        issue = self.api(f"/issues/{matches[0]['number']}")
        if not self._is_record(issue):
            raise StateUnavailable("episode record changed identity")
        self.number = issue["number"]
        return _episode_from_body(issue["body"])

    def save(self, episode: Episode) -> None:
        body = ISSUE_PREFIX + json.dumps(asdict(episode), sort_keys=True, separators=(",", ":")) + ISSUE_SUFFIX
        if self.number is None:
            # A lost response is resolved by the next invocation's lookup.
            saved = self.api("/issues", method="POST", data={"title": ISSUE_TITLE, "body": body})
        else:
            saved = self.api(f"/issues/{self.number}", method="PATCH", data={"body": body})
        if not self._is_record(saved) or saved.get("body") != body:
            raise StateUnavailable("episode save could not be confirmed")
        self.number = saved["number"]


def _worker_status(api: Api) -> str:
    data = api(f"/actions/workflows/{WORKER_WORKFLOW}/runs?per_page=5")
    if not isinstance(data, dict) or not isinstance(data.get("workflow_runs"), list):
        raise StateUnavailable("unknown worker history")
    runs = data["workflow_runs"]
    for status in ("in_progress", "queued", "waiting", "pending", "requested"):
        if any(run["status"] == status for run in runs):
            return status
    if not runs:
        return "no_runs"
    conclusion = runs[0].get("conclusion")
    return conclusion if conclusion in {"success", "failure", "cancelled", "timed_out"} else "no_active_run"


def _send(subject: str, text: str) -> None:
    from html import escape

    from notifications.email import credentials, send_email

    address, _ = credentials()
    send_email(address, subject, f"<p>{escape(text)}</p>", text)


def _deliver(store: IssueStore, episode: Episode, kind: str, send: Callable[[str, str], None],
             text: str, say: Callable[[str], None]) -> bool:
    from notifications.email import DeliveryUncertain

    state = getattr(episode, kind)
    if state == "confirmed":
        return True
    if state in {"sending", "uncertain"}:
        if state == "sending":
            store.save(replace(episode, **{kind: "uncertain"}))
        say(f"::error::[watchdog] {kind} email acceptance is uncertain; check the state issue and mailbox")
        return False

    store.save(replace(episode, **{kind: "sending"}))
    subject = ("TicketRadar monitoring is interrupted" if kind == "outage"
               else "TicketRadar monitoring is checking again")
    try:
        send(subject, text)
    except DeliveryUncertain:
        store.save(replace(episode, **{kind: "uncertain"}))
        say(f"::error::[watchdog] {kind} email acceptance is uncertain; check the state issue and mailbox")
        return False
    except Exception as exc:
        store.save(replace(episode, **{kind: "pending"}))
        say(f"::error::[watchdog] {kind} email failed ({type(exc).__name__}); eligible to retry")
        return False
    phase = "recovered" if kind == "recovery" else episode.phase
    store.save(replace(episode, phase=phase, **{kind: "confirmed"}))
    say(f"[watchdog] {kind} email accepted by SMTP")
    return True


def _observe(monitors: list, states: dict, at: datetime) -> tuple[dict, set[str], int]:
    running = {monitor.id: monitor for monitor in monitors if monitor.is_running(at)}
    stale = set()
    failed = 0
    for monitor_id, monitor in running.items():
        state = states.get(monitor_id)
        since = (state.last_check_at if state else None) or monitor.created_at
        if since is None or at - since > stale_after(monitor.interval_minutes):
            stale.add(monitor_id)
        elif state and state.consecutive_errors:
            failed += 1
    return running, stale, failed


def _observe_episode(episode: Episode, running: dict, states: dict, stale: set[str],
                     at: datetime) -> tuple[Episode, str]:
    affected = dict(episode.affected)
    fingerprints = {episode.fingerprint(monitor_id): monitor_id for monitor_id in running}
    if episode.reason != "stale" and not affected:
        # The store was unreadable when the episode began. A new monitor
        # cannot supply evidence for monitoring that existed at that time.
        started = _timestamp(episode.started)
        for fingerprint, monitor_id in fingerprints.items():
            if running[monitor_id].created_at <= started:
                affected[fingerprint] = episode.started
    eligible = {fingerprint: monitor_id for fingerprint, monitor_id in fingerprints.items()
                if fingerprint in affected}
    if not eligible:
        return episode, "ended"
    for monitor_id in stale:
        affected.setdefault(episode.fingerprint(monitor_id), at.isoformat())
    episode = replace(episode, affected=affected)
    if stale:
        return episode, "active"
    for fingerprint, monitor_id in eligible.items():
        state = states.get(monitor_id)
        success = state.last_success_at if state else None
        if success is None or success <= _timestamp(affected[fingerprint]):
            return episode, "active"
    return episode, "recovered"


def _outage_text(episode: Episode) -> str:
    if episode.reason == "credentials_refused":
        return "The TicketRadar watchdog's Firestore credentials were refused. Monitor progress is unknown."
    if episode.reason == "store_unavailable":
        return "The TicketRadar watchdog could not read Firestore. Monitor progress is unknown."
    return f"TicketRadar detected stale checks for {len(episode.affected)} monitor(s) in this episode."


def _check(read: Callable, api: Api, send: Callable, at: datetime, say: Callable) -> bool:
    store = IssueStore(api)
    episode = store.load()
    worker = _worker_status(api)
    if episode is not None and episode.phase == "active" and episode.recovery == "confirmed":
        # Mailbox reconciliation can confirm a send interrupted before closure.
        episode = replace(episode, phase="recovered")
        store.save(episode)
    try:
        monitors, states = read()
    except StateUnavailable:
        raise
    except Exception as exc:
        say(f"[watchdog] Firestore read failed ({type(exc).__name__})")
        if episode is None or episode.phase != "active":
            reason = "credentials_refused" if getattr(exc, "status", 0) in (401, 403) else "store_unavailable"
            episode = Episode.start(at, reason)
            store.save(episode)
        if episode.recovery != "pending":
            return False
        return _deliver(store, episode, "outage", send, _outage_text(episode), say)

    running, stale, provider_failures = _observe(monitors, states, at)
    say(f"[watchdog] running={len(running)} stale={len(stale)} failed_checks={provider_failures} worker={worker}")
    if episode is not None and episode.phase == "active":
        updated, progress = _observe_episode(episode, running, states, stale, at)
        if progress == "ended":
            store.save(replace(updated, phase="ended"))
            say("[watchdog] outage episode closed: affected monitoring ended")
        else:
            return _handle_active(store, episode, updated, progress, send, say)
    if not stale:
        return True
    episode = Episode.start(at, "stale")
    episode = replace(episode, affected={episode.fingerprint(monitor_id): episode.started
                                         for monitor_id in stale})
    store.save(episode)
    return _deliver(store, episode, "outage", send, _outage_text(episode), say)


def _handle_active(store: IssueStore, episode: Episode, updated: Episode, progress: str,
                   send: Callable, say: Callable) -> bool:
    if updated != episode:
        store.save(updated)
    if progress == "active":
        return _deliver(store, updated, "outage", send, _outage_text(updated), say)
    if updated.outage == "pending":
        # The outage ended before a definite successful outage send.
        store.save(replace(updated, phase="recovered"))
        return True
    if updated.outage != "confirmed":
        return _deliver(store, updated, "outage", send, _outage_text(updated), say)

    return _deliver(store, updated, "recovery", send,
                    "Affected TicketRadar monitors have recorded newer successful checks.", say)


def run(*, read: Callable, api: Api, send: Callable | None = None,
        at: datetime | None = None, say: Callable[[str], None] = print) -> bool:
    """Return whether this invocation completed without a notification or state fault."""
    try:
        return _check(read, api, send or _send, at or now_ist(), say)
    except Exception as exc:
        status = exc.code if isinstance(exc, urllib.error.HTTPError) else ""
        say(f"::error::[watchdog] could not verify monitor or notification state ({type(exc).__name__} {status})")
        return False


def _read_store(at: datetime | None = None) -> tuple[list, dict]:
    from monitor import policy, state
    from monitor.models import Monitor, MonitorStatus
    from monitor.worker import require_worker_backend

    require_worker_backend(in_actions=True)
    store = state._backend()
    docs = store.client.query(state.MONITORS, equals={"status": MonitorStatus.ACTIVE.value})
    at = at or now_ist()
    monitors = []
    states = {}
    for monitor_id, doc in docs.items():
        # A malformed ACTIVE record cannot be counted as stopped or deleted.
        try:
            if policy.unknown_fields(doc):
                raise ValueError
            monitor = Monitor.from_dict({**doc, "id": monitor_id})
        except (KeyError, TypeError, ValueError) as exc:
            raise StateUnavailable("invalid active monitor") from exc
        monitors.append(monitor)
        if monitor.is_running(at):
            raw = store.client.get(state.STATES, monitor.id)
            if raw is not None:
                try:
                    states[monitor.id] = state.MonitorState.from_dict(raw)
                except (KeyError, TypeError, ValueError) as exc:
                    raise StateUnavailable("invalid monitor check state") from exc
    return monitors, states


def main() -> int:
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        print("::error::[watchdog] GitHub credentials or repository not configured")
        return 1
    at = now_ist()
    return 0 if run(read=lambda: _read_store(at), api=github(token, repo), at=at) else 1


if __name__ == "__main__":
    sys.exit(main())
