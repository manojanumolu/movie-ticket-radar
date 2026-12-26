"""The repository and its logs are public. What somebody watches is not.
Synthetic names only."""

from __future__ import annotations

import json
import re
import subprocess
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
    watch(city, "0123456789ab")
    city.shows[DOLBY] = [show()]
    city.answers = {MAIN: FakeResponse(503)}
    run(city, 1, minutes=31)
    out = "".join(capsys.readouterr())
    assert "[checker]" in out and "film-" in out and "theatre-" in out             # still a log one can follow
    for name in ("Seven Versions", ALLU.venue_name, "ALUC", "Dolby Cinema", DAY, "w@example.com", MAIN, "01234567",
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


def test_the_public_files_do_not_tell_that_anybody_watches(monkeypatch, make_monitor):
    """Neither how much is watched nor that answers came from a watch."""
    from monitor import catalogue
    from tests.test_catalogue import _patch_provider
    from tests.test_catalogue_rate_limit import films
    from tests.test_catalogue_capacity_table import City

    city = City(films(make_monitor, 2), 20, 0.0)
    city.on_sale = {m.event_code: ["20260925"] for m in city.movies}
    _patch_provider(monkeypatch, city)
    catalogue.sync_region("hyderabad", budgeted=True)
    record = json.dumps(catalogue.load_catalogue()["sync"])
    assert "parts_total" in record and "watch" not in record and '"requests":' not in record


# ── when Gmail fails ───────────────────────────────────────────────────────
class GitHub:
    def __init__(self):
        self.issues = []

    def __call__(self, path, *, method="GET", data=None):
        if method == "POST":
            self.issues.append({"number": len(self.issues) + 1, "state": "open", "user": {"login": "github-actions[bot]"},
                                **data})
            return self.issues[-1]
        if method == "PATCH":
            self.issues[int(path.rsplit("/", 1)[1]) - 1].update(data)
        tail = path.split("?")[0].rsplit("/", 1)[1]
        return self.issues[int(tail) - 1] if tail.isdigit() else list(self.issues)


@pytest.mark.parametrize("why", ["(535, b'5.7.8 not accepted for w@example.com')", "timed out for Seven Versions"])
def test_a_failed_mail_tells_the_public_nothing_and_the_owner_everything(city, in_actions, monkeypatch, capsys, why):  # noqa: F811
    from monitor import worker
    from monitor.state import load_history
    from notifications import fallback
    from notifications.email import NotificationError

    api = GitHub()
    fallback._announced.clear()
    monkeypatch.setattr(fallback, "_default_api", lambda: api)
    monkeypatch.setattr(fallback, "enabled", lambda: True)
    monkeypatch.setattr(fallback, "check_login_in_background", lambda: None)
    real = worker.run_loop

    def failing(*a, **k):
        def refuse(*_a, **_k):
            raise NotificationError(why)
        return real(*a, **{**k, "notifier": refuse})
    monkeypatch.setattr(worker, "run_loop", failing)
    watch(city)
    city.shows[DOLBY] = [show()]
    run(city, 1, minutes=12)
    fallback.login_failed(why, api=api)
    public = json.dumps([[i["title"], i["body"]] for i in api.issues]) + "".join(capsys.readouterr())
    assert len(api.issues) == 2 and "My Monitors" in public
    secrets = ["Seven Versions", ALLU.venue_name, "ALUC", "Kokapet", "Dolby Cinema", DAY, "25 Sep 2026, 10:20", "09:30",
               "w@example.com", "uid-a", "bookmyshow.com/movies", MAIN, DOLBY]
    issues = json.dumps([[i["title"], i["body"]] for i in api.issues])
    assert [x for x in secrets if x.lower() in issues.lower()] == []
    assert [x for x in secrets if x not in ("25 Sep 2026, 10:20", "Kokapet") and x.lower() in public.lower()] == []
    # The reference leads the owner, and only the owner, to it.
    ref = re.search(r"reference ([0-9A-F]{10})", api.issues[0]["title"]).group(1)
    told = [h["message"] for h in load_history() if ref in h["message"]]
    assert told and ALLU.venue_name in told[0] and "Seen 25 Sep 2026" in told[0]


def test_a_reference_cannot_be_traced_back(monkeypatch, make_monitor):
    from notifications import fallback

    monitor, seen = make_monitor(), {"detected_at": "2026-09-25T22:20:00+05:30"}
    monkeypatch.setenv("FIREBASE_SERVICE_ACCOUNT", "synthetic key one")
    first = fallback.reference(monitor, "k", seen)
    assert first == fallback.reference(monitor, "k", seen) != fallback.reference(monitor, "other", seen)
    monkeypatch.setenv("FIREBASE_SERVICE_ACCOUNT", "synthetic key two")
    assert fallback.reference(monitor, "k", seen) != first


def test_the_watchdog_s_public_record_cannot_be_tried_out(monkeypatch, at):
    import hashlib

    from monitor.watchdog import Episode

    episode = Episode.start(at, "stale")
    monkeypatch.setenv("FIREBASE_SERVICE_ACCOUNT", "synthetic key one")
    shown = episode.fingerprint("0123456789ab")
    assert shown == episode.fingerprint("0123456789ab") and re.fullmatch(r"[0-9a-f]{64}", shown)
    assert shown != hashlib.sha256(f"{episode.salt}:0123456789ab".encode()).hexdigest()
