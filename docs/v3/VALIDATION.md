# What has been shown, and what has not

State of 31 December 2026, branch `ticket-radar-v3`. No request was sent to
BookMyShow, no mail was sent, nothing was deployed.

## Shown offline

| Check | How | Result |
| --- | --- | --- |
| Engine: matching, changes, scheduling, faults | `engine/run_tests.sh` | 104 of 104 |
| Engine against real Firestore behaviour | emulator, `engine/test/emulator.js` | 6 of 6 |
| Firestore rules | emulator, `tests/firestore_rules` | 33 of 33 |
| Same fixtures in Python and JavaScript | `tests/test_engine_shared.py` | passes |
| Website with the engine on, and its call given to the engine's own `doPost` | `tests/test_engine_site.py` | passes |
| The whole Python suite | `pytest`, in one process, at `fd4c16d`; the workflow runs it for every later commit | 4,371 passed, 129 skipped: they need the Firestore emulator or Windows (the workflow has a job for each) or a browser (run by hand) |

## Simulated days

`engine/test/longrun.js` runs the real engine against a pretend Google, a
pretend Firestore and a pretend cinema, on a clock that jumps from minute to
minute. Outages, crashes, late triggers and bad answers are thrown in. **These
are not hours that passed.** The delays of Google and BookMyShow in it are
assumptions, so its runtimes are estimates.

| Simulated | Theatre-dates | Runtime, worst 24 h | Requests, worst 24 h | Openings | Missed | False | Told twice |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 24 h | 5 | 40 min | 6,611 | 24 | 0 | 0 | 0 |
| 48 h | 5 | 40 min | 6,718 | 40 | 0 | 0 | 0 |
| 7 days | 5 | 41 min | 6,756 | 140 | 0 | 0 | 0 |
| 24 h | 9 | 51 min | 9,707 | 40 | 0 | 0 | 0 |
| 24 h | 20, slowed down | 50 min | 10,691 | 84 | 0 | 0 | 0 |
| 24 h | 40, slowed down a lot | 68 min | 15,215 | 170 | 2 | 0 | 0 |

The last line is past what a personal account can carry. Checks were up to an
hour apart, two openings of under an hour fell between them, and 62 mails were
not sent because the day's 100 were used. The website shows such a slowdown.
With a five-minute interval an opening shorter than five minutes can always be
missed.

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
