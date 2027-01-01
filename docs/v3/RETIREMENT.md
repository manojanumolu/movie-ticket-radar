# Retiring the older worker

State of 1 January 2027, from GitHub's own records.

| Workflow | What it still does | Needed? |
| --- | --- | --- |
| BookMyShow monitor | starts about every six hours, finds no monitor of its own, ends | only for monitors of the older kind: there is none |
| Monitor supervisor | sees to the one above | with it |
| Monitor watchdog | sees to the one above; "running=0" | with it |
| Catalogue sync | fails four times a day: BookMyShow's refusal of 30 December stands, so it asks nothing | no: the engine reads its own cinemas |
| Engine watchdog | looks at the Apps Script engine | **yes** |
| Tests, Dependency audit | every change | **yes** |
| Firestore rules audit, Grant admin claim, Mail diagnostic | by hand | keep |

They cannot double an alert or a request of the engine: the older worker leaves
out every monitor marked `engine: v3` (tested), the website makes no other kind
while the engine is on, and each of the two respects the other's refusal.

## When

- [ ] 48 hours of the engine without an outage mail.
- [ ] An engine watchdog run that stayed while a monitor was active: Settings,
      Engine diagnostics, "watching now".
- [ ] The catalogue complete four times in a day.
- [ ] My Monitors shows no "Move to the new engine".

## How

GitHub, Actions, the workflow's name, the menu with three dots, **Disable
workflow**, in this order, a day apart if you like:

1. Catalogue sync. It only fails now. The film list, posters and theatre names
   it once read stay in the repository.
2. BookMyShow monitor.
3. Monitor supervisor and Monitor watchdog, after it: they would report its
   silence otherwise.

Nothing is deleted. **Back:** the same menu, Enable workflow, in the opposite
order. No code, secret or data changes either way.

One thing to know: GitHub switches schedules of a public repository off after 60
days without a commit. The Catalogue sync used to commit; without it, the engine
watchdog's own schedule can be switched off that way. GitHub mails you then. The
website still starts the watchdog with each new monitor.
