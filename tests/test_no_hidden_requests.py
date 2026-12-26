"""One door to BookMyShow, and nothing that opens it by the back.

Which code may send, what may start a worker, and what the supervisor does
with a monitor workflow the owner switched off. Offline."""

from __future__ import annotations

import ast
import re
from datetime import timedelta
from pathlib import Path

import pytest
import yaml

from monitor import supervisor as sup
from tests.test_supervisor import T0, Monitor, World

EXPLORER = "    return BookMyShowProvider(session=GatedSession(build_session(), bucket, slots))"
ROOT = Path(__file__).resolve().parent.parent
SOURCES = [p for p in ROOT.rglob("*.py") if not {"tests", "node_modules", "worker_candidate", ".venv", "venv"}
           & set(p.relative_to(ROOT).parts)]
WORKFLOWS = sorted((ROOT / ".github/workflows").glob("*.yml"))


# ── the door ───────────────────────────────────────────────────────────────
def test_only_one_function_sends_to_bookmyshow():
    """Every ``.get``/``.post``/``.request`` on a ticketing session."""
    senders = {}
    for path in SOURCES:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for func in ast.walk(tree):
            if isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for call in ast.walk(func):
                    if (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                            and call.func.attr in {"get", "post", "request", "head", "send"}
                            and re.fullmatch(r"(self\._?session|session|requests|_?SESSION|http)",
                                             ast.unparse(call.func.value))):
                        senders.setdefault(path.relative_to(ROOT).as_posix(), set()).add(func.name)
    assert senders.pop("platforms/bookmyshow.py") == {"_send"}
    # Everything else that opens a connection, by name; none knows BookMyShow's address.
    for name in senders:
        assert "bookmyshow.com" not in (ROOT / name).read_text(encoding="utf-8"), name


def test_who_can_build_a_ticketing_session():
    users = {p.relative_to(ROOT).as_posix() for p in SOURCES if re.search(r"\bbuild_session\(", p.read_text("utf-8"))}
    assert users == {"platforms/http.py", "platforms/bookmyshow.py", "explorer/source.py"}, users
    # The Explorer only hands it to the provider, whose ``_send`` asks the gate.
    text = (ROOT / "explorer/source.py").read_text(encoding="utf-8")
    assert re.findall(r".*build_session\(.*", text) == [EXPLORER]


def test_no_other_client_library_and_no_browser():
    text = {p: p.read_text(encoding="utf-8") for p in SOURCES}
    banned = r"^\s*(import|from) (httpx|aiohttp|cloudscraper|curl_cffi|selenium|undetected_chromedriver|tls_client)\b"
    assert [p.name for p, t in text.items() if re.search(banned, t, re.M)] == []


# ── what may start a worker ────────────────────────────────────────────────
def test_nothing_can_switch_a_workflow_on():
    for path in [*SOURCES, *WORKFLOWS]:
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"workflows?/[^\"'\s]*/(enable|disable)\b|gh workflow (enable|disable)|\.enable\(\)", text), path


#: Every workflow that is started by a clock or by another run, and what it
#: is allowed to start.
STARTS = {"bookmyshow-monitor.yml": {"monitor-supervisor.yml"}, "catalogue-sync.yml": {"bookmyshow-monitor.yml"},
          "resolve-movie.yml": {"bookmyshow-monitor.yml"}, "bms-diagnose.yml": {"bookmyshow-monitor.yml"}}


def test_the_workflows_that_start_others_are_known():
    found = {}
    for path in WORKFLOWS:
        for target in re.findall(r"actions/workflows/([\w-]+\.yml)/dispatches", path.read_text(encoding="utf-8")):
            found.setdefault(path.name, set()).add(target)
        on = yaml.safe_load(path.read_text(encoding="utf-8"))[True]
        assert "workflow_run" not in on and "repository_dispatch" not in on, path.name
    assert found == STARTS


@pytest.mark.parametrize("name", ["monitor-supervisor.yml", "monitor-watchdog.yml"])
def test_the_two_watchers_only_run_their_own_module(name):
    job, = yaml.safe_load((ROOT / ".github/workflows" / name).read_text(encoding="utf-8"))["jobs"].values()
    runs = [s["run"] for s in job["steps"] if "run" in s]
    assert runs[1:] == [f"python -m monitor.{name.split('-')[1][:-4]}"] and runs[0].startswith("pip install")


@pytest.mark.parametrize("module", ["supervisor", "watchdog"])
def test_a_watcher_does_nothing_while_access_is_off(module, monkeypatch, capsys):
    """The switch as it is in the repository: no store, no GitHub, no mail."""
    import importlib

    from platforms import access

    monkeypatch.setattr(access, "BOOKMYSHOW_APPROVED", False)
    watcher = importlib.import_module(f"monitor.{module}")
    for name in ("github", "_read_store", "supervise", "run"):
        if hasattr(watcher, name):
            monkeypatch.setattr(watcher, name, lambda *_a, **_k: pytest.fail("it did something"))
    assert watcher.main() == 0 and access.PAUSED in capsys.readouterr().out


def test_neither_watcher_can_reach_bookmyshow():
    """They ask the store and GitHub. Neither has a provider to ask with."""
    for name in ("supervisor", "watchdog"):
        assert not re.search(r"get_provider|build_session|BookMyShowProvider\(|before_request",
                             (ROOT / f"monitor/{name}.py").read_text(encoding="utf-8")), name


# ── a monitor workflow that is switched off ────────────────────────────────
def dead(**kw):
    """The chain died an hour ago and nothing runs."""
    world = World(last_check=T0 - timedelta(hours=1), **kw)
    world.now += timedelta(hours=1)
    return world


@pytest.mark.parametrize("state", ["disabled_manually", "disabled_inactivity", "deleted"])
def test_no_run_is_asked_of_a_switched_off_workflow_and_the_owner_is_told_once(state):
    world = dead()
    world.workflow_state = state
    for _ in range(4):                                       # two hours of scheduled supervisors
        outcome = world.supervise(after_run_id=None)
        assert outcome.verdict == "outage" and outcome.recoveries == 0
        world.now += timedelta(minutes=30)
    assert world.dispatches == [] and len(world.issues) == 1 and len(world.mail) == 1
    assert "switched off in GitHub" in world.issues[0]["body"]


def test_a_workflow_switched_on_again_is_recovered_as_before():
    world = dead()
    world.recovery_that_checks()
    assert world.supervise(after_run_id=None).verdict == "recovered" and len(world.dispatches) == 1


def test_a_state_github_does_not_tell_starts_nothing():
    world = dead()
    world.workflow_state = None
    assert world.supervise(after_run_id=None).verdict == "outage" and world.dispatches == []


def test_runs_that_succeed_at_once_without_a_check_are_a_loop():
    """What a worker without permission to ask looks like: green and useless."""
    world = dead()

    def ends_at_once():
        world.add_run(number=1200 + len(world.dispatches), status="completed", conclusion="success")
    world.on_dispatch = ends_at_once
    for _ in range(3):
        world.supervise(after_run_id=None)
        world.now += timedelta(minutes=5)
    assert len(world.dispatches) == 3                        # and not two more with every run


def test_no_running_monitor_is_no_reason_to_start_one():
    world = dead(monitors=[Monitor(running=False)])
    world.workflow_state = "disabled_manually"
    assert world.supervise(after_run_id=None).verdict == "idle"
    assert world.dispatches == [] and world.issues == [] and world.mail == []
