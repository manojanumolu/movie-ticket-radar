"""The five-minute single-pass monitor: one pass per run, no overlap, no
refusal bypass, and the city-listing throttle kept between runs."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

import subprocess

from monitor import discovery

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"


def load(name):
    doc = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    doc["on"] = doc.pop(True, doc.get("on"))
    return doc


# ── the workflow ──────────────────────────────────────────────────────────
MONITOR_ID_IN_ENV_BASELINE = b"""          # Dispatch inputs reach the shell as variables, never spliced into
          # the command. On a push or schedule run they are simply empty.
          DISPATCHED: ${{ github.event_name == 'workflow_dispatch' }}
          INPUT_FORCE: ${{ inputs.force }}
          INPUT_DRY_RUN: ${{ inputs.dry_run }}
          INPUT_MONITOR_ID: ${{ inputs.monitor_id }}
        run: |
          args=()
          if [ "$DISPATCHED" = "true" ]; then
            [ "$INPUT_FORCE" = "true" ] && args+=(--force)
            [ "$INPUT_DRY_RUN" = "true" ] && args+=(--dry-run)
            [ -n "$INPUT_MONITOR_ID" ] && args+=(--monitor "$INPUT_MONITOR_ID")
          fi"""
MONITOR_ID_FROM_EVENT = b"""          # Dispatch inputs reach the shell as variables, never spliced into
          # the command. On a push or schedule run they are simply empty.
          # The monitor ID is not one of them: a step's env is printed in the
          # public log. run_monitor.py reads it from the event file, masks it
          # and validates it (--monitor-from-event).
          DISPATCHED: ${{ github.event_name == 'workflow_dispatch' }}
          INPUT_FORCE: ${{ inputs.force }}
          INPUT_DRY_RUN: ${{ inputs.dry_run }}
        run: |
          args=()
          if [ "$DISPATCHED" = "true" ]; then
            [ "$INPUT_FORCE" = "true" ] && args+=(--force)
            [ "$INPUT_DRY_RUN" = "true" ] && args+=(--dry-run)
            args+=(--monitor-from-event)
          fi"""


#: The third authorized difference: the token may open the GitHub issue that
#: carries a ticket alert Gmail could not confirm (notifications.fallback).
ISSUES_BASELINE = b"  actions: write    # dispatch the next segment\n"
ISSUES_GRANTED = ISSUES_BASELINE + (
    b"  issues: write     # email safeguard: a ticket alert Gmail could not confirm goes to a GitHub issue\n")


#: The fourth authorized difference: the runner for BookMyShow work the
#: credential-free workflows request (tools/bms_requests.py), started before
#: the segment and finished after it — so that work passes the shared
#: rate-limit gate this job alone can reach. Pinned byte for byte.
REQUESTS_START = b"      - name: Start requested BookMyShow work\n"
REQUESTS_FINISH = b"      - name: Finish requested BookMyShow work\n"
SEGMENT_STEP = b"      - name: Run monitor segment\n"
REQUESTS_START_SHA256 = "c08f37712d07f4ff5cb22acc7506d791222d36638fc048f941249775f8e75370"
REQUESTS_FINISH_SHA256 = "02a34a6028d773d8538f737522ba80e388f5a9bcbefc09a1b6c6b7157ed45e16"


def _without_request_runner(current: bytes) -> bytes:
    import hashlib

    start, segment = current.index(REQUESTS_START), current.index(SEGMENT_STEP)
    finish, publication = current.index(REQUESTS_FINISH), current.index(b"      - name: Commit state\n")
    assert start < segment < finish < publication
    assert hashlib.sha256(current[start:segment]).hexdigest() == REQUESTS_START_SHA256
    assert hashlib.sha256(current[finish:publication]).hexdigest() == REQUESTS_FINISH_SHA256
    return current[:start] + current[segment:finish] + current[publication:]


def test_the_request_runner_gets_the_gate_credential_and_nothing_else():
    job = load("bookmyshow-monitor.yml")["jobs"]["check"]
    [start] = [s for s in job["steps"] if s.get("name") == "Start requested BookMyShow work"]
    assert set(start["env"]) == {"FIREBASE_PROJECT_ID", "FIREBASE_SERVICE_ACCOUNT", "TZ"}     # no mail, no token
    assert "tools/bms_requests.py serve" in start["run"] and "${{" not in start["run"]
    [finish] = [s for s in job["steps"] if s.get("name") == "Finish requested BookMyShow work"]
    assert "env" not in finish and finish["continue-on-error"] is True


SUPERVISED_OUTPUT = b"""    outputs:
      supervised: ${{ steps.supervise.outputs.dispatched }}

"""


def test_the_monitor_workflow_is_the_proven_baseline_segment_loop():
    """Keep the production triggers, setup and segment execution identical."""
    baseline = subprocess.check_output(
        ["git", "show", "1f4650104bc153a8bab794ddd82d55da8cb86e70:.github/workflows/bookmyshow-monitor.yml"],
        cwd=ROOT)
    # The authorized differences are event-file monitor ID handling, the
    # output naming whether the supervisor was started (for the job that covers
    # a lost runner, tests/test_supervisor.py) and the final Git publication
    # step. Everything else before publication is fixed.
    publication = b"      - name: Commit state\n"
    current = _without_request_runner((WORKFLOWS / "bookmyshow-monitor.yml").read_text(encoding="utf-8").encode())
    assert current.count(SUPERVISED_OUTPUT) == 1
    current = current.replace(SUPERVISED_OUTPUT, b"")
    assert publication in current and publication in baseline
    assert current.split(publication, 1)[0] == baseline.replace(
        MONITOR_ID_IN_ENV_BASELINE, MONITOR_ID_FROM_EVENT).replace(
        ISSUES_BASELINE, ISSUES_GRANTED).split(publication, 1)[0]
    wf = load("bookmyshow-monitor.yml")
    assert wf["concurrency"] == {"group": "bookmyshow-monitor", "cancel-in-progress": False}
    assert wf["permissions"] == {"contents": "write", "actions": "write", "issues": "write"}
    job = wf["jobs"]["check"]
    assert job["environment"] == "production"
    [run] = [s for s in job["steps"] if "run_monitor.py" in s.get("run", "")]
    assert "python run_monitor.py --loop --max-minutes 50 --poll-seconds 30" in run["run"]
    assert job["timeout-minutes"] == 65                     # 50-minute segment + setup + commit
    for removed in ("RADAR_CLIENT", "RADAR_RETRY_REFUSALS", "RADAR_HTTP_ATTEMPTS"):
        assert removed not in run["env"]


def test_no_second_scheduler_for_the_monitor_and_catalogue_unchanged():
    scheduled = {}
    for path in WORKFLOWS.glob("*.yml"):
        wf = load(path.name)
        if "schedule" in (wf["on"] or {}):
            scheduled[path.name] = [c["cron"] for c in wf["on"]["schedule"]]
    assert scheduled == {"bookmyshow-monitor.yml": ["*/5 * * * *"],
                         "catalogue-sync.yml": ["17 1,3,5,7,9,11,13,15,17,19,21,23 * * *", "17 0,2,4,6,8,10,12,14,16,18,20,22 * * *"],
                         # Read-only: it checks the worker is checking, it checks no monitor.
                         "monitor-watchdog.yml": ["11,41 * * * *"],
                         # Backstop for a worker that died before its last step; it
                         # checks no monitor itself (monitor/supervisor.py).
                         "monitor-supervisor.yml": ["23,53 * * * *"],
                         # Known vulnerabilities in pinned packages; no secrets, no production access.
                         "dependency-audit.yml": ["41 3 * * *"]}
    texts = {p.name: p.read_text(encoding="utf-8") for p in WORKFLOWS.glob("*.yml")}
    assert [n for n, t in texts.items() if "run_monitor.py" in t] == ["bookmyshow-monitor.yml"]


# ── the discovery clock survives between runs ─────────────────────────────
class Client:
    def __init__(self):
        self.docs = {}

    def get(self, collection, doc):
        return self.docs.get((collection, doc))

    def set(self, collection, doc, fields):
        self.docs[(collection, doc)] = fields


def test_the_clock_round_trips_through_firestore_without_touching_the_file(monkeypatch):
    client = Client()
    monkeypatch.setenv("RADAR_DISCOVERY_CLOCK", "firestore")
    monkeypatch.setattr(discovery, "_clock_client", lambda: client)
    monkeypatch.setattr(discovery, "save_discovery", lambda *a, **k: pytest.fail("file written"))
    monkeypatch.setattr(discovery, "load_discovery", lambda: pytest.fail("file read"))
    clock = {"bookmyshow:hyderabad": {"at": "2026-12-01T10:00:00+05:30", "ok": True}}
    discovery._save_clock(clock, mirror=False)
    assert discovery._load_clock() == clock
    assert client.docs[discovery.CLOCK_DOC] == {"clock": clock}


def test_a_clock_failure_falls_back_to_the_file_and_never_stops_a_check(monkeypatch):
    class Broken:
        def get(self, *a):
            raise RuntimeError("down")

        def set(self, *a):
            raise RuntimeError("down")

    monkeypatch.setattr(discovery, "_clock_client", lambda: Broken())
    saved = []
    monkeypatch.setattr(discovery, "load_discovery", lambda: {"from": "file"})
    monkeypatch.setattr(discovery, "save_discovery", lambda c, mirror: saved.append(c))
    assert discovery._load_clock() == {"from": "file"}
    discovery._save_clock({"x": 1}, mirror=False)
    assert saved == [{"x": 1}]


def test_without_the_flag_the_file_is_used(monkeypatch):
    monkeypatch.delenv("RADAR_DISCOVERY_CLOCK", raising=False)
    assert discovery._clock_client() is None


def test_maintenance_is_manual_dry_run_by_default_and_shares_the_monitor_lock():
    wf = load("monitor-maintenance.yml")
    assert set(wf["on"]) == {"workflow_dispatch"}
    assert wf["concurrency"] == {"group": "bookmyshow-monitor", "cancel-in-progress": False}
    assert wf["permissions"] == {"contents": "read"}
    [job] = wf["jobs"].values()
    run = job["steps"][-1]["run"]
    assert '[ "$INPUT_CONFIRM" = "APPLY" ] && args+=(--apply)' in run
    assert "--extend" not in run and "monitor_until" not in run


# ── the single pass fails loudly on a missing or revoked credential ──────
def _no_checks(monkeypatch):
    import run_monitor
    from monitor import checker
    called = []
    monkeypatch.setattr(run_monitor, "run_once", lambda **k: called.append(k) or pytest.fail("checked anyway"))
    monkeypatch.setattr(checker, "run_once", lambda **k: called.append(k) or pytest.fail("checked anyway"))
    return run_monitor, called


def test_a_missing_credential_inside_actions_fails_the_run(monkeypatch, capsys):
    run_monitor, called = _no_checks(monkeypatch)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.delenv("FIREBASE_SERVICE_ACCOUNT", raising=False)
    monkeypatch.delenv("FIREBASE_PROJECT_ID", raising=False)
    monkeypatch.delenv("TICKETRADAR_ALLOW_JSON_WORKER", raising=False)
    assert run_monitor.main([]) == 1
    out = capsys.readouterr().out
    assert "FATAL" in out and "refusing to fall back to JSON" in out and "::error::" in out
    assert called == []


def test_a_revoked_credential_fails_the_run_instead_of_reporting_nothing_running(monkeypatch, capsys):
    import run_monitor
    from config import firestore as fs
    from monitor import state as state_mod

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("FIREBASE_PROJECT_ID", "demo-ticketradar")
    monkeypatch.setenv("FIREBASE_SERVICE_ACCOUNT", '{"client_email": "worker@test", "type": "service_account"}')
    monkeypatch.setattr(fs, "service_account_token_getter", lambda info: (lambda: "revoked"))
    monkeypatch.setattr(state_mod, "_admin", None)
    state_mod.set_scope_provider(None)
    monkeypatch.setattr(state_mod, "_transport",
                        lambda method, url, token, body: (401, {"error": {"message": "UNAUTHENTICATED"}}))
    assert run_monitor.main([]) == 1
    out = capsys.readouterr().out
    assert "::error::" in out and "checked:" not in out


def test_a_working_store_still_runs_one_pass(monkeypatch, capsys):
    import run_monitor

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)            # local: the JSON store is allowed
    assert run_monitor.main([]) == 0
    out = capsys.readouterr().out
    assert "[worker] backend=json" in out and "checked:" in out


# ── the BookMyShow integration is exactly the production baseline ─────────
#: The rate-limit remediation (14 Dec 2026) is the one authorised change to
#: the adapter: the request gate and stopping at the first 429.
RATE_LIMIT_FILES = ["platforms/base.py", "platforms/bookmyshow.py", "platforms/http.py",
                    "platforms/request_gate.py"]
#: The only adapter methods it may touch: where a request is sent, and where
#: a read stops after a 429. Everything that builds a request (URLs,
#: headers, parameters) or reads an answer (parsing, validation) is pinned.
RATE_LIMIT_METHODS = {"_raw_get", "_send", "_get", "list_movies", "fetch", "read_day", "_not_requested"}


def test_the_bookmyshow_adapter_is_byte_identical_to_the_baseline():
    """This release must not change how BookMyShow is requested — beyond the
    authorised rate-limit gate, which changes no request and no parse."""
    import ast

    root = Path(__file__).resolve().parents[1]
    base = "1f4650104bc153a8bab794ddd82d55da8cb86e70"
    changed = subprocess.check_output(["git", "diff", "--name-only", base, "HEAD", "--", "platforms/"],
                                      cwd=root, encoding="utf-8").split()
    assert sorted(changed) == RATE_LIMIT_FILES or set(changed) <= set(RATE_LIMIT_FILES)

    def functions(source: str) -> dict[str, str]:
        out = {}
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        out[f"{node.name}.{item.name}"] = ast.dump(item)
        for node in ast.parse(source).body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                out[node.name] = ast.dump(node)
        return out

    before = functions(subprocess.check_output(["git", "show", f"{base}:platforms/bookmyshow.py"],
                                               cwd=root, encoding="utf-8"))
    after = functions((root / "platforms" / "bookmyshow.py").read_text(encoding="utf-8"))
    differ = {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}
    assert {name.split(".")[-1] for name in differ} <= RATE_LIMIT_METHODS, sorted(differ)
    for pinned in ("BookMyShowProvider._headers", "BookMyShowProvider._browse_headers",
                   "BookMyShowProvider._snapshot", "BookMyShowProvider._parse_shows",
                   "BookMyShowProvider._listing_quickbook", "region_for", "validate_showtimes_payload"):
        assert pinned in after and before[pinned] == after[pinned], pinned

    # The transport: only its retry loop asks the gate before each retry;
    # the profiles, sessions and rotation are as they were.
    before = functions(subprocess.check_output(["git", "show", f"{base}:platforms/http.py"],
                                               cwd=root, encoding="utf-8"))
    after = functions((root / "platforms" / "http.py").read_text(encoding="utf-8"))
    assert {n for n in before.keys() | after.keys() if before.get(n) != after.get(n)} <= {
        "ImpersonatingSession.get"}


# ── targeted "Check now" ──────────────────────────────────────────────────
def _record_passes(monkeypatch):
    import run_monitor
    from monitor import worker
    from monitor.checker import RunReport

    calls = []

    def fake_run_once(**kwargs):
        calls.append(kwargs)
        return RunReport(started_at=kwargs["at"])

    monkeypatch.setattr(run_monitor, "run_once", fake_run_once)
    monkeypatch.setattr(worker, "require_worker_backend", lambda **k: None)
    return run_monitor, calls


@pytest.mark.parametrize("dry_run", [False, True])
def test_check_now_for_one_monitor_then_serves_every_other_due_monitor(monkeypatch, dry_run):
    """The loop checked the named monitor first and went on serving everyone
    else; a single pass does the same in one run, so a targeted dispatch
    never takes the place of a scheduled pass."""
    run_monitor, calls = _record_passes(monkeypatch)
    argv = ["--force", "--monitor", "af1711d4"] + (["--dry-run"] if dry_run else [])
    assert run_monitor.main(argv) == 0
    assert [(c["monitor_id"], c.get("force", False)) for c in calls] == [("af1711d4", True), ("", False)]
    assert all(c["dry_run"] is dry_run for c in calls)


def test_an_ordinary_scheduled_pass_is_still_one_pass(monkeypatch):
    run_monitor, calls = _record_passes(monkeypatch)
    assert run_monitor.main([]) == 0
    assert len(calls) == 1 and calls[0]["monitor_id"] == ""
