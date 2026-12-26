#!/usr/bin/env python3
"""Sync a city's BookMyShow catalogue into data/catalogue.json.

    python sync_catalogue.py                     # sync every enabled city
    python sync_catalogue.py --city hyderabad
    python sync_catalogue.py --no-detail         # movie list only, no theatres
    python sync_catalogue.py --probe             # report what each strategy did

This is the backend half of the location-first flow: the UI never calls
BookMyShow to build its movie grid, it reads what this job committed. Run by
``.github/workflows/catalogue-sync.yml`` on a schedule.

``--probe`` exists because BookMyShow has no documented city-listing API and
which internal endpoint answers depends on where the request comes from.
Running the probe on a CI runner is how the working strategy was identified.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from config.locations import DEFAULT_LOCATION, enabled_locations, get_location
from config.timezone import fmt_datetime, now_ist
from monitor.catalogue import DETAIL_LIMIT, SyncStatus, absorb, sync_region
from platforms import get_provider

#: Set by tools/bms_requests.py: the exit code meaning "kept partial work,
#: not finished" (a request stays queued, the slot stays due).
INCOMPLETE_EXIT_ENV = "TICKETRADAR_INCOMPLETE_EXIT_CODE"


def probe(city: str, platform: str) -> int:
    provider = get_provider(platform)
    print(f"Probing {platform} listing strategies for '{city}'…\n")
    report = provider.probe_listing(city)
    print(json.dumps(report, indent=2))

    winners = [r for r in report if r.get("ok")]
    print()
    for row in report:
        mark = "OK  " if row.get("ok") else "FAIL"
        detail = (
            f"{row.get('count', 0)} movie(s): {', '.join(row.get('sample', []))}"
            if row.get("ok")
            else row.get("error", "returned nothing")
        )
        print(f"  [{mark}] {row['strategy']}: {detail}")

    if not winners:
        print("\n::error::no listing strategy worked — the catalogue cannot be built")
        return 1
    print(f"\n::notice::working strategy: {winners[0]['strategy']}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync the city movie catalogue")
    parser.add_argument("--city", default="", help="city slug (default: every enabled city)")
    parser.add_argument("--platform", default="bookmyshow")
    parser.add_argument("--no-detail", action="store_true",
                        help="only list movies; skip per-movie theatre/format reads")
    parser.add_argument("--limit", type=int, default=DETAIL_LIMIT,
                        help="max movies to resolve detail for in one run")
    parser.add_argument("--probe", action="store_true",
                        help="report what every listing strategy does, then exit")
    parser.add_argument("--from-watches", action="store_true",
                        help="write what this runner's watches read for the pages; requests nothing")
    args = parser.parse_args(argv)

    if args.from_watches:
        # No request, so no gate: only answers that are here already.
        for city in enabled_locations():
            absorb(city.slug, args.platform)
        return 0

    if args.platform == "bookmyshow":
        # Every BookMyShow request of this run goes through the one shared
        # cooldown (monitor.ratelimit); without it nothing is requested.
        from monitor import ratelimit

        ratelimit.require("catalogue sync")

    if args.probe:
        return probe(args.city or DEFAULT_LOCATION, args.platform)

    cities = [get_location(args.city)] if args.city else enabled_locations()
    print(f"Catalogue sync at {fmt_datetime(now_ist())} IST — "
          f"{', '.join(c.name for c in cities)}\n")

    results = []
    for city in cities:
        print(f"── {city.label} ──")
        result = sync_region(
            city.slug,
            args.platform,
            mirror=False,          # the workflow commits data/ once, at the end
            detail=not args.no_detail,
            detail_limit=args.limit,
            budgeted=True,         # request budget + cooldown (monitor.catalogue.plan_budget)
        )
        results.append((city, result))
        print()

    ok = [r for _, r in results if r["ok"]]
    for city, result in results:
        status = result["status"]
        if status in (SyncStatus.OK, SyncStatus.PARTIAL):
            failed, partial = result.get("failed", 0), result.get("partial", 0)
            throttled, deferred = bool(result.get("throttled")), result.get("deferred", 0)
            print(f"  {city.name}: {result['movies']} movie(s), "
                  f"{result.get('detailed', 0)} detailed, {partial} partial, {failed} failed"
                  + (f", rate limited (HTTP 429): {deferred} refresh(es) skipped" if throttled else ""))
            if "budget" in result:
                print(f"  {city.name}: request budget {result['budget']}, {result['planned']} planned; "
                      f"{result['waiting']} refresh(es) waiting their turn, {result['overdue']} overdue")
            if result.get("held"):
                print(f"::warning::{city.name} catalogue refresh was held by the shared BookMyShow rate-limit "
                      f"gate; {deferred} movie refresh(es) wait for the next sync.")
            if result.get("overdue"):
                print(f"::warning::{city.name}: {result['overdue']} movie(s) have theatre/format details "
                      "older than 30 h or none yet; the app may show out-of-date theatres or formats for them.")
            if failed or partial or deferred or throttled:
                print(f"::warning::{city.name} catalogue details could not be fully refreshed "
                      f"for {failed + partial + deferred} movie(s)."
                      + (f" BookMyShow rate-limited the refresh (HTTP 429); the detail pass stopped and "
                         f"skipped {deferred} movie refresh(es)." if throttled else "")
                      + " See the log for per-movie errors.")
        else:
            print(f"  {city.name}: {status.value} — {result.get('message', '')}")

    if not ok:
        # A failed sync leaves the previous catalogue in place, so the app
        # keeps working on yesterday's data. Fail the job so it's visible.
        print("::error::every city failed to sync; the existing catalogue was left unchanged")
        return 1
    incomplete = [city.name for city, result in results
                  if not result["ok"] or result.get("complete") is False]
    if incomplete:
        # What was read is kept (the caller commits it), but this is not a
        # finished sync: a request stays queued and the slot stays due.
        print(f"::warning::catalogue sync incomplete for {', '.join(incomplete)}: what was read is kept; "
              "the rest is retried by a later run")
        return incomplete_exit_code()
    return 0


def incomplete_exit_code() -> int:
    """The exit code of a sync that kept partial work: the requesting runner
    names it (``TICKETRADAR_INCOMPLETE_EXIT_CODE``); otherwise 3."""
    raw = os.environ.get(INCOMPLETE_EXIT_ENV, "")
    return int(raw) if raw.isdigit() and 0 < int(raw) < 256 else 3


if __name__ == "__main__":
    sys.exit(main())
