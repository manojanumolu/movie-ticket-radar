# Five-minute ALLU Dolby Cinema checks

Every interval and request count here was read off the real worker loop,
checker, planner and BookMyShow adapter over a fake network
(`tests/test_dolby_event_reads.py`): 50-minute runs, 35 seconds between them.
Nothing here was measured in production. No request was sent to BookMyShow.

## Why it was 14 to 19 minutes

BookMyShow sells Avengers: Doomsday (English) as seven events. Every check
read five to seven of them, one request each. A run may send 18 requests, so
it managed three checks in 50 minutes.

## What changed

- **Which event to ask is read from BookMyShow's own name for it** ("Dolby
  Cinema 3D"). No event code or film is written in the code. Dune: Part Three
  and any later film with such an event get the same treatment.
- A run reads **every event once**, at its first check. After that it reads
  the Dolby event, plus any other event in which it has seen a Dolby Cinema
  show. 7 + 9 = 16 requests.
- **"Not available" is said only when every event has been read on this run**,
  within the last hour. Otherwise the answer is "unknown" and the last real
  answer stays. Tickets are reported from whatever was read.
- What was read is kept in the run's own request ledger. A new run, a restart
  after a lost runner, or a damaged record starts with every event again.
- When the monitors need more than 18, the once-per-run requests are set aside
  before the rest is spread evenly. Before, one large first check was followed
  by up to 39 minutes of silence.
- Two exact Dolby watches of the same listing and interval that fall due at
  different minutes are answered together once, a few minutes early, while the
  allowance is short. From then on they share every read. Apart, they used it
  up twice.

Unchanged: the 18-request cap, the shared pause and `Retry-After`, the
2/4/8/15-minute backoff, alert deduplication, handovers, the supervisor and
watchdog, Firestore rules, and the BookMyShow adapter. A film with no event
named for Dolby Cinema, and every watch for another screen, is read as before.

## Before and after

Watches of the seven-event film, Dolby Cinema at ALLU, every 5 minutes.
"Longest" is the longest time between two checks, handovers included.

| Watches | Requests a run, before → after | Usual gap, before → after | Longest, before → after |
|---|---|---|---|
| 1 | 17 → 16 | 17 → **5.0 min** | 19.4 → **5.0** |
| 2, same date | 17 → 16 | 17 → **5.0** | 19.4 → **5.0** |
| 2, same date, second started 7 min later | not measured → 17, then 16 | → **5.0** | → **5.0** |
| 5 or 20, same date | 17 → 16 | 17 → **5.0** | 19.4 → **5.0** |
| 2, different dates | 14 → 18 | 50 → 16.7 | 50.5 → 17.1 |
| 3, different dates | 14 → 18 | 50 → 50 | 101 → 50 |
| 5, different dates | 14 → 18 | 101 → 100 | 101 → 100 |
| 10, different dates | 14 → 18 | 252 → 150 | 252 → 200 |
| 20, different dates | 14 → 18 | 8 → 2 never checked in 5 hours | |
| 1, beside a one-event watch | 18 → 18 | 19 to 31 → 8.3 | 31 → 8.6 |

Other intervals on the same film: every 10 minutes is exact; every 2 minutes
runs about every 4.2. One-event films, unchanged: 5 separate films about every
14 minutes, 10 about every 28, 20 about every 50.

**20 independent five-minute monitors are not supported.** 20 people watching
the same film, language and date are.

At a handover the next check can come later than 5 minutes by the time the new
run needs to start: 44 to 55 seconds in the production starts measured so far.

## Is the event reliable?

- 142 committed revisions of `data/showtimes.json` and `data/catalogue.json`,
  5 November to 25 December: Doomsday's event codes never changed. Events were
  added on 17 November, 25 November, 4 and 14 December.
- Event codes are stored with shows only since 25 December. In those two
  revisions all 24 ALLU Dolby Cinema shows of films with a Dolby event were in
  it (18 Doomsday, 6 Dune), and it held no other screen or theatre.
- **Exceptions exist.** Godzilla Minus Zero sold ALLU Dolby Cinema for ten
  days before it had a Dolby event, and King, Alias Rukmini and Idupu Kayitham
  never had one. The name is therefore only where to look first; every other
  event is still read once a run.

| What happens | What the monitor does | Found after |
|---|---|---|
| Tickets open in the Dolby event | read at every check | at most 5 min |
| BookMyShow adds a new event | read alone at the next check, once the city list shows it | list every 5 min for the configured Doomsday watch, 15 for others, plus 5 |
| The shows leave the Dolby event | "unknown", then every event is read | next check; one long gap can follow in that run (30 min in the test) |
| The Dolby event answers 404 | failed check, asked once more; after a second 404 every event is read | as above, plus 5 min |
| One event does not answer | "unknown"; only that event is asked again | next check |
| Little allowance left | Dolby event first; the rest is named as unread | next run |
| **A Dolby show appears in another, already read event** | **not seen until the next run reads it** | **up to about 50 min** |

## The blind spot

The last row is the price. Before, those events were read at every check, so
such a show was found after 19 to 31 minutes. It would now take up to about 50.
An empty answer from the Dolby event is not proof that nothing changed
elsewhere since the run began.

It can be shortened: reading the film's own event and its 3D event once more in
the middle of the run cuts it to about 25 minutes for those two. That uses the
last 2 requests, so the catalogue gets nothing while the monitor runs, and one
failed request then delays a check. It is not built: the owner accepted the longer
time on 25 December 2026 and keeps the 2 requests.

## Catalogue and Firestore

- The catalogue may use what is left beside one Doomsday watch: **at most 2
  requests, and none is promised.** Monitors, their retries and any other event
  come first. Even 2 is too few to keep it fresh: over four simulated days, 22 of 28 films
  lacked their nearest date. The city list still refreshes.
- The request ledger is a file on the runner, so this adds no Firestore
  documents. Five-minute checks that really happen do cost more than checks
  that were held back.
- Firestore, projected from the offline counts in pull request 51: 1 monitor
  about 4,300 reads a day, 5 about 10,500, 10 about 15,500, 20 about 25,500. The
  free limit is 50,000. **BookMyShow is the limit, not Firestore.**

## What the page says

"Check interval", "Expected pace", "Last successful check", "Last attempt — not
successful" and "Checks delayed" exist already. The expected pace now follows
the new plan: nothing for one Doomsday Dolby watch, 17 minutes for two dates, 8
beside a one-event watch (measured: 5.0, 16.7 and 8.3). A check that could not
read every event says so instead of blaming the connection.

One line, "Checks", was added to the details dialog: normal, waiting for the
first check, probably waiting for the request limit, paused by BookMyShow (HTTP
429), availability unknown, or delayed. It uses only the record the page has
already read. Two limits: the wait for the request limit is concluded from the
expected pace, because the worker does not store it, and the end of a
BookMyShow pause is not shown, because that would take another read.

## Remaining risks

1. The blind spot above.
2. Two requests of slack, and the catalogue may have used them. Every retry is
   a request: one check that times out takes three. Beyond the slack, or with a
   second event that holds Dolby shows, a run falls behind 5 minutes.
3. A different film, date or non-Dolby watch running at the same time ends the
   exact 5 minutes for all of them.
4. An event replaced by a new one, with nothing on sale in between, is mailed
   again when the tickets return, as before.
5. If BookMyShow stops naming the event "Dolby Cinema", the film is read as
   before this change: slower, not wrong.

## Production test, after the merge is approved

Run it with no other monitor active.

1. Create Avengers: Doomsday, English, ALLU Cinemas, Dolby Cinema, **31 December**
   (not on sale on 25 December), every 5 minutes. Note the time.
2. Let it run 2 hours 15 minutes, which covers two handovers. Expect a first
   check within about 2 minutes, then one every 5, up to about 6 at a handover,
   and no email unless tickets open. If they open, one email.
3. Stop it. Create the same watch for a date that is **on sale**. Expect one
   email from the first check and none in the next 20 minutes. Stop it.
4. Send the four times. The worker logs then show the intervals, the requests
   per run and any 429.

## Rollback

Revert the merge commit. No stored data changed shape, so nothing has to be
migrated; running monitors continue with the old reads from the next run.
