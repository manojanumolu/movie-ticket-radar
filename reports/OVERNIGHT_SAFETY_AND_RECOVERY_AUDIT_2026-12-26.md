# Overnight safety and recovery audit

For review on 26 December 2026. Evidence gathered on 25 December 2026, 19:25 to
19:35 UTC (26 December, 00:55 to 01:05 IST). Read only: nothing in GitHub
Actions, Firestore, the catalogue or PR 53 was changed, and no request was sent
to BookMyShow.

Labels: **VERIFIED** (seen directly), **LIKELY** (inferred, reason given),
**NOT VERIFIED**, **REQUIRES OWNER DECISION**.

## Decision brief

| # | Question | Answer |
| --- | --- | --- |
| 1 | Is the pause genuinely safe? | **Yes, with one loose end.** All four workflows are off. Turning a workflow off does not cancel runs that already exist, so the stuck run of 7 December is not covered by it |
| 2 | Can any automatic process still send requests? | **None found**, apart from the very unlikely start of that stuck run |
| 3 | Are the 42 branches a real risk? | **Historical code.** None can start by itself. By hand they could, but only if a paused workflow is enabled again. The true number is 57 branches, `main` included: see section 4 |
| 4 | Can the stuck run execute? | **Very unlikely, not impossible.** If it did, it would contact BookMyShow with the old browser imitation |
| 5 | Are the 72 monitors and their histories preserved? | **Nothing suggests a loss, but it is not verified today.** The count was 72 at the last worker run. Firestore cannot be read from here |
| 6 | Why did the monitors become inactive? | Since 26 September: 3 reached their end time, and 35 endings fit "Stop" in the app. About 35 older ones cannot be explained from the logs |
| 7 | Is PR 53 technically safe? | **Yes for merging with its switch off.** Two points need a decision before it is ever switched on (section 7) |
| 8 | What authorization is missing? | Written permission from BookMyShow for this automated use, and a way in for a client that names itself |
| 9 | Should PR 53 stay open and unmerged? | **Yes** |
| 10 | The single safest next action | **Delete the stuck run 47899787777.** GitHub allows this for runs older than two weeks. It has no jobs and no logs, so nothing is lost |

## 1. Executive summary

- VERIFIED: the four workflows are `disabled_manually`, and no run of any
  workflow was created between the pause (19:14 UTC) and 19:32 UTC. That is a
  short time, and GitHub often starts this repository's schedules hours late, so
  the workflow state is the proof, not the silence.
- VERIFIED: on `main` one job sends requests, `check` in
  `bookmyshow-monitor.yml`. The other three workflows only leave it work.
- VERIFIED: the live code on `main` calls itself Chrome 140 on Windows, copies a
  browser's TLS handshake, and after a 401 or 403 tries again as another
  browser. Enabling the monitor before PR 53 is merged brings that back at once.
- VERIFIED: the stored monitor count never fell between 26 September and
  25 December. It rose from 35 to 72.
- NOT VERIFIED: the present content of Firestore. There is no access from here.

## 2. The pause

VERIFIED through the GitHub API, 25 December, 19:32 UTC.

| Workflow | ID | State | Changed (UTC) |
| --- | --- | --- | --- |
| BookMyShow monitor | 357320465 | `disabled_manually` | 19:14:02 |
| Catalogue sync | 357328962 | `disabled_manually` | 19:14:02 |
| Resolve movie | 357320466 | `disabled_manually` | 19:14:03 |
| BookMyShow diagnose | 357330717 | `disabled_manually` | 19:14:03 |

Runs in progress, waiting, pending or requested: 0. Queued: 1, the stuck run of
section 5. Last runs before the pause: monitor
[#1492](https://github.com/manojanumolu/movie-ticket-radar/actions/runs/51816158642)
(16:41 UTC) and Catalogue sync #417 (16:34 UTC).

## 3. Every way the code could run

### Automatic

| Path | Can it send? | Label |
| --- | --- | --- |
| Monitor schedule (`*/5`), and its start on a push to `data/monitors.json` | No, workflow off | VERIFIED (state) |
| Catalogue sync schedule (minute 17 of every hour) | No, workflow off. On `main` it only records a request for the monitor job | VERIFIED |
| Monitor supervisor (`:23`, `:53`) | Sends nothing itself. It can ask GitHub to start the monitor, only when a watch is running; GitHub refuses that for a workflow that is off | VERIFIED (code), LIKELY (refusal: documented in reports of others, not tried here) |
| Monitor watchdog (`:11`, `:41`) | Neither sends nor starts anything. `actions: read` only | VERIFIED |
| Tests, Dependency audit | Run tests with synthetic answers, and package audits | VERIFIED for `main` and PR 53 |
| "Probe lost runner", "Probe cancelled run" | Leftover entries. Their files are on no branch; they only ran `echo` and `sleep` | VERIFIED |
| Reusable workflows, `repository_dispatch` | None in use on `main`. `monitor-worker-relay.yml` is on two old branches, only callable from another workflow, and nothing calls it | VERIFIED |
| `workflow_run` | One old branch has it (`claude/catalogue-schedule-reliability`). GitHub follows this trigger only from the default branch | VERIFIED (file), LIKELY (rule) |
| The public app | Cannot send: without the worker's shared gate every request is refused (`DeniedGate`, `platforms/request_gate.py`). It can ask GitHub to start the monitor, which is off | VERIFIED for the code on `main`; that the app runs `main` is LIKELY |
| Scheduled reminders of this assistant | One, 3 January 2027: look for a Pillow fix. Nothing about BookMyShow | VERIFIED |
| Stuck run 47899787777 | See section 5 | |

### By hand

| Path | Label |
| --- | --- |
| Someone with write access enables a workflow and starts it, from `main` or any old branch | Possible |
| Someone runs an old version of the code on their own computer. The old catalogue commands needed no secret | Possible, outside GitHub's control. NOT VERIFIED whether anyone does |
| "Re-run" of an old run | GitHub refuses it while the workflow is off ([docs](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/disable-and-enable-workflows)) |
| "PVR INOX diagnose" | Contacts PVR INOX, not BookMyShow. Never scheduled |

### Deployments

- VERIFIED: GitHub's 100 latest deployment records are all named `production`,
  which is the environment the worker job runs in.
- LIKELY: no worker runs elsewhere. The repository holds a Cloud Run candidate,
  described as a proposal for staging. NOT VERIFIED: the Google Cloud and
  Streamlit accounts themselves, and the environment's branch rules; they cannot
  be read from here.

## 4. The branches

**Correction.** The 42 branches are those where *four* workflows send directly:
monitor, catalogue sync, resolve and diagnose. The monitor job itself sends on
every branch. So 57 of 58 branches, `main` included, hold sending code with
browser imitation. The one that does not is PR 53, where the switch is off.

What GitHub does with them (LIKELY, from its documented rules, not tried):

- Schedules run only from the default branch. No old branch runs by schedule.
- Their only push trigger names `main`, so a push to an old branch starts none
  of the four.
- "Run workflow" lets a person choose any branch, but only while the workflow is
  on. The switch belongs to the workflow, not to a branch, so the pause covers
  all branches.

So the pause is enough against all of them. The risk returns when one of the
four is enabled: then a person could start an old branch by hand, and that old
version would obey neither PR 53's switch nor, in the 42, the shared pause after
an HTTP 429. Leave "Resolve movie" and "BookMyShow diagnose" off for good unless
they are needed.

In every row, "Yes" under *Imitates, retries* means both: a browser's TLS
handshake and user agent, and another browser profile after a 401 or 403
(`platforms/http.py`). VERIFIED for all rows by reading each branch.

### The 42

| Branch | Commit | Date | Sends directly | Imitates, retries | Can be chosen by hand | Under GitHub's rules | Risk | Recommended |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `claude/inspiring-ritchie-m86kkj` | `f08b8da` | 2026-09-24 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Later: owner may delete, fully merged |
| `claude/upbeat-johnson-37x9n9` | `0f118e5` | 2026-10-06 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Later: owner may delete, fully merged |
| `claude/ticketradar-auth-and-showtime-explorer` | `6e78bd3` | 2026-11-05 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Later: owner may delete, fully merged |
| `claude/clever-gates-0j64o6` | `dfae1c9` | 2026-11-06 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Later: owner may delete, fully merged |
| `claude/phase-5-security-remediation` | `10250cf` | 2026-11-15 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Later: owner may delete, fully merged |
| `claude/priority-1-reliability-fixes` | `d774a0e` | 2026-11-15 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Later: owner may delete, fully merged |
| `claude/test-isolation-and-safe-dry-run` | `a73f2d4` | 2026-11-15 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Later: owner may delete, fully merged |
| `claude/phase-6-performance-optimization` | `9043652` | 2026-11-16 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Later: owner may delete, fully merged |
| `claude/magical-galileo-adxauj` | `07bcb38` | 2026-11-17 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Later: owner may delete, fully merged |
| `claude/phase-7-production-security` | `4e23127` | 2026-11-17 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Later: owner may delete, fully merged |
| `claude/relaxed-turing-mw4fer` | `373e091` | 2026-11-18 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Later: owner may delete, fully merged |
| `claude/optimistic-thompson-07yce7` | `2f46088` | 2026-11-21 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Later: owner may delete, fully merged |
| `hardening/check-delivery` | `bdffab8` | 2026-11-25 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Has 7 commit(s) not in main: review before any deletion |
| `hardening/recovery` | `8ba5f1e` | 2026-11-25 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Has 9 commit(s) not in main: review before any deletion |
| `hardening/worker-runtime` | `69438c1` | 2026-11-25 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Has 1 commit(s) not in main: review before any deletion |
| `hardening/workload-identity` | `41638d2` | 2026-11-25 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Has 2 commit(s) not in main: review before any deletion |
| `claude/admin-only-monitor-creation` | `5fcb0fa` | 2026-11-26 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Later: owner may delete, fully merged |
| `claude/charming-bardeen-9al13c` | `00b9315` | 2026-11-26 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Has 8 commit(s) not in main: review before any deletion |
| `claude/doomsday-single-pass` | `7d8527c` | 2026-11-26 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Later: owner may delete, fully merged |
| `claude/respect-monitor-intervals` | `76bea8c` | 2026-11-26 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Later: owner may delete, fully merged |
| `claude/restore-monitor-segments` | `93defcb` | 2026-11-26 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Later: owner may delete, fully merged |
| `claude/schedule-delivery-evidence` | `2e1bd62` | 2026-11-26 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Has 1 commit(s) not in main: review before any deletion |
| `hardening/production-isolation` | `003a49f` | 2026-11-26 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Has 11 commit(s) not in main: review before any deletion |
| `release/consolidated-hardening` | `f8e7c91` | 2026-11-26 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Later: owner may delete, fully merged |
| `codex/shared-listing-fetch` | `1cb6534` | 2026-11-29 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Later: owner may delete, fully merged |
| `claude/session-restore-resilience` | `cf85549` | 2026-11-30 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Later: owner may delete, fully merged |
| `claude/missed-scan-watchdog` | `29262f7` | 2026-12-01 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Has 1 commit(s) not in main: review before any deletion |
| `claude/catalogue-rate-limit-stop` | `f0eb79c` | 2026-12-02 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Later: owner may delete, fully merged |
| `claude/catalogue-schedule-reliability` | `e7245fa` | 2026-12-02 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Later: owner may delete, fully merged |
| `claude/catalogue-worker-dispatch` | `8c278ab` | 2026-12-04 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Later: owner may delete, fully merged |
| `claude/beautiful-tesla-9o42t1` | `4b33b89` | 2026-12-07 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Has 1 commit(s) not in main: review before any deletion |
| `claude/intended-journal-fail-closed` | `e4a2f02` | 2026-12-07 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Later: owner may delete, fully merged |
| `claude/monitor-watchdog` | `be5fa85` | 2026-12-07 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Later: owner may delete, fully merged |
| `claude/test-git-network-guard` | `1155380` | 2026-12-07 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Later: owner may delete, fully merged |
| `claude/email-smtp-diagnosis-1796845702` | `9eaac85` | 2026-12-09 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Later: owner may delete, fully merged |
| `claude/handover-supervisor-1796925556` | `90f6476` | 2026-12-10 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Later: owner may delete, fully merged |
| `claude/monitor-extend-days-1796931502` | `e8c62f1` | 2026-12-10 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Later: owner may delete, fully merged |
| `claude/reliability-lifecycle-1796968838` | `df3f548` | 2026-12-11 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Later: owner may delete, fully merged |
| `codex/monitor-reliability` | `c10582a` | 2026-12-11 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Has 1 commit(s) not in main: review before any deletion |
| `claude/high-reliability-1796997739` | `f36eecf` | 2026-12-12 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Later: owner may delete, fully merged |
| `claude/app-audit-corrections` | `626ab6b` | 2026-12-13 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Later: owner may delete, fully merged |
| `claude/stale-module-reload-1797232733` | `d183359` | 2026-12-14 | Yes | Yes | Yes | By hand only; blocked now | Low while paused | Keep paused workflows off. Later: owner may delete, fully merged |

### The other 16

| Branch | Commit | Date | Sends directly | Imitates, retries | Risk |
| --- | --- | --- | --- | --- | --- |
| `main` | `7dd1fa7` | 2026-12-25 | Monitor job only | Yes | This is the live code: resumes if the monitor is enabled |
| `claude/admin-two-minute-interval` | `3b809ff` | 2026-12-14 | Monitor job only | Yes | Low while paused |
| `claude/monitor-save-refusal-1797276944` | `dedd6c3` | 2026-12-14 | Monitor job only | Yes | Low while paused |
| `claude/firestore-read-budget-1797297850` | `6d12d56` | 2026-12-15 | Monitor job only | Yes | Low while paused |
| `claude/firestore-bms-capacity` | `9ada0ac` | 2026-12-16 | Monitor job only | Yes | Low while paused |
| `claude/release-reliability-2026-12-17` | `33a422d` | 2026-12-17 | Monitor job only | Yes | Low while paused |
| `claude/catalogue-budget-restore` | `8184077` | 2026-12-18 | Monitor job only | Yes | Low while paused |
| `claude/catalogue-full-pass` | `8ee3d1d` | 2026-12-18 | Monitor job only | Yes | Low while paused |
| `claude/catalogue-every-2h` | `643b2e3` | 2026-12-19 | Monitor job only | Yes | Low while paused |
| `claude/catalogue-budget-packing` | `5a2ff96` | 2026-12-20 | Monitor job only | Yes | Low while paused |
| `claude/catalogue-budget-cap` | `3442028` | 2026-12-24 | Monitor job only | Yes | Low while paused |
| `claude/firestore-read-optimisation` | `bcb3d6d` | 2026-12-25 | Monitor job only | Yes | Low while paused |
| `claude/original-architecture-recovery` | `f481ec9` | 2026-12-25 | No: switch off | No | None while the switch is off |
| `claude/sweet-planck-hn9p5q` | `de93380` | 2026-12-25 | Monitor job only | Yes | Low while paused |
| `claude/tests-and-audit-split` | `48aceaa` | 2026-12-25 | Monitor job only | Yes | Low while paused |
| `claude/ticketradar-complete-reliability-recovery` | `fd122c7` | 2026-12-25 | Monitor job only | Yes | Low while paused |

This report was then added to `claude/sweet-planck-hn9p5q`, on top of `main`.

No branch was changed or deleted. Deleting merged ones later is tidy, not
urgent: it also removes the hand-start path for good. REQUIRES OWNER DECISION.

## 5. The stuck run of 7 December

VERIFIED:

| | |
| --- | --- |
| Run | [47899787777](https://github.com/manojanumolu/movie-ticket-radar/actions/runs/47899787777), Catalogue sync #278, attempt 1 |
| Commit, branch | `7d8097c91c79f64f0d390282b3c656a3cc74c6fd`, `main` |
| Event | `workflow_dispatch` |
| Created, last changed | 7 December 2026, 19:15:20 UTC, both |
| Status | `queued`, no conclusion |
| Jobs, check runs, approvals waiting, billed time, logs | 0, 0, 0, none, none |
| Cancel and force-cancel (tried once each, 25 December) | HTTP 409, "Cannot cancel a workflow run that has not been queued yet" |

**Why it is stuck.** LIKELY a fault at GitHub while creating it. Monitor run
#1183 (47899785426) was started two seconds earlier and ended as
`startup_failure`, without a job. The worker had started both. GitHub never got
as far as making a job here, so no runner was ever assigned.

**Can it still run?** LIKELY not:

- It has not moved in 18 days.
- It does not hold its queue. The workflow allows one run at a time, yet 139
  later runs were created and the recent ones finished.
- GitHub's [troubleshooting page](https://docs.github.com/en/enterprise-server@3.23/actions/how-tos/troubleshoot-workflows)
  describes this state: a run that stays queued and answers cancellation with
  409 is out of step, and cancelling may not clear it.

But it cannot be ruled out, and **the pause does not cover it**: GitHub's
documents say that disabling a workflow does not cancel its existing runs.
Enabling the workflow later should make no difference to it, but that is NOT
VERIFIED.

**If it did run**, it would not be harmless. VERIFIED by reading its commit: that
version contacts BookMyShow from its own job, imitates browsers, needs no
secret, and has none of the shared limits, which came later. Its own "is a sync
due" test, run here on its own files, says yes. It would then also save its
catalogue over today's (kept in Git history, so recoverable).

**What GitHub offers**

1. *Delete it.* Allowed for a run that is completed
   [or more than two weeks old](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/delete-a-workflow-run).
   It is 18 days old. Not tried: deleting runs was not allowed tonight. NOT
   VERIFIED that GitHub will accept it.
2. *Wait.* GitHub lists a limit of 35 days for a run, waiting included, after
   which it is cancelled. That would be 11 January 2027, about 19:15 UTC. NOT
   VERIFIED for a run in this state.
3. *Ask GitHub Support.*

It is reasonable to leave it alone for a night. Deleting it is better.
REQUIRES OWNER DECISION.

## 6. The saved data

There is no Firestore access from here: no key, and none was looked for. What
follows comes from the worker's logs and from Git.

| Item | Finding | Label |
| --- | --- | --- |
| Monitors stored | 72, last counted by run #1492, 25 December, 16:41 UTC | VERIFIED then, NOT VERIFIED now |
| Monitors running | 0 in the same run | VERIFIED then |
| Lost monitors | The count never fell from run #406 (26 September: 35) to #1492 (72). A deletion hidden by a creation at the same time would not show | LIKELY none |
| Changes since the pause | None by this work. The worker, the only job that changes monitors on its own, is off | VERIFIED for this work |
| Stopped or expired, for each record | | NOT VERIFIED |
| Accounts, alert history | No log counts them | NOT VERIFIED |
| Catalogue | 28 films, 110 of 111 event and date reads fresh, status OK, synced 25 December, 22:06 IST. Unchanged on `main` since commit `7dd1fa7` | VERIFIED |

The app itself still works, so people signed in can stop, extend, create or
delete their own monitors. The pause does not freeze the data.

### Why no monitor is running

A monitor leaves the running state in the code in two ways only: it passes its
end time, which the worker logs as `expired=1`, or it is stopped in the app
(`Monitor.expire` and `Monitor.stop`, `monitor/models.py`). Nothing in
today's code stops one after an alert, a failure or an HTTP 429.

All logs GitHub still holds were read: 1,024 runs, #406 to #1492.

| Group | Endings | Label |
| --- | --- | --- |
| Reached the end time | 3: 25 October (run #598), 9 November (#709), 10 December (#1262) | VERIFIED |
| Disappeared from the running ones with no expiry logged: 4 in October, 24 in November, 7 in December | 35 | LIKELY stopped by hand in the app |
| Changed by the application by itself | None found, and no code that would | LIKELY none |
| Caused by the scheduler or a failed worker | None. The worker reports what is running; failed checks left monitors running | LIKELY none |
| Already stored on 26 September | About 35 records | **Unexplained**: older logs are gone (GitHub keeps 90 days) |

38 endings against 37 records added since then fits one of them having been
resumed or an older one having ended later. This counts endings, not records:
it is not proof for each of the 72. Each record holds the answer itself, in
`status`, `stopped_at` and `stopped_reason` ("Stopped manually." or "Reached the
end time you set."). My Monitors in the app shows each person their own.

The last to end was "Miss Kaalika Missing" at INOX, 24 December, 20:11 UTC, four
minutes after its alert.

## 7. PR 53

Head `f481ec9e526124b1e0bbcd7e76bae92a36190fb6`, open, not merged, no conflicts,
not touched tonight.

**Tests.** Run here tonight on that commit: ten safety test files, 396 passed,
0 failed, 0 skipped, all with synthetic answers. On GitHub for the same commit
(runs [51832434768](https://github.com/manojanumolu/movie-ticket-radar/actions/runs/51832434768)
and 51832429945) `pytest`, `candidate-pytest`, `firebase-emulators`,
`windows-filelock`, `worker-image` and `worker-dependency-audit` succeeded.
`app-dependency-audit` failed for Pillow 13.0.0, CVE-2026-137940, which has no
fixed release.

| # | Requirement | Finding | Evidence |
| --- | --- | --- | --- |
| 1 | No browser imitation | VERIFIED. User agent `TicketRadar/1.0 (automated; personal ticket-availability monitor)`; no browser headers; `curl_cffi` gone | `platforms/http.py`; `test_the_client_says_what_it_is` |
| 2 | No change of identity after a refusal | VERIFIED. One client, and no other way in is tried | `test_a_refused_city_listing_is_not_asked_for_another_way` |
| 3 | 401 or 403 stops requests | VERIFIED, for every process, for seven days. **Then one request is sent automatically: see below** | `test_a_refusal_is_final_and_stops_every_process` |
| 4 | Switch off by default | VERIFIED | `platforms/access.py:16`; `test_it_is_off_in_the_code` |
| 5 | Nothing switches it on silently | VERIFIED. A constant in the code; no setting, input, secret or workflow changes it. Only tests set it | search of all files |
| 6 | Cancelled and crashed workers are counted | VERIFIED in simulation. 10 requests are assumed sent | `test_a_runner_that_ended_without_saying_is_allowed_for`, `test_a_killed_runner_is_followed_by_an_exact_but_careful_one` |
| 7 | No film starves another | VERIFIED in simulation, for up to five films. The catalogue does stop refreshing with five | `test_a_film_leaves_the_room_to_events_unread_for_longer`, `test_more_monitors_than_there_is_room_for_take_turns` |
| 8 | Incomplete is never "unavailable" | VERIFIED in simulation | `tests/test_partial_reads.py`; `test_a_failed_check_is_unknown_and_never_unavailable` |
| 9 | Alerts, history, login, rules, watchdog intact | VERIFIED: no change to `firestore.rules`, `auth/`, `config/`, `monitor/state.py` or `notifications/`. Supervisor and watchdog changed: they stay quiet while the switch is off | diff against `main` |
| 10 | No data migration | VERIFIED. One new worker document, `bookmyshow_allowance`; nothing existing changes shape | `monitor/allowance.py` |

### To settle before the switch is ever turned on

1. **One automatic request seven days after a refusal.** After a 401 or 403 the
   pause ends by itself and one request goes out to see whether BookMyShow
   answers. "A refusal is final until the owner says otherwise" would be
   stricter, and fits the project's policy better. REQUIRES OWNER DECISION.
   Recommended: change it before Stage 4.
2. **The first run is not one watch alone.** The monitor's job also runs a
   catalogue sync that is due, up to 18 requests. A test with a single watch
   needs the sync held back, or must count its requests too.

### What has no independent test

- Whether BookMyShow answers the honest client at all. In September it refused
  every plain request, in both test runs. LIKELY it would again.
- Five-minute checks on real GitHub runners with this code. Only simulated.
- A runner that is really killed; the tests stop the loop from inside.
- That no workflow file turns the switch on. Checked by reading, not by a test.
- A general block on network access in the test suite. Each test brings its own
  synthetic answers.
- Undoing the merge was rehearsed on 25 December and gives `main` back exactly,
  **with its browser imitation**. Turn the workflows off before ever doing it.

## 8. Authorization by BookMyShow

Public search results only. No BookMyShow page was opened and nobody was
contacted.

| Question | Finding | Label |
| --- | --- | --- |
| Official public API or developer documents for India | None found. One third-party listing also says there is none | LIKELY none |
| Official access for developers or partners | No public application process found. A "BookMyShow Partner" app exists for cinemas already working with it, to see their sales | LIKELY by agreement only |
| BIGTIX | A search result describes API documents (`apidoc.bigtix.io`) for partners of BookMyShow *Southeast Asia*, with credentials on request. Nothing shows that it covers India, cinemas or this use; a second search did not find it again | NOT VERIFIED |
| Terms on automated access | BookMyShow's own terms did not come up in the search and were not opened. Whether they allow or forbid this is unknown | NOT VERIFIED |
| "BookMyShow scraper" services | They exist. They are not authorization by BookMyShow | Not usable |

**No legitimate access method could be verified.** General terms would not be
enough either: this app is an automated monitor using the website's own,
undocumented addresses.

A permission would have to say, in writing:

1. Who gives it, for BookMyShow (Bigtree Entertainment), and who may use it.
2. That automated checks of showtimes and availability for personal alerts are
   allowed, and for which cities, films or theatres.
3. How often. The design's limit is 18 requests in any 10 minutes and 36 in
   any 30.
4. Which addresses or API to use, and the key or exception by which a client
   that names itself gets through from GitHub's runners.
5. Whether saving the results and mailing alerts is allowed.
6. How long it lasts, and whom to tell when something goes wrong.

## 9. Recovery plan

A plan only. Each stage needs the one before.

| Stage | What | Done when |
| --- | --- | --- |
| 1. Paused (now) | Workflows off, data kept. Remove the stuck run. Check the 72 records read only, or in the app | The run is gone; the counts are noted |
| 2. Authorization | Written permission as in section 8. If it names an official API, the adapter must be written for it: PR 53 uses the website's addresses | The owner has it on file |
| 3. Merge | Owner reviews this report, the seven-day question is settled, CI is green, owner approves. Merge with the switch **off**, then turn it on in a separate change of one line | `main` holds the honest client |
| 4. One watch | Only now enable "BookMyShow monitor". One new, valid ALLU Dolby watch at five minutes. Hold back or count the first catalogue sync | At most 18 requests in 10 minutes; any refusal stops everything |
| 5. Two runs | Enable "Catalogue sync". Two worker runs in a row | No gap over 6 minutes, no 401, 403 or 429, sync complete, the records of Stage 1 all there |
| 6. Second film | Add one watch for another film | Both keep their interval |

**Never enable the monitor before PR 53 is merged**: `main` would imitate a
browser again at the next schedule. Stop at once on any refusal, a wrong or
repeated alert, or missing data: set the switch back to off, or disable the
workflow. Old, ended monitors stay ended throughout.

## 10. Decisions for the owner

1. **Delete stuck run 47899787777?** Recommended: yes.
2. **Ask BookMyShow for written permission?** Only the owner can. Without it,
   everything stays paused.
3. **After a refusal: one automatic try after seven days, or stop until you say
   so?** Recommended: stop until you say so.
4. **Allow a read-only look at Firestore, to explain each of the 72?** Optional.
   It needs a way in that can only read; do not send a key in a chat.
5. **Old branches: keep or delete the merged ones?** Not urgent.

PR 53 stays open and unmerged, with its switch off, whatever is decided on these.

## How this was checked

GitHub's API (workflows, runs, jobs, check suites, deployments), the files of all
58 branches, the logs of 1,024 monitor runs, 396 local tests, and web search.
Refused from here: GitHub's environment settings, variables and webhooks.
