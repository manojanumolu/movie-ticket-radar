"""What the owner decides about BookMyShow: when to ask again after a refusal,
and which images may be shown.

After a refusal (``platforms.answers``), or when a worker ended during a
request and nobody knows its answer, every request stops, in every process, and
stays stopped: no time that passes, no restart and no new release starts it
again. To start again, the owner sets :data:`RESUME_REFUSALS_UNTIL`, in a
reviewed change, to a moment at or after that refusal. It covers what was
refused up to then and nothing later: a new refusal stops everything again.

Posters are pictures on BookMyShow's public image servers. This app never asks
for one: a page or a mail names it, and the reader's browser loads it, as in
the original app. :func:`image_url` lets no other address through.
"""

from __future__ import annotations

from datetime import datetime, timezone
from urllib.parse import urlsplit

#: "" (none), or a time with its zone, such as "2027-01-15T10:00:00+05:30".
#: On 31 December 2026 the owner allowed requests again for the booking pages,
#: after the refusals of 28 and 30 December. A later refusal is not covered.
RESUME_REFUSALS_UNTIL = "2026-12-31T01:00:00+05:30"

#: May a city's list of films be asked for? Its address (``/serv/getData``)
#: refused TicketRadar on 30 December 2026, and no other way of reading it is
#: verified. So neither the catalogue sync nor a monitor's look for new
#: versions sends a request, and a refusal there cannot stop the monitors'
#: own checks, which read each film's booking page. Meanwhile the sync reads
#: the booking pages of the films it knows, and a new film is added by its link.
CITY_LIST_VERIFIED = False
#: The ways of reading it that are not used, whatever is set above: the
#: address that refused, and another internal one like it. What is left is the
#: public page "movies in <city>".
CITY_LIST_NOT_BY = ("quickbook", "explore-api")
CITY_LIST_OFF = "the city's list of films is not asked for until its new reader is verified"

#: May the scheduled catalogue sync ask BookMyShow at all? Not before one
#: monitor has been seen to work with the new reader: a refusal met by the
#: sync would stop that monitor too, and nobody could tell which of the two
#: was refused. One film by its link (a person's own click) is not the sync.
CATALOGUE_MAY_ASK = False
CATALOGUE_WAITS = "the catalogue waits until one monitor has been verified with the new reader"


def image_url(url: str) -> str:
    """``url`` when a page or mail may show this image, else "" (then a drawn
    placeholder stands there). Only BookMyShow's own image servers, over
    https: these are the only images from elsewhere that TicketRadar shows."""
    try:
        parts = urlsplit((url or "").strip())
        host = (parts.hostname or "").lower()
        own = parts.scheme == "https" and parts.netloc.lower() == host and host.endswith(".bmscdn.com")
    except (AttributeError, ValueError):
        return ""
    return url.strip() if own else ""


def resumed(refused_at: datetime, now: datetime | None = None) -> bool:
    """Has the owner allowed requests again after the refusal at
    ``refused_at``? Not when the setting cannot be read, has no zone, or lies
    in the future: nobody can allow what has not been refused yet."""
    try:
        until = datetime.fromisoformat(RESUME_REFUSALS_UNTIL)
        return refused_at <= until <= (now or datetime.now(timezone.utc))
    except (TypeError, ValueError):
        return False
