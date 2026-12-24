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

## Requests per film

`request_cost` is exactly what the adapter sends for one film, for a read
with no refusals:

```text
(1 + premium siblings) × dates read
```

"Dates read" is the default date plus up to two more on sale, three at most.
On run #239's 41 films that comes to 141 requests for a full pass. The old
sync made that pass four times a day: 564 requests a day, plus retries.

The adapter (`platforms/bookmyshow.py`, unchanged) retries a 429 or 5xx up to
3 times with 2 s and 4 s exponential backoff plus jitter. It keeps 1 s
between a film's own requests. It does not read `Retry-After`.

## The budget

| Setting | Value | Meaning |
|---|---|---|
| `BUDGET_START` | 18 | Requests a run may plan, the first time. Below the 21 that #239 had answered. |
| `BUDGET_STEP` | +8 | Added after a run that had more to read and was not refused. |
| `BUDGET_MIN` / `BUDGET_MAX` | 8 / 160 | Bounds. |
| On a 429 | half of what the run had planned | Additive increase, multiplicative decrease. |
| `RATE_LIMIT_COOLDOWN` | 2 h | After a 429, a run in this window reads only the listing (1 request). |
| `DETAIL_DELAY` | 4 s (was 1.2 s) | Gap between two films. |
| `SYNC_REFRESH_AGE` | 12 h | A complete film is re-read only once it is this old, so about twice a day, not four times. |
| `DETAIL_OVERDUE` | 30 h | The Explorer's `MAX_AGE`. Any overdue film makes the run PARTIAL. |

The budget and the time of the last refusal (`request_budget`,
`rate_limited_at`) live in the city's record in `data/catalogue.json`. The
workflow commits that file, so the next run reads them back on a fresh
runner. A run whose listing fails keeps both values.

## Order

1. New films, films whose premium siblings changed, and provisional
   (incomplete) reads go first.
2. Then the film touched longest ago.
3. A film that keeps failing, recorded with `detail_failed_at`, moves behind
   the others.

The first film in the queue is always read, whatever its cost, so an
expensive film can't block the queue.

## What is never lost

These are PR #16's protections, unchanged:

- A film the budget, a cooldown or a refusal leaves unread keeps its stored
  detail and its `resolved_at`.
- An incomplete read never replaces a complete record the Showtime Explorer
  still offers.
- `detail_failed_at`, `detail_stale` and `detail_incomplete` mean what they
  meant before.

## What it reports

The city's sync record gains these fields:

- `request_budget` (the next run's budget)
- `requests_planned`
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

If BookMyShow keeps the limit near 20 requests per run, the sync plans
about 60–80 requests a day. At about 3.4 requests a film, that refreshes
roughly 20 films a day out of about 40. Some films' Explorer snapshots will
then pass 30 h, and those films disappear from the Explorer until their turn
comes. The PARTIAL message says so.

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
- Monitors that need more are spread over the 50-minute segment. A 2-minute
  watch at one request per check runs about every 3 minutes.
- A segment is never cut short to reach a new runner, and the shared pause
  and `Retry-After` are obeyed as before.
