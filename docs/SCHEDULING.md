# Who gets the next request

18 requests in ten minutes, 36 in thirty, one at a time, for everybody
together. This is how they are shared out. Nothing here can allow a request:
the gate decides that (`monitor/ratelimit.py`).

## In this order

1. **Checks of the watches.** The version of the film that holds the watched
   screen, on the dates watched, at the watch's own interval. Who is most
   overdue goes first. A small check may pass a large one that has no room
   yet, until that one is late by its whole interval.
2. **What a whole answer needs**: the film's other versions, **one version on
   one date at a time**, the longest unread first across all films, as late as
   they can be read without any running out (`reads.due_again`). A read counts
   for an hour, and for up to 90 minutes when more is watched than there is
   room for.
3. **The catalogue's sync**, in a turn of at most 20 minutes per worker run.
   Its first two requests come before number 2. One that ended only for want
   of room goes on in the next run.
4. **Reads that can wait**: other versions again, at most every ten minutes.

**When a screen is listed under two versions**, both are read at every check.
Under load only the one with tickets on sale is, and the other in its turn:
with five films the second one took the last request, and no check of any film
was whole again.

**Under load a watch faster than five minutes gives way** (`reads.spacing`):
just so much, and never beyond five minutes, that everybody gets whole
answers. One watch at two minutes takes 15 of every 36 requests. Its interval
stays as it was set and comes back when there is room; the card says what it
gets. A watch at five or ten minutes never gives way.

## One answer for everybody (`monitor/handoff.py`)

| Asked for | Used again by | For |
| --- | --- | --- |
| An event on a date, for one watch | other watches of the film, in the same tick | 2 minutes |
| The same | the sync, once it would have to ask itself | 3 hours, with the time it was read |
| The city's list of films | the sync, and the watches | an hour; for a watch, half its own limit |

## What an answer is worth (`monitor/evidence.py`)

| State | Said when |
| --- | --- |
| live | BookMyShow answered for this screen at the last check |
| empty | every known version of the film was read at that check, none lists the screen |
| cached | the version that should hold it was read, others earlier: "not seen as of …, other versions read since …" |
| partial, failed | the last check read only part, or got no answer; what is shown is older and says so |
| stale | nothing recent stands behind it |
| unknown | never answered |

Only *empty* is called confirmed. An answer counts for the version **and the
date** it was given for. Not answers at all:

- another day's shows for a date that BookMyShow itself lists as on sale (it
  fell back), or neither shows nor dates;
- one HTTP 404 (it takes two);
- a listing that was not read by this very check: no mail is sent for it.

The page says what the last check read: so many listings read, so many known
from earlier checks, so many not read; and the interval really kept beside the
one that was set.

## The estimate (`monitor/capacity.py`)

Before a watch is saved the page says what it can expect and who would get
less. It changes and refuses nothing. It is no formula: the next hours are
played through with the worker's own functions, twice, without and with
tickets found. It says what it cannot know. It leaves out other people's
watches, which are published nowhere.

Mean error of its first number against the simulated worker over thirteen workloads (points of
100; requests an hour): catalogue freshness 4.8 (before 9.2), checks without a
whole answer 3.9 (7.6), requests 6.2 (13.3). The pace is right to within half
a minute in all but one. It cannot foresee that BookMyShow adds versions, and
is too gloomy about a crowd of watches that overlap (25 estimated, 9 measured)
and about a very large catalogue (25 and 36).

## Measured

`BENCHMARK=1 DAYS=1 PYTHONHASHSEED=1 python -m pytest -q -s tests/test_scheduling_benchmark.py`
runs the real worker, sync, gate and adapter for a simulated day against a
synthetic BookMyShow, eighteen scenarios, for this and older revisions. The
results are in the pull request. Offline, not production.

**Where it ends.** Five films at five minutes need 60 of the 72 requests an
hour for their checks alone, more once tickets are found. No order of requests
changes that: fewer watches, fewer dates or longer intervals do.
