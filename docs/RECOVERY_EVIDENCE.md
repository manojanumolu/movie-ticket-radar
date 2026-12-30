# Recovery evidence, 29 December 2026

## Owner decision

Keep collection paused. The application can process complete answers and send a simulated alert. Nobody has demonstrated that the live service will supply those answers again. The most recent watchdog also found zero running watches. An owner-approved restart needs both a permitted source and an active watch.

## Evidence boundaries

The starting point is remote main 639e96b993bc62f301b19d168ec75dc5be1f14b6. Local branch restore/original-implementation-2026-11-27 contained an additional Windows test fix ebf16295. Its test-only patch is included. No production Firestore documents, mailboxes, account sessions or provider endpoints were probed. Public Streamlit shell HTTP 200 does not establish authenticated functionality. Evidence for production state comes from existing GitHub logs and tracked snapshots.

Git history contains 3,021 reachable commits from 7d83739 (14 September IST). All eleven requested references are ancestors. Review used git log, git merge-base --is-ancestor, git show, git diff and the complete path history of data/catalogue.json. This is a history scan and targeted source review, not a manual line audit of every commit. Eleven locally known remote branches had tips outside main including hardening/worker-runtime, hardening/recovery and claude/missed-scan-watchdog. An unmerged tip alone cannot rule out cherry-picks. The candidate overlay is isolated from normal run_monitor.py. Earlier recovery reports describe intermediate versions. Current source and run SHAs take precedence.

## Catalogue versus monitoring

Run python tools/recovery_history.py from the repository root. Output columns after revision and IST time are total, rows with nonnegative age at most 5, 10, 15, 30, 60 minutes, stored status and explicit HTTP 429 marker. 330 dated snapshots among 331 path revisions. These rows measure proximity to file save, neither complete event/date coverage nor today's availability.

| IST snapshot | Revision | Within 10 min | Recorded |
|---|---|---:|---|
| Oct 1 | 7a4ee95 | 60/60 | OK |
| Nov 1 | 5f52f97 | 47/47 | OK |
| Nov 23 | 8b4f82c | 45/45 | OK |
| Nov 25 | 1f46501 | 53/53 | OK |
| Nov 27 | 3d69c8e | 45/45 | OK |
| Nov 28 | 113f616 | 5/45 | OK |
| Nov 29 | 549cf262 | 3/45 | OK |
| Dec 13 | c45d2862 | 1/58 | PARTIAL |
| Dec 25 | 7dd1fa7 | 3/28 | OK |
| Dec 28 | 2b07b6c | 0/28 | BLOCKED |

The November 28 and 29 rows have zero within five minutes. Later snapshots on the same days differ. All 28 retained December 28 rows were dated December 25.

Early successes used BookMyShow's own city listing and showtimes-by-event routes, grouped editions, cached row detail and date sweeps. Booking pages and the poster CDN belong to the same service ecosystem. No independent Hyderabad inventory feed was found. 7a4ee95 and 5f52f97 have identical platforms and monitor/catalogue.py trees. November added variant handling. Early history contains incomplete snapshots too. Success depended on the provider returning enough data.

The net 8b4f82c to 3d69c8e diff changed checker, discovery, sharing, state, worker, CI and maintenance. Due-only grouping prevented checking a slower monitor early. Discovery gained an optional Firestore clock. The intermediate single-pass and client changes (0b254a8, 81771f4, 21bf24c) must be distinguished from the net deployed code. No net adapter, catalogue, lockfile or scheduled catalogue workflow change across those endpoints. Neither 60604da...0ca6148 nor 3d69c8e..113f616 touches source. Both diffs contain only catalogue.json, discovery.json and showtimes.json under data/.

GitHub logs downloaded read-only, times below in IST. The count of lines mentioning 429 can exceed failed films and is not a request count.

* [45974933394](https://github.com/manojanumolu/movie-ticket-radar/actions/runs/45974933394) on Nov 27 finished 45 films and failed zero.
* [46073140317](https://github.com/manojanumolu/movie-ticket-radar/actions/runs/46073140317) on Nov 28 finished five and failed 40, with 41 HTTP 429 lines. [46127526597](https://github.com/manojanumolu/movie-ticket-radar/actions/runs/46127526597) finished eight and failed 37. [46188428377](https://github.com/manojanumolu/movie-ticket-radar/actions/runs/46188428377) finished three and failed 42. All green. At 113f616 the adapter retried 429 and sync_region unconditionally wrote OK after its detail loop. This concealed loss and added pressure once refusals started.
* This isolates a provider rate limit and an application reporting defect. Same film count, same code. Event breadth and burst traffic are plausible contributors. Exact thresholds, other tenants, concurrent requests, provider policy, IP reputation, deployment environment and the server's decision inputs remain unknown. No evidence connects GitHub enforcement on another project to these responses.
* Small watch sets read a subset periodically. A full catalogue involves far more pages in one burst. In a UTC 27 Nov through 13 Dec run-creation window the monitor API returned 518 runs. One log was unavailable. Summing checked and failed from top-level checker lines gave 5,649 and 9 (99.84%). 478 logs had a segment-end line with zero failed ticks. Median, inclusive observation of consecutive nonempty tick timestamps within each segment, was 299 seconds, 95th percentile 304 seconds and maximum 345 seconds. This excludes inter-segment outages, does not follow individual monitor IDs and cannot verify email delivery. Earlier 5,648 and 558 healthy segments were not reproduced. A wider Nov 26 through Dec 14 sample has 560 runs and a maximum within-run tick gap over 31 minutes.
* December budget commits b847100 and 01b90e3 constrained a segment. e0f7655 predates them. Restoration 4564209, 52071b9, f4e3adf and 174b609 separated jobs and removed cross-watch budgeting. Current checker groups compatible due monitors. reads.py tracks unanswered versions, discovery.py refreshes unresolved release watches, handoff.py transfers short-lived results. Current supervisor and watchdog inspect progress. Neither supplies tickets. A missed poll or a new event published and withdrawn between polls remains undetectable.
* e495406 and follow-ups changed HTTP identification and handling. Comparing 4edb449 against bbfa44a shows browser-style headers replaced by the explicit TicketRadar automated identity, with redirect and refusal protections. The independent full catalogue was back by bbfa44a. [52152793774](https://github.com/manojanumolu/movie-ticket-radar/actions/runs/52152793774) received HTTP 403 at the listing stage on Dec 28 around 00:01. This was before the later monitor-only restoration commits. Header changes are correlated, not a proven explanation. No exact provider-side reason was returned.
* [52164150789](https://github.com/manojanumolu/movie-ticket-radar/actions/runs/52164150789) and [52251242040](https://github.com/manojanumolu/movie-ticket-radar/actions/runs/52251242040) on 639e96b exited 3 before fetching. platforms/answers.py classifies refusals, request_gate.py retains the refusal until an owner decision, monitor/ratelimit.py consults shared state, platforms/access.py has empty RESUME_REFUSALS_UNTIL. A timed Retry-After and this persistent refusal have different recovery paths. Logs establish the shared hold at those times. Current Firestore contents and current external access are unknown.
* Dec 29 Actions API showed monitor, catalogue, resolve and BMS diagnose disabled manually. Tests active, latest observed main tests successful. [Supervisor](https://github.com/manojanumolu/movie-ticket-radar/actions/runs/52438028825) idle and [watchdog](https://github.com/manojanumolu/movie-ticket-radar/actions/runs/52442621051) running=0. No evidence that an ALLU watch was then active. No inference about why it stopped.

## Reproducing the comparison

Use Python 3.12 with ci/requirements-dev.lock. Run python tools/recovery_history.py and python tools/recovery_replay.py. The first runs the original listing projection against identical two-date, two-theatre and multi-format cases (1, 2, 3, 5 and 60 rows). The second extracts only Python source into temporary directories, disables network connections and name resolution in each isolated interpreter, and exercises the actual sync_region for five films with two dates and theatres. One film times out. The column for repeated work counts logical event/date fetches including intentional retries. Never use this harness on untrusted commits.

| Source | Resolved | Detail calls | Repeat calls | Sync verdict |
|---|---:|---:|---:|---|
| 7a4ee95, 5f52f97, 8b4f82c, 1f46501, 3d69c8e, 113f616 | 4/5 | 9 | 0 | OK |
| e0f7655 | 4/5 | 9 | 0 | PARTIAL |
| 639e96b and recovered normal pass | 4/5 | 11 | 2 | PARTIAL |

The replay also invokes each revision's actual MonitorState.is_due for 50 simulated minutes on identical one-minute ticks. The one, two, three and five watch workloads used the first N intervals in [5, 2, 10, 5, 5]. All nine trees produced 10, 35, 40 and 60 due decisions respectively. All five-minute simulated gaps were five minutes. This tests the due condition alone. The historical workflow, handover, external pacing and access restrictions determine when it can run.

The historical replay compares catalogue behavior. It does not reproduce authenticated traffic, historical worker runtimes or provider capacity. The recovered worker measurements below use current fixtures and the real scheduler on a simulated clock.

## Results and remaining limits

| Component | Historical behavior | Main at inspection | Recovery | Evidence | Remaining limitation | Verification |
|---|---|---|---|---|---|---|
| City catalogue | Could report OK after 40 failures | Independent full pass with per-answer saves, resume and explicit incomplete | Retains full mode and adds --incremental, individual six-hour expiry and separate cached, needed, refreshed, stale, unavailable, refusal, hold and oldest-read metrics | test_full_catalogue_sync.py, test_personal_recovery.py | Coverage bounded by city response and configured date sweep. A complete timed pass can still age. | Historical production and offline |
| Explorer | Whole-film timestamps concealed gaps | Shared event/date storage and UI age tracking | Future times rejected, home panel shows fully and partly fresh films, stale films and unread parts | monitor/refresh.py, ui/catalogue_health.py | Live freshness unknown. Stale and partly fresh counts can overlap. | Offline |
| Monitoring | Five-minute gaps common at small scale | Independent due times restored but disabled | Same 2/5/10 configuration, observed success gap survives errors and restarts | test_capacity_probe.py, test_personal_recovery.py | No hosted scheduler guarantee | Offline, historical logs |
| ALLU Dolby | Separate sibling event can open later | Generic release discovery, precise language and format matching | Real parser with synthetic listing outage, fresh provider instance and brief opening regression | test_expedited_dolby_discovery.py, test_allu_false_sold_out.py, test_event_reads.py | Must have active matching watch. No observation between polls. | Offline |
| Notification | Pending alerts and retries | Existing deduplication and delivery handling | Retains delivery history, shows last delivery error and avoids healthy claims from startup | test_notifications.py, test_alert_fuzz.py | Fake deliveries only. Mail acceptance cannot prove inbox delivery. | Offline |
| Access | Browser-like requests, retry bursts | Explicit client and shared refusal hold | Unchanged refusal protections, existing provider contract and opt-in local runner | 52152793774 and subsequent logs | Written scope or licensed alternative needed | Recorded production refusal, offline behavior |
| Operations | Repeated hosted handovers and commits | Four workflows disabled, zero running watches observed | Single-host Firestore-only process with local lock, no chaining or Git operations | personal_worker.py | One host only. Cloud catalogue publication separate. | Offline |
| Dashboard | Could display old evidence | Existing auth, UI and personal state | Collection health panel uses loaded account state. Unknown workflow status is explicit. | app.py and ui/catalogue_health.py | No live Actions query, no production login test | Offline |

### Measured offline counts

50 simulated minutes at five-minute intervals with independent event codes. Counts include the synthetic Firestore transport, handover snapshot and initial sweep. All 110 scheduled checks across these four cases succeeded. Median, p95 and maximum gaps were each 300 seconds in each case. No duplicate synthetic requests in these single-date cases.

| Films | Checks | HTTP fixture calls | Document reads | Document writes |
|---:|---:|---:|---:|---:|
| 1 | 10 | 10 | 133 | 21 |
| 2 | 20 | 20 | 253 | 31 |
| 3 | 30 | 30 | 293 | 41 |
| 5 | 50 | 50 | 373 | 61 |

Five compatible watches shared 10 requests for 50 checks, 343 reads and 61 writes. The held segment sent no listing request, 342 reads and one write. The independent mixed interval test produced 55 checks, 55 calls and 438 reads. Two transient retries raised it to 165 calls and 548 reads. UI example with five monitors, five states, 50 history lines and one settings document read 61, cached rerun zero and live panel five. No inference about production quota headroom.

The full city fixture has 45 films, 68 versions, 183 event/date requirements and 4,388 shows. The complete path reads each required page once. A second incremental pass one hour later made zero detail requests on the reduced-show fixture, and the six-hour boundary refreshed all 183. The listing is always checked. Metrics named requests and answers count logical detail calls and complete snapshots, excluding the city listing, low-level transport retries and local holds. They are not wire-level traffic counters.

The five-minute sibling regression detected an opening published just after a sweep at the next poll with one notification and zero duplicate alerts. The added outage test observed no false alert before the target and exactly one at minute ten after the minute-five discovery outage. It recreates the provider in-process. Full worker handovers, local locking, mail delivery uncertainty and interrupted persistence have additional independent tests. These examples cannot bound missed live alerts.

## Live request, 30 December 2026

One request was sent with the owner's approval, at 16:34:55 IST from the owner's laptop. It asked for the Hyderabad listing (`/serv/getData`, `QUICKBOOK`) through the real adapter and `curl_cffi` 0.18.0, with no browser profile and the `TicketRadar/1.0` name. Cloudflare answered HTTP 403 with its "Attention Required!" block page and no `Retry-After`. Nothing was retried and nothing else was sent. The catalogue sync and the monitors were therefore not tried live, and nothing was deployed.

The hold was lifted in that one process only. `RESUME_REFUSALS_UNTIL` is still empty, and the shared record in Firestore was neither read nor changed, so it does not show this refusal.

The same refusal has now come from a GitHub runner (28 December, `requests`) and from a home connection (`curl_cffi`). Going back to `curl_cffi` as a plain library does not restore access. The November versions sent browser TLS handshakes and changed them after a refusal; those parts are not restored.
