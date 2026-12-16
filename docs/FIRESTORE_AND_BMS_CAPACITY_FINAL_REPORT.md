# Firestore and BookMyShow capacity report

## Executive summary (16 December 2026)

The five-monitor listing workload at `[2, 5, 5, 10, 10]` minutes meets the **35,000 reads/day and 14,000 writes/day engineering targets under the modeled assumptions**. The highest measured listing stress, with five incompatible keys and two transient 503 retries on every fetch, projects **34,890 reads/day and 2,448 writes/day**. This is 1,296 reads/day below the preceding 36,186 projection and only 110 reads/day below the target. Discovery, extra snapshots and other production conditions listed below can consume that margin. Overall production capacity remains unverified.

A successful, quiet scheduled check now validates the monitor in the same Firestore transaction that saves the observation. The transaction still checks lifecycle, watch identity and events used by the listing. Checks that can record errors, send ticket or ALLU failure/recovery alerts, or process pending deliveries keep their separate validation before those effects. Forced, named, dry-run and JSON checks also keep their separate validation. The mixed segment eliminates 45 reads across 55 monitor checks. Listing fetches, HTTP attempts, cooldown reads, writes, worker wakes and monitor intervals keep their previous counts.

The starting worktree was detached at `c1893eb` with 18 modified tracked files and two untracked capacity artifacts. The preceding report documented 3,709 collected, 3,592 passed and 117 skipped (exit 0). Its listing projections were 32,298/34,026 reads/day for compatible keys and 33,018/36,186 for incompatible keys, for zero/two retries respectively. The comparison retains the same listing workload, dashboard, health and handover assumptions. The earlier 31,146- and 34,314-read projections remain withdrawn because they omitted actual cooldown reads and the handover snapshot. ALLU Dolby remains at exactly five minutes, and the BookMyShow adapter and production configuration are unchanged. All work used local tests and fake services.

## Root causes and implementation

The historical Firestore incident was driven by full monitor-state collection reads on held ticks, including retained stopped/expired records, and unnecessary permit writes. Prior analysis estimated 69–70% of relevant reads from 370 held ticks with 60 retained state records; that attribution was estimated, not measured. The BMS pressure came from a 30-minute `Retry-After` cap, which shortened a one-day provider hold and allowed avoidable recovery probes. External 429s cannot be ruled out.

| File/function | Change |
|---|---|
| `monitor/checker.py::_run_once` | Reuse segment state during confirmed holds; refresh only due state documents between orphan sweeps. Active monitors are still read each tick for stop/expiry. |
| `monitor/checker.py::run_once` | Keeps independent monitor intervals and listing sharing. Ordinary successful observations reuse the guarded state transaction for validation. Separate validation remains before potential external effects. |
| `monitor/ratelimit.py::SharedGate.begin`, `current_hold` | No permit write on a held tick; no extra idle cooldown read. Fresh shared authorization remains at every outbound request. |
| `monitor/worker.py::run_loop` | Backs off after transient segment/store failures and keeps the 50-minute segment lifecycle without overlap or unnecessary repeated reads. |
| `platforms/request_gate.py::RETRY_AFTER_MAX` | Seven-day upper bound; a one-day header is honored fully; recovery remains a leased probe with paced slots. |
| `config/firestore.py::FirestoreClient._call`, `monitor/worker.py::run_loop` | The REST call stops retrying on `RESOURCE_EXHAUSTED`. Store transactions retain their bounded transient-error retries. A quota error that reaches the worker loop triggers a fifteen-minute backoff subject to the segment deadline. |
| `config/firestore.py::FirestoreClient.query`, `monitor/state.py::_history_docs` | Limit ordinary history reads to newest 50 and deduplication reads to newest eight. Retry the time-bounded query without descending order if its index is absent; the final index-failure fallback remains unbounded. |
| `tests/test_capacity_probe.py`, `tests/test_worker_reads.py`, `tests/test_bookmyshow_rate_limit_gate.py`, `tests/test_firestore_read_budget.py`, `tests/test_isolation.py` | Count offline document operations and pin targeted reads, hold behavior, Retry-After and bounded history. |
| `tools/bms_requests.py::Runner`, `tests/test_bms_requests.py` | Require the canonical `RUNNER_TEMP/bms-requests` path and exclusively create the directory. Revalidate the path and directory identity before cleanup. Reject root, home, checkout overlap, preexisting directories, replaced clones and linked ancestors. Handle nested symlinks and junctions without following them. Windows cleanup refuses unfamiliar reparse tags and avoids chmod on links or multiply linked files. |
| `worker_candidate/runtime.patch` | Rebase the Firestore and checker hunks onto the capacity worktree. Preserve quota-exhaustion handling and the candidate's fenced claim/finish path. |

Existing compatible fetch sharing, independent intervals, dirty-only state writes, guarded state transactions, lifecycle checks and email deduplication remain. The BookMyShow adapter is unchanged. Discovery is skipped on held checks. A restarted segment performs its initial state read; a confirmed hold makes no listing call or permit write. One leased recovery probe is possible after the full pause expires.

## Measured offline results

`tests/test_capacity_probe.py` exercises `worker.run_loop`, the unchanged BookMyShow adapter, its real shared request gate, and healthy scheduled and handover supervisor paths. It uses the repository's counting Firestore fake, a fake HTTP session and a fake GitHub API. Each segment runs 50 minutes at 30-second polling. The monitor fixture uses the real ALLU Dolby watch identity for its five-minute entry. The fixture stubs city discovery and uses a healthy steady-state listing with no alerts or history writes. It requests one listing date and event per fetch. A logical fetch can make three HTTP attempts under retry stress.

Read accounting counts returned query documents, a minimum of one read per empty query, document GETs, and document reads in transactions. Writes count committed documents. Healthy handover and scheduled supervisor snapshots each read five ACTIVE monitors and five state documents in the mixed workload. The watchdog's healthy store snapshot also reads ten. A five-monitor live-state refresh reads five documents. The tests assert these individual costs and the projected totals below. Each outbound HTTP attempt still makes its own cooldown GET. The separate permit transaction still proves the cooldown document can be written before a due tick requests BookMyShow.

| Scenario | Reads/50 min | Writes/50 min | Logical fetches | HTTP attempts | Monitor checks | Wakes | Handover reads |
|---|---:|---:|---:|---:|---:|---:|---:|
| One at 5 min | 131 | 20 | 10 | 10 | 10 | 90 | 2 |
| Two at 5 min, compatible | 251 | 30 | 10 | 10 | 20 | 90 | 4 |
| Three at 5 min, compatible | 361 | 40 | 10 | 10 | 30 | 90 | 6 |
| Five at 5 min, compatible | 581 | 60 | 10 | 10 | 50 | 90 | 10 |
| Five mixed, compatible, no retries | 531 | 85 | 30 | 30 | 55 | 70 | 10 |
| Five mixed, compatible, one 503 retry per fetch | 561 | 85 | 30 | 60 | 55 | 70 | 10 |
| Five mixed, compatible, two 503 retries per fetch | 591 | 85 | 30 | 90 | 55 | 70 | 10 |
| Five mixed, incompatible, no retries | 556 | 85 | 55 | 55 | 55 | 70 | 10 |
| Five mixed, incompatible, one 503 retry per fetch | 611 | 85 | 55 | 110 | 55 | 70 | 10 |
| Five mixed, incompatible, two 503 retries per fetch | 666 | 85 | 55 | 165 | 55 | 70 | 10 |
| Five mixed, confirmed one-day hold | 610 | 0 | 0 | 0 | 0 | 100 | Unmeasured |

In the compatible mixed segment, Firestore reads comprise 356 query reads, 50 due-state GETs, 30 per-request cooldown GETs, ten direct ALLU monitor revalidations and 85 transaction reads. The query subtotal includes worker preflight, the ACTIVE query on each tick and the initial state query. The transaction subtotal is 30 cooldown permit reads and 55 monitor reads for guarded state writes. The 45 quiet checks reuse their guarded monitor read. Each incompatible or retried HTTP attempt still incurs one read. The held case seeded five existing state documents. It recorded zero HTTP attempts or writes, while rereading ACTIVE monitors and the shared cooldown during due ticks. Focused gate tests cover honoring a one-day Retry-After, failing closed and recovery probe leasing. The held workload can be projected separately at 17,568 worker reads/day for a continuous hold. The normal and held worker totals describe alternative workloads.

## Daily capacity projections

The model multiplies the worker segment and healthy handover by `1,440 / 50 = 28.8`. One continuously open dashboard tab polling five states every 30 seconds accounts for **14,400 reads/day**. An assumed initial page load adds **61 reads** (five monitor documents, five state documents, one settings document and 50 history documents). The watchdog and scheduled supervisor each run 48 times/day. At ten reads apiece the combined cost is **960 reads/day**. Healthy handovers add **288 reads/day**. The resulting formula is `worker reads * 28.8 + 14,400 + 61 + 960 + 288`, rounded at the end.

| Listing keys | 503 retries per fetch | Worker reads/day | HTTP attempts/day | Total reads/day | Total writes/day | Read margin |
|---|---:|---:|---:|---:|---:|---:|
| Compatible | 0 | 15,293 | 864 | 31,002 | 2,448 | 3,998 |
| Compatible | 1 | 16,157 | 1,728 | 31,866 | 2,448 | 3,134 |
| Compatible | 2 | 17,021 | 2,592 | 32,730 | 2,448 | 2,270 |
| Incompatible | 0 | 16,013 | 1,584 | 31,722 | 2,448 | 3,278 |
| Incompatible | 1 | 17,597 | 3,168 | 33,306 | 2,448 | 1,694 |
| Incompatible | 2 | 19,181 | 4,752 | 34,890 | 2,448 | 110 |

For the compatible normal workload, the preceding baseline was 576 worker reads/segment and 32,298 total reads/day. The report's historical, code-derived full-state counterfactual was 671 reads/segment and 35,034 total reads/day. That comparator assumes 145 state reads instead of 50 targeted reads over the 29 subsequent due ticks, with the older post-listing monitor GET left in place. The final 531 reads/segment and 31,002/day are 20.9% and 11.5% lower respectively than that counterfactual. The historical held-path estimate added about 495 reads and 100 permit writes per segment with five retained states. Both historical comparisons depend on their workload assumptions.

## Unverified production conditions

- The workload excludes city discovery, including the expedited ALLU listing and its configuration reads, catalogue and other requested work, extra event/date variants, alert and error history traffic, and history index fallbacks. The ordinary history query is capped at 50 and deduplication at eight. Index fallback can still scan more documents.
- Each extra gate read consumes margin. For example, one additional request per five-minute check contributes about 288 gate reads/day if it runs throughout the day, before any discovery bookkeeping. This alone would bring the modeled incompatible maximum-retry case above 35,000.
- Supervisor wait/recovery loops, watchdog retries, overlapping operational incidents, transaction contention, extra tabs/accounts and newer page loads are outside the measured workload. Eleven additional healthy-sized health snapshots would use the entire worst-case margin. Read counts are document-operation estimates from the fake transport. Production billing, quota headroom, data volume and index behavior were not measured.
- The one-day HTTP 429 Retry-After hold is verified. The existing gate caps HTTP 429 Retry-After above seven days. The unchanged adapter handles HTTP 503 through its exponential backoff. The retry-stress rows use 503 responses without a Retry-After header.
- An interrupted runner may leave its temporary clone behind. A later invocation refuses to delete or adopt that directory. Use a fresh runner temporary directory for a new job.
- No production Firestore access, live BookMyShow request, real email, monitor activation, rules change, deployment, paid service use or repository publication occurred.

## Verification

The final Windows full suite exited 0 with **3,716 collected, 3,599 passed, 117 skipped and zero failures** in 1,813.98 seconds. Historical failures from the preceding baseline are retained for traceability.

| Original failures | Classification | Exact root cause | Resolution |
|---|---|---|---|
| 14 failures in `tests/test_bms_requests.py`: `test_1b_a_scheduled_sync_runs_through_the_gate_and_commits_the_catalogue`, `test_2_a_catalogue_sync_with_firestore_unavailable_fails_closed_and_keeps_the_request`, `test_3_url_resolution_during_a_shared_pause_waits`, `test_4_url_resolution_when_the_gate_cannot_be_verified`, `test_5_diagnostics_during_a_shared_pause_send_nothing`, `test_6_diagnostics_when_the_gate_cannot_be_verified`, `test_8_a_429_met_by_the_requested_sync_holds_the_worker_and_the_next_request`, `test_8b_a_429_met_by_the_worker_holds_the_requested_work`, `test_9_after_the_pause_expires_the_requested_work_recovers_through_the_probe`, `test_10e_the_request_push_never_stores_the_token`, `test_12_a_persons_catalogue_request_is_synced_and_committed_like_before`, `test_12b_a_probe_request_changes_nothing_but_completes`, `test_12d_a_task_that_does_not_fit_before_the_segment_ends_waits_for_the_next`, `test_12e_the_runner_never_touches_the_workers_checkout` | Test-harness defect plus Windows Git lifecycle | The child process replaced `bms.build_session` only after package import had already created the provider singleton; bare-repository reads used `git -C` under modern Git's `safe.bareRepository=explicit`; repeated runner clones left readonly Windows worktree directories; the runner's `rmtree` ignored cleanup failures. | Replaced the package-level provider singleton session in `tests/bms_request_child.py`; added safe-bare Git compatibility and UTF-8 to test/BMS Git helpers; added readonly-aware worktree cleanup and clone retry in `tools/bms_requests.py`; no BMS adapter code changed. |
| 20 failures in `tests/test_clock_commits.py`: `test_successor_recovers_relist_after_both_writes_fail_and_worker_crashes[False]`, `[True]`, `test_review_reproduction_successor_pulls_the_predecessor_clock_before_listing`, `test_a_local_relist_mark_survives_a_newer_predecessor_clock`, `test_an_unpushed_relist_commit_is_rebased_over_a_clock_conflict`, `test_an_index_left_conflicted_by_an_earlier_autostash_is_recovered`, `test_a_relist_mark_survives_a_process_killed_between_the_hold_and_the_pull`, `test_a_routine_clock_held_by_a_killed_pull_is_restored_from_disk`, `test_a_failed_push_is_reported_kept_and_retried_idempotently`, `test_a_push_that_claims_success_without_reaching_the_remote_is_not_believed`, `test_a_failed_pull_keeps_the_mark_and_a_later_publish_delivers_it`, `test_final_publication_survives_the_remote_advancing_during_the_push`, `test_a_recovery_commit_rewound_off_the_remote_is_replayed_not_dropped`, `test_a_kill_at_any_git_step_of_a_pull_loses_neither_the_mark_nor_the_clock[True]`, `[False]`, `test_blocker1_a_patch_equivalent_recovery_commit_is_reapplied_not_lost`, `test_blocker2_a_timeout_during_rebase_continue_never_loses_the_held_clock`, `test_blocker3_a_remote_clock_moved_backwards_is_not_accepted_and_retry_restores_it`, `test_a_timestamp_learned_during_publication_is_verified_and_kept_until_published`, `test_a_failed_journal_refresh_fails_publication_and_keeps_the_journal` | Test-harness defect | The test's bare-repository helper invoked bare repos through `git -C` without the modern Git safe-bare compatibility setting. Exact traces ended in `subprocess.CalledProcessError` exit 128 from `git show main:data/discovery.json` or `git rev-parse main`, never a worker assertion. | Added `-c safe.bareRepository=all` and UTF-8 capture to the clock test helper. |
| 5 `tests/test_expedited_dolby_discovery.py::test_t6_the_workflow_step_as_written_passes_the_dispatch_safely[...]` failures: five parameter cases shown in the original run (`a11d0b1e0001`, empty, newline, newline plus `::stop-commands::x`, and `nope`) | Windows test-harness/environment | No `bash` on `PATH`; after finding Git Bash, the shim wrote an unescaped Windows path in `/bin/sh`. | Locate Git-for-Windows Bash or use a narrowly scoped skip only when no Bash exists; use a working-directory-relative `argv` shim. |
| `tests/test_filelock_windows.py::test_a_real_store_write_waits_for_another_process_and_lands` | Test-harness defect | `isolated_data` fixture had already created `data/`, but the test called `data.mkdir()` without `exist_ok=True`. | Changed the fixture setup to `data.mkdir(exist_ok=True)`. |
| `tests/test_final_corrections.py::test_windows_backend_is_selected_on_win32` | Test-harness defect | The test intentionally exercised `_posix_backend()` on Windows, but `fcntl` is not installed there. | Installed a fake `fcntl` module for that assertion only. |
| `tests/test_git_network_guard.py::test_local_and_bare_repositories_still_work` | Test-harness defect | Modern Git's bare-repository safety setting blocked `git -C <bare-repo> rev-parse/show` in the test helper. | Added `-c safe.bareRepository=all` and UTF-8 capture to the test helper. |


### Local commands and results

Pytest ran on Windows with Python 3.10.11, `PYTHONUTF8=1` and a fresh path for each `$radarTestDir`. Git for Windows Bash was on `PATH` for the Bash and full-suite runs. Bare Git remotes used by tests were local fixtures.

| Check | Command | Exit | Result |
|---|---|---:|---|
| Full Windows suite | `python -m pytest -q -o addopts='' --tb=short --basetemp $radarTestDir` | 0 | 3,716 collected, 3,599 passed, 117 skipped, zero failures. The temporary directory was `C:/Users/manoj/AppData/Local/Temp/radar-full-final-09dc0d6f-0ed9-45a1-8ad9-b384e9a6d79d`. |
| Latest capacity and quiet-observation regressions | `python -m pytest -q -o addopts='' --tb=short --basetemp $radarTestDir tests/test_capacity_probe.py tests/test_worker_reads.py -k 'capacity or quiet_observation or a_monitor_never_checked'` | 0 | 14 passed, 16 deselected. All 11 capacity scenarios passed. |
| Targeted worker, Bash and runner path gates | `python -m pytest -q -o addopts='' --tb=short --basetemp $radarTestDir tests/test_worker_reads.py tests/test_expedited_dolby_discovery.py tests/test_bms_requests.py -k 'monitors_are_read_every_tick or quiet_observation or workflow_step_as_written or runner_only_accepts or unsafe_temp_root or only_its_own or never_traverses'` | 0 | 12 passed, 225 deselected. |
| Runner cleanup and checkout isolation | `python -m pytest -q -o addopts='' --tb=short --basetemp $radarTestDir tests/test_bms_requests.py -k 'runner_only_accepts or unsafe_temp_root or only_its_own or never_traverses or never_touches'` | 0 | 5 passed, 35 deselected. Includes a Windows junction, clone ownership and the existing runner Git fixture. |
| Git Bash workflow and timeout behavior | `python -m pytest -q -o addopts='' --tb=short --basetemp $radarTestDir tests/test_expedited_dolby_discovery.py::test_t6_the_workflow_step_as_written_passes_the_dispatch_safely tests/test_clock_commits.py::test_blocker2_a_timeout_during_rebase_continue_never_loses_the_held_clock` | 0 | 6 passed (five Bash dispatch cases and one Git timeout recovery case). |
| Windows candidate source copy, with overlay and patch applied | `python -m pytest -q -o addopts= --tb=short --basetemp $radarTestDir tests/test_candidate_discovery_persistence.py tests/test_firebase_recovery_emulator.py tests/test_monitor_execution.py tests/test_notification_outbox.py tests/test_worker_credentials.py tests/test_worker_cutover.py tests/test_worker_service.py tests/test_capacity_probe.py` | 0 | 55 passed, 3 skipped (local emulator unavailable). Candidate tests ran against the current source in a temporary directory. |
| Candidate compile | `python -m compileall -q -f config monitor platforms notifications tests run_worker_service.py` | 0 | Passed in the temporary candidate. |
| Main worktree compile | `python -m compileall -q -f config monitor platforms notifications tests tools app.py run_monitor.py resolve_movie.py sync_catalogue.py` | 0 | Passed. |
| Diff whitespace | `git diff --check` | 0 | Passed. |
| Adapter, intervals and workflow | `git diff --quiet HEAD -- platforms/bookmyshow.py monitor/models.py monitor/policy.py monitor/discovery.py app.py .github/workflows/bookmyshow-monitor.yml` | 0 | Identical to HEAD. The probe also asserts the actual ALLU Dolby watch at five minutes. |
| Candidate patch | `git apply --check --whitespace=error worker_candidate/runtime.patch` | 0 | Applies cleanly to the working source. |

Earlier focused runs caught stale read-count assertions. The first also showed the ALLU fixture used a generic event identity, which bypassed the actual failure-alert watch. The final fixture uses the real event identity and keeps its separate validation cost. The revised worker assertion verifies that the quiet observation uses the guarded transaction. Neither earlier run is counted as a passing result.

### Final completion pass

Reviewed the current runtime and candidate diff from detached HEAD `c1893ebe7d3e502c85e29cff2dd1c2c3d2d878a6`. The adapter, interval policy, discovery identity, monitor models, dashboard, monitor workflow and Firestore rules match HEAD. The targeted capacity probe reconfirmed 55 monitor checks and 70 wakes per mixed segment, the five-minute ALLU Dolby watch and all six daily projections. The guarded state transaction rejects missing or changed monitors before writing. Each outbound attempt, including a transport retry, still passes the shared cooldown gate. During the measured hold the worker attempted no BookMyShow requests or Firestore writes.

The runner requires an exclusively created canonical clone directory. The final pass aligned the emulator fixture with the runner's existing `RUNNER_TEMP` contract. Runtime code and production configuration were unchanged. Reviewed the changed paths and checked added lines for common credential signatures. The check found zero matches and printed no credential values. The prior 3,716-case Windows suite remains the baseline. Its skipped emulator module received separate integration coverage in this pass.

| Additional check | Command or setup | Exit | Result |
|---|---|---:|---|
| Windows Python 3.11.18 focused regression, under a 300-second subprocess limit | `python -m pytest -q -o addopts= --tb=short --basetemp <fresh-temp> <selected tests>` using the locally available Python 3.11 environment and the existing pure-Python PyYAML copied to scratch | 0 | 33 passed in 44.51 s. Covers all 11 capacity cases, six Firestore budget tests, the two guarded observation cases, cooldown and adapter gate checks, runner path and credential checks, five Git Bash dispatch cases and Git timeout recovery. |
| Windows Python 3.13.2 compilation | Built-in `compile()` on the seven changed runtime files, the capacity probe and the adjusted emulator fixture | 0 | Nine files compiled. |
| Firestore quota boundary | Synthetic `RESOURCE_EXHAUSTED` Firestore transport with retry sleep set to fail the check | 0 | One GET, zero REST retries, original quota error raised. |

### Environment limits and local emulator coverage

The final pass reused the existing Java 21.0.13.1, Firestore emulator 1.19.8, Firebase CLI Auth emulator 14.27.0 and Windows Python 3.11.18. The emulator processes bound only to `127.0.0.1:8080` and `127.0.0.1:9099`. They used demo project IDs, inherited no production credential variables and ran against the isolated candidate with the overlay applied. Firestore rule changes in the monitor-save tests took place only inside this emulator.

The five selected modules and cases produced 63 passes and three setup errors (exit 1). The source-only candidate copy needed local Git metadata for the BMS runner fixture's `git ls-files` call. After initializing Git metadata in that temporary copy, rerunning only the three affected tests produced three passes in 47.65 s (exit 0). Combined final evidence covers **65 emulator tests and one shadow HTTP test**, with every selected case passing. The exact pytest invocation used `python -m pytest -q -o addopts= --tb=short --basetemp <fresh-temp> tests/test_firebase_recovery_emulator.py tests/test_discovery_emulator.py tests/test_rate_limit_emulator.py tests/test_monitor_save_emulator.py tests/test_worker_service.py::test_http_shadow_health_and_check`. The rerun selected the three requested-work cases from `tests/test_rate_limit_emulator.py`. Both emulator processes were stopped after verification.

- Linux Python 3.12, Linux Bash and the Linux candidate/image build remain unverified. WSL exited 1 because it is unavailable, and no Docker, Podman or other local Linux runtime was found. Git for Windows Bash, the Windows candidate and loopback shadow HTTP provide compatible coverage.
- The exact pytest `--timeout=300` CI option remains unverified. `pytest-timeout` is absent from both usable test interpreters. The Python 3.11 focused run used a 300-second subprocess limit and passed the Git timeout recovery test.
- The JavaScript Firestore Rules suite remains unverified. Its locked `@firebase/rules-unit-testing` and Firebase SDK tarballs were absent from the available caches, and offline `npm ci` exited 1 with `ENOTCACHED`. The Python monitor-save tests used the actual Firestore emulator to verify current and previous interval rules and the history query.

**Final verdict: complete with limitations.** Implementation 100%. Engineering verification estimate 95%. Production readiness remains 0% because production approval and capacity validation are outside this offline pass. The remaining environment-specific checks require no user action for this handoff.

### Changed worktree files

- **Project guidance** — `AGENTS.md`, `.agents/skills/ticket-radar-efficient-work/SKILL.md`.
- **Runtime and candidate** — `config/firestore.py`, `monitor/checker.py`, `monitor/ratelimit.py`, `monitor/state.py`, `monitor/worker.py`, `platforms/request_gate.py`, `tools/bms_requests.py`, `worker_candidate/runtime.patch`.
- **Tests** — `tests/bms_request_child.py`, `tests/test_bms_requests.py`, `tests/test_bookmyshow_rate_limit_gate.py`, `tests/test_capacity_probe.py`, `tests/test_clock_commits.py`, `tests/test_expedited_dolby_discovery.py`, `tests/test_filelock_windows.py`, `tests/test_final_corrections.py`, `tests/test_firestore_read_budget.py`, `tests/test_git_network_guard.py`, `tests/test_isolation.py`, `tests/test_rate_limit_emulator.py`, `tests/test_worker_reads.py`.
- **Report** — `docs/FIRESTORE_AND_BMS_CAPACITY_FINAL_REPORT.md`.
