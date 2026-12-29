# Recovery verification

## Scope

The local branch is `recovery/november-stable-production` at `.recovery/RadarRecovery` inside Movie-ticket-radar. Use Git from that checkout. The original checkout stays on its existing branch. Remote main was read using git ls-remote and remains the rollback reference. No PR was published. The push workflow would run CI and production authorization is separate.

The restored catalogue command accepts `--incremental` for event/date reuse. Full sync remains the default. The new guard rejects future timestamps and checks expiry again at reconciliation. The latest monitor success gap survives failures and restarts. Home shows last success, due time and cached coverage. The live workflow label stays unknown when the dashboard lacks an authenticated status source. No credentials are shipped to the browser.

## Test ledger

All tests used offline fixtures or demo emulators. No live email, BookMyShow or production Firestore verification. Windows, CPython 3.12.10, isolated environment using the hash-locked development dependencies.

| Check | Result | Scope |
|---|---|---|
| `python -m pytest -q --timeout=300 tests/test_full_catalogue_sync.py tests/test_expedited_dolby_discovery.py` | Exit 0, 182 passed | City coverage, 429 and 403 stops, preserved answers, restart, ALLU discovery |
| `python -m pytest -q tests/test_personal_recovery.py tests/test_capacity_accounting.py tests/test_capacity_probe.py tests/test_full_catalogue_sync.py::test_a_refusal_stops_the_run_and_says_what_is_missing` | Exit 0, 26 passed | Shared gate, document counts, status, refusal handling and local opt-in |
| Distinct film workload in tests/test_capacity_probe.py | Exit 0, 4 passed | 1, 2, 3 and 5 unrelated films |
| `python -m pytest -q --timeout=300` with JUnit capture | First full pass on 6741e65c, exit 1, 4,073 passed, 126 skipped, 4 failed | Two protected release checks caught my provider registry additions. I reverted them. Two concurrent workflow tests could not locate Bash. |
| Candidate overlay materialized with `python tools/materialize_worker_candidate.py` then pytest | Initial run exit 1, 3,958 passed, 119 skipped, same four failures | Detached candidate kept separate from the normal worker |
| `npm ci --ignore-scripts --no-audit --no-fund` and `npm test` in the candidate Firestore rules directory | Exit 0, 27 rules cases and 3 + 51 + 4 + 9 Python emulator cases passed | Firebase demo app and loopback emulator only. Npm issued engine and package warnings. |
| `python -m pytest -q tests/test_freshness_home_app.py tests/test_home_consistency.py tests/test_allu_false_sold_out.py tests/test_notifications.py tests/test_answer_states.py tests/test_side_by_side.py tests/test_personal_recovery.py` plus the new sibling outage test | First run exit 1, 107 passed and two Bash launch failures | UI, mail, language filtering, state and role concurrency |
| Windows follow-up with Git Bash | 24 passed, two concurrent child timeouts | Drained both process pipes together, located bundled Bash and allowed more wall time for actual local commits. All original assertions retained. |
| `python -m pytest -q tests/test_personal_recovery.py tests/test_capacity_probe.py` plus both incremental catalogue tests | Exit 0, 22 passed | Final expiry-boundary check included, JUnit recorded |
| `python tools/recovery_history.py` and `python tools/recovery_replay.py` | Exit 0 | Historical row projections and actual historical sync code. See RECOVERY_EVIDENCE.md. |

Run counts overlap. The first full pass used a checkout during ongoing edits. Two local JSON files received test fixtures during that run. I saved the test-only diff locally, restored both from the unchanged starting tree, and checked data/ in the recovery, verification and candidate checkouts. The owner checkout was isolated throughout. An earlier overlapping broad attempt terminated on the test timeout and is excluded from the counts.

The 126 skips comprise 60 opt-in browser checks, 64 emulator cases and two POSIX-specific cases. The emulator rerun used the candidate and included three extra recovery tests. The Windows run does not exercise POSIX time zone switching or the POSIX file lock. A recreated python 3.12 environment is available inside .recovery/RadarOffline. Invoke its Scripts/python.exe with -m for all tools.

The full pass preceded the final incremental expiry fix, the registry revert and test harness changes. The following focused runs supersede those individual results. The separate runs are not a second full run.
