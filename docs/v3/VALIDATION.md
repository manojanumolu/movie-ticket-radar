# What has been shown, and what has not

State of 2 January 2027, branch `ticket-radar-v3.2`.

## Seen in production

By its owner, on 1 and 2 January 2027, with engines 3.0.0 and 3.1.0: `checkSetup`
passed; monitors made on the website for ALLU, AMB and Prasads each found tickets at
the first check, and the mails arrived with the right times and prices; a round of
the catalogue read 15 of 15 theatre-dates; the movie picker shows it.

In GitHub's own list of runs: the website started the engine watchdog in the second
the AMB and Prasads monitor began (1 January, 19:31:49 UTC). It read "checking",
looked again after 15 minutes, read "nothing to watch" and ended, as it should.
GitHub's schedule started one at 21:59 and one at 02:30 UTC, so about every four and
a half hours, not every 15 minutes.

**Not** seen yet: a mail for tickets that open *during* a watch, a day or a week of
running, a watchdog run that hands over to the next, a real outage being told, and
anything of version 3.2.

Everything below is offline: made-up answers, no request to BookMyShow.

## Shown offline

| Check | How | Result |
| --- | --- | --- |
| Engine: matching, changes, scheduling, mails, faults | `engine/run_tests.sh` | 188 of 188 |
| Engine against real Firestore behaviour | emulator, `engine/test/emulator.js` | 6 of 6 |
| Firestore rules | emulator, `tests/firestore_rules` | 34 of 34 |
| Same fixtures in Python and JavaScript | `tests/test_engine_shared.py` | passes |
| Website with the engine on, and its call given to the engine's own `doPost` | `tests/test_engine_site.py` | passes |
| Watchdog, on records the real engine wrote in 25 situations | `tests/test_engine_watch.py` | passes |
| This version pasted over 3.0.0 and over 3.1.0, and back | `engine/test/upgrade.test.js` | no mail again, no trigger or property changed |
| The engine's catalogue on the website | `tests/test_engine_catalogue_page.py` | passes |
| The pages with the engine on, at six widths, clicked through in a browser | `tests/test_engine_browser.py`, by hand | passes |
| The whole Python suite | `pytest`, four processes, on a clean clone; the workflow runs it for every commit | see the pull request: counted there for the final commit |

## Simulated days

`engine/test/longrun.js` runs the real engine against a pretend Google, a
pretend Firestore and a pretend cinema, on a clock that jumps from minute to
minute. Outages, crashes, late triggers and bad answers are thrown in. **These
are not hours that passed.** The delays of Google and BookMyShow in it are
assumptions, so its runtimes are estimates.

| Simulated | Theatre-dates | Runtime, worst 24 h | Requests, worst 24 h | Openings | Missed | False | Told twice |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 24 h | 9 | 49 min | 9,497 | 40 | 0 | 0 | 0 |
| 48 h | 5 | 40 min | 6,493 | 40 | 0 | 0 | 0 |
| 7 days | 5 | 40 min | 6,448 | 140 | 0 | 0 | 0 |
| 7 days, other seed | 5 | 40 min | 6,630 | 138 | 0 | 0 | 0 |

`engine/test/workloads.js` gives the same simulated day to 3.1.0 and to this version:
one person's monitors begun at 1:02 AM, shows from 9:30 AM to 11:05 PM, answers of
varying speed, outages. "Usual" assumes 0.5 seconds for Firestore and 0.9 for a
cinema, "slow" 0.8 and 1.4, each with a long tail. Two or three seeds each. The delay is from
an opening to its detection; 95 of 100 were faster than the last column.

| Theatre-dates, chosen | Speed | Engine | Time spent at each pace | Pace changes a day | Runtime | Missed | Delay, 95 % |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1, 2 min | usual | 3.1.0 | 1 or 2 min 89 %, 10 or 12 min 10 % | 47 | 66 min | 0 of 36 | 5.4 min |
| | | now | 1 or 2 min 100 % | 0 | 65 min | 0 | 1.1 min |
| 2, 2 min | usual | 3.1.0 | 1 or 2 min 79 %, 12 or 15 min 20 % | 45 | 67 min | 0 of 74 | 7.9 min |
| | | now | 1 or 2 min 100 % | 2 | 66 min | 0 | 1.8 min |
| 3, 2 min | usual | 3.1.0 | 1 or 2 min 76 %, 12 to 20 min 19 % | 62 | 69 min | 0 of 110 | 9.4 min |
| | | now | 1 or 2 min 100 % | 2 | 68 min | 0 | 1.8 min |
| 2, 2 min | slow | 3.1.0 | 1 to 3 min 12 %, 5 to 30 min 88 % | 67 | 72 min | 0 of 74 | 14.0 min |
| | | now | 2 min 40 %, 3 min 60 % | 8 | 71 min | 0 | 2.7 min |
| 3, 2 min | slow | 3.1.0 | 1 to 4 min 10 %, 5 to 60 min 90 % | 109 | 72 min | 1 of 110 | 20.2 min |
| | | now | 2 min 19 %, 3 min 81 % | 5 | 71 min | 0 | 2.7 min |
| 5, 2 min | usual | 3.1.0 | 1 to 3 min 40 %, 5 to 30 min 60 % | 58 | 62 min | 0 of 140 | 12.9 min |
| | | now | 2 min 75 %, 3 min 25 % | 7 | 72 min | 0 | 2.3 min |
| 10, 5 min | usual | 3.1.0 | up to 5 min 22 %, 10 to 60 min 78 % | 73 | 67 min | 1 of 308 | 23.3 min |
| | | now | up to 5 min 98 %, 6 min 2 % | 4 | 70 min | 0 | 5.3 min |
| 20, 5 min | usual | 3.1.0 | 10 to 30 min 23 %, 60 min 76 % | 14 | 91 min | 123 of 642 | 97.6 min |
| | | now | 5 to 8 min 38 %, 10 min 63 % | 8 | 76 min | 0 | 9.2 min |
| 40, 5 min | usual | 3.1.0 | 60 min 96 % | 3 | 94 min | 629 of 1,336 | 61.4 min |
| | | now | 5 to 30 min 47 %, 60 min 53 % | 18 | 79 min | 52 | 53.2 min |

No false alert and none told twice in any of them. Above about ten theatre-dates this
made-up day has more openings than the 100 mails a personal account may send: at 10, 20
and 40 theatre-dates 41, 288 and 616 mails waited or failed (3.1.0, which noticed
less: 22, 103 and 126). The website shows those alerts; the mail does not come.
With slow answers two minutes do not fit: 720 checks of about 4.7 seconds, the quiet
minutes between them and the records come to more than 72 minutes, so it runs at
two to three.

## The watchdog

Its judgement is tested on what `engine/deploy/Code.js` itself writes when it is
stopped, paused, refused, killed, out of quota or failing. Outages of two days
give one warning and one recovery. A whole run with the network cut off looks up
four hosts: Firestore, Google's sign-in, GitHub and Gmail. What GitHub's list of runs shows is under "Seen in
production".

## The set-up check

`checkSetup` reads Firestore and nothing else. Its store refuses any call but a
plain read before it is sent. Tests compare every document before and after, in
seven states of the engine and on the emulator down to each document's last
change, and look at every call it makes. An earlier version removed a document
named `engine_runtime/setup-check` to try the right to write; the same tests
fail on that version. The right to write is now tried by `verifyOneTheatre`,
with the engine's own `engine_runtime/lease`, before it asks anything.

## Not shown

- How long `cinemas.bookmyshow.com` goes on answering, and its answers' layout.
- How long Google counts for a run, how late its triggers are, and whether the
  direct call after "Start" is quick enough for the 30 seconds aimed at.
- How mail from this account is treated by the inbox.
- Any real 24 hours, 48 hours or seven days. CUTOVER.md, stages 4 and 5.
