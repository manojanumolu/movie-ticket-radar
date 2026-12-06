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
deleted monitors. An ACTIVE record the watchdog cannot interpret — including
an expiry, creation or check time that is present but unreadable — is
skipped, counted in a `::warning::`, and never treated as stopped, checked or
recovered: while an affected monitor's record is unreadable the episode stays
open and each run fails with a warning. The worker skips such a record too,
so it is not being checked; the watchdog reports it only in the run log.

If running monitors stop again after a recovery email whose delivery is
uncertain, that is a new episode with a new outage email: the operator may
already believe monitoring recovered.

## The state issue

The episode lives in one issue titled
`TicketRadar watchdog notification state (managed)`, created by
`github-actions[bot]` on the first outage. The watchdog finds it by listing
every issue (oldest first) and matching title and author in code.

* Do not close and recreate, delete or retitle it. If two such issues exist,
  every run fails without sending until all but the oldest are retitled.
* Never edit the issue while the workflow is enabled (see below). Before
  every write and before every email, a run re-reads the body and the
  comments; if either changed since it read them it stops without writing or
  sending, and the next run starts from what is there now.
* A body the watchdog cannot parse stops every run (no email) until the JSON
  block is restored.

### Reconciling an uncertain email

SMTP can accept a message and lose the confirmation, and a run can be stopped
between "sending" and "confirmed". The watchdog then records the email as
`"uncertain"` (or leaves `"sending"`), never resends it on its own, and fails
each run with `email acceptance is uncertain` until you decide.

**Recommended: reconcile by comment (safe at any time).**

1. Search the operator mailbox, spam included, for the subject
   `TicketRadar monitoring is interrupted` (outage) or
   `TicketRadar monitoring is checking again` (recovery).
2. Add a comment to the state issue with exactly one line:

       watchdog-reconcile <code> <outage|recovery> <confirmed|pending>

   `<code>` is the first 8 characters of `"salt"` in the issue's JSON block.
   `confirmed`: the email arrived, nothing is sent again. `pending`: it did
   not, the next run sends it once.
3. The next run applies it, logs `reconciliation comment <id>: …`, and records
   the comment as read (`seen_comment`). Each comment is applied once.

Rules: only comments by the repository owner, members and collaborators are
obeyed (bots never); a command naming another episode's code is ignored;
`pending` is accepted only from `sending`/`uncertain`, never once an email is
`confirmed` (that would send a duplicate); `confirmed` is accepted from any
unconfirmed state. A comment is never overwritten by the watchdog — unlike a
body edit — so a run in flight cannot lose it: if it arrives while a run is
working, that run stops before its next write or send and the following run
applies it. The one exception is the record of an SMTP outcome the run has
just observed (accepted, refused, uncertain): it is always written, because
it is the newest fact, and a comment that arrived during the send is applied
on top of it by the next run — so a `pending` posted while an email was being
accepted can never cause a second email.

**Fallback: edit the body, only with the workflow paused.**

1. Actions → Monitor watchdog → ⋯ → **Disable workflow**.
2. Wait until no Monitor watchdog run is queued or in progress (Actions tab,
   filter by the workflow).
3. Edit the issue and change only the `"outage"` or `"recovery"` value inside
   the `<!-- ticketradar-watchdog:v1 … -->` block (`"confirmed"` or
   `"pending"` as above). Keep the JSON valid.
4. Check the edit: the block must still be valid JSON with the same fields.
5. Actions → Monitor watchdog → **Enable workflow**. Optionally Run workflow
   once and read its log.

### What remains racy

GitHub has no conditional update for issues, so a run's read-then-write is
not atomic. A body edit that lands between a run's final re-read and its
write (well under a second) is overwritten, and an edit that lands between
the final re-read and the SMTP call is not seen before that email is sent.
That is why body edits are only for a paused workflow, and why comments
(which the watchdog never overwrites) are the supported way to reconcile. A
comment arriving in that same sub-second window before an SMTP call can still
be too late for that one email; it is applied by the next run.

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
