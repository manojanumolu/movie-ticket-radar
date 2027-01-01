# What has been shown, and what has not

State of 1 January 2027, branch `ticket-radar-v3.1`.

## Seen in production, by its owner

On 1 January 2027, with engine 3.0.0: `checkSetup` passed; ALLU answered with 20
shows of 9 films on screens 1 to 4, with the codes 0, 1, 2 and 3; a monitor made on
the website (ALLU, Dolby Cinema 3D, 2 January, 2 minutes) found tickets at its
first check and its mail arrived in the inbox; a round of the catalogue read 15 of
15 theatre-dates. **Not** seen yet: an alert for AMB or Prasads, one for tickets
that open during a watch, a day or a week of running, a scheduled run of the
engine watchdog, and anything of version 3.1.

Everything below is offline: made-up answers, no request to BookMyShow.

## Shown offline

| Check | How | Result |
| --- | --- | --- |
| Engine: matching, changes, scheduling, faults | `engine/run_tests.sh` | 125 of 125 |
| Engine against real Firestore behaviour | emulator, `engine/test/emulator.js` | 6 of 6 |
| Firestore rules | emulator, `tests/firestore_rules` | 34 of 34 |
| Same fixtures in Python and JavaScript | `tests/test_engine_shared.py` | passes |
| Website with the engine on, and its call given to the engine's own `doPost` | `tests/test_engine_site.py` | passes |
| Watchdog, on records the real engine wrote in 25 situations | `tests/test_engine_watch.py` | passes |
| This version pasted over the installed 3.0.0, and back | `engine/test/upgrade.test.js` | no mail again, no trigger or property changed |
| The engine's catalogue on the website | `tests/test_engine_catalogue_page.py` | passes |
| The pages with the engine on, at five widths, clicked through in a browser | `tests/test_engine_browser.py`, by hand | passes |
| The whole Python suite | `pytest`, in one process, at `fd4c16d`; the workflow runs it for every later commit | 4,371 passed, 129 skipped: they need the Firestore emulator or Windows (the workflow has a job for each) or a browser (run by hand) |

## Simulated days

`engine/test/longrun.js` runs the real engine against a pretend Google, a
pretend Firestore and a pretend cinema, on a clock that jumps from minute to
minute. Outages, crashes, late triggers and bad answers are thrown in. **These
are not hours that passed.** The delays of Google and BookMyShow in it are
assumptions, so its runtimes are estimates.

| Simulated | Theatre-dates | Runtime, worst 24 h | Requests, worst 24 h | Openings | Missed | False | Told twice |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 24 h | 5 | 39 min | 6,441 | 24 | 0 | 0 | 0 |
| 48 h | 5 | 40 min | 6,513 | 40 | 0 | 0 | 0 |
| 7 days | 5 | 40 min | 6,548 | 140 | 0 | 0 | 0 |
| 24 h | 9 | 50 min | 9,581 | 40 | 0 | 0 | 0 |
| 24 h | 20, slowed down | 50 min | 10,691 | 84 | 0 | 0 | 0 |
| 24 h | 40, slowed down a lot | 61 to 76 min | 13,805 to 17,441 | 170 | 2 | 0 | 0 |

The last line is past what a personal account can carry: over several runs of it
the target of 72 minutes was missed by some, Google's 90 by none. Checks were up to an
hour apart, two openings of under an hour fell between them, and 62 mails were
not sent because the day's 100 were used. The website shows such a slowdown.
With a five-minute interval an opening shorter than five minutes can always be
missed.

## The watchdog

Its judgement is tested on what `engine/deploy/Code.js` itself writes when it is
stopped, paused, refused, killed, out of quota or failing. Outages of two days
give one warning and one recovery. A whole run with the network cut off looks up
four hosts: Firestore, Google's sign-in, GitHub and Gmail. A run by hand passed on
GitHub; one that GitHub's schedule started has not been seen yet.

## The set-up check

`checkSetup` reads Firestore and nothing else. Its store refuses any call but a
plain read before it is sent. Tests compare every document before and after, in
seven states of the engine and on the emulator down to each document's last
change, and look at every call it makes. An earlier version removed a document
named `engine_runtime/setup-check` to try the right to write; the same tests
fail on that version. The right to write is now tried by `verifyOneTheatre`,
with the engine's own `engine_runtime/lease`, before it asks anything.

## Not shown

- Whether `cinemas.bookmyshow.com` answers this engine, or may be asked at all.
- Whether its answers still look like those the older scripts read, and what
  each status number means today.
- How long Google counts for a run, how late its triggers are, and whether the
  direct call after "Start" is quick enough for the 30 seconds aimed at.
- How mail from this account is treated by the inbox.
- Any real 24 hours, 48 hours or seven days. CUTOVER.md, stages 4 and 5.
