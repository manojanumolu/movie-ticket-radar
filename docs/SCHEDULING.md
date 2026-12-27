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
   room for. A version nobody has read yet, or that is overdue by a tenth, gets
   one request of the check even when nothing is to spare.
3. **The catalogue's sync**, in a turn of at most 20 minutes per worker run, with
   at most 9 requests in ten minutes and 12 in thirty beside watches.
   Its first two requests come before number 2. One that ended only for want
   of room goes on in the next run.
4. **Reads that can wait**: other versions again, at most every ten minutes.

**When a screen is listed under two versions**, both are read at every check.
Under load only the one with tickets on sale is, and the other in its turn:
with five films the second one took the last request, and no check of any film
was whole again.

**When more is watched than there is room for** (`reads.spacing`), watches
faster than five minutes give way first: just so much, and never beyond five
minutes, that everybody gets whole answers. If the checks still leave no room
to read the other versions while a read counts, every interval is stretched by
the same factor, up to four times, and the films take turns at an even pace
(`reads.turns`). The set intervals stay as they are and come back when there
is room; the card says what each watch gets.

**A version that does not answer** does not end the check: the others are
still asked. After two in a row without an answer the rest waits for another
check.

## New versions

Only the city's list of films shows a version BookMyShow has just opened.
While a watched screen is not found it is listed at every check, or every
quarter of an hour, by how much is watched (`reads.list_every`). It is listed
every half hour at the latest, also when tickets were found already, for a
later version may be the better one. One request serves all watches and the
sync. A new version is read by the next check with room for one more request.

## Dates

Every answer carries that version's own list of dates on sale. A watched date
the list leaves out needs no request of its own: with three dates of a film
not released yet one request answers for all three. Which date is asked
changes every five minutes. A date that appears on the list is asked for in
the same check.

## One answer for everybody (`monitor/handoff.py`)

| Asked for | Used again by | For |
| --- | --- | --- |
| An event on a date, for one watch | other watches of the film, in the same tick | 2 minutes |
| The same | the sync, once it would have to ask itself | 3 hours, with the time it was read |
| A version's list of dates | the version's other dates, in the same check | 2 minutes |
| An answer for another day (it says which) | the catalogue, once that part is due | as above |
| The city's list of films | the sync, and the watches | an hour; for a watch, half its own limit |

## What an answer is worth (`monitor/evidence.py`)

| State | Said when |
| --- | --- |
| live | BookMyShow answered for this screen at the last check |
| empty | every known version of the film answered at that check, none lists the screen, and the list of versions is at most 20 minutes old |
| cached | the version that should hold it was read, others earlier, or the list of versions is older: "not seen as of …, versions listed at …, a newer one may exist" |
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
- one HTTP 404 (it takes two);
- a listing that was not read by this very check: no mail is sent for it.

The details page lists every version and date with the time it was read, "not
on sale yet" or "not read yet", and says when BookMyShow's list of versions was
made. It also says what the last check read: so many listings read, so many known
from earlier checks, so many not read; and the interval really kept beside the
one that was set.

## The estimate (`monitor/capacity.py`)

No formula: the next hours are played through with the worker's own functions,
three times: as things are, with tickets found, and with new versions opening.
It gives the pace of each watch's checks, how many are answered only in part,
how long a whole answer may take, how soon tickets and new versions are
noticed, and how much of the catalogue stays up to date.

## What may be saved (`monitor/admission.py`)

Every new watch, every finished one that is started again and every other
interval is estimated together with the account's running watches before it is
saved. Nothing of it asks BookMyShow for anything.

What the catalogue would get is told and decides nothing: no watch is refused, or
asked about, for its sake.

| What a supported watch can count on | Beyond this it is refused |
| --- | --- |
| checked within a tenth of its interval | checked less than half as often as set, and not every ten minutes |
| at most 10 in 100 checks answered only in part | more than 50 in 100 |
| never more than an hour without a whole answer (two intervals, for slow ones) | three hours |
| a version BookMyShow adds is read within 45 minutes | |

- **Supported**: all of it holds for every watch, with the estimate's known
  error taken against it (5 more partial checks in 100, a wait half as long
  again, 15 minutes), and holds as well once all the
  dates watched are on sale. A date not on sale yet costs next to nothing.
- **Degraded**: anything between, a running watch that would get noticeably
  less, or nothing known. Saved after the person ticked that they understand
  exactly this outcome. The history says so.
- **Unsupported**: refused by the plain numbers. The page offers a longer
  interval, fewer dates or fewer formats, each tried out first.

An edit that asks for less is never refused, and stopping or extending a
running watch asks nothing. No watch is changed for another.

A decision holds for the watches it was made for (`admission.fingerprint`).
The store compares them when it writes (`state.save_admitted`), and looks
again afterwards: of two saved at the same moment at most one stays. In a
deployment the store starts no person's monitor any other way
(`state._assert_admitted`), and the maintenance tool resumes one only when it
is supported.

**What it cannot know.** Outages, and versions BookMyShow adds later: My
Monitors judges everything that runs again at each visit and says when it no
longer fits. "Supported" therefore means: as long as BookMyShow answers as
usual, the worker runs and a film keeps about the versions it has now. The
page says so before saving. Another account's watches: the worker leaves with
each check the number of requests an hour that others take
(`MonitorState.beside`), so an account with nothing running lately is judged
as if it were alone; the section below catches that. Overload is estimated too
gloomily rather than too kindly.

## Room for everybody (`monitor/reservations.py`)

No account may see another's watches, so none can decide for all. The worker
sees them all, and decides again before a watch is checked at all.

- What runs has a reservation, in one document only the worker can reach
  (`worker_runtime/monitor_reservations`), written in a transaction. When
  another worker wrote in between, it is decided again; after three times, or
  when the document cannot be read, written or understood, nobody new is let
  in, and what runs goes on.
- A new watch, one started again, and one that wants a shorter interval are
  played through beside all reservations, the longest waiting first. They
  wait when all together would be *unsupported*, or when a watch of another
  account that is served as declared no longer would be. One that adds no
  request (all it reads is read as often already) never waits.
- One that waits is not requested. Its card says "WAITING FOR ROOM" and that
  it starts by itself. Not whose watches take the room. It is looked at again
  when a watch comes, goes or changes, and every ten minutes. A watch that
  wants a shorter interval is checked at its former one meanwhile. The
  setting it was saved with is never changed.
- A reservation ends with its watch, whichever way that ended. Nothing has to
  be given back.
- What ran before there were reservations keeps its place, also after a long
  pause, even if it is too much together.
- Watchdog and supervisor do not count a waiting watch as overdue while the
  worker says at least every 25 minutes that it waits. After that they do.

**Consequences.** "Saved" is not "running": the last word is the worker's, a
minute or two later. A large watch can wait while smaller, later ones start.
There is no time limit on waiting, and no mail about it.

## Measured

`BENCHMARK=1 DAYS=1 PYTHONHASHSEED=1 python -m pytest -q -s tests/test_scheduling_benchmark.py`
runs the real worker, sync, gate and adapter for a simulated day against a
synthetic BookMyShow, eighteen scenarios, for this and older revisions. The
results are in the pull request. Offline, not production.
`tests/test_admission_benchmark.py` holds each decision against what the same
simulated worker then delivers.
`SEED` draws other moments and versions for the tickets that go on sale.

**Where it ends.** Five films at five minutes need 60 of the 72 requests an
hour for their checks alone, more once tickets are found. No order of requests
changes that: fewer watches, fewer dates or longer intervals do.
