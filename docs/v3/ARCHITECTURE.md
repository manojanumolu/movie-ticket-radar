# TicketRadar V3

```
Browser -- Streamlit -- Firestore -- Apps Script engine -- cinemas.bookmyshow.com
               |              |         |        |
               |              |         |     MailApp
               +-- signed "wake" -------+
                              |
                       GitHub watchdog (reads only) -- Gmail
```

The website saves; the engine finds what is saved, checks, records and mails.
They meet only in Firestore. The signed call merely saves up to a minute.

## A run, once a minute

1. Lock. A run that is under way does this one's work.
2. One query: has any account's revision changed? Only then are monitors read.
3. Expired monitors end. Theatre-dates are grouped: one request serves every
   monitor of a theatre and date.
4. The planner works out the shortest interval that keeps any 24 hours under
   72 minutes and 16,000 requests, and what is due.
5. The gate: refused, waiting, or open. It stays shut until the owner allowed
   requests and one test request was answered. After any doubt one thing is asked
   first; otherwise at most four at once.
6. Answers are read, compared with what was known, and saved in one
   transaction with the event and its outbox record. The same transaction reads
   the monitor: a pause made meanwhile wins.
7. Mail: claimed, sent, marked. Each step is in Firestore before the next.
8. What is left goes to the catalogue. Last, and also after a failed run, the
   engine writes how it is.

## Documents

| Collection | Written by | Holds |
| --- | --- | --- |
| `monitors` | website | as before, plus `engine`, `watch`, `paused_at` |
| `config_rev/{uid}` | website | the server's time of the last change |
| `monitor_state` | engine | as before, plus `engine` and its memory |
| `history` | both | as before |
| `engine_events`, `engine_outbox` | engine | what was found, and its mail |
| `engine_status/main` | engine | heartbeat, last valid answer, failures and since when, theatre-dates, quota. The watchdog reads it |
| `engine_catalogue` | engine | what the supported theatres show, one document per theatre and day; `films` remembers them after the day is deleted |
| `engine_venues` | administrator | theatres added |
| `engine_runtime` | engine | lease and recorded refusal; closed to everybody |

Script properties hold the last good plan, the usage of 24 hours, the gate and
a journal for when Firestore is away. CacheService holds only copies.

## The catalogue, from a cinema to the picker

1. Four times a day, or when the administrator asks, the engine reads each
   theatre for today and the four days after it, one or two a minute, behind the
   ticket checks. An answer a monitor got in the last half hour is used again.
2. A theatre's day replaces that day's document, and only if it changed. A failed
   or unreadable answer replaces nothing; one empty answer does not empty a day
   that had films.
3. Every page load reads the engine's status anyway. Its slot, state and count
   are the catalogue's revision: when they change, the website reads the about
   twenty documents once, for everybody.
4. `monitor/engine_catalogue.py` lays them over the repository's older catalogue:
   known films keep poster and versions and get dates and formats, unknown ones
   are added, days that are over are left out.
5. `ui/catalogue_view.py` sorts them: now showing and upcoming only by what the
   engine read, saved by what was known before.

## What it cannot know

- Rows, seats or how many are left: the answer speaks of categories.
- Anything between two checks.
- Whether a mail reached the inbox: "accepted" is Google's word for having
  taken it.
- Theatres without a known company code: 94 of the 97 in the catalogue.
- Films that are not on sale yet, posters and release dates.

## Growing

The limit is Google's 90 minutes a day. In simulation with assumed latencies,
about five theatre-dates fit at two minutes and ten at five minutes; more are slowed
down openly (UPGRADE_3_2.md, "How the pace is chosen now"). The Cloud Run candidate (`worker_candidate/`) stays for more capacity.
It needs a billing account, and it is no way round a refusal.
