# Restoring the simple collection method

Branch `claude/original-architecture-recovery`, from main `4edb449`. December 2026.

**State: not ready for production.** The collection method is recovered and
tested offline. Whether this app may read BookMyShow automatically is not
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
| `monitor/allowance.py` | 18 requests in any 10 minutes and 36 in any 30, handed on from runner to runner, instead of 18 a run |
| `monitor/reads.py` | Every check reads the events that hold what is watched. The film's other events follow when there is room, longest unread first across all films |
| `monitor/checker.py` | Whoever has waited longest goes first. A check that lacks room stays due |
| `platforms/http.py` | An ordinary client that names itself. Browser imitation and `curl_cffi` are gone |
| `platforms/bookmyshow.py` | HTTP 401 or 403 stops everything for seven days. No second strategy is tried |

**Restored from `e0f7655`:** a check at every configured interval, all events
of a film watched, no format-specific rules, no per-run budget.

**Removed:** the per-run reservation, segment planning, exclusive-format lists,
the Dolby-only aimed read, the disguise probes in `tools/bms_diagnose.py`.

**Kept:** the partial-answer and alert-state protection of PR 52, HTTP 429 and
`Retry-After` handling, the shared pause, Firestore saving and rules,
authentication, supervisor, watchdog, history.

No film, theatre, format or event code is named in the new code.

## Offline comparison

One synthetic BookMyShow, four 50-minute segments, the real worker loop. At
minute 63 the watched screen appears under an event that never held it.
Reproduce with `COMPARE=1 python -m pytest -q -s tests/test_recovery_comparison.py`.
A = `e0f7655`, B = main, C = this branch. Each cell: checks made of those
wanted, longest gap in minutes, requests a run.

| Monitors at 5 minutes | A | B | C |
| --- | --- | --- | --- |
| One ALLU Dolby, 7 events | 40/40, 5.0, 70 | 32/40, 10.9, 17 | 40/40, 5.0, 45 |
| One AMB HDR By Barco, 7 events | 40/40, 5.0, 70 | 8/40, 31.1, 16 | 40/40, 5.0, 45 |
| One film, 1 event | 40/40, 5.0, 10 | 40/40, 5.0, 14 | 40/40, 5.0, 18 |
| Two dates, 7 events | 81/81, 5.0, 140 | 22/81, 29.0, 17 | 80/81, 5.0, 50 |
| Two films, 7 events | 81/81, 5.0, 140 | 18/81, 50.4, 16 | 80/81, 5.0, 50 |
| Three films, 7 events | 121/121, 5.0, 210 | 12/121, 50.1, 18 | 120/121, 5.0, 54 |
| Five films, 1 event | 202/202, 5.0, 50 | 72/202, 22.5, 18 | 200/202, 5.0, 53 |
| Five films, two with 7 events | 202/202, 5.0, 170 | 24/202, 50.2, 18 | 196/202, 10.1, 60 |
| Five dates, 7 events | 202/202, 5.0, 350 | 12/202, 100, 18 | 196/202, 10.1, 60 |
| Five watches of one listing | 202/202, 5.0, 70 | 160/202, 10.9, 18 | 200/202, 5.0, 45 |

Requests a run include the catalogue sync in B and C. The synthetic BookMyShow
never refuses, so A's figures for more than one film are not achievable ones.

The longest delay until the new, unexpected listing was mailed, in C: 7
minutes with one film, 17 with two, 27 with the mixed five, 57 with five dates
of a seven-event film (in A 2, in B 37 with one film, never within the
simulated time with three).

Not every check gives a full answer. In C, with five dates of seven events, 62
of 196 did; the others say "still to be read", report tickets they find, and
never say "not available". With up to two films every check was full.

Over two simulated days (`MONITOR_SHARE=1`, `tests/test_monitor_catalogue_share.py`),
28 films in the catalogue, a sync every two hours:

| Monitors | Longest gap between full answers | Films without today's shows | Event and date reads kept fresh |
| --- | --- | --- | --- |
| None | – | 0.2 | 86 % |
| One Dolby, 1 event | 5.0 | 0.1 | 87 % |
| One Dolby, 7 events | 5.0 | 0.3 | 76 % |
| Three films, 5/5/10 minutes | 5.0, 5.0, 10.0 | 2.7 | 57 % |
| One film, 7 events, three dates | 5.0 | 4.6 | 47 % |
| Five films, 15 events | 5.0 each | 28 | 0 % |

So: one to three independent five-minute monitors fit beside a working
catalogue. Five fit, but the catalogue's showtimes then stop refreshing while
they run (the list of films still does), and the pages show their true age.
The page says before the start when a monitor cannot have its interval.

**Firestore:** one more document read and one more write per worker segment
(at most about 30 of each a day). Nothing else changes.

## Access to BookMyShow

- BookMyShow publishes no API for this that we could find, and nothing free
  that covers ALLU or AMB Cinemas was found. Partner access is by agreement.
- Its terms and robots file could not be opened from here, so whether they
  allow this use is **unknown**. The one test request was allowed only if the
  terms permit it; it was not sent.
- Plain clients got HTTP 403 from GitHub's runners in September. The honest
  client here may well be refused. If so it stops, and that is the answer.

While `BOOKMYSHOW_APPROVED` is False the worker ends in seconds, the sync asks
nothing, the supervisor and watchdog stay quiet, the page says checks are
paused, and monitors, history and stored catalogue stay as they are.

## Pause, switch on, roll back

- **Pause today without merging:** GitHub, Actions, disable the workflows
  "BookMyShow monitor" and "Catalogue sync". Enable them again to resume.
- **Pause by merging:** this branch as it is.
- **Switch on:** once permission or suitable terms are confirmed, set
  `BOOKMYSHOW_APPROVED = True` in a reviewed change.
- **Roll back:** revert the merge. No data is migrated. The one new worker
  document, `bookmyshow_allowance`, is ignored by older code.

## Acceptance, after access is settled

One session, with the owner's approval: one existing ALLU Dolby watch at five
minutes for two worker runs. Pass: every gap between checks at most 6
minutes, the handover included; no HTTP 403 or 429; the ledger never above 18
in 10 or 36 in 30 minutes; the sync completes. On any refusal, stop. Then add
a second film and repeat. Until then the figures above are simulations.
