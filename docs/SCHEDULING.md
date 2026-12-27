# How the monitors are checked

The original model: each monitor at its own interval, whatever else runs.

- `bookmyshow-monitor.yml` runs the worker in segments of 50 minutes
  (`run_monitor.py --loop --max-minutes 50 --poll-seconds 30`), each starting
  the next. Its schedule (`*/5`) is only the safety net. Concurrency group
  `bookmyshow-monitor`; the catalogue sync has its own and is not part of it.
- A monitor is checked every 2, 5 or 10 minutes, as set. Monitors of the same
  film and dates that are due together share one read.
- **Every check reads every version of the film on every watched date.** None is
  left for later, and none is taken from an earlier check.
- No monitor waits for another, none is refused for want of requests, and none
  is slowed down. (The shared count of requests, the estimate before saving,
  the reservations and the stretched intervals of December 2026 were removed on
  27 December.)

What still limits a check: as originally, an ordinary account has at most 5
running monitors (only administrators create new ones), and at most 120 requests go
to one check and 240 to one tick. And BookMyShow's own word: a `Retry-After` or a refusal, met by
the monitor or the catalogue sync, stops both (`monitor/ratelimit.py`).

**A version that does not answer** does not end the check: the others are still
asked. After two in a row without an answer the rest waits for the next check.

## New versions

Only the city's list of films shows a version BookMyShow has just opened. It is
listed at every check for watches of five minutes or less whose screen is not
found yet, else every quarter of an hour, and every half hour once tickets were
found. One request serves all watches. A new version is read by the next check.

## Dates

Every answer carries that version's own list of dates on sale. A watched date
the list leaves out needs no request of its own: with three dates of a film not
released yet one request answers for all three. A date that appears on the list
is asked for in the same check.

## What an answer is worth (`monitor/evidence.py`)

| State | Said when |
| --- | --- |
| live | BookMyShow answered for this screen at the last check |
| empty | every known version of the film answered at that check, none lists the screen, and the list of versions is at most 20 minutes old |
| cached | the list of versions is older: "not seen as of …, versions listed at …, a newer one may exist" |
| partial, failed | the last check read only part, or got no answer; what is shown is older and says so |
| stale | nothing recent stands behind it |
| unknown | never answered |

How old the list of versions is and how old a read is are two things, kept and
shown apart. A version that did not answer keeps the time it was last read; it
is not one read now. Only *live* tickets are shown as on sale, with a button to book. When the next
check fails or cannot say, they are "last seen available". Only *empty* is called confirmed. An answer counts for the version **and the
date** it was given for. Not answers at all:

- another day's shows for a date that BookMyShow itself lists as on sale (it
  fell back), or neither shows nor dates;
- one HTTP 404, or one answer without the shows a version had, for a film with
  several versions (it takes two in a row);
- a listing that was not read by this very check: no mail is sent for it.

The details page lists every version and date with the time it was read, "not
on sale yet" or "not read yet", and says when BookMyShow's list of versions was
made. It also says what the last check read: so many listings read, so many not
read; and the interval really kept beside the one that was set.
