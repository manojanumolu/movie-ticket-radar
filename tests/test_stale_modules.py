"""A deploy pulled into a running Streamlit server must not run the new
``app.py`` against the old project modules.

Production, 14 Dec 2026: after PR #33 was pulled into the running app, Home
failed with ``AttributeError: module 'ui.home' has no attribute
'live_status'`` (app.py line 816) until the app was rebooted. Streamlit had
re-read app.py from disk but kept the old ``ui.home`` in ``sys.modules``.
"""

from __future__ import annotations

import ast
import os
import sys
import textwrap
from pathlib import Path

import pytest

from ui import stale_modules

ROOT = Path(__file__).resolve().parent.parent


def _write(path: Path, text: str, *, bump: int = 0) -> None:
    path.write_text(textwrap.dedent(text))
    if bump:
        st = path.stat()
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + bump * 1_000_000_000))


@pytest.fixture
def toy(tmp_path, monkeypatch):
    """A tiny project ``toyapp`` with a ``toyapp.home`` module, importable."""
    pkg = tmp_path / "toyapp"
    pkg.mkdir()
    _write(pkg / "__init__.py", "")
    _write(pkg / "home.py", 'def old_status():\n    return "old"\n')
    monkeypatch.syspath_prepend(str(tmp_path))
    yield tmp_path
    for name in [n for n in sys.modules if n == "toyapp" or n.startswith("toyapp.")]:
        sys.modules.pop(name, None)
    holder = sys.modules.get(stale_modules.REGISTRY)
    for name in ("toyapp", "toyapp.home"):
        if holder is not None:
            holder.__dict__.get("times", {}).pop(name, None)


def _deploy(root: Path) -> None:
    """What the PR did: ui.home gained live_status (written later, new mtime)."""
    _write(root / "toyapp" / "home.py",
           'def old_status():\n    return "old"\n\ndef live_status():\n    return "new"\n', bump=5)


def test_without_the_guard_the_old_module_stays_loaded(toy):
    """The production failure, reproduced: the import after the deploy binds
    the module already in sys.modules."""
    from toyapp import home
    _deploy(toy)
    from toyapp import home as again
    assert again is home
    with pytest.raises(AttributeError, match="live_status"):
        again.live_status()


def test_a_changed_project_file_reloads_the_project_modules(toy):
    from toyapp import home
    stale_modules.remember(str(toy))
    _deploy(toy)

    dropped = stale_modules.drop_stale(str(toy))

    assert dropped == ["toyapp", "toyapp.home"]
    from toyapp import home as fresh
    assert fresh is not home
    assert fresh.live_status() == "new"


def test_unchanged_files_reload_nothing(toy):
    from toyapp import home
    stale_modules.remember(str(toy))
    for _ in range(3):
        assert stale_modules.drop_stale(str(toy)) == []
    from toyapp import home as same
    assert same is home


def test_a_module_reloaded_by_streamlit_itself_is_not_dropped_again(toy):
    """Streamlit's own watcher may already have evicted and re-imported it:
    the fresh module object is recorded afresh, not taken for stale."""
    from toyapp import home
    stale_modules.remember(str(toy))
    _deploy(toy)
    sys.modules.pop("toyapp.home")
    sys.modules.pop("toyapp")
    from toyapp import home as reloaded
    assert reloaded is not home
    assert stale_modules.drop_stale(str(toy)) == []
    assert stale_modules.drop_stale(str(toy)) == []


def test_the_app_script_runs_the_deployed_module_on_its_next_run(toy):
    """End to end through Streamlit's script runner: the same session runs
    the script, the module is deployed underneath it, the next run shows the
    deployed code — no reboot."""
    from streamlit.testing.v1 import AppTest

    script = toy / "toy_app.py"
    _write(script, f"""
        import sys
        import streamlit as st
        sys.path.insert(0, {str(ROOT)!r})
        from ui import stale_modules
        stale_modules.drop_stale({str(toy)!r})
        from toyapp import home
        stale_modules.remember({str(toy)!r})
        st.write(home.live_status() if hasattr(home, "live_status") else home.old_status())
    """)
    at = AppTest.from_file(str(script), default_timeout=30).run()
    assert not at.exception
    assert at.markdown[0].value == "old"

    _deploy(toy)
    at.run()
    assert not at.exception
    assert at.markdown[0].value == "new"


def test_tests_and_environments_are_not_project_modules():
    import ui.home  # noqa: F401
    names = stale_modules.project_modules()
    assert "ui.home" in names and "ui.stale_modules" in names
    assert not [n for n in names if n.startswith("tests.") or n.startswith("conftest")]
    assert "streamlit" not in names and "pytest" not in names


def test_app_drops_stale_modules_before_its_first_project_import():
    """The guard must run before app.py binds any project module, and record
    the times after the last one."""
    tree = ast.parse((ROOT / "app.py").read_text())
    body = tree.body
    project = ("auth", "config", "monitor", "notifications", "platforms", "ui")

    def imports_project(node) -> bool:
        return isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] in project

    def calls(node, attr) -> bool:
        return (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
                and getattr(node.value.func, "attr", "") == attr)

    first_project = next(i for i, n in enumerate(body) if imports_project(n))
    assert [a.name for a in body[first_project].names] == ["stale_modules"]
    assert calls(body[first_project + 1], "drop_stale")
    last_project = max(i for i, n in enumerate(body) if imports_project(n))
    assert calls(body[last_project + 1], "remember")
