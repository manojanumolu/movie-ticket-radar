"""The repository and its logs are public. What somebody watches is not.
Synthetic names only."""

from __future__ import annotations

import json
import re
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest

from config import publiclog
from monitor import metrics
from tests.conftest import FakeResponse
from tests.test_event_reads import ALLU, DAY, DOLBY, MAIN, NAMES, city, run, show, watch  # noqa: F401 - a fixture

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def in_actions(monkeypatch):
    monkeypatch.setattr(publiclog, "public", lambda: True)


def test_a_worker_s_log_names_nothing_that_is_watched(city, in_actions, capsys):  # noqa: F811
    watch(city)
    city.shows[DOLBY] = [show()]
    city.answers = {MAIN: FakeResponse(503)}
    run(city, 1, minutes=31)
    out = "".join(capsys.readouterr())
    assert "[checker]" in out and "film-" in out and "theatre-" in out             # still a log one can follow
    for name in ("Seven Versions", ALLU.venue_name, "ALUC", "Dolby Cinema", DAY, "w@example.com", MAIN,
                 *(code for code, _ in NAMES)):
        assert name.lower() not in out.lower(), name


def test_tags_are_the_same_in_every_run_and_cannot_be_worked_out_from_a_guess(monkeypatch):
    monkeypatch.setenv("FIREBASE_SERVICE_ACCOUNT", "synthetic key one")
    first = publiclog.tag("film", "Seven Versions")
    assert first == publiclog.tag("film", " seven versions ")
    monkeypatch.setenv("FIREBASE_SERVICE_ACCOUNT", "synthetic key two")
    assert publiclog.tag("film", "Seven Versions") != first
    monkeypatch.delenv("FIREBASE_SERVICE_ACCOUNT")
    assert re.fullmatch(r"film-[0-9a-f]{6}", publiclog.tag("film", "Seven Versions"))


def test_whole_names_only_and_nothing_outside_actions(in_actions, capsys, monkeypatch):
    publiclog.protect([("film", "OG"), ("film", "OG Returns")])
    print("OG Returns, og, dog and logs")
    out = capsys.readouterr().out
    assert out.count("film-") == 2 and "dog and logs" in out and "Returns" not in out
    publiclog.reset()
    monkeypatch.setattr(publiclog, "public", lambda: False)
    publiclog.protect([("film", "OG")])
    print("OG")
    assert capsys.readouterr().out == "OG\n"


def test_the_counts_hold_numbers_only(tmp_path, monkeypatch):
    monkeypatch.setenv("TICKETRADAR_ANSWERS", str(tmp_path))
    metrics.add("sent", 3)
    metrics.add("deferred")
    assert {k: v for k, v in metrics.total().items() if v} == {"sent": 3, "deferred": 1}
    raw, = (json.loads(p.read_text()) for p in tmp_path.glob("count-*.json"))
    assert set(raw) <= set(metrics.NAMES) and all(type(v) is int for v in raw.values())
    with pytest.raises(KeyError):
        metrics.add("Seven Versions")


def test_no_personal_record_is_in_the_repository():
    for name, empty in (("monitors", []), ("history", []), ("state", {})):
        assert json.loads((ROOT / f"data/{name}.json").read_text()) == empty, name
    assert json.loads((ROOT / "data/settings.json").read_text()).get("notify_email") == ""
    files = subprocess.run(["git", "ls-files", "--", "data", "docs", "*.py", "*.yml", "*.toml"], cwd=ROOT, text=True,
                           capture_output=True, check=True).stdout.split()
    personal = re.compile(r"\b(?!someone@)[\w.+-]{6,}@(gmail|outlook|hotmail|yahoo|icloud)\.com")
    found = [f for f in files if not f.startswith("tests/") and (ROOT / f).is_file()
             and personal.search((ROOT / f).read_text(encoding="utf-8", errors="ignore"))]
    assert found == []


def test_the_public_catalogue_says_how_busy_and_not_with_what(monkeypatch, tmp_path, at):
    from monitor import allowance

    monkeypatch.setenv(allowance.LEDGER_ENV, str(tmp_path / "ledger.json"))
    allowance.expect(lambda _seen: [(at + timedelta(minutes=m), 3) for m in range(0, 60, 5)], at)
    assert allowance.planned(at) == 36.0
