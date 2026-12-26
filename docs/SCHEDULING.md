# Who gets the next request

18 requests in ten minutes, 36 in thirty, one at a time, for everybody
together. This is how they are shared out. Nothing here can allow a request:
the gate decides that (`monitor/ratelimit.py`).

## In this order

1. **Checks of the watches.** The event that holds the watched screen, on the
   dates watched, at the watch's own interval. Who is most overdue goes first.
   A small check may pass a large one that has no room yet, until that one is
   late by its whole interval.
2. **A film's other events, one by one** (`reads.due_again`), as late as they
   can be read without any running out. A read counts for an hour, and for up
   to 90 minutes when more is watched than there is room for.
3. **The catalogue's sync**, in a turn of at most 20 minutes per worker run.
   It takes room as it comes. Its first two requests come before number 2.
4. **Reads that can wait**: other events, at most every ten minutes.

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
| empty | every version of the film was read at that check, none lists the screen |
| cached | the version that should hold it was read, others earlier: "not seen as of …, other versions read since …" |
| partial, failed | the last check read only part, or got no answer; what is shown is older and says so |
| stale | nothing recent stands behind it |
| unknown | never answered |

Only *empty* is called confirmed. In every simulated day a "not available"
that was wrong at that moment (tickets under a version not read yet) was
*cached*, never *empty*.

## The estimate (`monitor/capacity.py`)

Before a watch is saved the page says what all of them would take, what this
one can expect and who would get less. It changes and refuses nothing. Against
the simulated worker:

| Running watches | Minutes between checks, estimated / measured | Partly answered, % | Catalogue fresh, % |
| --- | --- | --- | --- |
| One large film | 5 / 5 | 0 / 0 | 85 / 85 |
| Three films | 5 / 5 | 0 / 0 | 85 / 80 |
| One film, three dates | 5 / 5 | 0 / 3 | 85 / 64 |
| Five films | 5 / 5 | 6 / 16 | 31 / 21 |
| Five watches at 2, 5 and 10 | 3, 5, 10 / 3, 5, 10 | 3 / 10 | 31 / 33 |
| 100 films in the city | 5 / 5 | 0 / 0 | 62 / 36 |

It knows the pace well. It is too hopeful about partial answers under load
(it does not foresee that found tickets add a second event to read) and about
a large catalogue in its first day.

## Measured

`BENCHMARK=1 DAYS=1 PYTHONHASHSEED=1 python -m pytest -q -s tests/test_scheduling_benchmark.py`
runs the real worker, sync, gate and adapter for a simulated day against a
synthetic BookMyShow, eighteen scenarios, for this and older revisions. The
results are in the pull request. Offline, not production.

**Where it ends.** Five films at five minutes need 60 of the 72 requests an
hour for their checks alone, more once tickets are found. No order of requests
changes that: fewer watches, fewer dates or longer intervals do.
