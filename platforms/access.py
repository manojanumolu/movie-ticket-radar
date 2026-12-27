"""May this project ask BookMyShow anything? Not until the owner says so.

BookMyShow publishes no API for this. The app used to be answered because it
posed as a browser; it no longer does (``platforms.http``), and whether an
openly automated client may read these pages has not been established. Until
it has, nothing is requested: the worker ends at once, the catalogue keeps
what it has, monitors and history stay as they are, and the pages say so.

To allow requests, with BookMyShow's permission or terms that allow this use,
set :data:`BOOKMYSHOW_APPROVED` to True in a reviewed change. The request
limits and the HTTP 429 pause then apply.

After a refusal (``platforms.answers``), or when a worker ended during a
request and nobody knows its answer, every request stops, in every process, and
stays stopped: no time that passes, no restart and no new release starts it
again. To start again, the owner sets :data:`RESUME_REFUSALS_UNTIL`, in a
reviewed change too, to a moment at or after that refusal. It covers what was
refused up to then and nothing later: a new refusal stops everything again.

Posters are BookMyShow's too. The server never asks for one, but a page or a
mail that names one makes the reader's browser ask for it, so
:func:`image_url` leaves them out while the switch is off.
"""

from __future__ import annotations

from datetime import datetime, timezone
from urllib.parse import urlsplit

BOOKMYSHOW_APPROVED = False

#: "" (none), or a time with its zone, such as "2027-01-15T10:00:00+05:30".
RESUME_REFUSALS_UNTIL = ""

PAUSED = "BookMyShow checks are switched off until access to BookMyShow is approved"
#: For the pages.
NOTICE = ("BookMyShow checks are paused. TicketRadar is not asking BookMyShow for anything until access is "
          "approved, so no alerts are sent. Your monitors and their history are kept.")


def approved() -> bool:
    return BOOKMYSHOW_APPROVED


def image_url(url: str) -> str:
    """``url`` when a page or mail may show this image, else "" (then a drawn
    placeholder stands there). Only BookMyShow's own image servers, over
    https, and only with BookMyShow switched on: these are the only images
    from elsewhere that TicketRadar shows."""
    try:
        parts = urlsplit((url or "").strip())
        host = (parts.hostname or "").lower()
        own = parts.scheme == "https" and parts.netloc.lower() == host and host.endswith(".bmscdn.com")
    except (AttributeError, ValueError):
        return ""
    return url.strip() if own and approved() else ""


def nothing_to_ask() -> bool:
    """Is BookMyShow the only site enabled, and switched off? With another
    one enabled the worker runs for that one; the gate holds BookMyShow."""
    from platforms import enabled_platforms

    return not approved() and all(p.slug == "bookmyshow" for p in enabled_platforms())


def resumed(refused_at: datetime, now: datetime | None = None) -> bool:
    """Has the owner allowed requests again after the refusal at
    ``refused_at``? Not when the setting cannot be read, has no zone, or lies
    in the future: nobody can allow what has not been refused yet."""
    try:
        until = datetime.fromisoformat(RESUME_REFUSALS_UNTIL)
        return refused_at <= until <= (now or datetime.now(timezone.utc))
    except (TypeError, ValueError):
        return False
