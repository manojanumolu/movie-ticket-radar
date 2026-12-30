#!/usr/bin/env python3
"""Does BookMyShow answer the booking-page reader from here? One page is read.

    python tools/access_check.py                    # a stored film
    python tools/access_check.py --link LINK        # this film

Run by the manual "Access check" workflow, before anybody activates a monitor:
the same runner, store, gate and reader as the monitor's. While requests are
stopped (``platforms.access``) nothing is sent and it says so. A refusal is
recorded as any other and stops every process. It is asked for one page, once:
only the page's own proper address, or one failed connection, takes a second
request. Nothing is stored, no monitor is touched and no mail is sent.

When the page cannot be read, its *shape* is printed (names of fields, never
their contents), so that one request is enough to learn why.
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ANSWERED, FAILED, HELD = 0, 1, 3
#: Two theatres that are watched often: are they in the answer, and how?
THEATRES = {"ALUC": "ALLU Cinemas", "AMBH": "AMB Cinemas"}


def shape(html: str) -> list[str]:
    """What the page is made of, without what it says."""
    from platforms import bookmyshow as bms

    lines = [f"page: {len(html)} characters, data object {'named' if '__INITIAL_STATE__' in html else 'not named'} in it"]
    for state in bms._embedded_json(html):
        if not isinstance(state, dict):
            continue
        lines.append(f"  data: {bms._shape(state)}")
        queries = bms._dig(state, "showtimesFunctionalApi", "queries")
        for name, query in list((queries if isinstance(queries, dict) else {}).items())[:12]:
            answer = bms._dig(query, "data", "data")
            lines.append(f"  question {re.sub(r'[0-9]', '9', name)[:120]}: {bms._text(bms._dig(query, 'status')) or '?'}, "
                         f"answer {bms._shape(answer)}")
    return lines


def findings(snapshot) -> list[str]:
    shows = snapshot.showtimes
    cats = [c for s in shows for c in s.categories]
    lines = [f"theatres {len(snapshot.venues)}, shows {len(shows)}, dates on sale {len(snapshot.bookable_dates)}, "
             f"shows dated {', '.join(sorted({s.date_code or '?' for s in shows})) or 'none'}",
             "shows by status: " + (", ".join(f"{k} {n}" for k, n in sorted(Counter(s.availability.value for s in shows).items())) or "none"),
             "seat categories by status: " + (", ".join(f"{k} {n}" for k, n in sorted(Counter(c.availability.value for c in cats).items())) or "none")]
    for code, name in THEATRES.items():
        here = [s for s in shows if s.venue_code == code]
        formats = sorted({f for s in here for f in s.format_labels})
        lines.append(f"{name}: " + (f"{len(here)} show(s), {', '.join(formats) or 'no format named'}" if here else "not in this answer"))
    return lines


def chosen(link: str) -> str:
    """The link given, or the stored film that runs in the most theatres."""
    from monitor import catalogue
    from platforms.base import PlatformError

    if link:
        return catalogue.link_parts(link)["url"]
    films = sorted(catalogue.list_entries("hyderabad"), key=lambda e: -len(e.get("venues") or []))
    if not films:
        raise PlatformError("no film is stored: give a link")
    return catalogue.link_parts(catalogue.movie_from_entry(films[0]).source_url)["url"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read one booking page and say what came back")
    parser.add_argument("--link", default="", help="a film's BookMyShow link")
    args = parser.parse_args(argv)
    from datetime import timedelta

    from monitor import ratelimit
    from platforms import bookmyshow as bms, get_provider
    from platforms.base import PlatformBlocked, PlatformError, PlatformRateLimited

    try:
        url = chosen(args.link)
    except PlatformError as exc:
        print(f"::error::{exc}")
        return FAILED
    try:
        gate = ratelimit.require("access check")
    except SystemExit as held:
        print("::error::VERDICT: NOT ASKED. Requests are held, so no live check can be made now")
        return HELD if not held.code else int(held.code)
    # The probe's own second request (the page's proper address) may have to
    # wait out the minute the gate keeps after a long stop.
    gate.hold_wait = max(gate.hold_wait, timedelta(seconds=90))
    provider, sent = get_provider("bookmyshow"), []
    send, most = provider._send, bms.MAX_ATTEMPTS

    def seen(*request):
        began = time.monotonic()
        sent.append(None)
        sent[-1] = answer = send(*request)
        print(f"[access] HTTP {answer.status_code} in {time.monotonic() - began:.1f} s")
        return answer
    provider._send, bms.MAX_ATTEMPTS = seen, 2
    try:
        snapshot = provider.resolve(url)
    except PlatformBlocked as exc:
        print(f"::error::VERDICT: REFUSED. {exc} Every request is stopped again until the owner allows them")
        return FAILED
    except PlatformRateLimited as exc:
        print(f"::error::VERDICT: ASKED TO WAIT. {exc}")
        return HELD
    except PlatformError as exc:
        print(f"::error::VERDICT: NOT READABLE. {exc}")
        for line in shape(getattr(sent[-1], "text", "") or "") if sent and sent[-1] is not None else []:
            print(f"[access] {line}")
        return FAILED
    finally:
        del provider._send
        bms.MAX_ATTEMPTS = most
    for line in findings(snapshot):
        print(f"[access] {line}")
    if not snapshot.showtimes:
        print("::error::VERDICT: ANSWERED WITHOUT SHOWS. The page could be read and holds no show, which proves nothing. "
              "Try a film that is on sale")
        return FAILED
    print(f"::notice::VERDICT: ANSWERED. {len(snapshot.showtimes)} real shows read with {len(sent)} request(s). "
          "A monitor can be activated")
    return ANSWERED


if __name__ == "__main__":
    sys.exit(main())
