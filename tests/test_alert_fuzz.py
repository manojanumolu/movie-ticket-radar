"""From a listing seen to a mail read: what holds in any order of answers,
mail failures, dying workers and store failures. No mail leaves the test."""

from __future__ import annotations

import os
import random
from datetime import timedelta

import pytest

from config.timezone import fmt_datetime
from monitor import checker, reservations
from monitor import state as store
from monitor.changes import ChangeKind
from monitor.models import Availability, ReadFailure, Snapshot, Showtime, Venue
from notifications import fallback
from notifications.email import DeliveryUncertain, NotificationError, render_change

#: What a check meets, and how often.
LOOKS = {"on sale": 35, "nothing": 25, "sold out": 10, "failed": 15, "partial": 15}
#: What becomes of a mail, and how often.
MAILS = {"sent": 50, "refused": 25, "nobody knows": 8, "dies before": 8, "dies after": 9}


class Died(BaseException):
    """The runner is gone; whatever was not stored is lost."""


@pytest.mark.parametrize("seed", range(int(os.environ.get("FUZZ", "40"))))
def test_every_mail_is_true_and_nothing_seen_is_lost(seed, at, make_monitor, monkeypatch):
    draw, monitor = random.Random(seed), make_monitor(interval=5, until=at + timedelta(days=2))
    monitor.targets = monitor.targets[:1]
    target = monitor.targets[0]
    store.upsert_monitor(monitor, mirror=False)
    published, look, now, calm = [], ["nothing"], [at], [False]
    mails: list[tuple] = []                        # (when, change, subject, text) that reached Gmail
    seen_at: list = []                             # checks that saw tickets
    owed: list = []                                # the first of each time they came, as far as it was stored
    up = False
    monkeypatch.setattr(fallback, "publish_alert_status", lambda _m, _k, change, status, _e: published.append((change, status)) or True)
    monkeypatch.setattr(checker, "now_ist", lambda: now[0])
    real_save, broken = store.save_state, [0]

    def save(*a, **k):
        if broken[0] > 0:
            broken[0] -= 1
            raise OSError("synthetic: the store does not answer")
        return real_save(*a, **k)
    monkeypatch.setattr(checker, "save_state", save)

    def listing(movie, *_a, **_k):
        kind = look[0]
        if kind == "failed":
            return checker.Listing(error="HTTP 503")
        shows = [] if kind in ("nothing", "partial") else [Showtime(
            target.venue_code, target.venue_name, "S1", "20260926", "09:30 PM", "2130", target.fmt,
            Availability.AVAILABLE if kind == "on sale" else Availability.SOLD_OUT)]
        return checker.Listing(snapshot=Snapshot(
            movie=movie, venues=[Venue(target.venue_code, target.venue_name)], showtimes=shows, fetched_at=now[0],
            failures=[ReadFailure("ET1", "20260926", "HTTP 503")] if kind == "partial" else []))
    monkeypatch.setattr(checker, "fetch_listing", listing)
    monkeypatch.setattr(checker.timezone, "now_ist", lambda: now[0])

    def notify(m, change, before_submit=None):
        how = "sent" if calm[0] else draw.choices(list(MAILS), list(MAILS.values()))[0]
        if how == "refused":
            raise NotificationError("535 synthetic")
        if how == "dies before":
            raise Died
        before_submit()
        if how != "nobody knows" or draw.random() < .5:
            mails.append((now[0], change, *render_change(m, change)[::2]))
        if how == "nobody knows":
            raise DeliveryUncertain("synthetic")
        if how == "dies after":
            raise Died
    carry: dict = {}
    for step in range(70):
        calm[0] = step >= 60
        look[0] = "nothing" if step >= 64 else draw.choices(list(LOOKS), list(LOOKS.values()))[0]
        now[0] += timedelta(minutes=draw.choice([5, 5, 5, 12]))
        if not calm[0] and draw.random() < .1:
            broken[0] = draw.randrange(1, 4)
        when, failing = now[0], broken[0] > 0
        known = store.load_state().get(monitor.id)
        # The same show, seen again while the first mail about it is still owed, is one piece of news.
        still_owed = known is not None and any(t.observations for t in known.targets.values())
        try:
            report = checker.run_once(at=now[0], mirror=False, notifier=notify, carry=carry)
            accepted = monitor.id in report.checked
            assert report.failed == [] or look[0] in ("failed", "partial") or failing, report.failed
        except Died:
            carry, accepted = {}, True
            reservations.reset()
            now[0] += timedelta(minutes=11)                    # the next runner; a live attempt is long over
        except OSError:
            accepted = False
        if look[0] == "on sale":
            seen_at.append(when)
            # The store failed in the very moment: the next check decides anew.
            if accepted and not up and not failing and not still_owed:
                owed.append(when)
        if accepted and look[0] in ("on sale", "nothing", "sold out"):
            up = look[0] == "on sale"
        broken[0] = 0
    for when, change, subject, text in mails:
        assert change.kind in (ChangeKind.TICKETS_LIVE, ChangeKind.NEW_SHOWTIME)
        if change.historical:
            assert "WERE" in subject.upper() and "are live" not in subject.lower(), subject
            assert fmt_datetime(change.detected_at) in text and change.detected_at < when, text[:300]
            assert "may be gone" in text or "no longer" in text or "not currently" in text or "delayed" in text.lower(), text[:400]
        else:
            assert change.detected_at == when                  # said of this very check
    # One mail for one thing: never the same sighting twice as news.
    said = [t for _, c, *_ in mails for t in (c.detected_at.isoformat(), *c.earlier)]
    assert len(said) == len(set(said)), said
    live = [w for w, c, *_ in mails if c.kind is ChangeKind.TICKETS_LIVE and not c.historical]
    assert not store.load_state()[monitor.id].targets[target.key].owed_observations()
    assert live == sorted(live) and all(when in seen_at for when in live)
    # What was seen reached its owner, or the issue that says a mail did not surely arrive.
    told = {t for _, c, *_ in mails for t in (c.detected_at.isoformat(), *c.earlier)}
    told |= {t for snap, _ in published for t in (snap["detected_at"], *snap.get("earlier", ()))}
    assert owed and mails
    assert not [t for t in owed if t.isoformat() not in told], (seed, "never told")
