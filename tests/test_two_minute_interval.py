"""The admin-only two-minute interval and the shared HTTP 429 pause.

Two minutes exists for one release-day watch (Avengers: Doomsday, ALLU
Cinemas, Dolby Cinema). It is offered to the administrator only, enforced
where monitors are written (monitor/state.py) and by firestore.rules
(tests/firestore_rules/rules.test.mjs), never a default, and the worker
checks it on its interval — not rounded to five.

The 429 pause (monitor/ratelimit.py): on 14 Dec 2026 BookMyShow rate-limited
the worker and every monitor kept asking, three attempts per read, so the
refusal was renewed. Now a 429 stops that read at once and pauses every
BookMyShow request in every worker until the pause ends: the server's
Retry-After when valid, otherwise a bounded backoff.

No test here reaches BookMyShow, Gmail or production: the worker runs over
the in-memory Firestore fake and BookMyShow over queued fake responses.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from config.timezone import now_ist
from monitor import checker, policy, ratelimit
from monitor import state as state_mod
from monitor.checker import run_once
from monitor.models import Availability, Monitor, MonitorStatus
from monitor.state import DUE_TOLERANCE_SECONDS, MonitorState, due_tolerance
from monitor.ratelimit import parse_retry_after
from platforms.base import PlatformBlocked, PlatformError
from tests.conftest import FakeResponse
from tests.test_admin_only_creation import MEMBER, _monitor, as_account  # noqa: F401 - fixture
from tests.test_worker_reads import firestore_worker  # noqa: F401 - fixture
from tests.test_worker_resilience import _bookable, _monitor as _worker_monitor, live  # noqa: F401
from ui import flow

ADMIN = "uid-admin"
RATE_LIMITED = "Could not reach BookMyShow after 1 attempt — HTTP 429 (rate limited)."


def _owners(*, admin: bool):
    """A worker identity resolver: every owner verified, admin or not."""
    return lambda uids: {u: policy.OwnerIdentity(email=f"{u}@example.com", email_verified=True,
                                                 admin=admin) for u in uids}


def _stored_interval(monitor_id: str) -> int:
    state_mod.invalidate_cache()
    return next(m for m in state_mod.load_monitors() if m.id == monitor_id).interval_minutes


# ══════════════════════════════════════════════════════════════════════════
# A · Who may hold two minutes
# ══════════════════════════════════════════════════════════════════════════
def test_1_an_admin_can_select_and_save_two_minutes(as_account):
    assert 2 in flow.ADMIN_INTERVALS and 2 in policy.ADMIN_INTERVALS
    assert policy.interval_allowed(2, admin=True)
    as_account(ADMIN, admin=True)
    monitor = _monitor(ADMIN)
    monitor.interval_minutes = 2
    state_mod.upsert_monitor(monitor, mirror=False)
    assert _stored_interval(monitor.id) == 2                    # stored as 2, never rounded to 5


def test_2_a_member_is_not_offered_and_cannot_save_two_minutes(as_account):
    assert 2 not in flow.INTERVALS and 2 not in policy.MEMBER_INTERVALS
    assert not policy.interval_allowed(2, admin=False)
    # A member's own existing monitor (created for them with the admin claim)…
    as_account(MEMBER, admin=True)
    monitor = _monitor(MEMBER)
    state_mod.upsert_monitor(monitor, mirror=False)
    as_account(MEMBER, admin=False)
    # …cannot be moved to two minutes through the app's write path.
    monitor.interval_minutes = 2
    with pytest.raises(ValueError, match="Only the admin account may use a 2-minute interval"):
        state_mod.upsert_monitor(monitor, mirror=False)
    as_account(MEMBER, admin=True)
    assert _stored_interval(monitor.id) == 10                   # nothing was written


@pytest.mark.parametrize("minutes", [2, 5])
def test_3_a_forged_admin_only_interval_is_refused_on_every_path(as_account, minutes):
    """A hand-made value — not from the picker — is refused at the write
    boundary for a member, and if such a document existed anyway the
    worker checks it at a member's pace, never two minutes."""
    as_account(MEMBER, admin=True)
    monitor = _monitor(MEMBER)
    state_mod.upsert_monitor(monitor, mirror=False)
    as_account(MEMBER, admin=False)
    forged = Monitor.from_dict({**monitor.to_dict(), "interval_minutes": minutes})
    with pytest.raises(ValueError, match="admin account"):
        state_mod.upsert_monitor(forged, mirror=False)
    # The worker's own screen, for a document written some other way.
    doc = Monitor.from_dict({**monitor.to_dict(), "interval_minutes": minutes})
    screened = policy.screen([doc], at=now_ist(), resolver=_owners(admin=False))
    assert [m.interval_minutes for m in screened.eligible] == [10]


@pytest.mark.parametrize("minutes", [0, 1, 3, 4, 7, 60, -2])
def test_3b_values_the_app_does_not_offer_are_refused_even_for_the_admin(as_account, minutes):
    as_account(ADMIN, admin=True)
    monitor = _monitor(ADMIN)
    monitor.interval_minutes = minutes
    with pytest.raises(policy.MonitorNotAllowed):
        state_mod.upsert_monitor(monitor, mirror=False)


def test_4_every_existing_interval_still_saves_for_who_had_it(as_account):
    as_account(ADMIN, admin=True)
    for minutes in (5, 10, 15, 30):
        monitor = _monitor(ADMIN, title=f"Film {minutes}")
        monitor.interval_minutes = minutes
        state_mod.upsert_monitor(monitor, mirror=False)
        assert _stored_interval(monitor.id) == minutes
    assert policy.MEMBER_INTERVALS == (10, 15, 30)
    assert flow.INTERVALS == [10, 15, 30]
    assert [m for m in flow.ADMIN_INTERVALS if m != 2] == [5, 10, 15, 30]
    for minutes in (10, 15, 30):
        assert policy.interval_allowed(minutes, admin=False)


def test_5_existing_monitors_keep_their_stored_interval(as_account):
    as_account(ADMIN, admin=True)
    ids = {}
    for minutes in (5, 10, 15, 30):
        monitor = _monitor(ADMIN, title=f"Old {minutes}")
        monitor.interval_minutes = minutes
        state_mod.upsert_monitor(monitor, mirror=False)
        ids[monitor.id] = minutes
    state_mod.invalidate_cache()
    assert {m.id: m.interval_minutes for m in state_mod.load_monitors()} == ids
    # …and the worker's screen leaves an admin's intervals as they are.
    screened = policy.screen(state_mod.load_monitors(), at=now_ist(), resolver=_owners(admin=True))
    assert {m.id: m.interval_minutes for m in screened.eligible} == ids


def test_6_the_default_interval_is_unchanged():
    assert Monitor.__dataclass_fields__["interval_minutes"].default == 10
    raw = _monitor(ADMIN).to_dict()
    raw.pop("interval_minutes")
    assert Monitor.from_dict(raw).interval_minutes == 10
    from config.store import DEFAULTS
    assert DEFAULTS["settings.json"]["default_interval"] == 10
    import inspect
    assert 'st.session_state.get("interval", 10)' in inspect.getsource(flow.step_monitoring)


# ══════════════════════════════════════════════════════════════════════════
# C · The worker honours two minutes — no more, no less
# ══════════════════════════════════════════════════════════════════════════
def _two_minute(live):
    monitor = _worker_monitor("ET2", live.now, interval=2)
    return live.seed(monitor, checked=False)


def test_7_the_worker_checks_a_two_minute_monitor_every_two_minutes(live):
    m = _two_minute(live)
    counts = []
    for seconds in range(0, 10 * 60 + 1, 30):                  # a pass every 30 s for 10 minutes
        run_once(at=live.now + timedelta(seconds=seconds), notifier=live.notify)
        counts.append(live.stored(m).check_count)
    # Checked at 0, 2, 4, 6, 8 and 10 minutes: six checks, never more.
    assert counts[-1] == 6
    assert [counts[i] for i in range(0, 21, 4)] == [1, 2, 3, 4, 5, 6]
    assert counts[1] == counts[2] == counts[3] == 1            # 30, 60, 90 s: not due


def test_7b_two_minutes_is_not_rounded_to_five_and_early_runs_are_bounded(live):
    m = _two_minute(live)
    run_once(at=live.now, notifier=live.notify)
    run_once(at=live.now + timedelta(seconds=100), notifier=live.notify)   # 20 s early: too early
    assert live.stored(m).check_count == 1
    run_once(at=live.now + timedelta(seconds=110), notifier=live.notify)   # within 12 s: due
    assert live.stored(m).check_count == 2
    assert live.stored(m).next_check_at(2) is not None
    # The tolerance is unchanged for every interval the app had.
    assert due_tolerance(2) == 12
    assert [due_tolerance(m) for m in (5, 10, 15, 30)] == [DUE_TOLERANCE_SECONDS] * 4 == [30] * 4


def test_7c_the_worker_sleeps_exactly_to_the_two_minute_mark(live):
    from monitor.worker import seconds_until_next_due

    m = _two_minute(live)
    report = run_once(at=live.now, notifier=live.notify)
    checked_at = live.stored(m).last_check_at
    assert seconds_until_next_due(checked_at + timedelta(seconds=10), 30,
                                  monitors=report.monitors, state=report.state) == 30.0
    wait = seconds_until_next_due(checked_at + timedelta(seconds=95), 30,
                                  monitors=report.monitors, state=report.state)
    assert wait == pytest.approx(25.0)                          # wakes on 120 s, not before


def test_8_restarts_and_overlapping_runs_do_not_add_checks(live):
    m = _two_minute(live)
    run_once(at=live.now, notifier=live.notify)
    # A new segment (a fresh process) starts 40 s later: nothing is due.
    ratelimit.reset_memory()
    run_once(at=live.now + timedelta(seconds=40), notifier=live.notify)
    assert live.stored(m).check_count == 1
    # Two runs at the same due moment (a duplicate job, an overlapping
    # worker): one check between them, never two.
    due = live.now + timedelta(minutes=2)
    run_once(at=due, notifier=live.notify)
    run_once(at=due, notifier=live.notify)
    run_once(at=due + timedelta(seconds=5), notifier=live.notify)
    assert live.stored(m).check_count == 2


def test_8b_the_expedited_allu_watch_still_holds_at_two_minutes():
    """Two minutes is the same release-day watch: it keeps the expedited
    discovery and the failure emails that five minutes has."""
    from monitor.discovery import EXPEDITED_WATCH, is_expedited_watch
    from tests.test_expedited_dolby_discovery import watch

    at = now_ist()
    assert is_expedited_watch(watch(at, interval=5))
    assert is_expedited_watch(watch(at, interval=2))
    assert not is_expedited_watch(watch(at, interval=10))
    assert EXPEDITED_WATCH.interval_minutes == 5


# ══════════════════════════════════════════════════════════════════════════
# B · HTTP 429: one shared, bounded pause
# ══════════════════════════════════════════════════════════════════════════
class Script:
    """``checker.fetch_listing`` replaced: answers from a queue, counts reads."""

    def __init__(self, *answers):
        self.answers, self.reads = list(answers), 0

    def __call__(self, movie, date_codes=None, venue_codes=None):
        self.reads += 1
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        return answer(movie) if callable(answer) else answer


def limited(retry_after=None):
    return checker.Listing(error=RATE_LIMITED, rate_limited=True, retry_after=retry_after)


def _shared_doc(live):
    return (live.docs.get("worker_runtime") or {}).get(ratelimit.COOLDOWN_DOC)


def test_9_a_429_starts_a_shared_pause_and_is_never_sold_out(live, monkeypatch):
    m = _two_minute(live)
    script = Script(limited())
    monkeypatch.setattr(checker, "fetch_listing", script)
    report = run_once(at=live.now, notifier=live.notify)
    assert report.rate_limited_until == live.now + ratelimit.BASE_COOLDOWN
    doc = _shared_doc(live)
    assert doc and doc["strikes"] == 1 and "HTTP 429" in doc["reason"]
    ms = live.stored(m)
    assert ms.consecutive_errors == 1 and "HTTP 429" in ms.last_error
    assert all(t.availability is not Availability.SOLD_OUT for t in ms.targets.values())
    assert live.inbox == []


def test_9b_while_paused_no_monitor_reads_bookmyshow_and_all_stay_due(live, monkeypatch):
    a = _two_minute(live)
    b = live.seed(_worker_monitor("ET3", live.now, interval=5), checked=False)
    script = Script(limited(), _bookable)
    monkeypatch.setattr(checker, "fetch_listing", script)
    run_once(at=live.now, notifier=live.notify)                 # the first read meets 429
    assert script.reads == 1                                    # the second monitor was not asked
    for seconds in (30, 60, 90):
        report = run_once(at=live.now + timedelta(seconds=seconds), notifier=live.notify)
        assert report.rate_limited_until is not None
        assert any("BookMyShow paused after HTTP 429" in s for s in report.skipped)
    assert script.reads == 1
    assert live.stored(a).check_count == 1                      # the 429 read itself
    assert b.id not in live.docs.get("monitor_state", {}) or live.stored(b).check_count == 0
    # The pause over, both are checked on the next pass.
    run_once(at=live.now + ratelimit.BASE_COOLDOWN, notifier=live.notify)
    assert script.reads == 3
    assert live.stored(b).check_count == 1 and live.inbox      # and the alert went out


def test_10_a_valid_retry_after_is_respected(live, monkeypatch):
    _two_minute(live)
    monkeypatch.setattr(checker, "fetch_listing", Script(limited(retry_after=600)))
    report = run_once(at=live.now, notifier=live.notify)
    assert report.rate_limited_until == live.now + timedelta(seconds=600)


@pytest.mark.parametrize("asked, pause", [(5, 60), (90, 90), (7200, 1800)])
def test_10b_retry_after_is_bounded_both_ways(asked, pause):
    assert ratelimit.cooldown_for(1, asked)[0] == timedelta(seconds=pause)


@pytest.mark.parametrize("bad", [None, "", "soon", "-5", "0", "Wed, 21 Oct 2015 07:28:00 GMT"])
def test_10c_an_invalid_or_past_retry_after_falls_back_to_backoff(bad):
    assert parse_retry_after(bad) is None
    assert ratelimit.cooldown_for(1, parse_retry_after(bad))[0] == ratelimit.BASE_COOLDOWN


def test_10d_retry_after_as_an_http_date_is_read():
    from datetime import datetime, timezone

    now = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
    assert parse_retry_after("Mon, 14 Dec 2026 10:03:00 GMT", now=now) == 180.0
    assert parse_retry_after("120") == 120.0


def test_11_the_adapter_s_requests_and_429_text_are_unchanged_and_retry_after_is_kept(
        provider_factory, listing_url):
    """The catalogue sync relies on the adapter's exact 429 behaviour: the
    same three attempts and the same text. Only the Retry-After is noted."""
    class Limited(FakeResponse):
        headers = {"Retry-After": "240"}

    provider = provider_factory([Limited(429)] * 3)
    with pytest.raises(PlatformError) as exc:
        provider.resolve(listing_url)
    assert len(provider.session.calls) == 3                     # unchanged
    from monitor.catalogue import rate_limited
    assert rate_limited(exc.value)                              # the catalogue's exact text, unchanged


def test_11a_the_adapter_is_byte_identical_to_main():
    import subprocess
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    changed = subprocess.check_output(["git", "diff", "--name-only", "origin/main", "--", "platforms/"],
                                      cwd=root, encoding="utf-8").split()
    assert changed == []


def test_11b_a_429_read_reaches_the_worker_with_its_retry_after(monkeypatch, provider_factory):
    from monitor.models import MovieRef

    class Limited(FakeResponse):
        headers = {"Retry-After": "300"}

    provider = provider_factory([Limited(429)] * 3)
    monkeypatch.setattr(checker, "get_provider", lambda _platform: provider)
    movie = MovieRef("bookmyshow", "ET00439706", "Doomsday", "HYD", "hyderabad")
    listing = checker.fetch_listing(movie, ["20261217"])
    assert listing.rate_limited and listing.retry_after == 300.0 and not listing.ok
    assert checker._rate_limited(listing)
    # The probe passed every request through unchanged: the adapter's own
    # three attempts, the same URL and parameters each time.
    assert len(provider.session.calls) == 3
    assert len({(c["url"], tuple(sorted(c["params"].items()))) for c in provider.session.calls}) == 1


def test_11c_repeated_429s_back_off_to_a_bounded_pause(live, monkeypatch):
    _two_minute(live)
    script = Script(limited())
    monkeypatch.setattr(checker, "fetch_listing", script)
    at, pauses = live.now, []
    for _ in range(6):
        report = run_once(at=at, notifier=live.notify)
        pause = report.rate_limited_until - at
        pauses.append(int(pause.total_seconds() // 60))
        at = report.rate_limited_until                          # the next read: right at the end
    assert pauses == [2, 4, 8, 15, 15, 15]                      # doubling, capped at 15 min
    assert script.reads == 6                                    # one read per pause, never a storm


def test_11d_a_good_read_after_the_pause_ends_the_episode(live, monkeypatch):
    _two_minute(live)
    monkeypatch.setattr(checker, "fetch_listing", Script(limited(), _bookable, limited()))
    run_once(at=live.now, notifier=live.notify)
    run_once(at=live.now + ratelimit.BASE_COOLDOWN, notifier=live.notify)      # answered
    assert _shared_doc(live)["strikes"] == 0
    later = live.now + ratelimit.BASE_COOLDOWN + timedelta(minutes=2)
    report = run_once(at=later, notifier=live.notify)                         # a new 429
    assert report.rate_limited_until == later + ratelimit.BASE_COOLDOWN       # starts again at 2 min


def test_12_another_worker_cannot_bypass_the_pause(live, monkeypatch):
    m = _two_minute(live)
    script = Script(limited(), _bookable)
    monkeypatch.setattr(checker, "fetch_listing", script)
    run_once(at=live.now, notifier=live.notify)                 # worker A meets 429
    ratelimit.reset_memory()                                    # worker B: a fresh process
    report = run_once(at=live.now + timedelta(seconds=30), force=True, notifier=live.notify)
    assert script.reads == 1 and report.rate_limited_until is not None
    assert live.stored(m).check_count == 1


def test_12b_a_shorter_pause_never_overwrites_a_longer_one(live):
    ratelimit.record(live.now, retry_after=1500)                # worker A: 25 minutes
    ratelimit.reset_memory()                                    # worker B, fresh
    until = ratelimit.record(live.now + timedelta(seconds=5))   # B's own backoff is shorter
    assert until == live.now + timedelta(seconds=1500)
    assert ratelimit.active_until(live.now + timedelta(minutes=20)) is not None


def test_12c_an_unreachable_store_still_pauses_this_worker(live, monkeypatch):
    def broken(*_a, **_k):
        raise RuntimeError("store down")

    monkeypatch.setattr(state_mod, "load_worker_doc", broken)
    monkeypatch.setattr(state_mod, "save_worker_doc", broken)
    until = ratelimit.record(live.now)
    assert ratelimit.active_until(live.now + timedelta(seconds=30)) == until


def test_12d_the_worker_does_not_spin_while_paused(live, monkeypatch):
    from monitor.worker import seconds_until_next_due

    _two_minute(live)
    monkeypatch.setattr(checker, "fetch_listing", Script(limited(retry_after=600)))
    report = run_once(at=live.now, notifier=live.notify)
    wait = seconds_until_next_due(live.now + timedelta(seconds=150), 30, monitors=report.monitors,
                                  state=report.state, paused_until=report.rate_limited_until)
    assert wait == 30.0                                         # the ordinary poll, not a 1 s loop


# ══════════════════════════════════════════════════════════════════════════
# Unchanged paths
# ══════════════════════════════════════════════════════════════════════════
def test_13_a_normal_check_works_and_leaves_no_pause(live):
    m = _two_minute(live)
    report = run_once(at=live.now, notifier=live.notify)
    assert m.id in report.checked and report.rate_limited_until is None
    assert live.inbox == [(m.id, "TICKETS_LIVE")]
    assert _shared_doc(live) is None                            # no write on a normal check


@pytest.mark.parametrize("status, kind, calls", [
    (408, PlatformError, 1),          # unexpected status: fails at once, as before
    (500, PlatformError, 3),          # server error: retried three times, as before
    (403, PlatformBlocked, 1),        # bot check: refused at once, as before
])
def test_14_other_errors_are_handled_exactly_as_before(provider_factory, listing_url, status, kind, calls):
    provider = provider_factory([FakeResponse(status)] * 3)
    with pytest.raises(kind) as exc:
        provider.resolve(listing_url)
    assert "HTTP 429" not in str(exc.value)
    assert len(provider.session.calls) == calls


def test_14b_a_408_does_not_pause_the_worker(live, monkeypatch):
    _two_minute(live)
    monkeypatch.setattr(checker, "fetch_listing",
                        Script(checker.Listing(error="Unexpected HTTP 408 from BookMyShow.")))
    report = run_once(at=live.now, notifier=live.notify)
    assert report.rate_limited_until is None and _shared_doc(live) is None


def test_15_ticket_emails_still_go_through_the_existing_pipeline(live, monkeypatch):
    """No notifier override: the worker's own send_change_email builds the
    message and hands it to send_email (replaced here, so nothing leaves)."""
    import notifications.email as email

    sent = []

    def fake_send(to, subject, html, text, *, before_submit=None, **_k):
        if before_submit:
            before_submit()
        sent.append((to, subject))

    monkeypatch.setattr(email, "send_email", fake_send)
    m = _two_minute(live)
    run_once(at=live.now)
    assert len(sent) == 1 and "TICKETS" in sent[0][1].upper()
    run_once(at=live.now + timedelta(minutes=2))                # still live: no second email
    assert len(sent) == 1 and live.stored(m).check_count == 2


def test_the_monitor_status_stays_running_through_a_pause(live, monkeypatch):
    m = _two_minute(live)
    monkeypatch.setattr(checker, "fetch_listing", Script(limited()))
    run_once(at=live.now, notifier=live.notify)
    state_mod.invalidate_cache()
    stored = next(x for x in state_mod.load_monitors() if x.id == m.id)
    assert stored.status is MonitorStatus.ACTIVE and stored.interval_minutes == 2
    assert isinstance(live.stored(m), MonitorState)


# ══════════════════════════════════════════════════════════════════════════
# The city listing (discovery) shares the pause
# ══════════════════════════════════════════════════════════════════════════
def test_16_while_paused_neither_the_city_listing_nor_showtimes_are_requested(monkeypatch, at):
    from monitor.state import upsert_monitor
    from tests.test_expedited_dolby_discovery import BookMyShow, tick, watch

    bms = BookMyShow(monkeypatch)
    allu = watch(at, interval=2)
    upsert_monitor(allu, mirror=False)
    ratelimit.record(at, retry_after=600)                       # another worker met 429
    ratelimit.reset_memory()                                    # this worker: a fresh process
    report = tick(at + timedelta(minutes=1))
    assert bms.tick_counts() == (0, [])                         # not one BookMyShow request
    assert report.rate_limited_until == at + timedelta(minutes=10)
    tick(at + timedelta(minutes=10))                            # the pause over
    listings, requests = bms.tick_counts()
    assert listings == 1 and requests                           # listed and read again


def test_17_a_429_on_the_city_listing_pauses_the_showtimes_reads_too(monkeypatch, at):
    from monitor.state import upsert_monitor
    from tests.test_expedited_dolby_discovery import BookMyShow, tick, watch

    bms = BookMyShow(monkeypatch)
    bms.listing_error = PlatformError("Could not read the BookMyShow city listing — quickbook: HTTP 429")
    allu = watch(at, interval=2)
    upsert_monitor(allu, mirror=False)
    report = tick(at)
    listings, requests = bms.tick_counts()
    assert listings == 1 and requests == []                     # the showtimes read was held off
    assert report.rate_limited_until == at + ratelimit.BASE_COOLDOWN
    assert any("BookMyShow paused after HTTP 429" in s for s in report.skipped)
