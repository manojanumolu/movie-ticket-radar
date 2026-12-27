"""One day of the whole product, offline: two accounts save, the worker
decides, checks and mails, BookMyShow changes and fails, and the pages say
what is so. The real worker loop, checker, planner, gate and adapter run
against a synthetic BookMyShow; no request and no mail leaves the test."""

from __future__ import annotations

import threading
from dataclasses import replace
from datetime import timedelta

import pytest

from config import publiclog
from monitor import admission, capacity, reservations
from monitor import state as store
from monitor.admission import Verdict
from monitor.models import Availability
from notifications.email import NotificationError
from tests.conftest import FakeResponse
from tests.test_admission import PARTS
from tests.test_reservations import large
from tests.test_answers import page
from tests.test_event_reads import AMB, DAY, DOLBY, NAMES, NEXT, THREE_D, city, run, show, watch  # noqa: F401 - fixture
from ui import components as C
from ui import detail

SMALL = "ET00720000"


@pytest.fixture
def product(city, monkeypatch):  # noqa: F811
    monkeypatch.setattr(capacity, "catalogue_parts", lambda: PARTS)
    city.shows[SMALL] = []
    return city


def card(city, name):  # noqa: F811
    monitor = next(m for m in store.load_monitors() if m.id == name)
    state = store.load_state()[name]
    return C.phase_for(monitor, state, at=city.clock()).key, detail.markup(monitor, state, at=city.clock())


def mails(city, name=None):  # noqa: F811
    return [m for m in city.mails if name in (None, m[1])]


def test_from_two_accounts_to_the_right_mails(product, capsys, monkeypatch):
    monkeypatch.setattr(publiclog, "public", lambda: True)                # as in a run anybody can read
    city = product  # noqa: F811
    city.dates = {code: (DAY,) for code in city.shows}                   # the second date is not on sale yet
    watch(city, "a", dates=(DAY, NEXT))
    watch(city, "b", target=AMB, event=SMALL, names=())
    run(city, 1)
    assert not city.mails and card(city, "a")[0] == card(city, "b")[0] == "not_released"

    # The second date opens, with a show on it; then the other film.
    def date_opens():
        city.dates = {}
        city.shows[DOLBY] = [show(date=NEXT)]
    city.todo = [(60, date_opens), (75, lambda: city.shows.update({SMALL: [show(venue="AMBH", fmt="HDR By Barco")]}))]
    run(city, 1)
    assert [m[1:3] for m in city.mails] == [("a", "TICKETS_LIVE"), ("b", "TICKETS_LIVE")]
    assert city.mails[0][0] <= 60 + 12 and city.mails[1][0] <= 75 + 12
    phase, text = card(city, "a")
    assert phase == "available" and "uid-b" not in text

    # Sold out: said, not mailed. Then some events fail: nothing is claimed that nobody saw.
    city.shows[DOLBY] = [show(date=NEXT, status="0")]
    run(city, 1, minutes=20)
    assert card(city, "a")[0] == "sold_out"
    city.answers = {DOLBY: FakeResponse(500), THREE_D: FakeResponse(500)}
    run(city, 1, minutes=30)
    phase, _ = card(city, "a")
    assert phase not in ("available", "not_released") and len(city.mails) == 2
    city.answers = {}

    # Everything fails, then answers again with tickets back: one mail, once.
    city.answers = {code: FakeResponse(503) for code in city.shows}
    run(city, 1, minutes=30)
    assert card(city, "a")[0] not in ("available", "not_released") and len(city.mails) == 2
    city.answers, city.shows[DOLBY] = {}, [show(date=NEXT)]
    run(city, 1, minutes=30)
    assert len(mails(city, "a")) == 2 and len(mails(city, "b")) == 1
    log = capsys.readouterr().out
    assert not [x for x in ("Seven Versions", "Allu Cinemas", "Dolby", "uid-", "w@example.com", NEXT) if x in log]


def test_a_new_version_is_found_and_a_mail_that_failed_comes_late_and_once(product):
    city, new = product, ("ET00700009", "Dolby Cinema 2D")  # noqa: F811

    class Mails(list):
        fail = 2

        def append(self, mail):
            if self.fail:
                self.fail -= 1
                raise NotificationError("535 synthetic")
            super().append(mail)
    city.mails = Mails()
    watch(city, "a")

    def released():
        city.family, city.shows[new[0]] = (*NAMES, new), [show("1150")]
    city.todo = [(16, released)]
    run(city, 2)
    assert len(city.mails) == 1 and city.mails.fail == 0 and city.mails[0][0] <= 16 + 45 + 15
    assert not [o for t in store.load_state()["a"].targets.values() for o in t.owed_observations()]


def test_two_accounts_save_at_once_and_nobody_running_pays_for_it(product, at, monkeypatch):
    """Each is told that there is room, both are stored, and the worker lets
    in only as many as are served; the rest starts when somebody stops."""
    city = product  # noqa: F811
    wanted = [replace(large(at, i, f"uid-{'ab'[i % 2]}"), date_codes=[DAY]) for i in range(1, 6)]
    for m in wanted:
        city.shows.update({c: [] for c in (m.movie.event_code, *m.movie.variant_codes)})
    alone = capacity.estimate([m for m in wanted if m.owner_uid == "uid-a"], at, catalogue_parts=PARTS)
    assert admission.judge(alone)[0] is not Verdict.UNSUPPORTED
    together = threading.Barrier(2)

    def save(owner):
        together.wait()
        for m in wanted:
            if m.owner_uid == owner:
                store.upsert_monitor(m, mirror=False)
    threads = [threading.Thread(target=save, args=(o,)) for o in ("uid-a", "uid-b")]
    [t.start() for t in threads]
    [t.join() for t in threads]
    monkeypatch.setattr("monitor.checker.with_current_variants", lambda movie: movie)
    monkeypatch.setattr("monitor.discovery.discover", lambda *_a, **_k: type("R", (), {"checked": [], "added": {}, "errors": {}})(),
                        raising=False)
    run(city, 1)
    state = store.load_state()
    waits = {i for i, s in state.items() if s.held}
    assert waits and len(waits) < len(wanted) and all(not state[i].check_count for i in waits)
    served = [m for m in wanted if m.id not in waits]
    assert admission.judge(capacity.estimate(served, at, catalogue_parts=PARTS))[0] is not Verdict.UNSUPPORTED
    for m in served:
        times = sorted({t for t, code, _ in city.asked if code in (m.movie.event_code, *m.movie.variant_codes)})
        assert times and state[m.id].check_count >= 3
    phase, text = card(city, min(waits))
    assert phase == "held" and not [m for m in wanted if m.id not in text and m.movie.title in text and m.id in waits
                                    and m.id != min(waits)]
    # The account that is served stops its monitors: the other's begin, by themselves.
    for m in served:
        store.stop_monitor(m.id, mirror=False)
    run(city, 1, minutes=20)
    state = store.load_state()
    assert any(state[i].check_count for i in waits) and not city.mails


@pytest.mark.parametrize("answer", [401, 403, "challenge"])
def test_a_refusal_ends_it_for_everybody_whatever_starts_next(product, answer):
    city = product  # noqa: F811
    watch(city, "a")
    watch(city, "b", target=AMB, event=SMALL, names=())
    run(city, 1, minutes=9)
    refused = FakeResponse(answer) if isinstance(answer, int) else page("<title>Just a moment...</title>")
    city.answers = {code: refused for code in city.shows}
    run(city, 1, minutes=9)
    asked = len(city.asked)
    city.answers, city.shows[DOLBY] = {}, [show()]                       # it would answer, and with tickets
    reservations.reset()
    run(city, 3)
    assert len(city.asked) == asked and not city.mails
    phase, text = card(city, "a")
    assert phase not in ("available", "not_released", "waiting") and "BOOK ON" not in text


def test_after_a_429_and_a_store_that_fails_checks_go_on_by_themselves(product, monkeypatch):
    city = product  # noqa: F811
    watch(city, "a")
    city.answers = {code: FakeResponse(429) for code in city.shows}
    run(city, 1, minutes=9)
    assert 1 <= len(city.asked) <= 2                                     # one, and one more after the pause
    asked = len(city.asked)
    city.answers, city.shows[DOLBY] = {}, [show()]
    cls, real, down = type(store.worker_store()), type(store.worker_store()).update_worker_doc, [True]

    def update(self, *args):
        if down[0]:
            raise OSError("synthetic: the store does not answer")
        return real(self, *args)
    monkeypatch.setattr(cls, "update_worker_doc", update)
    run(city, 1, minutes=20)
    assert len(city.asked) == asked                                      # no count, no request
    down[0] = False
    run(city, 5)
    assert [m[1:3] for m in city.mails] == [("a", "TICKETS_LIVE")] and card(city, "a")[0] == "available"
    # Its end comes: nothing is asked after it, and nothing is lost.
    before = len(city.asked)
    city.clock.advance(days=3)
    run(city, 1, minutes=9)
    assert len(city.asked) == before and store.load_state()["a"].check_count
    assert any(t.notified_availability is Availability.AVAILABLE for t in store.load_state()["a"].targets.values())
