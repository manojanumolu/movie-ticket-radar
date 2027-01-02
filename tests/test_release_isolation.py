"""Keep the accepted production release at its original executable surface."""
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]
PRODUCTION = "1f4650104bc153a8bab794ddd82d55da8cb86e70"
# Data legitimately changes in normal catalogue and monitor runs. The guard
# pins the code, dependencies and workflow definitions that operate on it.
RUNTIME = (
    ".streamlit", "app.py", "auth", "config", "content", "explorer", "monitor",
    "notifications", "platforms", "static", "ui", "run_monitor.py", "sync_catalogue.py",
    "resolve_movie.py", "firestore.rules", "requirements.txt", "ci/requirements-worker.lock",
    "tools/grant_admin.py", "tools/rules_audit.py", "tools/bms_diagnose.py", "tools/pvr_diagnose.py",
    ".github/workflows/bookmyshow-monitor.yml", ".github/workflows/catalogue-sync.yml",
    ".github/workflows/grant-admin.yml", ".github/workflows/rules-audit.yml",
    ".github/workflows/bms-diagnose.yml", ".github/workflows/pvr-diagnose.yml",
    ".github/workflows/resolve-movie.yml",
)


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=ROOT, encoding="utf-8")


#: The admin-only monitor creation release is the one deliberate change to the
#: executable surface since the baseline: the Firestore rule, the store guard
#: and the page's explanation. Anything else changing is still a failure.
ADMIN_ONLY_CREATION = ["app.py", "firestore.rules", "monitor/state.py"]
#: Worker changes kept from the single-pass release, now run by the baseline's
#: own segment workflow: the city-listing clock option, the credential guard,
#: write-ahead alert marking (no repeat after a store failure) and the
#: follow-on pass after a targeted single-pass "Check now".
SINGLE_PASS_MONITOR = ["monitor/checker.py", "monitor/discovery.py",
                       "monitor/worker.py", "run_monitor.py"]
#: Each monitor keeps its own interval: a monitor that is not due is never
#: checked early because another monitor shares its listing read.
OWN_INTERVALS = ["monitor/sharing.py"]
SMTP_ACCEPTANCE = ["notifications/email.py"]
CATALOGUE_DETAIL_WARNINGS = [
    "explorer/snapshot.py", "explorer/source.py", "monitor/catalogue.py", "sync_catalogue.py",
    "ui/components.py", "ui/explorer.py", "ui/flow.py",
]
#: Expedited discovery for the ALLU Dolby watch, and storing discovered
#: siblings with a field-masked, version-conditioned write instead of the
#: tick's stale whole document. The Firestore client gains that one
#: conditional write; checker, discovery and state are already listed above.
EXPEDITED_DISCOVERY = ["config/firestore.py", "monitor/models.py",
                       ".github/workflows/bookmyshow-monitor.yml"]
#: A restore Google could not answer (timeout, connection reset, 5xx, rate
#: limit) is retried behind the restoring screen instead of drawing the login
#: page and queueing the session cookie's deletion. Only an explicit refusal
#: signs out. The gate, the session module and the recovery screen's wording.
SESSION_RESTORE_RESILIENCE = ["auth/gate.py", "auth/session.py", "ui/restoring.py"]
#: The catalogue sync runs on its own schedule, four six-hour slots a day
#: with three cron opportunities each (GitHub's scheduler drops many), one
#: sync per slot; the monitor's segment chain is an optional further fallback.
#: The monitor workflow itself is unchanged by it.
CATALOGUE_SCHEDULE = [".github/workflows/catalogue-sync.yml"]
#: The Movie catalogue card says when the next automatic sync is expected,
#: read from that workflow's crons (display only; app.py draws it).
CATALOGUE_NEXT_SYNC_DISPLAY = ["ui/catalogue_schedule.py"]
#: Failure and recovery emails for the ALLU Dolby watch, after two
#: consecutive failed checks (monitor.checker calls it after each check).
ALLU_FAILURE_ALERTS = ["monitor/failure_alerts.py"]
#: The monitoring watchdog: is the worker still checking the running monitors?
#: Read-only, run by its own scheduled workflow (monitor-watchdog.yml).
MONITOR_WATCHDOG = ["monitor/watchdog.py"]
#: A ticket alert Gmail could not confirm also goes to a GitHub issue, and
#: each worker segment proves its Gmail login without sending (the monitor
#: workflow's `issues: write`; email.py, checker.py, run_monitor.py and the
#: workflow are already listed above).
EMAIL_SAFEGUARDS = ["notifications/fallback.py"]
#: Each segment's end starts a supervisor that waits for the successor's first
#: check and restarts the chain if none comes (7–8 Dec: 9 h 32 min unchecked).
HANDOVER_SUPERVISOR = ["monitor/supervisor.py"]
#: An observed ticket alert that never went out is sent later as a dated
#: "tickets WERE available" record, never a claim they are on sale now
#: (Change.historical; checker and email are already listed above).
HISTORICAL_ALERTS = ["monitor/changes.py"]
#: One cross-platform lock for every writer of the local JSON data files
#: (config.filelock, taken by config.store.write_json and the read-through).
LOCAL_FILE_LOCKING = ["config/filelock.py", "config/store.py"]
#: A running monitor whose checks stopped reporting reads CHECKS DELAYED on
#: its card, its detail view and the Home radar (ui/components.py is listed
#: above; display only).
STALE_CHECK_STATUS = ["ui/detail.py", "ui/home.py"]
#: A deploy pulled into the running Streamlit server reloads the app's own
#: modules instead of running the new app.py against the old ones (14 Dec:
#: "module 'ui.home' has no attribute 'live_status'" until a reboot).
STALE_MODULE_RELOAD = ["ui/stale_modules.py"]
#: The administrator's two-minute interval (policy) and one shared pause on
#: every BookMyShow read after an HTTP 429 (ratelimit). checker, discovery,
#: state, worker, ui/flow and firestore.rules are already listed above;
#: platforms/ (the adapter) is unchanged.
TWO_MINUTE_INTERVAL = ["monitor/policy.py", "monitor/ratelimit.py"]
#: Every BookMyShow request behind one rate-limit gate (the first 429 stops
#: the request and the read; platforms/request_gate.py). The catalogue's
#: recognition of the adapter's new 429 is in monitor/catalogue.py, already
#: listed above. The diagnostic's raw BookMyShow probes go through the gate
#: too (tools/bms_diagnose.py).
RATE_LIMIT_GATE = ["platforms/base.py", "platforms/bookmyshow.py", "platforms/http.py", "resolve_movie.py",
                   "platforms/request_gate.py", "tools/bms_diagnose.py",
                   # Jobs of their own that read the shared cooldown.
                   ".github/workflows/bms-diagnose.yml",
                   ".github/workflows/resolve-movie.yml"]
#: A monitor the store refuses to save is reported as not saved (14 Dec 2026).
MONITOR_SAVE_ERRORS = ["ui/save_errors.py"]
#: The Home rail's live panel wakes every minute and reads only monitors due a
#: check (ui/live_poll.py; app.py is listed above). Display only.
LIVE_PANEL_POLLING = ["ui/live_poll.py"]
#: The full catalogue sync's record (monitor/refresh.py: one event and date at
#: a time), what one check read of a film (monitor/reads.py) and catalogue ageing counted when a page is drawn
#: (ui/catalogue_health.py). catalogue, checker, sharing, snapshot, source and
#: the pages are listed above. The shared budgets of December are gone (27 Dec).
CATALOGUE_RECOVERY = ["monitor/refresh.py", "monitor/reads.py", "ui/catalogue_health.py",
                      "ui/catalogue_view.py", "ui/theme.py"]

#: Streamlit and Pillow (CVE-2026-137940, no fixed release on 24 Dec 2026) are
#: no longer installed on the runner that holds the production credentials
#: (tests/test_worker_dependencies.py). No other pin changed.
WORKER_WITHOUT_PAGE_PACKAGES = ["ci/requirements-worker.lock"]
#: What ends a refusal, and which images may be shown (platforms/access.py),
#: the pages' requirements without the browser-imitating client (curl_cffi), and
#: the page's "check now" (monitor/dispatch.py).
ACCESS_SWITCH = ["monitor/dispatch.py", "platforms/access.py", "requirements.txt"]
#: A dry run records the requests it really sent, and a refusal it met.
DRY_RUN_COUNTS = ["config/readonly.py"]
#: What BookMyShow's answers mean: a refusal, a wait, no data.
ANSWERS = ["platforms/answers.py"]
#: Showtimes come from the booking page, whose categories carry no area
#: numbers: a verified auditorium's are known by their exact names (31 Dec 2026).
BOOKING_PAGE = ["config/seat_sections.py"]
#: The website names the code it runs (31 Dec 2026).
REVISION = ["config/revision.py"]
#: One answer for the watches of one tick.
ANSWERS_SHARED = ["monitor/handoff.py"]
#: What an answer is worth, what became of
#: requests, and names kept out of public logs.
#: Admin and maintenance tools: nothing of whose account or which monitor in the log.
QUIET_TOOLS = ["tools/grant_admin.py"]
#: The login page claimed "Radar online", "24 / 7" and real-time monitoring
#: whatever ran. Its words only; everything else of the September product that
#: was restored is in files listed above (tests/test_original_model.py).
TRUTHFUL_LOGIN = ["ui/login.py"]
#: The Apps Script engine (engine/, docs/v3): the website's side of it. Off
#: without the [engine] secrets. The other files it touches are listed above.
V3_ENGINE = ["config/venue_registry.json", "monitor/engine.py", "monitor/engine_catalogue.py", "monitor/engine_watch.py",
             "ui/engine_panel.py", "ui/watchdog_runs.py", "config/version.py"]
#: 3.2 (2 Jan 2027): what the cinemas' auditoriums are called, and the
#: supported cinemas' shows as the Explorer's own rows. For the eye only.
ROOMS = ["config/screen_registry.json", "config/screens.py", "explorer/current.py", "explorer/catalog.py", "explorer/query.py"]
#: 3.3 (2 Jan 2027): the website alone. Navigation with the administrator's
#: page, the shared pieces, what everybody is told, a person's preferences and
#: the history as a timeline. The engine, the rules and the emails are as they were.
WEBSITE_33 = ["ui/account.py", "ui/avatar.py", "ui/control.py", "ui/design.py", "ui/nav.py", "ui/notices.py", "ui/prefs.py", "ui/timeline.py"]
EVIDENCE = ["config/publiclog.py", "monitor/evidence.py", "monitor/metrics.py"]
#: GitHub ends Node.js 20 (30 Dec 2026): the actions' versions in these three,
#: and nothing else (test_the_node_24_workflows_changed_nothing_else).
NODE_24_ACTIONS = [".github/workflows/grant-admin.yml", ".github/workflows/pvr-diagnose.yml",
                   ".github/workflows/rules-audit.yml"]


def test_production_runtime_files_match_the_baseline():
    changed = git("diff", "--name-only", PRODUCTION, "HEAD", "--", *RUNTIME).split()
    assert changed == sorted(ADMIN_ONLY_CREATION + SINGLE_PASS_MONITOR + OWN_INTERVALS
                             + SMTP_ACCEPTANCE + CATALOGUE_DETAIL_WARNINGS
                             + EXPEDITED_DISCOVERY + SESSION_RESTORE_RESILIENCE
                             + CATALOGUE_SCHEDULE + CATALOGUE_NEXT_SYNC_DISPLAY
                             + ALLU_FAILURE_ALERTS + MONITOR_WATCHDOG
                             + EMAIL_SAFEGUARDS + HANDOVER_SUPERVISOR + HISTORICAL_ALERTS
                             + LOCAL_FILE_LOCKING + STALE_CHECK_STATUS + STALE_MODULE_RELOAD + TWO_MINUTE_INTERVAL
                             + RATE_LIMIT_GATE + MONITOR_SAVE_ERRORS + LIVE_PANEL_POLLING
                             + CATALOGUE_RECOVERY + WORKER_WITHOUT_PAGE_PACKAGES
                             + ACCESS_SWITCH + DRY_RUN_COUNTS + ANSWERS + ANSWERS_SHARED + BOOKING_PAGE + REVISION
                             + EVIDENCE + QUIET_TOOLS + TRUTHFUL_LOGIN + NODE_24_ACTIONS + V3_ENGINE + ROOMS + WEBSITE_33), changed


def test_the_node_24_workflows_changed_nothing_else():
    def but_versions(rev: str, path: str) -> str:
        return re.sub(r"(uses: actions/[\w-]+)@[0-9a-f]{40}\s+# v[\d.]+", r"\1", git("show", f"{rev}:{path}"))

    for path in NODE_24_ACTIONS:
        assert but_versions(PRODUCTION, path) == but_versions("HEAD", path), path


def test_worker_entrypoints_are_tracked_only_in_the_candidate():
    for path in ("Dockerfile.worker", "run_worker_service.py", ".github/workflows/monitor-worker-relay.yml"):
        assert git("ls-files", "--", path) == ""
        assert git("ls-files", "--", f"worker_candidate/overlay/{path}").strip()


def test_candidate_preparation_is_only_invoked_by_test_ci():
    workflows = git("ls-files", "--", ".github/workflows").splitlines()
    for path in workflows:
        blob = git("show", f"HEAD:{path}")
        if path != ".github/workflows/tests.yml":
            assert "worker_candidate" not in blob
            assert "run_worker_service.py" not in blob
            assert "monitor-worker-relay.yml" not in blob
        assert not re.search(r"\bterraform\s+apply\b", blob)


def test_only_test_ci_can_change_on_release():
    changed = git("diff", "--name-only", PRODUCTION, "HEAD", "--", ".github/workflows").splitlines()
    # bookmyshow-monitor.yml is the baseline segment loop with one change (see above).
    # bookmyshow-monitor.yml: only the monitor ID's route out of the step env
    # (test_single_pass_monitor pins the exact change).
    # monitor-watchdog.yml: the read-only monitoring watchdog (monitor/watchdog.py).
    # monitor-supervisor.yml: the handover supervisor (monitor/supervisor.py).
    # dependency-audit.yml: the vulnerability audit, moved out of tests.yml; no secrets.
    # bms-diagnose.yml, resolve-movie.yml: jobs of their own that read the shared cooldown first.
    # grant-admin.yml, pvr-diagnose.yml, rules-audit.yml: the actions' versions only.
    # mail-diagnostic.yml: one mail to the owner that says it is a test, by hand.
    # access-check.yml: one booking page read by hand, before a monitor is activated.
    # engine-watchdog.yml: looks at the Apps Script engine's health (monitor/engine_watch.py); off without ENGINE_WATCHDOG.
    assert changed == [".github/workflows/access-check.yml", ".github/workflows/bms-diagnose.yml", ".github/workflows/bookmyshow-monitor.yml",
                       ".github/workflows/catalogue-sync.yml", ".github/workflows/dependency-audit.yml",
                       ".github/workflows/engine-watchdog.yml", ".github/workflows/grant-admin.yml",
                       ".github/workflows/mail-diagnostic.yml",
                       ".github/workflows/monitor-maintenance.yml", ".github/workflows/monitor-supervisor.yml",
                       ".github/workflows/monitor-watchdog.yml", ".github/workflows/pvr-diagnose.yml",
                       ".github/workflows/resolve-movie.yml", ".github/workflows/rules-audit.yml",
                       ".github/workflows/tests.yml"]
    catalogue = git("show", "HEAD:.github/workflows/catalogue-sync.yml")
    # The original schedule: four full syncs a day.
    assert re.findall(r'cron:\s*"([^"]+)"', catalogue) == ["0 1,7,13,19 * * *"]
    tests = git("show", "HEAD:.github/workflows/tests.yml")
    lines = tests.splitlines()
    event_block = lines.index("on:")
    assert lines[event_block + 1:event_block + 5] == ["  push:", "  pull_request:", "", "permissions:"]


def test_candidate_infrastructure_starts_in_shadow_and_backup_is_opt_in():
    scheduler = git("show", "HEAD:infra/monitoring/main.tf")
    assert scheduler.count('resource "google_cloud_scheduler_job"') == 1
    assert re.search(r"(?m)^  paused\s*=\s*true$", scheduler)
    assert re.search(r'name\s*=\s*"WORKER_MODE"\s+value\s*=\s*"shadow"', scheduler)
    backup = git("show", "HEAD:infra/monitoring/backups.tf")
    assert re.search(r"(?m)^  default\s*=\s*false$", backup)
    assert "count     = var.enable_shadow_backup_schedule ? 1 : 0" in backup
