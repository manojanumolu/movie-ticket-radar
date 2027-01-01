# From 3.0 to 3.1

Two groups that do not depend on each other. Nothing in Firestore, in the
Firestore rules, in Streamlit's secrets, in the script properties or in the
GitHub variables has to change, and no data is migrated.

| | Group A: website and watchdog | Group B: Apps Script engine |
| --- | --- | --- |
| What | the catalogue as the engine read it, theatres, the dashboard, the Explorer, the watchdog that stays | seat sections of one name told apart in mails, a catalogue round on request, films remembered |
| How | merge the pull request | paste one file, publish a new version |
| Without the other | works: the button "Ask the cinemas for a new round" is then grey, and mails stay as they are | works: the 3.0 website does not notice |

## Group A

Merge. Streamlit takes the new code by itself. Look at Home ("Updated …",
"3 supported cinemas"), at Select movie (Now showing, New, Upcoming, Saved) and
at Settings, where "Engine diagnostics" says what the page read.

**Back:** revert the merge commit. Nothing was written that the older website
does not understand: a film added by its link is a field `added_films` in your
own settings document, which the older website ignores.

## Group B

The engine goes on running while you do this. Triggers, properties, your
permission, the verified state and everything it remembers stay.

1. Open the project at script.google.com. In `Code.gs` select everything and
   paste [`engine/deploy/Code.js`](../../engine/deploy/Code.js). Save. The next
   minute runs the new code.
2. Deploy, **Manage deployments**, the pencil, Version: **New version**, Deploy.
   The address stays the same. A *new deployment* would have another address:
   don't make one.

The manifest has not changed, Google asks for nothing new, and `startEngine` is
**not** run again. Within two minutes Settings, "Engine diagnostics" shows
version 3.1.0.

Nobody is mailed again: a test pastes this file over the installed one in the
middle of a watch, with tickets on sale and with a mail still owed, and back.

**Back:** the same two steps with
[the 3.0 file](https://github.com/manojanumolu/movie-ticket-radar/blob/71a03276869c983d3b11bdc00706c6427b682737/engine/deploy/Code.js).

## Trying AMB and Prasads, on the website only

That their listings were read does not show that an alert for them works. Once
for each:

1. Select movie, Now showing: a film with seats left at that cinema tomorrow.
2. Theatres: that cinema alone. Any format. Show date: tomorrow. 5 minutes.
   Start.
3. Within a minute or two the card says "Tickets available" and a mail arrives
   that says "already available". Compare its time, screen, category and price
   with BookMyShow's page.
4. Delete the monitor. Settings, Theatres then shows "Alert sent" for it.

For Prasads do it a second time with the format PCX. It costs one request every
five minutes while it runs.
