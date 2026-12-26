"""The decision against what the simulated worker then delivers.

Each configuration is judged as the app would when its last watch is saved, and
run for a day through the real worker, sync, gate and adapter
(``test_scheduling_benchmark.simulate``). The same targets are then held
against what was measured, without any allowance for errors.

* false-supported: called supported, and measured outside the targets;
* false-unsupported: refused, and measured as some service.

``BENCHMARK=1 [CONFIGS=30 CFGSEED=99 SEED=5] python -m pytest -q -s
tests/test_admission_benchmark.py`` prints one JSON line for each. On a
revision without ``monitor.admission`` the old rule is printed: everything is
accepted, "too much" is only said.
"""

from __future__ import annotations

import json
import os
import random
import statistics

import pytest

from monitor import capacity
from tests.test_scheduling_benchmark import SCENARIOS, simulate

try:
    from monitor import admission
except ImportError:
    admission = None                                 # the revision before


def _random(n: int, seed: int) -> dict[str, dict]:
    """One to eight watches of any films, screens, intervals and dates."""
    draw, out = random.Random(seed), {}
    for i in range(n):
        out[f"random {seed}.{i}"] = {"watches": [
            (draw.randrange(0, 20), draw.randrange(3), draw.choice([2, 5, 5, 5, 5, 10, 10, 15, 30]), draw.randrange(2),
             draw.choice([1, 1, 1, 2, 3])) for _ in range(draw.choice([1, 2, 2, 3, 3, 4, 4, 5, 6, 7, 8]))]}
    return out


THREE = [(6, 0, 5, 0, 1), (3, 0, 5, 0, 1), (9, 1, 5, 0, 1)]
LARGE = (19, 0, 5, 0, 2)
#: What is asked for beside what runs, and how it ends when each is accepted or not.
ASKED = {
    "14 added to a nearly full set": {"running": THREE, "asked": LARGE},
    "15 the same after one was removed": {"running": THREE[1:2], "asked": LARGE},
    "16 an interval edited from 10 to 2": {"running": [*THREE, (16, 0, 10, 0, 1)], "asked": (16, 0, 2, 0, 1), "replaces": 3},
    "17 two saved at the same time": {"running": THREE[:2], "asked": LARGE, "and": (9, 0, 5, 0, 2)},
}
CONFIGS = {**{n: o for n, o in SCENARIOS.items()},
           "19 three films": {"watches": [(0, 2, 5, 0, 1), (3, 0, 5, 0, 1), (6, 0, 5, 0, 1)]},
           **_random(int(os.environ.get("CONFIGS", "0")), int(os.environ.get("CFGSEED", "99")))}


def outcome(result: dict) -> str:
    """What was measured, held against the declared targets."""
    waits = [x if x >= 0 else 9999 for x in result["longest_without_full_answer"]]
    new = [999 if x is None else x for x in result["new_versions_read_after"]]
    rows = list(zip(result["asked_every"], result["average_gap"], result["partial_of_each"], waits))
    if result["fresh_percent"] < 15 or any(gap > max(2 * asked, 10) or part > 50 or wait > 180 + asked
                                           for asked, gap, part, wait in rows):
        return "unsupported"
    if result["fresh_percent"] < 60 or max(new, default=0) > 45 or any(
            gap > 1.1 * asked + .3 or part > 10 or wait > max(60, 2 * asked) for asked, gap, part, wait in rows):
        return "degraded"
    return "supported"


def judged(monkeypatch):
    """Judge at the moment ``simulate`` asks for an estimate."""
    said, real = {}, capacity.estimate

    def estimate(monitors, at, **known):
        monitors = list(monitors)
        guess = real(monitors, at, **known)
        opened = real(monitors, at, **{**known, "shut": lambda _c, _d: False}) if hasattr(capacity, "Shut") else guess
        pace = [max(w.minutes, o.minutes) for w, o in zip(guess.watches.values(), opened.watches.values())]
        said.update(sustainable=guess.sustainable, minutes=[w.minutes for w in guess.watches.values()], minutes_opened=pace,
                    partial=[w.partial_percent for w in guess.watches.values()],
                    whole=[w.whole_every for w in guess.watches.values()], fresh=guess.fresh_percent(18),
                    new_version=getattr(guess, "new_version", None), noticed=getattr(guess, "noticed", None))
        if admission is not None and monitors:
            seen = admission.assess(monitors[:-1], monitors[-1], at, lambda these: guess if len(these) == len(monitors) else
                                    real(these, at, **known), opened=lambda _these: opened)
            # The whole set is what is judged here, not who gets less.
            alone, _ = admission.judge(guess)
            said.update(verdict=seen.verdict.value, set_alone=alone.value, why=seen.why, harmed=len(seen.harmed))
        return guess
    monkeypatch.setattr(capacity, "estimate", estimate)
    return said


@pytest.mark.skipif(not os.environ.get("BENCHMARK"), reason="the full table: set BENCHMARK=1")
@pytest.mark.parametrize("name", CONFIGS)
def test_decisions(make_monitor, monkeypatch, tmp_path, capsys, name):
    options, said = dict(CONFIGS[name]), judged(monkeypatch)
    result = simulate(make_monitor, monkeypatch, tmp_path, days=1, **options)
    with capsys.disabled():
        print(f"\nDECISION {json.dumps({'name': name, 'said': said, 'measured': outcome(result), **result})}")


@pytest.mark.skipif(not os.environ.get("BENCHMARK"), reason="the full table: set BENCHMARK=1")
@pytest.mark.parametrize("accepted", ["everything", "what fits"])
@pytest.mark.parametrize("name", ASKED)
def test_asked(make_monitor, monkeypatch, tmp_path, capsys, name, accepted):
    """What becomes of the watches that ran already, when everything asked for
    is accepted as before, and when what is not supported is turned down."""
    ask = ASKED[name]
    after = [w for n, w in enumerate(ask["running"]) if n != ask.get("replaces")]
    new = [ask["asked"], *([ask["and"]] if "and" in ask else [])]
    watches = [*after, *new] if accepted == "everything" else (
        [*after, new[0]] if "and" in ask else list(ask["running"]))
    said = judged(monkeypatch)
    result = simulate(make_monitor, monkeypatch, tmp_path, days=1, watches=watches)
    kept = len(after)
    with capsys.disabled():
        print("\nASKED " + json.dumps({
            "name": name, "accepted": accepted, "verdict": said.get("verdict"), "measured": outcome(result),
            **{k: result[k] for k in ("fresh_percent", "in_10", "in_30", "at_once", "wrong_and_confirmed", "missed", "sales")},
            "noticed": result["noticed_mean"], **{k: result[k][:kept] for k in (
                "average_gap", "partial_of_each", "longest_without_full_answer")}}))


def test_what_is_called_supported_is_delivered(make_monitor, monkeypatch, tmp_path):
    said = judged(monkeypatch)
    result = simulate(make_monitor, monkeypatch, tmp_path, days=.6, watches=[(9, 0, 5, 0, 1), (0, 2, 5, 0, 1)])
    assert said["verdict"] == "supported" and statistics.mean(result["average_gap"]) <= 5.2, (said, result)
    assert max(result["partial_of_each"]) <= 10 and result["in_10"] <= 18 and result["in_30"] <= 36


def test_what_is_refused_would_not_have_been_served(make_monitor, monkeypatch, tmp_path):
    said = judged(monkeypatch)
    options = {**SCENARIOS["18 more than there is room for"]}
    result = simulate(make_monitor, monkeypatch, tmp_path, days=.4, **options)
    assert said["verdict"] == "unsupported" and max(result["average_gap"]) > 10, (said, result)
