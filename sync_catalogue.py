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
import sys

from config.locations import DEFAULT_LOCATION, enabled_locations, get_location
from config.timezone import fmt_datetime, now_ist
from monitor.catalogue import add_by_link, movie_from_entry, record_hold, sync_region
from platforms import get_provider
from platforms.base import PlatformError

#: The exit code of a sync that kept what it read and is not complete. The
#: workflow run is then red: nobody takes it for a finished one.
INCOMPLETE = 3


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


def add(link: str) -> int:
    """One film, by its link: one request."""
    try:
        entry = add_by_link(link)
    except PlatformError as exc:
        print(f"::error::the film was not added: {exc}")
        return 1
    movie = movie_from_entry(entry)
    print(f"::notice::in the catalogue: {movie.title} · {movie.language or 'language not named'} "
          f"({len(entry.get('venues') or [])} theatre(s), {len(movie.variant_codes)} other version(s))")
    return 0


def show(city: str, report) -> None:
    """The reconciliation of one city's sync, and every film that is missing."""
    print(f"\n  {city}: full catalogue sync — {'COMPLETE' if report.complete else 'NOT COMPLETE'}"
          + (f" (goes on with the pass of {report.pass_started_at[:16]})" if report.resumed else ""))
    print(f"  {'Metric':<28}{'Expected':>10}{'Actual':>10}")
    for name, expected, actual in report.table():
        print(f"  {name:<28}{expected!s:>10}{actual!s:>10}")
    print(f"  {report.requests} request(s) in this run, {report.retried} of them a retry; "
          f"{report.stale} read(s) keep an older answer, {report.missing} have none")
    for film in report.incomplete:
        print(f"    - {film['title'] or film['id']}: {film.get('kind', 'not read')} — {film['why']}"
              + (f" [{len(film['missing'])} read(s): {', '.join(film['missing'][:6])}"
                 f"{'…' if len(film['missing']) > 6 else ''}]" if film.get("missing") else ""))
    print(f"  {report.dates} date(s), {report.versions} version(s), {report.shows} show(s) stored for these films")
    if report.list_short:
        print(f"::warning::{city}: the list of films is too short to be all of them: {report.listed} in it, "
              f"{report.unlisted} more still on sale")
    if report.stopped:
        print(f"::warning::{city}: BookMyShow was not asked further — {report.stopped}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync the city movie catalogue")
    parser.add_argument("--city", default="", help="city slug (default: every enabled city)")
    parser.add_argument("--platform", default="bookmyshow")
    parser.add_argument("--no-detail", action="store_true",
                        help="only list movies; skip per-movie theatre/format reads")
    parser.add_argument("--add", default="", metavar="LINK",
                        help="add one film by its BookMyShow link, and read nothing else")
    parser.add_argument("--probe", action="store_true",
                        help="report what every listing strategy does, then exit")
    args = parser.parse_args(argv)

    cities = [get_location(args.city)] if args.city else enabled_locations()
    if args.platform == "bookmyshow":
        # What BookMyShow said to any of our workflows — a pause (HTTP 429 and
        # its Retry-After) or a refusal — holds here too (monitor.ratelimit).
        # Nothing else is shared with the monitor.
        from monitor import ratelimit

        try:
            ratelimit.require("catalogue sync")
        except SystemExit as held:
            if held.code:
                raise                        # the shared record could not be read: nothing was sent
            print("::error::catalogue sync NOT complete: BookMyShow refuses requests for now, so none was sent")
            if not args.probe:
                for city in cities:
                    record_hold(city.slug)   # the page says why nothing is new
            return INCOMPLETE

        from platforms import access

        if not args.add and not access.CATALOGUE_MAY_ASK:
            print(f"::error::catalogue sync NOT run: {access.CATALOGUE_WAITS}. Nothing was asked, and the stored "
                  "catalogue is unchanged")
            return INCOMPLETE
        if args.no_detail and not access.CITY_LIST_VERIFIED:
            print(f"::error::nothing was read: {access.CITY_LIST_OFF}, and only that list was wanted")
            return INCOMPLETE

    if args.add:
        return add(args.add)
    if args.probe:
        return probe(args.city or DEFAULT_LOCATION, args.platform)

    print(f"Catalogue sync at {fmt_datetime(now_ist())} IST — "
          f"{', '.join(c.name for c in cities)}\n")

    results = []
    for city in cities:
        print(f"── {city.label} ──")
        # mirror=False: the workflow commits data/ once, at the end.
        result = sync_region(city.slug, args.platform, mirror=False, detail=not args.no_detail)
        results.append((city, result))
        if result.get("report") is not None:
            show(city.name, result["report"])
        else:
            print(f"  {city.name}: {result['status'].value} — {result.get('message', '')}")

    if not any(r["ok"] for _, r in results):
        # A failed sync leaves the previous catalogue in place, so the app
        # keeps working on yesterday's data. Fail the job so it's visible.
        print("::error::every city failed to sync; the existing catalogue was left unchanged")
        return 1
    if args.no_detail:
        return 0
    left = [city.name for city, r in results if not r.get("complete")]
    if left:
        print(f"::error::catalogue sync NOT complete for {', '.join(left)}: what was read is kept, and the next "
              "run goes on where this one stopped")
        return INCOMPLETE
    print("::notice::catalogue sync complete: every listed film was read")
    return 0


if __name__ == "__main__":
    sys.exit(main())
