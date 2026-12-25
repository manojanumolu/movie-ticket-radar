# Catalogue sync: request budget and rate limits

The scheduled catalogue sync (`.github/workflows/catalogue-sync.yml` →
`sync_catalogue.py` → `monitor.catalogue.sync_region(..., budgeted=True)`)
reads BookMyShow's city listing, then each film's detail (theatres, formats
and showtimes for the first dates on sale). This page covers how much it
asks BookMyShow for, and what it does when it's refused.

## What changed and why

Every run from 13 Sep to 27 Nov 2026 (runs #2–#229) read every listed film
in full: about 140 detail requests, one about every 1–2 seconds. BookMyShow
answered every one of them.

From run #230 (27 Nov, 21:53 UTC) on, BookMyShow refuses the runner with
HTTP 429 after roughly 20–30 requests. Nothing in the code or on the runner
changed between #229 and #230 (same commit content, same `curl_cffi`, same
runner image), so the change is on BookMyShow's side. Over the same period
the monitor worker's own reads, a few every five to ten minutes, never got
a 429.

Run #239 (3 Dec) shows the pattern exactly:

- These films answered: Vrushakarma (9 requests), Alias Rukmini (3), AOT (6)
  and Eetha (3).
- That is 21 requests. The 22nd, Ramayana's 3D sibling, was refused.
- PR #16's stop fired, and 36 films were left unrefreshed.

Before PR #16, a refused run kept asking for 5–6 more minutes and got a 429
every time.

## One event, one date, one request

BookMyShow answers one request for one *event* (a film's own event, or a
premium sibling such as "4DX 3D") on one *date*, for every theatre in the
city. That pair, a *part*, is what the sync plans, stores and ages
(`monitor/refresh.py`). Until 24 Dec 2026 the unit was a whole film, so a
film with 7 events and 3 dates (21 requests) did not fit in a run of 18.

- **Stored at once.** Each answer replaces that event's shows on that date
  and nothing else. A refusal, a crash or a timeout loses no earlier
  answer; only a runner that disappears before the commit does.
- **Aged on its own.** Reading tomorrow never makes today look fresh. A part
  is shown and counted as fresh for 30 hours after its own read.
- **Window.** The first three dates on sale of each event.

## Order

| Tier | What |
|---|---|
| 1 | A film nothing is known about: one request, its nearest date |
| 2 | Nearest dates that are missing or too old to show |
| 3 | The date that becomes a film's nearest at midnight, if it would be missing or too old then |
| 4 | Nearest dates due a refresh (after 12 h) and further dates never read |
| 5 | Everything else (after 18 h; an event with no dates on sale, 24 h) |

Inside a tier the earliest deadline goes first, and a deadline does not move
while its part waits. Every fifth request goes to the further date that has
waited longest, so no tier can keep another out; the count goes on from run
to run, since a run beside monitors may send only a few. A part that fails waits 2 h,
doubled for each failure in a row, up to 24 h.

## The budget

| Setting | Value | Meaning |
|---|---|---|
| `BUDGET_START` | 18 | Requests a run may plan, the first time. |
| `BUDGET_MAX` | 18 (`allowance.CAP`) | The safety ceiling, shared with the monitors on the runner. |
| `BUDGET_MIN` | 8 | The smallest plan after refusals. |
| On a 429 | the ceiling drops below what was answered | Learnt from the refusal, and tried again upwards only after clean runs. |
| `RATE_LIMIT_COOLDOWN` | 2 h | On top of the shared pause, which follows `Retry-After`. |

The adapter (`platforms/`) is unchanged: the sync asks it for one event at a
time.

## What is removed, and when

- A date that has passed, or that its event no longer lists as on sale.
- A premium event BookMyShow's listing has left out for 6 hours. One odd
  listing removes nothing.
- A premium event whose own page BookMyShow answers "no such event" (404)
  for twice, hours apart, with no answer in between. A 404 for one of its
  dates, however often, removes nothing: it is a failed read of that date,
  and the event's own page is asked next.
- A film missing from the listing for 24 hours. If it comes back sooner, its
  record comes back without a request.

What an answer says about the date it was asked for (`refresh.verdict`):

| The answer | Taken as |
|---|---|
| has shows on the date | read |
| lists the date, has no show at all | read, and empty |
| has a list of dates without it, or names it closed | not on sale: its shows go |
| has other days' shows only, and does not say the date is off sale | not read: what is stored stays with its own age, and the date is asked again after 2 h, doubled each time |
| has no show and no list of dates | the same, however often it is repeated |

Closed dates alone are a list too. An answer without any list never changes
or renews what is known about other dates: the last list stands, with its own
age.

A show that another date's answer named (after midnight, mostly) is stored
with the moment it was seen, and is offered for 30 hours from then. No other
answer renews it.

A failed, refused or partial read never removes anything. A stored record
that is damaged counts as not read: that film is read again, the others are
not affected.

## The files, before and after

`data/showtimes.json` gains two keys per film, `parts` and `events`, and a
ninth value (the event code) on each show, with a tenth (when it was seen)
where the show's own date was not read. The previous release reads the
first eight values and a `read_at` that is the *oldest* part's, so it never
takes old data for new, and it can write the file too. Older files are taken
in as they are, with their own ages. `data/catalogue.json` keeps its shape.

## What it reports

The city's sync record gains these fields:

- `request_budget` (the next run's budget)
- `requests_planned`
- `requests_reserved` (kept for the running monitors on this runner)
- `details_refreshed`
- `details_waiting`
- `details_overdue`
- `rate_limited_at`

The status is PARTIAL, with a plain message, when any of these is true:

- a read failed or was incomplete;
- a 429 stopped the pass;
- the run was paused by a cooldown;
- any listed film's detail is over 30 h old or missing.

Otherwise it is OK. The app reads only `status` and `message`, as before.

## What this cannot promise

BookMyShow's limit is not published and changed without notice on 27 Nov.
The budget is a measured, cautious guess that adjusts to what BookMyShow
accepts. It doesn't guarantee that BookMyShow won't refuse.

GitHub does not deliver every scheduled run. With no monitor running, the
worker started about 7 times a day from 18 to 24 Dec 2026, not 12, so the
real capacity is about 125 requests a day against a full pass of 92 to 146.
Nearest dates are kept fresh first; some later dates pass 30 hours and are
then labelled as not read, never shown as current. A catch-up rule that would
also use a slot's second delivery was measured on those run times: at most
one more sync a day, so it was not added.

When the running monitors need the runner's whole allowance, the sync reads
only the city listing. That is by design (monitors come first), and the pages
then show the details' true age.

This change adds no IP, account or identity rotation and no concurrency
to get round the limit. Reads stay sequential, on one runner, at a slower
pace.

## One allowance per runner

BookMyShow answers about 20 showtime requests from one runner and refuses the
next with a one-day `Retry-After`, which pauses every monitor. (Worker logs,
14–23 December 2026. City listings were not part of that count.) The sync and
the monitoring segment share a runner, so `monitor/allowance.py` keeps one
ledger for both, capped at 18:

- Monitors come first. The sync uses only what the running monitors' own
  intervals leave, and refreshes the city listing even when that is nothing.
- Monitors that fit keep their exact interval: one request per check fits at
  5 and 10 minutes.
- What the monitors need is counted from when each is really due: a read two
  monitors share is one request, a monitor stops at its end time, and the
  count is made again on every tick (`monitor/reads.py`).
- A watch for exactly Dolby Cinema, of a film with an event BookMyShow names
  "Dolby Cinema …", reads that event at every check and the others once per
  runner (`reads.aimed`); see `DOLBY_FIVE_MINUTE_REPORT.md`.
- Without such an event, a watch for exactly Dolby Cinema leaves out the events that sell only
  another screen (4DX, EPIQ, HDR By Barco), except on the first check of each
  clock hour and whenever the last answer was missing, failed or on sale.
- When the whole family needs more than a run may send, or more than the
  runner has left, such a watch still reads the smaller set, in a forced or
  targeted check too. Watches due with it that need the whole family wait on
  their own; they do not hold it back (`reads.split`).
- When monitors need more than the cap, the sync may use only what no
  combination of their whole reads could: three reads of 5 leave 3.
- Monitors that need more are spread over the 50-minute segment. A 2-minute
  watch at one request per check runs about every 3 minutes.
- A segment is never cut short to reach a new runner, and the shared pause
  and `Retry-After` are obeyed as before.
