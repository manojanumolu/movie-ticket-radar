# Firestore and BookMyShow capacity report

## Status (16 December 2026)

The offline engineering work is complete. Production readiness is **not** established: no test in this report touched production Firestore, BookMyShow, email or GitHub Actions schedules, and production read billing, quota headroom and index behaviour were not measured.

This pass fixed one correctness bug and closed two test gaps:

- **Long BookMyShow holds caused false outage alerts.** With the request gate now honouring a `Retry-After` of up to seven days, the supervisor and watchdog read a healthy worker waiting out a pause as "monitoring has STOPPED". Both now recognise a valid shared pause (see below). Dead-worker recovery and ordinary outage alerting are unchanged.
- **Quota exhaustion.** `RESOURCE_EXHAUSTED` is no longer retried by the worker's transaction loops (`save_state`, `update_worker_doc`, `sweep_orphan_states`). The REST client and worker-loop behaviour from the earlier pass is now pinned by regression tests.
- **This report** was rebuilt from measured probe counts. Unsupported completion scores from the earlier version were removed.

Evidence is labelled throughout as **measured offline** (counted by tests on fakes), **projected** (arithmetic on measured counts plus stated assumptions) or **production** (none available).

## Release-reliability pass (17 December 2026)

Integration branch `claude/release-reliability-2026-12-17`: current `main` (bot data commits only since `c1893eb`), merged with `claude/firestore-bms-capacity` at `9ada0ac`, plus the fixes below. Local only; nothing here has run in production.

### Catalogue sync: why it "finished in seconds" with stale data

The catalogue workflow only checks the due rule and starts the worker job; the sync itself runs inside that job (`tools/bms_requests.py` → `sync_catalogue.py`). Production evidence (worker run #1400, 15 Dec 20:11 IST): the city listing was the shared gate's recovery probe after a one-day pause; the gate then spaced the next read 60 s later and held the first film's detail request. Nothing was sent, but `sync_region` treated that local hold as BookMyShow's 429: it failed the film, set the request budget and its ceiling to the minimum (8), started its own two-hour cooldown and read no film. The ceiling then grows by 2 only after 4 clean runs, so on 17 Dec each run planned 10 requests (about three films of 35) and 25 films were overdue. A full detail pass for that listing costs 145 planned requests.

Fix (`monitor/catalogue.py`): a request the gate held (`PlatformRateLimited.refused`, nothing sent) is distinguished from a BookMyShow 429. A hold that ends within 90 s is waited for by the gate at the exact request that met it (`SharedGate.hold_wait`), so nothing already answered is asked again (review fix; the first version retried the whole film). A film held mid-read after some requests were answered is reported with its actual request count; the adapter returns no partial read for it, so its stored detail is kept and nothing of the interrupted read is stored. After a genuine 429 the learned limit counts requests actually answered (`requests_answered`), not planned film costs. An unfinished sync records `outcome: incomplete`, exits non-zero, keeps its request queued and leaves its slot due. A longer hold stops the pass with nothing sent, reports PARTIAL, and changes neither the budget, the ceiling nor the catalogue cooldown, and fails no film. A genuine 429 behaves exactly as before. A film named twice in the listing is stored and read once. Each run logs an `outcome:` line; `sync_catalogue.py` warns about overdue details and gate holds.

Evidence, same fixtures before and after (`tests/test_catalogue_sync_integrity.py`): with `origin/main`'s code the #1400 scenario reads 0 of 6 films and logs `next sync's budget 8; cooldown until …`; with the fix it reads 6 of 6, status OK, budget unchanged at 18. Seven of the file's 20 tests fail on the old code. The quickbook listing is one non-paginated request, so there are no continuation tokens to lose; detail reads cover at most three dates per film by design (`DATE_SWEEP`).

The stored ceiling of 10 that this defect produced persists in `data/catalogue.json` until a genuine 429 or the slow ceiling probe moves it. Resetting it is a production data change and needs approval.

### Additional Firestore measurements (counting fake, offline)

| Operation | Reads | Writes |
|---|---:|---:|
| Catalogue sync, open, per BookMyShow request sent | 1 | 0 |
| Catalogue sync during a pause (listing held) | 1 | 0 |
| Catalogue sync recovering (probe + ramp), 6 requests | 14 | 7 |
| Catalogue sync stopped by a 429 after 2 answers | 4 | 1 |
| Scheduled supervisor, dead worker, both recoveries die (10 min) | 220 | 0 |

The catalogue itself is a committed file, not Firestore. Four syncs a day at the current learned ceiling (about 10–20 requests) cost about 44–84 reads/day; at `BUDGET_MAX` (160) the theoretical maximum is 644.

### Daily projections including the catalogue (superseded by "Capacity accounting rebuilt", below)

| Scenario | Reads/day | Writes/day | Margin to 35,000 |
|---|---:|---:|---:|
| Normal, 5 monitors, compatible keys, no retries | 31,002 + ≤84 = ≤31,086 | 2,448 | ≥3,914 |
| Normal, worst modeled (incompatible, 2 retries) | 34,890 + ≤84 = ≤34,974 | 2,448 | ≥26 |
| Worst modeled with the catalogue at `BUDGET_MAX` | 35,534 | 2,448 | **−534 (over)** |
| Full day held by BookMyShow | 33,882 + 4 = 33,886 | 0 | 1,114 |
| Dead-worker outage day (2 runs × 220, then crash-loop guard ~20/run, watchdog, one dashboard tab) | ≈16,300 | 0 | ≈18,700 |
| Idle day (no running monitor) | well under 1,000 plus dashboard page loads | ≈0 | — |

The worst modeled normal case has almost no margin and can exceed 35,000 once discovery, extra dashboard tabs or a larger catalogue budget are added. Running fewer monitors, or keeping retries rare, keeps it inside; nothing in this pass changed intervals.

## Capacity accounting rebuilt (review pass, 17 December 2026)

An independent review recalculated about 34,978 reads/day against the 35,000 target and listed omitted activity. This section replaces the earlier projections. Every per-operation count below is **measured offline** on the repository's Firestore fakes (`tests/test_capacity_probe.py`, `tests/test_capacity_accounting.py`, `tests/test_catalogue_capacity.py`, `tests/test_bookmyshow_pause_health.py`); every daily figure is a **projection** from those counts and the stated assumptions. There is no production measurement.

### Measured per operation

| Operation | Reads | Writes | Source |
|---|---:|---:|---|
| Worker segment, 5 monitors `[2,5,5,10,10]`, compatible keys, no retries, discovery stubbed | 531 | 85 | capacity probe |
| Same, with the real sibling discovery (its listing re-reads fail in the fixture: an upper bound) | 601 | 85 | `test_mixed_segment_with_real_discovery_capacity_counts` |
| Same, incompatible keys, 2 transient retries per fetch, discovery stubbed | 666 | 85 | capacity probe |
| Worker segment during a confirmed hold | 610 | 0 | capacity probe |
| Handover / scheduled supervisor / watchdog snapshot, healthy | 10 each | 0 | capacity probe |
| Same during a valid hold (handover, scheduled, watchdog) | 11 / 21 / 11 | 0 | pause-health tests |
| Scheduled supervisor, dead worker, both recoveries die | 220 | 0 | pause-health tests |
| Dashboard page load (5 monitors, 5 states, newest 50 history, settings) | 61 | 0 | accounting tests |
| Dashboard live panel tick (every 30 s while a tab is open) | 5 | 0 | accounting tests |
| A second load in the same interaction (cached) | 0 | 0 | accounting tests |
| History line with its de-duplication (≤ 8 read by design; 3 in the fixture) | ≤ 8 | 1 | accounting tests |
| History read when its range index is missing (fallback) | the whole history (200 in the fixture) | 0 | accounting tests |
| Catalogue / resolve / diagnostics CLI permit (`ratelimit.require`) | 1 | 1 | accounting tests |
| Catalogue sync, per BookMyShow request sent / during a pause / recovering (6 requests) / 429 after 2 answers | 1 / 1 / 14 / 4 | 0 / 0 / 7 / 1 | catalogue capacity tests |
| Discovery's worker documents (config, pending) per discovery pass | 2 | ≤ 1 | accounting tests |

### Assumptions (not measured)

- 28.8 worker segments, 28.8 handovers, 48 scheduled supervisor and 48 watchdog runs a day.
- One dashboard tab open all day (14,400 live-panel reads); each additional always-open tab adds 14,400. A status change triggers one full rerun (61 reads); 20 a day assumed.
- 20 alerts or history lines a day (≤ 9 reads each).
- Four catalogue syncs a day at the current learned ceiling of about 20 requests (≤ 88 reads, 4 writes).
- History range index present. If it is missing, every page load reads the whole history: unbounded.
- Firestore client retries (up to 4 attempts on transient errors) and transaction re-runs on contention (up to 4) are not added: they multiply the affected operations by up to 4 while they last. Quota exhaustion is never retried.

### Projected reads per day

| Scenario | Reads/day | Writes/day | Against 35,000 |
|---|---:|---:|---|
| Normal: compatible keys, no retries, real discovery, 1 tab | 34,506 | ≈ 2,472 | 494 under: **not a defensible margin** |
| Same with no tab left open (page loads only) | 20,106 | ≈ 2,472 | 14,894 under |
| Worst modeled: incompatible keys, 2 retries, discovery, 1 tab | ≈ 38,394 | ≈ 2,472 | **over by ≈ 3,394** |
| Normal with 2 tabs open all day | ≈ 48,906 | ≈ 2,472 | **over** |
| Full day held, 1 tab, 20 reruns | 35,106 | ≈ 4 | **over by 106** |
| Full day held, 1 tab, no reruns | 33,886 | ≈ 4 | 1,114 under |
| Dead-worker outage day (2 × 220, then ~20/run), 1 tab | ≈ 16,301 | 0 | under |
| Recovery from a pause | normal + ≈ 21 (probe and ramp transactions) | + ≈ 7 | as normal |

Writes stay far under 14,000 in every scenario.

**Conclusion before the live-panel change.** Capacity safety under 35,000 reads/day was **not demonstrated** for five monitors at `[2,5,5,10,10]` with a dashboard tab left open all day: the live panel alone is 14,400 reads/day per tab, and the worker with discovery is about 17,300. The target is met with margin only if no tab stays open continuously, or with fewer or slower monitors. Neither the intervals nor the live panel were changed in this pass; reducing the live panel's 30-second polling (for example 60 seconds, or polling only while a monitor is due) is a product decision for the owner.

## Dashboard live panel: read only what can have changed (approved change)

`app.py::live_monitor_panel` used to wake every 30 s and read the state of every running monitor (5 reads per wake with five monitors): 14,400 reads/day per open tab. It now wakes every 60 s (`ui.live_poll.POLL_SECONDS`) and reads only monitors whose next check has come due (`last_check_at` + interval). A due monitor whose state has not moved yet is read again after 1, 2, then every 5 minutes. A full page load still reads every state, and the panel starts from those. A "Refresh status" button reads every running monitor at once. Display only: the worker, intervals, emails and alerts are untouched.

Hidden-tab pausing was investigated and not implemented. Streamlit's `run_every` is a browser `setInterval` with no visibility handling, and browsers keep running it in background tabs, throttled to about once a minute. Pausing would need a custom component reporting `document.visibilityState`. Due-aware reads already make a hidden tab cost the same small amount.

Measured on a simulated day (`tests/test_live_poll.py`; five monitors `[2,5,5,10,10]`, the worker writing 5–90 s after a check falls due):

| | Reads/day per open tab | Longest delay from the worker's write to the panel |
|---|---:|---:|
| Before (30 s, every monitor) | 14,400 | ≤ 30 s |
| 60 s alone (not chosen) | 7,200 | ≤ 60 s |
| 60 s, due-aware, worker on time (5–40 s late) | 1,671–2,198 | ≤ 55 s |
| 60 s, due-aware, worker 90 s late | 2,760 | 90 s |
| 60 s, due-aware, full day held by BookMyShow | 1,444 | — |

### Projections with the change (1 tab unless stated; page loads and 20 status re-runs a day kept)

| Scenario | Reads/day | Margin to 35,000 |
|---|---:|---:|
| Normal: compatible keys, no retries, real discovery | ≈ 22,866 | ≈ 12,134 (35%) |
| Normal, 2 tabs open all day | ≈ 25,626 | ≈ 9,374 |
| Worst modeled: incompatible keys, 2 retries, discovery | ≈ 26,754 | ≈ 8,246 |
| Full day held by BookMyShow | ≈ 22,150 | ≈ 12,850 |
| Recovery from a pause | normal + ≈ 21 | as normal |
| Dead-worker outage day (dashboard ≈ 2,725 incl. overdue re-reads, supervisor ≈ 1,360, watchdog 480) | ≈ 4,565 | large |

Writes are unchanged (about 2,472/day).

**Retries and contention.** If every worker state save re-ran its transaction four times all day (+≈ 7,344), the normal case is about 30,210. The normal margin absorbs a 70% increase in all worker reads for a whole day. Quota exhaustion is never retried. A missing history index remains unbounded (every page load reads the whole history) and is the one omission the margin cannot cover; the index must exist.

**Conclusion.** With the live-panel change, the 35,000 reads/day target holds with a margin of about 8,000–13,000 reads in every modeled scenario, including two open tabs, the worst modeled retries and a full held day. These are offline measurements and projections, not production figures; production billing should be checked after release.

## Runtime changes on this branch

Base `c1893eb`; first commit `3b0407d` (earlier capacity work); this pass adds the supervisor/watchdog and transaction changes.

| File/function | Change |
|---|---|
| `monitor/checker.py::_run_once`, `run_once` | Reuse segment state during confirmed holds; read only due state documents between orphan sweeps. Quiet successful checks validate the monitor inside the guarded state transaction; checks that can alert, deliver or record errors, and the ALLU failure-alert watch, still revalidate separately first. |
| `monitor/ratelimit.py::SharedGate.begin`, `current_hold` | No permit write on a held tick; no extra idle cooldown read. Every outbound request still reads the shared cooldown. |
| `platforms/request_gate.py::RETRY_AFTER_MAX` | 30 minutes → seven days. A one-day `Retry-After` is honoured fully. |
| `config/firestore.py::FirestoreClient._call` | `RESOURCE_EXHAUSTED` is raised after one request; other transient errors keep up to `MAX_ATTEMPTS` (4). |
| `config/firestore.py::FirestoreClient.query`, `monitor/state.py::_history_docs` | History reads limited to the newest 50, deduplication reads to the newest eight, with index fallbacks. |
| `monitor/worker.py::run_loop` | A quota error reaching the loop waits 15 minutes; the wait is skipped (segment ends) if it would cross the segment deadline. |
| `monitor/state.py::_retry_transaction` (**this pass**) | `save_state`, `update_worker_doc` and `sweep_orphan_states` begin a transaction again on a conflict or transient error, but never on `RESOURCE_EXHAUSTED`. |
| `monitor/watchdog.py::provider_hold`, `hold_explains`, `_paused_by_bookmyshow`, `_read_cooldown` (**this pass**) | Read the shared pause only when a monitor is stale and a worker run is in progress; excuse a monitor only when a valid pause explains its gap. |
| `monitor/supervisor.py::supervise`, `_paused`, `_announce_pause`, `_open_issues`, `_resolve` (**this pass**) | Verdict `paused` with a running successor and a valid pause; one bot-owned notice issue and one email per 429; the notice closes quietly when checks resume. |
| `tools/bms_requests.py::Runner` | Runner only creates and deletes its own `RUNNER_TEMP/bms-requests` clone, with path, link, junction and replacement checks. |
| `worker_candidate/runtime.patch` | Rebased in the earlier pass onto `config/firestore.py`, `monitor/checker.py` and `monitor/state.py`; still applies with `--whitespace=error` after this pass's `monitor/state.py` change. |

Unchanged and verified identical to `c1893eb`: `platforms/bookmyshow.py`, `monitor/models.py`, `monitor/policy.py`, `monitor/discovery.py`, `app.py`, `firestore.rules`, `.github/`. The 2-, 5- and 10-minute intervals and the ALLU Dolby watch's exact five minutes are unchanged (the capacity probe asserts the real watch at five minutes).

## Supervisor and watchdog during a long BookMyShow hold

### The bug (before this pass)

Neither job consulted the shared cooldown. Both judge progress by check times, which cannot advance while every BookMyShow request is held. Measured on the counting Firestore fake (`test_without_the_pause_reader_a_held_snapshot_is_an_outage`), with five monitors at `[2, 5, 5, 10, 10]`, a one-day pause begun three hours earlier, and a successor worker in progress:

- Handover supervisor: polled until its 15-minute window closed (29 snapshots, **290 reads**) and declared `outage`.
- Scheduled supervisor: declared `outage` at once (**20 reads**).
- Both would open the public outage issue and email "TicketRadar monitoring has STOPPED — ticket alerts are not being checked". The watchdog (`max(20 min, 3 × interval)` on `last_check_at`) would email "TicketRadar monitoring is interrupted".

An earlier offline simulation, whose log was not retained, reported 310 handover reads for the same scenario with a different baseline timing.

### The fix

`monitor.watchdog.provider_hold` reads `worker_runtime/bookmyshow_cooldown` (one GET, never a write) and accepts it only when it is consistent with what `request_gate.after_429` writes: `open`, `strikes >= 1`, `RETRY_AFTER_MIN <= pause_s <= RETRY_AFTER_MAX` (plus two minutes of skew), `last_429_at` not in the future, and `last_429_at < until <= last_429_at + pause_s` (`_hold_inconsistency`). Missing, unreadable, corrupt, parseable-but-inconsistent (for example defaulted `strikes` or `pause_s`) or implausible data returns no pause. `hold_explains` excuses a monitor only if it was not already stale when the 429 arrived, and only while the pause is in force or ended less than the monitor's ordinary limit, `max(20 min, 3 × interval)`, ago.

- **Watchdog.** When something is stale and GitHub reports a worker run `in_progress`, it reads the pause; explained monitors are removed from the stale set and logged in a `::notice::`. No email.
- **Supervisor.** In its loop, when running monitors are due but unproven, nothing is unreadable, and a successor run is `in_progress`, it reads the pause (at most once per five minutes while it explains nothing). If every due monitor is explained, the verdict is `paused` (a successful run) and it returns at once. An unexpired pause is announced through a bot-owned issue `TicketRadar notice: BookMyShow has paused checks (HTTP 429 rate limit)` whose body carries a hidden marker naming the 429's time, plus one email "TicketRadar: BookMyShow has paused checks until <time> IST". A notice that already names that 429 sends nothing. If GitHub cannot record the notice, or cannot list open issues with certainty (unexpected answer, more than 500 open), no email is sent. The text says ticket availability is unknown and is not a "no tickets" result; it never says monitoring stopped. A pause that ended within the grace gives `paused` without a notice. The notice closes, without email, only with evidence: a successful check after the 429 it names, or no running monitor left (stopped, expired or past its end), which the closing comment states without claiming checks resumed. Delivery is at most once: the notice is recorded before the email, so a refused or lost email is not retried; the supervisor's single concurrency group prevents concurrent duplicates; closing the notice by hand during a pause allows one more notice and email.
- **Unchanged.** No running worker: the supervisor dispatches a recovery as before (and reports `paused` once the recovered worker is running inside a valid pause); the watchdog emails. Missing, corrupt, unreadable, implausible, not-open or long-expired pause data, an unreadable monitor record, or a gap that began before the 429: ordinary outage behaviour. A monitor still unchecked once the grace after the pause ends: ordinary outage. Both jobs stay read-only on Firestore and send no BookMyShow requests.

### Regression coverage

`tests/test_bookmyshow_pause_health.py`, 58 tests, all passing (40 from the first pass, 18 from the review corrections):

| Case | Tests |
|---|---|
| Handover supervisor during a valid pause: `paused` within two simulated minutes, one notice, one email, one cooldown read | `test_handover_during_a_valid_pause_reports_paused_promptly` |
| Scheduled supervisor during a valid pause | `test_scheduled_supervisor_during_a_valid_pause_reports_paused` |
| Watchdog during a valid pause: no email, one cooldown read | `test_watchdog_during_a_valid_pause_is_quiet` |
| Dead worker during a pause: recovery dispatch, then `paused`; unrecoverable: outage | `test_dead_worker_during_a_pause_is_still_recovered`, `..._that_cannot_be_recovered_is_an_outage`, `test_watchdog_dead_worker_during_a_pause_alerts` |
| Missing, corrupt, unreadable, expired, implausible, not-open pause: outage as before (supervisor handover and scheduled; watchdog) | `test_without_a_valid_pause_the_outage_behaviour_is_unchanged` (12 cases), `test_watchdog_without_a_valid_pause_alerts_as_before` (5 cases) |
| One notice per pause; a new 429 updates it with one more email; no email when the notice cannot be recorded; quiet close on resume | `test_the_pause_notice_is_sent_once_per_pause`, `test_no_pause_email_when_the_notice_cannot_be_recorded`, `test_checks_resuming_close_the_pause_notice_quietly` |
| Grace after the pause ends, then ordinary outage | `test_after_the_pause_ends_a_grace_period_then_normal_alerting`, `test_watchdog_after_the_pause_ends_grace_then_alert` |
| Gap before the 429 not hidden; unreadable record not excused; no reader means old behaviour | `test_a_gap_that_began_before_the_429_is_not_hidden`, `test_watchdog_gap_before_the_429_is_not_hidden`, `test_unreadable_monitor_records_are_never_excused_by_a_pause`, `test_without_a_reader_nothing_changes` |
| Read counts with the real readers on the counting fake, zero writes | `test_snapshot_read_counts` (6 cases), `test_without_the_pause_reader_a_held_snapshot_is_an_outage` (2 cases) |
| Parseable but inconsistent pause records (missing or zero `strikes`/`pause_s`, `pause_s` below the minimum, `until` at or before the 429, `until` beyond `pause_s`, only `open`/`until`/`last_429_at`): outage as before in the supervisor and watchdog; every record the gate itself writes passes | `test_the_inconsistent_records_still_parse`, `test_an_inconsistent_pause_record_never_hides_an_outage` (9 cases), `test_the_gate_s_own_records_are_consistent` |
| Pause notice closes only with evidence: stopped, expired and past-end monitors close it without claiming checks resumed; checks predating the 429 keep it open; a check after the 429 closes it as resumed | `test_no_running_monitor_closes_the_notice_without_claiming_checks_resumed` (3 cases), `test_a_healthy_snapshot_without_a_check_after_the_429_keeps_the_notice_open`, `test_a_check_after_the_429_closes_the_notice_as_resumed` |
| No pause email when open issues cannot be listed with certainty (malformed answer, more than 500 open) across three runs | `test_no_pause_email_unless_the_open_issues_were_listed_with_certainty` (2 cases) |

The existing `tests/test_supervisor.py` and `tests/test_watchdog.py` pass unchanged.

## Quota exhaustion (`RESOURCE_EXHAUSTED`)

`tests/test_quota_exhaustion.py`, 11 tests, all passing. Without this pass's `monitor/state.py` change, the `save_state`, `update_worker_doc` and transaction-rule tests fail.

- `FirestoreClient._call`: exactly one request and no backoff sleep; the original error (`reason == "RESOURCE_EXHAUSTED"`, HTTP 429) is raised. `UNAVAILABLE` and a 429 without the quota reason still make four attempts.
- `save_state` and `update_worker_doc`: one transaction on quota; `STATE_SAVE_ATTEMPTS` / `WORKER_DOC_ATTEMPTS` on `UNAVAILABLE`. Conflicts (`ABORTED`) and unanswered calls still retry; `PERMISSION_DENIED` does not.
- `worker.run_loop`: 15-minute waits after a quota error (ticks at 0, 15, 30 and 45 minutes of a 50-minute segment); a 20-minute segment sleeps once and ends rather than sleep past its deadline; other transient errors keep the 30-second backoff.

Transaction semantics are unchanged: a quota error now leaves the loop the way an exhausted retry budget already did (rollback, then raise). The BookMyShow gate turns that into a fail-closed hold; the worker loop applies its 15-minute wait. A quota error is classified transient, so it never counts towards the worker's three-strike permanent-failure stop.

## Measured offline results

`tests/test_capacity_probe.py` runs `worker.run_loop` for a 50-minute segment at 30-second polling against the repository's counting Firestore fake, the unchanged BookMyShow adapter with its real shared request gate, and a fake HTTP session. The fixture uses the real ALLU Dolby watch identity for the five-minute entry, stubs city discovery, and has a quiet steady-state listing (no alerts, no history writes). Reads count returned query documents (minimum one per query), document GETs and transaction reads; writes count committed documents. Counts below were re-measured in this pass on Linux, Python 3.12, and match the earlier pass.

| Scenario (`[2, 5, 5, 10, 10]` unless stated) | Reads/segment | Writes/segment | Logical fetches | HTTP attempts | Checks | Wakes |
|---|---:|---:|---:|---:|---:|---:|
| One at 5 min | 131 | 20 | 10 | 10 | 10 | 90 |
| Five at 5 min, compatible | 581 | 60 | 10 | 10 | 50 | 90 |
| Mixed, compatible, 0 / 1 / 2 retries per fetch (HTTP 503) | 531 / 561 / 591 | 85 | 30 | 30 / 60 / 90 | 55 | 70 |
| Mixed, incompatible, 0 / 1 / 2 retries per fetch | 556 / 611 / 666 | 85 | 55 | 55 / 110 / 165 | 55 | 70 |
| Mixed, confirmed one-day hold | 610 | 0 | 0 | 0 | 0 | 100 |

Health-check snapshots (five running monitors; `test_snapshot_read_counts`, `test_capacity_probe.py`):

| Job | Healthy | During a valid hold (after fix) | During a hold, before fix |
|---|---:|---:|---:|
| Handover supervisor (per handover) | 10 | 11 | 290 (then false outage) |
| Scheduled supervisor (per run) | 10 | 21 (stale first snapshot, loop snapshot, one cooldown GET) | 20 (then false outage) |
| Watchdog (per run) | 10 | 11 | 10 (then false outage email) |

No health-check path writes to Firestore.

## Daily projections (projected, not measured)

Assumptions, all offline:

- Segments per day: `1,440 / 50 = 28.8`; one handover supervisor per segment.
- Scheduled supervisor and watchdog: 48 runs/day each (cron `23,53` and `11,41`).
- Dashboard: one tab continuously open on the monitor rail. `app.py::live_monitor_panel` (`@st.fragment(run_every=30)`) reads up to five state documents every 30 seconds: **14,400 reads/day**. One page load: **61 reads** (five monitors, five states, one settings document, 50 history documents), as in the earlier model; not re-measured in this pass.
- Writes come only from the worker segment.

**Worker-only** = segment reads × 28.8. **Total** = worker-only + handover (10 × 28.8 = 288) + scheduled supervisor (480) + watchdog (480) + dashboard (14,400 + 61). Rounded at the end. Targets: 35,000 reads/day, 14,000 writes/day.

### Normal operation

| Listing keys | 503 retries per fetch | Worker-only reads/day | Total reads/day | Read margin | Writes/day |
|---|---:|---:|---:|---:|---:|
| Compatible | 0 | 15,293 | 31,002 | 3,998 | 2,448 |
| Compatible | 1 | 16,157 | 31,866 | 3,134 | 2,448 |
| Compatible | 2 | 17,021 | 32,730 | 2,270 | 2,448 |
| Incompatible | 0 | 16,013 | 31,722 | 3,278 | 2,448 |
| Incompatible | 1 | 17,597 | 33,306 | 1,694 | 2,448 |
| Incompatible | 2 (worst modeled) | 19,181 | 34,890 | 110 | 2,448 |

These equal the earlier pass's figures: the healthy paths gain no reads from this pass (asserted at 10 per snapshot). The worst modeled case has 110 reads/day of headroom, which the omitted sources below can exceed.

### A full day held by BookMyShow

A continuous one-day pause, worker alive, five monitors, the same dashboard tab.

| Component | Reads/day after fix | Reads/day before fix |
|---|---:|---:|
| Worker (610 × 28.8) | 17,568 | 17,568 |
| Handover supervisor (11 / 290 × 28.8) | 317 | 8,352 |
| Scheduled supervisor (21 / 20 × 48) | 1,008 | 960 |
| Watchdog (11 / 10 × 48) | 528 | 480 |
| **Worker plus health checks** | **19,421** | **27,360** |
| Dashboard (14,400 + 61) | 14,461 | 14,461 |
| **Total** | **33,882** (margin 1,118) | **41,821** (over target) |
| Writes | 0 | 0 |

Before the fix the held day also opened the outage issue and sent "monitoring has STOPPED" emails. After it, one pause notice and email are sent per 429. Cooldown GETs on a held day: 48 (scheduled supervisor), 48 (watchdog) and 28.8 (handovers).

### Omitted sources and assumptions

Not in any projection:

- City discovery (including the expedited ALLU listing and its configuration reads), catalogue sync, URL resolution, diagnostics and other requested work.
- Extra event/date variants, alert and error history traffic, outage/recovery paths, and history index fallbacks (the ordinary history query is capped at 50 and deduplication at eight; a fallback can scan more).
- Additional dashboard tabs or accounts, full-app reruns that `live_monitor_panel` triggers on a status change, and page loads beyond one.
- Supervisor recovery loops, watchdog read retries (`READ_RETRY_WAITS`), transaction contention, overlapping incidents.
- The recovery probe and ramp after a pause expires.

Each extra gate read consumes margin: one more request per five-minute check costs about 288 reads/day, which alone would push the worst normal case over 35,000. Eleven more healthy-sized snapshots per day would consume its margin. Read counts are document operations on a fake transport, not billed production reads.

## Verification

### This pass (measured, Linux)

Linux container, Python 3.12 virtual environment built with `pip install --require-hashes -r ci/requirements-dev.lock` (includes `pytest-timeout`). Fakes only: no production Firestore, BookMyShow, SMTP or GitHub writes.

| Check | Command | Exit | Result |
|---|---|---:|---|
| Focused tests | `python -m pytest --timeout=300 tests/test_bookmyshow_pause_health.py tests/test_quota_exhaustion.py tests/test_capacity_probe.py tests/test_worker_reads.py tests/test_firestore_read_budget.py tests/test_bookmyshow_rate_limit_gate.py tests/test_supervisor.py tests/test_watchdog.py tests/test_bms_requests.py tests/test_dry_run_handover.py` | 0 | 412 passed |
| Full suite, once, after the final code change | `python -m pytest -q --timeout=300 -rfE` (the CI command plus a failure/error summary) | 0 | 3,767 collected; no failures or errors reported. A first attempt with an added `-p no:warnings` flag aborted at collection (the `filterwarnings` marker became unknown under `--strict-markers`); no test ran in it. |
| Quota fix guard | `tests/test_quota_exhaustion.py` against `monitor/state.py` from `3b0407d` | 1 | 3 failed, 8 passed: the `update_worker_doc` and `save_state` quota cases and the transaction-rule test fail without the fix. The current file was restored. |
| Compilation | `python -m compileall -q -f config monitor platforms notifications tests tools app.py run_monitor.py resolve_movie.py sync_catalogue.py` | 0 | Passed |
| Diff whitespace | `git diff --check` | 0 | Passed |
| Candidate patch | `git apply --check --whitespace=error worker_candidate/runtime.patch` | 0 | Applies to the working tree after this pass |
| Frozen files | `git diff --quiet c1893eb -- platforms/bookmyshow.py monitor/models.py monitor/policy.py monitor/discovery.py app.py firestore.rules .github/` | 0 | Identical to base |
| Candidate | `python tools/materialize_worker_candidate.py <scratch>/cand` from local commit `95a1d09`, then 11 focused modules (pause, quota, capacity, supervisor, watchdog, worker reads, read budget, rate-limit gate, worker service, monitor execution, notification outbox) | 0 | 399 passed. The local commit was made only so the materializer (which builds from HEAD) includes this pass; it was not pushed. |

Not run locally: the Docker worker image, the Firebase emulator suite and the JavaScript Firestore Rules suite (no emulator or Docker in this container), and the full candidate suite.

### CI on GitHub Actions

`Tests` workflow run `49756871640` on commit `3b0407d` (the earlier capacity work, before this pass) concluded **success** for all five jobs: `pytest` (Python 3.12, `--timeout=300`, plus `pip-audit`: no known vulnerabilities), `candidate-pytest`, `windows-filelock`, `firebase-emulators` (JavaScript rules suite and the Python emulator suites) and `worker-image` (Docker build and shadow health check). Counted from the progress output, `pytest` showed 3,570 passes and 117 skips, `candidate-pytest` 3,610 and 120; neither printed a summary line. `Tests` run `49765980652` on `e154e6f` (this pass's supervisor, watchdog, quota and report commits) concluded **success** for all five jobs: `pytest`, `candidate-pytest`, `windows-filelock`, `firebase-emulators` and `worker-image`. The review corrections that follow it are local and have no CI run yet.

### Earlier pass (Windows; log not retained)

The earlier pass reported a Windows full suite of 3,716 collected, 3,599 passed and 117 skipped (exit 0) under Python 3.10.11, plus focused Python 3.11 runs and local Firestore/Auth emulator runs. Those logs were not retained and those runs were not repeated here; this pass's Linux full suite and the CI run above supersede them. The historical test-harness failures it fixed are kept for traceability:

| Original failures | Classification | Exact root cause | Resolution |
|---|---|---|---|
| 14 failures in `tests/test_bms_requests.py`: `test_1b_a_scheduled_sync_runs_through_the_gate_and_commits_the_catalogue`, `test_2_a_catalogue_sync_with_firestore_unavailable_fails_closed_and_keeps_the_request`, `test_3_url_resolution_during_a_shared_pause_waits`, `test_4_url_resolution_when_the_gate_cannot_be_verified`, `test_5_diagnostics_during_a_shared_pause_send_nothing`, `test_6_diagnostics_when_the_gate_cannot_be_verified`, `test_8_a_429_met_by_the_requested_sync_holds_the_worker_and_the_next_request`, `test_8b_a_429_met_by_the_worker_holds_the_requested_work`, `test_9_after_the_pause_expires_the_requested_work_recovers_through_the_probe`, `test_10e_the_request_push_never_stores_the_token`, `test_12_a_persons_catalogue_request_is_synced_and_committed_like_before`, `test_12b_a_probe_request_changes_nothing_but_completes`, `test_12d_a_task_that_does_not_fit_before_the_segment_ends_waits_for_the_next`, `test_12e_the_runner_never_touches_the_workers_checkout` | Test-harness defect plus Windows Git lifecycle | The child process replaced `bms.build_session` only after package import had already created the provider singleton; bare-repository reads used `git -C` under modern Git's `safe.bareRepository=explicit`; repeated runner clones left readonly Windows worktree directories; the runner's `rmtree` ignored cleanup failures. | Replaced the package-level provider singleton session in `tests/bms_request_child.py`; added safe-bare Git compatibility and UTF-8 to test/BMS Git helpers; added readonly-aware worktree cleanup and clone retry in `tools/bms_requests.py`; no BMS adapter code changed. |
| 20 failures in `tests/test_clock_commits.py`: `test_successor_recovers_relist_after_both_writes_fail_and_worker_crashes[False]`, `[True]`, `test_review_reproduction_successor_pulls_the_predecessor_clock_before_listing`, `test_a_local_relist_mark_survives_a_newer_predecessor_clock`, `test_an_unpushed_relist_commit_is_rebased_over_a_clock_conflict`, `test_an_index_left_conflicted_by_an_earlier_autostash_is_recovered`, `test_a_relist_mark_survives_a_process_killed_between_the_hold_and_the_pull`, `test_a_routine_clock_held_by_a_killed_pull_is_restored_from_disk`, `test_a_failed_push_is_reported_kept_and_retried_idempotently`, `test_a_push_that_claims_success_without_reaching_the_remote_is_not_believed`, `test_a_failed_pull_keeps_the_mark_and_a_later_publish_delivers_it`, `test_final_publication_survives_the_remote_advancing_during_the_push`, `test_a_recovery_commit_rewound_off_the_remote_is_replayed_not_dropped`, `test_a_kill_at_any_git_step_of_a_pull_loses_neither_the_mark_nor_the_clock[True]`, `[False]`, `test_blocker1_a_patch_equivalent_recovery_commit_is_reapplied_not_lost`, `test_blocker2_a_timeout_during_rebase_continue_never_loses_the_held_clock`, `test_blocker3_a_remote_clock_moved_backwards_is_not_accepted_and_retry_restores_it`, `test_a_timestamp_learned_during_publication_is_verified_and_kept_until_published`, `test_a_failed_journal_refresh_fails_publication_and_keeps_the_journal` | Test-harness defect | The test's bare-repository helper invoked bare repos through `git -C` without the modern Git safe-bare compatibility setting. Exact traces ended in `subprocess.CalledProcessError` exit 128 from `git show main:data/discovery.json` or `git rev-parse main`, never a worker assertion. | Added `-c safe.bareRepository=all` and UTF-8 capture to the clock test helper. |
| 5 `tests/test_expedited_dolby_discovery.py::test_t6_the_workflow_step_as_written_passes_the_dispatch_safely[...]` failures: five parameter cases shown in the original run (`a11d0b1e0001`, empty, newline, newline plus `::stop-commands::x`, and `nope`) | Windows test-harness/environment | No `bash` on `PATH`; after finding Git Bash, the shim wrote an unescaped Windows path in `/bin/sh`. | Locate Git-for-Windows Bash or use a narrowly scoped skip only when no Bash exists; use a working-directory-relative `argv` shim. |
| `tests/test_filelock_windows.py::test_a_real_store_write_waits_for_another_process_and_lands` | Test-harness defect | `isolated_data` fixture had already created `data/`, but the test called `data.mkdir()` without `exist_ok=True`. | Changed the fixture setup to `data.mkdir(exist_ok=True)`. |
| `tests/test_final_corrections.py::test_windows_backend_is_selected_on_win32` | Test-harness defect | The test intentionally exercised `_posix_backend()` on Windows, but `fcntl` is not installed there. | Installed a fake `fcntl` module for that assertion only. |
| `tests/test_git_network_guard.py::test_local_and_bare_repositories_still_work` | Test-harness defect | Modern Git's bare-repository safety setting blocked `git -C <bare-repo> rev-parse/show` in the test helper. | Added `-c safe.bareRepository=all` and UTF-8 capture to the test helper. |

## What remains unverified

- **Production.** Billed reads and writes, quota headroom, data volume, index presence and fallback behaviour, real dashboard usage, GitHub's actual scheduling of the watchdog and supervisor, and BookMyShow's real `Retry-After` behaviour. No production measurement exists; offline tests do not establish production readiness.
- **Review corrections in CI.** Run `49765980652` covers `e154e6f`. The later cooldown-validation and pause-notice corrections have not run in CI until they are pushed.
- **The 15 December supervisor failures.** Several supervisor runs were reported to have failed in production on 15 December; this pass did not inspect them. Their cause was not investigated; this offline fix is not claimed to explain or resolve them.
- **Model gaps.** The omitted sources listed above; with them the worst normal case can exceed 35,000 reads/day.
- **Runner cleanup.** An interrupted runner may leave its temporary clone; a later invocation refuses to adopt or delete it. Use a fresh runner temporary directory.

No production Firestore access, live BookMyShow request, real email, monitor activation or configuration change, rules deployment, workflow dispatch, paid service or push occurred in this pass.

## Changed files relative to `c1893eb`

- **Guidance:** `AGENTS.md`, `.agents/skills/ticket-radar-efficient-work/SKILL.md`.
- **Runtime:** `config/firestore.py`, `monitor/checker.py`, `monitor/ratelimit.py`, `monitor/state.py`, `monitor/supervisor.py`, `monitor/watchdog.py`, `monitor/worker.py`, `platforms/request_gate.py`, `tools/bms_requests.py`, `worker_candidate/runtime.patch`.
- **Tests:** `tests/bms_request_child.py`, `tests/test_bms_requests.py`, `tests/test_bookmyshow_pause_health.py` (new), `tests/test_bookmyshow_rate_limit_gate.py`, `tests/test_capacity_probe.py` (new), `tests/test_clock_commits.py`, `tests/test_expedited_dolby_discovery.py`, `tests/test_filelock_windows.py`, `tests/test_final_corrections.py`, `tests/test_firestore_read_budget.py`, `tests/test_git_network_guard.py`, `tests/test_isolation.py`, `tests/test_quota_exhaustion.py` (new), `tests/test_rate_limit_emulator.py`, `tests/test_worker_reads.py`.
- **Documentation:** `docs/FIRESTORE_AND_BMS_CAPACITY_FINAL_REPORT.md`, `docs/monitor-watchdog.md`.
