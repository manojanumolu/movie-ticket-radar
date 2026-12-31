"""Functional results and dependency advisories are reported apart, and an
open advisory can never look solved (dependency-audit.yml)."""
from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from packaging.requirements import Requirement

from tools import dependency_fixes as fixes

ROOT = Path(__file__).resolve().parents[1]
FLOWS = ROOT / ".github/workflows"
TESTS, AUDIT = ((FLOWS / name).read_text(encoding="utf-8") for name in ("tests.yml", "dependency-audit.yml"))
LOCK = "ci/requirements-dev.lock"


def test_the_tests_workflow_keeps_every_functional_job_and_audits_nothing():
    assert set(yaml.safe_load(TESTS)["jobs"]) == {
        "pytest", "windows-filelock", "candidate-pytest", "engine", "firebase-emulators", "worker-image"}
    assert "pip-audit" not in TESTS


def test_a_slow_runner_does_not_cut_the_suites_off():
    """On 27 December 2026 a job was cancelled at 20 minutes with 81 % passed
    and nothing failed: the same suite takes 10 to 20, depending on the
    runner. A test that hangs is ended by its own limit, not by the job's."""
    jobs = yaml.safe_load(TESTS)["jobs"]
    for name in ("pytest", "candidate-pytest"):
        assert jobs[name]["timeout-minutes"] >= 30, name
        assert re.search(r"python -m pytest -q --timeout=300\b", jobs[name]["steps"][-1]["run"]), name


def test_the_audit_covers_both_locks_and_cannot_be_green_with_an_open_advisory():
    flow = yaml.safe_load(AUDIT)
    assert set(flow["jobs"]) == {"worker-dependency-audit", "app-dependency-audit"}
    assert flow["permissions"] == {"contents": "read"} and "secrets." not in AUDIT
    for lock, job in zip(("worker", "dev"), flow["jobs"].values()):
        runs = [s for s in job["steps"] if "pip-audit" in s.get("run", "")]
        assert [s["run"] for s in runs] == [
            f"pip-audit --require-hashes -r ci/requirements-{lock}.lock --progress-spinner off"]
        assert "if" not in runs[0] and "if" not in job
        hint = job["steps"][-1]
        assert hint["if"] == "failure()" and hint["run"].endswith(f"ci/requirements-{lock}.lock")
    for text in (TESTS, AUDIT):
        assert not re.search(r"--ignore-vuln|continue-on-error|\|\| *true", text)


def test_the_audit_runs_on_changes_and_every_day():
    on = yaml.safe_load(AUDIT)[True]                       # YAML reads the key "on" as true
    assert {"push", "pull_request", "schedule", "workflow_dispatch"} == set(on)
    assert [re.fullmatch(r"\d+ \d+ \* \* \*", c["cron"]) is not None for c in on["schedule"]] == [True]


def index(releases: dict[str, list]):
    """PyPI, with each release's open advisories."""
    def get(path):
        name, _, version = path.partition("/")
        if version:
            return {"vulnerabilities": releases[version]}
        return {"releases": {v: [{"yanked": v == "13.0.2"}] for v in releases}}
    return get


OPEN, WITHDRAWN = [{"id": "GHSA-x", "withdrawn": None}], [{"id": "GHSA-x", "withdrawn": "2026-12-25"}]
FOUND = [{"name": "pillow", "version": "13.0.0", "vulns": [{"id": "GHSA-x", "aliases": ["CVE-2026-137940"]}]}]


@pytest.mark.parametrize("releases, said, names", [
    ({"12.3.0": [], "13.0.0": OPEN}, "NO FIX YET", ""),                                  # older is no fix
    ({"13.0.0": OPEN, "13.1.0": OPEN}, "NO FIX YET", ""),                                # newer, still affected
    ({"13.0.0": OPEN, "13.0.2": [], "13.1.0rc1": []}, "NO FIX YET", ""),                 # yanked; not final
    ({"13.0.0": OPEN, "13.1.0": OPEN, "13.1.1": [], "13.2.0": []}, "FIX AVAILABLE", "pillow 13.1.1"),
    ({"13.0.0": OPEN, "13.1.0": WITHDRAWN}, "FIX AVAILABLE", "pillow 13.1.0"),
    ({"13.0.0": OPEN, "14.0.0": []}, "FIX NOT USABLE YET", "streamlit 1.67.0 needs pillow<14"),
])
def test_a_fixed_release_is_noticed_only_when_it_is_one(releases, said, names):
    lines = fixes.report(LOCK, FOUND, index(releases),
                         lambda name: [("streamlit 1.67.0", Requirement("pillow<14"))])
    assert len(lines) == 1 and lines[0].startswith(said) and names in lines[0]
    assert "CVE-2026-137940" in lines[0] and ("uv pip compile" in lines[0]) == (said == "FIX AVAILABLE")


def test_what_streamlit_allows_is_read_from_the_installed_packages():
    assert any(by.lower().startswith("streamlit ") for by, _ in fixes.limits("Pillow"))


def test_the_app_never_loads_the_vulnerable_part_of_pillow():
    """CVE-2026-137940 is in ImageMath: neither the page nor Streamlit uses it."""
    code = ("import sys, PIL.Image, streamlit.elements.lib.image_utils, ui.home, ui.flow, ui.detail, ui.login; "
            "sys.exit('PIL.ImageMath' in sys.modules)")
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr[-800:]
    page = Path(importlib.util.find_spec("streamlit").origin).parent
    ours = subprocess.run(["git", "ls-files", "*.py"], cwd=ROOT, capture_output=True, text=True).stdout.split()
    read = [*page.rglob("*.py"), *(ROOT / p for p in ours if p not in {"tests/test_dependency_audit.py"})]
    assert len(read) > 500 and not [p for p in read if "ImageMath" in p.read_text(encoding="utf-8")]
