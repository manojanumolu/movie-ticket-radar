# Monitor watchdog

`.github/workflows/monitor-watchdog.yml` runs `python -m monitor.watchdog` at
:11 and :41 every hour, in its own concurrency group. It reads the ACTIVE
monitors and the check state of each running one from Firestore (read-only),
never contacts BookMyShow, and emails the operator (the `GMAIL_ADDRESS`
secret) once when running monitors stop being checked and once when they are
checked successfully again.

It depends on GitHub: its schedule (GitHub drops scheduled runs), its runners
and its API. If GitHub Actions itself is down, nothing here can tell you.

## What counts as an outage

* A running monitor whose last check is older than three of its intervals
  (never less than 20 minutes).
* Firestore unreadable by the watchdog for about a minute (the client's own
  retries, then two more full attempts 20 s and 40 s apart). A refused
  credential (HTTP 401/403) is not retried.

Not outages: a check that found no tickets; checks that run but fail at
BookMyShow (the worker's own failure email covers those); stopped, expired or
deleted monitors. An ACTIVE record the watchdog cannot interpret is skipped,
counted in a `::warning::`, and never treated as stopped or recovered: while
an affected monitor's record is unreadable the episode stays open and each run
fails with a warning.

## The state issue

The episode lives in one issue titled
`TicketRadar watchdog notification state (managed)`, created by
`github-actions[bot]` on the first outage. The watchdog finds it by listing
every issue (oldest first) and matching title and author in code.

* Do not close and recreate, delete or retitle it. If two such issues exist,
  every run fails without sending until all but the oldest are retitled.
* Edits are checked: if the body changed while a run was working, that run
  stops without sending and the next run starts from the edited body.
* A body the watchdog cannot parse stops every run (no email) until the JSON
  block is restored.

### Reconciling an uncertain email

SMTP can accept a message and lose the confirmation, and a run can be stopped
between "sending" and "confirmed". The watchdog then records the email as
`"uncertain"` (or leaves `"sending"`), never resends it on its own, and fails
each run with `email acceptance is uncertain` until you decide:

1. Search the operator mailbox, spam included, for the subject
   `TicketRadar monitoring is interrupted` (field `outage`) or
   `TicketRadar monitoring is checking again` (field `recovery`).
2. Edit the issue (… → Edit) and change only that field's value inside the
   `<!-- ticketradar-watchdog:v1 … -->` block:
   * found → `"confirmed"`: nothing is sent again;
   * not found → `"pending"`: the next run sends it once.
3. Save. Leave every other line as it is.

Valid manual transitions are `uncertain`/`sending` → `confirmed` or
`pending`. Setting `pending` when the email did arrive sends a duplicate;
setting `confirmed` when it did not suppresses it. When unsure, prefer
`pending`: a duplicate is better than silence.

## What is public

The repository is public, so the issue and its edit history are too. They
show: that an outage episode happened and when (the `started`/affected times
and every edit's timestamp), whether it was stale checks or Firestore, how
many monitors were affected (one salted hash each), and the delivery state of
each email. They never show monitor IDs, titles, theatres, formats, owners,
emails or provider errors. Private issues do not exist in public
repositories, and every private alternative (Firestore, repository variables)
would need a write credential the watchdog deliberately does not have.

## Rollback

Disable the workflow (Actions → Monitor watchdog → ⋯ → Disable workflow) or
revert the merge. The state issue can be left in place or retitled.
