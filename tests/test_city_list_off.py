"""The city's list of films is not asked for until its reader is verified."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import sync_catalogue
from monitor.checker import run_once
from monitor.state import get_monitor_state, upsert_monitor
from platforms import access
from platforms.base import PlatformError
from tests.conftest import build_payload


@pytest.fixture(autouse=True)
def off(monkeypatch, the_city_list_is_asked_for):
    monkeypatch.setattr(access, "CITY_LIST_VERIFIED", False)


def test_production_ships_with_it_off():
    source = (Path(access.__file__)).read_text(encoding="utf-8")
    values = [ast.literal_eval(n.value) for n in ast.parse(source).body if isinstance(n, ast.Assign)
              and getattr(n.targets[0], "id", "") == "CITY_LIST_VERIFIED"]
    assert values == [False]


def test_no_request_is_sent_for_it(provider_factory):
    provider = provider_factory([])
    with pytest.raises(PlatformError, match="Nothing was asked"):
        provider.list_movies("hyderabad")
    assert provider.session.calls == []


@pytest.mark.parametrize("args", [[], ["--probe"], ["--no-detail"]])
def test_the_sync_sends_nothing_and_does_not_pass_for_done(monkeypatch, capsys, args):
    monkeypatch.setattr(sync_catalogue, "sync_region", lambda *a, **k: pytest.fail("a sync began"))
    monkeypatch.setattr(sync_catalogue, "probe", lambda *a, **k: pytest.fail("a probe began"))
    assert sync_catalogue.main(args) == sync_catalogue.INCOMPLETE
    assert "NOT run" in capsys.readouterr().out


def test_a_monitor_checks_its_booking_page_and_nothing_else(make_monitor, provider_factory, monkeypatch, later):
    watch = make_monitor()
    upsert_monitor(watch, mirror=False)
    provider = provider_factory([build_payload([])] * 3)
    monkeypatch.setattr("monitor.checker.get_provider", lambda slug: provider)
    run_once(at=later(0), force=True, mirror=False, notifier=lambda m, c: None)
    assert provider.session.calls and all("/buytickets/" in c["url"] for c in provider.session.calls)
    assert get_monitor_state(watch.id).check_count == 1
