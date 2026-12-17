---
name: ticket-radar-efficient-work
description: Verify Movie Ticket Radar worker, storage and capacity changes using focused offline tests and concise evidence.
---

1. Read the project-root `AGENTS.md` and the capacity report. Check Git status and the relevant diffs before editing.
2. Preserve unrelated work, monitoring intervals and the shared cooldown. Use fake transports for HTTP, storage and email, or local emulators where required. Follow the project's approval and spending constraints.
3. For capacity changes, test the real request gate with compatible and incompatible listing keys, retries, cooldown and handovers. Count billed document operations and account for dashboard, supervisor, watchdog, history and error paths. State which behaviors the workload excludes.
4. Run focused tests first. Run the full suite once final code or test changes justify it. Check Python compilation, patch whitespace and any affected candidate overlay. Record commands, exit codes, test counts and unavailable local gates in the report.
