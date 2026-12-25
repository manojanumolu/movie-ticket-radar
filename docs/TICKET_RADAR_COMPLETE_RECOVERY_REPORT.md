# TicketRadar recovery report, 24 December 2026

Base revision `d93c6c88`. Branch `claude/ticketradar-complete-reliability-recovery`.

Every number below carries one of these labels:

- **[LOCAL]** measured locally, with synthetic data
- **[EMULATOR]** measured with the Firebase emulators
- **[HISTORY]** read from this repository's Actions logs and git history
- **[PROJECTED]** calculated from the numbers above
- **[POST-MERGE]** can only be verified in production

## 1. Executive summary

The catalogue went stale for three reasons at once: BookMyShow refused the
runner for 24 hours after its 21st request in one run, a refresh could store
nothing smaller than a whole film, and GitHub started only about 7 of the 12
planned runs a day. The website then described old or missing data as if it
were known.

The catalogue is now read, stored and aged one event and one date at a time.
Monitors reserve only the requests they send. The Showtime Explorer says what
was read and when, and never shows a 0 for something nobody read. A sign-in
cookie that could be lost in a quick second page run is now confirmed by the
browser. Nothing here raises the 18-request ceiling, changes the BookMyShow
adapter, or costs money.

## 2. Original symptoms

- Most films' theatres and times were missing or old; the page said 16 films
  were overdue when 23 were.
- The Explorer showed "0 shows" beside a read error, and its live reads always
  failed.
- A one-theatre monitor said "Still watching your other theatres". A monitor
  counted down to a check after its own end.
- Known theatres with unread formats were labelled "Coming soon".
- A return to the login page after closing the details dialog.
- "Try again" browser tests that failed now and then; a red dependency audit.

## 3. Timeline [HISTORY]

| When (UTC) | What |
|---|---|
| 27 Nov | BookMyShow starts refusing the runner after 20 to 30 requests |
| 14 to 23 Dec | The refusal comes with `Retry-After: 86400` |
| 23 Dec 11:31 | Sync sends 19 requests, 19 answered, 9 of 15 films finished |
| 23 Dec 14:17 | Sync sends 21: 20 answered, the 21st refused for 24 hours |
| 23 Dec 14:17 to 24 Dec 14:17 | Every run obeys the pause and requests nothing |
| 24 Dec 17:19 | First sync after it: 16 requests, 4 of 28 films finished, 16 overdue |
| 24 Dec 20:12 | Beside a running monitor: 13 requests, 2 of 24 films finished, 21 overdue |
| 24 Dec 22:11 | 18 requests, all answered; 15 of 28 films overdue. `main`'s catalogue at that moment was read by the new code with no show lost |
| 25 Dec 02:30 | Newest catalogue on `main` (`f07f11f`, 28 films). The new code adopts it with no show lost and offers the same 1,770 shows; merging `main` into the branch is clean and leaves its data files as they are [LOCAL] |

## 4. Confirmed root causes

| # | Cause | Evidence |
|---|---|---|
| 1 | One refusal pauses everything for a day | Run 51353658944 and the five runs after it [HISTORY] |
| 2 | The unit was a whole film: Dune: Part Three took most of a run of 13 | Run 51658525675 [HISTORY] |
| 3 | A film was marked fresh when only some of its dates were | Up to 5.6 films wrongly fresh on average on the old code [LOCAL] |
| 4 | Monitors' requests were reserved per monitor from the start of the segment, not from what they would send | `monitor/allowance.py` at the base revision |
| 5 | GitHub delivers a fraction of scheduled events | 5 to 10 worker runs a day, 21 to 24 Dec [HISTORY] |
| 6 | The website may not call BookMyShow, but its Explorer tried and reported errors | `DeniedGate`, `explorer/source.py` |
| 7 | The overdue count was a sentence stored by the last sync | `data/catalogue.json` `sync.message` |
| 8 | Any earlier answer from the browser counted as confirmation of a new cookie write | Reproduced 1 time in 57 under load, and every time in a unit test [LOCAL] |
| 9 | A monitor whose one check needs more than 18 requests never finished a check, and used up the whole run each time | 5 events on 4 dates at the base revision: 18 requests sent, no check recorded, no message [LOCAL] |
| 10 | When not every due read fitted on a runner, monitors were served in stored order, so the same one could be left out every time | Found in review: 8 simulated runners, one monitor read 32 times and the other never [LOCAL] |

## 5. Unconfirmed contributing factors

- **Return to login after closing the details.** Closing the dialog 12 times
  in three ways at two widths never left the app [LOCAL]. Cause 8 can lose the
  session cookie and would show the login page at the next reload, which fits,
  but nothing ties it to the reported case.
- **Redeploys.** Catalogue commits (2 to 6 a day) reach Streamlit Cloud as
  pushes. Whether a push ends open sessions cannot be seen from here, and no
  log shows it [POST-MERGE]. The data was not moved out of the repository for
  an unproven cause.
- BookMyShow's limit is not published. 20 answered requests is an observation.

## 6 and 7. Architecture, before and after

The parts and their owners are the same: a GitHub worker reads BookMyShow
through one shared gate, commits public data to the repository, and keeps
accounts and monitors in Firestore; the Streamlit app reads both.

| | Before | After |
|---|---|---|
| Catalogue unit | film | event and date (`monitor/refresh.py`) |
| Monitor reservation | each monitor on its own | shared reads, real due times, end times, recomputed each tick (`monitor/reads.py`) |
| Explorer without permission | tries, fails, falls back | reads saved data only |
| Catalogue status | stored sentence | counted when the page is drawn (`ui/catalogue_health.py`) |
| Worker packages | the app's, with Streamlit and Pillow | only what it imports |

## 8 and 9. Catalogue scheduling, incremental data and retention

See [catalogue-sync.md](catalogue-sync.md): the five tiers, the fifth-request
rule that prevents starvation, the removal rules, and the file format both
releases can read and write.

First date of many films against three dates of few: the first was chosen.
Every film has something useful before any film has everything.

## 10. Rate limits

Unchanged and still in force: the shared pause, `Retry-After`, one probe after
it, paced recovery, and 18 requests per runner in 50 minutes. Added: the sync
subtracts requests other tools sent on the runner, stops after three failures
in a row, and backs off a failing part from 2 to 24 hours. A monitor's read
that needs more requests than the runner has left is not begun, so no answer
is thrown away half-way.

## 11. Monitoring requests

**Changed since: an exact Dolby Cinema watch now reads the film's Dolby event
at every check and the other events once per run**, so a single Avengers:
Doomsday or Dune: Part Three watch fits at 5 minutes. The figures, the limits
and the new risk are in `DOLBY_FIVE_MINUTE_REPORT.md`; the numbers for those
films in this section are from before that change.

| Watch | Requests per check | Per 50-minute segment | Real pace |
|---|---|---|---|
| One event, every 5 minutes | 1 | 10 | exactly 5 minutes |
| One event, every 2 minutes | 1 | 25 | about 3 minutes |
| Dune: Part Three, Dolby, every 5 | 4 before, 2 after | 40 before, about 22 after | about 11 before, 6 after |
| Avengers: Doomsday, Dolby, every 5 | 7 before, 5 after | 70 before, about 52 after | about 19 before, 14 after |

[PROJECTED] from the measured request counts per check and the cap of 18.
**The exact 5-minute interval cannot be met for a film with that many events.**
The shortfall for Avengers: Doomsday is about 34 requests per segment. The
monitor is still due every 5 minutes, and the details dialog shows the
expected pace. The interval is never changed silently.

**Some monitors cannot be checked at all.** A check reads every version of the
film on every chosen date. The wizard's default is four days, so a film sold
in five versions needs 20 requests and no run may send more than 18. Such a
monitor is no longer started (before, it used up everyone's requests and never
finished). The wizard now warns before it is saved, and the details dialog
says "Cannot be checked". Choosing fewer dates, or one monitor for each date,
solves it. An exact Dolby Cinema watch reads only the versions that can carry
it when that fits, in scheduled, forced and targeted checks alike, and a watch
that cannot be read no longer holds back a Dolby watch due with it.

When the monitors due do not all fit, the one that has waited longest goes
first.

### Monitors and the catalogue on one runner [LOCAL]

Four virtual days, 28 films, the real worker tick and sync, 12 runs a day
unless noted, every watch at 5 minutes (the third mixed one at 10). The
seven-event film has three events of other screens only: 7 requests whole, 4
narrowed. Commit `2225288` against this one, where they differ. Reproduce with
`MONITOR_SHARE=1 PYTHONHASHSEED=1 python -m pytest -q -s tests/test_monitor_catalogue_share.py`

| Monitors | Minutes between checks | Requests a run for the catalogue | Films lacking their nearest date, average | Event dates fresh |
|---|---|---|---|---|
| None | | 15.3 | 0 | 87% |
| Dolby, one event | 5.0 | 8.0 | 1.1 | 68% |
| the same, observed GitHub runs | 5.0 | 8.0 | 2.9 | 58% |
| the same, one 24-hour refusal | 5.0 outside the pause | 7.8 | 4.5 | 55% |
| Dolby, seven events | 16.7 | 0 | 28 (all) | 0% |
| the same, observed GitHub runs | 16.7 → 16.5 | 0 | 28 (all) | 0% |
| the same, one 24-hour refusal | 16.8 outside the pause | 0 | 28 (all) | 0% |
| Mixed: that one, one event, two events | 50, 12.5, 16.7 → 25, 16.7, 25 | 0 | 28 (all) | 0% |
| A watch that can never be read (21 requests) | never | 15.3 | 0 | 87% |
| That one beside a Dolby watch it blocked | never, never → never, 50 | 15.3 → 6.0 | 0 → 3.6 | 87% → 55% |

"Minutes between checks" is inside a 50-minute run; between runs nothing is
checked. After the 24-hour pause, all but three films had their nearest date
again 15.5 hours later with the one-event watch. The mixed row is a trade: the
expensive watch is now checked twice a run instead of once, and the two cheap
ones less often.

**The starvation cannot be scheduled away.** A seven-event watch can use all
18 requests, so anything the catalogue gets, that watch loses. What was
wasted is now used: when no combination of the monitors' reads can use the
rest of the allowance, the sync gets it. The alternative
that was measured, setting requests aside on every run, with the seven-event
watch:

| Set aside | Minutes between checks | Films lacking their nearest date | Event dates fresh |
|---|---|---|---|
| 0 (as delivered) | 16.7 | 28 of 28 | 0% |
| 2 | 25 | 22.2 | 13% |
| 4 | 25 | 14.0 | 26% |
| 6 | 25 | 3.6 | 53% |
| 8 | 50 | 1.9 | 62% |

**Owner's decision, 25 December 2026: monitors first.** Nothing is set aside.

Not done: letting the catalogue reuse the monitors' reads. The adapter returns
one merged answer for a film's events, so the parts cannot be told apart
without changing it, which needs your approval. It would save about one
request per slot.

## 12. Exact theatre and format

An exact Dolby Cinema watch alerts only on Dolby Cinema at that theatre; Atmos
or another screen at ALLU does not count. Skipping events that sell only other
screens was checked against all 136 committed revisions of
`data/showtimes.json`: no 4DX, EPIQ or HDR By Barco event ever carried another
screen's show [HISTORY]. As protection against an exception, the whole family
is still read at least once an hour, so a mislabelled show would be found
within the hour instead of within minutes.

Seat categories: the wording was audited and makes no claim about rows or
adjacent seats. No change.

## 13. Showtime Explorer

See [showtime-explorer.md](showtime-explorer.md), "Saved-only mode".

## 14. Interface and performance

Each defect from section 2 is fixed and has a regression test in
`tests/test_honest_status.py` or `tests/test_explorer_saved_only.py`. Finished
monitors are drawn ten at a time.

## 15. Sign-in and session

A cookie write or removal is now sent again until the browser's answer names
that batch or a later one, and an unconfirmed removal survives a sign-out. The browser half already named it; only the Python side changed.

## 16. Firestore

No Firestore operation was added or changed: `config/firestore.py`,
`monitor/state.py` and `firestore.rules` are identical to the base revision.

Counted on the repository's fake Firestore [LOCAL]:

| Operation | Reads | Writes |
|---|---|---|
| Home or History, 5 monitors | 61 | 0 |
| The same page again within 5 seconds | 0 | 0 |
| Create a monitor (5 owned) | 5 | 1 |
| Stop, with its history line | 10 | 2 |
| Extend | 1 | 1 |
| Worker run, nothing running | 3 (106 with 35 finished monitors) | 0 |
| 50-minute segment, one 5-minute monitor | 141 (245 with 35 finished) | 20 |
| Segment, five monitors (2, 5, 5, 10, 10) | 531 | 85 |
| Cooldown check, per BookMyShow request | 1 | 0 |

| A day | Reads (free: 50,000) | Writes (free: 20,000) |
|---|---|---|
| No monitor running, 35 finished | about 1,000 | about 7 |
| One 5-minute monitor all day, one hour of dashboard | about 17,000 | about 650 |

[PROJECTED] The catalogue's changes add at most about 12 reads per sync.
Finished monitors are the largest multiplier: about 3 reads each per worker
run. Deleting old ones lowers it.

### Reads removed on 25 December 2026

The figures above are from before this change. The worker no longer reads
finished monitors: its start-up report counts them (one read), a check reads
the state of the monitors it can check, and the search for state left behind
by deleted monitors runs once a day instead of twice a segment. A look that
has nothing to check asks Firestore whether the ACTIVE monitors are still the
same ones, with the same end time, interval and check request (two counts, two
reads), instead of reading each. Nothing stored was deleted or moved.

Counted on the fake Firestore, 72 finished monitors, 5-minute monitors on one
listing, a 50-minute segment that is not the day's first [LOCAL]. Checks and
BookMyShow requests are the same before and after.

| Running monitors | Reads before | Reads after | Writes |
|---|---|---|---|
| 0 (one short run) | 217 | 4 | 0 |
| 1 | 491 | 134 | 20 |
| 5 | 935 | 341 | 60 |
| 10 | 1,490 | 501 | 110 |
| 20 | 2,600 | 821 | 210 |

The day's first segment adds two reads per finished monitor and one write.
A monitor started in the app is still checked at the next 30-second look, also
when another was stopped at the same moment and the total did not change.

## 17. Workflows

- `tests.yml`: the functional jobs only. `dependency-audit.yml` (since the
  merge of PR 49): known vulnerabilities in both locks, on every change and
  daily. No production workflow, schedule or permission changed.
- The Node 20 deprecation notices are warnings; GitHub already runs those
  actions on Node 24. The pinned revisions were left alone because the
  production workflows cannot be exercised before a merge.
- A catch-up rule for missed slots was measured on the delivery times of 11
  to 24 Dec: 0 to 2 more syncs a day. Not added.

## 18. Dependencies

Pillow 13.0.0 is affected by CVE-2026-137940 (a crash in `ImageMath` division).
Checked again on 25 December 2026: 13.0.0 is the newest release on PyPI, the
advisory names no fixed version there, and it covers the older releases too,
which have dozens of further advisories. Streamlit's newest release (1.69.0)
still requires Pillow. So no supported version solves it today. Public sources
disagree on whether 13.1.0 will be the fixed one. Neither TicketRadar nor any other installed package uses
`ImageMath`.

- **Worker:** Streamlit and everything it brought are gone from its lock (26
  packages). No remaining version changed. `pip-audit`: no known
  vulnerabilities.
- **App:** Streamlit needs Pillow, so the advisory stays open there. The job
  `app-dependency-audit` **fails until a fixed release is out and taken**.
  Nothing is ignored. Its last step says when one is out
  (`tools/dependency_fixes.py`). Then run:
  `uv pip compile ci/requirements-dev.in --python-version 3.12 --generate-hashes --no-header --upgrade-package pillow -o ci/requirements-dev.lock`
- filelock (test tools only) 4.2.10 to 4.3.0.

## 19. Test results [LOCAL]

Python 3.12, code of commit `63e7396`. Suites were split into four processes.

| Suite | Command | Passed | Failed | Skipped |
|---|---|---|---|---|
| Main, base revision | `python -m pytest -q --timeout=300` | 3,674 | 0 | 120 |
| Main, this branch | the same | 4,023 | 0 | 150 |
| Worker candidate | materialize, then the same | 4,073 | 0 | 153 |
| Capacity table | section 22 | 12 | 0 | 0 |
| Monitors and catalogue on one runner | section 11 | 14 | 0 | 0 |

The skipped ones are the browser, emulator, Windows and full capacity tests,
which need their own switch. `worker-image` (Docker) runs only in CI,
where it passed on `63e7396` with every other job but `app-dependency-audit`.

Four independent reviews reported nine major findings in the program code; a
fifth review, of the fixes, reported two more. All eleven were reproduced and
fixed, each with a regression test.

A sixth, independent review of commit `2225288` found five more, all confirmed
and fixed in `tests/test_independent_review.py`:

| Defect | At `2225288` | Now |
|---|---|---|
| Two watches, 21 requests together, one of them feasible | neither checked | the Dolby watch is checked with 12 requests |
| Forced or targeted check of such a Dolby watch | rejected | made with 12 requests |
| A late show of another date | renewed by any answer of its event | expires 30 hours after it was seen |
| A date answered with another day's shows | marked read and empty | stays unread or as old as it was, asked again |
| 404 for two dates of an event | every date erased | nothing erased; the event's own page decides |

Run against `2225288`, 34 of the 36 tests written for them fail (some only because the function
they call is new) and 2 pass, which check behaviour that had to stay.

The same reviewer then found one more on commit `a02bf99`: an answer without
a list of dates replaced and renewed the event's list (another date became
"not on sale"), and two blank answers emptied a date and marked it read. Now
the last list stands with its own age, and a blank answer is never believed,
however often it comes. The new
tests cover six cases; five fail on `a02bf99`, all pass now.

Accepted as they are: a dated ticket email after an
earlier delivery failure (it says when the tickets were seen), and tickets
seen by a read that the limit then cut short (needs the adapter).

An existing test that passed or failed by order was fixed: tests no longer
start signed in as an earlier test's person.

## 20. Browser verification [LOCAL]

Run on `06df593`; only the catalogue's merge rules and documents changed since.

`TR_BROWSER_TESTS=1 python -m pytest tests/test_auth_bridge_browser.py tests/test_bridge_origin_browser.py tests/test_transition_browser.py tests/test_layout_browser.py`:
55 passed, 0 failed, 2 skipped (checks that apply to wide windows only).

Chromium with a synthetic Firebase: sign-in, wrong password, expired and
invalid cookies, reload, sign-out, the recovery page, and five pages at nine
widths (320 to 1920 px) without sideways scrolling.

## 21. Emulator verification [EMULATOR]

Run locally on `06df593`, and by CI on `63e7396`.

`npm test` in the materialized candidate's `tests/firestore_rules`: 27 rules,
3 recovery, 52 discovery, 7 rate limit and 3 monitor-save tests passed, 0
failed.

## 22. Before and after

### Catalogue, seven virtual days [LOCAL]

The same synthetic BookMyShow, run times, random seed and 18-request ledger
for both revisions. "Observed" uses the 49 usable worker starts GitHub
delivered from 17 to 24 Dec. Averages are over days 3 to 7. A film "lacks its
nearest date" when that date was never read or was read over 30 hours ago.
Reproduce with:

`CATALOGUE_CAPACITY=1 PYTHONHASHSEED=1 python -m pytest -q -s tests/test_catalogue_capacity_table.py`

| Scenario | Every film has theatres after | Films lacking their nearest date, average | At the worst moment | Films wrongly shown as fresh, average | Event dates fresh | Requests |
|---|---|---|---|---|---|---|
| 28 films, observed runs | 29.5 h → 5.6 h | 1.5 → 0.1 | 7 → 1 | 1.1 → 0 | 75% → 79% | 824 → 845 |
| 28 films, all 12 slots | 14.3 h → 2.3 h | 0.7 → 0 | 5 → 0 | 0.7 → 0 | 82% → 87% | 1399 → 1299 |
| 12 slots, one 5-minute monitor | 36.3 h → 6.3 h | 2 → 0.7 | 9 → 5 | 1.8 → 0 | 60% → 68% | 613 → 672 |
| 12 slots, monitors use everything | never → never | 28 → 28 | 28 → 28 | 0 → 0 | 0% → 0% | 0 → 0 |
| 12 films with 6 events each | 40.8 h → 3.0 h | 1.8 → 0.7 | 4 → 7 | 0.8 → 0 | 63% → 64% | 792 → 882 |
| 28 single-event films | 18.8 h → 5.6 h | 0.3 → 0 | 4 → 0 | 0.3 → 0 | 83% → 86% | 665 → 649 |
| one request in ten fails | 34.1 h → 5.6 h | 2.9 → 0.2 | 12 → 3 | 1.6 → 0 | 70% → 76% | 859 → 872 |
| BookMyShow refuses after 12 | 50.9 h → 34.1 h | 13.7 → 8.5 | 23 → 19 | 1.1 → 0 | 35% → 39% | 261 → 316 |
| 60 films, 12 slots | 36.3 h → 6.3 h | 16.4 → 2.1 | 34 → 15 | 4.0 → 0 | 51% → 64% | 1420 → 1512 |
| 100 films, 12 slots | 60.3 h → 10.3 h | 48.1 → 40.2 | 71 → 82 | 5.6 → 0 | 35% → 29% | 1382 → 1512 |
| 12 slots, every date opens at midnight | 14.3 h → 2.3 h | 0 → 0 | 0 → 0 | 0 → 0 | 77% → 80% | 1443 → 1372 |
| 60 films, every date opens at midnight | 36.3 h → 6.3 h | 2.7 → 0.3 | 7 → 8 | 0.6 → 0 | 58% → 56% | 1450 → 1512 |

What it does not improve:

- The capacity itself. At 100 films a full pass is about 560 requests and 12
  slots can send 216 a day. 30-hour coverage would need about 450 a day; the
  shortfall is about 235. There the new release covers fewer event dates than
  the old one (29% against 35%), because it spends its requests on nearest
  dates and on knowing every film.
- Even at today's size, about one event date in five is older than 30 hours at
  any moment with the runs GitHub really delivers. Those are further dates,
  and the pages say so.
- With every date opening at midnight, the average is better but the worst
  moment is about the same (8 films of 60 against 7).
- When monitors use the whole allowance, neither release reads any detail.
- The result depends on when dates open, which BookMyShow does not publish.
  An earlier measurement with one fixed opening hour overstated the old
  release's errors and hid a weakness of the new one at midnight; both were
  corrected before this table.

### Requests [HISTORY] and [PROJECTED]

| | Requests a day |
|---|---|
| Ceiling: 12 slots of 18 | 216 |
| About 7 delivered runs of 18 | about 126 |
| 12 slots beside one 5-minute, one-event monitor | 96 |
| One full pass of today's committed catalogue | 92 |

### Browser [LOCAL]

1280 px, 4 repetitions, median, both revisions at the same time on one
machine. Not production latency.

| Action | Before | After | Page elements |
|---|---|---|---|
| My Monitors, 35 finished | 830 ms | 649 ms | 4,321 → 1,606 |
| My Monitors, 100 finished | 1,834 ms | 769 ms | 11,406 → 1,606 |
| My Monitors, 35 finished, 224 films | 1,016 ms | 715 ms | 4,321 → 1,606 |
| History, 500 entries, 100 finished | 1,147 ms | 570 ms | 1,078 (same) |
| Home, sign-in, Settings, Explorer | | no difference beyond noise | same |

History itself was not changed: it follows My Monitors in the measured walk,
so its time includes clearing the longer page.

### Failure and recovery [LOCAL]

| Event | Before | After |
|---|---|---|
| Refusal in the middle of a film | the film's earlier answers could be discarded | each answer is kept |
| 24-hour pause | nothing requested | nothing requested; ages shown truthfully |
| First run after it | whole films, 4 finished | one nearest date for each of up to 18 films |
| Damaged record | | that film is read again, the others are untouched |

## 23. Remaining limitations

1. If the running monitors can use the whole allowance, the catalogue details
   stop refreshing for as long as they run. One 5-minute Avengers: Doomsday
   watch leaves 2 requests a run. The alternatives and their numbers are in section 11; the
   owner chose to keep monitors first.
2. The 5-minute interval is not reachable for films with many events, except
   for exact Dolby Cinema watches of one listing on one date
   (`DOLBY_FIVE_MINUTE_REPORT.md`).
3. A monitor may need more requests for one check than a run may send
   (section 11). It is named as such; splitting one check over several runs
   would need a larger change.
4. GitHub's delivery of scheduled runs is outside this project's control.
5. The website cannot see why a check is held, because the cooldown record is
   private to the worker.
6. Email: a message Gmail accepted while the confirmation was lost may be
   repeated or reported as uncertain. Exactly-once is not promised.
7. Pillow in the app (section 18).
8. A monitor's own check still takes a 404 for one date of a premium event as
   "no shows" there. **Left for a separate, evidence-based review of the
   adapter:**
   - Where: `platforms/bookmyshow.py`, `BookMyShowProvider.fetch`, the
     `except PlatformNotFound` branch of the sibling loop. It logs "no longer
     exists (HTTP 404)" and adds no `ReadFailure`, so the read counts as
     complete.
   - Effect: if such a 404 is only about that date, a theatre can be recorded
     as "not listed" or "not in this format" although nothing was learned. A
     later good read corrects it, but tickets sold only in between are missed.
     A 404 of the film's own event is already an error, not an answer.
   - Evidence to collect first, from existing worker logs only: how often that
     line appears, whether the same event answers on another date in the same
     read, and whether it answers again later.
   - Smallest change to consider: record a `ReadFailure` for the date unless
     the event's own page also answers 404. That costs one more request per
     404 inside the 18, and an event that is really gone would make checks
     partial until the listing drops it. Both need weighing against the
     evidence.
9. If BookMyShow often answered a date still on sale with another day's
   shows, that date would stay "not read". Whether it does is not known
   [POST-MERGE]: look for "does not cover this date" in the sync's log.

## 24. Production verification after the merge

1. Actions: Tests is green. In Dependency audit only `app-dependency-audit`
   may be red, and only for Pillow.
2. Open the app: it starts, and the foot of the page shows the version.
3. Sign in, reload twice: still signed in. Sign out, reload: signed out.
4. My Monitors and History: everything from before is there.
5. The next catalogue run's log, line "outcome": sent is at most 18 and equals
   answered. No HTTP 429.
6. Settings as administrator, "Catalogue diagnostics": age, never-read and
   expired counts fall from run to run. After two or three runs no film is
   never-read.
7. Search a film; find ALLU Cinemas, Kokapet; open the Explorer with only
   Dolby Cinema ticked. A day not read says so; it does not say 0.
8. My Monitors, details of each running monitor: none says "Cannot be
   checked". Then create one short monitor. Its first check appears, one email arrives when
   it matches, no second one for the same showtimes. Stop it; History shows it.
9. Firebase console, Usage: under 50,000 reads and 20,000 writes a day.
10. Supervisor and watchdog runs are green the next day, and the catalogue has
    gone round once.
11. After any future refusal: no requests until the pause ends, then the
    never-read and expired films come first.

## 25. Rollback

Revert the merge commit on `main` with a pull request. No data needs
restoring: the previous release reads and writes the new files, ignoring what
it does not know (`test_the_previous_release_can_still_read_and_write_the_file`).
Firestore documents, rules, monitors and history are not changed by this work.
Do not revert the `data/` commits made since. The worker picks the reverted
code up with its next run.
