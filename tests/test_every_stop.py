"""Every way BookMyShow is stopped for good: the owner is told once, in words
that are true, and only the owner's word starts requests again, with one.

Offline. The records are the ones the gate itself writes."""

from __future__ import annotations

from datetime import timedelta

import pytest

from monitor import ratelimit
from monitor.state import worker_store
from platforms import access
from platforms import request_gate as rg
from platforms.base import PlatformRateLimited
from tests.test_answers import page
from tests.test_bookmyshow_pause_health import HeldWorld
from tests.test_request_lifecycle import Killed, Site, world  # noqa: F401 - a fixture

BLOCK = page("<title>Access Denied</title>")
WELCOME = page("<html><title>Welcome</title>")


def stop(world, kind):  # noqa: F811
    """What a runner leaves behind, met for real through the provider."""
    answers = {"HTTP 403": 403, "HTTP 401": 401, "bot check": BLOCK, "web page": WELCOME, "lost request": Killed(),
               "lost record": 200}
    site = Site(200)
    site.get = lambda *_a, **_k: _answer(answers[kind])
    for _ in range(rg.NOT_DATA_STOPS if kind == "web page" else 1):
        world.runner()
        try:
            world.read(site)
        except (Exception, Killed):  # noqa: BLE001 - what it left behind is what counts
            pass
        world.at += timedelta(minutes=30)
    if kind == "lost record":
        worker_store()._worker_file(ratelimit.COOLDOWN_DOC).unlink()
    world.runner()
    with pytest.raises(PlatformRateLimited):
        world.read(Site(200))
    return rg.Cooldown.parse(world.doc())


def _answer(what):
    return Site(what).get() if isinstance(what, (int, BaseException)) else what


KINDS = ["HTTP 403", "HTTP 401", "bot check", "web page", "lost request", "lost record"]


@pytest.mark.parametrize("kind", KINDS)
def test_the_owner_is_told_once_and_truly(world, kind):  # noqa: F811
    record = stop(world, kind)
    assert record.refused_at is not None
    seen = HeldWorld()
    seen.running_worker()
    seen.now = record.last_429_at + timedelta(minutes=30)
    for state in seen.states.values():
        state.last_check_at = state.last_success_at = record.last_429_at - timedelta(minutes=4)
    seen.cooldown_doc = record.to_dict()
    for _ in range(4):
        assert seen.supervise(after_run_id=None).verdict == "paused", seen.log
        seen.sleep(30 * 60)
    [notice], [(_to, subject)] = seen.issues, seen.mail[:1]
    assert len(seen.mail) == 1 and seen.dispatches == []
    text = notice["title"] + notice["body"]
    assert "nothing starts again by itself" in text and "429" not in text + subject
    if kind in ("web page", "lost request", "lost record"):       # nobody knows that it was refused
        assert "refused" not in subject and "stopped" in subject and "may have refused" in text
    else:
        assert "BookMyShow refused a request" in subject and "may have" not in text


@pytest.mark.parametrize("kind", KINDS)
def test_only_the_owner_starts_it_again_and_with_one_request(world, monkeypatch, kind):  # noqa: F811
    record = stop(world, kind)
    assert world.stopped()
    monkeypatch.setattr(access, "RESUME_REFUSALS_UNTIL", world.at.isoformat())
    monkeypatch.setattr(access, "resumed", lambda at, now=None: at <= world.at and at == record.refused_at)
    world.at += timedelta(minutes=5)
    # The probe is refused again: that is a new refusal, and it stops again.
    world.runner("probe")
    probe = Site(403)
    with pytest.raises(Exception):
        world.read(probe)
    assert probe.asked == 1
    world.at += timedelta(minutes=5)
    world.runner("after the probe")
    later = Site(200)
    with pytest.raises(PlatformRateLimited):
        world.read(later)
    assert later.asked == 0 and world.open() == []


@pytest.mark.parametrize("kind", KINDS)
def test_after_the_owner_s_word_and_a_good_answer_checks_go_on(world, monkeypatch, kind):  # noqa: F811
    stop(world, kind)
    said = world.at
    monkeypatch.setattr(access, "resumed", lambda at, now=None: at <= said)
    site = Site(200)
    for _ in range(3):
        world.at += timedelta(minutes=10)
        world.runner()
        world.read(site)
    assert site.asked == 3 and world.open() == []
