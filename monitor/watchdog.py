"""Monitor worker progress on its own schedule using GitHub's API and runners.

Firestore access is read-only. A bot-owned GitHub issue stores the notification
episode across failed, cancelled and missing workflow runs. GitHub and SMTP
cannot atomically agree on delivery. If acceptance is ambiguous or a run stops
between the durable send intent and confirmation, report the uncertainty and
wait for mailbox reconciliation (``docs/monitor-watchdog.md``). Automatic
retries apply to definite failures only.

The repository is public, so the issue is too: it holds no monitor data, only
a per-episode salt, keyed hashes of monitor IDs, ISO times and delivery
states. GitHub keeps every revision of the body in its public edit history.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Callable
from uuid import uuid4

from config import publiclog
from config.timezone import now_ist

WORKER_WORKFLOW = "bookmyshow-monitor.yml"
ISSUE_TITLE = "TicketRadar watchdog notification state (managed)"
ISSUE_BOT = "github-actions[bot]"
#: The exact issue listing: every issue and pull request, oldest first (new
#: ones are appended, so pagination never skips one), filtered in code by
#: title and author. No server-side creator filter: GitHub answers an
#: unmatched filter with an empty list, indistinguishable from "no record".
ISSUE_QUERY = "/issues?state=all&sort=created&direction=asc&per_page=100&page={page}"
ISSUE_PAGES = 20
STATE_MARKER = "<!-- ticketradar-watchdog:v1"
STATE_END = "-->"
ISSUE_INTRO = (
    "Machine-managed state of the TicketRadar monitoring watchdog. Keep this issue: do not close-and-recreate, "
    "rename or delete it, do not edit it while the workflow is enabled, and do not add monitor details to it.\n\n"
    "If a workflow run reports that an email attempt's acceptance is uncertain, wait for the run that records it "
    "as `\"uncertain\"` below, then check the operator mailbox (including spam) for the subject "
    "\"TicketRadar monitoring is interrupted\" (outage) or \"TicketRadar monitoring is checking again\" "
    "(recovery). Then add a comment to this issue — never an edit — with exactly one line:\n\n"
    "    watchdog-reconcile <code> <outage|recovery> <attempt> confirmed\n"
    "    watchdog-reconcile <code> <outage|recovery> <attempt> pending <token>\n\n"
    "where <code> is the `salt`'s first 8 characters, <attempt> the `outage_attempt` or `recovery_attempt` "
    "value and <token> the `outage_token` or `recovery_token` value below: `confirmed` if that attempt's email "
    "arrived (nothing is resent), `pending <token>` if it did not (the next run sends one new attempt; accepted "
    "only for an attempt recorded `uncertain`, with the token published in that record). Only the repository's "
    "owner, members and collaborators are obeyed. See docs/monitor-watchdog.md.\n\n"
)
DELIVERY = {"pending", "sending", "confirmed", "uncertain"}
COMMAND = re.compile(r"^\s*watchdog-reconcile\s+([0-9a-f]{8})\s+(outage|recovery)\s+([1-9][0-9]{0,5})\s+"
                     r"(confirmed|pending)(?:\s+([0-9a-f]{16}))?\s*$",
                     re.IGNORECASE | re.MULTILINE)
TRUSTED = {"OWNER", "MEMBER", "COLLABORATOR"}
COMMENT_PAGES = 20
REASONS = {"stale", "store"}
#: Extra full read attempts after the Firestore client's own retries fail
#: transiently, and the wait before each: a blip shorter than about a minute
#: never becomes an outage email (nor, later, a recovery email).
READ_RETRY_WAITS = (20, 40)


class StateUnavailable(Exception):
    """A snapshot or state record could not be interpreted safely."""


class CommandArrived(StateUnavailable):
    """A reconciliation comment arrived after this run read the record."""


@dataclass(frozen=True)
class Episode:
    started: str
    salt: str
    affected: dict[str, str]
    reason: str
    outage: str = "pending"
    recovery: str = "pending"
    phase: str = "active"
    seen_comment: int = 0              # the newest issue comment already read for commands
    # Delivery attempts: each send intent is a new numbered attempt. A
    # reconciliation names the attempt it is about. ``*_mark`` is the newest
    # comment id when that attempt was durably recorded ``uncertain``: only a
    # later comment can authorise its retry.
    outage_attempt: int = 0
    recovery_attempt: int = 0
    outage_mark: int = 0
    recovery_mark: int = 0
    # A fresh, unpredictable token, written in the same issue update that
    # records the attempt ``uncertain``. A ``pending`` must quote it: nobody
    # can, before that update is durable — so a comment racing the update
    # (posted after the mark was sampled, before the PATCH landed) cannot
    # authorise a retry.
    outage_token: str = ""
    recovery_token: str = ""

    @classmethod
    def start(cls, at: datetime, reason: str) -> Episode:
        return cls(at.isoformat(), uuid4().hex, {}, reason)

    def fingerprint(self, monitor_id: str) -> str:
        """What stands for a monitor in the public record. The salt is public
        too, so without the key an ID could be found by trying them all."""
        return publiclog.digest(f"{self.salt}:{monitor_id}")

    @property
    def code(self) -> str:
        """The episode's public code, named in reconciliation comments."""
        return self.salt[:8]


def _timestamp(value: str) -> datetime:
    timestamp = datetime.fromisoformat(value)
    if timestamp.utcoffset() is None:
        raise ValueError("missing timezone")
    return timestamp


def stale_after(interval_minutes: int) -> timedelta:
    return max(timedelta(minutes=20), timedelta(minutes=3 * max(1, int(interval_minutes or 0))))


# ──────────────────────────────────────────────────────────────────────────
# The shared BookMyShow pause (read-only)
# ──────────────────────────────────────────────────────────────────────────
#: Clock difference tolerated between the runner that recorded a 429 and the
#: one judging it.
HOLD_SKEW = timedelta(minutes=2)


def provider_hold(read_cooldown: Callable[[], Any] | None, at: datetime,
                  say: Callable[[str], None], who: str = "watchdog"):
    """The shared BookMyShow pause (``worker_runtime/bookmyshow_cooldown``),
    when it is one the request gate wrote and it could explain missing
    checks (:func:`_hold_inconsistency` lists what is required). Missing,
    unreadable, corrupt, inconsistent or implausible: None, so the caller
    keeps its ordinary outage behaviour. Expiry is judged by the caller
    (:func:`hold_explains`). One document read; never a write."""
    from platforms.request_gate import Cooldown

    if read_cooldown is None:
        return None
    try:
        raw = read_cooldown()
        view = raw if isinstance(raw, Cooldown) else Cooldown.parse(raw)
    except Exception as exc:  # noqa: BLE001 - unreadable or corrupt never explains a gap
        say(f"::warning::[{who}] could not read the shared BookMyShow pause ({type(exc).__name__}); "
            "missing checks are judged as usual")
        return None
    if not view.open:
        return None                       # no pause, or the episode is closed: nothing to explain
    problem = _hold_inconsistency(view, at)
    if problem is not None:
        say(f"::warning::[{who}] the shared BookMyShow pause is inconsistent ({problem}); missing checks "
            "are judged as usual")
        return None
    return view


def _hold_inconsistency(view, at: datetime) -> str | None:
    """Why an open cooldown record is not one ``request_gate.after_429``
    could have written, or None. That function always records
    ``last_429_at``, an ``until`` after it, ``strikes >= 1`` and ``pause_s``
    of at least the shortest pause (``RETRY_AFTER_MIN``) and at least
    ``until - <the 429>``, and never more than ``RETRY_AFTER_MAX`` (the
    probe and ramp phases keep those fields). Parseable but defaulted
    fields (a missing ``strikes`` or ``pause_s`` reads as 0) fail here."""
    from platforms.request_gate import RETRY_AFTER_MAX, RETRY_AFTER_MIN

    if view.until is None or view.last_429_at is None:
        return "no pause end or no 429 time"
    if view.strikes < 1:
        return "no 429 counted"
    if view.refused_at is not None:
        # A refusal: no end, so no length to compare (``after_429``).
        return "refusal recorded in the future" if view.last_429_at > at + HOLD_SKEW else None
    if not RETRY_AFTER_MIN.total_seconds() <= view.pause_s <= (RETRY_AFTER_MAX + HOLD_SKEW).total_seconds():
        return "pause length out of range"
    if view.until <= view.last_429_at:
        return "pause ends before the 429"
    if view.hold_started_at is not None and view.hold_started_at > view.last_429_at:
        return "hold began after its latest 429"
    if view.last_429_at > at + HOLD_SKEW:
        return "429 recorded in the future"
    if (view.until - view.last_429_at).total_seconds() > view.pause_s + 1:
        return "pause end later than its recorded length"
    return None


def hold_explains(hold, since: datetime | None, interval_minutes: int, at: datetime) -> bool:
    """Whether ``hold`` explains why a monitor last checked at ``since`` has
    no newer check at ``at``: the monitor was not yet stale when the pause
    began (a gap that started before the 429 is not BookMyShow's doing), and
    the pause is still in force or ended less than the monitor's ordinary
    limit (:func:`stale_after`) ago. After that, normal alerting applies."""
    if hold is None or since is None:
        return False
    limit = stale_after(interval_minutes)
    began = hold.hold_started_at or hold.last_429_at
    if began - since > limit:
        return False
    return at - hold.until <= limit


def _read_cooldown() -> Any:
    """The raw shared-pause document (one Firestore GET)."""
    from monitor import state
    from monitor.ratelimit import COOLDOWN_DOC
    from monitor.worker import require_worker_backend

    require_worker_backend(in_actions=True)
    return state._backend().load_worker_doc_strict(COOLDOWN_DOC)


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


def _normalise(body: str) -> str:
    return (body or "").replace("\r\n", "\n")


def _issue_body(episode: Episode) -> str:
    record = json.dumps(asdict(episode), sort_keys=True, indent=2)
    return f"{ISSUE_INTRO}{STATE_MARKER}\n{record}\n{STATE_END}\n"


def _episode_from_body(body: str) -> Episode:
    try:
        text = _normalise(body)
        start = text.index(STATE_MARKER) + len(STATE_MARKER)
        record = json.loads(text[start:text.index(STATE_END, start)])
        if not isinstance(record, dict):
            raise ValueError
        episode = Episode(**record)
        _timestamp(episode.started)
        if (re.fullmatch(r"[0-9a-f]{32}", episode.salt) is None
                or episode.phase not in {"active", "recovered", "ended"}
                or episode.reason not in REASONS
                or episode.outage not in DELIVERY or episode.recovery not in DELIVERY
                or not isinstance(episode.affected, dict)
                or any(not isinstance(value, int) or isinstance(value, bool) or value < 0
                       for value in (episode.seen_comment, episode.outage_attempt, episode.recovery_attempt,
                                     episode.outage_mark, episode.recovery_mark))
                or any(not isinstance(token, str) or (token and re.fullmatch(r"[0-9a-f]{16}", token) is None)
                       for token in (episode.outage_token, episode.recovery_token))):
            raise ValueError
        for fingerprint, since in episode.affected.items():
            if re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None:
                raise ValueError
            _timestamp(since)
        return episode
    except (AttributeError, TypeError, ValueError) as exc:
        raise StateUnavailable("invalid episode record: restore the JSON block in the state issue") from exc


class IssueStore:
    def __init__(self, api: Api):
        self.api = api
        self.number: int | None = None
        self.body: str | None = None        # the body as last read or written
        self.episode: Episode | None = None  # the episode as last read or written

    @staticmethod
    def _is_record(issue: dict) -> bool:
        user = issue.get("user") or {}
        return (issue.get("title") == ISSUE_TITLE and user.get("login") == ISSUE_BOT
                and user.get("type", "Bot") == "Bot" and "pull_request" not in issue)

    def _records(self) -> list[dict]:
        seen: dict[int, dict] = {}
        for page in range(1, ISSUE_PAGES + 1):
            issues = self.api(ISSUE_QUERY.format(page=page))
            if not isinstance(issues, list) or not all(isinstance(issue, dict) for issue in issues):
                raise StateUnavailable("unknown issue list")
            for issue in issues:
                if self._is_record(issue):
                    seen[issue["number"]] = issue          # an issue seen on two pages counts once
            if len(issues) < 100:
                return [seen[number] for number in sorted(seen)]
        raise StateUnavailable("episode lookup exceeded its page limit")

    def load(self) -> Episode | None:
        matches = self._records()
        if not matches:
            return None
        if len(matches) != 1:
            # Never guess which one holds the episode: a wrong guess resends
            # or suppresses an email. Retitle every duplicate but the oldest.
            numbers = ", ".join(f"#{issue['number']}" for issue in matches)
            raise StateUnavailable(f"multiple episode records ({numbers}); retitle all but the oldest")
        issue = self.api(f"/issues/{matches[0]['number']}")
        if not isinstance(issue, dict) or not self._is_record(issue):
            raise StateUnavailable("episode record changed identity")
        self.number, self.body = issue["number"], _normalise(issue.get("body"))
        self.episode = _episode_from_body(self.body)
        return self.episode

    def commands(self, episode: Episode) -> tuple[list[tuple[int, str, int, str, str]], int]:
        """Reconciliation commands for ``episode`` in comments newer than
        ``episode.seen_comment``, oldest first, and the newest comment id."""
        if self.number is None:
            return [], episode.seen_comment
        found, newest = [], episode.seen_comment
        for page in range(1, COMMENT_PAGES + 1):
            comments = self.api(f"/issues/{self.number}/comments?per_page=100&page={page}")
            if not isinstance(comments, list) or not all(isinstance(c, dict) for c in comments):
                raise StateUnavailable("unknown comment list")
            for comment in comments:
                cid = comment.get("id")
                if not isinstance(cid, int) or isinstance(cid, bool) or cid <= episode.seen_comment:
                    continue
                newest = max(newest, cid)
                user = comment.get("user") if isinstance(comment.get("user"), dict) else {}
                if comment.get("author_association") not in TRUSTED or user.get("type") == "Bot":
                    continue
                for code, kind, attempt, value, token in COMMAND.findall(str(comment.get("body") or "")):
                    if code.lower() == episode.code:
                        found.append((cid, kind.lower(), int(attempt), value.lower(), token.lower()))
            if len(comments) < 100:
                return found, newest
        raise StateUnavailable("comment lookup exceeded its page limit")

    def unchanged(self, episode: Episode, *, comments: bool = True) -> None:
        """Before any write or send: the body is still what this run last read
        or wrote, and no reconciliation command arrived since. Not atomic —
        GitHub has no conditional issue update — but nothing is ever sent or
        written on a snapshot older than these two reads."""
        if self.number is None:
            return
        current = self.api(f"/issues/{self.number}")
        if not isinstance(current, dict) or _normalise(current.get("body")) != self.body:
            raise StateUnavailable("episode record changed during this run; nothing was sent or written")
        if comments and self.commands(episode)[0]:
            raise CommandArrived("a reconciliation comment arrived during this run; the next run applies it")

    def save(self, episode: Episode, *, comments: bool = True) -> None:
        """``comments=False`` only for the record of an SMTP outcome this run
        just observed: that is the newest fact there is, a comment posted
        during the send is still applied by the next run (on top of it), and
        aborting would leave ``sending`` behind for a delivered email."""
        body = _issue_body(episode)
        if self.number is None:
            # A lost response is resolved by the next invocation's lookup.
            saved = self.api("/issues", method="POST", data={"title": ISSUE_TITLE, "body": body})
        else:
            self.unchanged(episode, comments=comments)
            saved = self.api(f"/issues/{self.number}", method="PATCH", data={"body": body})
        if not isinstance(saved, dict) or not self._is_record(saved) or _normalise(saved.get("body")) != body:
            raise StateUnavailable("episode save could not be confirmed")
        self.number, self.body, self.episode = saved["number"], body, episode


def _worker_status(api: Api) -> str:
    """Diagnostic only: never decides anything. Any failure, malformed or
    missing field reads as ``unknown`` and the run carries on."""
    try:
        return _worker_status_of(api(f"/actions/workflows/{WORKER_WORKFLOW}/runs?per_page=5"))
    except Exception as exc:  # noqa: BLE001 - optional diagnostics never stop the check
        return f"unknown ({type(exc).__name__})"


def _worker_status_of(data: Any) -> str:
    if not isinstance(data, dict) or not isinstance(data.get("workflow_runs"), list):
        return "unknown"
    runs = data["workflow_runs"]
    for run in runs:
        if (not isinstance(run, dict) or not isinstance(run.get("status"), str)
                or not isinstance(run.get("conclusion"), (str, type(None)))):
            return "unknown"
    for status in ("in_progress", "queued", "waiting", "pending", "requested"):
        if any(run.get("status") == status for run in runs):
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


def _uncertain(store: IssueStore, episode: Episode, kind: str) -> Episode:
    """``episode`` with its current ``kind`` attempt recorded uncertain, and
    the newest existing comment id as its mark: a comment posted before (or
    while) the attempt was being sent can never authorise its retry."""
    newest = store.commands(episode)[1] if store.number is not None else episode.seen_comment
    return replace(episode, **{kind: "uncertain", f"{kind}_mark": newest,
                               f"{kind}_token": secrets.token_hex(8)})


def _deliver(store: IssueStore, episode: Episode, kind: str, send: Callable[[str, str], None],
             text: str, say: Callable[[str], None]) -> bool:
    from notifications.email import DeliveryUncertain

    state = getattr(episode, kind)
    attempt = getattr(episode, f"{kind}_attempt")
    if state == "confirmed":
        return True
    if state in {"sending", "uncertain"}:
        if state == "sending":
            # A run stopped between this attempt's intent and its outcome.
            store.save(_uncertain(store, episode, kind))
        say(f"::error::[watchdog] {kind} email attempt {attempt} acceptance is uncertain; "
            "check the mailbox and reconcile by comment")
        return False

    intent = replace(episode, **{kind: "sending", f"{kind}_attempt": attempt + 1})
    store.save(intent)
    # Never send on a stale snapshot: re-read the body and the comments now
    # that the intent is written. An edit or a reconciliation since stops it.
    try:
        store.unchanged(intent)
    except CommandArrived:
        # Nothing was sent: put the record back as it was before the intent
        # (the body is still this run's own write), so the next run applies
        # the comment to the attempt it names.
        store.save(episode, comments=False)
        raise
    subject = ("TicketRadar monitoring is interrupted" if kind == "outage"
               else "TicketRadar monitoring is checking again")
    try:
        send(subject, text)
    except DeliveryUncertain:
        store.save(_uncertain(store, intent, kind), comments=False)
        say(f"::error::[watchdog] {kind} email acceptance is uncertain; check the state issue and mailbox")
        return False
    except Exception as exc:
        store.save(replace(intent, **{kind: "pending"}), comments=False)
        say(f"::error::[watchdog] {kind} email failed ({type(exc).__name__}); eligible to retry")
        return False
    phase = "recovered" if kind == "recovery" else episode.phase
    store.save(replace(intent, phase=phase, **{kind: "confirmed"}), comments=False)
    say(f"[watchdog] {kind} email accepted by SMTP")
    return True


def _evaluate(monitor, state, at: datetime) -> tuple[bool, bool, bool]:
    """``(running, stale, failed)`` for one monitor. Raises on a record whose
    values cannot be evaluated (a malformed expiry, interval or time)."""
    from monitor.state import waits_for_room

    if not monitor.is_running(at) or waits_for_room(state, at):
        return False, False, False                  # nobody checks it, on purpose
    limit = stale_after(monitor.interval_minutes)
    since = (state.last_check_at if state else None) or monitor.created_at
    if since is not None and not isinstance(since, datetime):
        raise TypeError("check time")
    if monitor.created_at is not None:
        at - monitor.created_at                     # comparable with an aware time
    stale = since is None or at - since > limit
    if state is not None and state.last_success_at is not None:
        at - state.last_success_at
    return True, stale, bool(not stale and state and state.consecutive_errors)


def _observe(monitors: list, states: dict, unknown: set[str], at: datetime) -> tuple[dict, set[str], int]:
    """Each monitor is evaluated inside its own error boundary: one that
    cannot be evaluated joins ``unknown`` (never stopped, stale or
    recovered) and the others are evaluated as usual."""
    running, stale, failed = {}, set(), 0
    for monitor in monitors:
        monitor_id = getattr(monitor, "id", None)
        if not isinstance(monitor_id, str) or monitor_id in unknown:
            continue
        try:
            is_running, is_stale, is_failed = _evaluate(monitor, states.get(monitor_id), at)
        except Exception:  # noqa: BLE001 - isolate the record, never the run
            unknown.add(monitor_id)
            continue
        if is_running:
            running[monitor_id] = monitor
            stale |= {monitor_id} if is_stale else set()
            failed += int(is_failed)
    return running, stale, failed


def _observe_episode(episode: Episode, running: dict, unknown: set[str], states: dict, stale: set[str],
                     at: datetime) -> tuple[Episode, str]:
    """``active``, ``recovered``, ``ended`` (nothing affected is still
    watched) or ``unknown`` (an affected monitor's record cannot be read:
    neither recovered nor ended)."""
    affected = dict(episode.affected)
    present = set(running) | set(unknown)
    fingerprints = {episode.fingerprint(monitor_id): monitor_id for monitor_id in present}
    if episode.reason != "stale" and not affected:
        # The store was unreadable when the episode began. A new monitor
        # cannot supply evidence for monitoring that existed at that time; an
        # unreadable one might have existed, so it counts as affected.
        started = _timestamp(episode.started)
        for fingerprint, monitor_id in fingerprints.items():
            created = running[monitor_id].created_at if monitor_id in running else None
            if monitor_id in unknown or created is None or created <= started:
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
    if any(monitor_id in unknown for monitor_id in eligible.values()):
        return episode, "unknown"
    for fingerprint, monitor_id in eligible.items():
        state = states.get(monitor_id)
        success = state.last_success_at if state else None
        if success is None or success <= _timestamp(affected[fingerprint]):
            return episode, "active"
    return episode, "recovered"


def _outage_text(episode: Episode, detail: str = "") -> str:
    if episode.reason == "store":
        return ("The TicketRadar watchdog could not read monitoring data from Firestore"
                f"{f' ({detail})' if detail else ''}. Monitor progress is unknown: this is not a "
                "'no tickets' result.")
    return (f"TicketRadar detected stale checks for {len(episode.affected)} monitor(s) in this episode. "
            "Ticket availability for them is unknown: this is not a 'no tickets' result.")


def _store_detail(exc: BaseException) -> str:
    status = getattr(exc, "status", 0)
    return "credentials refused" if status in (401, 403) else "service unavailable"


def _transient(exc: BaseException) -> bool:
    status = getattr(exc, "status", None)
    if status in (401, 403):
        return False
    transient = getattr(exc, "transient", None)
    if transient is not None:
        return bool(transient)
    return isinstance(exc, (OSError, TimeoutError, urllib.error.URLError)) or status in (429, 500, 502, 503, 504)


def _snapshot(read: Callable, sleep: Callable[[float], None], say: Callable) -> tuple[list, dict, set[str]]:
    """Read, retrying a transient failure after :data:`READ_RETRY_WAITS`."""
    waits = list(READ_RETRY_WAITS)
    while True:
        try:
            snapshot = read()
            break
        except StateUnavailable:
            raise
        except Exception as exc:
            if not waits or not _transient(exc):
                raise
            wait = waits.pop(0)
            say(f"[watchdog] Firestore read failed ({type(exc).__name__}); retrying in {wait}s")
            sleep(wait)
    monitors, states = snapshot[0], snapshot[1]
    unknown = set(snapshot[2]) if len(snapshot) > 2 else set()
    return monitors, states, unknown


def _start(at: datetime, reason: str, previous: Episode | None) -> Episode:
    # Comments already read stay read: a new episode never re-scans them.
    return replace(Episode.start(at, reason), seen_comment=previous.seen_comment if previous else 0)


def _apply_commands(store: IssueStore, episode: Episode | None, say: Callable) -> Episode | None:
    """Apply reconciliation comments posted since the last run, in order,
    each to the delivery attempt it names (any other attempt: ignored).
    ``confirmed``: that attempt's email arrived, never resend it.
    ``pending``: it did not; accepted only once the attempt is durably
    ``uncertain`` and only from a comment posted after that was recorded
    (``*_mark``), so a ``pending`` posted during a send, or replayed for an
    earlier attempt, can never authorise a resend."""
    if episode is None:
        return None
    commands, newest = store.commands(episode)
    if not commands and newest == episode.seen_comment:
        return episode
    updated = episode
    for comment_id, kind, attempt, value, token in commands:
        current = getattr(updated, kind)
        current_attempt = getattr(updated, f"{kind}_attempt")
        if attempt != current_attempt:
            say(f"::warning::[watchdog] reconciliation comment {comment_id} ignored: it names {kind} attempt "
                f"{attempt}, the current one is {current_attempt}")
            continue
        if value == "confirmed" and current != "confirmed":
            updated = replace(updated, **{kind: "confirmed"})
        elif (value == "pending" and current == "uncertain"
              and comment_id > getattr(updated, f"{kind}_mark")
              and getattr(updated, f"{kind}_token") and token == getattr(updated, f"{kind}_token")):
            updated = replace(updated, **{kind: "pending", f"{kind}_token": ""})
        else:
            say(f"::warning::[watchdog] reconciliation comment {comment_id} ignored: {kind} attempt "
                f"{attempt} is {current}" + (" (a retry needs a comment quoting the retry token published "
                                              "when it was recorded uncertain)" if value == "pending" else ""))
            continue
        say(f"[watchdog] reconciliation comment {comment_id}: {kind} attempt {attempt} {current} -> {value}")
    updated = replace(updated, seen_comment=newest)
    store.save(updated)
    return updated


def _account_for_missing(episode: Episode, monitors: list, unknown: set[str],
                         census: Callable[[], dict] | None, say: Callable) -> bool:
    """Affected monitors absent from the ACTIVE query: stopped, expired or
    deleted (the episode may end) — or a status the watchdog cannot accept,
    which must never read as any of those. Adds the latter to ``unknown``.
    Returns False when the census could not be read (nothing may end)."""
    known = {episode.fingerprint(monitor.id) for monitor in monitors} | {
        episode.fingerprint(monitor_id) for monitor_id in unknown}
    missing = set(episode.affected) - known
    if not missing or census is None:
        return True
    try:
        statuses = census()
        if not isinstance(statuses, dict):
            raise TypeError("census")
    except Exception as exc:  # noqa: BLE001 - absence cannot be explained: nothing ends
        say(f"::warning::[watchdog] could not read monitor statuses ({type(exc).__name__}); "
            "affected monitors missing from the ACTIVE list are not treated as ended")
        return False
    odd = 0
    for monitor_id, status in statuses.items():
        if isinstance(monitor_id, str) and episode.fingerprint(monitor_id) in missing \
                and status not in ("STOPPED", "EXPIRED"):
            unknown.add(monitor_id)
            odd += 1
    if odd:
        say(f"::warning::[watchdog] {odd} affected monitor record(s) have an unreadable status; "
            "they are not treated as stopped, expired, deleted or recovered")
    return True


def _paused_by_bookmyshow(stale: set[str], running: dict, states: dict, worker: str,
                          cooldown: Callable[[], Any] | None, at: datetime, say: Callable) -> set[str]:
    """Stale monitors whose missing checks a valid shared BookMyShow pause
    explains while a worker run is in progress (:func:`hold_explains`). The
    pause is read only when something is stale and a worker is running: a
    healthy run costs no extra read, and a pause never hides a dead worker."""
    if not stale or cooldown is None or worker != "in_progress":
        return set()
    hold = provider_hold(cooldown, at, say)
    if hold is None:
        return set()
    paused = set()
    for monitor_id in stale:
        monitor, state = running[monitor_id], states.get(monitor_id)
        since = (state.last_check_at if state else None) or monitor.created_at
        if hold_explains(hold, since, monitor.interval_minutes, at):
            paused.add(monitor_id)
    if paused:
        from platforms.request_gate import NO_END

        when = (f"refused, {NO_END}" if hold.refused_at is not None else "HTTP 429, "
                + ("until " if hold.until > at else "which ended at ") + hold.until.isoformat())
        say(f"::notice::[watchdog] {len(paused)} monitor(s) paused by BookMyShow ({when}) while a "
            "worker run is in progress; not an outage. Ticket availability is unknown meanwhile.")
    return paused


def _check(read: Callable, api: Api, send: Callable, at: datetime, say: Callable,
           sleep: Callable[[float], None] = time.sleep, census: Callable[[], dict] | None = None,
           cooldown: Callable[[], Any] | None = None) -> bool:
    store = IssueStore(api)
    episode = _apply_commands(store, store.load(), say)
    worker = _worker_status(api)
    if episode is not None and episode.phase == "active" and episode.recovery == "confirmed":
        # Mailbox reconciliation can confirm a send interrupted before closure.
        episode = replace(episode, phase="recovered")
        store.save(episode)
    try:
        monitors, states, unknown = _snapshot(read, sleep, say)
    except StateUnavailable:
        raise
    except Exception as exc:
        say(f"[watchdog] Firestore read failed ({type(exc).__name__}) after retries")
        if episode is not None and episode.phase == "active" and episode.recovery in {"sending", "uncertain"}:
            # A recovery email may have reached the operator: this failure is
            # a new outage to announce (once), not part of the old one.
            store.save(replace(episode, phase="ended"))
            say("[watchdog] previous episode closed: its recovery email may have been delivered")
            episode = replace(episode, phase="ended")
        if episode is None or episode.phase != "active":
            episode = _start(at, "store", episode)
            store.save(episode)
        if episode.recovery != "pending":
            return False
        return _deliver(store, episode, "outage", send, _outage_text(episode, _store_detail(exc)), say)

    running, stale, provider_failures = _observe(monitors, states, unknown, at)
    paused = _paused_by_bookmyshow(stale, running, states, worker, cooldown, at, say)
    stale -= paused
    say(f"[watchdog] running={len(running)} stale={len(stale)} failed_checks={provider_failures} "
        f"unreadable={len(unknown)} worker={worker}" + (f" paused_by_bookmyshow={len(paused)}" if paused else ""))
    if unknown:
        # Counted, never named: the IDs stay out of this public log.
        say(f"::warning::[watchdog] {len(unknown)} ACTIVE monitor record(s) could not be read; "
            "they are not counted as checked, stopped or recovered")
    if episode is not None and episode.phase == "active":
        explained = _account_for_missing(episode, monitors, unknown, census, say)
        updated, progress = _observe_episode(episode, running, unknown, states, stale, at)
        if not explained and progress in ("ended", "recovered"):
            progress = "unknown"
        if progress == "ended":
            store.save(replace(updated, phase="ended"))
            say("[watchdog] outage episode closed: affected monitoring ended")
        elif progress == "active" and stale and updated.recovery in {"sending", "uncertain"}:
            # A recovery email may have reached the operator: a new stop is
            # a new outage to announce, not a continuation to keep quiet about.
            store.save(replace(updated, phase="ended"))
            say("[watchdog] previous episode closed: its recovery email may have been delivered")
        else:
            return _handle_active(store, episode, updated, progress, send, say)
    if not stale:
        return True
    episode = _start(at, "stale", episode)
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
    if progress == "unknown":
        if updated.outage != "confirmed":
            return _deliver(store, updated, "outage", send, _outage_text(updated), say)
        say("::warning::[watchdog] recovery cannot be confirmed: an affected monitor's record is unreadable")
        return False
    if updated.outage == "pending":
        # The outage ended before a definite successful outage send.
        store.save(replace(updated, phase="recovered"))
        return True
    if updated.outage != "confirmed":
        return _deliver(store, updated, "outage", send, _outage_text(updated), say)

    return _deliver(store, updated, "recovery", send,
                    "Affected TicketRadar monitors have recorded newer successful checks.", say)


def run(*, read: Callable, api: Api, send: Callable | None = None,
        at: datetime | None = None, say: Callable[[str], None] = print,
        sleep: Callable[[float], None] = time.sleep, census: Callable[[], dict] | None = None,
        cooldown: Callable[[], Any] | None = None) -> bool:
    """Return whether this invocation completed without a notification or state fault.
    ``cooldown`` reads the shared BookMyShow pause (see :func:`_paused_by_bookmyshow`)."""
    try:
        return _check(read, api, send or _send, at or now_ist(), say, sleep, census, cooldown)
    except Exception as exc:
        status = exc.code if isinstance(exc, urllib.error.HTTPError) else ""
        detail = f": {exc}" if isinstance(exc, StateUnavailable) else ""
        say(f"::error::[watchdog] could not verify monitor or notification state "
            f"({type(exc).__name__} {status}){detail}")
        return False


#: Times the deserialisers read leniently (a malformed value becomes None,
#: or "now" for created_at). The watchdog must not: a monitor whose expiry or
#: creation time is garbage, or a state whose check times are garbage, would
#: otherwise look never-checked (a false outage) or freshly created (a
#: silent one). Present-but-unreadable makes the record unreadable.
MONITOR_TIMES = ("monitor_until", "created_at", "stopped_at", "first_check_requested_at")
STATE_TIMES = ("last_check_at", "last_success_at")


def _times_readable(raw: dict, keys: tuple[str, ...]) -> bool:
    from config.timezone import parse_iso

    for key in keys:
        value = raw.get(key)
        if value is None or value == "":
            continue
        if not isinstance(value, str):
            return False
        try:
            if parse_iso(value) is None:
                return False
        except (TypeError, ValueError, OverflowError):
            return False
    return True


def _read_store(at: datetime | None = None) -> tuple[list, dict, set[str]]:
    """ACTIVE monitors, the check state of each running one, and the IDs of
    records that could not be interpreted (skipped, as the worker skips them,
    but kept apart so they are never taken for stopped or recovered)."""
    from monitor import policy, state
    from monitor.models import Monitor, MonitorStatus
    from monitor.worker import require_worker_backend

    require_worker_backend(in_actions=True)
    store = state._backend()
    docs = store.client.query(state.MONITORS, equals={"status": MonitorStatus.ACTIVE.value})
    at = at or now_ist()
    monitors = []
    states = {}
    unknown: set[str] = set()
    for monitor_id, doc in docs.items():
        # Everything about one record — decoding, expiry, interval — is
        # judged inside its own boundary: a malformed record is set apart and
        # the others are read as usual. Only a failure of the store itself
        # (the query, a state read) leaves this function.
        try:
            if not isinstance(doc, dict) or policy.unknown_fields(doc) or not _times_readable(doc, MONITOR_TIMES):
                raise ValueError
            monitor = Monitor.from_dict({**doc, "id": monitor_id})
            running = monitor.is_running(at)
            stale_after(monitor.interval_minutes)
        except Exception:  # noqa: BLE001 - any malformed value isolates the record
            unknown.add(monitor_id)
            continue
        monitors.append(monitor)
        if running:
            raw = store.client.get(state.STATES, monitor.id)
            if raw is not None:
                try:
                    if not isinstance(raw, dict) or not _times_readable(raw, STATE_TIMES):
                        raise ValueError
                    states[monitor.id] = state.MonitorState.from_dict(raw)
                except Exception:  # noqa: BLE001
                    unknown.add(monitor.id)
    return monitors, states, unknown


def _census() -> dict:
    """Every stored monitor's status (one unfiltered read of the collection,
    made only when an affected monitor is missing from the ACTIVE query)."""
    from monitor import state
    from monitor.worker import require_worker_backend

    require_worker_backend(in_actions=True)
    docs = state._backend().client.query(state.MONITORS)
    return {monitor_id: (doc.get("status") if isinstance(doc, dict) else None)
            for monitor_id, doc in docs.items()}


def main() -> int:
    from platforms import access

    publiclog.protect()

    if access.nothing_to_ask():
        print(f"::notice::[watchdog] {access.PAUSED}; there are no checks to watch over")
        return 0
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        print("::error::[watchdog] GitHub credentials or repository not configured")
        return 1
    at = now_ist()
    return 0 if run(read=lambda: _read_store(at), api=github(token, repo), at=at, census=_census,
                    cooldown=_read_cooldown) else 1


if __name__ == "__main__":
    sys.exit(main())
