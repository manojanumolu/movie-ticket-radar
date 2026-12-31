# Running the engine

## Every day

Nothing. If something is wrong, one of three things tells you: a mail from
TicketRadar about the engine, healthchecks.io (also when the engine is gone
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
`startEngine`: no call from the website, no trigger, no new version. Pause the
check at healthchecks.io too, or it will report the silence.

`startEngine` goes on with the running monitors, and with the catalogue only if
`startCatalogue` was run. `stopCatalogue` switches that off and keeps what was
read. An alert found before the stop is mailed if the engine is started again
within three hours. `checkSetup` says at any time what is switched on, and only reads.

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
