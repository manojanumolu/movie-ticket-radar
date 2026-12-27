"""No approval switch stands between the program and BookMyShow: a watch made
on the page is checked and mailed, the sync can be started, and no page speaks
of approval. What still stops requests is BookMyShow's own refusal
(``tests/test_owner_stop.py``)."""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from config import store
from config.timezone import now_ist
from monitor import dispatch, ratelimit, worker
from monitor.state import load_monitors, load_state
from platforms.bookmyshow import BookMyShowProvider
from tests.conftest import ALLU_LIVE, NOT_ON_SALE, FakeResponse, build_payload
from tests.test_app import run, seeded, text  # noqa: F401 - a fixture

ROOT = Path(__file__).resolve().parents[1]


def test_there_is_no_approval_switch_anywhere():
    for folder in ("app.py", "sync_catalogue.py", "run_monitor.py", "resolve_movie.py", "monitor", "platforms", "ui", "tools",
                   "config", "explorer", "notifications", "auth", ".github", "docs/CUTOVER.md", "docs/catalogue-sync.md"):
        path = ROOT / folder
        for file in [path] if path.is_file() else [p for p in path.rglob("*") if p.suffix in (".py", ".yml")]:
            source = file.read_text(encoding="utf-8")
            assert not re.search(r"BOOKMYSHOW_APPROVED|nothing_to_ask|checks_paused|access\.approved|live checks are off",
                                 source, re.I), file


def test_no_page_asks_for_approval_or_claims_what_is_not():
    from tests.test_app import APP, TIMEOUT, AppTest

    app = AppTest.from_file(APP, default_timeout=TIMEOUT).run()
    assert not app.exception
    _nothing_unwanted(app)


#: The pages are a ticket monitor's, not an approval form's; and nothing is
#: called live, online or connected that is not.
UNWANTED = re.compile(r"approv|permission|checks are paused|Connected|RADAR ONLINE|24 ?/ ?7|real-?time|checks are off|"
                      r"checks are paused", re.I)


def _nothing_unwanted(app):
    shown = [x.value for kind in ("markdown", "caption", "warning", "info", "error", "success") for x in getattr(app, kind)]
    found = [m[0] for value in shown for m in [UNWANTED.search(re.sub(r"<style.*?</style>|<[^>]*>", "", value, flags=re.S))] if m]
    assert not found, found


def _started(movie_id):
    app = run(step=5, location="hyderabad", movie_id=movie_id, theatres=["ALLU"], formats={"ALLU": ["Dolby Cinema"]})
    app.run()
    app.button(key="start").click().run()
    assert not app.exception, [str(e) for e in app.exception]
    return app


def test_a_check_and_a_sync_can_be_started_by_hand(monkeypatch):
    asked = []
    monkeypatch.setattr(store, "dispatch_workflow", lambda workflow, *a, **_k: asked.append(workflow) or (True, "Started."))
    monkeypatch.setattr(dispatch, "_scope", lambda: SimpleNamespace(uid="uid-test-1", admin=True))
    assert dispatch.refresh_catalogue("hyderabad")[0] and asked == ["catalogue-sync.yml"]


def test_a_watch_made_on_the_page_is_checked_and_mailed_once(seeded, monkeypatch):  # noqa: F811
    """The whole way: the wizard, the store, the worker's loop, one mail."""
    _started(seeded)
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
