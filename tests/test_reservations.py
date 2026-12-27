"""Room for everybody's monitors, given out once (``monitor.reservations``).
Two accounts, neither of which can see the other. Offline."""

from __future__ import annotations

import json
import os
import random
import threading
from collections import Counter
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta

import pytest


from monitor import capacity, checker, reservations, watchdog
from monitor import state as store
from monitor.changes import apply_outcome
from monitor.models import Availability, CheckOutcome, TargetResult
from monitor.state import MonitorState, waits_for_room
from tests.test_admission import PARTS, estimate_of, one
from tests.test_event_reads import DAY, DOLBY, MAIN, NEXT, city, run, show, watch  # noqa: F401 - fixture
from ui import components as C
from ui import detail


class Doc:
    """The worker's document in memory, with Firestore's rule: who wrote on an
    old reading is told so by the change being applied again."""

    def __init__(self):
        self.raw, self.reads, self.writes, self.down, self.lock = None, 0, 0, False, threading.Lock()

    def load_worker_doc_strict(self, name):
        assert name == reservations.DOC
        if self.down:
            raise OSError("synthetic")
        self.reads += 1
        return deepcopy(self.raw)

    def update_worker_doc(self, _name, change):
        if self.down:
            raise OSError("synthetic")
        with self.lock:
            new = change(deepcopy(self.raw))
            if new is not None:
                self.raw, self.writes = json.loads(json.dumps(new)), self.writes + 1
            return deepcopy(self.raw)


@pytest.fixture
def parts(monkeypatch):
    monkeypatch.setattr(capacity, "catalogue_parts", lambda: PARTS)


def never(_m):
    return False


def large(at, i, owner, every=5):
    return one(at, i, every=every, events=6, dates=(DAY, NEXT), owner=owner)


# ── two accounts ───────────────────────────────────────────────────────────
def test_two_accounts_cannot_both_take_the_last_room(at, parts):
    """Each was told that there is room, and for each alone there was."""
    mine = [large(at, i, "a") for i in (1, 2)]
    theirs = [large(at, i, "b") for i in (3, 4)]
    for alone in (mine, theirs):
        reservations.reset()
        assert not reservations.decide(alone, never, at, Doc()).waits
    reservations.reset()
    doc = Doc()
    given = reservations.decide([*theirs, *mine], never, at, doc)
    assert given.waits and set(given.waits.values()) == {reservations.NO_ROOM}
    let_in = [m for m in (*mine, *theirs) if m.id in given.let_in]
    after = capacity.estimate(let_in, at, catalogue_parts=PARTS)
    assert let_in and all(reservations._served(p) or p.minutes <= 10 for p in after.watches.values())
    # The same again, by another process: the answer stands, nobody is moved.
    reservations.reset()
    writes = doc.writes
    again = reservations.decide([*mine, *theirs], never, at + timedelta(minutes=1), doc)
    assert again.waits.keys() == given.waits.keys() and doc.writes == writes


def test_what_one_account_has_is_not_worsened_by_another(at, parts):
    """Its owner is never asked, so the other one waits, though it would work."""
    first = [one(at, i, events=2, owner="a") for i in (1, 2, 3)]
    doc = Doc()
    assert not reservations.decide(first, never, at, doc).waits
    before = capacity.estimate(first, at, catalogue_parts=PARTS)
    new = large(at, 4, "b", every=2)
    given = reservations.decide([*first, new], never, at, doc)
    if new.id not in given.waits:
        after = capacity.estimate([*first, new], at, catalogue_parts=PARTS)
        assert all(reservations._served(after.watches[m.id]) or not reservations._served(before.watches[m.id]) for m in first)
    # Its own owner, though, was asked about that and said yes.
    reservations.reset()
    own = replace(new, owner_uid="a")
    assert own.id not in reservations.decide([*first, own], never, at, Doc()).waits or new.id in given.waits


def test_another_account_s_pace_is_worth_more_than_a_start(at, monkeypatch):
    """The whole is only degraded, and its owner took that for its own
    monitors; somebody else's, which are served, would no longer be."""
    monkeypatch.setattr(capacity, "catalogue_parts", lambda: PARTS)

    def estimate(monitors, _at, **_k):
        minutes = 5.0 if len(monitors) < 3 else 7.0
        return replace(estimate_of(), watches={m.id: replace(estimate_of(minutes=minutes).watches["m1"], id=m.id) for m in monitors})
    monkeypatch.setattr(capacity, "estimate", estimate)
    others, new = [one(at, 1, owner="a"), one(at, 2, owner="a")], one(at, 3, owner="b")
    assert reservations.decide([*others, new], never, at, Doc()).waits == {"m3": reservations.NO_ROOM}
    reservations.reset()
    assert not reservations.decide([*others, replace(new, owner_uid="a")], never, at, Doc()).waits


def test_a_dry_run_reserves_and_remembers_nothing(at, parts):
    doc, m = Doc(), one(at, 1)
    assert reservations.decide([m], never, at, doc, write=False).let_in == {"m1"}
    assert doc.raw is None and reservations.remembered([m], at) is None


def test_the_same_film_costs_nothing_more_and_does_not_wait(at, parts):
    full = [large(at, i, "a") for i in range(1, 5)]
    doc = Doc()
    given = reservations.decide(full, never, at, doc)
    in_already = next(m for m in full if m.id in given.let_in)
    same = replace(in_already, id="same", owner_uid="b")
    assert "same" not in reservations.decide([*full, same], never, at, doc).waits


def test_room_comes_back_however_a_monitor_ends(at, parts):
    for end in ("stopped", "deleted", "expired"):
        reservations.reset()
        doc, all_ = Doc(), [large(at, i, "ab"[i % 2]) for i in range(1, 5)]
        waits = reservations.decide(all_, never, at, doc).waits
        assert waits
        gone = [m for m in all_ if m.id not in waits]
        left = [m for m in all_ if m.id in waits]
        if end == "stopped":
            for m in gone:
                m.stop(at)
        if end == "expired":
            for m in gone:
                m.monitor_until = at - timedelta(minutes=1)
        now = left if end == "deleted" else all_
        given = reservations.decide(now, never, at + timedelta(minutes=5), doc, present=[m.id for m in left])
        assert given.let_in and given.let_in <= {m.id for m in left}
        assert set(doc.raw["held"]) == given.let_in


def test_one_that_wants_a_shorter_interval_goes_on_at_the_one_it_has(at, parts):
    doc, some = Doc(), [large(at, i, "ab"[i % 2], every=10) for i in (1, 2, 3)]
    assert not reservations.decide(some, never, at, doc).waits
    faster = [replace(some[0], interval_minutes=2), *some[1:]]
    given = reservations.decide(faster, never, at, doc)
    assert given.at_most == {"m1": 10} and not given.waits and doc.raw["held"]["m1"]["minutes"] == 10
    # Less is given back at once.
    slower = [replace(some[0], interval_minutes=30), *some[1:]]
    assert reservations.decide(slower, never, at, doc) and doc.raw["held"]["m1"]["minutes"] == 30


def test_other_versions_dates_or_screens_under_the_same_id_are_a_new_question(at, parts):
    doc, m = Doc(), one(at, 1)
    reservations.decide([m], never, at, doc)
    huge = replace(m, date_codes=[f"202609{d}" for d in range(10, 31)])
    given = reservations.decide([huge], never, at, doc)      # too large to be read at all: told so elsewhere
    assert not given.waits and not given.let_in
    assert "m1" not in doc.raw["held"]
    grown = replace(m, movie=replace(m.movie, variants=(("ET1", "IMAX"),)))
    reservations.reset()
    doc = Doc()
    reservations.decide([m], never, at, doc)
    assert not reservations.decide([grown], never, at, doc).waits          # BookMyShow's doing, not the owner's


def test_what_ran_before_reservations_were_kept_goes_on(at, parts):
    all_ = [large(at, i, "ab"[i % 2]) for i in range(1, 6)]
    assert not reservations.decide(all_, lambda _m: True, at, Doc()).waits


def test_a_long_pause_takes_nobody_s_place(crowded):
    """Both ran before reservations were kept, and then nothing did for days:
    the first tick puts neither of them out."""
    city = crowded  # noqa: F811
    state = store.load_state()
    b = state.setdefault("b", MonitorState())
    b.last_check_at = city.clock() - timedelta(hours=9)
    store.save_state(state, only=["b"], mirror=False)
    store.worker_store().update_worker_doc(reservations.DOC, lambda _raw: {"held": {}, "waiting": {}})
    store.worker_store()._worker_file(reservations.DOC).unlink()
    city.clock.advance(hours=20)
    run(city, 1, minutes=14)
    assert not [i for i, s in store.load_state().items() if s.held]


# ── failures ───────────────────────────────────────────────────────────────
def test_nobody_new_is_let_in_on_a_document_that_cannot_be_trusted(at, parts):
    old, new = one(at, 1), one(at, 2, owner="b")
    for harm in ("down", "damaged", "no estimate"):
        reservations.reset()
        doc = Doc()
        reservations.decide([old], never, at, doc)
        with pytest.MonkeyPatch.context() as patch:
            if harm == "down":
                doc.down = True
            elif harm == "damaged":
                doc.raw = {"held": {"m1": {"minutes": "x", "bears": 1}}, "waiting": {}}
            else:
                patch.setattr(capacity, "estimate", lambda *_a, **_k: 1 / 0)
            given = reservations.decide([old, new], never, at, doc)
            assert given.waits == {"m2": reservations.UNVERIFIED} and given.let_in == {"m1"}
            # A new process knows only who was checked of late.
            reservations.reset()
            given = reservations.decide([old, new], lambda m: m.id == "m1", at, doc)
            assert "m2" in given.waits and "m1" not in given.waits
        if harm != "damaged":
            doc.down = False
            assert not reservations.decide([old, new], never, at, doc).waits       # and it is not for ever


def test_a_worker_that_dies_after_writing_leaves_nothing_to_clean_up(at, parts):
    doc, m = Doc(), one(at, 1)
    reservations.decide([m], never, at, doc)
    reservations.reset()                                                            # gone before it checked anything
    assert reservations.decide([m], never, at + timedelta(minutes=5), doc).let_in == {"m1"}
    reservations.reset()
    reservations.decide([], never, at + timedelta(hours=9), doc)                    # deleted meanwhile
    assert doc.raw == {"held": {}, "waiting": {}}


def test_two_workers_at_once_do_not_give_the_same_room_twice(at, parts, monkeypatch):
    """Two workers overlap for a moment at a handover, each with its own new
    monitor in hand. The second writes on an old reading, and decides again."""
    doc = Doc()
    a, b = [large(at, i, "a") for i in (1, 2)], [large(at, i, "b") for i in (3, 4)]
    everybody = [*a, *b]
    met, real = threading.Barrier(2, timeout=60), Doc.load_worker_doc_strict
    first = threading.local()

    def together(self, name):
        raw = real(self, name)
        if not getattr(first, "done", False):
            first.done = True
            met.wait()                                       # both have read the empty document
        return raw
    monkeypatch.setattr(Doc, "load_worker_doc_strict", together)
    out = {}

    def worker(name, running):
        out[name] = reservations._decide(running, never, at, doc, {m.id for m in everybody}, None, 0.0, lambda _c, _d: False, True)

    def tries(name, running):
        for _ in range(3):
            try:
                return worker(name, running)
            except reservations._Changed:
                out[name + " again"] = True
    threads = [threading.Thread(target=tries, args=x) for x in (("a", everybody), ("b", everybody[::-1]))]
    [t.start() for t in threads]
    [t.join(120) for t in threads]
    assert out["a"].let_in == out["b"].let_in == set(doc.raw["held"]) and out["a"].waits
    assert sum(k.endswith("again") for k in out) == 1


def test_a_worker_that_read_the_monitors_earlier_takes_nobody_s_place(at, parts):
    doc, first, later = Doc(), one(at, 1, owner="a"), one(at, 2, owner="b")
    reservations.decide([first], never, at, doc)
    reservations.reset()                                     # the other worker, which does not know the first yet
    given = reservations.decide([later], never, at + timedelta(seconds=20), doc)
    assert given.waits == {"m2": reservations.NEXT} and set(doc.raw["held"]) == {"m1"}
    # It asks again at once, not after ten minutes.
    assert reservations.decide([first, later], never, at + timedelta(seconds=50), doc).let_in == {"m1", "m2"}


# ── whatever comes ─────────────────────────────────────────────────────────
@pytest.mark.parametrize("seed", range(int(os.environ.get("FUZZ", "40"))))
def test_never_more_than_there_is(seed, at, monkeypatch):
    """A plain rule in the planner's place: 72 requests an hour, each check
    takes ``cost``. Monitors come, go and change, workers die, the store
    fails; what is let in never takes more."""
    draw, doc, now = random.Random(seed), Doc(), at
    cost = {i: draw.choice([1, 1, 2, 3, 4]) for i in range(30)}

    def load(monitors):
        return sum(60 / m.interval_minutes * cost[int(m.id[1:])] for m in monitors)

    def estimate(monitors, _at, **_k):
        monitors = [m for m in monitors if m.is_running(_at)]
        slow = 1 if load(monitors) <= 72 else 9
        return replace(estimate_of(), watches={m.id: replace(
            estimate_of(asked=m.interval_minutes, minutes=m.interval_minutes * slow).watches["m1"], id=m.id) for m in monitors})
    monkeypatch.setattr(capacity, "estimate", estimate)
    monkeypatch.setattr(capacity, "catalogue_parts", lambda: PARTS)
    alive, before = {}, frozenset()
    for step in range(60):
        now += timedelta(minutes=draw.choice([1, 5, 11]))
        what = draw.random()
        if what < .45 and len(alive) < 25:
            i = draw.choice([n for n in range(30) if f"m{n}" not in alive])
            alive[f"m{i}"] = replace(one(at, i, every=draw.choice([2, 5, 10, 30]), owner=draw.choice("abc")), created_at=now,
                                     monitor_until=now + timedelta(days=3))
        elif what < .65 and alive:
            alive.pop(draw.choice(sorted(alive)))
        elif what < .8 and alive:
            i = draw.choice(sorted(alive))
            alive[i] = replace(alive[i], interval_minutes=draw.choice([2, 5, 10, 30]))
        if draw.random() < .15:
            reservations.reset()
        doc.down = draw.random() < .15
        held = set((doc.raw or {"held": {}})["held"])
        given = reservations.decide(list(alive.values()), lambda m: m.id in held, now, doc, present=alive)
        checked = [replace(m, interval_minutes=given.at_most.get(i, m.interval_minutes)) for i, m in alive.items()
                   if i not in given.waits]
        if not doc.down:
            assert load(checked) <= 72.001, (seed, step)
            assert {m.id for m in checked} == given.let_in == set(doc.raw["held"]) & set(alive)
        assert {m.id for m in checked} <= held | (set() if doc.down else given.let_in)
        # Nobody that was let in is put out again.
        assert before & set(alive) <= given.let_in, (seed, step)
        before = given.let_in
    doc.down = False
    for i in sorted(alive)[2:]:
        alive.pop(i)
    alive = {i: replace(m, interval_minutes=30) for i, m in alive.items()}
    assert not reservations.decide(list(alive.values()), never, now + timedelta(minutes=5), doc, present=alive).waits         # room again: all of them


# ── the worker, the pages, the watchers ────────────────────────────────────
@pytest.fixture
def crowded(city, monkeypatch):  # noqa: F811
    """One account's film runs; another account's comes, and does not fit."""
    monkeypatch.setattr(capacity, "catalogue_parts", lambda: PARTS)
    real = capacity.estimate

    def estimate(monitors, at, **k):
        got = real(monitors, at, **k)
        if len(got.watches) < 2:
            return got
        return replace(got, watches={i: replace(p, minutes=60.0, worst=(60.0, 200.0)) for i, p in got.watches.items()})
    monkeypatch.setattr(capacity, "estimate", estimate)
    watch(city, "a")
    run(city, 1, minutes=9)
    city.shows["ET00710000"] = [show()]
    watch(city, "b", event="ET00710000", names=())
    return city


def test_nothing_is_requested_for_one_that_waits_and_its_owner_is_told(crowded):
    city = crowded  # noqa: F811
    before = Counter(code for _, code, _ in city.asked)
    run(city, 1, minutes=29)
    asked = Counter(code for _, code, _ in city.asked)
    assert asked["ET00710000"] == 0 and asked[DOLBY] - before[DOLBY] >= 5 and not city.mails
    state, now = store.load_state(), city.clock()
    b = next(m for m in store.load_monitors() if m.id == "b")
    assert state["b"].check_count == 0 and waits_for_room(state["b"], now) and not state["a"].held
    assert C.phase_for(b, state["b"], at=now).key == "held" and C.live_target_keys(b, state["b"], now) == []
    page = detail.markup(b, state["b"], at=now)
    assert "WAITING FOR ROOM" in page and "starts by itself" in page
    # Not whose it is, nor what is watched.
    told = json.dumps(state["b"].to_dict()) + page
    assert "uid-a" not in told and "Seven Versions" not in json.dumps(state["b"].to_dict()) and MAIN not in told
    # Nobody checks it on purpose: no alarm for it, and one again when the worker is silent.
    a = next(m for m in store.load_monitors() if m.id == "a")
    assert watchdog._evaluate(b, state["b"], now) == (False, False, False)
    assert watchdog._evaluate(b, state["b"], now + timedelta(hours=1))[:2] == (True, True)
    assert watchdog._evaluate(a, state["a"], now)[0]
    # The other one is stopped: it starts, and finds what it was made for.
    store.stop_monitor("a", mirror=False)
    run(city, 1, minutes=4)
    state = store.load_state()
    assert state["b"].check_count >= 1 and not state["b"].held and [m[1] for m in city.mails] == ["b"]


def test_a_dry_run_and_a_check_asked_for_by_hand_do_not_let_it_in(crowded, monkeypatch):
    city = crowded  # noqa: F811
    run(city, 1, minutes=4)
    doc = store.worker_store().load_worker_doc_strict(reservations.DOC)
    for how in ({"dry_run": True}, {"force": True}, {"force": True, "monitor_id": "b"}):
        reservations.reset()
        report = checker.run_once(at=city.clock(), mirror=False, notifier=lambda *_a: pytest.fail("mail"), **how)
        assert "b" not in report.checked and "b" not in report.failed
    assert store.worker_store().load_worker_doc_strict(reservations.DOC) == doc
    assert all(code != "ET00710000" for _, code, _ in city.asked)


def test_what_it_costs(at, parts):
    """One read every ten minutes, and one write when somebody new comes."""
    doc, some = Doc(), [one(at, i, owner="ab"[i % 2]) for i in range(3)]
    for minute in range(50):
        reservations.decide(some, never, at + timedelta(minutes=minute), doc)
    assert (doc.reads, doc.writes) == (5, 1)
    reservations.reset()
    reservations.decide(some, never, at + timedelta(minutes=51), doc)
    assert (doc.reads, doc.writes) == (6, 1)


def test_the_document_and_the_log_name_nothing(at, parts, capsys):
    doc = Doc()
    reservations.decide([large(at, i, "ab"[i % 2]) for i in range(1, 5)], never, at, doc)
    text = json.dumps(doc.raw) + capsys.readouterr().out
    for private in ("Film", "ALUC", "Dolby", "uid", "w@example.com", DAY, "ET00"):
        assert private not in text, private


def test_an_old_answer_of_one_that_waits_is_not_shown_as_current(make_monitor, at):
    monitor, state = make_monitor(interval=5, until=at + timedelta(days=1)), MonitorState()
    apply_outcome(CheckOutcome("m", at, True, [TargetResult(t.key, "", "", Availability.AVAILABLE) for t in monitor.targets]), state)
    state.held, state.held_at = reservations.NO_ROOM, at + timedelta(minutes=2)
    kept = MonitorState.from_dict(state.to_dict())
    now = at + timedelta(minutes=3)
    assert C.phase_for(monitor, kept, at=now).key == "held" and C.live_target_keys(monitor, kept, now) == []
    assert "BOOK ON" not in detail.markup(monitor, kept, at=now)
