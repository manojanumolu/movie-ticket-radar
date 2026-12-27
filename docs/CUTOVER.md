# Starting the live workflows, and stopping them

There is no switch in the code. What runs is decided on GitHub (Actions → the
workflow → Enable or Disable). What stops requests is BookMyShow's own answer.

## Start

1. **Catalogue sync**: enable the workflow, then "Run workflow" from `main` with
   all fields empty. Its schedule (01, 07, 13, 19 UTC) works from then on.
2. The log ends with a table. It is a full sync only if "Overall completion"
   says 100 % and the run is green. A red run names what is missing and why.
   What was read is kept, and the next run goes on with it.
3. **BookMyShow monitor**: enable the workflow. Its schedule starts it, or start
   it by hand from `main`. It checks every running monitor at its own interval
   and mails real alerts.
4. "Resolve movie" and "BookMyShow diagnose" are needed only by hand.

"Monitor supervisor" and "Monitor watchdog" look after the monitor. While
monitors are saved as running and "BookMyShow monitor" is disabled, they start
nothing, and tell the owner once by mail and in a GitHub issue that nothing is
checked.

## What to expect

A full sync is about 140 to 200 requests, one to two seconds apart. A check of a
monitor is one request for each version of the film on each watched date. In
December 2026 BookMyShow refused the runner after about 20 close requests, with
a `Retry-After` of a day. In September 2026 a plain client was refused with HTTP
403 in both test runs. Either can happen again.

| BookMyShow answers | The program | Then |
| --- | --- | --- |
| HTTP 429, or 503 with `Retry-After` | sends nothing until that time is over, sync and monitor alike | wait. The sync goes on where it stopped |
| HTTP 401, 403, 451 or a bot-check page | stops for good, in every process | below |
| Three web pages in a row in place of data | stops for good | below |

The refusal is not worked around: no browser's name, no proxy, no solved
challenge, no second way in.

**To go on after a refusal that has no end**, the owner sets
`RESUME_REFUSALS_UNTIL` in `platforms/access.py`, in a reviewed change, to a
moment at or after the refusal and not in the future. One request then tries it.
Never delete or edit the stored record (`worker_runtime/bookmyshow_cooldown`)
instead.

## Stop

Disable the workflow on GitHub. That stops new runs, not one in progress: let it
end or cancel it. Delete no monitors, history, `worker_runtime` documents, runs
or logs.
