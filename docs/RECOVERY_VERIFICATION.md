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

The 126 skips comprise 60 opt-in browser checks, 64 emulator cases and two POSIX-specific cases. The emulator rerun used the candidate and included three extra recovery tests. The Windows run skips POSIX time zone switching and the POSIX file lock. A relocated Python 3.12 environment is available inside .recovery/RadarOffline. Invoke its Scripts/python.exe with -m for all tools.

The full pass preceded the final incremental expiry fix, the registry revert and test harness changes. Focused reruns for those changes are recorded below. The separate runs are not a second full run.

## Release isolation

Both original release guards read files from the Git commit. Replacing the two registry files in the old candidate checkout left its base revision pointing at the earlier commit. That focused check reported 23 passes and two guard failures. I regenerated the detached candidate from f2e3d2a5 with tools/materialize_worker_candidate.py at ../RadarOverlay. Its release isolation, single-pass monitor, recovery unit tests and expiry boundary passed 23 of 23 with exit 0. The existing Provider protocol and registered platforms are unchanged relative to main. The 300-second Windows workflow reruns timed out during real local Git work. The detailed results below use the longer harness allowance for these cases.

Use the script tools/recovery_replay.py to repeat the cross-version comparison. The final run checked the original due logic as well as the city catalogue. Identical ideal tick times exercise the versions without creating provider traffic. The historical simulator uses trusted revisions from the clone and temporary local stores.

## Deployment limits

The live workflow status was inspected as a read-only snapshot on 29 December. No credentials, private mail recipients or monitor IDs were exported in this report. Local profile data and dashboard histories may be different today. A workflow can be disabled while a saved watch remains active, and the observed production watchdog specifically counted zero running watches at its most recent evaluation.

The city fixture is a fixed synthetic release window. A city refresh calls the listing even when every film is cached. Never infer that those films remain unchanged without an independent listing refresh. For an imminent opening keep a separate active release watch. Monitoring cannot reconstruct a short sale during a blocking response, sleep or a gap between samples.

On this Windows host, Git Bash is supplied by Git for Windows. The interpreter path contains spaces in some installations, so the tests ask cygpath to translate it before quotation. The local workflow tests use a synthetic origin and clone into separate temporary checkouts. The two simultaneous processes remain subject to the same refusal and Retry-After rules. Pulling and pushing current data in these tests only touches a temporary local repository.

## Final focused results

- Concurrent local Git workflows, release isolation and single-pass checks passed 22/22 on Python 3.12.10 with Git for Windows. Exit 0, 861.76 seconds. Run with python -m pytest -q --timeout=1100 tests/test_side_by_side.py tests/test_release_isolation.py tests/test_single_pass_monitor.py. The offline worker made 30 commits in a temporary origin. The complete pass stored 45 films and 183 required reads. Watches completed 25, 10 and 5 checks at two, five and ten minutes, with one Dolby alert. In the competing refusal test the sync stopped after 99 answers, stayed partial and the shared gate protected the monitor. This rerun covers all four initial main failures. Candidate isolation passed separately. Both workflow scenarios ran against the recovery branch. The candidate variant of those two scenarios timed out at 300 seconds and remains unverified.
- Chromium on localhost, TR_BROWSER_TESTS=1 with Python 3.12 and Playwright 1.53.0, ran test_layout_browser.py, test_transition_browser.py, test_bridge_origin_browser.py and test_auth_bridge_browser.py. First run exited 1 with 57 passes, two conditional skips and one failure. At 1280 pixels an interval editor was still visible just after Cancel. The exact isolated rerun of test_another_interval_is_chosen_then_confirmed[1280] passed with exit 0. Treat this as an intermittent UI risk. The two skips apply to viewports where the reel sits below the first screen. An earlier collection attempt used system Python 3.10 and stopped on a Python 3.12 f-string in existing components.py.
- The historical due replay passed at all nine revisions. Documented interval figures exclude slow requests, shared holds, restart delays, real user traffic and Git churn. No live performance claim follows from offline timing.

## Phase 2 final results, 30 December 2026 IST

Code reviewed at 68b867f3 on recovery/november-stable-production. Main at 639e96b9. [Draft review #57](https://github.com/manojanumolu/movie-ticket-radar/pull/57). Earlier failure records above describe earlier runs.

| Check | Exit | Result |
|---|---:|---|
| Windows Python 3.12 complete suite, python -m pytest -q --timeout=1200 --junitxml=../phase2-full.xml --tb=short | 0 | 4,205 collected. 4,079 passed, zero errors or failures, 126 skipped. 4,147.696 seconds |
| Fresh candidate overlay from 9c25e864, tests/test_side_by_side.py tests/test_release_isolation.py tests/test_single_pass_monitor.py tests/test_personal_recovery.py | 0 | All 27 passed in 453.34 seconds. Includes both concurrent worker and catalogue scenarios |
| TR_BROWSER_TESTS=1, Chromium with the real local Streamlit app, test_another_interval_is_chosen_then_confirmed | 0 | Both widths passed in 44.70 seconds. The old idle flag can describe the prior render. Test now waits for the cancelled editor to detach and retains both original assertions |
| test_archived_allu_event_is_not_a_dolby_opening | 0 | One additional test passed in 4.65 seconds. Collected separately after the full run started |
| Windows controller preview, status, second preview, stop, status | 0, 0, 2, 0, 0 | Background process held its lock, rejected the duplicate and exited after the stop request. No connected process started |

The full run passed the concurrent success and refusal cases in 150.924 and 115.382 seconds. The Windows harness uses bundled Git Bash, translates its interpreter path and consumes both job outputs concurrently. Each child retains a finite timeout. The local pytest timeout permits the slower Windows Git process startup. Ubuntu CI remains at 300 seconds. Neither the release guards nor the provider registry changed. The release and parser guards passed in both checkouts.

The full suite skipped 64 tests requiring demo Firestore, 60 opt-in browser checks and two POSIX checks. Earlier candidate emulator verification covers all four emulator modules. The earlier Chromium run covered 57 passes, one intermittent desktop assertion and two viewport conditions. Both widths of the affected test passed on the correction. POSIX timezone and cross-process lock checks remain unexecuted on this host. Supplementary results overlap. The full candidate rerun covered the four affected modules only. The separate archive regression and documentation followed collection of the primary suite.

Windows preview exercises control and duplicate exclusion only. Real sleep, reboot, network loss on the owner machine, provider access, production Firestore, live email and notification delivery remain outside this offline test. See [personal host commands and provider assessment](PERSONAL_HOST.md). No app deployment or workflow activation occurred.
