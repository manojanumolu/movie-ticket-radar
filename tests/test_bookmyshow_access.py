"""Until access to BookMyShow is approved (``platforms.access``), nothing is
asked of it, and nothing stored is touched."""

from __future__ import annotations

from datetime import timedelta

import pytest

from monitor import ratelimit, supervisor, watchdog, worker
from monitor.state import load_monitors, load_state, upsert_monitor
from platforms import access
from platforms.base import PlatformRateLimited
from platforms.bookmyshow import BookMyShowProvider


@pytest.fixture(autouse=True)
def switched_off(monkeypatch, fresh_bookmyshow_cooldown):
    monkeypatch.setattr(access, "BOOKMYSHOW_APPROVED", False)


class NoNetwork:
    def get(self, *_a, **_k):
        raise AssertionError("BookMyShow was asked")


def test_it_is_off_in_the_code():
    source = open(access.__file__, encoding="utf-8").read()
    assert "\nBOOKMYSHOW_APPROVED = False\n" in source


def test_the_gate_lets_nothing_through(monkeypatch, make_monitor, at):
    provider = BookMyShowProvider(session=NoNetwork(), sleeper=lambda _s: None)
    movie = make_monitor(until=at + timedelta(days=1), targets=[]).movie
    with pytest.raises(PlatformRateLimited) as held:
        provider.fetch(movie, ["20260926"])
    assert access.PAUSED in str(held.value) and ratelimit.install()._read().until is None    # nothing stored


def test_the_worker_ends_at_once_and_changes_nothing(monkeypatch, make_monitor, at, capsys):
    upsert_monitor(make_monitor(interval=5, until=at + timedelta(days=1)), mirror=False)
    before = [m.id for m in load_monitors()]
    for name in ("preflight", "git_configure", "git_commit_and_push", "worker_store"):
        monkeypatch.setattr(worker, name, lambda *_a, _n=name, **_k: pytest.fail(f"{_n} was called"))
    loop = worker.run_loop(max_minutes=50, poll_seconds=30, clock=lambda: at, use_git=True, chain=True,
                           sleeper=lambda _s: pytest.fail("it waited"))
    assert loop.stopped_reason == "BookMyShow access is not approved" and not loop.ticks
    assert [m.id for m in load_monitors()] == before and not load_state()
    assert "monitors and history are unchanged" in capsys.readouterr().out


@pytest.mark.parametrize("module", [supervisor, watchdog])
def test_the_supervisor_and_the_watchdog_stay_quiet(module, monkeypatch, capsys):
    monkeypatch.setattr("requests.sessions.Session.request", lambda *_a, **_k: pytest.fail("a request was made"))
    assert module.main() == 0
    assert "no checks to watch over" in capsys.readouterr().out


def test_the_page_says_so():
    from tests.test_app import APP, TIMEOUT, AppTest

    app = AppTest.from_file(APP, default_timeout=TIMEOUT).run()
    assert not app.exception and any(access.NOTICE in w.value for w in app.warning)
