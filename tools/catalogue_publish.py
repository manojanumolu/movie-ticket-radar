"""Publish a verified pair of public catalogue files in one Git commit.

This module never runs implicitly. A personal host must opt in after the
provider and deployment decisions have been approved. It does not publish
monitor state, credentials, or other local files.
"""

from __future__ import annotations

import base64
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


def publish_pair(session, bodies: dict[str, bytes]) -> str:
    """Create a data-only commit; reject a concurrent branch advance."""
    if set(bodies) != set(FILES):
        raise ValueError("Exactly the public catalogue pair is required")
    head = _api(session, "GET", f"git/ref/heads/{BRANCH}")["object"]["sha"]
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


def publish_current(data_dir: Path = DATA_DIR) -> str:
    if os.environ.get("TICKETRADAR_PUBLISH_ENABLED") != "1":
        raise RuntimeError("Catalogue publication requires TICKETRADAR_PUBLISH_ENABLED=1")
    token = os.environ.get("TICKETRADAR_PUBLISH_TOKEN")
    if not token:
        raise RuntimeError("Catalogue publication requires TICKETRADAR_PUBLISH_TOKEN")
    bodies = validated_pair(data_dir)
    with requests.Session() as session:
        session.headers.update({"Authorization": f"Bearer {token}",
                                "Accept": "application/vnd.github+json",
                                "X-GitHub-Api-Version": "2022-11-28"})
        return publish_pair(session, bodies)
