# What the public can see

The repository is public, and with it its files, its history, its issues and
the logs of its Actions runs.

| Place | Holds | Does not hold |
| --- | --- | --- |
| Actions logs of the worker, watchdog and supervisor | tags such as `film-3fa9c1`, counts, times of runs | films, theatres, formats, dates, watch IDs, mail addresses (`config/publiclog.py`) |
| Logs of "Monitor maintenance" and "Grant admin claim" | what was done, how many targets | which monitor, theatre, format, date or account; the inputs are read from the event file and masked |
| GitHub issue when an alert mail fails | that one failed, a reference, Gmail's error number | everything about the alert; its owner finds it in the app under the same reference |
| Watchdog's issue | when checks stopped, keyed hashes | anything a watch could be found by |
| `data/catalogue.json`, `data/showtimes.json` | what BookMyShow shows everybody | that anything, or what, is watched |
| Commit messages of the automation | what kind of file changed, when | names |

Between accounts: a watch that waits for room says that other monitors use the
requests there are, and the page counts on a number of requests an hour that
others take. Never whose they are, how many, or what they watch. The list of
reservations is readable by the worker only.

Tags, references and hashes are made with a key only the worker's jobs have
(HMAC-SHA256), so a guessed name cannot be tried out. They stay the same from
run to run: a reader can see that *something* is still watched, not what.

**Still public, on purpose:** when runs happen, how many watches a run
checked, and what an administrator asks for by hand (`data/bms_requests/`
holds the link or city given to "Resolve movie" and the diagnostics).

**Still in the files, for the owner to decide:** `AGENTS.md`,
`monitor/failure_alerts.py`, `monitor/discovery.py`, and reports under
`docs/` name the one film and theatre the project was made for. The code sends
that watch its own failure mails, and `AGENTS.md` is the owner's instruction,
so neither is changed here. The ID of a monitor and its targets, which stood
in the maintenance tool, its workflow and one report, are gone from the files.

**Already published, and not undone here:** logs of runs before this change
name films, theatres and partly masked addresses until GitHub deletes them
(90 days by default). The git history holds an earlier report that listed
watches, and the addresses commits were made with. Deleting those logs, rewriting the history or making
the repository private each need the owner's decision.
