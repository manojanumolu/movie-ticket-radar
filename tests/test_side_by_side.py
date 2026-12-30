"""The two workflows at the same time, as two processes in two checkouts of
one repository, each pushing its own work to ``main`` as its workflow does.
Offline: a local bare repository and a synthetic BookMyShow."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
import yaml

from monitor.models import Monitor, MonitorStatus, MovieRef, TheatreTarget
from platforms.request_gate import Cooldown
from tests.city import FILMS, READS, SHOWS, Site
from tests.origin import _git, template  # noqa: F401 - a fixture

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def workflow(name: str) -> dict:
    doc = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    doc["on"] = doc.get("on", doc.get(True))
    return doc


def watch(site: Site, name: str, film: dict, fmt: str, venue: str, interval: int) -> Monitor:
    main, *others = film["events"]
    movie = MovieRef("bookmyshow", main["code"], film["title"], "HYD", "hyderabad", "Hyderabad", film["language"],
                     variants=tuple((e["code"], e["format"]) for e in others),
                     source_url=f"https://in.bookmyshow.com/movies/hyderabad/{film['url']}/buytickets/{main['code']}")
    title, area = site.data["venues"][venue]
    return Monitor(id=name, movie=movie, targets=[TheatreTarget(venue, title, area, fmt)], interval_minutes=interval,
                   monitor_until=site.at + timedelta(days=3), notify_email="w@example.com", owner_uid=f"uid-{name}",
                   status=MonitorStatus.ACTIVE, date_codes=[main["dates"][0]])


@pytest.fixture
def main_branch(tmp_path, template):  # noqa: F811
    """``origin``: the code, and three saved monitors (2, 5 and 10 minutes)."""
    site = Site()
    films = {(f["title"], f["language"]): f for f in site.data["films"]}
    hexed, doomsday, scene = films["Hexed", "English"], films["Avengers: Doomsday", "English"], films["Hail Mary", "Malayalam"]
    on_sale = hexed["events"][1]["shows"][0]                       # a Dolby Cinema 3D show, on sale
    monitors = [watch(site, "dolby5", hexed, hexed["events"][1]["format"], on_sale[0], 5),
                watch(site, "wait2", doomsday, "Dolby Cinema", "ACAS", 2),
                watch(site, "wait10", scene, "IMAX", "ACAS", 10)]
    origin, seed = tmp_path / "origin.git", tmp_path / "seed"
    _git(tmp_path, "clone", "-q", "--bare", str(template), str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(seed))
    (seed / "data").mkdir(exist_ok=True)
    (seed / "data" / "monitors.json").write_text(json.dumps([m.to_dict() for m in monitors], indent=2), encoding="utf-8")
    _git(seed, "add", "data")
    _git(seed, "-c", "user.name=t", "-c", "user.email=t@localhost", "commit", "-q", "-m", "three monitors")
    _git(seed, "push", "-q", "origin", "HEAD:main")
    return site, origin


def run_both(tmp_path: Path, origin: Path, **env) -> tuple[dict, dict]:
    """Start both at once. ``({role: exit code}, {role: output})``."""
    shared = tmp_path / "shared"
    shared.mkdir()
    python = sys.executable
    if os.name == "nt":
        git = shutil.which("git")
        cygpath = shutil.which("cygpath")
        if cygpath is None and git is not None:
            candidate = Path(git).resolve().parent.parent / "usr" / "bin" / "cygpath.exe"
            if candidate.is_file():
                cygpath = str(candidate)
        if cygpath is not None:
            python = subprocess.check_output([cygpath, "-u", python], text=True).strip()
        else:
            drive, tail = os.path.splitdrive(python)
            if drive:
                python = f"/{drive[0].lower()}{tail.replace(os.sep, '/')}"
    bash = shutil.which("bash")
    if os.name == "nt" and shutil.which("git"):
        bundled = Path(shutil.which("git")).resolve().parent.parent / "bin" / "bash.exe"
        if bundled.is_file():
            bash = str(bundled)
    python_cmd = shlex.quote(python)
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("GITHUB_", "FIREBASE_", "GMAIL_", "TICKETRADAR_"))}
    clean |= {"GITHUB_REF_NAME": "main", "TICKETRADAR_LOCAL_JSON_STORE": "1", "PYTHONUNBUFFERED": "1",
              "TICKETRADAR_STATE_DIR": str(tmp_path / "markers"), **env}
    commit = next(s["run"] for s in workflow("catalogue-sync.yml")["jobs"]["sync"]["steps"] if s.get("name") == "Commit catalogue")
    commit = commit.replace("python -c", f"{python_cmd} -c")
    procs = {}
    for role in ("sync", "monitor"):
        checkout = tmp_path / role
        _git(tmp_path, "clone", "-q", str(origin), str(checkout))
        child = f"{python_cmd} tests/side_by_side_child.py {shlex.quote(role)} {shlex.quote(str(shared))}"
        # As the job does: the commit step runs whatever the sync ended with.
        script = child if role == "monitor" else f"{child}; code=$?\n( set -e\n{commit}\n) || exit 99\nexit $code"
        procs[role] = subprocess.Popen([bash or "bash", "-c", script], cwd=checkout, text=True, stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT,
                                       env=clean | {"TICKETRADAR_GATE_SPOOL": str(tmp_path / f"{role}.spool")})
    # Drain both pipes while the two children wait for each other's markers.
    # A full Windows pipe can otherwise stop a worker before its next marker.
    # This scenario performs dozens of actual local commits and pushes. Git
    # for Windows starts several processes per commit during the simulated hour.
    limit = 900 if os.name == "nt" else 200
    with ThreadPoolExecutor(max_workers=len(procs)) as pool:
        pending = {role: pool.submit(proc.communicate, timeout=limit) for role, proc in procs.items()}
        out = {role: task.result()[0] for role, task in pending.items()}
    return {role: p.returncode for role, p in procs.items()}, out


def on_main(tmp_path: Path, origin: Path) -> Path:
    _git(tmp_path, "clone", "-q", str(origin), str(tmp_path / "result"))
    return tmp_path / "result" / "data"


def test_a_full_sync_and_the_monitors_run_at_the_same_time(main_branch, tmp_path):
    site, origin = main_branch
    codes, out = run_both(tmp_path, origin)
    assert codes == {"sync": 0, "monitor": 0}, out["sync"][-1500:] + out["monitor"][-1500:]
    # The whole city, on main.
    data = on_main(tmp_path, origin)
    record = json.loads((data / "catalogue.json").read_text())["sync"]["hyderabad"]
    assert (record["outcome"], record["synced"], record["read"], record["percent"]) == ("complete", FILMS, READS, 100)
    movies = json.loads((data / "showtimes.json").read_text())["movies"]
    assert len(movies) == FILMS and sum(len(m["shows"]) for m in movies.values()) == SHOWS
    # And every check of every monitor at its own time, with its result there too.
    seen = json.loads((tmp_path / "shared" / "monitor.json").read_text())
    assert seen["failed_ticks"] == 0 and seen["pushed"] and seen["mails"] == [["dolby5", "TICKETS_LIVE"]]
    state = json.loads((data / "state.json").read_text())
    counts = {name: state[name]["check_count"] for name in ("wait2", "dolby5", "wait10")}
    assert counts == {"wait2": 25, "dolby5": 10, "wait10": 5}
    assert all(state[n]["success_count"] == counts[n] for n in counts)
    log = _git(origin, "log", "--format=%s", "main")
    assert "chore: sync movie catalogue [skip ci]" in log and len(re.findall(r"chore: monitoring state", log)) >= 2


def test_a_refusal_met_by_the_sync_holds_the_monitor_and_nothing_is_lost(main_branch, tmp_path):
    """Independent in everything but this: BookMyShow says stop, both stop."""
    site, origin = main_branch
    codes, out = run_both(tmp_path, origin, REFUSE_AT="100")
    assert codes == {"sync": 3, "monitor": 0}, out["sync"][-1500:] + out["monitor"][-1500:]
    data = on_main(tmp_path, origin)
    record = json.loads((data / "catalogue.json").read_text())["sync"]["hyderabad"]
    assert record["outcome"] == "incomplete" and record["read"] == 99 and record["status"] == "PARTIAL"
    assert record["not_attempted"] > 0 and "HTTP 429" in record["stopped"] and record["percent"] < 100
    stop = Cooldown.parse(json.loads((tmp_path / "shared" / "worker_runtime.bookmyshow_cooldown.local.json").read_text()))
    assert stop.until - site.at >= timedelta(hours=23)                       # Retry-After, a day
    state = json.loads((data / "state.json").read_text())
    assert 1 <= state["wait2"]["check_count"] < 25                                  # no request after the refusal


# â”€â”€ the workflows themselves â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
def test_the_two_workflows_have_nothing_in_common_but_the_repository():
    sync, monitor = workflow("catalogue-sync.yml"), workflow("bookmyshow-monitor.yml")
    assert sync["on"]["schedule"] == [{"cron": "0 1,7,13,19 * * *"}]
    assert sync["concurrency"] == {"group": "catalogue-sync", "cancel-in-progress": False}
    assert monitor["on"]["schedule"] == [{"cron": "*/5 * * * *"}]
    assert monitor["concurrency"] == {"group": "bookmyshow-monitor", "cancel-in-progress": False}
    [job] = sync["jobs"].values()
    runs = "\n".join(s.get("run", "") for s in job["steps"])
    assert "python sync_catalogue.py" in runs and "dispatches" not in runs and "needs" not in job
    text = (WORKFLOWS / "bookmyshow-monitor.yml").read_text(encoding="utf-8")
    assert "sync_catalogue" not in text and "python run_monitor.py --loop --max-minutes 50 --poll-seconds 30" in text
    worker = (ROOT / "monitor" / "worker.py").read_text(encoding="utf-8")
    assert "catalogue-sync.yml" not in worker


def test_an_incomplete_sync_is_committed_and_the_run_is_red():
    [job] = workflow("catalogue-sync.yml")["jobs"].values()
    steps = {s.get("name"): s for s in job["steps"]}
    assert steps["Commit catalogue"]["if"] == "${{ !cancelled() }}"
    assert "continue-on-error" not in steps["Sync catalogue"]
    assert steps["Sync catalogue"]["timeout-minutes"] < job["timeout-minutes"]       # cut short is still committed
