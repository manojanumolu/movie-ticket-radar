"""Offline checks for the personal catalogue and hosted publication boundary."""

import json
from pathlib import Path

import pytest

import personal_catalogue
from tools import catalogue_publish


def test_incomplete_catalogue_never_publishes(tmp_path, monkeypatch):
    monkeypatch.setenv("TICKETRADAR_PUBLISH_ENABLED", "1")
    monkeypatch.setenv("TICKETRADAR_PUBLISH_TOKEN", "test-only")
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(personal_catalogue.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(personal_catalogue, "CHECKPOINT", tmp_path / "checkpoint.json")
    monkeypatch.setattr(personal_catalogue, "require_remote_baseline", lambda **kw: {"head": "old", "catalogue.json": "a", "showtimes.json": "b"})
    monkeypatch.setattr(personal_catalogue.ratelimit, "require", lambda reason: None)
    calls = []
    monkeypatch.setattr(personal_catalogue, "sync_region", lambda *a, **kw: calls.append((a, kw)) or {"complete": False})
    monkeypatch.setattr(personal_catalogue, "publish_current", lambda: pytest.fail("published incomplete data"))
    assert personal_catalogue.main(["--authorized", "--publish"]) == 3
    assert calls == [(("hyderabad", "bookmyshow"), {"mirror": False, "incremental": True})]


def test_publication_requires_complete_city_and_both_json_files(tmp_path):
    (tmp_path / "catalogue.json").write_text(json.dumps({"sync": {"hyderabad": {
        "status": "PARTIAL", "outcome": "incomplete"}}}))
    (tmp_path / "showtimes.json").write_text("{}")
    with pytest.raises(ValueError, match="not complete"):
        catalogue_publish.validated_pair(tmp_path)
    (tmp_path / "catalogue.json").write_text(json.dumps({"sync": {"hyderabad": {
        "status": "OK", "outcome": "complete"}}}))
    assert set(catalogue_publish.validated_pair(tmp_path)) == set(catalogue_publish.FILES)
    (tmp_path / "showtimes.json").write_text("invalid")
    with pytest.raises(json.JSONDecodeError):
        catalogue_publish.validated_pair(tmp_path)


def test_publication_creates_one_data_only_commit():
    class Session:
        def __init__(self):
            self.calls = []

        def request(self, method, url, json=None, timeout=None):
            self.calls.append((method, url.rsplit("/", 1)[-1], json))
            class Response:
                content = b"{}"
                def raise_for_status(self):
                    pass
                def json(self):
                    return payload
            if method == "GET" and "ref/heads" in url:
                payload = {"object": {"sha": "old"}}
            elif method == "GET" and "git/commits" in url:
                payload = {"tree": {"sha": "oldtree"}}
            elif method == "GET" and "oldtree" in url:
                payload = {"tree": [{"path": "data", "type": "tree", "sha": "datatree"}]}
            elif method == "GET" and "datatree" in url:
                payload = {"tree": [{"path": name, "type": "blob", "sha": sha}
                                    for name, sha in (("catalogue.json", "a"), ("showtimes.json", "b"))]}
            elif "blobs" in url:
                payload = {"sha": f"blob{len(self.calls)}"}
            elif "trees" in url:
                payload = {"sha": "newtree"}
            elif "commits" in url:
                payload = {"sha": "newcommit"}
            else:
                payload = {}
            return Response()

    session = Session()
    baseline = {"head": "old", "catalogue.json": "a", "showtimes.json": "b"}
    assert catalogue_publish.publish_pair(session, {"catalogue.json": b"{}", "showtimes.json": b"{}"},
                                          expected_remote=baseline) == "newcommit"
    tree = next(data for method, _, data in session.calls if method == "POST" and "tree" in data)
    assert [row["path"] for row in tree["tree"]] == ["data/catalogue.json", "data/showtimes.json"]
    update = session.calls[-1]
    assert update[0] == "PATCH" and update[2] == {"sha": "newcommit", "force": False}
    assert [part for method, part, _ in session.calls if method == "GET"] == [
        "main", "old", "oldtree", "datatree", "old"]


def test_remote_advance_refuses_publication_before_commit(monkeypatch):
    class Session:
        def request(self, method, url, json=None, timeout=None):
            class Response:
                content = b"{}"
                def raise_for_status(self):
                    pass
                def json(self):
                    return {"sha": "changed"}
            assert method == "GET" and "ref/heads" in url
            return Response()

    monkeypatch.setattr(catalogue_publish, "remote_pair_shas", lambda session: {
        "head": "changed", "catalogue.json": "changed", "showtimes.json": "changed"})
    with pytest.raises(RuntimeError, match="advanced during sync"):
        catalogue_publish.publish_pair(Session(), {"catalogue.json": b"{}", "showtimes.json": b"{}"},
                                       expected_remote={"head": "old", "catalogue.json": "old", "showtimes.json": "old"})


def test_stale_local_pair_blocks_collection(tmp_path, monkeypatch):
    for name in catalogue_publish.FILES:
        (tmp_path / name).write_bytes(b"{}")
    monkeypatch.setenv("TICKETRADAR_PUBLISH_TOKEN", "test-only")

    class Session:
        def __enter__(self):
            return self
        def __exit__(self, *_):
            return False

    monkeypatch.setattr(catalogue_publish, "_authorized_session", lambda token: Session())
    monkeypatch.setattr(catalogue_publish, "remote_pair_shas", lambda session: {
        "head": "new", "catalogue.json": "newer", "showtimes.json": "newer"})
    with pytest.raises(RuntimeError, match="Local catalogue differs"):
        catalogue_publish.require_remote_baseline(tmp_path)


def test_partial_pass_resumes_with_saved_remote_parent(tmp_path, monkeypatch):
    data = tmp_path / "pair"
    data.mkdir()
    checkpoint = tmp_path / "checkpoint.json"
    (data / "catalogue.json").write_text(json.dumps({"movies": [{"id": "previously-read"}],
        "sync": {"hyderabad": {"outcome": "incomplete"}}}))
    (data / "showtimes.json").write_text(json.dumps({"previously-read": ["show"]}))
    baseline = {"head": "same-parent", "catalogue.json": "original-a", "showtimes.json": "original-b"}
    checkpoint.write_text(json.dumps(baseline))
    monkeypatch.setenv("TICKETRADAR_PUBLISH_TOKEN", "test-only")

    class Session:
        def __enter__(self): return self
        def __exit__(self, *_): return False

    monkeypatch.setattr(catalogue_publish, "_authorized_session", lambda token: Session())
    monkeypatch.setattr(catalogue_publish, "remote_pair_shas", lambda session: baseline)
    assert catalogue_publish.require_remote_baseline(data, checkpoint) == baseline
    assert json.loads((data / "showtimes.json").read_text()) == {"previously-read": ["show"]}
    assert json.loads((data / "catalogue.json").read_text())["movies"][0]["id"] == "previously-read"
    monkeypatch.setattr(catalogue_publish, "remote_pair_shas", lambda session: {**baseline, "catalogue.json": "other"})
    with pytest.raises(RuntimeError, match="changed during local pass"):
        catalogue_publish.require_remote_baseline(data, checkpoint)
