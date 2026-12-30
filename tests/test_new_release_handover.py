"""A segment runs for fifty minutes. A release that lands meanwhile, a fix or
the owner's word that requests may go on, must not wait for its end."""

from __future__ import annotations

import pytest

from monitor import worker
from monitor.state import upsert_monitor
from tests.conftest import FakeResponse, build_payload, showtimes_page
from tests.test_clock_commits import git, remote, repo  # noqa: F401 - fixtures
from tests.test_scheduling import Clock


@pytest.fixture
def segment(repo, remote, make_monitor, provider_factory, monkeypatch, at):  # noqa: F811
    _origin, pred = remote
    handed = []
    monkeypatch.setattr(worker, "hand_over", lambda *a, **k: handed.append(1) or True)
    provider = provider_factory([])
    provider._session.get = lambda *a, **k: FakeResponse(200, text=showtimes_page(build_payload([]), "ET00478890"))
    monkeypatch.setattr("monitor.checker.get_provider", lambda slug: provider)
    upsert_monitor(make_monitor(), mirror=False)

    def run(path, text="new\n", *, chain=True):
        clock = Clock(at)

        def sleep(seconds):
            clock.sleep(seconds)
            if path and clock() > at and not (pred / path).exists():
                git(pred, "pull", "-q", "--rebase", "origin", "main")
                (pred / path).parent.mkdir(parents=True, exist_ok=True)
                (pred / path).write_text(text, encoding="utf-8")
                git(pred, "add", "-A")
                git(pred, "commit", "-qm", "release")
                git(pred, "push", "-q", "origin", "HEAD:main")
        return worker.run_loop(max_minutes=5, poll_seconds=30, use_git=True, chain=chain, clock=clock, sleeper=sleep,
                               notifier=lambda *_a: None), handed
    return run


def test_new_code_on_main_ends_the_segment_and_starts_the_next(segment):
    loop, handed = segment("platforms/access.py")
    assert loop.stopped_reason == "new release" and loop.handed_over and handed == [1]
    assert loop.ticks == 2                                                 # seen at the very next look


@pytest.mark.parametrize("path", ["data/other.json", "docs/NOTE.md", "tests/test_x.py", "README.md", ""])
def test_data_and_texts_do_not(segment, path):
    loop, handed = segment(path)
    assert loop.stopped_reason == "" and loop.ticks > 5 and handed == [1]


def test_a_segment_that_starts_no_other_one_runs_to_its_end(segment):
    loop, handed = segment("platforms/access.py", chain=False)
    assert loop.stopped_reason == "" and handed == []


def test_a_git_that_cannot_say_changes_nothing(monkeypatch):
    monkeypatch.setattr(worker, "_git", lambda *a, **k: (_ for _ in ()).throw(OSError()))
    assert worker._head() == "" and not worker._code_changed_since("abc") and not worker._code_changed_since("")
