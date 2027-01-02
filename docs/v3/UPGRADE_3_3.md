# From 3.2 to 3.3

The website alone. The Apps Script engine stays at 3.2.0 and is not touched, and
neither are its `Code.js`, the manifest, the triggers, the Firestore rules, the
secrets, the GitHub workflows, the emails or any stored data. There is nothing to
do in Apps Script, Firebase, GitHub or Streamlit's settings.

## The step

Merge. Streamlit takes the new code by itself. Running monitors go on: they are the
engine's, and the engine does not notice.

**Back.** Revert the merge commit. What 3.3 stores beside the old settings (one
field, `ui_preferences`, on a person's own `users/{uid}` document) is ignored by 3.2.

## Where things are now

| Before | Now |
| --- | --- |
| Home: "Monitoring engine" panel, platform cards, recent history | Home: tickets found, active monitors, the films. Recent history is on History |
| Settings: Monitoring engine, diagnostics | Engine Control, Overview, Performance, Watchdog and diagnostics |
| Settings: Movie catalogue, add a film, ask for a round | Engine Control, Catalogue. "Refresh list" stays with the films for everybody |
| Settings: Theatres, add a theatre | Engine Control, Theatres |
| Steps: Location, Movie, Theatres, Formats, Monitoring | Movie, Cinemas, Dates, Format & seats, Review. The city is asked only when there is more than one |
| My Monitors: active, paused and finished below each other | four tabs; rarer actions under "More"; deleting asks once |

**Engine Control is the administrator's.** It is not in a member's navigation;
`ui/nav.py` decides again on every run which page is drawn, from the `admin` claim
Firebase gave at sign-in and the server keeps; `app.page_control` asks once more before
anything is read; and each action is refused to anybody else by the store or the
dispatcher that carries it out, as before. An address, an old session or a made-up
widget message ends at Home (`tests/test_v33_site.py`).

What is wrong is said to everybody in everyday words (`ui/notices.py`): while nothing is
checked, that is what it says. The technical reason is on Engine Control.

## Why AMB and Prasads had "No alert email from your own monitors yet"

Both emails had gone out. The theatre card looked only at each monitor's state, where the
engine keeps one email, the last, and the card left a monitor of several cinemas out
because that record alone did not tell which cinema it was about. ALLU was right because
it had a monitor of its own.

The history has one line for every accepted email, and the line begins with its cinema.
The card reads that now, and the line in the state too. So it is right for the emails that
were sent before 3.3 as well, and for monitors deleted since, as far as the website reads the
history: 14 days and 50 entries. Where no record names a cinema, nothing is claimed.
"Accepted" is Google's word for having taken the email; nobody tells TicketRadar whether it
reached the inbox.

## What it costs

Home and Settings each ask Firestore one question less: Home no longer reads the history, and
Settings no longer the waiting emails. Engine Control reads the history while its theatres are open.
Saving a name, an avatar, a preference or an added film reads the person's own document once
more, so that a page left open on another device cannot undo the other settings.
Nothing is asked of a cinema by any of it, and no package was added.

## 3.3.1

On streamlit.app the phone's bar stands 46 px higher. Streamlit's free hosting lays its
own badge over the lowest right corner, outside the page, and it covered "Settings" and
most of "History". Locally there is no badge, so the tests lay one over the page now.
