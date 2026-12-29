from datetime import timedelta
from types import SimpleNamespace

import pytest

import personal_worker as personal
from config.filelock import LockTimeout
from monitor.changes import apply_outcome
from monitor.models import CheckOutcome
from monitor.state import MonitorState
from ui.catalogue_health import monitor_line


def test_success_gap_survives_failure_and_reload(at):
    state = MonitorState()
    for minute, ok in ((0, True), (5, False), (10, True)):
        apply_outcome(CheckOutcome("m", at + timedelta(minutes=minute), ok), state)
        state = MonitorState.from_dict(state.to_dict())
    assert state.pace == 5 and state.success_gap_minutes == 10
    monitor = SimpleNamespace(movie=SimpleNamespace(title="Example"), interval_minutes=5,
                              monitor_until=at + timedelta(days=1))
    assert "no confirmed check" in monitor_line(monitor, MonitorState(), at)
    line = monitor_line(monitor, state, at + timedelta(minutes=17))
    assert "check overdue" in line and "last success gap 10 min" in line


def test_personal_requires_explicit_opt_in_and_firestore(monkeypatch):
    with pytest.raises(SystemExit):
        personal.main([])
    monkeypatch.setattr(personal.state, "backend_name", lambda: "json")
    with pytest.raises(SystemExit):
        personal.main(["--authorized"])


def test_personal_segment_respects_hold_and_disables_handover(monkeypatch):
    monkeypatch.setattr(personal.state, "backend_name", lambda: "firestore")
    monkeypatch.setattr(personal.ratelimit, "require", lambda name: pytest.exit("unexpected"))
    def busy(*args, **kwargs):
        raise LockTimeout()
    with monkeypatch.context() as patch:
        patch.setattr(personal, "locked", busy)
        assert personal.main(["--authorized"]) == 2
    def held(name):
        raise SystemExit(0)
    monkeypatch.setattr(personal.ratelimit, "require", held)
    assert personal.main(["--authorized"]) == 3
    monkeypatch.setattr(personal.ratelimit, "require", lambda name: None)
    seen = []
    def segment(**kwargs):
        seen.append(kwargs)
        return SimpleNamespace(summary=lambda: "idle", failed_ticks=0, stopped_reason="nothing running", checks=0)
    monkeypatch.setattr(personal.worker, "run_loop", segment)
    assert personal.main(["--authorized"]) == 3
    assert seen == [dict(max_minutes=60, use_git=False, chain=False)]


def test_future_timestamp_does_not_mask_a_missing_read(at):
    from config.timezone import to_iso
    from monitor import catalogue, refresh
    from monitor.models import MovieRef
    film = MovieRef("bookmyshow", "ET12345678", "Future", "HYD", "hyderabad")
    rec = refresh.blank(film)
    stamp = to_iso(at + timedelta(days=1))
    rec["parts"][film.event_code + refresh.SEP] = {"read_at": stamp}
    assert refresh.unread_since(rec, film, at, at)
    assert refresh.coverage(rec, film, at)["recent"] == 0
    assert catalogue.is_stale({"resolved_at": stamp}, at=at)


def test_preview_respects_stop_and_rejects_second_process(monkeypatch, tmp_path):
    from tools import personal_control as c
    monkeypatch.setattr(c, "CONTROL", tmp_path)
    monkeypatch.setattr(c, "OWNER", tmp_path / "owner")
    monkeypatch.setattr(c, "STOP", tmp_path / "stop")
    with pytest.raises(SystemExit):
        c.main(["start"])
    c.OWNER.write_text("a")
    assert not c.stop_requested("a") and c.stop_requested("b")
    c.STOP.touch()
    assert c.stop_requested("a")
    c.OWNER.unlink()
    assert c.main(["status"]) == 0
    assert c.main(["stop"]) == 0
