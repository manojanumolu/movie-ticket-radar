"""The outside eye on the Apps Script engine (engine/, docs/v3).

The engine writes how it is to one Firestore document, ``engine_status/main``,
every two minutes. Nothing inside Google can report that the engine itself is
gone, so this runs on GitHub (``.github/workflows/engine-watchdog.yml``), reads
that one document, and sends the operator one email when something is wrong and
one when it is right again.

GitHub starts a scheduled run of this repository every six hours or so,
whatever the schedule says (60 runs of December 2026: 5.9 hours in the middle,
12.3 at worst). So a run that finds something being watched stays, looks every
15 minutes and hands over to a run of its own before GitHub's time limit ends
it. With nothing to watch it ends at once: an idle engine needs no eye on it
all day, and the next run looks again.

It looks and tells, no more. It never asks BookMyShow anything, never checks a
ticket, never starts or repairs the engine, and never writes Firestore: what it
must remember between runs, whether an outage was already told, is in one
GitHub issue of its own. That way it also remembers while Firestore is away.
The repository is public, and so is the issue: it holds a kind, times and
delivery states, never a film, a theatre, an account or a monitor.

One outage, one warning, one recovery, whatever else goes wrong meanwhile. A
run that dies between writing down that it sends and sending leaves it open
whether the mail went out; it is then not sent again.
"""

from __future__ import annotations

import json
import os
import sys
import time
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from functools import partial
from typing import Any, Callable

from config.timezone import fmt_datetime, now_ist, parse_iso
from monitor import watchdog
from monitor.watchdog import StateUnavailable

ISSUE_TITLE = "TicketRadar engine watchdog state (managed)"
MARKER, END = "<!-- ticketradar-engine-watchdog:v1", "-->"
INTRO = ("Machine-managed memory of the TicketRadar engine watchdog (monitor/engine_watch.py). Please do not edit, "
         "rename or close-and-recreate it. It says only whether an outage was already reported.\n\n")

#: The engine reports every 2 minutes, every 10 while its quota is used up.
HEARTBEAT_STALE = timedelta(minutes=20)
#: A single failed run is no outage.
FAILING_FOR = timedelta(minutes=10)
#: No valid answer for this long, or for three turns of a slower watch.
CHECKS_LATE = timedelta(minutes=45)
CLOCK_SKEW = timedelta(minutes=10)

#: What a problem is called, what it means and what to do about it.
PROBLEMS = {
    "stale": ("The engine has stopped reporting", "No ticket is being checked.",
              "Apps Script, Executions: read the last error. Then run startEngine."),
    "failing": ("The engine's runs fail", "Tickets may not be checked.",
                "Apps Script, Executions: read the last error."),
    "quota": ("A daily quota of the Google account is used up", "Checks or emails wait until it frees up.",
              "It goes on by itself. Stop other scripts of the account, or watch fewer dates."),
    "checks": ("The engine runs, but valid answers are missing", "New tickets may not be seen.",
               "Look at the website, Settings, Monitoring engine. It is tried again by itself."),
    "refused": ("BookMyShow refused the engine", "Every check has stopped until you decide.",
                "See docs/v3/OPERATIONS.md, \"After a refusal\"."),
    "unreadable": ("The engine's record cannot be understood", "Whether tickets are checked is unknown.",
                   "Apps Script, Executions: read the last error."),
    "store": ("Firestore cannot be read", "Whether tickets are checked is unknown.",
              "Look at status.firebase.google.com. If it is fine there, look at the FIREBASE_SERVICE_ACCOUNT secret."),
}


@dataclass(frozen=True)
class Verdict:
    """``state``: ``problem``, ``ok``, ``idle`` (nothing is meant to be
    checked) or ``unsettled`` (too early to say either)."""
    state: str
    kind: str = ""
    detail: str = ""
    #: The newest valid answer, where something is being checked.
    checked: datetime | None = None
    watching: bool = False


def _when(value: Any) -> datetime | None:
    return parse_iso(value) if isinstance(value, str) and value else None


def _minutes(value: Any) -> int:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value <= 1440 else 60


def judge(raw: Any, at: datetime) -> Verdict:
    """What the engine's own record says at ``at``. Pure."""
    if raw is None:
        return Verdict("idle", detail="the engine has never been started")
    if not isinstance(raw, dict):
        return Verdict("problem", "unreadable")
    if raw.get("mode") == "stopped":
        return Verdict("idle", detail="the engine was stopped on purpose")
    beat = _when(raw.get("heartbeat_at"))
    if beat is None or beat - at > CLOCK_SKEW:
        return Verdict("problem", "unreadable", "its last report has no usable time")
    if at - beat > HEARTBEAT_STALE:
        return Verdict("problem", "stale", f"Last report: {fmt_datetime(beat)}.")

    def part(name: str) -> dict:
        value = raw.get(name)
        return value if isinstance(value, dict) else {}

    source, quota, groups = part("source"), part("quota"), [g for g in part("groups").values() if isinstance(g, dict)]
    active = raw.get("active_monitors")
    if raw.get("mode") == "quota":
        return Verdict("problem", "quota", f"{str(raw.get('error') or '')[:200]}.")
    if raw.get("mode") == "error" or raw.get("failing"):
        since = _when(raw.get("unhealthy_since"))
        if since is not None and at - since < FAILING_FOR:
            return Verdict("unsettled", detail="a run failed a moment ago")
        return Verdict("problem", "failing", f"The last error: {str(raw.get('failing') or raw.get('error') or 'unknown')[:200]}.")
    state = source.get("state")
    if state == "refused":
        if source.get("told") is False:                  # the engine's own email about it did not go out
            return Verdict("problem", "refused")
        return Verdict("idle", detail="BookMyShow refused; the owner knows and decides")
    if state in ("not_authorised", "unverified"):
        return Verdict("idle", detail="waiting for the owner's permission")
    if not active:
        return Verdict("ok", detail="nothing to watch")
    left, reserve = quota.get("mail_left"), quota.get("mail_reserve")
    if isinstance(left, int) and isinstance(reserve, int) and left <= reserve:
        return Verdict("problem", "quota", "Today's emails are used up, so a ticket alert would wait.")
    begun = _when(raw.get("watching_since"))
    late, answers = 0, [_when(g.get("last_ok")) for g in groups]
    for group, answer in zip(groups, answers):
        known = [t for t in (answer, _when(group.get("watched_since")), begun) if t is not None]
        if not known or at - max(known) > max(CHECKS_LATE, 3 * timedelta(minutes=_minutes(group.get("effective_minutes")))):
            late += 1
    newest = max((t for t in answers if t is not None), default=_when(raw.get("last_ok_check_at")))
    if late:
        why = {"rate_limited": " BookMyShow asked the engine to wait.", "unavailable": " BookMyShow is not answering."}.get(str(state), "")
        return Verdict("problem", "checks", f"{late} of {len(groups)} theatre-dates have had no valid answer for too long.{why}"
                       + (f" Last valid answer: {fmt_datetime(newest)}." if newest else " There has been none yet."), newest, True)
    return Verdict("ok", detail="checking" if groups else "nothing due", checked=newest, watching=bool(groups))


# ── What is remembered ────────────────────────────────────────────────────
@dataclass(frozen=True)
class Record:
    """``quiet``; ``suspect`` (seen once, not told); ``open`` (an outage);
    ``recovering`` (right again, seen once)."""
    phase: str = "quiet"
    kind: str = ""
    since: str = ""
    #: "", pending, sending, sent or uncertain.
    warning: str = ""
    recovery: str = ""
    #: The last email could not be handed over, and the run said so.
    mail_trouble: bool = False


PHASES, DELIVERY = {"quiet", "suspect", "open", "recovering"}, {"", "pending", "sending", "sent", "uncertain"}


class Memory(watchdog.IssueStore):
    """The managed issue, found and confirmed as the older watchdog's is."""

    @staticmethod
    def _is_record(issue: dict) -> bool:
        user = issue.get("user") or {}
        return (issue.get("title") == ISSUE_TITLE and user.get("login") == watchdog.ISSUE_BOT
                and "pull_request" not in issue)

    def load(self) -> Record:
        found = self._records()
        if not found:
            return Record()
        if len(found) > 1:
            raise StateUnavailable("more than one managed issue; retitle all but the oldest")
        self.number = found[0]["number"]
        body = watchdog._normalise(found[0].get("body"))
        try:
            start = body.index(MARKER) + len(MARKER)
            record = Record(**json.loads(body[start:body.index(END, start)]))
            if (record.phase not in PHASES or record.warning not in DELIVERY or record.recovery not in DELIVERY
                    or (record.kind and record.kind not in PROBLEMS) or not isinstance(record.mail_trouble, bool)
                    or (record.phase != "quiet" and _when(record.since) is None)):
                raise ValueError
        except (TypeError, ValueError) as exc:
            raise StateUnavailable("the managed issue cannot be read; delete it to begin anew") from exc
        return record

    def save(self, record: Record) -> Record:  # type: ignore[override]
        body = f"{INTRO}{MARKER}\n{json.dumps(asdict(record), sort_keys=True, indent=1)}\n{END}\n"
        if self.number is None:
            saved = self.api("/issues", method="POST", data={"title": ISSUE_TITLE, "body": body})
        else:
            saved = self.api(f"/issues/{self.number}", method="PATCH", data={"body": body})
        if not isinstance(saved, dict) or not self._is_record(saved) or watchdog._normalise(saved.get("body")) != body:
            raise StateUnavailable("the managed issue could not be saved")
        self.number = saved["number"]
        return record


# ── What is done about it ─────────────────────────────────────────────────
def _warning(verdict: Verdict, since: datetime) -> tuple[str, str]:
    title, means, do = PROBLEMS[verdict.kind]
    lines = [f"{title}. {means}", verdict.detail, f"Noticed: {fmt_datetime(since)} IST.", f"What to do: {do}",
             "This is not a \"no tickets\" answer. You get one more email when it works again, and none in between."]
    return f"TicketRadar engine: {title[0].lower() + title[1:]}", "\n".join(line for line in lines if line)


def _recovery(record: Record, verdict: Verdict, at: datetime) -> tuple[str, str]:
    title = PROBLEMS[record.kind][0]
    lines = [f"The TicketRadar engine is working again. Before: {title[0].lower() + title[1:]}, "
             f"from {fmt_datetime(_when(record.since))} IST.",
             f"Last valid answer: {fmt_datetime(verdict.checked)} IST." if verdict.checked else "There is nothing to check at the moment."]
    return "TicketRadar engine is working again", "\n".join(lines)


def _deliver(memory: Memory, record: Record, which: str, mail: tuple[str, str], send: Callable[[str, str], None],
             say: Callable[[str], None]) -> tuple[Record, bool]:
    """Write down, send, write down. ``(record, all well)``"""
    from notifications.email import DeliveryUncertain

    record = memory.save(replace(record, **{which: "sending"}))
    try:
        send(*mail)
    except DeliveryUncertain:
        say(f"::warning::[engine-watchdog] the {which} email may or may not have gone out; it is not sent again")
        return memory.save(replace(record, **{which: "uncertain"}, mail_trouble=False)), True
    except Exception as exc:  # noqa: BLE001 - not sent, for sure: the next run tries again
        # Red once, so that GitHub tells; not red again every 15 minutes.
        first = not record.mail_trouble
        say(f"::{'error' if first else 'warning'}::[engine-watchdog] the {which} email could not be sent "
            f"({type(exc).__name__}); the next run tries again")
        return memory.save(replace(record, **{which: "pending"}, mail_trouble=True)), not first
    say(f"[engine-watchdog] {which} email accepted by Gmail")
    return memory.save(replace(record, **{which: "sent"}, mail_trouble=False)), True


def step(memory: Memory, record: Record, verdict: Verdict, at: datetime, send: Callable[[str, str], None],
         say: Callable[[str], None]) -> bool:
    """One look. Whether it ended without a fault worth a red run."""
    if verdict.state == "unsettled":
        return True
    if verdict.state == "idle":
        if record.phase != "quiet":
            memory.save(Record())                        # nobody expects it to work: nothing has recovered
        return True
    if verdict.state == "problem":
        if record.phase == "quiet" and verdict.kind == "store":
            # It may be this runner's network: told if it is still so next time.
            memory.save(Record("suspect", verdict.kind, at.isoformat()))
            return True
        if record.phase in ("quiet", "suspect"):
            record = Record("open", verdict.kind, record.since or at.isoformat(), warning="pending")
        elif record.phase == "recovering":
            record = memory.save(replace(record, phase="open", recovery=""))
        if record.warning == "sending":
            memory.save(replace(record, warning="uncertain"))
            say("::warning::[engine-watchdog] an earlier run ended while sending the warning; it is not sent again")
            return True
        if record.warning != "pending":
            return True                                  # told already, whatever the trouble is called by now
        return _deliver(memory, record, "warning", _warning(verdict, _when(record.since) or at), send, say)[1]
    # Right again.
    if record.phase == "quiet":
        return True
    if record.phase == "suspect" or record.warning in ("", "pending"):
        memory.save(Record())                            # never told, so there is nothing to take back
        return True
    began = _when(record.since)
    if verdict.watching and (verdict.checked is None or (began is not None and verdict.checked <= began)):
        say("[engine-watchdog] it reports again; waiting for its first valid answer")
        return True
    if record.phase == "open":
        memory.save(replace(record, phase="recovering", recovery="pending",
                            warning="uncertain" if record.warning == "sending" else record.warning))
        return True                                      # told if it is still so next time
    if record.recovery == "pending":
        record, well = _deliver(memory, record, "recovery", _recovery(record, verdict, at), send, say)
        if record.recovery == "pending":
            return well
    memory.save(Record())
    return True


def look(*, read: Callable[[], Any], api: Callable[..., Any], send: Callable[[str, str], None], at: datetime,
         say: Callable[[str], None] = partial(print, flush=True), dry_run: bool = False) -> tuple[bool, bool]:
    """One look. ``(no fault, worth staying for)``: something is being watched,
    or an outage is open."""
    try:
        verdict = judge(read(), at)
    except Exception as exc:  # noqa: BLE001 - whatever it was, the record was not read
        verdict = Verdict("problem", "store", f"The error: {type(exc).__name__} {getattr(exc, 'status', '') or ''}".rstrip() + ".")
    # The log is public: kinds and general words only.
    say(f"[engine-watchdog] {verdict.state}" + (f": {verdict.kind}" if verdict.kind else f": {verdict.detail}"))
    if dry_run:
        return True, False
    stay = verdict.watching or verdict.state in ("problem", "unsettled")
    try:
        memory = Memory(api)
        record = memory.load()
        return step(memory, record, verdict, at, send, say), stay or (verdict.state == "ok" and record.phase != "quiet")
    except Exception as exc:  # noqa: BLE001 - without its memory it sends nothing: it might repeat itself
        say("::error::[engine-watchdog] could not read or save its memory on GitHub, so nothing was sent "
            f"({exc if isinstance(exc, StateUnavailable) else type(exc).__name__})")
        return False, stay


def run(**options: Any) -> bool:
    return look(**options)[0]


#: Between two looks, and how long a run stays at most: GitHub ends a job
#: after six hours.
EVERY = timedelta(minutes=15)
STAY = timedelta(hours=5, minutes=30)
#: A run hands over only after it has really stayed: two that ended at once
#: could otherwise start each other for ever.
HAND_OVER_AFTER = timedelta(minutes=30)
#: A run that was asked for because a monitor begins may be quicker than the
#: engine, which finds a monitor within three minutes even if its call was
#: lost: seeing nothing to watch, it looks again until this long after it began.
SETTLE, AGAIN = timedelta(minutes=6), timedelta(minutes=2)


def watch(one: Callable[[datetime], tuple[bool, bool]], *, now: Callable[[], datetime], sleep: Callable[[float], None],
          stay: timedelta = STAY, settle: timedelta = timedelta(0)) -> tuple[bool, bool]:
    """Look, and again every 15 minutes while it is worth it. ``(no fault,
    hand over)``."""
    began, well = now(), True
    while True:
        at = now()
        fine, worth = one(at)
        well = well and fine
        if not worth:
            if now() - began >= settle:
                return well, False
            sleep(AGAIN.total_seconds())
            continue
        if now() - began + EVERY > stay:
            return well, now() - began >= HAND_OVER_AFTER
        sleep(max(0.0, (at + EVERY - now()).total_seconds()))


def _read() -> Any:
    """One document, with the worker's existing credential. Not through
    ``monitor.state``: this process loads nothing that can ask BookMyShow."""
    from config import firestore as fs

    info, problem = fs.service_account_status()
    project = fs.project_from_env()
    if info is None or not project:
        raise StateUnavailable(problem or "FIREBASE_PROJECT_ID is not set")
    return fs.FirestoreClient(project, fs.service_account_token_getter(info)).get("engine_status", "main")


def _send(subject: str, text: str) -> None:
    """To the operator: the address the alerts of the older worker come from."""
    from html import escape

    from notifications.email import credentials, send_email

    send_email(credentials()[0], subject, "".join(f"<p>{escape(line)}</p>" for line in text.splitlines()), text)


def main() -> int:
    from config import publiclog

    publiclog.protect()
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        print("::error::[engine-watchdog] GitHub credentials or repository not configured")
        return 1
    dry, api = os.environ.get("DRY_RUN", "").strip().lower() == "true", watchdog.github(token, repo)
    light = os.environ.get("ENGINE_WATCHDOG", "").strip().lower() != "on"
    well, again = watch(lambda at: look(read=_read, api=api, send=_send, at=at, dry_run=dry), now=now_ist, sleep=time.sleep,
                        stay=timedelta(0) if light else STAY,
                        settle=SETTLE if os.environ.get("STARTED_BY") == "website" and not dry and not light else timedelta(0))
    if again and (out := os.environ.get("GITHUB_OUTPUT")):
        with open(out, "a", encoding="utf-8") as f:
            f.write("again=true\n")
    return 0 if well else 1


if __name__ == "__main__":
    sys.exit(main())
