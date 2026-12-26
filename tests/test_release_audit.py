"""What the audit of the whole found (Phase 9). Each test fails on the version
before. Offline."""

from __future__ import annotations

import sys
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from config import publiclog
from config.timezone import now_ist
from monitor import admission, capacity, policy
from monitor import state as store
from monitor.admission import Verdict
from monitor.changes import apply_outcome
from monitor.evidence import Answer, answer
from monitor.models import Availability, CheckOutcome, TargetResult
from monitor.state import PARTLY, MonitorState, Scope
from tests.test_admission import PARTS, estimate_of, one
from tests.test_event_reads import DAY, NEXT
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
    assert "Last seen available" in page and "BOOK ON" not in page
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


def test_the_store_itself_starts_no_monitor_that_was_not_admitted(deployment, monkeypatch):
    at = now_ist()
    new = one(at, 1)
    with pytest.raises(policy.MonitorNotAllowed):
        store.upsert_monitor(new, mirror=False)
    assert not deployment.docs.get("monitors")
    store.save_admitted(new, lambda _stored: None, mirror=False)
    # What asks for no more is saved as before; the page may have changed the cached record itself.
    kept = store.load_monitors()[0]
    kept.clear_problem()
    store.upsert_monitor(kept, mirror=False)
    for more in ({"interval_minutes": 2}, {"date_codes": [DAY, NEXT]}):
        with pytest.raises(policy.MonitorNotAllowed):
            store.upsert_monitor(replace(kept, **more), mirror=False)
    kept.interval_minutes = 2
    with monkeypatch.context() as cached:
        cached.setattr(store, "load_monitors", lambda: [kept])                # the page's own list, changed in place
        with pytest.raises(policy.MonitorNotAllowed):
            store.upsert_monitor(kept, mirror=False)
    store.invalidate_cache()
    store.stop_monitor("m1", mirror=False)
    with pytest.raises(policy.MonitorNotAllowed):
        store.extend_monitor_by("m1", 1, mirror=False)
    store.invalidate_cache()
    assert not store.load_monitors()[0].is_running()
    with pytest.raises(policy.MonitorNotAllowed):
        store.extend_monitor("m1", mirror=False)
    store.invalidate_cache()
    assert store.extend_monitor_by("m1", 1, mirror=False, admit=lambda _s: None).outcome == "restarted"
    assert store.extend_monitor_by("m1", 1, mirror=False).outcome == "extended"        # running: no more than before


def test_a_first_check_that_cannot_start_is_noted_and_nothing_else_is_written(cloud):  # noqa: F811
    """The whole monitor was written again: it undid what was changed in
    between and brought back one deleted in another tab, unasked."""
    cloud.as_user("u")
    at = now_ist()
    new = one(at, 1)
    store.save_admitted(new, lambda _stored: None, mirror=False)
    cloud.docs["monitors"]["m1"]["interval_minutes"] = 30                  # meanwhile, elsewhere
    store.record_first_check_problem("m1", "no worker", mirror=False)
    kept = cloud.docs["monitors"]["m1"]
    assert kept["interval_minutes"] == 30 and kept["problem"]["kind"] == "FIRST_CHECK_NOT_STARTED"
    del cloud.docs["monitors"]["m1"]
    store.record_first_check_problem("m1", "no worker", mirror=False)
    assert not cloud.docs["monitors"]
    page = Path("app.py").read_text(encoding="utf-8")
    assert "upsert_monitor(" not in page and "save_monitors(" not in page


def test_restarting_one_that_is_gone_says_so(cloud):  # noqa: F811
    cloud.as_user("u")
    assert store.extend_monitor_by("0123456789ab", 1, mirror=False).outcome == "missing"


def test_a_longer_interval_is_not_refused_for_a_film_too_large_to_check(at):
    huge = one(at, 1, dates=[f"202609{d}" for d in range(10, 31)])

    def never(_these):
        raise AssertionError("not needed")
    slower = admission.assess([huge], replace(huge, interval_minutes=30), at, never)
    assert slower.verdict is Verdict.DEGRADED and "at once" in slower.why[0]
    assert admission.assess([huge], replace(huge, interval_minutes=2), at, never).verdict is Verdict.UNSUPPORTED


def test_what_was_accepted_with_limits_is_shown_with_them_afterwards(at, monkeypatch):
    """At saving it said "once all the show dates are on sale …"; My Monitors
    then said nothing, as if all were well."""
    import app as page

    watch, said = one(at, 1, dates=(DAY, NEXT)), []
    monkeypatch.setattr(page, "_estimate", lambda these, own, opened=False: estimate_of(partial=30 if opened else 0))
    monkeypatch.setattr(page.st, "warning", said.append)
    page.overload_note([replace(watch, monitor_until=now_ist() + timedelta(days=1))])
    assert len(said) == 1 and "once all the show dates are on sale" in said[0] and "with limits" in said[0]
    seen = admission.assess([], watch, at, lambda _t: estimate_of(), opened=lambda _t: estimate_of(partial=30))
    assert seen.verdict is Verdict.DEGRADED and seen.why[0].split("sale, ")[1].split(" may")[0].startswith("more than 10")


def test_an_expired_monitor_gives_its_room_back(at):
    running = [one(at, i, every=2, events=6, dates=(DAY, NEXT)) for i in range(4)]
    new = one(at, 7)

    def estimate(these, when):
        return capacity.estimate(these, when, catalogue_parts=PARTS)
    assert admission.assess(running, new, at, lambda t: estimate(t, at)).verdict is not Verdict.SUPPORTED
    later = at + timedelta(days=3)
    renewed = replace(new, monitor_until=later + timedelta(days=1))
    before = deepcopy([m.to_dict() for m in running])
    assert admission.assess(running, renewed, later, lambda t: estimate(t, later)).verdict is Verdict.SUPPORTED
    assert [m.to_dict() for m in running] == before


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
