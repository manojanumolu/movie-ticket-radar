# Personal worker and source readiness

Draft pull request [#57](https://github.com/manojanumolu/movie-ticket-radar/pull/57). Production remains paused. Keep access history, shared holds and saved watches intact. This checkout contains no provider license.

## Windows controls

Run PowerShell from the recovery checkout. The first command launches only an offline control loop. It never imports the worker, contacts a provider, initializes Firestore or sends mail.

~~~powershell
Set-Location "$HOME\Downloads\Movie-ticket-radar\.recovery\RadarRecovery"
$python = "..\RadarOffline\Scripts\python.exe"
& $python -m tools.personal_control preview --minutes 1
& $python -m tools.personal_control status
& $python -m tools.personal_control stop
& $python -m tools.personal_control status
~~~

On this laptop a separate preview process started, held the lock, rejected a second launch with exit 2 and stopped on request. A subsequent status reported Stopped. Only the local process is visible. A running process can be paused or failing. Use the signed-in dashboard to inspect the last successful check. A stop lets an outstanding tick finish before the next loop boundary. Never terminate during a delivery unless recovery of the pending notification has been reviewed.

After all deployment gates in [RECOVERY_OPERATIONS.md](RECOVERY_OPERATIONS.md) and separate live approval, the connected command is:

~~~powershell
& $python -m tools.personal_control start --authorized --minutes 60
~~~

The controller creates a hidden process using the caller's Windows account. Its log and control files live under the ignored .personal directory in this checkout. Restrict that folder to your account. The second home-directory kernel lock also protects personal_worker.py runs by this same user across local checkouts. Other accounts, machines and GitHub runners need separate coordination. Start exactly one worker. The opt-in applies only to the bounded personal segment. No login startup, persistent service or task was registered.

For automatic startup later, create a Task Scheduler job only after approval. Use the absolute path to RadarOffline\Scripts\python.exe as program, RadarRecovery as working directory, and -m tools.personal_control start --authorized --minutes 60 as arguments. Run under the existing credential-bearing user account. Trigger at sign-in, repeat hourly, avoid overlapping instances, review prior exit and hold before retrying. To roll back, disable future triggers first and request stop. Sign-in startup requires a login after reboot. The preview has no automatic recovery.

The host must stay awake and online. Sleep suspends polling. On resume the worker reevaluates wall-clock due times and the segment deadline. During disconnection the shared gate or store may be unreadable. The worker fails closed, and a short availability window can be missed. Brief network failures can recover on subsequent polls. Repeated failures can end the segment. Recheck the gate before restarting. The dedicated worker requires the configured Firestore backend, reads existing watches and uses the existing persistence and email paths.

## Catalogue publication after approval

`personal_catalogue.py` is the separate catalogue half of the personal host. One invocation checks its local public pair against both hosted files from one immutable `main` commit, then checks the shared BookMyShow hold and performs an incremental Hyderabad sync through the same provider as monitoring. An incomplete pass retains its local data and a local baseline checkpoint; the next scheduled invocation resumes automatically against the same hosted data. A complete pass publishes `data/catalogue.json` plus `data/showtimes.json` in one commit. A refusal, missing token, or concurrent catalogue run leaves the hosted copy unchanged. If hosted catalogue files change during a local pass, publication stops without discarding the partial data. Another change to `main` between the immutable read and the non-force update also stops publication. GitHub branch protections may reject the update. No monitor or private state file is published.

Do not run this command until provider permission, provider rate and display rights, GitHub publication rights, the refusal hold, and the deployment plan in RECOVERY_OPERATIONS.md have all been approved. `TICKETRADAR_PUBLISH_ENABLED=1` and a scoped `TICKETRADAR_PUBLISH_TOKEN` with repository Contents write are required in the scheduled user's environment. Store the token in a protected user secret store; never put it in a task argument, repository file, or log. The command is:

~~~powershell
& $python personal_catalogue.py --authorized --publish
~~~

After the first bounded canary succeeds, schedule this command every six hours under the same Windows account, with overlapping instances disabled and no rapid restart. Schedule the monitoring controller separately at sign-in and hourly. Review the published commit and signed-in website status before leaving either schedule enabled. Disable both tasks before rollback. Neither task is registered by this branch; no live collection or publication has been started. The laptop must remain awake and online for both. The website's existing deployment must track `main` for these data commits to appear there. A deployment that tracks another branch needs a separately reviewed publication target.

Using an existing machine avoids an additional hosting subscription. Firestore usage, permitted provider pricing, connectivity, power and email limits remain separate. No zero-cost guarantee. The offline personal preview involves no ticket requests, Firestore or messages. The synthetic checks in RECOVERY_EVIDENCE.md measure request and document counts. They exclude desktop power use and provider latency.

## Data contracts

| Feature | Current source | Validation needed |
|---|---|---|
| Hyderabad catalogue | BookMyShow city discovery using the enabled provider | Listing rights and sufficient scope for city coverage |
| Related events | BookMyShow event codes and siblings grouped from city listings | Language, edition and date mapping |
| Theatres, sessions and times | BookMyShow showtimes-by-event primary dynamic data, venue and session identifiers | Confirm actual venue and format fields |
| ALLU Dolby Cinema | Theatre code ALUC, explicit matching format and accepted edition | A new sibling may open separately. Atmos alone cannot confirm Dolby Cinema |
| Availability | Session category availStatus from the same provider | Unknown, malformed, refused and partial replies preserve uncertainty |
| Booking | Published booking links or legitimate date page | User completes purchase manually |

All six collection paths rely on one provider. The production HTTP client exists. Its present access, current response shapes, usable request rate and permitted use are unverified. A historical snapshot contains seven ALLU shows for Avengers: Doomsday under ET00526306. Those rows carry Laser 4K Atmos. The offline replay checks all seven and produces no false Dolby email. A subsequent simulated Dolby Cinema opening produces one alert. The archived format and venue came from the November 27 fixture. The later Dolby opening, SMTP transport and timing were simulated.

[MovieGlu documentation](https://developer.movieglu.com/v2/api-index/setup/) lists India. Its [showtimes interface](https://developer.movieglu.com/v2/api-index/filmshowtimes/) is a possible licensed feed. Ask about Hyderabad coverage, ALUC auditorium identity, alerting rights, on-sale transitions, update cadence and cost before adopting it. A showtime alone is insufficient for seat availability. [ALLU Cinemas](https://allucinemas.com/) could confirm a theatre feed or manually checked booking page. No free authorized live substitute with confirmed ticket status emerged. [BookMyShow support](https://support.bookmyshow.com/) is the route for a written access decision. Keep the existing gate in force.

## Independent mail check

The signed-in app's **Send test email** button calls notifications.email.send_account_test_email. It uses the configured account route without a ticket lookup. After explicit mail approval, use a single owner-controlled mailbox and verify receipt, spam placement and sender. This phase used only synthetic transports. No message was sent.
