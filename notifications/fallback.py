"""A second alert channel that does not depend on Gmail.

When a ticket email cannot be confirmed — Gmail refused it, the credential
is wrong, or the connection dropped after the message body was sent — the
worker opens a GitHub issue in this repository. GitHub notifies the
repository owner about issues opened by ``github-actions[bot]`` through its
own email and mobile app, so the alert still reaches a person even while the
Gmail sender is broken. The same channel reports a worker whose Gmail login
check fails, before any ticket alert depends on it.

The repository is public, so an issue carries only what is public anyway:
the film, theatre, format, show dates and BookMyShow links. Never a monitor
ID, an owner, a recipient address or anything from the credential.

Only the production worker uses it: the BookMyShow monitor workflow, which
grants ``issues: write`` (``TICKETRADAR_EMAIL_SAFEGUARDS=1`` turns it on
anywhere else, for a manual check). Nothing here ever raises.
"""

from __future__ import annotations

import os
import re
from typing import Any, Callable

ENABLE = "TICKETRADAR_EMAIL_SAFEGUARDS"
TITLE_PREFIX = "TicketRadar alert:"
#: Titles already opened or found open by this process — one issue per alert.
_announced: set[str] = set()

Api = Callable[..., Any]
#: The issue is public. Whatever an error says, no address leaves in it.
_ADDRESS = re.compile(r"[^\s@<>()`'\"]+@[^\s@<>()`'\"]+")


def _public(reason: str) -> str:
    return _ADDRESS.sub("<address>", " ".join(str(reason).split()))[:300]


#: Actions sets GITHUB_WORKFLOW_REF to "<owner>/<repo>/<path>@<ref>": the
#: production worker is that workflow on main, never a run of another branch.
WORKER_WORKFLOW = "/.github/workflows/bookmyshow-monitor.yml@refs/heads/main"
#: Only issues this token opened count (see :func:`open_issue`).
ISSUE_BOT = "github-actions[bot]"


def enabled() -> bool:
    if os.environ.get(ENABLE, "") == "1":
        return True
    return (os.environ.get("GITHUB_ACTIONS", "").lower() == "true"
            and os.environ.get("GITHUB_WORKFLOW_REF", "").endswith(WORKER_WORKFLOW))


def _default_api() -> Api | None:
    token, repo = os.environ.get("GITHUB_TOKEN", ""), os.environ.get("GITHUB_REPOSITORY", "")
    if not (enabled() and token and repo):
        return None
    from monitor.watchdog import github

    return github(token, repo)


def open_issue(title: str, body: str, *, api: Api | None = None) -> str:
    """Open ``title`` unless an open issue already has exactly that title.

    Returns ``opened``, ``exists``, ``unavailable`` (not the production
    worker) or ``failed``. Never raises: this is the fallback, and a fallback
    that can break the check it serves is worse than none."""
    if title in _announced:
        return "exists"
    api = api or _default_api()
    if api is None:
        return "unavailable"
    try:
        for page in range(1, 6):
            issues = api(f"/issues?state=open&per_page=100&page={page}")
            if not isinstance(issues, list):
                break
            # Only the bot's own issue: the repository is public, and an issue
            # anyone opened under the same title must not suppress the alert.
            if any(isinstance(i, dict) and i.get("title") == title and "pull_request" not in i
                   and (i.get("user") or {}).get("login") == ISSUE_BOT for i in issues):
                _announced.add(title)
                return "exists"
            if len(issues) < 100:
                break
        api("/issues", method="POST", data={"title": title, "body": body})
    except Exception as exc:  # noqa: BLE001 - never let the fallback break a check
        print(f"::warning::could not open the GitHub fallback issue ({type(exc).__name__})", flush=True)
        return "failed"
    _announced.add(title)
    print(f"[fallback] opened GitHub issue: {title}", flush=True)
    return "opened"


#: Per process: a log of the body last confirmed for each alert issue. It is
#: never evidence that an issue still exists — GitHub is asked every time.
_published: dict[str, str] = {}

STATUS_TEXT = {
    "failed": ("The alert email could not be sent. The worker retries it at every check while "
               "the seats stay available, and sends a dated record of what was seen if they go."),
    "uncertain": ("The alert email may or may not have reached you: the connection to Gmail dropped "
                  "after the message was handed over (or the worker stopped then), so it is not sent "
                  "again — that could duplicate it. Check your inbox (and spam)."),
}


def _public_links(snapshot: dict, platform: str) -> list[str]:
    from notifications.email import _safe_url

    links = [url for _, url in snapshot.get("time_links", []) or [] if _safe_url(url, platform)]
    booking = snapshot.get("booking_url", "")
    if _safe_url(booking, platform):
        links.insert(0, booking)
    return list(dict.fromkeys(links))[:8]


def _alert_issue(monitor, target_key: str, snapshot: dict, status: str, reason: str) -> tuple[str, str]:
    """(title, body) of the one issue for this alert. Public: the film,
    theatre, format, show dates, times and BookMyShow links only — never a
    recipient, a monitor ID or anything from the credential."""
    from config.timezone import fmt_date_code, fmt_datetime, parse_iso
    from monitor.changes import Change

    change = Change.from_dict(snapshot) if snapshot else None
    target = monitor.target(target_key)
    venue = (change.venue_name if change else "") or (target.venue_name if target else "a watched theatre")
    fmt = (change.fmt if change else "") or (target.fmt if target else "")
    headline = change.headline if change and change.movie_title else f"TICKETS ARE LIVE — {monitor.movie.title}"
    seen = parse_iso(snapshot.get("detected_at")) if snapshot else None
    # One issue per observation: the time it was seen keeps two observations
    # of one target apart, while a status change of the same one updates it.
    when = f" — seen {fmt_datetime(seen)} IST" if seen else ""
    title = f"{TITLE_PREFIX} {headline} at {venue} ({fmt}){when}"
    lines = [f"**{headline}**", "", f"- Theatre: {venue}", f"- Format: {fmt}"]
    if seen:
        lines.append(f"- Tickets seen: {fmt_datetime(seen)} IST")
    also = [t for t in (parse_iso(x) for x in (snapshot or {}).get("earlier", []) or []) if t]
    if also:
        lines.append(f"- Also seen: {', '.join(f'{fmt_datetime(t)} IST' for t in also)}")
    dates = list(change.date_codes) or ([change.date_code] if change and change.date_code else []) if change else []
    if dates:
        lines.append(f"- Date: {', '.join(fmt_date_code(d) for d in dates)}")
    if change and change.time_labels:
        lines.append(f"- Showtimes: {', '.join(change.time_labels[:12])}")
    links = _public_links(snapshot or {}, monitor.movie.platform or "bookmyshow")
    if links:
        lines += ["", "Book:"] + [f"- {url}" for url in links]
    lines += ["", "---", f"**Email status: {status}.** {STATUS_TEXT.get(status, '')}"]
    if reason:
        lines += ["", f"Email error: `{_public(reason)}`"]
    return title, "\n".join(lines)


def _confirmed(issue, body: str, title: str) -> bool:
    """GitHub's own answer *explicitly* shows an open issue, by the bot, with
    this title and exactly this body. A missing field is not proof."""
    return (isinstance(issue, dict) and isinstance(issue.get("number"), int)
            and "pull_request" not in issue
            and issue.get("state") == "open"
            and isinstance(issue.get("user"), dict) and issue["user"].get("login") == ISSUE_BOT
            and issue.get("title") == title
            and issue.get("body") == body)


def _verified(api: Api, answer, body: str, title: str) -> bool:
    """The write's own answer proves it, and a fresh read of that issue
    from GitHub proves it again (an answer can be partial or stale)."""
    if not _confirmed(answer, body, title):
        return False
    return _confirmed(api(f"/issues/{answer['number']}"), body, title)


def publish_alert_status(monitor, target_key: str, snapshot: dict, status: str, reason: str = "", *,
                         api: Api | None = None) -> bool:
    """Create — or update with the latest status — the one GitHub issue for
    this alert observation. True only when GitHub itself, in this call,
    showed an OPEN bot-authored issue holding this status: the caller keeps
    its durable fallback obligation until then.

    Nothing remembered in this process counts as proof — an issue published
    earlier may have been closed since, so GitHub is asked every time. A
    closed issue, or an open one by another author with the same title
    (public repository), never stands for this warning: a new bot issue is
    opened. A bot issue showing an older status (an earlier failure) is
    updated. An unreadable or ambiguous listing, a timeout or any error
    answers False — never a blind second issue, never a cleared obligation.
    Never raises."""
    try:
        title, body = _alert_issue(monitor, target_key, snapshot, status, reason)
    except Exception as exc:  # noqa: BLE001 - never stops a check
        print(f"::warning::could not prepare the GitHub fallback issue ({type(exc).__name__})", flush=True)
        return False
    api = api or _default_api()
    if api is None:
        return False
    try:
        mine = None
        complete = False
        for page in range(1, 6):
            issues = api(f"/issues?state=open&per_page=100&page={page}")
            if not isinstance(issues, list):
                raise ValueError("GitHub's issue list was not a list")
            mine = next((i for i in issues if isinstance(i, dict) and i.get("title") == title
                         and "pull_request" not in i and i.get("state", "open") == "open"
                         and (i.get("user") or {}).get("login") == ISSUE_BOT), None)
            if mine is not None or len(issues) < 100:
                complete = True
                break
        if not complete:
            raise ValueError("too many open issues to be sure this one is not among them")
        if mine is None:
            answer = api("/issues", method="POST", data={"title": title, "body": body})
            if not _verified(api, answer, body, title):
                raise ValueError("GitHub did not confirm the new issue")
            print(f"[fallback] opened GitHub issue: {title}", flush=True)
        elif (mine.get("body") or "") != body:
            answer = api(f"/issues/{mine['number']}", method="PATCH", data={"body": body})
            if not _verified(api, answer, body, title):
                raise ValueError("GitHub did not confirm the issue update")
            print(f"[fallback] updated GitHub issue #{mine['number']}: email status {status}", flush=True)
    except Exception as exc:  # noqa: BLE001 - the obligation stays with the caller
        print(f"::warning::the GitHub fallback issue could not be confirmed ({type(exc).__name__}); "
              "it stays owed and is retried on the next check", flush=True)
        return False
    _published[title] = body                               # a log of what was sent, never proof
    return True


LOGIN_TITLE = f"{TITLE_PREFIX} the monitor cannot log in to Gmail — ticket emails will fail"


def login_failed(reason: str, *, api: Api | None = None) -> str:
    body = "\n".join([
        "The production worker's Gmail login check failed, so a ticket alert email would fail too.",
        "No message was sent by the check.",
        "",
        f"Error: `{_public(reason)}`",
        "",
        "Fix: create a Gmail app password for the sending account (the one in `GMAIL_ADDRESS`) at "
        "Google Account → Security → 2-Step Verification → App passwords, then store its 16 letters as "
        "`GMAIL_APP_PASSWORD` in this repository's Settings → Environments → production → secrets "
        "(or Settings → Secrets and variables → Actions, if it is stored as a repository secret).",
        "",
        "If the error says SMTP 421, Gmail is refusing the runner's network address for a while; "
        "no secret change is needed. Close this issue once a later run logs `Gmail login OK`.",
    ])
    return open_issue(LOGIN_TITLE, body, api=api)


def login_check(*, api: Api | None = None) -> bool:
    """Log in to Gmail and QUIT (no message). On failure, say so loudly in
    the run log and open the GitHub issue. Never raises."""
    try:
        from notifications.email import NotificationError, verify_login

        try:
            route = verify_login()
        except NotificationError as exc:
            print(f"::error::Gmail login check failed — ticket alert emails would fail: {exc}", flush=True)
            login_failed(str(exc), api=api)
            return False
        print(f"[email] Gmail login OK via {route} — no message sent", flush=True)
        return True
    except BaseException as exc:  # noqa: BLE001 - a background check must never surface
        print(f"::warning::Gmail login check could not run ({type(exc).__name__})", flush=True)
        return False


def check_login_in_background() -> None:
    """Prove the worker's Gmail credential once per segment without delaying
    the first check. Production only."""
    if not enabled():
        return
    import threading

    threading.Thread(target=login_check, name="gmail-login-check", daemon=True).start()


__all__ = ["check_login_in_background", "enabled", "login_check", "login_failed", "open_issue",
           "publish_alert_status"]
