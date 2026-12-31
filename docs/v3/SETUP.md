# Setting up the monitoring engine

About twenty minutes, once. Nothing here sends a request to BookMyShow; that is
a separate decision (step 9). Do the steps in order: each one can be checked
before the next.

You need the Google account whose Gmail address the alerts should come from.
Everything runs under that account, without a payment card.

## 1. A service account for the engine

Google Cloud console, with the Firebase project selected: IAM & Admin, Service
Accounts, Create service account.

- Name: `ticketradar-engine`
- Roles: **Cloud Datastore User** and **Firebase Authentication Viewer**. No other.
- Keys, Add key, JSON. A file is downloaded. Its text goes into step 4 and
  nowhere else: not into the repository, a chat or an email. Delete the file
  afterwards.

This is a key of its own. The older worker's key is not used, so either can be
withdrawn without the other.

## 2. Publish the Firestore rules

Firebase console, Firestore Database, Rules. First copy the rules shown there
into a file: that is the way back. Then paste `firestore.rules` from this
branch and publish. The older website and worker keep working with them.

## 3. The Apps Script project

In your prepared project (script.google.com):

1. Replace the text of `Code.gs` with the whole of `engine/deploy/Code.js`.
   There must be no other script file: the older cinema scripts use the same
   names. Keep those in projects of their own, **stopped**: every script of an
   account shares one daily quota.
2. Project Settings, tick "Show appsscript.json manifest file in editor", then
   replace `appsscript.json` with `engine/deploy/appsscript.json`.

## 4. Script properties

Project Settings, Script properties:

| Name | Value | Needed |
| --- | --- | --- |
| `FIREBASE_KEY` | the whole text of the JSON key from step 1 | yes |
| `WAKE_SECRET` | 40 or more random characters, for example from a password manager | yes |
| `HEALTHCHECK_URL` | the ping address from step 5 | yes |
| `ALERT_EMAIL` | where warnings about the engine go. Best an address outside this Google account | no |
| `CONFIG` | a JSON object with other thresholds; see OPERATIONS.md | no |

Anyone who may edit the script can read these. Share the project with nobody.

## 5. The outside alarm

healthchecks.io, Add check: name `TicketRadar engine`, period **5 minutes**,
grace **15 minutes**, and an email or phone integration. Copy its ping address
(`https://hc-ping.com/…`) into `HEALTHCHECK_URL`.

## 6. Check the settings

In the editor choose `checkSetup`, Run, and allow what Google asks for. Google
says the app is not verified: it is your own script, so go on through
"Advanced". The log lists every point as `OK` or `FIX`, with what to do. It
sends one test email: look in the inbox.

## 7. The website's address for it

Deploy, New deployment, Web app. Execute as **Me**, access **Anyone**. Copy the
address that ends in `/exec`. Without the secret a call to it does nothing.

In Streamlit, app settings, Secrets, add:

```toml
[engine]
enabled = true
url = "https://script.google.com/macros/s/…/exec"
secret = "the same text as WAKE_SECRET"
```

Taking `enabled` out again gives the website exactly as it was.

After a later change of the script: Deploy, **Manage deployments**, edit, New
version. A new deployment would have another address.

## 8. Start it

Run `startEngine`. It makes the only two triggers there will ever be. The
website shows "Waiting for the owner": the engine is alive and asks nothing.

## 9. The decision that only you can make

BookMyShow has refused this project on its main site: last on 30 December 2026
at 21:12 UTC, on the public booking page. The engine asks another BookMyShow
address, `cinemas.bookmyshow.com`, which your own scripts used until 27
December. Whether asking there is all right is not a technical question:

- Read BookMyShow's terms on automated access.
- If you decide to go on, run `stopEngine` first. A running engine would begin
  by itself as soon as it may, with your monitors and with the catalogue.
- Run `authoriseCinemaAccess`. It records the time. It covers refusals up to
  then and none after.
- Run `verifyOneTheatre`. It sends **one** request and says what came back.
- Only after `ANSWERED`, run `startEngine`. From then on it checks the running
  monitors, and reads the catalogue of the supported theatres four times a day
  (15 requests each time; `{"catalogueDays":0}` in `CONFIG` turns that off).

If it says `REFUSED`, that is BookMyShow's answer. Everything stops, and it must
not be tried from another account, server or service.

`withdrawCinemaAccess` takes the decision back at any time.

What comes next is in [CUTOVER.md](CUTOVER.md).
