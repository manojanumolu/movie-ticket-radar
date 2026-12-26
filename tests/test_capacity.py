"""The estimate, against the simulated worker, and what the pages make of it."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import timedelta

import pytest

from monitor import capacity
from monitor.models import Monitor
from tests.test_event_reads import ALLU, DAY, NEXT, film
from tests.test_scheduling_benchmark import SCENARIOS, simulate
from ui import flow

LABELS = ("Dolby Cinema 3D", "4DX 3D", "EPIQ", "IMAX 3D", "HDR", "3D")


def one(at, i, every=5, events=0, dates=(DAY,)):
    movie = replace(film((), f"ET0073{i}000"), title=f"Film {i}",
                    variants=tuple((f"ET0073{i}{k:03d}", LABELS[k]) for k in range(events)))
    return Monitor(id=f"m{i}", movie=movie, targets=[ALLU], interval_minutes=every, monitor_until=at + timedelta(days=2),
                   notify_email="w@example.com", owner_uid="u", date_codes=list(dates))


def test_every_part_of_it_moves_the_right_way(at):
    def of(*watches, **kw):
        return capacity.estimate(watches, at, catalogue_parts=110, **kw)
    small = of(one(at, 1))
    assert small.sustainable and small.watches["m1"].kept and small.watches["m1"].partial_percent == 0
    assert 12 <= small.watches_per_hour <= 25 and small.watches["m1"].complete_per_hour == 12
    assert of(one(at, 1, every=10)).watches_per_hour < small.watches_per_hour
    assert of(one(at, 1, dates=(DAY, NEXT))).watches_per_hour >= small.watches_per_hour + 11      # each date is a request
    assert of(one(at, 1, events=6)).watches_per_hour > small.watches_per_hour + 10
    assert of(one(at, 1), replace(one(at, 1), id="same")).watches_per_hour == small.watches_per_hour      # shared
    assert of(one(at, 1, dates=(DAY,)), replace(one(at, 1, dates=(DAY, NEXT)), id="both")).watches_per_hour <= of(
        one(at, 1, dates=(DAY, NEXT))).watches_per_hour                                          # dates in common
    five = of(*(one(at, i, events=3) for i in range(5)))
    assert five.fresh_percent() < small.fresh_percent() and all(w.minutes == 5 for w in five.watches.values())
    nine = of(*(one(at, i) for i in range(9)))
    assert nine.watches["m0"].minutes > 5 and not nine.watches["m0"].kept and not nine.sustainable
    failing = of(one(at, 1), fails=0.3)
    assert failing.watches["m1"].partial_percent >= 20 and any("not answered" in why for why in failing.unsure)
    assert of().sustainable and of().watches == {} and of(one(at, 1), elsewhere_per_hour=60).unsure


def test_nothing_it_plays_goes_past_the_limits(at):
    for watches in ([one(at, i, events=6) for i in range(9)], [one(at, i, every=2) for i in range(6)]):
        got = capacity.play(watches, at)
        assert got["sent"] <= capacity.PER_HOUR


def test_an_estimate_changes_no_watch(at):
    watches = [one(at, i, every=2, events=6) for i in range(6)]
    before = [w.to_dict() for w in watches]
    capacity.estimate(watches, at)
    assert [w.to_dict() for w in watches] == before


@pytest.mark.parametrize("name", ["3 one large film", "7 five watches at 2, 5 and 10"])
def test_it_holds_against_the_worker(make_monitor, monkeypatch, tmp_path, name):
    got = simulate(make_monitor, monkeypatch, tmp_path, days=.25, watches=SCENARIOS[name]["watches"])
    said = got["estimate"]
    assert all(abs(a - b) <= 0.5 for a, b in zip(said["minutes"], got["average_gap"])), got
    assert abs(said["partial"] - 100 * got["without_full_answer"] / got["checks"]) <= 8, got
    assert got["requests"] / 6 <= capacity.PER_HOUR and said["sustainable"] == (name[0] == "3"), got


def test_the_cost_is_said_before_a_watch_is_saved(at, monkeypatch):
    said = []
    monkeypatch.setattr(flow.st, "warning", lambda text: said.append(("warning", text)))
    monkeypatch.setattr(flow.st, "caption", lambda text: said.append(("caption", text)))
    titles = {f"m{i}": f"Film {i}" for i in range(9)}

    def note(running, new):
        said.clear()
        flow.capacity_note(capacity.estimate(running, at, catalogue_parts=110),
                           capacity.estimate([*running, new], at, catalogue_parts=110), new.id, titles)
        return said[0]
    kind, text = note([], one(at, 0))
    assert kind == "caption" and re.search(r"about \d\d of the 72", text) and "not a guarantee" in text
    kind, text = note([one(at, i) for i in range(5)], one(at, 7, dates=(DAY, NEXT)))
    assert kind == "warning" and "can still be saved" in text and "estimate" in text
    assert re.search(r"- Film 0: about every (5\.[5-9]|6)", text) and "(now 5)" in text and "No monitor is changed" in text
    kind, text = note([one(at, i, events=3) for i in range(5)], one(at, 5, events=3))
    assert "answered only in part" in text and "up to date" in text and "without a whole answer" in text
    kind, text = note([one(at, i, every=2, events=6) for i in range(3)], one(at, 5, dates=[f"202609{d}" for d in range(10, 27)]))
    assert kind == "warning" and ("hardly ever" in text or "Too much" in text)


def test_others_watches_slow_one_s_own_in_the_estimate(at):
    alone = capacity.estimate([one(at, i) for i in range(3)], at).watches["m0"]
    beside = capacity.estimate([one(at, i) for i in range(3)], at, elsewhere_per_hour=48).watches["m0"]
    assert alone.minutes == 5 and beside.minutes > 6


def test_the_page_shows_what_was_read_and_the_interval_really_kept(make_monitor, at):
    from monitor.changes import apply_outcome
    from monitor.models import CheckOutcome
    from monitor.state import MonitorState
    from ui import detail

    monitor, state = make_monitor(interval=2, until=at + timedelta(days=1)), MonitorState()
    for n in range(14):
        apply_outcome(CheckOutcome("m", at + n * timedelta(minutes=3), True, [], coverage=(3, 10, 1), unanswered=0.0), state)
    now = at + timedelta(minutes=40)
    page = detail.markup(monitor, MonitorState.from_dict(state.to_dict()), at=now)
    assert "About every 3 min — set to 2" in page and "3 of 14 version and date listings read" in page
    assert "10 known from earlier checks" in page and "1 not read yet" in page
    apply_outcome(CheckOutcome("m", at + timedelta(hours=9), True, [], coverage=(1, 0, 0)), state)
    assert state.pace == 3.0 and "version and date" not in detail.markup(monitor, state, at=at + timedelta(hours=9))
    for damaged in ({"coverage": [1, -2, 3]}, {"coverage": "x"}, {"pace": "fast"}, {"unanswered": 7}):
        read = MonitorState.from_dict(damaged)
        assert (read.coverage, read.pace, read.unanswered) == (None, 0.0, 0.0)


# ── what became of requests ────────────────────────────────────────────────
from tests.test_event_reads import city, run, watch  # noqa: E402,F401 - a fixture


def test_every_request_is_counted_as_what_it_was(city, tmp_path, monkeypatch):  # noqa: F811
    """Sent is what BookMyShow received; a reused answer is neither that nor a check."""
    from monitor import metrics
    from monitor.state import load_state

    monkeypatch.setenv("TICKETRADAR_ANSWERS", str(tmp_path / "answers"))
    watch(city, "a", dates=(DAY,))
    watch(city, "b", dates=(DAY, NEXT))
    run(city, 1, minutes=21)
    counted = metrics.total()
    assert counted["sent"] == len(city.sent) and counted["reused_by_watches"] >= 5
    assert counted["failed"] == counted["blocked"] == 0 and counted["already_fresh"] > 0
    assert sum(s.check_count for s in load_state().values()) == 10                # five each, however answered
