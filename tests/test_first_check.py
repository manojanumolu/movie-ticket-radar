"""A new monitor's first successful check, and the one mail it owes.

From the booking page to Gmail's "250 OK": the real adapter, checker, change
detection, Firestore client and mail code. Only the three wires are scripted:
BookMyShow's answers, Firestore's documents (with the rules' own checks) and
Gmail's side of the SMTP conversation.
"""

from __future__ import annotations

import email as mime
from datetime import timedelta
from email import policy as mime_policy

import pytest

from monitor import checker
from monitor.checker import run_once
from monitor.models import ANY_FORMAT, TheatreTarget
from monitor.state import MonitorState
from platforms.bookmyshow import BookMyShowProvider
from tests import conftest
from tests.conftest import FakeResponse
from tests.smtp_protocol import install_smtp
from tests.test_booking_page_dates import page
from tests.test_showtimes_page import DOLBY, EVENT, listing, show
from tests.test_worker_reads import OWNER, firestore_worker  # noqa: F401 - the fixture

DAY, NEXT = "20260926", "20260927"
ALLU_DOLBY = TheatreTarget("ALUC", "ALLU Cinemas", "Kokapet", "Dolby Cinema")
AMB = TheatreTarget("AMBH", "AMB Cinemas", "Gachibowli", ANY_FORMAT)
FETCH = checker.fetch_listing                                     # the worker fixture replaces it


def allu(*shows, **kw):
    return listing(*shows, dates=(DAY, NEXT), **kw)


def dolby(status="3", time="07:30 PM", code="1930", **kw):
    return show(time, code, date=kw.pop("date", DAY), status=status, **kw)


def both(*cards):
    """One answer with the theatres of several."""
    first, *rest = cards
    group = first["data"]["showtimeWidgets"][1]["data"][0]["data"]
    for other in rest:
        group += other["data"]["showtimeWidgets"][1]["data"][0]["data"]
    return first


class World:
    def __init__(self, worker, smtp, monkeypatch):
        self.worker, self.smtp, self.monkeypatch = worker, smtp, monkeypatch
        self.docs, self.minute, self.requests = worker.docs, 0, []
        self.answer = allu(dolby())

    def get(self, url, headers=None, params=None, timeout=None):
        self.requests.append(url)
        if callable(self.answer):
            return self.answer(url)
        return FakeResponse(200, text=page((DAY, self.answer)))

    def monitor(self, *targets, categories=(), dates=(DAY,), owner=OWNER, email="w@example.com", interval=10):
        from tests.test_worker_resilience import _monitor

        m = _monitor(EVENT, self.worker.now, interval=interval)
        m.targets, m.date_codes, m.categories = list(targets or (ALLU_DOLBY,)), list(dates), list(categories)
        m.owner_uid, m.notify_email = owner, email
        return self.worker.seed(m, checked=False)

    def tick(self, answer=None, *, force=False, monitor="", after=10):
        """One look of a *new* worker process: nothing is remembered."""
        if answer is not None:
            self.answer = answer
        at = self.worker.now + timedelta(minutes=self.minute)
        self.monkeypatch.setattr(conftest, "SUITE_NOW", at)                # every clock of the application
        self.minute += after
        return run_once(at=at, force=force, monitor_id=monitor)

    def state(self, monitor):
        return MonitorState.from_dict(self.docs["monitor_state"][monitor.id])

    def seen(self, monitor, target=ALLU_DOLBY):
        return self.state(monitor).targets[target.key].availability.value

    @property
    def mail(self):
        """The last message handed to Gmail."""
        raw = self.smtp.message.removesuffix(b"\r\n.\r\n").replace(b"\r\n..", b"\r\n.")
        return mime.message_from_bytes(raw, policy=mime_policy.default)


@pytest.fixture
def world(firestore_worker, monkeypatch):  # noqa: F811 - the imported fixture
    out = World(firestore_worker, install_smtp(monkeypatch, "confirmed"), monkeypatch)
    provider = BookMyShowProvider(session=out, sleeper=lambda _s: None)
    monkeypatch.setattr(checker, "get_provider", lambda slug: provider)
    monkeypatch.setattr(checker, "fetch_listing", FETCH)
    return out


# ── the first check ───────────────────────────────────────────────────────
def test_first_successful_check_already_available_sends_exactly_one_alert(world):
    m = world.monitor()
    assert m.id not in world.docs.get("monitor_state", {})                 # never checked

    report = world.tick(force=True, monitor=m.id)                          # what START MONITORING dispatches

    assert report.checked == [m.id] and report.emails_sent == 1 and not report.email_errors
    st = world.state(m)
    assert (st.check_count, st.success_count) == (1, 1)
    assert st.last_success_at == st.last_check_at == world.worker.now
    target = st.targets[ALLU_DOLBY.key]
    assert target.availability.value == "AVAILABLE" and target.delivery == "sent"
    assert target.time_labels == ["07:30 PM"] or "07:30 PM" in target.time_labels[0]
    # Accepted by Gmail, to the owner's own address, once.
    assert world.smtp.accepted == 1 and world.smtp.commands.count("BODY") == 1
    assert world.mail["To"] == "w@example.com" and world.mail["Subject"].startswith("TICKETS ARE LIVE")

    # The page says the same as the store.
    from ui import components as C
    assert C.phase_for(m, st, at=world.worker.now + timedelta(seconds=30)).key == "available"

    # The same tickets again: checked, counted, not mailed.
    again = world.tick()
    assert again.checked == [m.id] and again.emails_sent == 0
    assert world.state(m).check_count == 2 and world.smtp.accepted == 1


def test_the_mail_says_what_was_found(world):
    world.monitor()
    world.tick(force=True)
    for part in ("plain", "html"):
        text = world.mail.get_body((part,)).get_content()
        for fact in (f"Film {EVENT}", "ALLU Cinemas", "Hyderabad", "Dolby Cinema", "26 Sep 2026", "07:30 PM", "IST",
                     "https://in.bookmyshow.com/"):
            assert fact in text, (part, fact)
        assert "just opened" not in text                                   # nobody saw it closed
        assert "Booking is open" in text


@pytest.mark.parametrize("before", ["0", ""])
def test_tickets_that_open_later_are_mailed_then(world, before):
    """Sold out first, or listed and not on sale: then there are seats."""
    m = world.monitor()
    world.tick(allu(dolby(before)), force=True)
    assert world.smtp.accepted == 0 and world.state(m).check_count == 1
    assert world.seen(m) == ("SOLD_OUT" if before else "NOT_BOOKABLE")
    assert world.tick(allu(dolby())).emails_sent == 1
    assert "just opened" in world.mail.get_body(("plain",)).get_content()
    # Sold out and back once more is news once more.
    assert world.tick(allu(dolby("0"))).emails_sent == 0
    assert world.tick(allu(dolby())).emails_sent == 1 and world.tick().emails_sent == 0


# ── tickets, but not these ────────────────────────────────────────────────
@pytest.mark.parametrize("answer, seen", [
    (allu(dolby(), venue="AMBH", name="AMB Cinemas: Gachibowli"), "THEATRE_NOT_AVAILABLE"),
    (allu(dolby(screen="LASER 4K ATMOS")), "SHOW_NOT_AVAILABLE"),
    (allu(dolby(screen="IMAX")), "SHOW_NOT_AVAILABLE"),
    (allu(dolby(screen="2D")), "SHOW_NOT_AVAILABLE"),
    (allu(dolby(date=NEXT)), None),                                        # another day's answer: no check at all
    (allu(dolby(), event="ET00999999"), "SHOW_NOT_AVAILABLE"),             # the Telugu version, say
], ids=["theatre", "laser-4k", "imax", "plain-2d", "date", "language"])
def test_tickets_for_something_else_send_nothing(world, answer, seen):
    m = world.monitor()
    world.tick(answer, force=True)
    assert world.smtp.connections == 0
    st = world.state(m)
    if seen is None:
        assert st.success_count == 0 and not st.targets and st.last_error
    else:
        assert st.success_count == 1 and world.seen(m) == seen


@pytest.mark.parametrize("wanted, other", [("IMAX", "LASER 4K ATMOS"), ("IMAX", "2D"), ("Dolby Cinema", "DOLBY ATMOS"),
                                           ("Dolby Cinema", "BARCO FLAGSHIP LASER DOLBY ATMOS"), ("4DX", "3D"),
                                           ("4DX", "IMAX"), ("Laser 4K", "IMAX"), ("IMAX", "")])
def test_one_format_never_answers_for_another(world, wanted, other):
    m = world.monitor(TheatreTarget("ALUC", "ALLU Cinemas", "Kokapet", wanted))
    world.tick(allu(dolby(screen=other)), force=True)
    assert world.smtp.connections == 0 and world.state(m).success_count == 1


@pytest.mark.parametrize("fmt, screen", [("Dolby Cinema", "DOLBY CINEMA"), ("IMAX", "IMAX"), ("4DX", "4DX"),
                                         ("Laser 4K Atmos", "LASER 4K ATMOS"), (ANY_FORMAT, "LASER 4K ATMOS"), (ANY_FORMAT, "")])
def test_the_format_watched_is_found(world, fmt, screen):
    world.monitor(TheatreTarget("ALUC", "ALLU Cinemas", "Kokapet", fmt))
    assert world.tick(allu(dolby(screen=screen)), force=True).emails_sent == 1


def test_seats_in_another_section_send_nothing(world):
    """Only Gold Area 2 (``3D GOLD.``) has seats."""
    upper, lower = "@ALUC|Dolby Cinema|0000000003", "@ALUC|Dolby Cinema|0000000005"
    m = world.monitor(categories=[upper])
    world.tick(allu(dolby(cats=DOLBY)), force=True)
    assert world.smtp.connections == 0 and world.seen(m) == "SOLD_OUT"
    world.monitor(categories=[lower])
    assert world.tick().emails_sent == 1 and "ALREADY AVAILABLE" in world.mail["Subject"]


# ── more than one ─────────────────────────────────────────────────────────
def test_several_showtimes_are_one_mail_with_all_of_them(world):
    world.monitor()
    world.tick(allu(dolby(), dolby(time="10:45 PM", code="2245"), dolby("0", time="09:00 AM", code="0900")), force=True)
    text = world.mail.get_body(("plain",)).get_content()
    assert world.smtp.accepted == 1 and "07:30 PM" in text and "10:45 PM" in text and "09:00 AM" not in text


def test_two_theatres_are_each_told_once(world):
    m = world.monitor(ALLU_DOLBY, AMB)
    cards = both(allu(dolby()), allu(dolby("0", screen="HDR BY BARCO"), venue="AMBH", name="AMB Cinemas: Gachibowli"))
    assert world.tick(cards, force=True).emails_sent == 1 and world.seen(m, AMB) == "SOLD_OUT"
    cards = both(allu(dolby()), allu(dolby(screen="HDR BY BARCO"), venue="AMBH", name="AMB Cinemas: Gachibowli"))
    assert world.tick(cards).emails_sent == 1 and "AMB Cinemas" in world.mail["Subject"]
    assert world.tick().emails_sent == 0


def test_two_people_get_their_own_mail_from_one_read(world):
    a = world.monitor()
    b = world.monitor(owner="uid-second", email="second@example.com")
    world.tick(force=True)
    assert len(world.requests) == 1
    assert {world.state(m).check_count for m in (a, b)} == {1}


# ── when the mail does not go out ─────────────────────────────────────────
@pytest.mark.parametrize("trouble", ["connect_failure", "auth_reject", "rcpt_reject", "final_reject"])
def test_a_mail_gmail_did_not_take_is_sent_at_the_next_check(world, trouble):
    m = world.monitor()
    world.smtp.outcome = trouble
    first = world.tick(force=True)
    assert first.emails_sent == 0 and first.email_errors and world.smtp.accepted == 0
    st = world.state(m)
    assert st.success_count == 1 and st.last_email_error                   # the check counts, the mail is owed
    world.smtp.outcome = "confirmed"
    assert world.tick().emails_sent == 1 and world.tick().emails_sent == 0
    assert world.smtp.accepted == 1 and world.state(m).last_email_error == ""


@pytest.mark.parametrize("trouble", ["final_reply_lost", "final_reply_timeout"])
def test_a_mail_gmail_may_have_taken_is_never_sent_twice(world, trouble):
    from notifications import fallback

    told = []
    world.monkeypatch.setattr(fallback, "publish_alert_status", lambda *a, **k: told.append(a) or True)
    m = world.monitor()
    world.smtp.outcome = trouble
    assert world.tick(force=True).emails_sent == 0 and world.smtp.accepted == 1
    world.smtp.outcome = "confirmed"
    assert [world.tick().emails_sent for _ in range(3)] == [0, 0, 0] and world.smtp.accepted == 1
    assert told and world.state(m).check_count == 4                        # and the owner is told another way


class Killed(BaseException):
    """The runner is gone. Nothing after this line runs."""


def test_a_worker_lost_before_the_mail_leaves_it_owed(world):
    """It died before it logged in to Gmail: the next worker sends the mail."""
    m = world.monitor()

    def lost(*_a, **_k):
        raise Killed()
    with world.monkeypatch.context() as patch:
        patch.setattr("notifications.email.send_email", lost)
        with pytest.raises(Killed):
            world.tick(force=True, after=15)
    assert world.smtp.connections == 0 and world.state(m).targets[ALLU_DOLBY.key].delivery == "sending"
    assert world.tick(monitor=m.id, force=True).emails_sent == 1
    assert world.tick().emails_sent == 0 and world.smtp.accepted == 1


def test_a_worker_lost_after_gmail_took_the_mail_never_sends_it_again(world):
    """It died with Gmail's "250 OK" in hand and nothing of it stored."""
    from notifications import email, fallback

    world.monkeypatch.setattr(fallback, "publish_alert_status", lambda *a, **k: True)
    m, real = world.monitor(), email.send_email

    def then_lost(*args, **kw):
        real(*args, **kw)
        raise Killed()
    with world.monkeypatch.context() as patch:
        patch.setattr(email, "send_email", then_lost)
        with pytest.raises(Killed):
            world.tick(force=True, after=15)
    assert world.smtp.accepted == 1 and world.state(m).targets[ALLU_DOLBY.key].delivery == "submitting"
    assert [world.tick().emails_sent for _ in range(3)] == [0, 0, 0] and world.smtp.accepted == 1


def test_two_workers_that_see_the_same_tickets_send_one_mail(world):
    """GitHub runs one at a time. Should a second one run all the same, and
    begin and end while the first is about to send: neither sends what the
    other may be sending, and the mail goes out once."""
    from notifications import email

    m, real, inner = world.monitor(), email.send_email, []

    def meanwhile(*args, **kw):
        if not inner:
            inner.append(run_once(at=world.worker.now, force=True, monitor_id=m.id))
        real(*args, **kw)
    world.monkeypatch.setattr(email, "send_email", meanwhile)
    first = world.tick(force=True, after=15)
    assert first.emails_sent + inner[0].emails_sent == world.smtp.accepted <= 1
    world.tick()
    assert world.smtp.accepted == 1
    assert world.tick().emails_sent == 0 and world.smtp.accepted == 1


# ── the owner changes their mind during the check ─────────────────────────
@pytest.mark.parametrize("change", ["stop", "delete"])
def test_a_monitor_stopped_or_deleted_during_the_check_is_not_mailed(world, change):
    m = world.monitor()
    ready = allu(dolby())

    def during(_url):
        if change == "stop":
            world.worker.app_stops(m.id)
        else:
            world.docs["monitors"].pop(m.id, None)
        return FakeResponse(200, text=page((DAY, ready)))
    report = world.tick(during, force=True, monitor=m.id)
    assert report.emails_sent == 0 and world.smtp.connections == 0
    assert m.id not in world.docs.get("monitor_state", {})                 # nothing written for it, nothing recreated
    assert (m.id in world.docs["monitors"]) is (change == "stop")


# ── an answer that is none ────────────────────────────────────────────────
@pytest.mark.parametrize("text", ["<html><body>Welcome</body></html>", "", "<html><script>window.__INITIAL_STATE__ = {</script>"])
def test_a_page_without_data_is_no_successful_check(world, text):
    m = world.monitor()
    world.tick(lambda _url: FakeResponse(200, text=text or " "), force=True)
    st = world.state(m) if m.id in world.docs.get("monitor_state", {}) else MonitorState()
    assert st.success_count == 0 and st.last_success_at is None and not st.targets and world.smtp.connections == 0


# ── while a worker is running ─────────────────────────────────────────────
@pytest.mark.parametrize("tickets", ["3", "0"])
def test_a_monitor_created_during_a_segment_is_checked_at_the_next_look(world, tickets):
    """The dispatch of START MONITORING waits behind the segment that runs; that
    segment sees the monitor itself, within its half minute."""
    from monitor import worker
    from tests.test_scheduling import Clock

    first = world.monitor()
    world.answer = allu(dolby(tickets))
    clock, new = Clock(world.worker.now), []

    def sleep(seconds):
        clock.sleep(seconds)
        world.monkeypatch.setattr(conftest, "SUITE_NOW", clock())
        if not new and clock() - world.worker.now >= timedelta(minutes=2):
            new.append((world.monitor(owner=OWNER), clock()))
    worker.run_loop(max_minutes=4, poll_seconds=30, use_git=False, chain=False, clock=clock, sleeper=sleep)
    monitor, created = new[0]
    st = world.state(monitor)
    assert st.success_count == 1 and st.last_success_at - created <= timedelta(seconds=30)
    assert world.state(first).check_count == 1                             # not checked early because of it
    assert world.smtp.accepted == (2 if tickets == "3" else 0)


def test_a_new_interval_counts_from_the_next_look(world):
    from monitor import state as store, worker
    from monitor.state import Scope
    from tests.test_isolation import PROJECT
    from tests.test_scheduling import Clock

    m = world.monitor(interval=30)
    world.answer = allu(dolby("0"))
    clock, changed = Clock(world.worker.now), []

    def sleep(seconds):
        clock.sleep(seconds)
        world.monkeypatch.setattr(conftest, "SUITE_NOW", clock())
        if not changed and clock() - world.worker.now >= timedelta(minutes=2):
            store.set_scope_provider(lambda: Scope(PROJECT, OWNER, lambda: f"id.{OWNER}", admin=True))
            try:
                changed.append(store.change_interval(m.id, 5, seen=30, mirror=False))
            finally:
                store.set_scope_provider(None)
    worker.run_loop(max_minutes=12, poll_seconds=30, use_git=False, chain=False, clock=clock, sleeper=sleep)
    assert world.state(m).check_count == 3                                 # at 0, 5 and 10 minutes


@pytest.mark.parametrize("versions, within", [(0, 5), (6, 150)])
def test_the_first_check_after_the_owner_allows_requests_again(world, monkeypatch, versions, within):
    """A refusal is on record and the owner has allowed requests since. One
    probing request goes first; a film with many versions waits out the
    minute that the gate then keeps, and is checked whole."""
    from dataclasses import replace

    from monitor import ratelimit, worker
    from platforms import access
    from tests.test_bookmyshow_rate_limit_gate import seed
    from tests.test_hold_on_the_card import refusal
    from tests.test_scheduling import Clock

    clock = Clock(world.worker.now)
    m = world.monitor()
    if versions:
        m.movie = replace(m.movie, variants=tuple((f"ET0070000{n}", "3D") for n in range(versions)))
        world.docs["monitors"][m.id] = m.to_dict()
    ratelimit.reset_memory()
    ratelimit.install(clock=clock).virtual_sleep = True
    seed(refusal(clock() - timedelta(days=2)))
    real = access.resumed
    monkeypatch.setattr(access, "resumed", lambda refused_at, now=None: real(refused_at, clock()))

    def sleep(seconds):
        clock.sleep(seconds)
        world.monkeypatch.setattr(conftest, "SUITE_NOW", clock())

    def answer(url):
        event = url.split("/buytickets/")[1].split("/")[0]
        return FakeResponse(200, text=page((DAY, allu(dolby(), event=event), {}, "HYD", event)))
    world.answer = answer

    def segment(minutes):
        worker.run_loop(max_minutes=minutes, poll_seconds=30, use_git=False, chain=False, clock=clock, sleeper=sleep,
                        monitor_id=m.id, force=True)
    segment(2)
    assert world.requests == [] and world.smtp.connections == 0            # not before the owner's word
    began = clock()
    monkeypatch.setattr(access, "RESUME_REFUSALS_UNTIL", (began - timedelta(hours=1)).isoformat())
    ratelimit.reset_memory()
    ratelimit.install(clock=clock).virtual_sleep = True
    segment(5)
    st = world.state(m)
    assert world.smtp.accepted == 1 and st.success_count >= 1 and not st.held
    assert (st.targets[ALLU_DOLBY.key].notified_at - began).total_seconds() <= within
