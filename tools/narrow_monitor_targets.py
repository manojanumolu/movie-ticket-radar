#!/usr/bin/env python3
"""Narrow one existing monitor to a set of its own targets, or resume it, in place.

    python tools/narrow_monitor_targets.py --monitor <its whole ID> \
        --keep "Theatre · Format" --keep "Other Theatre · Format"          # dry run
    ... --apply                                                            # write targets
    python tools/narrow_monitor_targets.py --monitor <ID> --resume --apply # ACTIVE, same end time

Runs with the worker's Firestore credential (FIREBASE_PROJECT_ID +
FIREBASE_SERVICE_ACCOUNT), from the manual "Monitor maintenance" workflow.
Never recreates the document and never touches monitor_state or history.

Narrowing:
  * exactly the document with that ID, named whole, or it refuses;
  * every --keep label must already be one of its targets;
  * it must not be ACTIVE (the worker is not mid-check on it);
  * only ``targets`` changes — created_at, monitor_until, owner, recipient,
    interval, status and everything else stay byte-identical — and the
    document is read back to prove it.

Resume (``--resume``):
  * sets ``status`` ACTIVE and clears ``stopped_at``/``stopped_reason`` only;
  * ``monitor_until`` is NOT changed (unlike the app's Extend by 24 hours),
    so the monitor still stops automatically at its existing end time;
  * refuses if that end time has already passed;
  * refuses unless it is supported beside what runs now (``monitor.admission``),
    like a monitor started in the app. The app can ask for a yes to less; a
    log cannot.

The workflow's log is public. It says how many targets there are and what was
done; the ID, the theatres, the formats and the dates have a tag in their
place or are left out, and the inputs are read from the event file, for
GitHub prints a step's environment.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))       # run by its path, as the workflow does

IDENTITY_UNCHANGED = ("id", "movie", "date_codes", "categories", "show_time", "created_at",
                      "monitor_until", "owner_uid", "notify_email", "interval_minutes", "status",
                      "stopped_at", "stopped_reason")


class Refused(RuntimeError):
    pass


def label(target: dict[str, Any]) -> str:
    return f"{target.get('venue_name', '')} · {target.get('fmt', '')}"


def _client():
    from monitor import state

    store = state._backend()
    client = getattr(store, "client", None)
    if client is None or getattr(store, "uid", "signed-in") is not None:
        raise Refused("needs the worker's Firestore credential (not a user scope, not the JSON store)")
    return client


def find(client, monitor_id: str) -> tuple[str, dict[str, Any]]:
    from monitor.models import is_monitor_id

    if not is_monitor_id(monitor_id):
        raise Refused("give the whole monitor ID, not a part of it")
    doc = client.get("monitors", monitor_id)
    if not doc:
        raise Refused("there is no monitor with that ID")
    return monitor_id, doc


def admitted(client, doc_id: str, doc: dict[str, Any], now: datetime) -> None:
    """A monitor made to run again takes requests like a new one. Refused
    unless the worker's own planner says it is supported beside its owner's
    others, with what everybody else's take."""
    from monitor import admission, capacity, reads
    from monitor.checker import with_current_variants
    from monitor.models import Monitor

    again = Monitor.from_dict({**doc, "id": doc_id})
    running = []
    for other_id, other in client.query("monitors", equals={"status": "ACTIVE"}).items():
        if other_id != doc_id:
            running.append(Monitor.from_dict({**other, "id": other_id}))
    running = [m for m in running if m.is_running(now)]
    beside = reads.beside([*running, again], now, resolve=with_current_variants).get(again.owner_uid, 0)
    seen = admission.assess([m for m in running if m.owner_uid == again.owner_uid], again, now,
                            lambda these: capacity.estimate(these, now, resolve=with_current_variants,
                                                            catalogue_parts=capacity.catalogue_parts(), elsewhere_per_hour=beside),
                            resolve=with_current_variants)
    if seen.verdict is not admission.Verdict.SUPPORTED:
        raise Refused(f"it is {seen.verdict.value} beside what runs now; extend it in the app, which says what to expect")


def narrowed(doc: dict[str, Any], keep: list[str]) -> dict[str, Any]:
    targets = list(doc.get("targets") or [])
    labels = [label(t) for t in targets]
    missing = [k for k in keep if k not in labels]
    if missing:
        raise Refused(f"{len(missing)} of the names given are no current target of this monitor")
    if len(set(keep)) != len(keep):
        raise Refused("a target is named twice")
    if doc.get("status") == "ACTIVE":
        raise Refused("stop the monitor first: it is ACTIVE")
    return {**doc, "targets": [t for t in targets if label(t) in keep]}


def resumed(doc: dict[str, Any], now: datetime) -> dict[str, Any]:
    from config.timezone import parse_iso

    until = parse_iso(doc.get("monitor_until"))
    if until is None or until <= now:
        raise Refused("its end time has passed; resuming would need extending, which this never does")
    if doc.get("status") == "ACTIVE":
        raise Refused("already ACTIVE")
    return {**doc, "status": "ACTIVE", "stopped_at": None, "stopped_reason": ""}


def summary(doc_id: str, doc: dict[str, Any]) -> list[str]:
    from config import publiclog

    public = publiclog.public()
    return [f"monitor   {publiclog.tag('watch', doc_id) if public else doc_id}",
            f"status    {doc.get('status')}",
            *([] if public else [f"created   {doc.get('created_at')}", f"until     {doc.get('monitor_until')}"]),
            f"interval  {doc.get('interval_minutes')} min",
            *[f"target    {publiclog.tag('target', label(t)) if public else label(t)}" for t in doc.get("targets") or []]]


def run(client, monitor_id: str, keep: list[str], *, resume: bool, apply: bool, now: datetime) -> list[str]:
    doc_id, before = find(client, monitor_id)
    lines = ["BEFORE", *summary(doc_id, before)]
    if resume:
        after = resumed(before, now)
        admitted(client, doc_id, after, now)
        allowed = {"status", "stopped_at", "stopped_reason"}
    else:
        if not keep:
            raise Refused("name the targets to keep with --keep")
        after = narrowed(before, keep)
        allowed = {"targets"}
    changed = {k for k in set(before) | set(after) if before.get(k) != after.get(k)}
    if not changed <= allowed:
        raise Refused(f"would change more than allowed: {sorted(changed)}")
    lines += ["AFTER" + ("" if apply else " (dry run — nothing written)"), *summary(doc_id, after)]
    if not apply:
        lines.append("DRY_RUN_OK")
        return lines
    client.set("monitors", doc_id, after)
    stored = client.get("monitors", doc_id)
    if stored != after:
        raise Refused("read-back does not match what was written — investigate before anything else")
    for key in IDENTITY_UNCHANGED:
        if key not in allowed and stored.get(key) != before.get(key):
            raise Refused(f"{key} changed unexpectedly")
    lines.append("APPLIED_AND_VERIFIED")
    return lines


def from_event(path: str) -> dict[str, Any]:
    """The workflow's inputs; the ID and the names never reach the log."""
    try:
        with open(path, encoding="utf-8") as handle:
            inputs = json.load(handle).get("inputs") or {}
        got = {k: str(inputs.get(k) or "") for k in ("monitor", "action", "keep", "confirm")}
    except (OSError, ValueError, AttributeError):
        raise Refused("the workflow's inputs could not be read") from None
    keep = [k.strip() for k in got["keep"].split(";") if k.strip()]
    for secret in (got["monitor"], *keep):
        for line in secret.splitlines():
            if line.strip():
                print(f"::add-mask::{line}", flush=True)
    return {"monitor": got["monitor"], "keep": [] if got["action"] == "resume" else keep,
            "resume": got["action"] == "resume", "apply": got["confirm"] == "APPLY"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--from-event", action="store_true", help="take everything from the workflow_dispatch event")
    parser.add_argument("--monitor", default="", help="the whole monitor ID")
    parser.add_argument("--keep", action="append", default=[], help='"Venue · Format" to keep (repeat)')
    parser.add_argument("--resume", action="store_true", help="set ACTIVE without changing the end time")
    parser.add_argument("--apply", action="store_true", help="write (default: dry run)")
    args = parser.parse_args(argv)
    from config import publiclog

    publiclog.protect()
    if args.from_event:
        try:
            for name, value in from_event(os.environ.get("GITHUB_EVENT_PATH", "")).items():
                setattr(args, name, value)
        except Refused as exc:
            print(f"REFUSED: {exc}")
            return 1
    if args.resume and args.keep:
        print("REFUSED: narrowing and resuming are separate runs")
        return 2
    from config.timezone import now_ist

    try:
        lines = run(_client(), args.monitor, args.keep, resume=args.resume, apply=args.apply, now=now_ist())
    except Refused as exc:
        print(f"REFUSED: {exc}")
        return 1
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
