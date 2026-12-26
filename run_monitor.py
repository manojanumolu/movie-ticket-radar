#!/usr/bin/env python3
"""Worker entry point — what the GitHub Actions schedule runs.

    python run_monitor.py                 # one pass: check everything that is due
    python run_monitor.py --loop          # stay alive and keep checking (what Actions runs)
    python run_monitor.py --force         # ignore the interval (manual run / first pass)
    python run_monitor.py --monitor <id>  # that monitor first, then the others that are due
    python run_monitor.py --dry-run       # check, report, send nothing

Exits 0 whenever the run itself completed. A monitor that couldn't be checked
is reported in the log but is not a workflow failure — BookMyShow being
briefly unreachable is expected, and a red X every time it happens would train
you to ignore the one that matters. Exit 1 is reserved for the run breaking.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from config import publiclog
from config.timezone import fmt_datetime, now_ist
from monitor.checker import run_once, short_id
from monitor.models import is_monitor_id
from monitor.worker import DEFAULT_MAX_MINUTES, DEFAULT_POLL_SECONDS, run_loop


#: A targeted request that named no usable monitor (see :func:`targeted_request`).
MALFORMED = object()


def monitor_from_event(event_path: str) -> str:
    """The dispatched ``monitor_id`` input, read from the event file —
    "" when none was given or it is malformed (see :func:`targeted_request`,
    which tells the two apart).

    It is never passed through a step's environment (GitHub prints a step's
    env in the public log); it is masked (``::add-mask::``) before anything
    else is printed, so no later line can show it whole; and it is used only
    if it is exactly an ID the app generates — 12 lowercase hexadecimal
    characters (``uuid4().hex[:12]``), the whole string, no whitespace. A
    malformed value is never used.
    """
    found = targeted_request(event_path)
    return "" if found is MALFORMED else found


def targeted_request(event_path: str):
    """``""`` when the dispatch named no monitor (an intentionally untargeted
    run), the monitor ID when it named a valid one, and :data:`MALFORMED`
    when it named something that is not an ID — or the event could not be
    read. A malformed request is never widened into an untargeted one: the
    caller drops ``--force`` too, so it checks only what is naturally due.
    """
    if not event_path:
        return ""
    try:
        with open(event_path, encoding="utf-8") as handle:
            event = json.load(handle)
        value = (event.get("inputs") or {}).get("monitor_id", "")
    except (OSError, ValueError, AttributeError):
        print("::warning::the dispatch event could not be read; no forced or targeted pass", flush=True)
        return MALFORMED
    if value is None or value == "":
        return ""
    if not isinstance(value, str):
        print("::warning::the dispatched monitor_id is not a monitor ID; no forced or targeted pass",
              flush=True)
        return MALFORMED
    # Mask every line of it separately: a newline inside the value must not
    # be able to start a workflow command of its own after "::add-mask::".
    for part in value.splitlines() or [value]:
        if part.strip():
            print(f"::add-mask::{part}", flush=True)
    if not is_monitor_id(value):
        print("::warning::the dispatched monitor_id is not a monitor ID; no forced or targeted "
              "pass — only naturally due monitors are checked", flush=True)
        return MALFORMED
    return value


def main(argv: list[str] | None = None) -> int:
    publiclog.protect()                              # the log of a run is public
    parser = argparse.ArgumentParser(description="Movie Ticket Radar — monitoring worker")
    parser.add_argument("--force", action="store_true",
                        help="check even if the interval hasn't elapsed")
    parser.add_argument("--monitor", default="", help="restrict to one monitor id")
    parser.add_argument("--monitor-from-event", action="store_true",
                        help="take --monitor from the workflow_dispatch event (GITHUB_EVENT_PATH), "
                             "masked in the log before anything is printed")
    parser.add_argument("--dry-run", action="store_true",
                        help="evaluate and report, but send no email")
    parser.add_argument("--loop", action="store_true",
                        help="keep ticking for --max-minutes instead of a single pass")
    parser.add_argument("--max-minutes", type=int, default=DEFAULT_MAX_MINUTES,
                        help="how long a --loop segment stays alive")
    parser.add_argument("--poll-seconds", type=int, default=DEFAULT_POLL_SECONDS,
                        help="how often a --loop segment looks for due monitors")
    parser.add_argument("--no-chain", action="store_true",
                        help="don't dispatch the next segment when this one ends")
    parser.add_argument("--no-git", action="store_true",
                        help="don't pull/commit/push between ticks")
    args = parser.parse_args(argv)
    if args.monitor_from_event:
        args.monitor = targeted_request(os.environ.get("GITHUB_EVENT_PATH", ""))
    if args.monitor is MALFORMED:
        # A targeted request that names no usable monitor is not a request to
        # force every monitor: it falls back to the naturally due checks.
        args.monitor, args.force = "", False

    started = now_ist()
    print(f"Movie Ticket Radar — worker run at {fmt_datetime(started)} IST")

    # A dry run is not a different notifier: it is a different tick, one that
    # evaluates everything and writes and sends nothing (``run_once`` /
    # ``run_loop`` with ``dry_run``). Swapping only the notifier used to leave
    # the rest of the tick running for real — an alert "delivered" to a print
    # statement was then marked as sent, and the real alert never went out.
    if args.dry_run:
        print("DRY RUN — every monitor is evaluated; nothing is emailed and nothing is written.")

    def report_dry_run(changes) -> None:
        if not args.dry_run:
            return
        print(f"  would email: {len(changes)}")
        for change in changes:
            print(f"    [dry-run] would email: {change.headline} ({change.venue_name} · {change.fmt})")

    try:
        if args.loop:
            # Production worker only (see notifications.fallback.enabled):
            # prove the Gmail credential with a login, no message, off the
            # check path. A failure opens a GitHub issue, which notifies the owner.
            from notifications import fallback

            fallback.check_login_in_background()
            loop = run_loop(
                max_minutes=max(1, args.max_minutes),
                poll_seconds=max(5, args.poll_seconds),
                force=args.force,
                monitor_id=args.monitor,
                use_git=False if args.no_git else None,
                chain=False if args.no_chain else None,
                dry_run=args.dry_run,
            )
            for line in (
                f"ticks:    {loop.ticks}",
                f"checks:   {loop.checks}",
                f"emails:   {loop.emails_sent}",
                f"commits:  {loop.commits}",
                f"handover: {'yes' if loop.handed_over else 'no'}",
            ):
                print(f"  {line}")
            report_dry_run(loop.would_send)
            for rep in loop.reports:
                for err in rep.email_errors:
                    print(f"::warning::email not sent ({err}) — retried on the next check")
            if loop.push_failures:
                print("::warning::some state commits could not be pushed during the "
                      "segment; the final commit step retries them")
            if loop.failed_ticks:
                print(f"::warning::{loop.failed_ticks} tick(s) failed during the segment; "
                      "it carried on and the checks were retried")
            # The run breaking is the one thing exit 1 is for: a store that
            # refuses the worker outright is that, and must show as a red run.
            return 1 if loop.stopped_reason == "store refused the worker" else 0

        # The single pass gets the loop's mandatory guard: inside Actions a
        # missing or unusable credential is a failed run, never a silent
        # fall-back to the (empty) JSON store.
        from config.store import running_in_actions
        from monitor.worker import require_worker_backend

        require_worker_backend(in_actions=running_in_actions())
        reports = [run_once(
            at=started,
            force=args.force,
            monitor_id=args.monitor,
            mirror=False,  # the workflow commits data/ once, at the end
            dry_run=args.dry_run,
        )]
        if args.monitor:
            # "Check now" for one monitor checks it first, then serves
            # everyone else who is due — as the loop's next tick used to —
            # so a targeted run never takes the place of a scheduled one.
            print("[worker] targeted check done; now the other monitors that are due")
            reports.append(run_once(at=now_ist(), force=False, monitor_id="",
                                    mirror=False, dry_run=args.dry_run))
    except Exception as exc:  # noqa: BLE001
        print(f"::error::worker crashed: {type(exc).__name__}: {exc}")
        return 1

    def ids(items: list[str]) -> str:
        # Public log: enough of each id to read a run, never the whole thing.
        return ", ".join(short_id(i) for i in items) if items else "—"

    for report in reports:
        for line in (
            f"checked:  {ids(report.checked)}",
            f"skipped:  {', '.join(report.skipped) if report.skipped else '—'}",
            f"expired:  {ids(report.expired)}",
            f"failed:   {ids(report.failed)}",
            f"changes:  {len(report.changes)}",
            f"emails:   {report.emails_sent}",
            # One listing read can serve several people watching the same film,
            # city and dates (monitor.sharing); say how many it saved.
            f"fetches:  {report.fetches}"
            + (f" (one read for {report.sharing.monitors} monitors; "
               f"{report.sharing.saved} avoided)" if report.sharing.saved else ""),
        ):
            print(f"  {line}")

        report_dry_run(report.would_send)
        for err in report.email_errors:
            print(f"::warning::email not sent ({err}) — it will be retried on the next check")
        if report.failed:
            print("::notice::one or more checks could not reach the platform; "
                  "state was left unchanged and will retry")

    return 0


if __name__ == "__main__":
    sys.exit(main())
