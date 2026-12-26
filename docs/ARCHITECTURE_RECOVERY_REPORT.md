# Restoring the simple collection method

Branch `claude/original-architecture-recovery`, from main `4edb449`. December 2026.

**State: complete for review, not in use.** The five-minute monitoring is
restored and tested offline. Whether this app may read BookMyShow automatically is not
established, so the branch ships with BookMyShow requests switched off
(`platforms/access.py`).

## What worked, and what changed it

- **Reference version:** `e0f7655` (12 December 2026). Every check read every
  event of the film, every five minutes. No per-run cap, no request plan.
- **Production logs, 27 November to 13 December:** 5,648 successful checks and
  9 failed; median gap 5.0 minutes, 95th percentile 5.1. One or two monitors
  of one film were running.
- **Requests:** 558 healthy 50-minute runs sent a median of 61 showtime
  requests and at most 79. The most in any 10 minutes was 27, in any 20
  minutes 40.
- **Refusals:** catalogue runs that sent about 20 to 30 requests at once were
  refused, those with 18 or fewer were not. On 14 December three overlapping
  monitors sent about 21 within ten minutes and were refused for a day.
- **Our own cap:** `b847100` and `01b90e3` (24 December) limited a whole
  50-minute run to 18. That is what stretched the intervals: the evidence is
  about requests close together, not requests per run.

`e0f7655` as it was cannot come back: with two or three seven-event films it
sends 28 to 42 requests in ten minutes, more than was ever seen answered, and
it was answered by posing as a browser.

## The recovered design

| Part | Now |
| --- | --- |
| `monitor/allowance.py` | One count of every request, for all workers, runners and branches: 18 in any 10 minutes, 36 in any 30. City listings, retries, dry runs and the catalogue sync are in it |
| `monitor/reads.py` | Every check reads the events that hold what is watched. The film's other events follow when there is room, longest unread first across all films |
| `monitor/discovery.py` | New events of a film are looked for at every check of any five-minute watch, not of one Dolby watch only |
| `monitor/checker.py` | Whoever has waited longest goes first. A check that lacks room stays due |
| `platforms/http.py` | An ordinary client that names itself. Browser imitation and `curl_cffi` are gone. Redirects are not followed |
| `platforms/bookmyshow.py`, `platforms/request_gate.py` | HTTP 401 or 403 stops BookMyShow until the owner allows it again. No second strategy, no automatic retry |
| `platforms/access.py` | The switch, and the owner's word after a refusal |

**The count.** Each request is entered in the worker document
`bookmyshow_requests`, in a transaction, right before it is sent. If the
document cannot be read, is damaged or cannot be written, nothing is sent. A
request that is up to a minute early waits, others are held and stay due. A
runner that is killed leaves nothing to guess, and two runs that overlap share
the count. The workflow's concurrency group still lets only one run at a time.

**Planning.** No reservation is made on a run. Each runner keeps a small local
file of when its next checks fall due, written again only when that changes,
so that extra reads and the sync do not take their room. What each film's
events held goes on to the next runner once, at the end of a segment.

**After a refusal** no clock, restart, new runner, new release or environment
variable starts requests again. The owner sets `RESUME_REFUSALS_UNTIL` in
`platforms/access.py`, in a reviewed change, to a moment at or after that
refusal. It allows one probing request first, and a new refusal stops
everything again. Other ticket sites are not affected.

**Restored from `e0f7655`:** a check at every configured interval, all events
of a film watched, no format-specific rules, no per-run budget, new events
found at every five-minute check.

**Removed:** the per-run reservation, segment planning, exclusive-format lists,
the Dolby-only aimed read, the Dolby-only fast search for new events and its
private setting, the disguise probes in `tools/bms_diagnose.py`.

**Kept:** the partial-answer and alert-state protection of PR 52, HTTP 429 and
`Retry-After` handling, the shared pause, Firestore saving and rules,
authentication, supervisor, watchdog, history.

No film, theatre, format or event code decides how or how often anything is
read. One watch (Doomsday at ALLU's Dolby Cinema) is still named, for mails
about failed checks and outages only: sending those for every watch would mean
new mails nobody asked for.

## Offline comparison

One synthetic BookMyShow, four 50-minute segments, the real worker loop. At
minute 63 the watched screen appears under an event that never held it.
Reproduce with `COMPARE=1 python -m pytest -q -s tests/test_recovery_comparison.py`.
A = `e0f7655`, B = main, C = this branch. Each cell: checks made of those
wanted, longest gap in minutes, requests a run.

| Monitors at 5 minutes | A | B | C | C: full answers |
| --- | --- | --- | --- | --- |
| One ALLU Dolby, 7 events | 40/40, 5.0, 70 | 32/40, 10.9, 17 | 40/40, 5.0, 45 | 40 |
| One AMB HDR By Barco, 7 events | 40/40, 5.0, 70 | 8/40, 31.1, 16 | 40/40, 5.0, 45 | 40 |
| One film, 1 event | 40/40, 5.0, 10 | 40/40, 5.0, 14 | 40/40, 5.0, 21 | 40 |
| Two dates, 7 events | 81/81, 5.0, 140 | 22/81, 29.0, 17 | 80/81, 5.0, 48 | 80 |
| Two films, 7 events | 81/81, 5.0, 140 | 18/81, 50.4, 16 | 80/81, 5.0, 48 | 80 |
| Three films, 7 events | 121/121, 5.0, 210 | 12/121, 50.1, 18 | 120/121, 5.0, 52 | 112 |
| Five films, 1 event | 202/202, 5.0, 50 | 72/202, 22.5, 18 | 200/202, 5.0, 55 | 200 |
| Five films, two with 7 events | 202/202, 5.0, 170 | 24/202, 50.2, 18 | 198/202, 10.0, 60 | 157 |
| Five dates, 7 events | 202/202, 5.0, 350 | 12/202, 100, 18 | 198/202, 10.0, 60 | 33 |
| Five watches of one listing | 202/202, 5.0, 70 | 160/202, 10.9, 18 | 200/202, 5.0, 45 | 200 |
| Three at 2, 5 and 10 minutes | not run | not run | 153/162, 10.0, 58 | 123 |

In C every request is counted, the sync and the city listings included. In A
and B the listings are not, which favours them. The most in C was 18 in ten
minutes and 36 in thirty. The synthetic BookMyShow never refuses, so A's
figures for more than one film are not achievable ones.

"Full" means that every event was known. The other checks say "still to be
read", report the tickets they find, and never say "not available".

The delay until the new, unexpected listing was mailed, in C: 2 minutes for a
film with one event, 7 for one with seven, 17 for two films, 22 for three, 87
for five films or dates with seven events (in A 2, in B 37 with one film,
never within the simulated time with three).

Over two simulated days (`MONITOR_SHARE=1`, `tests/test_monitor_catalogue_share.py`),
28 films in the catalogue, a sync every two hours:

| Monitors | Minutes between full answers: median, longest | Films without today's shows | Event and date reads kept fresh |
| --- | --- | --- | --- |
| None | – | 0.2 | 85 % |
| One Dolby, 1 event | 5.0, 5.0 | 0.1 | 79 % |
| One Dolby, 7 events | 5.0, 5.0 | 7.9 | 37 % |
| Three films, 5/5/10 minutes | as set | 5.0 | 46 % |
| One film, 7 events, three dates | 5.0, 15.0 | 11.8 | 30 % |
| Five films, 15 events | 5.0, 6.0 | 28 | 0 % |

So one to three independent five-minute monitors keep their interval, five
nearly always. **The price is the catalogue:** beside one large film more than
half of its showtime reads are no longer fresh, and with five films none are
while they run. The list of films is still synced, and the pages show the true
age. This is worse than an earlier version of this table, which did not count
the city listings.

**Firestore:** one more read and one more write for each request sent, so at most 1,728
of each a day at the limit, and a few per worker run. No document or field
that exists is changed or migrated.

## Access to BookMyShow

- BookMyShow publishes no API for this that we could find, and nothing free
  that covers ALLU or AMB Cinemas was found. Partner access is by agreement.
- Its terms and robots file could not be opened from here, so whether they
  allow this use is **unknown**. The one test request was allowed only if the
  terms permit it; it was not sent.
- **Expect the honest client to be refused.** In both diagnostic runs in
  September every request of a plain client from GitHub's runners got HTTP 403
  (`platforms/http.py` before this branch). So terms that allow the use are not
  enough on their own: BookMyShow must also let a client that says what it is
  through, by an API, a key or an exception. If it refuses, all requests stop,
  and that is the answer.

While `BOOKMYSHOW_APPROVED` is False the worker ends in seconds, the sync asks
nothing, the supervisor and watchdog stay quiet, the page says checks are
paused, and monitors, history and stored catalogue stay as they are. Saved
showtimes are labelled with their age, and as old after 12 hours.

### What the stop and the count do not cover

- **Code from before this branch**, main included, knows neither. Its
  workflows must stay disabled until this is merged.
- **A refusal is lost** if Firestore cannot be written from the moment of the
  refusal until the runner ends, or if the runner is killed in that instant.
  The next run would then send one request, and stop if it is refused.
- **A run on somebody's own computer** without the worker's credentials keeps
  its count and its refusals in local files, apart from the shared ones. The
  switch in the code holds it as well.
- **Requests under way.** One that another process sent just before a refusal
  arrived cannot be called back.
- **Posters** are loaded by the visitor's browser from BookMyShow's public
  image server, as on any page with pictures. The app's servers do not ask for
  them, and the switch does not touch them.
- Only HTTP 401 and 403 are refusals. A page with a bot check sent as HTTP 200,
  or a redirect, is a failed check, and the next one is made at its time.

## Pause, switch on, roll back

- **Paused today:** the owner had the four BookMyShow workflows disabled on 25
  December 2026. For a pause, disabling "BookMyShow monitor" and "Catalogue
  sync" is enough, and both are needed: the monitor's job also runs the sync that is due. What
  stops: checks, alerts, and new films, theatres and showtimes in the pickers.
  What stays: accounts, monitors, history, the stored catalogue, the pages. A
  watch started meanwhile is saved, and its card says the check could not be
  started.
- **Pause by merging:** this branch as it is.
- **Switch on:** once permission or suitable terms are confirmed, set
  `BOOKMYSHOW_APPROVED = True` in a reviewed change, and enable the workflows.
- **After a refusal:** set `RESUME_REFUSALS_UNTIL`, see above.
- **Stop after a switch-on:** set it back to False. This is the first choice.
- **Roll back:** revert the merge (rehearsed locally: the files are then those
  of main, all of them). This also brings the browser imitation back, so
  disable the two workflows first. No data is migrated. The new worker
  documents, `bookmyshow_requests` and `bookmyshow_allowance`, are ignored by
  older code.

## Fixed in review

- The limits did not hold strictly. City listings were not counted, requests
  counted as sent when their check began, and after a killed runner 26 in ten
  minutes were possible. Now there is one count, at the moment of sending.
- **Redirects.** The HTTP library follows up to 30 by itself. With retries, 93
  requests could have gone out while 3 were counted. They are not followed now.
- Five-minute discovery was tied to one Dolby watch. With it open to all and
  its requests counted, listing the city at every check starved the reads
  themselves: five films were never read whole. The more films, the less often
  a city is listed, at least hourly (`monitor.reads.list_every`).
- Beside many monitors the sync ended as an error before it had the list of
  films. That one request no longer waits for them; it is counted.
- A refusal ended by itself after seven days. A refusal met in a dry run was
  not recorded for the others.
- A refusal that could not be saved, because Firestore was down at that moment,
  waits in a file on the runner. Damaged, that file was read as a 429, or as
  nothing. It now counts as a refusal. Such a refusal was also called a 429 in
  the messages.
- A 429 followed by a refusal looked like one pause to the supervisor: no new
  mail, and a public notice titled "HTTP 429". The refusal now has its own.
- With BookMyShow off, the worker also ended when another site was enabled.
- The Explorer promised a live refresh that did not happen, and showed old
  saved showtimes without calling them old.
- With the switch off, the page said that a first check was starting.

Twenty-three safety rules were broken on purpose, one at a time, in scratch
copies: refusals, resuming, `Retry-After`, the switch, both limits, the count,
dry runs, redirects, the listings, the order of the films. The tests caught
all but one, a refusal in a dry run, and that one since its test was made
stricter.

## Test results

On the last commit of 26 December 2026 that changes code. Nothing left the machine: BookMyShow, Firestore
and mail are synthetic or local emulators.

| Suite | Passed | Failed | Skipped |
| --- | --- | --- | --- |
| Main (`python -m pytest`) | 4,195 | 0 | 164 |
| Worker candidate | 4,245 | 0 | 167 |
| Firebase emulators (`npm test`) | 97 | 0 | 0 |
| Browser (`TR_BROWSER_TESTS=1`) | 55 | 0 | 2 |

The browser row is from commit `9ada4a0`; no page has changed since.

The main suite skips what the other two rows or the Windows job run, and the
opt-in measurements. GitHub: every job of the Tests workflow and the worker's
dependency audit are green; the app's dependency audit is red for Pillow only.

## Risks

| Risk | What happens |
| --- | --- |
| BookMyShow refuses the honest client | One refusal, then no request until the owner allows it. The owner is told by mail |
| The limits are too generous | HTTP 429: everything pauses for as long as `Retry-After` says |
| A film with many events, or five films | The catalogue's showtimes age while they run |
| A show under an event that never held the screen | Found late: 7 minutes with one film, about an hour and a half with five large ones |
| BookMyShow answers with a redirect | Such a read fails and says so. Whether it ever did is unknown: until now redirects were followed silently |
| GitHub starts a run late | A gap no code here can close; supervisor and watchdog restart and report it |
| Pillow 13.0.0, CVE-2026-137940 | No fixed release. The flaw is in `ImageMath`, which neither this project nor Streamlit calls, and the app takes no image from anyone. 12.3.0 has dozens of flaws that 13.0.0 fixed, so 13.0.0 is the safest there is. The audit stays on, and red |

## Seen in production (read only)

From the logs of the monitor runs of 12 to 25 December (#1303 to #1492).

**72 monitors are stored and none is running, because each one has ended.** The
worker reads those with status ACTIVE and there are none; the watchdog also
reports none running, stale or unreadable. It is no fault of schedule, filter,
configuration or deployment: a watch started on 24 December was picked up at
once. In these runs no monitor reached its end time (`expired=0` throughout)
and the number stored never fell. The last six watches left the
running ones between two ticks, which only "Stop" in the app does:

| Watch | Stopped (UTC) | Before that |
| --- | --- | --- |
| Avengers: Doomsday, ALLU Dolby | 14 December, 09:57 | alert sent at 09:44 |
| Avengers: Doomsday, three watches | 14 December, 10:20 | failed checks (HTTP 429) |
| Avengers: Doomsday, ALLU Dolby | 15 December, 09:44 | paused after HTTP 429 |
| Miss Kaalika Missing, INOX | 24 December, 20:11 | alert sent at 20:07 |

Why each of the older ones ended (stopped or past its end time) is in the store
only, which was not read.

**Alerts.** None can be sent while nothing is watched. The path itself worked
last on 24 December: started 20:06, checked and mailed 20:07. That was before
pull requests 51 and 52 were merged; there has been no check since, so their
code, and the five-minute interval, are not proven in production.

**Catalogue.** The last sync (run #1491, 25 December) listed 28 films, sent 18
requests, had all 18 answered, and left 110 of 111 event and date reads fresh.
It is needed only to choose films, theatres and dates for a new watch; a
running watch reads its own.

**Main still imitates browsers** (`curl_cffi`), and after a 401 or 403 tries
again as another one, up to its retry limit. That breaks the owner's rules for
this project. This branch has neither.

## Apps Scripts

The repository holds none, in any commit, and calls none. `docs/audit-reports`
mentions one only as a scheduler that was considered and rejected. They are
not needed: nothing in the worker, the pages or the tests depends on them. Two
earlier scripts of the owner (Doomsday at ALLU, Dada at AMB) are known only by
name. Comparing them with this design would need copies without addresses,
keys and tokens; that is optional.

## Seats

Alerts are about a show, or about a price category where a monitor names one
(`tests/test_category_watch.py`). BookMyShow's listing gives no seat position,
so no alert says upper, middle or any row, and there is no such setting to
preserve in the code.

## Acceptance, once access is settled

Nothing here is permission to send a request. Each step needs the one before.

**Before**

- [ ] BookMyShow's written permission is on file, or its terms allowing this,
      and it says how a client that does not pose as a browser gets through.
- [ ] The owner approves the pull request, with the adapter change.
- [ ] `BOOKMYSHOW_APPROVED = True` in a reviewed change of one line.
- [ ] All jobs of the Tests workflow are green on the commit to be merged.
- [ ] The number of monitors and of history entries in the store is noted.
- [ ] One new ALLU Dolby watch, for a film and dates still to come, runs at
      five minutes. No old monitor is resumed, and no other runs.

**First film: two worker runs in a row**

- [ ] `[worker] segment start` appears twice, the second by hand-over.
- [ ] No two checks of the watch are more than 6 minutes apart, the hand-over
      included (the monitor's history and the `[checker]` lines).
- [ ] No HTTP 401, 403 or 429 in either log.
- [ ] The document `bookmyshow_requests` never holds more than 18 requests of
      ten minutes or 36 of thirty.
- [ ] A catalogue sync completes: outcome `complete`, no pause.
- [ ] No mail unless tickets were on sale, and then one.
- [ ] The noted monitors and history are all there.

**Second film: the same list again**, for both watches.

**Stop at once** on any 401, 403 or 429, a gap over 6 minutes without a late
GitHub start to explain it, a wrong or repeated mail, or missing data. Set the
switch back to False, or disable the two workflows; then read the logs.
