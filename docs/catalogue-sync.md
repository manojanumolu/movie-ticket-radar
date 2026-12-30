# The full catalogue sync

`.github/workflows/catalogue-sync.yml` → `sync_catalogue.py` →
`monitor.catalogue.sync_region`. One run reads the whole city: the list of
films, then **every event of every film on its first three dates on sale**,
with theatres, screens, formats, prices and showtimes.

It is the original sync (September to November 2026) as an independent
workflow again. It neither starts, waits for, nor slows the monitor.

| | |
|---|---|
| Runs | 01:00, 07:00, 13:00 and 19:00 UTC (6:30, 12:30, 18:30, 0:30 IST), or by hand |
| Runner | its own job, 25 minutes at most (the sync itself 20) |
| Concurrency group | `catalogue-sync` |
| Writes | `data/catalogue.json`, `data/showtimes.json` |
| Limits | none on films, events or requests; politeness gaps of about 1 s between requests |

There is no request budget, no rotation and no share kept for the monitors.
Those were added in December 2026 and removed on 27 December.

## While the list of films is not read (since 31 December 2026)

BookMyShow refused the address of the city's list on 28 and 30 December, so it
is not asked for (`CITY_LIST_VERIFIED` in `platforms/access.py`). Until then:

- No run asks anything while `CATALOGUE_MAY_ASK` there is False: first one
  monitor has to be seen working, and a refusal met by the sync would stop it.
- Then a run reads the booking pages of the films already known, the oldest first, 12
  requests at most, and the next run goes on. It is never called complete, and
  its job ends red.
- A film goes only when BookMyShow no longer has it, or when it was on sale and
  has no date left.
- A new film is added by its link: Settings → "Add a film by its BookMyShow
  link", or this workflow's `link` field. That is one request. A new version of a
  known film in the same language joins that film.
- `probe` asks the public page "movies in Hyderabad" once and reports. A refusal
  stops the monitors too.

## How a run goes

1. **The list of films.** If it cannot be read, or is empty, the run fails and
   nothing is changed. A stored film that the list leaves out although it has
   dates on sale is asked for by itself: only BookMyShow's own answer removes it.
2. **Every film**, never-read ones first, then the one read longest ago. One
   BookMyShow request answers for one *event* (the film's own, or a premium one
   such as "4DX 3D") on one *date*, for every theatre. The first answer names
   the event's dates; the others are then read.
3. **Each answer is stored before the next request.** An interruption loses
   nothing that was answered.
4. **What failed is asked again** after all the others, twice, with a longer wait
   each time. After three films in a row without any answer the round ends.
5. **The result is counted from what is stored**, not from what was tried.

## Complete, or not

A run is complete only when every event-and-date read of every listed film was
answered in that pass and could be written. Then the status is OK and the job
is green. Anything else is PARTIAL, never 100 %, and the job ends red (exit code
3); what was read is committed all the same. The log prints the reconciliation:

```
  Metric                        Expected    Actual
  Eligible films                      45        45
  Films attempted                     45        45
  Films fully synced                  45        45
  ...
```

**A list that is too short** is never complete either: when it leaves out more
than 2 films and more than a tenth of all that BookMyShow still sells, or names
fewer than half of those the city had within the last week.

The log names each film that is missing something, which reads, and why:

- *not available at BookMyShow*: it answered, and has no such page or date;
- *no answer from BookMyShow*: errors, timeouts;
- *not reached*: the run stopped before it;
- *software error*: a fault of this program.

The same numbers are in the city's `sync` record in `data/catalogue.json`
(`eligible`, `attempted`, `synced`, `partial`, `failed`, `not_attempted`,
`required`, `read`, `stale`, `missing`, `percent`, `outcome`, `incomplete`,
`stopped`, `completed_at`). `stale` reads keep an older answer with its own
age, `missing` ones have none.

## Going on after an interruption

A pass that was cut short (killed, timed out, refused, or with films never
reached) is gone on with by the next run, for 12 hours, also when a run in between
could not read the list of films: what it had read is not asked again
(`open_pass`, and why it stopped, `open_reason`). A pass that reached every film and has single reads missing is
over; the next run reads everything anew.

## When BookMyShow refuses

HTTP 401, 403, 429 or a bot check ends the run at once. Nothing is retried,
and no other way in is tried. `Retry-After` and refusals are kept in the
shared record (`monitor/ratelimit.py`) that every workflow reads before each
request, so the monitor stops too, and the other way round. After a refusal
nothing is asked until the owner allows it (`platforms/access.py`). That record
is the only reason the job has the production environment's Firebase secrets.

**What this cannot promise.** From 13 September to 27 November BookMyShow
answered about 140 such requests a run. On 27 November, with no change here, it
began to refuse the runner after about 20. A full pass needs about as many
requests as before, so it completes only if BookMyShow allows it. If not, the
run stops, says so, and says what is missing.

## What is removed, and when

- A date that has passed, or that its event no longer lists as on sale.
- A premium event BookMyShow's listing has left out for 6 hours. One odd
  listing removes nothing.
- A premium event whose own page BookMyShow answers "no such event" (404)
  for twice, at least an hour apart, with no answer in between. A 404 for one of its
  dates, however often, removes nothing: it is a failed read of that date,
  and the event's own page is asked next.
- A film missing from the listing for 24 hours. If it comes back sooner, its
  record comes back.

What an answer says about the date it was asked for (`refresh.verdict`):

| The answer | Taken as |
|---|---|
| has shows on the date | read |
| lists the date, has no show at all | read, and empty |
| has a list of dates without it, or names it closed | not on sale: its shows go |
| has other days' shows only, and does not say the date is off sale | not read: what is stored stays with its own age, and the date counts as missing |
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

## Checked offline

`tests/test_full_catalogue_sync.py` runs the whole path against a synthetic
BookMyShow that sells the last completely synced city: 45 films, 68 events,
183 reads, 4,388 shows (`tests/fixtures/city_catalogue_2026-11-27.json`).
`tests/test_side_by_side.py` runs the sync and the monitor at the same time as
two processes in two checkouts that push to one repository.
