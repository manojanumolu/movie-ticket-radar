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
  (never less than 20 minutes), unless a BookMyShow pause explains it (see
  "A BookMyShow pause is not an outage" below).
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

### A BookMyShow pause is not an outage

After an HTTP 429 the shared request gate holds every BookMyShow request
until the pause in `worker_runtime/bookmyshow_cooldown` ends — honouring a
`Retry-After` of up to a year. After a refusal (HTTP 401, 403, 451, a bot-check
page, or a request whose answer nobody recorded) the hold has
no end until the owner lifts it. No check can run meanwhile, so check times
stop moving. The watchdog and the supervisor (`monitor/supervisor.py`)
therefore read that one document, only when a monitor already looks stale or
overdue (a healthy run reads nothing extra), and treat a monitor as **paused
by BookMyShow**, not stale, only when all of these hold:

* a worker run is `in_progress` (GitHub's run list);
* the document is readable and consistent with what the gate writes after
  a 429: `open`, `strikes` at least 1, `pause_s` between 60 seconds and a
  year (plus two minutes of clock skew), a `last_429_at` not in the future
  (same skew), and an `until` after `last_429_at` and no later than
  `pause_s` after it. A parseable record that breaks any of these — for
  example a missing `strikes` or `pause_s`, which read as 0 — is treated as
  no pause and logged as inconsistent;
* the monitor was not already stale when the 429 arrived — a gap that began
  before the pause is not BookMyShow's doing;
* the pause is still in force, or ended less than the monitor's ordinary
  limit ago (the same `max(20 min, 3 × interval)`), giving the recovered
  worker time for a first check.

Anything else keeps the ordinary behaviour: no running worker (the supervisor
dispatches a recovery, but only after GitHub has said that the monitor
workflow is active; when it is switched off the supervisor starts nothing and
says so once, in the outage notice; three runs in an hour that failed, or
ended well within ten minutes without a check, count as a loop and get no
further dispatch; the watchdog sends its outage email), a
missing, corrupt, unreadable or implausible document, a pause that ended
longer ago than the grace, an unreadable monitor record. Neither job writes to
Firestore or contacts BookMyShow.

What you see during a pause:

* The watchdog sends nothing and logs a `::notice::` with the count of paused
  monitors and when the pause ends.
* The supervisor ends at once with verdict `paused` (a successful run)
  instead of waiting out its 15-minute window, and announces the pause once
  per 429: an issue titled `TicketRadar notice: BookMyShow has paused checks
  (HTTP 429 rate limit)`, created by `github-actions[bot]`, whose body names
  the 429's time in a hidden marker, plus one email (`TicketRadar: BookMyShow
  has paused checks until <time> IST`) to the operator and the ALLU watch's
  address. Later runs during the same pause find the marker and send
  nothing; a new 429 updates the same issue and sends one more email. If
  GitHub cannot record the notice, no email is sent (it could not be
  deduplicated), and none when the open issues cannot be listed with
  certainty (an unexpected answer, or more than 500 open issues). The notice
  says ticket availability is unknown — never that there are no tickets.
* The notice closes, without another email, only with evidence: a run
  finds a successful check recorded after the 429 the notice names ("checks
  are running again"), or finds no running monitor left — stopped, expired
  or past its end time — in which case the closing comment says so and that
  checks did not resume. A healthy-looking snapshot whose checks all predate
  the 429 leaves it open.
* Delivery is at most once, not exactly once: the notice is recorded before
  the email, so an email SMTP refuses or loses is not retried (the run logs
  it). The supervisor's single concurrency group keeps two runs from both
  creating a notice. Closing the notice by hand during a pause makes the
  next run open a new one with one more email.
* A pause that has just ended within the grace gives verdict `paused` without
  a new notice. If monitors are still unchecked after the grace, the ordinary
  outage issue and emails follow.

Cost: one extra document read per watchdog or supervisor run that finds
stale monitors with a worker running; at most one per five minutes while a
supervisor keeps polling without an explaining pause.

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
between "sending" and "confirmed". Every send is a numbered **attempt**
(`outage_attempt` / `recovery_attempt` in the issue's JSON block). An attempt
whose outcome is unknown is recorded `"uncertain"` — by the run that saw the
ambiguous SMTP answer, or by the next run when one stopped mid-send — and is
never resent on its own: each run fails with `email attempt <n> acceptance is
uncertain` until you decide.

**Recommended: reconcile by comment.**

1. Wait until the issue's JSON block shows the email as `"uncertain"` (not
   `"sending"`), and note its attempt number and its retry token
   (`outage_token` / `recovery_token`).
2. Search the operator mailbox, spam included, for the subject
   `TicketRadar monitoring is interrupted` (outage) or
   `TicketRadar monitoring is checking again` (recovery).
3. Add a comment to the state issue with exactly one line:

       watchdog-reconcile <code> <outage|recovery> <attempt> confirmed
       watchdog-reconcile <code> <outage|recovery> <attempt> pending <token>

   `<code>` is the first 8 characters of `"salt"`; `<attempt>` and `<token>`
   are the values from step 1. `confirmed`: the email arrived, nothing is
   sent again. `pending <token>`: it did not; the next run sends it once, as a
   new attempt.
4. The next run applies it, logs `reconciliation comment <id>: …`, and records
   the comment as read (`seen_comment`). Each comment is applied once.

Rules, all enforced by the watchdog:

* Only comments by the repository owner, members and collaborators count;
  bots never do. A command naming another episode's code is ignored.
* A command applies only to the attempt it names. It is never carried over to
  a later attempt, and replaying an old one does nothing.
* `confirmed` is accepted for the current attempt in any unconfirmed state.
* `pending` is accepted only for an attempt already recorded `"uncertain"`,
  only from a comment newer than the attempt's `*_mark` (the newest comment
  id when the uncertainty was recorded), and only if it quotes the attempt's
  retry token. The token is a fresh random value written in the same issue
  update that records `"uncertain"`, so no comment can quote it before that
  record is durable: a `pending` posted while the email was being sent, or
  while the uncertainty was still being written, can never authorise a
  resend. A token works once; a later uncertain attempt gets a new one.
* The watchdog never overwrites a comment. A comment that arrives while a run
  is working stops that run before its next write or send (an unsent attempt
  is put back as it was), and the following run applies it. The record of an
  SMTP outcome the run has just observed (accepted, refused, uncertain) is
  always written, because it is the newest fact.

**Fallback: edit the body, only with the workflow paused.**

1. Actions → Monitor watchdog → ⋯ → **Disable workflow**.
2. Wait until no Monitor watchdog run is queued or in progress (Actions tab,
   filter by the workflow).
3. Edit the issue and change only the `"outage"` or `"recovery"` value inside
   the `<!-- ticketradar-watchdog:v1 … -->` block (`"confirmed"` or
   `"pending"` as above; leave the attempt and mark numbers alone). Keep the
   JSON valid.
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
be too late for that one email; it is applied by the next run. SMTP itself
offers no idempotency key: if the outcome record cannot be written after SMTP
accepted a message, the attempt stays `"sending"` and is recorded
`"uncertain"` next run — never resent without a new `pending` for it.

If an affected monitor disappears from the ACTIVE list, the watchdog reads
every monitor's status once: `STOPPED`, `EXPIRED` or a deleted record may end
the episode; any other status (or a status it cannot read) keeps it open,
neither recovered nor ended.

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
