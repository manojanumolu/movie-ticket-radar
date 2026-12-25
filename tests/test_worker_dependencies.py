"""The worker's lock holds what the worker imports, and no page packages.

Streamlit and what it brings (Pillow, pandas, …) are not installed on the
runner that holds the production credentials. These tests run every program a
workflow starts, in a process where those packages cannot be imported.
"""
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
#: Pinned in the dev lock (the app's own requirements) and not in the worker's.
PAGE_ONLY = ("streamlit", "watchdog", "PIL", "pandas", "numpy", "pyarrow", "altair", "tornado", "starlette")

BLOCK = f"""
import sys
class Refuse:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in {PAGE_ONLY!r}:
            raise ModuleNotFoundError(f"No module named {{name!r}}", name=name)
sys.meta_path.insert(0, Refuse())
sys.path.insert(0, {str(ROOT)!r}); sys.path.insert(0, {str(ROOT / "tools")!r})
"""


def names(path: str) -> set[str]:
    return {m.group(1).lower().replace("_", "-")
            for m in re.finditer(r"(?m)^([A-Za-z0-9_.-]+)==", (ROOT / path).read_text())}


def ranges(path: str) -> set[str]:
    return {line.strip() for line in (ROOT / path).read_text().splitlines()
            if line.strip() and not line.startswith(("#", "-r"))}


def programs() -> list[str]:
    """Every Python file a workflow that installs the worker lock runs."""
    found = set()
    for flow in (ROOT / ".github/workflows").glob("*.yml"):
        text = flow.read_text(encoding="utf-8")
        if "requirements-worker.lock" in text and flow.name != "tests.yml":
            found |= set(re.findall(r"python3? ((?:[\w-]+/)*[\w-]+\.py)", text))
            found |= {m.replace(".", "/") + ".py" for m in re.findall(r"python3? -m ([a-z_]+(?:\.[a-z_]+)+)", text)}
    # What bms_requests.py starts beside the segment.
    return sorted(found | {"sync_catalogue.py", "resolve_movie.py", "tools/bms_diagnose.py"})


def test_the_worker_lock_is_the_app_requirements_without_the_page():
    app, worker = ranges("requirements.txt"), ranges("ci/requirements-worker.in")
    assert app - worker == {"streamlit>=1.42,<2", "watchdog>=6.0,<7"} and worker <= app


def test_the_worker_lock_holds_no_page_package_and_the_app_lock_is_audited():
    worker, dev = names("ci/requirements-worker.lock"), names("ci/requirements-dev.lock")
    assert not worker & {"streamlit", "pillow", "pandas", "numpy", "pyarrow", "watchdog"}
    assert {"requests", "curl-cffi", "pygithub", "tzdata", "google-auth"} <= worker <= dev
    tests = (ROOT / ".github/workflows/tests.yml").read_text(encoding="utf-8")
    for lock in ("worker", "dev"):
        assert f"pip-audit --require-hashes -r ci/requirements-{lock}.lock" in tests
    assert "--ignore-vuln" not in tests


@pytest.mark.parametrize("path", programs())
def test_every_worker_program_loads_without_the_page_packages(path):
    code = BLOCK + f"import runpy; runpy.run_path({str(ROOT / path)!r}, run_name='loaded')"
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr[-800:]


def test_the_streamlit_fallbacks_answer_quietly_when_it_is_missing(monkeypatch):
    code = BLOCK + """
import os
for name in ("GH_TOKEN", "GITHUB_TOKEN", "GMAIL_ADDRESS", "GMAIL_APP_PASSWORD"):
    os.environ.pop(name, None)
from config import store
from monitor import state
from notifications import email
assert store.github_token() == ""
assert email.is_configured() is False
state._scope_provider = lambda: None
"""
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr[-800:]
