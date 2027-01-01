# Setting up the monitoring engine

Three parts. **Part A** can be done today: it changes neither the website nor
the Firestore rules nor any Firestore document, and asks BookMyShow nothing. Part B
is your decision and one request. Part C touches production and comes last.

Do the steps in order; each can be checked before the next. You need the Google
account whose Gmail address the alerts should come from. No payment card.

# Part A: install and check

## 1. A service account for the engine

[Google Cloud console](https://console.cloud.google.com/iam-admin/serviceaccounts),
with the Firebase project selected at the top: Create service account.

- Name: `ticketradar-engine`
- Roles: **Cloud Datastore User** and **Firebase Authentication Viewer**. No other.
- Open it, Keys, Add key, Create new key, JSON. A file is downloaded. Its text
  goes into step 3 and nowhere else: not into the repository, a chat or an
  email. Delete the file afterwards.

This is a key of its own. The older worker's key is not used or changed, so
either can be withdrawn without the other.

## 2. The Apps Script project

In your prepared project (script.google.com):

1. Replace the text of `Code.gs` with the whole of `engine/deploy/Code.js`.
   There must be no other script file: the older cinema scripts use the same
   names. Keep those in projects of their own, **stopped**: every script of an
   account shares one daily quota.
2. Project Settings, tick "Show appsscript.json manifest file in editor", then
   replace `appsscript.json` with `engine/deploy/appsscript.json`.
3. Save both.

## 3. Script properties

Project Settings, Script properties. Two are needed, the others only to change
a default:

| Name | Value | Needed |
| --- | --- | --- |
| `FIREBASE_KEY` | the whole text of the JSON key from step 1 | yes |
| `WAKE_SECRET` | 40 or more random characters, for example from a password manager | yes |
| `ALERT_EMAIL` | where the engine's own warnings go; this Google account's address if empty | no |
| `CONFIG` | a JSON object with other thresholds; see OPERATIONS.md | no |
| `VERIFY_VENUE` | the theatre of the test request; `ALUC` if empty | no |
| `VERIFY_DATE` | its date, as `20270105`; today if empty, tomorrow after 6 PM | no |

Anyone who may edit the script can read these. Share the project with nobody.
The engine keeps its own notes there too; leave those alone.

## 4. Check it

In the editor choose `checkSetup` (the first in the list), Run, and allow what
Google asks for. Google says the app is not verified: it is your own script, so
go on through "Advanced".

The log says `OK` or `FIX` for every point. Compare the project it names with
your Firebase project. It sends one test email: look in the inbox. At the end it
should say that the engine is stopped, that requests are not allowed and that
the catalogue is off.

It starts nothing. It only reads, so it creates, changes or deletes no Firestore
document; the script refuses it anything else. For that reason it cannot say
whether the key may also *save*: part B finds that out. A service account is not
subject to the Firestore rules, so the check works the same before and after
step 6.

**Stop here** until all points are `OK`.

# Part B: one request

## 5. The decision that only you can make

BookMyShow has refused this project on its main site: last on 30 December 2026
at 21:12 UTC, on the public booking page. The engine asks another BookMyShow
address, `cinemas.bookmyshow.com`, which your own scripts used until 27
December. Whether asking there is all right is not a technical question. Read
BookMyShow's terms on automated access first.

If you decide to go on:

1. Run `authoriseCinemaAccess`. It records the time. It covers refusals up to
   then and none after. Nothing is asked yet.
2. Run `verifyOneTheatre`. It first saves one record of its own in Firestore,
   `engine_runtime/lease`, which no other part of TicketRadar uses. That is the
   check of the right to save: without it, it says so and sends nothing. Then it
   sends **one** request to BookMyShow and says what came back. A refusal is
   also recorded, in `engine_runtime/gate`.

- `ANSWERED`: the way is open for step 9. Nothing starts by itself.
- `ANSWERED, WITHOUT SHOWS`: opens nothing. Set `VERIFY_DATE` to a day with
  shows and run it once more.
- `REFUSED`: that is BookMyShow's answer. Everything stops, and it must not be
  tried from another account, server or service.

Neither monitors nor the catalogue can start in this part, whatever is run in
whichever order: the engine asks nothing before the test request is answered,
the test request is not sent while the engine is started, and the catalogue is
off until `startCatalogue`. `withdrawCinemaAccess` takes the decision back at
any time.

# Part C: production

Only when the pull request is approved. See [CUTOVER.md](CUTOVER.md).

## 6. Publish the Firestore rules

Firebase console, Firestore Database, Rules. First copy the rules shown there
into a file: that is the way back. Then paste `firestore.rules` and publish.
The older website and worker keep working with them.

## 7. The website's address for the engine

Apps Script, Deploy, New deployment, Web app. Execute as **Me**, access
**Anyone**. Copy the address that ends in `/exec`. Without the secret a call to
it does nothing.

After a later change of the script: Deploy, **Manage deployments**, edit, New
version. A new deployment would have another address.

## 8. Merge, then switch the website over

Merge the pull request. The website does what it did. Then add in Streamlit,
app settings, Secrets:

```toml
[engine]
enabled = true
url = "https://script.google.com/macros/s/…/exec"
secret = "the same text as WAKE_SECRET"
```

Taking `enabled` out again gives the website as it was.

## 9. Start it

Run `startEngine`. It makes the only two triggers there will ever be, and says
in the log what it will do. From now on it checks the monitors made for it. The
older worker's are left alone until you move them.

When the monitors have run well for a day, run `startCatalogue`: the supported
theatres are read four times a day, 15 requests each time. From then on the
website is enough: an administrator can ask for a further round there.

## 10. Switch the watchdog on

The engine cannot tell you that it is gone. GitHub does: "Engine watchdog"
(`.github/workflows/engine-watchdog.yml`) reads the engine's record in Firestore
every 15 minutes while a monitor is active, and mails you once when something is wrong and once when
it is right again. It uses the secrets this repository already has
(`FIREBASE_PROJECT_ID`, `FIREBASE_SERVICE_ACCOUNT`, `GMAIL_ADDRESS`,
`GMAIL_APP_PASSWORD`) and never asks BookMyShow anything. After the merge it is
there and **off**.

1. GitHub, Actions, "Engine watchdog", Run workflow, with `dry_run` ticked. The
   log must say `ok`. It sends nothing.
2. Settings, Secrets and variables, Actions, **Variables**, New repository
   variable: name `ENGINE_WATCHDOG`, value `on`.

`light` has it look once each time GitHub starts it, without staying. Any other
value, or none, switches it off.
