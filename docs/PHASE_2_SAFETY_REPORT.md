# Requests, refusals and recovery: how they fail

Written on 26 December 2026 for pull request 53. BookMyShow access is off
(`BOOKMYSHOW_APPROVED = False`), and everything here was tried offline: with
synthetic answers, local files and the Firestore emulator. None of it has run
in production.

## A request, from beginning to end

1. The switch is checked. Off: nothing more happens, not even a read.
2. What this process met earlier and could not write is written first.
3. The shared record of pauses and refusals is read
   (`worker_runtime/bookmyshow_cooldown`). Before the first request ever it is
   created, so that its absence later means something.
4. The request is entered in `worker_runtime/bookmyshow_requests`, in a
   transaction, with a token: it is **open**. No room, or another one open:
   not entered, not sent.
5. The shared record is read again. Nobody else can send now, so no refusal
   can slip in between.
6. The request is sent.
7. A pause or refusal is written to the shared record. Then, and only then,
   the entry is **closed**.

Any read or write that fails ends in "not sent", or in an entry that stays open.

| What goes wrong | What happens |
| --- | --- |
| The runner dies before step 4 | Nothing was sent, nothing remains |
| ...between 4 and 7 | The entry stays open. Nobody sends for three minutes, then the next worker records it as a refusal: it may have been one |
| Firestore goes down after step 4 and the runner is lost too | The same |
| Firestore comes back, the runner still lives | It writes the refusal, then closes the entry |
| The record of refusals is missing, the count is there | A refusal: something was lost |
| Either document is damaged | Nothing is sent |
| Two workers, a 429 and a 403 | The refusal stands, whichever is written last |

**Recovery is the owner's.** No clock, restart, new runner, release or
environment variable ends a refusal. The owner looks, then sets
`RESUME_REFUSALS_UNTIL` in `platforms/access.py` to a moment after it, in a
reviewed change. One probing request goes first.

The file on the runner's disk that keeps an unwritten refusal is only a
convenience for the next process on the same runner: it keeps the exact
reason. Nothing depends on it.

### The price

A runner lost at the wrong second stops all checks until the owner looks,
although BookMyShow may have answered normally. A request takes a second or
so. At the limit of 72 an hour one is under way about 2 % of the time, so few
lost runners should end this way. That is an estimate. The owner gets a mail.

## What an answer means

| Answer | Taken as |
| --- | --- |
| 401, 403, 451 | Refusal |
| Any status with a known bot-check or block page (Akamai, Cloudflare, AWS, PerimeterX, DataDome, Imperva, a gateway's "access denied") | Refusal, recorded with the status it really had |
| 429 | Pause, as long as `Retry-After` says |
| 503 with `Retry-After` | Pause for that long |
| A redirect, or a web page where data was asked for | Pause; the third in a row is a refusal (429s just before it count too) |
| 200 with damaged data | A failed read. Never "no tickets" |
| 200 with an empty listing | An empty listing |
| A film called "Access Denied", a page that merely loads a bot-check script | An ordinary answer |

The status counts even when the page behind it breaks off. No page is solved
or worked around. **Limit:** a block page of an unknown kind is seen only as
"a web page where data was asked for", so up to three requests go out before
the stop. A refusal inside well-formed listing data would not be recognised.

## Every way out to BookMyShow

| Who | Passes through | Counted | Off with the switch |
| --- | --- | --- | --- |
| Monitor checks | `BookMyShowProvider._send` | yes | yes |
| New events and city listings | `_send` | yes | yes |
| Catalogue sync | `_send` | yes | yes |
| Link lookup, diagnostics | `_send` | yes | yes |
| Showtime Explorer's live read | `_send`, behind its own slower limit | yes | yes, and the page says so |
| Dry runs | `_send` | yes | yes |
| Retries (network errors, 5xx) | each one is a request of its own | yes, each | yes |
| Redirects | not followed | the first request | yes |
| Supervisor, watchdog | have no way to ask BookMyShow | – | end at once |
| Posters | the visitor's browser or mail program | no | yes: no address is given out |
| "Book" links | a person's click | no | no |

The limits, for all workers together: 18 requests in any ten minutes and 36
in any thirty. One request at a time is under way.

`tests/test_no_hidden_requests.py` reads the source and fails when a second
place sends, another HTTP library or a browser is imported, a workflow gains
a new target, or any code could switch a workflow on.

### Images

BookMyShow's posters are shown only while access is approved, on the cards,
in the Explorer and in mails; otherwise the drawn film strip is shown. All
other pictures are files of this repository. There is no image proxy. Outside
this project's control: mails already sent (they hold the poster's address),
Google Fonts and Google sign-in, which the pages load from Google.

## Supervisor and watchdog

Neither can ask BookMyShow anything. With this branch both end at once while
access is off, before they read the store or GitHub.

| What starts what | |
| --- | --- |
| Clock | Monitor, sync, supervisor (:23, :53), watchdog (:11, :41), maintenance, audits |
| A change of `data/monitors.json` on main | Monitor |
| Monitor, at its end | Supervisor; the next monitor run; a sync that is due |
| Sync, link lookup, diagnostics, at their end | Monitor |
| Supervisor | Monitor, at most twice a run |
| The app ("check now", "refresh") | Monitor or sync; refused while access is off |

GitHub starts no run of a workflow that is switched off, whoever asks. Found
and fixed: the supervisor asked anyway, twice in each of its 48 runs a day,
and took runs that end "successfully" at once for healthy ones. Now it asks
GitHub for the workflow's state first.

**Recommendation.** Both are safe to leave on: they cannot send a request, and
cannot start a workflow that is off. On main they do nothing useful while the
monitor is off. If a watch is started in the app meanwhile, main's supervisor
will report an outage by mail. So: switch both off in GitHub until monitoring
resumes, and on again together with the monitor. That is the owner's to do;
nothing was switched here.

## How fresh a watch really is

Measured with the real worker loop and a synthetic BookMyShow that always
answers (`COMPARE=1`, `tests/test_recovery_comparison.py`; `MONITOR_SHARE=1`,
`tests/test_monitor_catalogue_share.py`). Projections, not production.

| Running watches | Minutes between checks: usual, longest | Reads of the catalogue's showtimes kept fresh |
| --- | --- | --- |
| None | – | 85 % |
| One at five minutes, film with one event | 5, 5 | 79 % |
| One at five minutes, film with seven events | 5, 5 | 40 % |
| Three: 5, 5 and 10 minutes | as chosen | 46 % |
| One film with seven events on three dates | 5, 15 | 30 % |
| Five films | 5, 6 | 0 % |
| Five watches, two of large films | 5, 10; one check in five not complete | – |
| Three at 2, 5 and 10 minutes, two of large films | 2 (the first), 10; one check in four not complete | – |

**No interval is a guarantee.** Two, five and ten minutes are what a watch
asks for. It is kept while there is room under the limits, GitHub starts runs
on time and BookMyShow answers. Whoever has waited longest goes first, so no
watch starves another; the catalogue comes last and does go stale beside many
watches. A check without a complete answer says so and never says "not
available". When the watches need more than the limits allow, the cards now
say "about every 12 min" in place of "every 5 min". That is an estimate from
the account's own watches; it cannot see other accounts'.

## Defects found and fixed

| # | Defect | Before | Now |
| --- | --- | --- | --- |
| 1 | Runner killed during a request: nobody knew | the next runner sent 3 | 0 |
| 2 | Refusal met while Firestore was down, runner gone | 3 | 0 |
| 3 | HTTP 200 block page read as a failed check, asked again each time | 4 in 4 checks | 1 |
| 4 | HTTP 503 challenge page retried | 12 in 4 checks | 1 |
| 5 | HTTP 503 with `Retry-After` ignored | 12 in 4 checks | 1 |
| 6 | Redirects asked for again at every check | 4 in 4 checks | 3, then stopped |
| 7 | A 403 whose body broke off counted as a lost connection | 3, not recorded | 1, recorded |
| 8 | Record of refusals missing: taken for a fresh start | 1 | 0 |
| 9 | A worker that had just read "no pause" sent after another's refusal | possible | not possible |
| 10 | Posters loaded from BookMyShow with access off | every page and mail | none |
| 11 | Supervisor started runs of a switched-off workflow | 2 a run | 0, and says why |
| 12 | Green runs without a check not seen as a loop | 2 more a run | stopped at 3 |
| 13 | "We retry automatically" and a next check after a refusal | shown | "stopped" |
| 14 | "Every 5 min" on a card that cannot keep it | shown | "about every N min" |

| 15 | A shared document that was damaged left its Firestore transaction open, and with it a lock | the next writer waits | released at once |
| 16 | A missing record of refusals was held, but not always written down: each look gave it a new time, so the owner's word could never cover it | no way back by the setting | written once |
| 17 | After three web pages in place of data the mail said that BookMyShow had refused | said as a fact | "may have refused" |

Two more were made while fixing these, and found before the end:

- A request that was early by some microseconds was held for minutes. A
  simulation of five films showed gaps of up to three hours where the branch
  had six minutes before.
- A worker waiting for its turn left its transaction open (number 15, now at
  every wait). On the Firestore emulator eight of ten concurrency tests failed;
  the local files had shown nothing.

The simulation also noted the time of a request without the seconds it had
waited, so it could not have shown a breach of the limits reliably. All of
this is fixed, and both mistakes have a test.

## What remains

- Main has none of this. Its four workflows stay off until the merge.
- Both worker documents deleted by hand look like a first start.
- Timeouts and lost connections in a living process count as "no answer" and
  are tried again, up to three times, each counted. BookMyShow may have
  refused in a way that never arrived.
- A run on somebody's own computer without the worker's credentials has its
  own files. The switch in the code holds it too.
- Whether BookMyShow allows this use, and lets an honest client through, is
  still unknown. In September it refused every plain client from GitHub.
