"""Tell the operator when a monitor's scans stop happening.

The worker already records, per monitor, when its last *successful* check
landed (``MonitorState.last_success_at``) and every monitor carries its own
interval. This module compares the two after each tick of the existing
worker and emails the operator when a running monitor has missed
:data:`THRESHOLD` consecutive expected scans — and again, once, when it
recovers. It adds no workflow run, no schedule, no scan and no listing read:
it looks at what the tick already holds in memory.

Two failure shapes, and what this sees of each:

* **The worker is running, a monitor is not being scanned successfully** —
  BookMyShow refusing it, a listing that keeps failing, a monitor that is
  never due or always deferred. Detected while it happens: one alert after
  the third missed scan, one recovery email when a scan succeeds again.
* **The worker stopped altogether** (the segment chain broke). Nothing runs,
  so nothing can be sent *during* it. The workflow's existing ``*/5``
  schedule starts a new segment; that segment's first tick sees the gap in
  the scan timestamps and sends one email saying how many scans were missed
  and that scanning has resumed. A worker that never runs again (Actions
  disabled or down, every run failing before its first tick) cannot be seen
  by any code inside it — see the PR for what an independent check would cost.

Counting. After a monitor's last successful scan at ``T`` (or, if later, the
moment this module first saw it running), its expected scans fall at
``T + k·interval``. One counts as missed once it is :data:`GRACE` overdue —
enough to cover a segment handover, the 30-second poll and PR #12's
alignment wait (up to 60 s) — so ``missed = ⌊(now − T − GRACE) / interval⌋``.
A shared listing read is one check *per monitor*, each recording its own
success, so sharing never looks like a missed scan.

Delivery is the alert path's own protocol (PR #13), applied to a tiny
outbox in the private worker document ``worker_runtime/scan_watchdog``: the
event is recorded and the email marked as being sent *before* SMTP; a
definite failure puts it back to be retried on the next tick; an uncertain
one (``DeliveryUncertain``) or a process lost mid-send is never sent again.
The recipient is the worker's own configured Gmail account
(``GMAIL_ADDRESS``) — the operator's mailbox, which already sends every
alert. Nothing about a monitor's owner is in the email.

Cost: one document read per segment (plus one state read per running
monitor, for the gap a restart has to see), and document writes only when
something changes — a monitor starts or stops running, an alert, a
recovery. Never a write per scan.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html import escape
from typing import Any, Callable

from config.timezone import fmt_datetime, parse_iso, to_iso

#: Consecutive missed expected scans before an alert.
THRESHOLD = 3
#: How late an expected scan may be before it counts as missed.
GRACE = timedelta(minutes=3)
#: The private worker document holding alert state and the outbox.
DOC = "scan_watchdog"
#: Delivery attempts for one email before it is given up (definite failures only).
MAX_ATTEMPTS = 5


def missed_scans(since: datetime | None, now: datetime, interval_minutes: int) -> int:
    """Expected scans after ``since`` that are more than :data:`GRACE` overdue at ``now``."""
    if since is None or interval_minutes <= 0:
        return 0
    span = (now - since - GRACE).total_seconds()
    return max(0, int(span // (interval_minutes * 60)))


def _utc(when: datetime | None) -> str:
    return when.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if when else "never"


def _ist(when: datetime | None) -> str:
    return f"{fmt_datetime(when)} IST" if when else "never"


def _ago(now: datetime, when: datetime | None) -> str:
    if when is None:
        return "no successful scan yet"
    minutes = int((now - when).total_seconds() // 60)
    return f"{minutes // 60} h {minutes % 60} min" if minutes >= 60 else f"{minutes} min"


@dataclass
class Event:
    kind: str                 # "missed", "resumed" or "recovered"
    monitor_id: str
    lines: list[str] = field(default_factory=list)


class ScanWatchdog:
    """One per worker segment. ``start`` once, ``after_tick`` after each tick
    that finished. Never raises: a watchdog failure is a log line, never a
    lost tick."""

    def __init__(self, *, load_doc: Callable[[str], Any] | None = None,
                 save_doc: Callable[[str, dict], None] | None = None,
                 load_states: Callable[[list[str]], dict] | None = None,
                 send: Callable[[str, str, str, str], None] | None = None,
                 recipient: Callable[[], str] | None = None,
                 segment_started: datetime | None = None):
        from monitor import state as state_mod

        self._load_doc = load_doc or state_mod.load_worker_doc
        self._save_doc = save_doc or state_mod.save_worker_doc
        self._load_states = load_states or state_mod.load_states_for
        self._send = send
        self._recipient = recipient
        self.segment_started = segment_started
        self.record: dict[str, Any] | None = None
        #: last successful scan per monitor, as this segment last saw it
        self.prev: dict[str, datetime | None] = {}
        self.sent: list[str] = []          # subjects handed to SMTP this segment (for the log/tests)

    # ── the record ────────────────────────────────────────────────────────
    def _load(self) -> dict[str, Any]:
        if self.record is None:
            raw = self._load_doc(DOC)
            raw = raw if isinstance(raw, dict) else {}
            monitors = raw.get("monitors") if isinstance(raw.get("monitors"), dict) else {}
            outbox = [item for item in (raw.get("outbox") or []) if isinstance(item, dict)]
            # An email left "sending" by a process that died may have been
            # accepted: like an uncertain delivery, it is not sent again.
            outbox = [item for item in outbox if item.get("status") != "sending"]
            self.record = {"monitors": dict(monitors), "outbox": outbox}
        return self.record

    def _save(self) -> None:
        self._save_doc(DOC, {"monitors": self.record["monitors"], "outbox": self.record["outbox"]})

    # ── the segment's first look: what a restart has to see ───────────────
    def start(self, now: datetime) -> None:
        """Remember each watched monitor's last successful scan as the store
        holds it before this segment scans anything: the first tick then sees
        any gap the worker was not running for."""
        try:
            record = self._load()
            ids = sorted(record["monitors"])
            states = self._load_states(ids) if ids else {}
            for mid in ids:
                ms = states.get(mid)
                self.prev[mid] = ms.last_success_at if ms is not None else None
        except Exception as exc:  # noqa: BLE001 - the watchdog never costs a tick
            self.record = None
            print(f"::warning::scan watchdog could not start ({type(exc).__name__}); "
                  "it tries again on the next tick", flush=True)

    # ── after each tick ───────────────────────────────────────────────────
    def after_tick(self, monitors: list, state: dict, now: datetime,
                   deferred: list[str] | tuple = ()) -> list[Event]:
        try:
            return self._after_tick(monitors, state, now, set(deferred))
        except Exception as exc:  # noqa: BLE001
            print(f"::warning::scan watchdog skipped this tick ({type(exc).__name__})", flush=True)
            self.record = None
            return []

    def _after_tick(self, monitors: list, state: dict, now: datetime, deferred: set[str]) -> list[Event]:
        record = self._load()
        watched: dict[str, Any] = record["monitors"]
        running = {m.id: m for m in monitors if m.is_running(now)}
        before = {k: dict(v) for k, v in watched.items()}
        prev_before = dict(self.prev)
        events: list[Event] = []

        # A monitor that stopped, expired or was deleted is no longer watched
        # (no alert, no recovery). One whose owner could not be looked up
        # this tick is only postponed: its entry stays as it was.
        for mid in [mid for mid in watched if mid not in running and mid not in deferred]:
            del watched[mid]
            self.prev.pop(mid, None)

        for mid, monitor in running.items():
            entry = watched.setdefault(mid, {"seen": to_iso(now)})
            ms = state.get(mid)
            last = ms.last_success_at if ms is not None else None
            seen = parse_iso(entry.get("seen")) or now
            since = max(last, seen) if last is not None else seen
            prev = self.prev.get(mid, last)
            alert = entry.get("alert")
            if isinstance(alert, dict):
                alerted_last = parse_iso(alert.get("last_success"))
                if last is not None and (alerted_last is None or last > alerted_last):
                    events.append(self._recovered(monitor, ms, alert, now))
                    entry.pop("alert", None)
            else:
                count = missed_scans(since, now, monitor.interval_minutes)
                if count >= THRESHOLD:
                    entry["alert"] = {"at": to_iso(now), "last_success": to_iso(last) if last else "",
                                      "missed": count}
                    events.append(self._missed(monitor, ms, since, count, now))
                elif (last is not None and prev is not None and last > prev and prev >= seen
                      and missed_scans(prev, last, monitor.interval_minutes) >= THRESHOLD):
                    events.append(self._resumed(monitor, ms, prev, last, now))
            self.prev[mid] = last

        if events:
            subject, html, text = self._render(events, now)
            record["outbox"].append({"subject": subject, "html": html, "text": text,
                                     "status": "sending", "attempts": 0, "at": to_iso(now)})
        changed = events or watched != before
        if changed:
            try:
                self._save()
            except Exception as exc:  # noqa: BLE001 - nothing is sent that was not recorded
                print(f"::warning::scan watchdog could not record its state ({type(exc).__name__}); "
                      "nothing sent, it looks again next tick", flush=True)
                self.record = None
                self.prev = prev_before
                return []
        self._deliver(now)
        if events:
            print(f"[watchdog] {len(events)} event(s): "
                  + ", ".join(f"{e.monitor_id[:8]} {e.kind}" for e in events), flush=True)
        return events

    # ── delivery: the PR #13 protocol on a one-document outbox ────────────
    def _deliver(self, now: datetime) -> None:
        outbox = self.record["outbox"]
        if not outbox:
            return
        from notifications.email import DeliveryUncertain, NotificationError, credentials

        send = self._send
        if send is None:
            from notifications.email import send_email as send
        try:
            to = self._recipient() if self._recipient else credentials()[0]
        except NotificationError:
            print("::warning::scan watchdog: email is not configured; alert kept for later", flush=True)
            return
        for item in list(outbox):
            if item.get("status") == "queued":
                item["status"] = "sending"           # write-ahead: never two sends of one email
                try:
                    self._save()
                except Exception:  # noqa: BLE001
                    item["status"] = "queued"
                    return
            if item.get("status") != "sending":
                continue
            outcome = "sent"
            try:
                send(to, item["subject"], item["html"], item["text"])
            except DeliveryUncertain:
                outcome = "uncertain"                # may have been accepted: never resent
            except Exception as exc:  # noqa: BLE001 - a definite failure: retried next tick
                item["attempts"] = int(item.get("attempts", 0)) + 1
                if item["attempts"] >= MAX_ATTEMPTS:
                    outcome = "given up"
                else:
                    item["status"] = "queued"
                    outcome = f"failed ({type(exc).__name__}); retried next tick"
            if item.get("status") == "sending":
                outbox.remove(item)
                self.sent.append(item["subject"])
            print(f"[watchdog] email {outcome}: {item['subject']}", flush=True)
            try:
                self._save()
            except Exception:  # noqa: BLE001 - "sending" stays: not resent, by design
                self.record = None
                return

    # ── the words ─────────────────────────────────────────────────────────
    @staticmethod
    def _what(monitor) -> list[str]:
        targets = ", ".join(t.label for t in monitor.targets[:6]) + (" …" if len(monitor.targets) > 6 else "")
        return [f"Monitor {monitor.id[:8]} — {monitor.movie.title} ({monitor.movie.city})",
                f"Theatres: {targets}",
                f"Scan interval: every {monitor.interval_minutes} min"]

    @staticmethod
    def _failure(ms) -> str:
        if ms is None or not ms.consecutive_errors:
            return ""
        kind = "refused by the platform (BLOCKED)" if ms.last_error_kind == "BLOCKED" else "failing"
        reason = (ms.last_error or "").strip().replace("\n", " ")[:200]
        return f"Recent checks are {kind}: {ms.consecutive_errors} in a row" + (f" — {reason}" if reason else "")

    def _missed(self, monitor, ms, since, count, now) -> Event:
        last = ms.last_success_at if ms is not None else None
        checked = ms.last_check_at if ms is not None else None
        failure = self._failure(ms)
        attempting = checked is not None and missed_scans(checked, now, monitor.interval_minutes) == 0
        if failure:
            hint = ("First step: open the latest 'BookMyShow monitor' run in GitHub Actions and read this "
                    "monitor's check lines; a BLOCKED answer means BookMyShow is refusing the worker.")
        elif attempting:
            hint = "First step: read this monitor's lines in the latest 'BookMyShow monitor' run log."
        else:
            hint = ("First step: check the monitor is still active in the app, then search the latest "
                    "'BookMyShow monitor' run log for this monitor's ID (skipped, deferred or withheld).")
        lines = self._what(monitor) + [
            f"Missed expected scans: {count} (alert threshold {THRESHOLD})",
            f"Last successful scan: {_ist(last)} · {_utc(last)} ({_ago(now, last)} ago)",
            f"Last scan attempt: {_ist(checked)}" + (" — the worker is attempting scans" if attempting
                                                     else " — no recent attempt"),
            "Worker: running (this email was sent by it" + (
                f", segment started {_ist(self.segment_started)})" if self.segment_started else ")"),
        ] + ([failure] if failure else []) + [hint]
        return Event("missed", monitor.id, lines)

    def _resumed(self, monitor, ms, prev, last, now) -> Event:
        count = missed_scans(prev, last, monitor.interval_minutes)
        lines = self._what(monitor) + [
            f"Missed expected scans: {count} — no successful scan between {_ist(prev)} and {_ist(last)} "
            f"({_utc(prev)} – {_utc(last)})",
            "Worker: running again — scanning resumed by itself; no alert could be sent while it was stopped.",
            "First step: look at GitHub Actions → 'BookMyShow monitor' around that window for failed, "
            "cancelled or missing runs.",
        ]
        return Event("resumed", monitor.id, lines)

    def _recovered(self, monitor, ms, alert, now) -> Event:
        last = ms.last_success_at if ms is not None else None
        alerted_at = parse_iso(alert.get("at"))
        lines = self._what(monitor) + [
            f"Scanning recovered: successful scan at {_ist(last)} · {_utc(last)}",
            f"The missed-scan alert was sent at {_ist(alerted_at)}.",
        ]
        return Event("recovered", monitor.id, lines)

    @staticmethod
    def _render(events: list[Event], now: datetime) -> tuple[str, str, str]:
        kinds = {e.kind for e in events}
        n = len({e.monitor_id for e in events})
        if kinds == {"recovered"}:
            subject = f"TicketRadar scanner recovered — {n} monitor(s) scanning again"
        elif "missed" in kinds:
            subject = f"TicketRadar scanner alert — {n} monitor(s) missed {THRESHOLD}+ scans"
        else:
            subject = f"TicketRadar scanner resumed after missed scans — {n} monitor(s)"
        titles = {"missed": "MISSED SCANS", "resumed": "RESUMED AFTER MISSED SCANS", "recovered": "RECOVERED"}
        text = "\n\n".join(f"[{titles[e.kind]}]\n" + "\n".join(e.lines) for e in events)
        text += f"\n\nSent by the TicketRadar worker at {_ist(now)} · {_utc(now)}.\n"
        blocks = "".join(
            f'<div style="margin:0 0 18px;padding:14px 16px;border:1px solid #2a2a33;border-radius:12px;">'
            f'<div style="font:600 11px Consolas,monospace;letter-spacing:.14em;color:#FF6B85;">{titles[e.kind]}</div>'
            + "".join(f'<div style="margin-top:6px;font-size:14px;line-height:1.5;">{escape(line)}</div>'
                      for line in e.lines)
            + "</div>" for e in events)
        html = (f'<!doctype html><html><body style="margin:0;padding:24px;background:#08080A;color:#F2F2F4;'
                f'font-family:Segoe UI,Helvetica,Arial,sans-serif;"><div style="max-width:620px;margin:0 auto;">'
                f'<div style="font-size:20px;font-weight:700;margin-bottom:16px;">{escape(subject)}</div>{blocks}'
                f'<div style="font-size:12px;color:#8E8E98;">Sent by the TicketRadar worker at '
                f'{escape(_ist(now))} · {escape(_utc(now))}.</div></div></body></html>')
        return subject, html, text


__all__ = ["DOC", "GRACE", "THRESHOLD", "Event", "ScanWatchdog", "missed_scans"]
