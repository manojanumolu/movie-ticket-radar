"""Which watches are supported, which work with limits, which are refused, and
that nothing is saved on a decision that is no longer true. Offline."""

from __future__ import annotations

import threading
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta

import pytest

from config import firestore as fs
from config.timezone import now_ist
from monitor import admission, capacity, reads
from monitor import state as store
from monitor.admission import Verdict
from monitor.changes import apply_outcome
from monitor.models import ANY_FORMAT, CheckOutcome, Monitor, TheatreTarget
from monitor.state import MonitorState
from tests.test_event_reads import ALLU, DAY, NEXT, city, film  # noqa: F401 - a fixture
from tests.test_isolation import cloud  # noqa: F401 - fixture
from ui import flow

LABELS = ("Dolby Cinema 3D", "4DX 3D", "EPIQ", "IMAX 3D", "HDR", "3D")
PARTS = 110


def one(at, i, every=5, events=0, dates=(DAY,), owner="u", **more):
    movie = replace(film((), f"ET0073{i}000"), title=f"Film {i}",
                    variants=tuple((f"ET0073{i}{k + 1:03d}", LABELS[k % 6]) for k in range(events)))
    return Monitor(id=f"m{i}", movie=movie, targets=[ALLU], interval_minutes=every, monitor_until=at + timedelta(days=2),
                   notify_email="w@example.com", owner_uid=owner, date_codes=list(dates), **more)


def judged(at, running, new, **known):
    known = {"catalogue_parts": PARTS, **known}
    return admission.assess(running, new, at, lambda these: capacity.estimate(these, at, **known),
                            name=lambda i: f"Film {i[1:]}")


# ── the three answers ──────────────────────────────────────────────────────
def test_supported(at):
    for running, new in (([], one(at, 1)), ([], one(at, 1, events=6)), ([one(at, 1)], one(at, 2, every=10))):
        seen = judged(at, running, new)
        assert seen.verdict is Verdict.SUPPORTED and seen.allowed and not seen.asks and not seen.why and not seen.harmed
        assert seen.mine.minutes == pytest.approx(new.interval_minutes, rel=0.05)
        # Not the interval passed off as the wait for a whole answer.
        assert seen.mine.whole_minutes > seen.mine.minutes - 0.01 and seen.mine.whole_longest >= 30


def test_a_new_version_is_never_promised_sooner_than_the_half_hour_list(at):
    """The page said 18 minutes; with tickets found the worker took 28."""
    assert judged(at, [], one(at, 1)).new_version >= 35


def test_degraded_needs_a_yes(at):
    seen = judged(at, [one(at, i, events=2) for i in range(4)], one(at, 5, events=6))
    assert seen.verdict is Verdict.DEGRADED and seen.allowed and seen.asks and seen.why


def test_unsupported_is_not_saved_whatever_is_said(at):
    running = [one(at, i, events=6, dates=(DAY, NEXT)) for i in range(6)]
    new = one(at, 7, events=6, dates=(DAY, NEXT))
    seen = judged(at, running, new)
    assert seen.verdict is Verdict.UNSUPPORTED and not seen.allowed
    with pytest.raises(admission.NotAdmitted):
        admission.admit(running, new, seen, seen.key, at)


def test_no_count_of_watches_decides(at):
    """Ten watches of one film cost what one does; four large films do not fit."""
    same = [replace(one(at, 1), id=f"s{i}") for i in range(10)]
    assert judged(at, same, replace(one(at, 1), id="new")).verdict is Verdict.SUPPORTED
    large = [one(at, i, every=2, events=6, dates=(DAY, NEXT)) for i in range(4)]
    assert judged(at, large[:3], large[3]).verdict is Verdict.UNSUPPORTED


def test_one_too_large_for_a_single_check_says_so(at):
    huge = one(at, 1, events=0, dates=[f"202609{d}" for d in range(10, 31)])
    seen = judged(at, [], huge)
    assert seen.verdict is Verdict.UNSUPPORTED and "at once" in seen.why[0]


def test_a_watch_elsewhere_takes_nothing_of_the_limit(at):
    other = one(at, 9)
    other.movie = replace(other.movie, platform="pvr_inox")

    def never(_these):
        raise AssertionError("nothing to estimate")
    assert admission.assess([one(at, 1)], other, at, never).verdict is Verdict.SUPPORTED


# ── careful, not hopeful ───────────────────────────────────────────────────
def estimate_of(partial=0, minutes=5.0, whole=10.0, sync=20.0, new=20.0, later=None, asked=5):
    pace = capacity.WatchPace("m1", asked, minutes, minutes, partial, whole, minutes, partial, (minutes, whole))
    return capacity.Estimate(50, 30, sync, sync, 0, sync if later is None else later, PARTS, 0, (new, new), (5, 9), (), {"m1": pace})


@pytest.mark.parametrize("what, verdict", [
    ({}, Verdict.SUPPORTED),
    # Within the targets by its own numbers, and not with its known error against it.
    ({"partial": 7}, Verdict.DEGRADED), ({"whole": 45}, Verdict.DEGRADED), ({"new": 35}, Verdict.DEGRADED),
    ({"minutes": 5.9}, Verdict.DEGRADED),
    # What the catalogue gets is told, and decides nothing.
    ({"sync": 4.1}, Verdict.SUPPORTED), ({"later": 2}, Verdict.SUPPORTED), ({"sync": .5}, Verdict.SUPPORTED),
    # Refused by its plain numbers only.
    ({"partial": 49}, Verdict.DEGRADED), ({"partial": 51}, Verdict.UNSUPPORTED), ({"minutes": 10}, Verdict.DEGRADED),
    ({"minutes": 10.1}, Verdict.UNSUPPORTED), ({"whole": 186}, Verdict.UNSUPPORTED)])
def test_the_error_of_the_estimate_is_taken_against_the_watch(what, verdict):
    assert admission.judge(estimate_of(**what))[0] is verdict


def test_a_format_no_version_is_named_after_may_be_under_all_of_them(at):
    """"2D" was found under every version, and each check took seven requests
    and not two: called supported, it was checked every six minutes."""
    def of(fmt):
        watches = [one(at, i, events=6 if i == 1 else 1) for i in range(1, 4)]
        for m in watches:
            m.targets = [replace(ALLU, fmt=fmt)]
        return judged(at, watches[1:], watches[0])
    assert of("Dolby Cinema").verdict is Verdict.SUPPORTED
    assert of("2D").verdict is of(ANY_FORMAT).verdict is Verdict.DEGRADED


def test_unanswered_requests_and_others_watches_are_counted_in(at):
    assert judged(at, [], one(at, 1, events=6), fails=0.3).verdict is Verdict.DEGRADED
    pair = [one(at, 1, events=3)], one(at, 2, events=3)
    alone, crowded = judged(at, *pair), judged(at, *pair, elsewhere_per_hour=54)
    assert alone.verdict is Verdict.SUPPORTED and crowded.verdict is not Verdict.SUPPORTED


def test_what_is_not_known_is_not_promised(at):
    def broken(_these):
        raise OSError("the store is down")
    seen = admission.assess([], one(at, 1), at, broken)
    assert seen.verdict is Verdict.DEGRADED and seen.asks and not seen.known and "could not be estimated" in seen.why[0]
    unknown = judged(at, [], one(at, 1), catalogue_parts=None)         # the catalogue's size: not promised either
    assert unknown.verdict is Verdict.SUPPORTED and unknown.fresh is None
    with pytest.raises(admission.NotAdmitted):
        admission.admit([], one(at, 1), None, "", at)


def test_new_versions_change_the_verdict_and_are_read_with_the_app_s_own_resolver(at):
    """The estimate looked a film up anew on the way and never saw a version
    that opened: the page said it would take hours to be read."""
    small = [one(at, i) for i in range(3)]
    grown = [one(at, i, events=6) for i in range(3)] + [one(at, 7, events=6), one(at, 8, events=6)]
    small += [one(at, 7), one(at, 8)]
    small, grown = small[:4], grown[:4]
    assert admission.judge(capacity.estimate(small, at, catalogue_parts=PARTS))[0] is Verdict.SUPPORTED
    assert admission.judge(capacity.estimate(grown, at, catalogue_parts=PARTS))[0] is not Verdict.SUPPORTED
    known = {m.movie.event_code: m.movie for m in small}
    looked_up = capacity.estimate(small, at, catalogue_parts=PARTS, resolve=lambda movie: known[movie.event_code])
    assert looked_up.new_version == capacity.estimate(small, at, catalogue_parts=PARTS).new_version
    assert 0 < looked_up.new_version[1] < 60


def test_dates_that_open_later_are_reckoned_with(at):
    """Not on sale, the second date of four films costs next to nothing. That is
    not what is promised for the day the tickets come."""
    running = [one(at, i, dates=(DAY, NEXT)) for i in range(3)]
    new = one(at, 5, dates=(DAY, NEXT))

    def now(these):
        return capacity.estimate(these, at, catalogue_parts=PARTS, shut=lambda _c, day: day == NEXT)

    def opened(these):
        return capacity.estimate(these, at, catalogue_parts=PARTS)
    hopeful, careful = (admission.assess(running, new, at, now, **k) for k in ({}, {"opened": opened}))
    assert hopeful.verdict is Verdict.SUPPORTED and careful.verdict is Verdict.DEGRADED
    assert careful.why[-1].startswith("once all the show dates are on sale, ") and careful.later != careful.mine
    assert admission.assess([], one(at, 1), at, now, opened=opened).verdict is Verdict.SUPPORTED


# ── the watches that run already ───────────────────────────────────────────
def test_who_would_get_less_is_named_and_asked_about(at):
    running = [one(at, 0, every=2, events=1), one(at, 1, events=2), one(at, 2, events=2)]
    before = [m.to_dict() for m in running]
    new = one(at, 7, events=6)
    seen = judged(at, running, new)
    assert [h.id for h in seen.harmed] == ["m0"] and seen.verdict is Verdict.DEGRADED and seen.asks
    assert all(h.then.minutes > h.now.minutes or h.then.partial > h.now.partial or h.then.whole_longest > h.now.whole_longest
               for h in seen.harmed)
    assert [m.to_dict() for m in running] == before


def test_stopping_one_makes_room_again(at):
    running, new = [one(at, i, events=4) for i in range(4)], one(at, 7, events=4)
    full = judged(at, running, new)
    for m in running[:3]:
        m.stop(at)
    after = judged(at, running, new)
    assert full.verdict is not Verdict.SUPPORTED and after.verdict is Verdict.SUPPORTED
    assert admission.fingerprint(running, at) == admission.fingerprint(running[3:], at)


def test_an_edit_that_asks_for_less_is_never_refused(at):
    running = [one(at, i, every=2, events=6, dates=(DAY, NEXT)) for i in range(5)]
    slower = judged(at, running, replace(running[0], interval_minutes=30))
    assert slower.verdict is Verdict.DEGRADED and slower.allowed
    # Nor called less when it is not.
    assert admission._asks_less(running[0], replace(running[0], date_codes=[DAY]))
    for more in ({"interval_minutes": 1}, {"date_codes": []}, {"date_codes": [DAY, "20261001"]}, {"id": "other"},
                 {"targets": [replace(ALLU, fmt="IMAX")]}):
        assert not admission._asks_less(running[0], replace(running[0], **more))
    running[0].interval_minutes = 30
    assert judged(at, running, replace(running[0], interval_minutes=2)).verdict is Verdict.UNSUPPORTED


def test_what_is_offered_was_tried_and_is_better(at):
    running = [one(at, i) for i in range(3)]
    new = one(at, 7, every=2, dates=(DAY, NEXT))
    before = new.to_dict()
    now = judged(at, running, new)
    offered = admission.alternatives(running, new, lambda m: judged(at, running, m), (2, 5, 10, 15, 30), at=at)
    assert now.verdict is Verdict.DEGRADED and new.to_dict() == before
    assert [(a.change, a.verdict) for a in offered] == [("interval", Verdict.SUPPORTED)]
    # The shortest interval that does, and it holds when it is chosen.
    assert "every 5 minutes instead of 2" in offered[0].text
    assert judged(at, running, replace(new, interval_minutes=5)).verdict is Verdict.SUPPORTED
    others, both = [one(at, i, events=2) for i in range(4)], one(at, 7, events=2, dates=(DAY, NEXT))
    fewer = admission.alternatives(others, both, lambda m: judged(at, others, m), (2, 5), at=at)
    assert [(a.change, a.verdict) for a in fewer] == [("dates", Verdict.SUPPORTED)]
    again = one(at, 1, every=2, events=1)
    again.id = "x"
    shared = admission.alternatives(running, again, lambda m: replace(now, verdict=Verdict.UNSUPPORTED), (30,), at=at,
                                    name=lambda i: "Film 1")
    assert [a.change for a in shared] == ["share"] and "Film 1" in shared[0].text


# ── a decision holds only for what it was made for ─────────────────────────
def test_a_yes_is_a_yes_to_one_thing(at):
    running, new = [one(at, i, events=2) for i in range(4)], one(at, 5, events=6)
    seen = judged(at, running, new)
    with pytest.raises(admission.NotAdmitted, match="confirm first"):
        admission.admit(running, new, seen, "", at)
    admission.admit(running, new, seen, seen.key, at)
    admission.admit([*running, new], new, seen, seen.key, at)                    # itself, once it is saved
    for others, what in ((running[:3], new), ([*running, one(at, 8)], new), (running, replace(new, interval_minutes=2)),
                         (running, replace(new, date_codes=[DAY, NEXT]))):
        with pytest.raises(admission.Changed):
            admission.admit(others, what, seen, seen.key, at)
    assert judged(at, running[:3], new).key != seen.key


def test_versions_found_meanwhile_do_not_make_a_decision_void(at):
    running, new = [one(at, 1)], one(at, 2)
    seen = judged(at, running, new)
    running[0].movie = replace(running[0].movie, variants=(("ET99", "IMAX"),))
    admission.admit(running, new, seen, "", at)


# ── the store ──────────────────────────────────────────────────────────────
def decided(new, *, at=None, running=None):
    """As ``app.gate``: decided for the watches as they are now."""
    at = at or now_ist()
    seen = judged(at, store.load_monitors() if running is None else running, new)
    return lambda stored: admission.admit(stored, new, seen, seen.key, at)


@pytest.fixture(params=["json", "firestore"])
def account(request):
    if request.param == "firestore":
        request.getfixturevalue("cloud").as_user("u")
    return request.param


def test_saved_when_admitted_and_only_then(account):
    at = now_ist()
    new = one(at, 1)
    store.save_admitted(new, decided(new), mirror=False)
    assert [m.id for m in store.load_monitors()] == ["m1"]
    other = one(at, 2)
    stale = decided(other, running=[])                                          # did not know of the first
    with pytest.raises(admission.Changed):
        store.save_admitted(other, stale, mirror=False)
    store.invalidate_cache()
    assert [m.id for m in store.load_monitors()] == ["m1"]


def test_two_at_the_same_moment_are_not_both_saved(account):
    """Two tabs, both decided for an account with nothing running."""
    at = now_ist()
    pair = [one(at, i, events=6) for i in (1, 2)]
    gates = [decided(m, running=[]) for m in pair]
    scope, start, said = store._scope_provider, threading.Barrier(2), []

    def save(monitor, gate):
        start.wait()
        try:
            store.save_admitted(monitor, gate, mirror=False)
            said.append("saved")
        except admission.Changed:
            said.append("changed")
    threads = [threading.Thread(target=save, args=x) for x in zip(pair, gates)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert store._scope_provider is scope and sorted(said) == ["changed", "saved"]
    store.invalidate_cache()
    assert len(store.load_monitors()) == 1


def test_one_saved_by_another_process_in_between_takes_ours_back(cloud, monkeypatch):  # noqa: F811
    cloud.as_user("u")
    at, ours, theirs = now_ist(), one(now_ist(), 1), one(now_ist(), 2)
    real = store.upsert_monitor

    def meanwhile(monitor, **kw):
        cloud.docs.setdefault("monitors", {})[theirs.id] = theirs.to_dict()
        return real(monitor, **kw)
    monkeypatch.setattr(store, "upsert_monitor", meanwhile)
    with pytest.raises(admission.Changed):
        store.save_admitted(ours, decided(ours, at=at), mirror=False)
    assert list(cloud.docs["monitors"]) == [theirs.id]


def test_a_store_that_is_down_saves_nothing_and_says_nothing_was_decided(cloud, monkeypatch):  # noqa: F811
    cloud.as_user("u")
    new = one(now_ist(), 1)
    gate = decided(new)

    def down(*_a, **_k):
        raise fs.FirestoreError("unreachable", 503, "UNAVAILABLE")
    monkeypatch.setattr(store._FirestoreStore, "load_monitors", down)
    with pytest.raises(fs.FirestoreError):
        store.save_admitted(new, gate, mirror=False)
    assert not cloud.docs.get("monitors")


def test_an_interval_is_changed_alone_and_only_on_what_was_seen(account):
    at = now_ist()
    new = one(at, 1, every=5)
    store.save_admitted(new, decided(new), mirror=False)
    before = store.load_monitors()[0].to_dict()
    want = replace(store.load_monitors()[0], interval_minutes=10)
    assert store.change_interval("m1", 10, seen=2, admit=decided(want), mirror=False) == "other"
    assert store.change_interval("gone", 10, seen=5, admit=lambda _s: None, mirror=False) == "missing"
    assert store.load_monitors()[0].to_dict() == before
    assert store.change_interval("m1", 10, seen=5, admit=decided(want), mirror=False) == "changed"
    assert store.load_monitors()[0].to_dict() == {**before, "interval_minutes": 10}

    def refuse(_stored):
        raise admission.NotAdmitted("no")
    with pytest.raises(admission.NotAdmitted):
        store.change_interval("m1", 2, seen=10, admit=refuse, mirror=False)
    asked = []

    def refuse_afterwards(_stored):
        asked.append(1)
        if len(asked) == 2:
            raise admission.Changed()
    with pytest.raises(admission.Changed):
        store.change_interval("m1", 2, seen=10, admit=refuse_afterwards, mirror=False)
    store.invalidate_cache()
    assert store.load_monitors()[0].interval_minutes == 10


def test_one_started_again_is_admitted_like_a_new_one_and_a_running_one_is_not_asked(account):
    at = now_ist()
    new = one(at, 1)
    store.save_admitted(new, decided(new), mirror=False)

    def refuse(_stored):
        raise admission.NotAdmitted("no")
    until = store.load_monitors()[0].monitor_until
    assert store.extend_monitor_by("m1", 1, seen_until=until, mirror=False, admit=refuse).outcome == "extended"
    store.stop_monitor("m1", mirror=False)
    before = store.load_monitors()[0].to_dict()
    with pytest.raises(admission.NotAdmitted):
        store.extend_monitor_by("m1", 1, mirror=False, admit=refuse)
    calls = []

    def second(_stored):
        calls.append(1)
        if len(calls) == 2:
            raise admission.Changed()
    with pytest.raises(admission.Changed):
        store.extend_monitor_by("m1", 1, mirror=False, admit=second)
    store.invalidate_cache()
    assert store.load_monitors()[0].to_dict() == before                          # as it was, to the letter
    assert store.extend_monitor_by("m1", 1, mirror=False, admit=lambda _s: None).outcome == "restarted"


# ── others' watches ────────────────────────────────────────────────────────
def test_the_worker_says_how_much_others_take_and_nothing_else(at):
    mine, theirs = one(at, 1, owner="a"), one(at, 2, events=6, owner="b")
    said = reads.beside([mine, theirs], at)
    assert said["a"] >= 18 and 12 <= said["b"] <= 18 and all(type(n) is int and n % 6 == 0 for n in said.values())
    assert reads.beside([mine], at) == {"a": 0} and reads.beside([], at) == {}
    # The same film and dates: read once for both.
    assert reads.beside([mine, replace(mine, id="z", owner_uid="b")], at) == {"a": 0, "b": 0}
    state = MonitorState()
    apply_outcome(CheckOutcome("m", at, True, [], beside=24), state)
    assert MonitorState.from_dict(state.to_dict()).beside == 24
    assert MonitorState.from_dict({"beside": "x"}).beside is None


# ── what the person reads ──────────────────────────────────────────────────
@pytest.fixture
def page(monkeypatch):
    said = []
    for kind in ("success", "warning", "error"):
        monkeypatch.setattr(flow.st, kind, lambda text, kind=kind: said.append((kind, text)))
    monkeypatch.setattr(flow.st, "checkbox", lambda label, key, value: said.append(("box", key)) or page_tick[0])
    page_tick[0] = False
    return said


page_tick = [False]


def test_the_page_says_all_of_it_in_plain_words(at, page):
    seen = judged(at, [], one(at, 1))
    assert flow.admission_note(seen, {}) is True
    kind, text = page[0]
    assert kind == "success" and "is supported" in text and "not a guarantee" in text and len(page) == 1
    for part in ("A check about every 5 minutes, as set", "A complete answer about every", "answered only in part",
                 "new version of the film", "theatre and showtime lists", "counts on BookMyShow answering as usual",
                 "if they leave no room, this one waits"):
        assert part in text, part
    page.clear()
    running = [one(at, 0, every=2, events=1), one(at, 1, events=2), one(at, 2, events=2)]
    seen = judged(at, running, one(at, 5, events=6))
    titles = {m.id: f"*Film* [{m.id}](http://x)" for m in running}
    assert flow.admission_note(seen, titles) is (False)
    kind, text = page[0]
    assert "Why:" in text and "would get less" in text and "](http" not in text
    if seen.asks:
        assert kind == "warning" and page[1] == ("box", f"admit_{seen.key}")
        page_tick[0] = True
        assert flow.admission_note(seen, titles) is True
    page.clear()
    page_tick[0] = True
    refused = judged(at, [one(at, i, every=2, events=6, dates=(DAY, NEXT)) for i in range(4)], one(at, 8, events=6))
    assert flow.admission_note(refused, {}) is False                                # no box, no way round
    assert [k for k, _ in page] == ["error"] and "can't be saved like this" in page[0][1]
    assert not any(word in page[0][1] for word in ("HTTP", "Traceback", "UNSUPPORTED", "admission"))


def test_an_assessment_asks_nobody_and_changes_nothing(at, monkeypatch):
    import requests

    def no(*_a, **_k):
        raise AssertionError("a request")
    monkeypatch.setattr(requests.Session, "request", no)
    running, new = [one(at, i, events=2) for i in range(3)], one(at, 5, events=2)
    before = deepcopy([m.to_dict() for m in (*running, new)])
    seen = judged(at, running, new)
    admission.alternatives(running, new, lambda m: judged(at, running, m), (10, 15), at=at)
    assert seen.key == judged(at, running, new).key and [m.to_dict() for m in (*running, new)] == before


def test_fewer_formats_are_offered_only_as_a_choice(at):
    new = one(at, 1, every=2, events=6, dates=(DAY, NEXT))
    new.targets = [ALLU, TheatreTarget("ALUC", "Allu", "K", "4DX"), TheatreTarget("ALUC", "Allu", "K", ANY_FORMAT)]
    offered = admission.alternatives([], new, lambda m: judged(at, [one(at, i, events=3) for i in range(2, 5)], m), (5, 10), at=at)
    assert len(new.targets) == 3 and all(a.text for a in offered)


# ── the pages, clicked through ─────────────────────────────────────────────
def pages(page="My Monitors"):
    from tests.test_app import run as open_page

    open_page()
    return open_page(page)


def test_an_interval_is_changed_on_the_page_after_seeing_what_it_means(make_monitor, monkeypatch):
    monkeypatch.setattr(capacity, "estimate", lambda these, at, **_k: replace(
        estimate_of(), watches={m.id: replace(estimate_of(asked=m.interval_minutes, minutes=m.interval_minutes).watches["m1"], id=m.id)
                                for m in these}))
    monitor = make_monitor(interval=10)
    store.upsert_monitor(monitor, mirror=False)
    before = store.load_monitors()[0].to_dict()
    app = pages()
    app.button(key=f"m_int_{monitor.id}").click().run()
    assert app.button(key=f"m_intok_{monitor.id}").disabled                      # nothing chosen yet
    app.radio(key=f"m_intsel_{monitor.id}").set_value(30).run()
    assert any("is supported" in w.value for w in app.success)
    assert store.load_monitors()[0].to_dict() == before                          # choosing is not changing
    app.button(key=f"m_intno_{monitor.id}").click().run()
    assert store.load_monitors()[0].to_dict() == before                          # nor is cancelling
    app.button(key=f"m_int_{monitor.id}").click().run()
    app.radio(key=f"m_intsel_{monitor.id}").set_value(30).run()
    app.button(key=f"m_intok_{monitor.id}").click().run()
    store.invalidate_cache()
    assert not app.exception and store.load_monitors()[0].to_dict() == {**before, "interval_minutes": 30}


@pytest.mark.parametrize("partial, verdict", [(20, "degraded"), (70, "unsupported")])
def test_a_finished_monitor_starts_again_only_after_a_yes_and_never_when_refused(make_monitor, monkeypatch, partial, verdict):
    monkeypatch.setattr(capacity, "estimate", lambda these, at, **_k: replace(
        estimate_of(), watches={m.id: replace(estimate_of(partial=partial).watches["m1"], id=m.id) for m in these if m.is_running(at)}))
    monitor = make_monitor(until=now_ist() - timedelta(minutes=5))
    store.upsert_monitor(monitor, mirror=False)
    app = pages()
    app.button(key=f"m_ext_{monitor.id}").click().run()
    before = store.load_monitors()[0].to_dict()
    boxes = [b for b in app.checkbox if b.key.startswith("admit_")]
    assert app.button(key=f"m_extok_{monitor.id}").disabled and len(boxes) == (verdict == "degraded")
    if verdict == "unsupported":
        assert any("can't be saved like this" in e.value for e in app.error)
        return
    boxes[0].check().run()
    assert not app.button(key=f"m_extok_{monitor.id}").disabled
    [b for b in app.checkbox if b.key.startswith("admit_")][0].uncheck().run()
    assert app.button(key=f"m_extok_{monitor.id}").disabled                       # a yes can be taken back
    app.button(key=f"m_extno_{monitor.id}").click().run()
    store.invalidate_cache()
    assert store.load_monitors()[0].to_dict() == before


# ── the worker goes on meanwhile ───────────────────────────────────────────
def test_a_worker_restarted_while_the_person_decides_changes_nothing_of_it(tmp_path, request, monkeypatch):
    from tests.test_event_reads import DOLBY, run, show, watch

    city = request.getfixturevalue("city")
    running = watch(city)
    run(city, 1, minutes=9)
    new = replace(watch(city, "b", save=False, interval=10), id="b")
    store.invalidate_cache()
    seen = judged(city.clock(), store.load_monitors(), new)
    sent = len(city.sent)

    def kill():
        raise KeyboardInterrupt
    city.shows[DOLBY] = [show()]
    city.todo = [(12, kill)]
    with pytest.raises(KeyboardInterrupt):
        run(city, 1, minutes=9)                                                   # killed in the middle of its run
    run(city, 1, minutes=9)                                                       # and started again
    checked = len(city.sent)
    assert checked > sent
    store.save_admitted(new, lambda stored: admission.admit(stored, new, seen, seen.key, city.clock()), mirror=False)
    assert len(city.sent) == checked                                              # deciding and saving asked for nothing
    assert {m.id for m in store.load_monitors()} == {running.id, "b"}
    run(city, 1, minutes=14)
    assert load_checks("a") > 0 and load_checks("b") > 0 and city.over == []
    store.stop_monitor("a", mirror=False)
    third = replace(new, id="c")
    with pytest.raises(admission.Changed):
        store.save_admitted(third, lambda stored: admission.admit(stored, third, seen, seen.key, city.clock()), mirror=False)


def load_checks(name):
    return store.load_state()[name].success_count


def test_a_watch_that_fits_itself_is_still_asked_about_when_another_pays_for_it(at):
    def estimate(these):
        alone = estimate_of().watches["m1"]
        slower = replace(alone, id="m1", whole_every=30.0, worst=(5.0, 38.0)) if len(these) > 1 else alone
        return replace(estimate_of(), watches={"m1": slower, **({"m2": replace(alone, id="m2")} if len(these) > 1 else {})})
    seen = admission.assess([one(at, 1)], one(at, 2), at, estimate)
    assert seen.verdict is Verdict.DEGRADED and seen.asks and [h.id for h in seen.harmed] == ["m1"]
    assert "run already" in seen.why[0]


def test_what_others_take_reaches_the_page_s_estimate(make_monitor, monkeypatch):
    asked, real = [], capacity.estimate
    monkeypatch.setattr(capacity, "estimate", lambda these, at, **k: asked.append(k["elsewhere_per_hour"]) or real(these, at, **k))
    monitor = make_monitor()
    store.upsert_monitor(monitor, mirror=False)
    now = now_ist()
    for beside, seen_at, expected in ((24, now, 24), (30, now - timedelta(hours=4), 0)):
        store.save_state({monitor.id: MonitorState(check_count=3, success_count=3, last_check_at=seen_at, last_success_at=seen_at,
                                                   beside=beside)}, mirror=False)
        store.invalidate_cache()
        asked.clear()
        pages()
        assert asked and set(asked) == {expected}


@pytest.mark.parametrize("do", ["start", "restart", "interval"])
def test_another_tab_s_monitor_stops_what_this_page_decided(make_monitor, monkeypatch, do):
    """The page's own copy is minutes old: the store's gate has the last word."""
    import app as page

    said, monitor = [], make_monitor(until=now_ist() + timedelta(hours=-1 if do == "restart" else 5))
    other = replace(make_monitor(), id="other", interval_minutes=2)
    if do != "start":
        store.upsert_monitor(monitor, mirror=False)
    stale = deepcopy(store.load_monitors())
    monkeypatch.setattr(page, "load_monitors", lambda: stale)
    monkeypatch.setattr(page, "flash", lambda kind, text: said.append((kind, text)))
    store.upsert_monitor(other, mirror=False)
    if do == "start":
        with pytest.raises(admission.Changed):
            store.save_admitted(monitor, page.gate(monitor, ""), mirror=False)
    elif do == "restart":
        page.do_extend_monitor(monitor.id, 1, monitor.monitor_until, page.assessed(stale, page.started_again(monitor, 1)).key)
    else:
        want = replace(monitor, interval_minutes=30)
        page.do_change_interval(monitor.id, 30, monitor.interval_minutes, page.assessed(stale, want).key)
    store.invalidate_cache()
    kept = {m.id: m for m in store.load_monitors()}
    assert "other" in kept and (do == "start" or "changed while" in said[0][1])
    assert monitor.id not in kept if do == "start" else kept[monitor.id].to_dict() == monitor.to_dict()


def test_start_goes_through_the_store_s_gate():
    from pathlib import Path

    source = Path("app.py").read_text(encoding="utf-8")
    start = source.split("def start_monitor(")[1].split("\ndef ")[0]
    assert "state_store.save_admitted(monitor, gate(monitor, accepted)" in start
    assert "upsert_monitor(" not in source
