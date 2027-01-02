# From 3.1 to 3.2

Nothing in Firestore, its rules, Streamlit's secrets, the script properties, the
triggers, the manifest or the GitHub variables changes, and no data is migrated.
The two halves work in either order and apart.

| | Website and watchdog | Apps Script engine |
| --- | --- | --- |
| What | both intervals with the reason, diagnostics, the Explorer's filters, cards for films without a poster, screen names, a watchdog that starts more reliably | the chosen interval is kept, auditorium in every mail, which show is on which screen |
| How | merge the pull request | paste one file, publish a new version |
| Without the other | the page says "Requested 2, current 12" as it is, and the diagnostics have fewer rows; in the Explorer a film on several screens names them together | everything new is stored beside what was there; the 3.1 website does not notice |

## The steps

1. Merge. Streamlit takes the new code by itself.
2. At a moment when nothing is urgent, open the project at script.google.com. In
   `Code.gs` select everything and paste
   [`engine/deploy/Code.js`](../../engine/deploy/Code.js). Save.
3. Deploy, **Manage deployments**, the pencil, Version: **New version**, Deploy.
   The address stays the same. A *new deployment* would have another address:
   don't make one.

The minute's trigger runs the saved file from the next minute on, before step 3;
only "check now" and the first check of a new monitor still go through the
published version until then. Both versions read and write the same records, so the
minutes between the steps are harmless: tests paste 3.2 over 3.1 in the middle of
a watch, and back. Don't run `startEngine`. Settings, "Engine diagnostics" shows 3.2.0
within three minutes.

**Back.** Website: revert the merge commit. Engine: the same steps with
[the 3.1 file](https://github.com/manojanumolu/movie-ticket-radar/blob/0f501de9648520e7bd02cf4e622c0c93141c2a21/engine/deploy/Code.js).
What 3.2 measured is kept under a name of its own (`pace`), which 3.1 ignores.

## Why two minutes became twelve

On 2 January 2027 at 1:01 AM a monitor for AMB and Prasads, every two minutes, one
date, found tickets, sent two mails and was then checked every twelve minutes.
`engine/test/schedule.test.js` runs the installed 3.1.0 code through that night: with
Firestore answering in 0.5 to 0.7 seconds it does the same, two minutes at the
first check and twelve within three minutes, with "2 checks" and two mails. It
was the real pace, not the display. Three things add up:

1. **The ladder.** To fit the day, 3.1 slowed ordinary hours first, down to twelve
   minutes, before it touched the one-minute checks before a show. A film with
   shows from 9:30 AM to 11:05 PM is "before a show" from 5:30 AM on. Slowing down the
   few hours of that night saved nearly nothing, so the ladder ran through.
2. **The first run.** One slow run, with two mails in it, was taken for the lasting
   price of every theatre and date: 0.05 seconds became 0.57 or more.
3. **Two theatres counted as two runs**, though one run asks both.

Any one of the first two put right keeps two minutes at those speeds; slower ones
need all three. That tickets were found has no part in it beyond the mails' time.
What is not known: how fast Google really answered that night. Engine 3.1 does not
store it; 3.2 does, and the diagnostics show it.

## How the pace is chosen now

- What a run costs is measured in parts: a minute with nothing due, a look at the
  settings, a check, and each theatre and date in it. Mails, rounds of the catalogue,
  the ten-minute record and the first check after a call are counted as used, not as
  the price of a check. One run counts for at most twice what was expected.
- The next 24 hours are laid out hour by hour, until each show and monitor ends. Of all
  pairs of intervals that stay under 72 minutes and 16,000 requests, the least
  harmful is taken. The chosen interval counts most; the minute before a show is an
  extra and gives way first; once chosen intervals do not fit, hours before a show
  are slowed down last. Before one is more than doubled, a tenth of the reserve
  above the target is used.
- It speeds up again by itself, once there is four percent of room.
- A minute in which nothing is due ends without calling Firestore. The settings are
  read before every request and at least every three minutes. The heartbeat is as old.
  So a monitor whose call from the website was lost begins within three minutes, not one.
- The brake at 97 percent of Google's own limits is separate, and as it was.
