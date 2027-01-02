# Running the engine

## Every day

Nothing. If something is wrong, one of three things tells you: a mail from the
engine, a mail from the watchdog on GitHub (also when the engine is gone
altogether), or the "Monitoring engine" part of the website.

"Engine online" and "Last valid answer" are two statements. Only the second
means that tickets are being checked.

## After a refusal

HTTP 401, 403, 451 or a block page stops every request at once. No restart, new
version or time that passes starts them again. To go on:

1. Decide whether asking again is all right. A refusal is an answer.
2. Run `stopEngine`, `authoriseCinemaAccess`, then `verifyOneTheatre`: one
   request. Until it is answered the engine asks nothing else, started or not.
3. After `ANSWERED`, run `startEngine`. If it is refused again, leave it.

## Stopping and starting

`stopEngine` removes both triggers and waits for a run that is under way, which
sends no further request or mail. Nothing starts the engine again but
`startEngine`: no call from the website, no trigger, no new version. It also
writes the stop into the engine's record, so the watchdog knows that it is meant.
If the log says `FIX`, Firestore did not hear of it: run `stopEngine` once more.

`startEngine` goes on with the running monitors, and with the catalogue only if
`startCatalogue` was run. `stopCatalogue` switches that off and keeps what was
read. An alert found before the stop is mailed if the engine is started again
within three hours. `checkSetup` says at any time what is switched on, and only reads.

## The watchdog

It runs on GitHub and reads one document, `engine_status/main`, every 15 minutes
**while a monitor is active**. Its schedule says every 15 minutes always, but
GitHub starts a schedule of this repository only about every six hours (60 runs
of December 2026: 5.9 hours in the middle, 12.3 at worst). So a run that finds a
monitor stays for five and a half hours and then starts its successor, and the
website starts one when a monitor begins. Without an active monitor a run ends at
once, and a dead engine is noticed at GitHub's next start, hours later; nothing is
missed by then, because nothing was being watched. The engine writes it every two or three minutes: its
heartbeat, its last valid check, each theatre-date, its quota, and since when and
why it is not well. A run that fails writes it too.

| It warns when | After |
| --- | --- |
| the heartbeat is old: triggers gone, runs killed, or the engine cannot reach Firestore | 20 minutes |
| runs fail | 10 minutes |
| a theatre-date has no valid answer | 45 minutes, or three turns of its interval |
| Google's runtime, request or email quota is used up | at once |
| BookMyShow refused and the engine's own email about it did not go out | at once |
| Firestore cannot be read from GitHub either | two looks in a row |

To each of these comes the time until its next look. It stays quiet when the
engine was never started or was stopped, when it waits for your permission, when
BookMyShow refused and the engine told you, and when every monitor is paused or
over. A pause BookMyShow asks for counts as missing answers once it is long.

One outage gives one warning, whatever else goes wrong meanwhile, and one mail
when it is over: after a valid check, seen twice. Stopping the engine during an
outage ends it without a mail. A mail that Gmail refused is tried again. One
that may or may not have gone out is not.

What it remembers is in one GitHub issue, "TicketRadar engine watchdog state
(managed)". Leave it alone; it holds a kind and times, no film and no account. If
it was damaged, delete it: the watchdog begins anew.

The website can start it only if it has a GitHub token with "Actions: read and
write" in its secrets (`GH_TOKEN`, as the older worker's "check now" needed).
Without one GitHub's next start takes over.

A run that stays keeps one of GitHub's machines waiting, free of charge for a
public repository. If you would rather not, set `ENGINE_WATCHDOG` to `light`: each
run then looks once, as often as GitHub starts one.

What it cannot do: if GitHub itself is down, nobody tells you. In a public repository GitHub switches a schedule off after 60
days without a commit, and mails you about it: switch it on again under Actions.

## When something is wrong

| What you see | What it means | What to do |
| --- | --- | --- |
| Engine offline | no run for 10 minutes | Apps Script, Executions: read the error. Run `startEngine` |
| Settings unreachable | Firestore cannot be read | wait; if it stays, run `checkSetup` |
| Paused for today's quota | 97 % of a Google limit used | it goes on by itself; stop other scripts of the account |
| EVERY n MIN · DAILY … BUDGET | slowed down to stay within the day | fewer dates, or longer intervals elsewhere |
| Answer cannot be read | BookMyShow changed its layout | nothing is reported as sold out; the parser needs a change |
| Not supported | the theatre's company code is not known | Settings, Monitoring engine, add it from the theatre's own booking page |
| Email not confirmed | a run ended while sending | look in the inbox; one marked repeat has been sent |

## Tuning

`CONFIG` is a script property with a JSON object, for example
`{"highWindowMin": 180, "targetRuntimeSec": 4000}`. Names and defaults are
in `engine/deploy/Code.js` under `DEFAULTS`. Unknown names and wrong types
are ignored, and nothing goes above Google's own limits.

## Two trade-offs, on purpose

- **Possible repeat.** A run that ends between handing a mail to Google and
  writing that down leaves it open whether the mail went out. It is sent once
  more, marked `[Possible repeat]`. A second doubt is left as "uncertain" and
  told to you. A repeat costs little; a missed show does not come back.
- **Firestore away.** For ten minutes the last known settings still count, and
  an alert is sent once and written down in the script. After that nothing is
  asked and nothing is sent, because who paused what can no longer be known.

## Changing the engine

Edit `engine/src`, then:

```bash
python tools/build_engine.py
```

```bash
engine/run_tests.sh
```

Paste `engine/deploy/Code.js` and deploy a new version of the web app.
