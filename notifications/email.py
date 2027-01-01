"""Gmail SMTP notifications.

Same transport as the job-tracker (``smtplib`` + an app password over
implicit TLS on 465), because it is dependency-free and already proven in
this account. Credentials come from the environment only — ``GMAIL_ADDRESS``
and ``GMAIL_APP_PASSWORD`` — and are never written to a file, logged, or
included in an error message.

The HTML is a flattened version of the TicketRadar "tickets are live" card.
Mail clients strip most CSS, so everything is inline, table-based, and falls
back to a readable plain-text part.
"""

from __future__ import annotations

import os
import re
import smtplib
import ssl
import threading
import time
from collections import deque
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr
from html import escape
from typing import Callable

from config import publiclog
from config.timezone import fmt_date_code, fmt_datetime, fmt_time, now_ist, parse_iso
from monitor.changes import Change, ChangeKind
from monitor.models import Availability, Monitor, describe_date_codes
from monitor.policy import InvalidRecipient, normalise_recipient
from platforms import access

SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 465
#: Gmail's submission port. Tried when 465 fails before login: same server,
#: same credential, STARTTLS instead of implicit TLS.
SMTP_STARTTLS_PORT = 587
SMTP_TIMEOUT = 30
SENDER_NAME = "Movie Ticket Radar"

# Design tokens, flattened for email clients (DESIGN-SPEC.md §2).
INK = "#08080A"
SURFACE = "#101014"
SUNKEN = "#0A0A0D"
TEXT = "#F2F2F4"
TEXT_2 = "#B0B0BA"
TEXT_3 = "#8E8E98"
ACCENT = "#FF3355"
SUCCESS = "#3ED598"
HAIRLINE = "#22222A"


class NotificationError(RuntimeError):
    """Sending failed. Raised so the caller retries instead of marking as sent."""


class DeliveryUncertain(NotificationError):
    """SMTP may have accepted a message before the confirmation was lost."""


# ──────────────────────────────────────────────────────────────────────────
# Credentials
# ──────────────────────────────────────────────────────────────────────────
def credentials() -> tuple[str, str]:
    """Read Gmail credentials from the environment.

    Falls back to Streamlit secrets so "Send test email" works from the UI,
    but there is no file-based or hard-coded path — if neither is configured
    this raises rather than silently not sending.
    """
    address = _clean_address(os.environ.get("GMAIL_ADDRESS", ""))
    password = _clean_password(os.environ.get("GMAIL_APP_PASSWORD", ""))

    if not (address and password):
        try:
            import streamlit as st

            address = address or _clean_address(str(st.secrets.get("GMAIL_ADDRESS", "")))
            password = password or _clean_password(str(st.secrets.get("GMAIL_APP_PASSWORD", "")))
        except Exception:
            pass

    if not address or not password:
        raise NotificationError(
            "Email is not configured. Set GMAIL_ADDRESS and GMAIL_APP_PASSWORD "
            "(GitHub Actions secrets for the worker, Streamlit secrets for the app)."
        )
    return address, password


#: Characters a copy from a web page or a password manager can carry along
#: invisibly. None of them can be part of an address or an app password.
_INVISIBLE = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff"))


def _clean_address(raw: str) -> str:
    return raw.translate(_INVISIBLE).strip().strip("\"'").strip()


def _clean_password(raw: str) -> str:
    """Google shows an app password as four groups of four letters
    ("abcd efgh ijkl mnop"); the spaces are display only. Stored with them —
    or with a non-breaking space from the copy — it is still the same 16
    letters, so send exactly those. Anything else is passed through as typed."""
    value = raw.translate(_INVISIBLE).strip()
    squeezed = "".join(value.split())
    if len(squeezed) == 16 and squeezed.isascii() and squeezed.isalpha():
        return squeezed
    return value


def is_configured() -> bool:
    try:
        credentials()
        return True
    except NotificationError:
        return False


# ──────────────────────────────────────────────────────────────────────────
# Transport
# ──────────────────────────────────────────────────────────────────────────
#: SMTP verbs worth naming in a diagnosis. Anything else on the wire during
#: AUTH is a credential exchange and is never recorded.
_VERBS = frozenset({"EHLO", "HELO", "AUTH", "MAIL", "RCPT", "DATA", "QUIT", "RSET", "NOOP"})
#: "5.7.8" in "535 5.7.8 Username and Password not accepted" — a status code,
#: never anything the client sent.
_ENHANCED = re.compile(rb"^\s*([245]\.\d{1,3}\.\d{1,3})\b")
#: One more connection after a failure that happened before any login was
#: attempted: nothing was sent and no credential was offered, so it cannot
#: duplicate a message or count against the account.
CONNECT_RETRY_PAUSE = 3.0
_sleep = time.sleep


def _tls_context() -> ssl.SSLContext:
    return ssl.create_default_context()


class _Tracking:
    """Track when the server has invited us to transmit the message body,
    and what it last refused — so a dropped connection can say why."""

    _awaiting_data_prompt = False
    delivery_uncertain = False
    #: The verb of the last command sent (never its arguments).
    last_verb = "CONNECT"
    #: (verb, code, enhanced status) of the last 4xx/5xx reply, if any.
    last_refusal: tuple[str, int, str] | None = None
    #: (code, enhanced status) of a rejected AUTH, if any.
    auth_rejection: tuple[int, str] | None = None
    auth_attempted = False

    def putcmd(self, cmd: str, args: str = "") -> None:
        verb = cmd.split(maxsplit=1)[0].upper() if cmd else ""
        # An AUTH challenge response is sent as a bare "command": record it
        # as AUTH so the credential itself is never kept.
        self.last_verb = verb if verb in _VERBS else "AUTH"
        super().putcmd(cmd, args)

    def getreply(self) -> tuple[int, bytes]:
        code, reply = super().getreply()
        if code >= 400:
            found = _ENHANCED.match(reply or b"")
            self.last_refusal = (self.last_verb, code, found.group(1).decode() if found else "")
        if self._awaiting_data_prompt:
            # smtplib sends the body only after the server replies 354.
            self.delivery_uncertain = code == 354
            self._awaiting_data_prompt = False
        return code, reply

    def auth(self, mechanism, authobject, *, initial_response_ok=True):
        self.auth_attempted = True
        try:
            result = super().auth(mechanism, authobject, initial_response_ok=initial_response_ok)
        except smtplib.SMTPAuthenticationError as exc:
            found = _ENHANCED.match(exc.smtp_error or b"")
            self.auth_rejection = (exc.smtp_code, found.group(1).decode() if found else "")
            raise
        # A later mechanism succeeded: an earlier rejection is no longer the story.
        self.auth_rejection = None
        return result

    def data(self, msg: str | bytes) -> tuple[int, bytes]:
        self._awaiting_data_prompt = True
        try:
            code, reply = super().data(msg)
        finally:
            self._awaiting_data_prompt = False
        # A final acceptance or explicit rejection settles the outcome.
        if code == 250 or 400 <= code < 600:
            self.delivery_uncertain = False
        return code, reply


class _DeliverySMTP(_Tracking, smtplib.SMTP_SSL):
    """Implicit TLS on 465 — the route that delivered every alert so far."""

    def secure(self) -> None:
        pass


class _DeliverySTARTTLS(_Tracking, smtplib.SMTP):
    """Plain connection on 587 upgraded with STARTTLS before any credential
    is sent. A server that will not upgrade fails here, before login."""

    def secure(self) -> None:
        self.ehlo()
        self.starttls(context=_tls_context())
        self.ehlo()


class _BeforeLogin(NotificationError):
    """Failed before any credential was offered — safe to connect once more."""


def _status(code: int, enhanced: str) -> str:
    return f"SMTP {code}" + (f" {enhanced}" if enhanced else "")


def _auth_failure(code: int | None, enhanced: str) -> NotificationError:
    status = f" ({_status(code, enhanced)})" if code else ""
    if code == 534:
        hint = ("Gmail wants an app password or a browser sign-in for this account: "
                "create a new app password for GMAIL_ADDRESS and store it as GMAIL_APP_PASSWORD.")
    else:
        hint = ("Check GMAIL_ADDRESS and that GMAIL_APP_PASSWORD is a current 16-character "
                "app password for that account (changing the Google password revokes app passwords).")
    return NotificationError(f"Gmail rejected the login{status}. {hint}")


def _failure(exc: OSError, stage: str, server: _DeliverySMTP | None) -> NotificationError:
    """Name the protocol stage and Gmail's own status code. Never the reply
    text, which is not ours to echo, and never anything we sent."""
    rejected = getattr(server, "auth_rejection", None) if stage == "login" else None
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        found = _ENHANCED.match(exc.smtp_error or b"")
        return _auth_failure(exc.smtp_code, found.group(1).decode() if found else "")
    if rejected:
        # smtplib tries PLAIN, then LOGIN. Gmail rejects the first and hangs
        # up, so the second only sees a closed socket — the real answer is
        # the rejection, not the disconnect.
        return _auth_failure(*rejected)

    name = type(exc).__name__
    refusal = getattr(server, "last_refusal", None)
    if isinstance(exc, smtplib.SMTPConnectError):
        refusal = ("CONNECT", exc.smtp_code, "")
    where = {"connect": "while connecting", "login": "before login completed",
             "send": "while sending"}[stage]
    if refusal:
        verb, code, enhanced = refusal
        detail = f"Gmail answered {verb} with {_status(code, enhanced)}"
        if code == 421:
            detail += (" and closed the connection — Gmail is turning this server's network "
                       "address away for now. This is not a password problem; try again later")
    elif isinstance(exc, smtplib.SMTPServerDisconnected):
        detail = f"Gmail closed the connection {where}"
    else:
        detail = f"the connection failed {where}"
    before_login = stage == "connect" or (stage == "login" and not getattr(server, "auth_attempted", False))
    error = _BeforeLogin if before_login else NotificationError
    return error(f"Could not send mail: {name} — {detail}.")


def _route(route: str) -> type:
    # Looked up at call time, so a test can stand in for either.
    return _DeliverySMTP if route == "ssl" else _DeliverySTARTTLS


def _port(route: str) -> int:
    return SMTP_PORT if route == "ssl" else SMTP_STARTTLS_PORT


def _deliver(msg: EmailMessage | None, address: str, password: str, route: str = "ssl",
             before_submit: Callable[[], None] | None = None) -> None:
    accepted = False
    uncertain = None
    server = None
    stage = "connect"
    try:
        with _route(route)(SMTP_HOST, _port(route), timeout=SMTP_TIMEOUT) as server:
            stage = "login"
            server.secure()
            server.login(address, password)
            if msg is None:
                # A login check: QUIT on the way out, no message.
                accepted = True
                return
            if before_submit is not None:
                # Logged in, nothing handed over yet: the caller records that
                # the message is about to go. If it cannot, it raises and the
                # message is not sent — a definite failure, safe to retry.
                before_submit()
            stage = "send"
            try:
                server.send_message(msg)
            except OSError as exc:
                if server.delivery_uncertain:
                    uncertain = type(exc).__name__
                raise
            accepted = True
    except OSError as exc:
        # The context manager sends QUIT after DATA was accepted. A failed
        # teardown must not re-arm an alert that Gmail already accepted.
        if accepted:
            if msg is not None:
                print(f"[email] SMTP cleanup failed after acceptance ({type(exc).__name__})")
            return
        if uncertain is not None:
            raise DeliveryUncertain(f"SMTP acceptance is unknown ({uncertain})") from None
        raise _failure(exc, stage, server) from None


def send_email(to: str, subject: str, html: str, text: str, *,
               before_submit: Callable[[], None] | None = None) -> None:
    if not (to or "").strip():
        raise NotificationError("No recipient address configured for this monitor.")
    # Exactly one bare address, checked here — the last step before Gmail —
    # whoever the caller is. A list ("a@x, b@y"), a display name or a header
    # break never reaches the To: line.
    try:
        to = normalise_recipient(to)
    except InvalidRecipient as exc:
        raise NotificationError(str(exc)) from None

    address, password = _usable_credentials()
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((SENDER_NAME, address))
    msg["To"] = to
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")

    _over_either_port(msg, address, password, before_submit)
    # Who it went to and what for is nobody's business in a public log.
    print("[email] sent" if publiclog.public() else f"[email] sent '{subject}' to {_mask(to)}")


def _usable_credentials() -> tuple[str, str]:
    address, password = credentials()
    if not password.isascii():
        # smtplib would fail with UnicodeEncodeError mid-login; an app
        # password is 16 ASCII letters, so this one cannot be right.
        raise NotificationError(
            "GMAIL_APP_PASSWORD contains characters a Gmail app password never has. "
            "Paste the 16-letter app password again.")
    return address, password


def _over_either_port(msg: EmailMessage | None, address: str, password: str,
                      before_submit: Callable[[], None] | None = None) -> str:
    """465 first; if that fails before any credential was offered, 587 with
    STARTTLS. Nothing after AUTH is retried here — the caller owns that."""
    try:
        _deliver(msg, address, password, "ssl", before_submit)
        return f"{SMTP_HOST}:{SMTP_PORT}"
    except _BeforeLogin as first:
        print(f"[email] {first} Trying port {SMTP_STARTTLS_PORT} (STARTTLS).")
        _sleep(CONNECT_RETRY_PAUSE)
        try:
            _deliver(msg, address, password, "starttls", before_submit)
        except _BeforeLogin as second:
            # Callers see a plain NotificationError, as before.
            raise NotificationError(f"{second} (Port {SMTP_PORT} first: {first})") from None
        return f"{SMTP_HOST}:{SMTP_STARTTLS_PORT}"


def verify_login() -> str:
    """Log in to Gmail and QUIT — no message, no recipient. Returns the route
    that worked, or raises :class:`NotificationError` saying exactly why not.
    This is how the worker proves its credential without sending anything."""
    address, password = _usable_credentials()
    return _over_either_port(None, address, password)


# ──────────────────────────────────────────────────────────────────────────
# The test button: the account's own address, a few times an hour
# ──────────────────────────────────────────────────────────────────────────
class TestEmailLimiter:
    """How often "Send test email" may actually send.

    Held in this server process, shared by every browser session — not in a
    session, a cookie or anything a page can reset. Per account: one send
    every :attr:`GAP` seconds and at most :attr:`PER_HOUR` an hour. For the
    whole process: at most :attr:`GLOBAL_PER_HOUR` an hour, so that many
    accounts together still cannot turn the button into a mail cannon
    against the sending Gmail account's limits. An attempt counts whether or
    not Gmail then accepts it.
    """

    GAP = 120.0
    PER_HOUR = 3
    GLOBAL_PER_HOUR = 20
    WINDOW = 3600.0

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._per_uid: dict[str, deque[float]] = {}
        self._all: deque[float] = deque()

    @staticmethod
    def _trim(stamps: deque[float], now: float, window: float) -> None:
        while stamps and now - stamps[0] >= window:
            stamps.popleft()

    def acquire(self, uid: str) -> None:
        """Take one send for ``uid``, or raise :class:`NotificationError`
        saying how long to wait."""
        if not uid:
            raise NotificationError("Sign in to send a test email.")
        with self._lock:
            now = self._clock()
            mine = self._per_uid.setdefault(uid, deque())
            self._trim(mine, now, self.WINDOW)
            self._trim(self._all, now, self.WINDOW)
            if mine and now - mine[-1] < self.GAP:
                wait = int(self.GAP - (now - mine[-1])) + 1
                raise NotificationError(f"A test email was just sent. Try again in {wait} seconds.")
            if len(mine) >= self.PER_HOUR:
                wait = int(self.WINDOW - (now - mine[0])) // 60 + 1
                raise NotificationError(
                    f"That's {self.PER_HOUR} test emails this hour. Try again in about {wait} minutes.")
            if len(self._all) >= self.GLOBAL_PER_HOUR:
                raise NotificationError("Test emails are paused for a while. Please try again later.")
            mine.append(now)
            self._all.append(now)


_TEST_LIMITER = TestEmailLimiter()


def send_account_test_email(uid: str, account_email: str) -> str:
    """Send the test message to the signed-in account's own address.

    ``account_email`` must be the address Firebase's record holds for
    ``uid`` — the app passes the signed-in session's, never anything typed.
    There is no way to name another recipient. Returns the address used.
    """
    try:
        address = normalise_recipient(account_email)
    except InvalidRecipient:
        raise NotificationError("Your account has no usable email address.") from None
    _TEST_LIMITER.acquire(uid)
    send_test_email(address)
    return address


def _mask(address: str) -> str:
    """'someone@gmail.com' -> 's***@gmail.com' — safe for CI logs."""
    if "@" not in address:
        return "***"
    local, _, domain = address.partition("@")
    return f"{local[:1]}***@{domain}"


# ──────────────────────────────────────────────────────────────────────────
# Messages
# ──────────────────────────────────────────────────────────────────────────
def send_change_email(monitor: Monitor, change: Change, *,
                      before_submit: Callable[[], None] | None = None) -> None:
    """The notification the whole app exists to deliver. ``before_submit``
    runs once logged in to Gmail, just before the message is handed over."""
    subject, html, text = render_change(monitor, change)
    send_email(monitor.notify_email, subject, html, text, before_submit=before_submit)


def render_change(monitor: Monitor, change: Change) -> tuple[str, str, str]:
    """Build (subject, html, text). Separated from sending so tests can
    assert on the content without a network or a credential."""
    live = change.kind is ChangeKind.TICKETS_LIVE
    detected = change.detected_at or now_ist()
    # The change is the self-contained payload; the monitor is only a fallback.
    title = change.movie_title or monitor.movie.title
    # Every show date that is actually bookable, not just the first one.
    dates = list(change.date_codes) or ([change.date_code] if change.date_code else [])
    date_label = " · ".join(fmt_date_code(d) for d in dates)
    times = change.new_time_labels if not live and change.new_time_labels else change.time_labels

    #: Was it seen closed or sold out before? A first check that finds tickets
    #: does not know since when they have been on sale.
    opened = not change.earlier and change.previous not in (Availability.UNKNOWN, Availability.AVAILABLE)
    categories = ", ".join(change.categories)
    already = live and categories and change.already_open
    if change.historical:
        seen = fmt_datetime(detected)
        subject = f"Tickets WERE available ({seen} IST) — {title} at {change.venue_name}"
    subject = subject if change.historical else (
        f"ALREADY AVAILABLE — {categories} — {title} at {change.venue_name}"
        if already
        else f"{categories} AVAILABLE — {title} at {change.venue_name}"
        if live and categories
        else f"TICKETS ARE LIVE — {title} at {change.venue_name}"
        if live
        else f"New showtime — {title} at {change.venue_name}"
    )

    eyebrow = "TICKETS WERE AVAILABLE — DELAYED ALERT" if change.historical else (
        "ALREADY AVAILABLE WHEN THIS WATCH STARTED" if already
        else f"{categories} AVAILABLE" if categories
        else "TICKETS ARE LIVE"
    ) if live else "NEW SHOWTIME"
    lede = (
        f"This alert is late. TicketRadar saw tickets available at {fmt_datetime(detected)} IST, but "
        "its email could not go out then, and the latest check did not see them or got no answer — they "
        "may have sold out. This is a record of what was seen, not a claim that tickets are available now. "
        "Check BookMyShow now."
        if change.historical
        else f"Seats in {categories} were already available when this watch started — this is where things "
        "stand now, not a new release. You'll be emailed again only if they sell out and come back."
        if already
        else f"Seats in {categories} {'just became' if opened else 'are'} bookable at the theatre, format and show you're watching."
        if live and categories
        else f"Booking {'just opened' if opened else 'is open'} for the theatre and format you're watching."
        if live
        else "A showtime that wasn't there on the last check has appeared."
    )
    if not change.historical:
        lede += f" This is {_pname(monitor)}'s own answer at this check, not an earlier one."
    if change.earlier:
        # Earlier observations of this target whose own alerts never went out:
        # each kept and named, with the time it was seen.
        seen_before = ", ".join(f"{fmt_datetime(t)} IST" for t in (parse_iso(x) for x in change.earlier) if t)
        if seen_before:
            lede += (f" Tickets were also seen here earlier, at {seen_before}, but those alerts could not "
                     "be delivered then.")
    # Every showtime chip links somewhere real: the show-level link when the
    # platform published one, else the date's booking page. Anything that is
    # not a BookMyShow https URL is dropped rather than rendered.
    platform = monitor.movie.platform or "bookmyshow"
    links = {label: url for label, url in change.time_links if _safe_url(url, platform)}
    booking_url = change.booking_url if _safe_url(change.booking_url, platform) else ""
    for label in times:
        links.setdefault(label, booking_url)

    # The film's language row is part of what was watched (English and Telugu
    # are separate BookMyShow events); it rides on the existing city line.
    city = " · ".join(x for x in (monitor.movie.language, monitor.movie.city) if x)
    html = _html(
        eyebrow=eyebrow,
        title=title,
        lede=lede,
        venue=change.venue_name,
        fmt=change.fmt,
        city=city,
        date_label=date_label,
        times=times,
        links=links,
        detected=detected,
        booking_url=booking_url,
        monitor=monitor,
    )
    text = _text(
        eyebrow=eyebrow,
        title=title,
        lede=lede,
        venue=change.venue_name,
        fmt=change.fmt,
        city=city,
        date_label=date_label,
        times=times,
        links=links,
        detected=detected,
        booking_url=booking_url,
        monitor=monitor,
    )
    return subject, html, text


def _safe_url(url: str, platform: str = "bookmyshow") -> bool:
    """The only links that go into mail are the platform's own https pages:
    BookMyShow's for a BookMyShow monitor, exactly as before, and each
    other platform's own hosts for its monitors — never another's."""
    if platform == "bookmyshow":
        from platforms.bookmyshow import is_bookmyshow_url

        return is_bookmyshow_url(url or "")
    from platforms import is_platform_url

    return is_platform_url(url or "", platform)


def _pname(monitor: Monitor) -> str:
    from platforms import platform_name

    return platform_name(monitor.movie.platform or "bookmyshow")


def _time_chips(times: list[str], links: dict[str, str] | None = None, platform: str = "BookMyShow") -> str:
    """Showtime chips. Each one is an ``<a>`` when it has a verified link."""
    links = links or {}
    if not times:
        return (
            f'<div style="font-size:14px;color:{TEXT_3};">'
            f"Showtimes weren't listed individually — open {escape(platform)} for the full list.</div>"
        )
    chip_style = (
        f"display:block;padding:9px 14px;border-radius:9px;background:#17171C;"
        f"border:1px solid {HAIRLINE};font-family:'Manrope','Segoe UI',Helvetica,Arial,sans-serif;"
        f"font-size:14px;font-weight:700;color:{TEXT};white-space:nowrap;text-decoration:none;"
    )
    cells = []
    for t in times[:12]:
        url = links.get(t, "")
        if url:
            chip = (
                f'<a href="{escape(url, quote=True)}" style="{chip_style}'
                f'border-color:rgba(62,213,152,.45);">{escape(t)} &#8599;</a>'
            )
        else:
            chip = f'<div style="{chip_style}">{escape(t)}</div>'
        cells.append(f'<td style="padding:0 8px 8px 0;">{chip}</td>')
    cells = "".join(cells)
    extra = (
        f'<td style="padding:0 0 8px 0;font-size:13px;color:{TEXT_3};">'
        f"+{len(times) - 12} more</td>"
        if len(times) > 12
        else ""
    )
    return f'<table role="presentation" cellpadding="0" cellspacing="0"><tr>{cells}{extra}</tr></table>'


def _html(*, eyebrow: str, title: str, lede: str, venue: str, fmt: str, city: str,
          date_label: str, times: list[str], detected: datetime, booking_url: str,
          monitor: Monitor, links: dict[str, str] | None = None) -> str:
    """The alert as a premium cinema ticket-stub.

    Tables and inline styles only — Gmail strips <style> blocks and ignores
    flex/grid — and every colour is a plain hex so dark and light clients
    both render it. The poster is shown when it may be (``access.image_url``);
    it is never a link, so the only anchors in the mail are the verified
    showtime chips and the BOOK button.
    """
    live = eyebrow == "TICKETS ARE LIVE"
    accent = SUCCESS if live else ACCENT
    ink_on_accent = "#04120C" if live else "#FFFFFF"
    font = "'Manrope','Segoe UI',Helvetica,Arial,sans-serif"
    mono = "'DM Mono',Consolas,'Courier New',monospace"

    poster = access.image_url(monitor.movie.poster_url)
    poster_cell = (
        f'<td width="112" valign="top" style="padding:0 18px 0 0;">'
        f'<img src="{escape(poster, quote=True)}" width="112" height="160" alt="" '
        f'style="display:block;width:112px;height:160px;border-radius:12px;border:1px solid {HAIRLINE};'
        f'object-fit:cover;background:#16161C;"></td>'
        if poster else ""
    )

    button = ""
    if booking_url:
        # Only rendered when we have a real, derived URL — never a guess. It
        # is the theatre's own page when the checker had one.
        button = (
            f'<tr><td style="padding:24px 30px 4px;">'
            f'<a href="{escape(booking_url, quote=True)}" '
            f'style="display:block;padding:18px;border-radius:14px;background:{accent};'
            f'color:{ink_on_accent};font-family:{font};font-size:16px;font-weight:800;letter-spacing:.06em;'
            f'text-align:center;text-decoration:none;">BOOK ON {escape(_pname(monitor).upper())} &#8599;</a>'
            f'<div style="font-family:{font};font-size:12px;color:{TEXT_3};text-align:center;margin-top:10px;">'
            f"Opens {escape(venue)} on {escape(_pname(monitor))}.</div>"
            f"</td></tr>"
        )

    date_block = (
        f'<td valign="top" style="padding:0 24px 0 0;">'
        f'<div style="font-family:{mono};font-size:10px;letter-spacing:.16em;text-transform:uppercase;'
        f'color:{TEXT_3};">{"Dates" if " · " in date_label else "Date"}</div>'
        f'<div style="font-family:{font};font-size:19px;font-weight:800;color:{TEXT};margin-top:6px;'
        f'letter-spacing:-.01em;line-height:1.3;{"white-space:nowrap;" if " · " not in date_label else ""}">'
        f'{escape(date_label)}</div></td>'
        if date_label
        else ""
    )
    watched = describe_date_codes(monitor.date_codes)
    watched_line = f"Watching shows on {escape(watched)} only.<br>" if watched else ""

    dot = (
        f'<span style="display:inline-block;width:8px;height:8px;border-radius:8px;background:{SUCCESS};'
        f'vertical-align:middle;margin-right:8px;"></span>' if live else ""
    )

    return f"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="dark"><meta name="supported-color-schemes" content="dark"></head>
<body style="margin:0;padding:24px 12px;background:{INK};">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:600px;margin:0 auto;
  background:{SURFACE};border:1px solid {HAIRLINE};border-radius:20px;overflow:hidden;font-family:{font};">
  <tr><td style="padding:22px 30px 0;">
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>
      <td style="font-family:{font};font-size:15px;font-weight:800;color:{TEXT};letter-spacing:-.02em;">
        Ticket<span style="color:{ACCENT};">Radar</span></td>
      <td align="right" style="font-family:{mono};font-size:10px;letter-spacing:.16em;color:{TEXT_3};text-transform:uppercase;">
        {escape(city)}</td>
    </tr></table>
  </td></tr>
  <tr><td style="padding:22px 30px 0;">
    <div style="display:inline-block;padding:7px 14px;border-radius:999px;
      background:{'#0F2A1F' if live else '#2A0D14'};border:1px solid {accent};font-family:{mono};font-size:11px;
      letter-spacing:.2em;color:{accent};">{dot}{escape(eyebrow)}</div>
  </td></tr>
  <tr><td style="padding:20px 30px 0;">
    <table role="presentation" cellpadding="0" cellspacing="0"><tr>
      {poster_cell}
      <td valign="top">
        <div style="font-family:{font};font-size:30px;font-weight:800;letter-spacing:-.03em;color:{TEXT};line-height:1.12;">{escape(title)}</div>
        <div style="font-family:{font};font-size:15px;font-weight:600;color:{TEXT_2};margin-top:12px;line-height:1.5;">
          {escape(venue)}<br>
          <span style="color:{TEXT_3};font-weight:500;">{escape(fmt)} &middot; {escape(city)}</span></div>
        <div style="font-family:{font};font-size:13.5px;color:{TEXT_3};margin-top:12px;line-height:1.55;">{escape(lede)}</div>
      </td>
    </tr></table>
  </td></tr>
  <tr><td style="padding:22px 30px 0;"><div style="height:1px;background:{HAIRLINE};"></div></td></tr>
  <tr><td style="padding:20px 30px 4px;">
    <table role="presentation" cellpadding="0" cellspacing="0"><tr>
      {date_block}
      <td valign="top">
        <div style="font-family:{mono};font-size:10px;letter-spacing:.16em;text-transform:uppercase;color:{TEXT_3};">Showtimes</div>
        <div style="margin-top:8px;">{_time_chips(times, links, _pname(monitor))}</div>
        {_chip_hint(times, links, _pname(monitor))}
      </td>
    </tr></table>
  </td></tr>
  {button}
  <tr><td style="padding:16px 30px 24px;">
    <div style="font-family:{font};font-size:12.5px;color:{TEXT_3};line-height:1.7;">
      Detected at {escape(fmt_time(detected))} IST.<br>
      {watched_line}The monitor keeps running for your other theatres until
      {escape(fmt_datetime(monitor.monitor_until))} IST.
    </div>
  </td></tr>
  <tr><td style="padding:14px 30px;background:{SUNKEN};border-top:1px solid {HAIRLINE};">
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>
      <td style="font-family:{mono};font-size:10.5px;color:#5A5A64;letter-spacing:.14em;">TICKETRADAR &middot; {escape(city.upper())}</td>
      <td align="right" style="font-family:{font};font-size:11px;color:#5A5A64;">Be first in line.</td>
    </tr></table>
  </td></tr>
</table>
</body></html>"""


def _chip_hint(times: list[str], links: dict[str, str] | None, platform: str = "BookMyShow") -> str:
    """Say what a showtime click does, so a date page never surprises anyone."""
    links = links or {}
    if not times or not any(links.get(t) for t in times):
        return ""
    return (
        f'<div style="font-size:11.5px;color:{TEXT_3};margin-top:4px;line-height:1.5;">'
        f"Tap a showtime to open it on {escape(platform)}.</div>"
    )


def _text(*, eyebrow: str, title: str, lede: str, venue: str, fmt: str, city: str,
          date_label: str, times: list[str], detected: datetime, booking_url: str,
          monitor: Monitor, links: dict[str, str] | None = None) -> str:
    links = links or {}
    lines = [eyebrow, "", title, f"{venue} · {fmt} · {city}", "", lede, ""]
    if date_label:
        lines += [f"{'Dates' if ' · ' in date_label else 'Date'}: {date_label}"]
    watched = describe_date_codes(monitor.date_codes)
    if watched:
        lines += [f"Watching shows on: {watched}"]
    if times:
        lines += ["Showtimes:"]
        for t in times:
            lines += [f"  {t}" + (f"  {links[t]}" if links.get(t) else "")]
    else:
        lines += [f"Showtimes: see {_pname(monitor)}"]
    lines += [""]
    if booking_url:
        lines += [f"Book: {booking_url}", ""]
    lines += [
        f"Detected at {fmt_time(detected)} IST.",
        f"Monitoring continues until {fmt_datetime(monitor.monitor_until)} IST.",
        "",
        "— Movie Ticket Radar",
    ]
    return "\n".join(lines)


# ──────────────────────────────────────────────────────────────────────────
# Test mail (Settings page / `python -m notifications.email`)
# ──────────────────────────────────────────────────────────────────────────
def send_test_email(to: str) -> None:
    now = now_ist()
    font = "'Manrope','Segoe UI',Helvetica,Arial,sans-serif"
    mono = "'DM Mono',Consolas,'Courier New',monospace"
    html = f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:24px 12px;background:{INK};">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:600px;margin:0 auto;background:{SURFACE};border:1px solid {HAIRLINE};border-radius:20px;overflow:hidden;font-family:{font};">
<tr><td style="padding:22px 30px 0;font-size:15px;font-weight:800;color:{TEXT};">Ticket<span style="color:{ACCENT};">Radar</span></td></tr>
<tr><td style="padding:22px 30px 0;"><div style="display:inline-block;padding:7px 14px;border-radius:999px;background:#0F2A1F;border:1px solid {SUCCESS};font-family:{mono};font-size:11px;letter-spacing:.2em;color:{SUCCESS};">TEST MESSAGE</div></td></tr>
<tr><td style="padding:20px 30px 0;font-size:30px;font-weight:800;letter-spacing:-.03em;color:{TEXT};line-height:1.12;">Email is working</td></tr>
<tr><td style="padding:12px 30px 24px;font-size:14px;color:{TEXT_3};line-height:1.6;">Movie Ticket Radar can reach your inbox. This is no ticket alert: those come
only when a show you're watching can be booked, not on every check.<br><br>Sent {escape(fmt_datetime(now))} IST.</td></tr>
<tr><td style="padding:14px 30px;background:#0A0A0D;border-top:1px solid {HAIRLINE};font-family:{mono};font-size:10.5px;color:#5A5A64;letter-spacing:.14em;">TICKETRADAR</td></tr>
</table></body></html>"""
    text = (
        "Email is working.\n\n"
        "Movie Ticket Radar can reach your inbox. Real alerts only arrive when a "
        "theatre you're watching actually becomes bookable.\n\n"
        f"{fmt_datetime(now)}\n"
    )
    send_email(to, "Movie Ticket Radar — test email", html, text)


if __name__ == "__main__":  # pragma: no cover
    import sys

    if sys.argv[1:] == ["--check-login"]:
        print(f"[email] Gmail login OK via {verify_login()} — no message sent")
        raise SystemExit(0)
    recipient = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("GMAIL_ADDRESS", "")
    send_test_email(recipient)


__all__ = [
    "NotificationError",
    "TestEmailLimiter",
    "send_account_test_email",
    "credentials",
    "is_configured",
    "render_change",
    "send_change_email",
    "send_email",
    "send_test_email",
    "verify_login",
]
