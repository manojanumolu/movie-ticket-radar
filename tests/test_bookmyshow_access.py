"""Until access to BookMyShow is approved (``platforms.access``), nothing is
asked of it, and nothing stored is touched."""

from __future__ import annotations

import re
from datetime import timedelta
from types import SimpleNamespace

import pytest

from config import store
from config.timezone import now_ist
from monitor import dispatch, ratelimit, supervisor, watchdog, worker
from monitor.state import load_monitors, load_state, upsert_monitor
from platforms import access
from platforms.base import PlatformRateLimited
from platforms.bookmyshow import BookMyShowProvider
from tests.conftest import ALLU_LIVE, NOT_ON_SALE, FakeResponse, build_payload
from tests.test_app import run, seeded, text  # noqa: F401 - a fixture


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


def test_no_page_asks_for_approval_or_claims_live_checks():
    from tests.test_app import APP, TIMEOUT, AppTest

    app = AppTest.from_file(APP, default_timeout=TIMEOUT).run()
    assert not app.exception and not app.warning
    _nothing_unwanted(app)


#: The pages are a ticket monitor's, not an approval form's; and nothing is
#: called live, online or connected that is not.
UNWANTED = re.compile(r"approv|permission|checks are paused|Connected|RADAR ONLINE|24 ?/ ?7|real-?time|MONITORING ACTIVE|"
                      r"Checking for tickets|still being checked", re.I)


def _nothing_unwanted(app):
    shown = [x.value for kind in ("markdown", "caption", "warning", "info", "error", "success") for x in getattr(app, kind)]
    found = [m[0] for value in shown for m in [UNWANTED.search(re.sub(r"<style.*?</style>|<[^>]*>", "", value, flags=re.S))] if m]
    assert not found, found


@pytest.fixture
def listed(monkeypatch, request):
    """A catalogue read earlier, and the switch off again."""
    monkeypatch.setattr(access, "BOOKMYSHOW_APPROVED", True)
    movie_id = request.getfixturevalue("seeded")
    monkeypatch.setattr(access, "BOOKMYSHOW_APPROVED", False)
    return movie_id


def _started(movie_id):
    app = run(step=5, location="hyderabad", movie_id=movie_id, theatres=["ALLU"], formats={"ALLU": ["Dolby Cinema"]})
    app.run()
    app.button(key="start").click().run()
    assert not app.exception, [str(e) for e in app.exception]
    return app


def test_a_new_watch_is_saved_and_nobody_is_told_it_is_being_checked(listed, monkeypatch):
    """The page said "First check is starting now", with nothing to start."""
    monkeypatch.setattr(store, "dispatch_workflow", lambda *_a, **_k: pytest.fail("a worker was started"))
    app = _started(listed)
    [monitor] = load_monitors()
    assert monitor.is_running() and not monitor.problem and monitor.first_check_requested_at is None
    assert not any("starting now" in x.value for x in app.success)
    assert "Monitor saved" in text(app) and access.NOTICE in text(app)
    for page in ("Home", "My Monitors", "Showtime Explorer", "History", "Settings"):
        app = run(page)
        assert not app.exception and not app.warning
        _nothing_unwanted(app)
        assert "next scheduled run" not in text(app) and "any moment now" not in text(app)
        if page in ("Home", "My Monitors"):
            assert "Saved — live checks are off" in text(app) and "not scheduled" in text(app)


def test_no_check_and_no_sync_can_be_started_by_hand(monkeypatch):
    monkeypatch.setattr(store, "dispatch_workflow", lambda *_a, **_k: pytest.fail("a worker was started"))
    monkeypatch.setattr(dispatch, "_scope", lambda: SimpleNamespace(uid="uid-test-1", admin=True))
    for start in (dispatch.check_now, lambda: dispatch.refresh_catalogue("hyderabad")):
        with pytest.raises(dispatch.DispatchNotAllowed, match="are off"):
            start()


def test_with_access_a_watch_made_on_the_page_is_checked_and_mailed_once(listed, monkeypatch):
    """The whole way: the wizard, the store, the worker's loop, one mail."""
    monkeypatch.setattr(access, "BOOKMYSHOW_APPROVED", True)
    _started(listed)
    now, mails = [now_ist()], []

    def sleep(seconds):
        now[0] += timedelta(seconds=seconds)
    ratelimit.install(clock=lambda: now[0]).virtual_sleep = True
    first = now[0]

    class Opening:
        """Not on sale for eight minutes, then on sale."""
        def get(self, *_a, **_k):
            return FakeResponse(200, build_payload(ALLU_LIVE if now[0] - first > timedelta(minutes=8) else NOT_ON_SALE))
    provider = BookMyShowProvider(session=Opening(), sleeper=lambda _s: None)
    monkeypatch.setattr("monitor.checker.get_provider", lambda _slug: provider)
    worker.run_loop(max_minutes=45, poll_seconds=30, clock=lambda: now[0], sleeper=sleep,
                    notifier=lambda monitor, change: mails.append((monitor.notify_email, change.kind.value)),
                    use_git=False, chain=False)
    [state] = load_state().values()
    assert state.success_count >= 2 and [to for to, _kind in mails] == ["tester@example.com"]
