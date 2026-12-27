# From merge to monitoring, and back

A plan. Nothing in it has been carried out, and it approves nothing. Every
step marked **owner** needs the owner's word at that moment, not earlier.

There are three separate decisions: to merge, to allow requests to
BookMyShow, and to start monitoring. None includes the next.

## 1. What a merge does, and what it does not

- The code on `main` stops imitating browsers and gets the switch
  `BOOKMYSHOW_APPROVED = False` (`platforms/access.py`).
- The app is redeployed from `main` by Streamlit, as with every push. It then
  says that checks are paused. This is the one thing a merge puts live.
- "Tests" and "Dependency audit" run. The app's audit is red for Pillow.
- "Monitor supervisor" and "Monitor watchdog" go on by their schedules, and
  end at once: with the switch off there is nothing to watch over.
- A workflow's "disabled" is a setting on GitHub, not a file. A merge changes
  neither it nor any secret, and nothing in the repository can enable one.
- `data/monitors.json` is not changed, so the monitor workflow's push trigger
  is not met. It would not run while it is disabled anyway.
- Firestore's rules and data are not touched. Monitors that ended stay ended.

**Old code can still be run by hand.** GitHub runs a workflow with the code of
the branch or commit it is started for. Once a workflow is enabled, starting
it from another branch, or "Re-run" on a run from before the merge, runs the
old client that imitates browsers. Start from `main` only; never re-run a
BookMyShow run from before the merge.

**The queued run of 7 December** (Catalogue sync, 47899787777) belongs to
commit `7d8097c`, from before there was any shared limit or stop. It has no job
and has not moved since. Should GitHub ever start it, it would ask BookMyShow
the old way, whatever is merged or disabled. Cancelling it is the owner's
decision; it is best settled before anything is activated.

## 2. The merge (owner)

Before:

1. The pull request's head is the reviewed commit, its checks are green except
   the app's dependency audit, and that one names Pillow only.
2. These four are "disabled": BookMyShow monitor, Catalogue sync, Resolve
   movie, BookMyShow diagnose.
3. `platforms/access.py` says `BOOKMYSHOW_APPROVED = False` and
   `RESUME_REFUSALS_UNTIL = ""`.

After, within the hour:

4. The four are still disabled and have no run newer than the merge.
5. The next supervisor and watchdog runs end with "BookMyShow checks are
   switched off until access to BookMyShow is approved".
6. The app opens, signs in, lists the monitors and their history as before,
   and says that checks are paused.
7. `git grep -nE "impersonate=|import curl_cffi|sec-ch-ua" main -- '*.py' ':!tests'`
   finds nothing.

If 4 or 5 is not so, go to section 6.

## 3. Before anything is activated (owner)

- [ ] **BookMyShow's permission in writing**, or terms that clearly allow this
      use: what may be read, how often, from where, under which name.
- [ ] **The agreed way in.** The code asks the web site's own address for
      showtimes and the city's listing, with the name
      `TicketRadar/1.0 (automated; personal ticket-availability monitor)`. In
      September 2026 a plain client was refused with HTTP 403. When the
      agreement names another address, key or name, that is a change to the
      adapter with its own review. Not a proxy, not a browser's name, not a
      solved challenge.
- [ ] **The limits** agreed on cover what is sent: a full catalogue sync is
      about 140 to 200 requests, one to two seconds apart, four times a day, and
      a check is one request for each version of the film on each date. There
      is no limit of our own on the total. If fewer are allowed, change the
      schedules or the watches first.
- [ ] **Secrets**, in GitHub's `production` environment, by name only:
      `FIREBASE_PROJECT_ID`, `FIREBASE_SERVICE_ACCOUNT`, `GMAIL_ADDRESS`,
      `GMAIL_APP_PASSWORD`. No new one is needed. None is printed.
- [ ] "Firestore rules audit" is green: the rules in force are the
      repository's.
- [ ] **A copy of Firestore** exists that could be restored. Exports and
      point-in-time recovery may cost money: the owner decides.
- [ ] The decision on the queued run of 7 December is made.
- [ ] Somebody can watch for the first hour.

## 4. The first run (owner)

1. **The switch**: a pull request of its own that sets
   `BOOKMYSHOW_APPROVED = True` and nothing else. Merge it with all four
   workflows still disabled. Supervisor and watchdog now watch again, and
   mail when a monitor runs while the workflow is off.
2. **One monitor**, every ten minutes, one film, one theatre, one date.
3. **Enable "BookMyShow monitor" only.** Its schedule starts it, or start it
   by hand from `main`.
4. **When its run is in progress, disable the workflow again.** The run then
   goes on to its end after about fifty minutes. Its successor is refused by
   GitHub, and the supervisor starts nothing in a workflow that is off. Check
   on GitHub that the run does go on; this has not been tried here.
5. Expect one request for each version of the film and each date at every
   check. The catalogue sync is another workflow and is still off. The first
   request may be refused; that is an answer.

A dry run is no rehearsal without requests: it asks BookMyShow like any other
and only sends and stores nothing.

If the run says that requests are held after a former refusal, stop there.
What to do then is section 5, last paragraph.

**Look at**, during the run and after it:

| What | Where | Good |
| --- | --- | --- |
| Requests | the run's log | versions × dates at each check |
| Refusals and pauses | the log; the supervisor's notice and mail | none |
| Freshness | the monitor's card, "last checked" | within the interval it promises |
| Partial answers | the card, "partly checked" | few, and never called "not available" |
| Alerts | the mailbox | only for a show that is on BookMyShow's page at that moment; a late one says so |

**Then decide again.** A day with one monitor before others are started.

**Then one full catalogue sync**, by hand, with its schedule still untested:

1. Enable "Catalogue sync" and at once start it by hand from `main` ("Run
   workflow", all fields empty). If only this one run is wanted, disable the
   workflow again while it runs.
2. The log ends with a table. It is a full sync only if "Overall completion"
   says 100 % and the run is green. A red run says which films are missing and
   why; what was read is kept, and nothing is tried again by itself before the
   next scheduled run.
3. If BookMyShow refused it, stop: section 5. Do not start it again to get past
   a refusal.
4. Meanwhile the monitor's checks must have kept their interval ("last checked").

"Resolve movie" and "BookMyShow diagnose" stay disabled until
somebody needs them. Offline results are projections: only this shows whether
checks every five minutes hold.

## 5. Stop at once when

| What happens | The program itself | Then |
| --- | --- | --- |
| HTTP 401, 403 or 451 | stops for good, for every process | section 6. Ask BookMyShow |
| A challenge or bot-check page, with any status | the same | section 6. Never solve it |
| HTTP 429 | waits as long as `Retry-After` says, or two minutes and more without it | one: watch. A second the same day: section 6 |
| Three web pages in a row in place of data | stops for good | section 6 |
| Requests while the four workflows are off | should be impossible | section 6, and look for a run of old code |
| An alert for a show that is not on sale | | section 6 |
| Monitors, history or accounts missing or changed | | section 6. Write nothing more |

**To go on after a refusal** takes the reason, BookMyShow's word, and a
reviewed change that sets `RESUME_REFUSALS_UNTIL` to a moment at or after the
refusal and not in the future. One request then tries it. Never delete or edit
the stored record (`worker_runtime/bookmyshow_cooldown`) instead.

## 6. Back to the pause

1. **Disable the four workflows** on GitHub. That stops new runs, not the one
   in progress.
2. **The run in progress**: let it end when nothing is wrong with its
   requests. Otherwise cancel it.
3. **Turn the switch off**: a pull request that sets
   `BOOKMYSHOW_APPROVED = False`. Leave `RESUME_REFUSALS_UNTIL` as it is.
4. **Do not revert pull request 53.** That would put the client that imitates
   browsers back on `main`, without the switch or the stop
   after a refusal. If the app itself is faulty, repair it forward, or take
   back only the faulty part.
5. **Delete nothing**: no monitors, history, `worker_runtime` documents, runs
   or logs. They are the record of what happened, and the refusal's memory. If
   data was damaged, keep it, restore the copy next to it and compare.

**It is paused again when all of this is so:**

- [ ] the four workflows are disabled;
- [ ] no run of theirs is in progress (the one of 7 December is a separate
      matter);
- [ ] `main` says `BOOKMYSHOW_APPROVED = False`;
- [ ] the next supervisor and watchdog runs end with "switched off until
      access to BookMyShow is approved";
- [ ] the app says that checks are paused, and "last checked" no longer moves;
- [ ] monitors and history are as many as before.
