"""Narrowing one monitor to two of its targets, and resuming it, change only what they must."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from tools import narrow_monitor_targets as tool

NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
FIVE = [("ALLU Cinemas", "Dolby Cinema"), ("AMB Cinemas", "HDR By Barco"),
        ("PVR Lakeshore PXL 4K Laser ATMOS DTS-X Y Junction", "PXL"),
        ("Prasads Multiplex", "PCX"), ("Prasads Multiplex", "HDR By Barco")]
KEEP = ["ALLU Cinemas · Dolby Cinema", "Prasads Multiplex · PCX"]
ID = "0a1b2c3dc0ff"


def doc(status="STOPPED", until=NOW + timedelta(days=10)):
    return {"id": ID, "owner_uid": "owner-uid", "notify_email": "owner@example.com",
            "status": status, "created_at": "2026-11-23T16:44:00+05:30",
            "monitor_until": until.isoformat(), "interval_minutes": 5, "stopped_at": "2026-11-25T10:52:00+05:30",
            "stopped_reason": "Stopped manually.", "date_codes": ["20261217"], "categories": [], "show_time": "",
            "movie": {"platform": "bookmyshow", "region_code": "HYD", "region_slug": "hyderabad",
                      "event_code": "ET00439706", "title": "A Film",
                      "variants": [["ET00526287", "a"], ["ET00526306", "b"], ["ET00526320", "c"]]},
            "targets": [{"venue_code": f"V{i}", "venue_name": v, "area": "", "fmt": f} for i, (v, f) in enumerate(FIVE)]}


@pytest.fixture(autouse=True)
def a_catalogue(monkeypatch):
    from monitor import capacity

    monkeypatch.setattr(capacity, "catalogue_parts", lambda: 110)


class Client:
    def __init__(self, *docs):
        self.docs = {d["id"]: deepcopy(d) for d in docs}
        self.writes = []
        self.collections = []

    def query(self, collection, *, equals=None):
        assert collection == "monitors"
        return {k: deepcopy(v) for k, v in self.docs.items() if all(v.get(f) == x for f, x in (equals or {}).items())}

    def get(self, collection, doc_id):
        return deepcopy(self.docs.get(doc_id))

    def set(self, collection, doc_id, fields):
        self.writes.append(doc_id)
        self.collections.append(collection)
        self.docs[doc_id] = deepcopy(fields)


def test_dry_run_writes_nothing_and_shows_both_sides():
    client = Client(doc())
    lines = tool.run(client, ID, KEEP, resume=False, apply=False, now=NOW)
    assert client.writes == [] and lines[-1] == "DRY_RUN_OK"
    assert sum(1 for l in lines if l.startswith("target")) == 5 + 2
    assert not any("owner@example.com" in l or "owner-uid" in l for l in lines)


def test_apply_keeps_exactly_the_two_targets_and_nothing_else_changes():
    before = doc()
    client = Client(before)
    assert tool.run(client, ID, KEEP, resume=False, apply=True, now=NOW)[-1] == "APPLIED_AND_VERIFIED"
    after = client.docs[ID]
    assert [tool.label(t) for t in after["targets"]] == KEEP
    assert {k: v for k, v in after.items() if k != "targets"} == {k: v for k, v in before.items() if k != "targets"}
    assert client.writes == [ID]                                  # the same document, once


@pytest.mark.parametrize("keep,why", [
    (["ALLU Cinemas · Dolby Cinema", "INOX · IMAX"], "no current target"),
    ([], "name the targets"),
    (["ALLU Cinemas · Dolby Cinema", "ALLU Cinemas · Dolby Cinema"], "named twice"),
])
def test_bad_target_lists_are_refused(keep, why):
    client = Client(doc())
    with pytest.raises(tool.Refused, match=why):
        tool.run(client, ID, keep, resume=False, apply=True, now=NOW)
    assert client.writes == []


def test_an_active_monitor_is_not_edited():
    client = Client(doc(status="ACTIVE"))
    with pytest.raises(tool.Refused, match="ACTIVE"):
        tool.run(client, ID, KEEP, resume=False, apply=True, now=NOW)


def test_only_a_whole_id_names_a_monitor():
    for given in ("", ID[:8], ID + "\n", "zzzzzzzzzzzz"):
        with pytest.raises(tool.Refused, match="whole monitor ID"):
            tool.run(Client(doc()), given, KEEP, resume=False, apply=True, now=NOW)
    with pytest.raises(tool.Refused, match="no monitor"):
        tool.run(Client(doc()), "ffffffffffff", KEEP, resume=False, apply=True, now=NOW)


def test_another_monitor_is_never_touched():
    other = {**doc(), "id": "6150dc3b0000", "targets": doc()["targets"][:1]}
    client = Client(doc(), other)
    tool.run(client, ID, KEEP, resume=False, apply=True, now=NOW)
    assert client.docs["6150dc3b0000"] == other and client.writes == [ID]


def test_resume_keeps_the_end_time_exactly():
    before = doc()
    client = Client(before)
    assert tool.run(client, ID, [], resume=True, apply=True, now=NOW)[-1] == "APPLIED_AND_VERIFIED"
    after = client.docs[ID]
    assert after["status"] == "ACTIVE"
    assert after["monitor_until"] == before["monitor_until"] and after["created_at"] == before["created_at"]
    assert after["targets"] == before["targets"]


def test_resume_refuses_once_the_end_time_has_passed():
    client = Client(doc(until=NOW - timedelta(minutes=1)))
    with pytest.raises(tool.Refused, match="end time has passed"):
        tool.run(client, ID, [], resume=True, apply=True, now=NOW)
    assert client.writes == []


def test_a_read_back_mismatch_is_reported():
    class Lossy(Client):
        def get(self, collection, doc_id):
            got = super().get(collection, doc_id)
            if self.writes:
                got["interval_minutes"] = 10
            return got

    with pytest.raises(tool.Refused, match="read-back"):
        tool.run(Lossy(doc()), ID, KEEP, resume=False, apply=True, now=NOW)


PROTECTED = ["created_at", "monitor_until", "owner_uid", "notify_email", "interval_minutes",
             "movie", "date_codes", "categories", "show_time", "id"]


@pytest.mark.parametrize("resume", [False, True])
def test_only_the_monitors_collection_is_written_and_protected_fields_are_byte_identical(resume):
    before = doc()
    client = Client(before)
    tool.run(client, ID, [] if resume else KEEP, resume=resume, apply=True, now=NOW)
    assert client.collections == ["monitors"] and client.writes == [ID]   # never history or monitor_state
    after = client.docs[ID]
    for field in PROTECTED:
        assert after[field] == before[field], field


@pytest.mark.parametrize("field", PROTECTED + ["status"])
def test_a_change_to_any_protected_field_is_refused_before_writing(monkeypatch, field):
    """Even if the narrowing logic were wrong, the write gate refuses."""
    client = Client(doc())
    real = tool.narrowed
    monkeypatch.setattr(tool, "narrowed", lambda d, k: {**real(d, k), field: "tampered"})
    with pytest.raises(tool.Refused, match="more than allowed"):
        tool.run(client, ID, KEEP, resume=False, apply=True, now=NOW)
    assert client.writes == []


def test_one_that_runs_again_is_admitted_like_a_new_one():
    """It was made ACTIVE beside whatever ran, with nothing worked out."""
    crowd = [{**doc("ACTIVE"), "id": f"{i:012x}", "date_codes": ["20261217", "20261218"], "interval_minutes": 2,
              "movie": {**doc()["movie"], "event_code": f"ET0050000{i}",
                        "variants": [[f"ET005{i}00{k}", "Dolby Cinema"] for k in range(6)]}} for i in range(1, 8)]
    client = Client(doc(), *crowd)
    with pytest.raises(tool.Refused, match="beside what runs now"):
        tool.run(client, ID, [], resume=True, apply=True, now=NOW)
    assert client.writes == []


def test_the_public_log_names_neither_monitor_nor_target(monkeypatch, tmp_path, capsys):
    import json

    from config import publiclog

    event = tmp_path / "event.json"
    event.write_text(json.dumps({"inputs": {"monitor": ID, "action": "narrow", "keep": ";".join(KEEP), "confirm": ""}}))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setattr(tool, "_client", lambda: Client(doc()))
    try:
        assert tool.main(["--from-event"]) == 0
    finally:
        publiclog.reset()
    shown = "\n".join(l for l in capsys.readouterr().out.splitlines() if not l.startswith("::add-mask::"))
    assert "DRY_RUN_OK" in shown and shown.count("target-") == 7
    for private in (ID, ID[:8], "ALLU", "Prasads", "PCX", "Dolby", "2026-1", "owner"):
        assert private not in shown, private


def test_it_runs_the_way_the_workflow_runs_it(tmp_path):
    """By its path it found none of the project's modules: it never ran."""
    import os
    import subprocess
    import sys

    event = tmp_path / "event.json"
    event.write_text('{"inputs": {"monitor": "short", "action": "narrow", "keep": "a"}}')
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "SYSTEMROOT")}
    done = subprocess.run([sys.executable, "tools/narrow_monitor_targets.py", "--from-event"], capture_output=True, text=True,
                          env={**env, "GITHUB_EVENT_PATH": str(event)}, timeout=60)
    assert done.returncode == 1 and "REFUSED: needs the worker's Firestore credential" in done.stdout, done.stderr


def test_the_repository_names_no_monitor():
    from pathlib import Path

    for path in ("tools/narrow_monitor_targets.py", ".github/workflows/monitor-maintenance.yml"):
        text = Path(path).read_text(encoding="utf-8")
        assert not any(word in text for word in ("ALLU", "Prasads", "af17")), path
