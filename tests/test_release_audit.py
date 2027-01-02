"""What the audit of the whole found (Phase 9). Each test fails on the version
before. Offline."""

from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path

import pytest

from config import publiclog
from config.timezone import now_ist
from monitor import state as store
from monitor.changes import apply_outcome
from monitor.evidence import Answer, answer
from monitor.models import Availability, CheckOutcome, Monitor, TargetResult
from monitor.state import PARTLY, MonitorState, Scope
from tests.test_event_reads import ALLU, DAY, film
from tests.test_isolation import PROJECT, cloud  # noqa: F401 - fixture
from ui import components as C
from ui import detail


def outcome(monitor, at, availability, **more):
    return CheckOutcome("m", at, True, [TargetResult(t.key, t.venue_name, t.fmt, availability,
                                                     booking_url="https://in.bookmyshow.com/buytickets/x")
                                        for t in monitor.targets], **more)


# ── on sale means: said by the last check ──────────────────────────────────
@pytest.mark.parametrize("later, phase", [("failed", "error"), ("partial", "partial")])
def test_tickets_the_last_check_could_not_confirm_are_not_shown_as_on_sale(make_monitor, at, later, phase):
    """For twenty minutes of failed checks the card said TICKETS AVAILABLE,
    with a button to book; the evidence below it said "last answer"."""
    monitor, state = make_monitor(interval=5, until=at + timedelta(days=1)), MonitorState()
    apply_outcome(outcome(monitor, at, Availability.AVAILABLE), state)
    assert C.phase_for(monitor, state, at=at).key == "available" and len(C.live_target_keys(monitor, state, at)) == len(monitor.targets)
    now = at + timedelta(minutes=5)
    apply_outcome(CheckOutcome("m", now, False, error=PARTLY if later == "partial" else "HTTP 503", partial=later == "partial"), state)
    assert not any(answer(monitor, state, t.key, now).on_sale_now for t in monitor.targets)
    assert C.phase_for(monitor, state, at=now).key == phase and C.live_target_keys(monitor, state, now) == []
    page = detail.markup(monitor, state, at=now)
    assert "Last seen available" in page and 'class="tr-book' not in page
    # The next good look, and it is on sale again. Nobody is mailed twice for it.
    apply_outcome(outcome(monitor, now + timedelta(minutes=5), Availability.AVAILABLE), state)
    assert C.phase_for(monitor, state, at=now + timedelta(minutes=5)).key == "available"


@pytest.mark.parametrize("availability", [Availability.SOLD_OUT, Availability.NOT_BOOKABLE])
def test_a_screen_that_is_listed_is_not_called_not_seen(make_monitor, at, availability):
    monitor, state = make_monitor(interval=5, until=at + timedelta(days=1)), MonitorState()
    apply_outcome(outcome(monitor, at, availability, rests_on=at - timedelta(minutes=40)), state)
    key = monitor.targets[0].key
    assert answer(monitor, state, key, at).kind is Answer.CACHED
    note = C.answer_note(monitor, state, key, at)
    assert note.startswith("as of ") and "not seen" not in note and "other versions were read since" in note


def test_sold_out_says_since_when_and_what_came_after(make_monitor, at, monkeypatch):
    """"SOLD OUT" stood there alone, however many checks had failed since."""
    monitor, state = make_monitor(interval=5, until=at + timedelta(days=1)), MonitorState()
    apply_outcome(outcome(monitor, at, Availability.SOLD_OUT), state)
    now = at + timedelta(minutes=5)
    apply_outcome(CheckOutcome("m", now, False, error="HTTP 503"), state)
    monkeypatch.setattr(C, "now_ist", lambda: now)
    target = monitor.targets[0]
    assert "the last check failed" in C.target_row_markup(monitor, state, target)
    page = detail.markup(monitor, state, at=now)
    assert "Every seat is taken" in page and "the last check failed" in page


def test_last_seen_available_names_the_check_that_saw_it(make_monitor, at, monkeypatch):
    """Later checks answered for the other screen only; their time was given."""
    monitor, state = make_monitor(interval=5, until=at + timedelta(days=1)), MonitorState()
    target, other = monitor.targets[:2]
    apply_outcome(outcome(monitor, at, Availability.AVAILABLE), state)
    now = at + timedelta(minutes=5)
    apply_outcome(CheckOutcome("m", now, True, [TargetResult(target.key, "", "", Availability.UNKNOWN),
                                                TargetResult(other.key, "", "", Availability.SOLD_OUT)], partial=True), state)
    monkeypatch.setattr(C, "now_ist", lambda: now)
    row = C.target_row_markup(monitor, state, target)
    assert "Not current" in row and f"last seen available {C.fmt_time(at)}" in row


# ── nothing starts without a decision ──────────────────────────────────────
@pytest.fixture
def deployment(cloud):  # noqa: F811
    store.set_scope_provider(lambda: Scope(PROJECT, "u", lambda: "id.u", admin=True, email="w@example.com", deployment=True))
    store.invalidate_cache()
    return cloud


def test_a_first_check_that_cannot_start_is_noted_and_nothing_else_is_written(cloud):  # noqa: F811
    """The whole monitor was written again: it undid what was changed in
    between and brought back one deleted in another tab, unasked."""
    cloud.as_user("u")
    at = now_ist()
    new = Monitor(id="m1", movie=film((), "ET00731000"), targets=[ALLU], interval_minutes=5,
                  monitor_until=at + timedelta(days=2), notify_email="w@example.com", owner_uid="u", date_codes=[DAY])
    store.upsert_monitor(new, mirror=False)
    cloud.docs["monitors"]["m1"]["interval_minutes"] = 30                  # meanwhile, elsewhere
    store.record_first_check_problem("m1", "no worker", mirror=False)
    kept = cloud.docs["monitors"]["m1"]
    assert kept["interval_minutes"] == 30 and kept["problem"]["kind"] == "FIRST_CHECK_NOT_STARTED"
    del cloud.docs["monitors"]["m1"]
    store.record_first_check_problem("m1", "no worker", mirror=False)
    assert not cloud.docs["monitors"]
    page = Path("app.py").read_text(encoding="utf-8")
    assert page.count("upsert_monitor(") == 1 and "save_monitors(" not in page


def test_restarting_one_that_is_gone_says_so(cloud):  # noqa: F811
    cloud.as_user("u")
    assert store.extend_monitor_by("0123456789ab", 1, mirror=False).outcome == "missing"


# ── the public log ─────────────────────────────────────────────────────────
def test_the_worker_does_not_say_which_monitor_it_was_asked_for(capsys, monkeypatch):
    from monitor import worker

    monkeypatch.setattr(worker, "require_worker_backend", lambda **_k: "json")
    worker.preflight(in_actions=False, monitor_id="0a1b2c3d4e5f")
    out = capsys.readouterr().out
    assert "0a1b" not in out and "requested_monitor=true" in out


def test_no_way_of_writing_goes_past_the_names(capsys, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    try:
        publiclog.protect([("film", "Some Film")])
        sys.stdout.writelines(["Some Film\n", "x someone@example.com\n"])
        sys.stderr.writelines(["Some Film\n"])
    finally:
        publiclog.reset()
    got = capsys.readouterr()
    assert "Some Film" not in got.out + got.err and "example.com" not in got.out


def test_the_admin_tool_s_log_says_nothing_of_whose_account_it_was():
    source = Path("tools/grant_admin.py").read_text(encoding="utf-8")
    assert "mask_uid" not in source and "mask_email" not in source
