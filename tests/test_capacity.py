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
    assert small.checks_per_hour == 12 and small.watches["m1"].complete_per_hour == 12
    assert of(one(at, 1, every=10)).checks_per_hour == 6
    assert of(one(at, 1, dates=(DAY, NEXT))).checks_per_hour == 24                 # each date is a request
    assert of(one(at, 1, events=6)).others_per_hour > of(one(at, 1, events=1)).others_per_hour > 0
    assert of(one(at, 1), replace(one(at, 1), id="same")).checks_per_hour == 12   # shared
    five = of(*(one(at, i, events=2) for i in range(5)))
    assert not five.sustainable and five.fresh_percent < small.fresh_percent
    assert all(w.minutes == 5 and w.partial_percent > 0 for w in five.watches.values())
    twelve = of(*(one(at, i) for i in range(9)))
    assert twelve.watches["m0"].minutes > 5 and not twelve.watches["m0"].kept     # says so, and changes nothing
    beside = of(one(at, 1), elsewhere_per_hour=66)
    assert not beside.sustainable and beside.wanted_per_hour > capacity.PER_HOUR
    assert of().sustainable and of().watches == {}


def test_an_estimate_changes_no_watch(at):
    watches = [one(at, i, every=2, events=6) for i in range(6)]
    before = [w.to_dict() for w in watches]
    capacity.estimate(watches, at)
    assert [w.to_dict() for w in watches] == before


def test_what_others_take_is_what_is_not_one_s_own(at):
    mine = [one(at, 1)]
    assert capacity.elsewhere(48.0, mine, at) == 36.0 and capacity.elsewhere(6.0, mine, at) == 0.0
    for damaged in (None, "many", -3, True and None):
        assert capacity.elsewhere(damaged, mine, at) == 0.0


@pytest.mark.parametrize("name", ["3 one large film", "7 five watches at 2, 5 and 10"])
def test_it_holds_against_the_worker(make_monitor, monkeypatch, tmp_path, name):
    got = simulate(make_monitor, monkeypatch, tmp_path, days=.25, watches=SCENARIOS[name]["watches"])
    said = got["estimate"]
    assert all(abs(a - b) <= 0.5 for a, b in zip(said["minutes"], got["average_gap"])), got
    assert all(b <= a for a, b in zip(said["longest"], got["longest_gap"])), got
    assert got["requests"] / 6 <= capacity.PER_HOUR and said["sustainable"] == (name[0] == "3")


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
    assert kind == "caption" and "about 24 of the 72" in text and "not a guarantee" in text
    kind, text = note([one(at, i) for i in range(5)], one(at, 7, dates=(DAY, NEXT)))
    assert kind == "warning" and "can still be saved" in text and "estimate" in text
    assert re.search(r"- Film 0: about every (5\.[5-9]|6)", text) and "(now 5)" in text and "No monitor is changed" in text
    kind, text = note([one(at, i, events=2) for i in range(4)], one(at, 5, events=2))
    assert "answered only in part" in text and "up to date" in text


def test_others_watches_slow_one_s_own_in_the_estimate(at):
    alone = capacity.estimate([one(at, i) for i in range(3)], at).watches["m0"]
    beside = capacity.estimate([one(at, i) for i in range(3)], at, elsewhere_per_hour=48).watches["m0"]
    assert alone.minutes == 5 and beside.minutes > 6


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
