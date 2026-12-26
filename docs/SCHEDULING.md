# Who gets the next request

18 requests in ten minutes, 36 in thirty, one at a time, for everybody
together. This is how they are shared out. Nothing here can allow a request:
the gate decides that (`monitor/ratelimit.py`).

## In this order

1. **Checks of the watches.** The event that holds the watched screen, on the
   dates watched, at the watch's own interval. Who is most overdue by its own
   interval goes first, so nobody is overtaken for ever.
2. **A film's other events, when their last read stops counting.** Without
   them a check may say what it found, but not "not available".
3. **The catalogue's sync.** It has a *turn* of at most 20 minutes, once per
   worker run while something is due. It waits for room instead of giving up.
4. **Reads that can wait:** other events before their time, at most every ten
   minutes. They step aside while the sync has its turn.

The first two requests of a turn come before number 2, so that the catalogue
never goes blank.

A read of a film's other events counts for an hour. When the running watches
need more than there is room for, for up to 90 minutes; the page says how
often they are read. They are read again 25 to 30 minutes before that ends.

## One answer for everybody (`monitor/handoff.py`)

| Asked for | Used again by | For |
| --- | --- | --- |
| An event on a date, for one watch | other watches of the film, in the same tick | 2 minutes |
| The same | the sync, and the pages once a run | 3 hours at most, always with the time it was read |
| The city's list of films, for the watches | the sync | 10 minutes |

Only whole, valid answers. What failed is asked for again.

## Measured

`BENCHMARK=1 DAYS=1 PYTHONHASHSEED=1 python -m pytest -q -s tests/test_scheduling_benchmark.py`
runs the real worker, sync, gate and adapter for a simulated day against a
synthetic BookMyShow; before is commit `78ecb8e`. Offline, not production.
"Fresh": showtime reads in the pages' file that are at most 30 hours old, over
the second half of the day.

| Running watches | Fresh before | now | Checks without a full answer, before | now |
| --- | --- | --- | --- | --- |
| None | 82 % | 83 % | – | – |
| One small film | 80 % | 84 % | 0 of 288 | 0 |
| One large film, 7 events | 35 % | 86 % | 0 of 288 | 0 |
| One large film, three dates | 31 % | 62 % | 6 of 288 | 7 |
| Three watches of one film, dates in common | 0 % | 86 % | 337 of 863 | 32 |
| Three films | 33 % | 81 % | 0 of 864 | 0 |
| Four watches of two people | 33 % | 67 % | 0 of 1,152 | 11 |
| Five films | 3 % | 21 % | 240 of 1,439 | 110 |
| Five films at 2, 5, 5, 10 and 10 minutes | 0 % | 6 % | 574 of 1,576 | 467 |
| One large film, 100 films in the city | 8 % | 42 % | 0 of 288 | 0 |

Every watch was looked at within its interval, on average, in all of them.

**Where it ends.** Five films at five minutes need 60 of the 72 requests an
hour for their checks alone. The rest cannot keep ten more events and a whole
catalogue fresh. No order of requests changes that: fewer watches, fewer dates
or longer intervals do.
