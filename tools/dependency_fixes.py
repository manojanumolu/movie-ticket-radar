"""For each vulnerable pinned package: is a release without known
vulnerabilities out, and may it be installed here?

Run by dependency-audit.yml after ``pip-audit`` has failed. It only informs:
the verdict stays ``pip-audit``'s, and this never turns a red job green.

    python tools/dependency_fixes.py ci/requirements-dev.lock
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from importlib import metadata
from typing import Any, Callable

import requests
from packaging.requirements import InvalidRequirement, Requirement
from packaging.version import InvalidVersion, Version

PYPI = "https://pypi.org/pypi"


def findings(lock: str) -> list[dict[str, Any]]:
    """pip-audit's own findings: ``[{"name", "version", "vulns"}]``."""
    done = subprocess.run(["pip-audit", "--require-hashes", "-r", lock, "--progress-spinner", "off",
                           "--format", "json"], capture_output=True, text=True, timeout=300)
    return [d for d in json.loads(done.stdout)["dependencies"] if d.get("vulns")]


def pypi(path: str) -> dict[str, Any]:
    answer = requests.get(f"{PYPI}/{path}/json", timeout=20)
    answer.raise_for_status()
    return answer.json()


def limits(name: str) -> list[tuple[str, Requirement]]:
    """What the installed packages allow for ``name``."""
    found = []
    for dist in metadata.distributions():
        for text in dist.requires or ():
            try:
                need = Requirement(text)
            except InvalidRequirement:
                continue
            if _same(need.name, name) and (need.marker is None or need.marker.evaluate({"extra": ""})):
                found.append((f"{dist.metadata['Name']} {dist.version}", need))
    return found


def _same(a: str, b: str) -> bool:
    return re.sub(r"[-_.]+", "-", a).lower() == re.sub(r"[-_.]+", "-", b).lower()


def clean_releases(name: str, version: str, get: Callable[[str], dict[str, Any]] = pypi) -> list[str]:
    """Final releases newer than ``version`` with no open advisory on PyPI, oldest first."""
    newer = []
    for text, files in get(name)["releases"].items():
        try:
            v = Version(text)
        except InvalidVersion:
            continue
        if v > Version(version) and not v.is_prerelease and any(not f.get("yanked") for f in files):
            newer.append((v, text))
    return [text for _, text in sorted(newer)
            if not [a for a in get(f"{name}/{text}")["vulnerabilities"] if not a.get("withdrawn")]]


def report(lock: str, found: list[dict[str, Any]], get: Callable[[str], dict[str, Any]] = pypi,
           allowed: Callable[[str], list[tuple[str, Requirement]]] = limits) -> list[str]:
    lines = []
    for item in found:
        name, version = item["name"], item["version"]
        ids = ", ".join(sorted({min([v["id"], *(v.get("aliases") or ())]) for v in item["vulns"]}))   # CVE before GHSA
        head = f"{name} {version} ({ids})"
        clean, needs = clean_releases(name, version, get), allowed(name)
        fits = [v for v in clean if all(need.specifier.contains(v) for _, need in needs)]
        if fits:
            lines.append(f"FIX AVAILABLE: {head}: {name} {fits[0]} has no known vulnerability and fits. "
                         f"Read the advisory, then: uv pip compile {lock.removesuffix('.lock')}.in "
                         f"--python-version 3.12 --generate-hashes --no-header --upgrade-package {name} -o {lock}")
        elif clean:
            who = ", ".join(f"{by} needs {name}{need.specifier}" for by, need in needs
                            if not need.specifier.contains(clean[-1]))
            lines.append(f"FIX NOT USABLE YET: {head}: {name} {clean[-1]} has no known vulnerability, but {who}.")
        else:
            lines.append(f"NO FIX YET: {head}: every newer release, if any, is affected too. The advisory stays open.")
    return lines


def main(argv: list[str]) -> int:
    lines = report(argv[1], findings(argv[1]))
    for line in lines:
        print(f"::{'warning' if line.startswith('FIX') else 'notice'}::{line}")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as out:
            out.write("".join(f"- {line}\n" for line in lines))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
