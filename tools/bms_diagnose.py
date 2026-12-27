#!/usr/bin/env python3
"""Look at what BookMyShow answers, by hand.

Every request goes through the app's own client (``platforms.http``) and the
shared rate-limit gate: nothing is sent while BookMyShow access is not
approved (``platforms.access``) or during a pause. Changes nothing and is
never imported by the app.

    python tools/bms_diagnose.py                      one city-listing request
    python tools/bms_diagnose.py --city hyderabad
"""

from __future__ import annotations

import argparse
import json
import re
import sys

sys.path.insert(0, __file__.rsplit("tools", 1)[0])

SITE = "https://in.bookmyshow.com"


def probe_group(city: str, needle: str) -> int:
    """Dump how BookMyShow lists one movie *group* and what each child sees.

    A group ("Avengers Endgame: Encore") has one child event per language and
    per premium format. This prints every child with its code, language and
    dimension, then fetches each child's showtimes and prints the venues it
    returned — so the question "does the base event see the premium-format
    venues?" is answered from evidence, not from the docstring.
    """
    from platforms.bookmyshow import BookMyShowProvider, _dicts, _text, region_for
    from monitor.models import MovieRef

    provider = BookMyShowProvider()
    region = region_for(city)
    resp = provider._raw_get(f"{SITE}/serv/getData", provider._headers(region),
                             {"cmd": "QUICKBOOK", "type": "MT", "f": "json"})
    print(f"quickbook status={resp.status_code}")
    if resp.status_code != 200:
        return 1
    groups = resp.json().get("moviesData", {}).get("BookMyShow", {}).get("arrEvents", [])
    if not needle:
        print(f"{len(groups)} group(s) listed")
        return 0
    wanted = needle.lower()
    hits = [g for g in groups if wanted in _text(g.get("EventTitle")).lower()]
    print(f"{len(groups)} group(s) listed; {len(hits)} match '{needle}'")
    for group in hits:
        print(f"\n== {_text(group.get('EventTitle'))} [{_text(group.get('EventCode'))}] ==")
        children = list(_dicts(group.get("ChildEvents"))) or [group]
        for child in children:
            code = _text(child.get("EventCode"))
            print(f"  child {code}: lang={_text(child.get('EventLanguage'))!r} "
                  f"dim={_text(child.get('EventDimension'))!r} name={_text(child.get('EventName'))!r} "
                  f"status={_text(child.get('EventStatus'))!r}")
        for child in children:
            code = _text(child.get("EventCode"))
            movie = MovieRef(platform="bookmyshow", event_code=code, title=_text(group.get("EventTitle")),
                             region_code=region[0], region_slug=region[1])
            try:
                snap = provider.fetch(movie)
            except Exception as exc:  # noqa: BLE001 - diagnostics
                print(f"  -- {code}: fetch failed: {type(exc).__name__}: {exc}")
                continue
            print(f"  -- {code} ({_text(child.get('EventLanguage'))} {_text(child.get('EventDimension'))}): "
                  f"{len(snap.venues)} venue(s), {len(snap.showtimes)} showtime(s), "
                  f"dates={snap.bookable_dates} closed={snap.closed_dates}")
            for v in snap.venues:
                print(f"       {v.code:<6} {v.name} | {v.area} | {', '.join(v.formats)}")
    return 0


def probe_venue_urls(city: str, event_code: str, venue_code: str, slug: str, date_code: str) -> int:
    """Does BookMyShow have a page for one theatre's shows of one movie?

    Reports (a) any URL-like field the showtimes payload itself carries at
    venue-card level, and (b) what a few candidate cinema-page URL shapes
    answer — status, <title>, and whether the page names the theatre — with
    a bogus venue code as the control, so a 200 from the SPA shell cannot be
    mistaken for a real page.
    """
    from platforms.bookmyshow import BookMyShowProvider, _dicts, _text, region_for

    provider = BookMyShowProvider()
    region = region_for(city)
    payload = provider._get(event_code, date_code, region)
    data = payload.get("data", {})
    print("== venue-card level fields ==")
    for widget in _dicts(data.get("showtimeWidgets")):
        for group in _dicts(widget.get("data")):
            for card in _dicts(group.get("data")):
                if card.get("type") != "venue-card":
                    continue
                addl = card.get("additionalData") or {}
                print("  card keys:", sorted(card.keys()))
                print("  additionalData keys:", sorted(addl.keys()))
                for k, v in card.items():
                    if k not in ("showtimes", "additionalData") and isinstance(v, (dict, str)):
                        print(f"  {k}: {json.dumps(v)[:300]}")
                for k, v in addl.items():
                    if isinstance(v, str) and ("http" in v or "/" in v):
                        print(f"  additionalData.{k}: {v[:200]}")
                break
            break
        break

    print("\n== candidate cinema URLs ==")
    headers = provider._headers(region, accept="text/html,application/xhtml+xml")
    short = region[1][:4]
    for code in (venue_code, "ZZZZ"):
        for url in (
            f"{SITE}/buytickets/{slug}-{city}/cinema-{short}-{code}-MT/{date_code}",
            f"{SITE}/buytickets/{slug}-{city}/cinema-{short}-{code}-MT",
            f"{SITE}/movies/{city}/{slug}/buytickets/{event_code}/{date_code}?venue={code}",
        ):
            try:
                resp = provider._raw_get(url, headers)
            except Exception as exc:  # noqa: BLE001
                print(f"  ERR  {url}: {type(exc).__name__}")
                continue
            html = resp.text or ""
            m = re.search(r"<title>(.*?)</title>", html, re.S | re.I)
            title = (m.group(1).strip() if m else "")[:160]
            final = getattr(resp, "url", "") or ""
            print(f"  {resp.status_code}  {url}\n        final={final[:120]}\n        title={title!r}\n"
                  f"        mentions venue code={code in html}  bytes={len(html)}")
    return 0


def probe_categories(city: str, event_code: str, venue_code: str, date_code: str) -> int:
    """Print every seat category of one theatre's shows, raw, from the same
    showtimes response the provider reads — so a category picker can be
    checked against what BookMyShow really sends (two "GOLD"s, say)."""
    from platforms.bookmyshow import BookMyShowProvider, _dicts, _text, region_for

    provider = BookMyShowProvider()
    payload = provider._get(event_code, date_code, region_for(city))
    data = payload.get("data", {})
    for widget in _dicts(data.get("showtimeWidgets")):
        for group in _dicts(widget.get("data")):
            for card in _dicts(group.get("data")):
                addl = card.get("additionalData") or {}
                if card.get("type") != "venue-card" or _text(addl.get("venueCode")) != venue_code:
                    continue
                print(f"== {_text(addl.get('venueName'))} [{venue_code}] ==")
                for show in _dicts(card.get("showtimes")):
                    sa = show.get("additionalData") or {}
                    print(f"  show {_text(show.get('title'))} session={_text(sa.get('sessionId'))} "
                          f"attr={_text(show.get('screenAttr'))!r}")
                    for cat in _dicts(sa.get("categories")):
                        print("     ", json.dumps(cat, sort_keys=True))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Diagnose BookMyShow reachability")
    parser.add_argument("--city", default="hyderabad")
    parser.add_argument("--group", default="",
                        help="dump the child events (and each one's venues) of a listed movie group")
    parser.add_argument("--venue-url", default="",
                        help="EVENT:VENUE:slug:date — probe theatre-page URL shapes for one movie/venue")
    parser.add_argument("--categories", default="",
                        help="EVENT:VENUE:date — print one theatre's seat categories, raw, per show")
    args = parser.parse_args(argv)

    # Every BookMyShow request below goes through the one shared cooldown
    # (monitor.ratelimit): during a pause, or without the shared state,
    # nothing is sent.
    from monitor import ratelimit

    ratelimit.require("BookMyShow diagnostics")

    if args.categories:
        event, venue, date = (args.categories.split(":") + ["", "", ""])[:3]
        return probe_categories(args.city, event, venue, date)
    if args.venue_url:
        event, venue, slug, date = (args.venue_url.split(":") + ["", "", "", ""])[:4]
        return probe_venue_urls(args.city, event, venue, slug, date)
    if args.group:
        return probe_group(args.city, args.group)

    return probe_group(args.city, "")


if __name__ == "__main__":
    sys.exit(main())
