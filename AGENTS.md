# Movie Ticket Radar

- `app.py` and `ui/` serve the Streamlit dashboard. `run_monitor.py` enters the worker in `monitor/worker.py` and `monitor/checker.py`. `monitor/state.py` and `config/firestore.py` own storage. `monitor/ratelimit.py` and `platforms/request_gate.py` enforce the shared BookMyShow cooldown. `monitor/supervisor.py` and `monitor/watchdog.py` check worker progress. `tools/bms_requests.py` handles catalogue, resolution and diagnostic requests beside the worker.
- Read `docs/FIRESTORE_AND_BMS_CAPACITY_FINAL_REPORT.md` before changing capacity logic. Preserve the configurable 2-, 5- and 10-minute checks and the ALLU Dolby watch's exact five-minute interval. Changes to the BookMyShow adapter require explicit approval.
- Spend nothing. Production actions require explicit approval. Use synthetic transports or local emulators for BookMyShow, Firestore and email verification. Respect shared cooldown and Retry-After.
- Preserve all existing worktree changes. Run focused tests first and the full suite only when the changes justify it. Use the workflows in `.github/workflows/tests.yml` for Python 3.12, Bash, candidate and local emulator verification.
- Report concise evidence, including commands, results and limitations. Separate measured offline counts, projections and production evidence.
