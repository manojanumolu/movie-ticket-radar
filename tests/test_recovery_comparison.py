"""Three collection methods on one synthetic BookMyShow, for
``docs/ARCHITECTURE_RECOVERY_REPORT.md``:

    A  the last version before the per-runner cap (e0f7655)
    B  the per-runner cap (4edb449, PR 52)
    C  this branch

Four 50-minute worker segments through the real loop and adapter; at minute 63
the watched screen appears under an event that never held it. Opt-in, and able
to run in a worktree of A and B (copy this file into its ``tests/``):

    COMPARE=1 python -m pytest -q -s tests/test_recovery_comparison.py

The synthetic BookMyShow never refuses, so bursts are to be read against what
the real one was seen to answer. The sync asks at minutes 17 and 137.
"""

import os
import statistics
from collections import defaultdict
from datetime import timedelta

import pytest

from monitor import checker, discovery, worker
from monitor.models import Monitor, MovieRef, TheatreTarget
from monitor.state import upsert_monitor, worker_store
from platforms.bookmyshow import BookMyShowProvider
from tests.conftest import FakeResponse, build_payload

try:
    from monitor import allowance, ratelimit
except ImportError:                                             # A has neither
    allowance = ratelimit = None

pytestmark = pytest.mark.skipif(not os.environ.get("COMPARE"), reason="a measurement: set COMPARE=1")

SEGMENTS, HANDOVER_S = 4, 35
DAYS = [f"202609{d}" for d in range(26, 31)]
LABELS = ("3D", "Dolby Cinema 3D", "Infinity Vision 3D", "Ms Infvsn 2D", "HDR By Barco", "Ms - Inf Vsn 4DX 3D")
ALLU = TheatreTarget("ALUC", "Allu Cinemas", "Kokapet", "Dolby Cinema")
AMB = TheatreTarget("AMBH", "AMB Cinemas", "Gachibowli", "HDR By Barco")
PLAIN = TheatreTarget("PVRX", "PVR X", "X", "4K ATMOS")
#: (film, has seven events, watched, day, minutes between checks)
SCENARIOS = {
    "one ALLU Dolby, 7 events": [(1, True, ALLU, 0, 5)],
    "one AMB HDR, 7 events": [(1, True, AMB, 0, 5)],
    "one film, 1 event": [(1, False, PLAIN, 0, 5)],
    "two dates, 7 events": [(1, True, ALLU, 0, 5), (1, True, ALLU, 1, 5)],
    "two films, 7 events": [(1, True, ALLU, 0, 5), (2, True, AMB, 0, 5)],
    "7 events and 1 event": [(1, True, ALLU, 0, 5), (2, False, PLAIN, 0, 5)],
    "three films, 7 events": [(1, True, ALLU, 0, 5), (2, True, AMB, 0, 5), (3, True, ALLU, 1, 5)],
    "three dates, 7 events": [(1, True, ALLU, d, 5) for d in range(3)],
    "five films, 1 event": [(k, False, PLAIN, 0, 5) for k in range(1, 6)],
    "five films, 2 with 7 events": [(1, True, ALLU, 0, 5), (2, True, AMB, 0, 5),
                                    *((k, False, PLAIN, k - 3, 5) for k in (3, 4, 5))],
    "five dates, 7 events": [(1, True, ALLU, d, 5) for d in range(5)],
    "five watches of one listing": [(1, True, ALLU, 0, 5)] * 5,
    "every 2, 5 and 10 minutes": [(1, True, ALLU, 0, 2), (2, True, AMB, 0, 5), (3, False, PLAIN, 0, 10)],
}


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, **by):
        self.t += timedelta(**by)


def film(k, many):
    variants = tuple((f"ET007{k}{i:04d}", label) for i, label in enumerate(LABELS, 1)) if many else ()
    return MovieRef(platform="bookmyshow", event_code=f"ET007{k}0000", title=f"Film {k}", region_code="HYD",
                    region_slug="hyderabad", city="Hyderabad", language="English", variants=variants,
                    source_url=f"https://in.bookmyshow.com/movies/hyderabad/f{k}/buytickets/ET007{k}0000")


def show(target, fmt, date, clock="0930", status="3"):
    return {"venue_code": target.venue_code, "venue_name": target.venue_name, "area": "x", "time": "09:30 AM",
            "time_code": clock, "date": date, "fmt": fmt, "status": status,
            "session_id": f"{target.venue_code}{date}{clock}{fmt[:3]}"}


class City:
    def __init__(self, clock):
        self.clock, self.asked, self.synced, self.extra, self.listed = clock, [], [], [], []

    def get(self, _url, headers=None, params=None, timeout=None):
        code, date = params["eventCode"], params["dateCode"]
        self.asked.append(self.clock())
        shows = [show(t, "OTHER", date, "2300", "0") for t in (ALLU, AMB, PLAIN)]
        shows += [s for event, s, since in self.extra
                  if event == code and s["date"] == date and self.clock() >= since]
        return FakeResponse(200, build_payload(shows, bookable_dates=tuple(DAYS), closed_dates=()))


@pytest.mark.parametrize("name", SCENARIOS)
def test_measure(name, monkeypatch, at, tmp_path, capsys):
    clock = Clock(at)
    city, films, wanted = City(clock), {}, SCENARIOS[name]

    class Provider(BookMyShowProvider):
        def list_movies(self, slug="hyderabad"):
            if hasattr(allowance, "take"):
                ratelimit.install().before_request("bookmyshow")
                ratelimit.install().finished("bookmyshow")
            city.listed.append(clock())
            return list(films.values())

    provider = Provider(session=city, sleeper=lambda _s: None)
    for module in (checker, discovery):
        monkeypatch.setattr(module, "get_provider", lambda _p: provider)
    monkeypatch.setattr(checker, "now_ist", clock)
    if hasattr(checker, "_decision_time"):
        monkeypatch.setattr(checker, "_decision_time", lambda t: t)

    checks, real = defaultdict(list), checker._check_one

    def check_one(monitor, listing, state, *args, **kwargs):
        done = real(monitor, listing, state, *args, **kwargs)
        checks[monitor.id].append((clock(), state[monitor.id].consecutive_errors == 0))
        return done

    monkeypatch.setattr(checker, "_check_one", check_one)
    for i, (k, many, target, day, interval) in enumerate(wanted):
        movie = films.setdefault(k, film(k, many))
        upsert_monitor(Monitor(id=f"m{i}", movie=movie, targets=[target], interval_minutes=interval,
                               monitor_until=at + timedelta(days=2), notify_email="w@example.com",
                               owner_uid=f"u{i}", date_codes=[DAYS[day]]), mirror=False)
    k, many, target, day, _ = wanted[0]
    event = films[k].variants[-1][0] if many else films[k].event_code
    city.extra.append((event, show(target, target.fmt, DAYS[day]), at + timedelta(minutes=63)))

    mails, runs, next_sync = [], [], [at + timedelta(minutes=17)]

    def sleep(seconds):
        clock.advance(seconds=seconds)
        if allowance and clock() >= next_sync[0]:
            next_sync[0] += timedelta(minutes=120)
            sent = 0
            take = getattr(allowance, "take", None)
            count = (lambda planned: take(worker_store(), "sync", clock(), planned)) if take else None
            while sent < 18 and not allowance.spend(allowance.SYNC, clock(), *([count] if take else [])):
                sent += 1
            city.synced += [clock()] * sent

    for n in range(SEGMENTS):
        before = len(city.asked) + len(city.synced) + len(city.listed)
        if allowance:
            monkeypatch.setenv(allowance.LEDGER_ENV, str(tmp_path / f"ledger{n}.json"))
            ratelimit.reset_memory()
            ratelimit.install(clock=clock).virtual_sleep = True
        worker.run_loop(max_minutes=50, poll_seconds=30, clock=clock, sleeper=sleep, use_git=False, chain=False,
                        notifier=lambda m, _c: mails.append(round((clock() - at).total_seconds() / 60)))
        if hasattr(allowance, "hand_on"):
            allowance.hand_on(worker_store(), clock())
        runs.append(len(city.asked) + len(city.synced) + len(city.listed) - before)
        sleep(HANDOVER_S)

    gaps = sorted((b - a).total_seconds() / 60 for seen in checks.values()
                  for (a, _), (b, _) in zip(seen, seen[1:]))
    every = [c for seen in checks.values() for c in seen]
    sent = sorted(city.asked + city.synced + city.listed)

    def burst(minutes):
        return max(sum(t <= u < t + timedelta(minutes=minutes) for u in sent) for t in sent)

    with capsys.disabled():
        print(f"\nCOMPARE {name}: checks {len(every)} of about {sum(SEGMENTS * 50.6 / w[4] for w in wanted):.0f}, "
              f"full answers {sum(ok for _, ok in every)}; minutes between checks: median {statistics.median(gaps):.1f}, "
              f"longest {gaps[-1]:.1f}; requests a run {statistics.mean(runs):.0f}, in 10 minutes {burst(10)}, "
              f"in 30 minutes {burst(30)}, a check {len(city.asked) / len(every):.2f}; "
              f"new show at 63 mailed at {mails[0] if mails else None} ({len(mails)} mail(s)); sync {len(city.synced)}, city listings {len(city.listed)}")
