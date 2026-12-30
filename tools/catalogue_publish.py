"""Publish a verified pair of public catalogue files in one Git commit.

This module never runs implicitly. A personal host must opt in after the
provider and deployment decisions have been approved. It does not publish
monitor state, credentials, or other local files.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path

import requests

from config.store import DATA_DIR

REPO = "manojanumolu/movie-ticket-radar"
BRANCH = "main"
FILES = ("catalogue.json", "showtimes.json")


def _api(session, method: str, path: str, *, data=None):
    response = session.request(method, f"https://api.github.com/repos/{REPO}/{path}",
                               json=data, timeout=20)
    response.raise_for_status()
    return response.json() if response.content else {}


def validated_pair(data_dir: Path = DATA_DIR) -> dict[str, bytes]:
    """Read only the two public files, rejecting an incomplete city sync."""
    bodies = {name: (data_dir / name).read_bytes() for name in FILES}
    catalogue = json.loads(bodies["catalogue.json"])
    json.loads(bodies["showtimes.json"])
    city = catalogue.get("sync", {}).get("hyderabad", {})
    if city.get("outcome") != "complete" or city.get("status") != "OK":
        raise ValueError("Hyderabad catalogue is not complete; publication refused")
    return bodies


def _blob_sha(body: bytes) -> str:
    return hashlib.sha1(f"blob {len(body)}\0".encode("ascii") + body).hexdigest()


def remote_pair_shas(session) -> dict[str, str]:
    """Read both blobs from one immutable commit tree, never two moving URLs."""
    head = _api(session, "GET", f"git/ref/heads/{BRANCH}")["object"]["sha"]
    commit = _api(session, "GET", f"git/commits/{head}")
    root = _api(session, "GET", f"git/trees/{commit['tree']['sha']}")
    data = next(row for row in root["tree"] if row["path"] == "data" and row["type"] == "tree")
    files = _api(session, "GET", f"git/trees/{data['sha']}")
    blobs = {row["path"]: row["sha"] for row in files["tree"] if row["type"] == "blob"}
    return {"head": head, **{name: blobs[name] for name in FILES}}


def require_remote_baseline(data_dir: Path = DATA_DIR, checkpoint: Path | None = None) -> dict[str, str]:
    """Resume a partial pass only against the hosted pair it started from."""
    token = os.environ.get("TICKETRADAR_PUBLISH_TOKEN")
    if not token:
        raise RuntimeError("Catalogue publication requires TICKETRADAR_PUBLISH_TOKEN")
    with _authorized_session(token) as session:
        remote = remote_pair_shas(session)
    local = {name: _blob_sha((data_dir / name).read_bytes()) for name in FILES}
    if all(local[name] == remote[name] for name in FILES):
        return remote
    if checkpoint is None or not checkpoint.exists():
        raise RuntimeError("Local catalogue differs from hosted main; reconcile the public pair first")
    saved = json.loads(checkpoint.read_text(encoding="utf-8"))
    if any(saved.get(name) != remote[name] for name in FILES):
        raise RuntimeError("Hosted catalogue changed during local pass; publication refused")
    city = json.loads((data_dir / "catalogue.json").read_text(encoding="utf-8")).get("sync", {}).get("hyderabad", {})
    if city.get("outcome") not in ("incomplete", "complete"):
        raise RuntimeError("Local pair changed without a recorded pass; publication refused")
    return remote


def publish_pair(session, bodies: dict[str, bytes], *, expected_remote: dict[str, str]) -> str:
    """Create a data-only commit; reject a concurrent branch advance."""
    if set(bodies) != set(FILES):
        raise ValueError("Exactly the public catalogue pair is required")
    if remote_pair_shas(session) != expected_remote:
        raise RuntimeError("Hosted catalogue advanced during sync; publication refused")
    head = expected_remote["head"]
    parent = _api(session, "GET", f"git/commits/{head}")
    blobs = {}
    for name in FILES:
        blobs[name] = _api(session, "POST", "git/blobs", data={
            "content": base64.b64encode(bodies[name]).decode("ascii"),
            "encoding": "base64",
        })["sha"]
    tree = _api(session, "POST", "git/trees", data={
        "base_tree": parent["tree"]["sha"],
        "tree": [{"path": f"data/{name}", "mode": "100644", "type": "blob", "sha": blobs[name]}
                 for name in FILES],
    })["sha"]
    if tree == parent["tree"]["sha"]:
        return head
    commit = _api(session, "POST", "git/commits", data={
        "message": "chore: publish permitted catalogue [skip ci]",
        "tree": tree, "parents": [head],
    })["sha"]
    # Non-force update fails if main advanced while this commit was prepared.
    _api(session, "PATCH", f"git/refs/heads/{BRANCH}", data={"sha": commit, "force": False})
    return commit


def _authorized_session(token: str):
    session = requests.Session()
    session.headers.update({"Authorization": f"Bearer {token}",
                            "Accept": "application/vnd.github+json",
                            "X-GitHub-Api-Version": "2022-11-28"})
    return session


def publish_current(*, expected_remote: dict[str, str], data_dir: Path = DATA_DIR) -> str:
    if os.environ.get("TICKETRADAR_PUBLISH_ENABLED") != "1":
        raise RuntimeError("Catalogue publication requires TICKETRADAR_PUBLISH_ENABLED=1")
    token = os.environ.get("TICKETRADAR_PUBLISH_TOKEN")
    if not token:
        raise RuntimeError("Catalogue publication requires TICKETRADAR_PUBLISH_TOKEN")
    bodies = validated_pair(data_dir)
    with _authorized_session(token) as session:
        return publish_pair(session, bodies, expected_remote=expected_remote)
