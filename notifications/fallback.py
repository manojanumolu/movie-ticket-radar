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


def _public_links(monitor, change) -> list[str]:
    from notifications.email import _safe_url

    platform = monitor.movie.platform or "bookmyshow"
    links = [url for _, url in change.time_links if _safe_url(url, platform)]
    if _safe_url(change.booking_url, platform):
        links.insert(0, change.booking_url)
    return list(dict.fromkeys(links))[:8]


def alert_undelivered(monitor, change, reason: str, *, uncertain: bool, api: Api | None = None) -> str:
    """The ticket alert itself, on GitHub, when its email is not confirmed."""
    from config.timezone import fmt_date_code

    title = f"{TITLE_PREFIX} {change.headline} at {change.venue_name} ({change.fmt})"
    dates = list(change.date_codes) or ([change.date_code] if change.date_code else [])
    times = change.time_labels or change.new_time_labels
    lines = [
        f"**{change.headline}**",
        "",
        f"- Theatre: {change.venue_name}",
        f"- Format: {change.fmt}",
    ]
    if dates:
        lines.append(f"- Date: {', '.join(fmt_date_code(d) for d in dates)}")
    if times:
        lines.append(f"- Showtimes: {', '.join(times[:12])}")
    links = _public_links(monitor, change)
    if links:
        lines += ["", "Book:"] + [f"- {url}" for url in links]
    lines += [
        "",
        "---",
        ("The alert email may or may not have reached you: the connection to Gmail dropped after "
         "the message was sent, so it is not sent again (that could duplicate it)."
         if uncertain else
         "The alert email could not be sent. The worker retries it at every check while "
         "the seats stay available."),
        "",
        f"Email error: `{_public(reason)}`",
    ]
    return open_issue(title, "\n".join(lines), api=api)


def delivery_interrupted(monitor, target, *, api: Api | None = None) -> str:
    """A worker died while handing a ticket alert to Gmail: it may or may not
    have arrived, and it is not resent (that could duplicate it). Public, so
    only what is public anyway: the film, theatre and format — never an
    address, an ID or a link that identifies who is watching."""
    try:
        where = f"{target.venue_name} ({target.fmt})" if target is not None else "a watched theatre"
        title = f"{TITLE_PREFIX} a ticket alert may not have been delivered — {monitor.movie.title} at {where}"
        body = "\n".join([
            f"A TicketRadar worker stopped while it was handing a ticket alert for **{monitor.movie.title}** "
            f"at {where} to Gmail.",
            "",
            "Gmail may or may not have accepted it, so it is **not sent again automatically** (that could "
            "send it twice). Check your inbox (and spam) for the alert; if it is not there, open BookMyShow "
            "now — tickets were found available when the alert was prepared.",
        ])
    except Exception as exc:  # noqa: BLE001 - never stops a check
        print(f"::warning::could not prepare the GitHub fallback issue ({type(exc).__name__})", flush=True)
        return "failed"
    return open_issue(title, body, api=api)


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


__all__ = ["alert_undelivered", "check_login_in_background", "delivery_interrupted", "enabled", "login_check",
           "login_failed", "open_issue"]
