# From the older worker to the engine, and back

Nothing below has been done yet. Each stage needs your word, and each can be
undone without losing a monitor, a history line or an account.

## Before

- `main` is at `d476472a`; the older system stays in it and in the backup.
- Stored documents only gain fields. The older worker skips the engine's
  monitors, so both can stand side by side.
- Export Firestore, or at least note the monitors that are running. No stored
  data is migrated, so this is a precaution.

## Stages

1. **Install and check** the engine: SETUP.md, part A. Nothing in production
   changes.
2. **One request**: SETUP.md, part B. Stop here unless it says `ANSWERED`.
3. **Rules, merge, website, start, watchdog**: SETUP.md, part C. Look at Home, My
   Monitors and Settings after the merge and before switching the website over.
4. **One monitor for 24 hours**: one theatre, one date with tickets on sale,
   five minutes. Pass when the first check is under 30 seconds after Start (90
   if the direct call fails), the mail is in the inbox, and the website's
   runtime for 24 hours is under 72 minutes. Then run `startCatalogue`.
5. **48 hours, then seven days**, with your usual monitors. Pass: 99 % of the
   checks valid apart from outages of BookMyShow, no repeat that is not marked,
   nothing missed that you saw yourself.
6. **Switch the older worker off**: GitHub, Actions, disable "BookMyShow
   monitor", "Monitor supervisor", "Monitor watchdog" and "Catalogue sync". Keep
   "Engine watchdog".
   Before that, move its running monitors ("Move to the new engine" on the card)
   or stop them. Do not run both for the same monitor; the website does not
   offer it.

Measure stage 4 yourself: how long Google really counts for a run cannot be
known from the simulation.

## Back

- **At once:** run `stopEngine`. No request, no mail. The watchdog stays quiet; to
  switch it off, delete the repository variable `ENGINE_WATCHDOG`.
- **The website as before:** take `[engine] enabled` out of Streamlit's secrets.
- **The older worker:** enable its workflows again. It still respects the
  recorded refusal, so it checks nothing until you change that.
- **The code:** revert the merge commit on `main`.
- **The rules:** publish the copy from SETUP.md, step 6. Do this last; the
  newer rules also fit the older website.

Monitors made for the engine show as stopped or are not checked by the older
version. Make them again there if you go back for good.
