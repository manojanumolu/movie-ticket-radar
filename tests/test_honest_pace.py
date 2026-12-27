"""What the cards say about pace and about a refusal: what is true."""

from __future__ import annotations

from datetime import timedelta

import pytest

from monitor.models import now_ist
from monitor.state import MonitorState
from ui import components as C
from ui import detail


@pytest.fixture
def drawn(monkeypatch):
    seen = []
    monkeypatch.setattr(C, "html", seen.append)
    return seen


@pytest.fixture(params=["card", "rail"])
def draw(request, drawn):
    def run(monitor, state, **kw):
        drawn.clear()
        {"card": C.monitor_card, "rail": C.active_monitor_card}[request.param](monitor, state, **kw)
        return " ".join("".join(drawn).lower().replace('</div>', " ").split())
    return run


def fresh():
    at = now_ist()
    return MonitorState(last_check_at=at, last_success_at=at, check_count=3, success_count=3)


@pytest.mark.parametrize("interval", [2, 5, 10])
def test_the_chosen_interval_is_shown_while_it_is_kept(make_monitor, draw, interval):
    html = draw(make_monitor(interval=interval, until=now_ist() + timedelta(days=1)), fresh())
    assert f"every {interval} min" in html or f'>every <div class="v">{interval} minutes' in html
    assert "about every" not in html


def test_a_slower_pace_is_shown_instead_of_the_chosen_one(make_monitor, draw):
    html = draw(make_monitor(interval=5, until=now_ist() + timedelta(days=1)), fresh(), pace=17)
    assert "about every" in html and "17 min" in html and "you chose every 5 minutes" in html
    assert ">every 5 min<" not in html and '<div class="k">every ' not in html


def test_a_refused_monitor_promises_no_next_check(make_monitor, draw):
    monitor = make_monitor(interval=5, until=now_ist() + timedelta(days=1))
    state = fresh()
    state.consecutive_errors, state.last_error, state.last_error_kind = 1, "HTTP 403", "BLOCKED"
    html = draw(monitor, state)
    assert "stopped" in html and "not asked again for now" in html
    assert "retry" not in html and "retrying" not in html
    assert "Stopped" in detail.checks_now(monitor, state, now_ist())[0]
    assert C.next_check_text(monitor, state, now_ist()) in (("stopped", "bad"), ("paused", "amber"))


def test_the_error_card_promises_a_retry_only_when_there_is_one(drawn):
    state = fresh()
    state.consecutive_errors, state.last_error_kind = 2, "BLOCKED"
    C.error_card(state, 5)
    assert "retry" not in drawn[-1].lower() and "not asked again for now" in drawn[-1]
    state.last_error_kind = "NETWORK"
    C.error_card(state, 5)
    assert "We retry automatically" in drawn[-1]
