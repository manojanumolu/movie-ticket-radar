# Automated catalogue and monitoring readiness

## Architecture prepared on the recovery branch

The existing BookMyShow provider remains the shared integration for city listings, event discovery, theatre listings, dates, showtimes, Dolby labels and availability. The hosted catalogue workflow now passes `--incremental`. Its existing shared refusal gate, six-hour answer validity and full reconciliation still apply. The personal monitor continues to use Firestore, saved watches and the existing email path. A separate personal catalogue command uses the same provider and gate, then publishes only a complete Hyderabad catalogue and showtimes pair in one non-force Git commit. This supports a Windows Task Scheduler deployment after authorization. It is not a live service in this branch.

The local publisher targets `main`, so do not run it during draft review. It requires `--authorized --publish`, `TICKETRADAR_PUBLISH_ENABLED=1`, a scoped `TICKETRADAR_PUBLISH_TOKEN`, complete city sync, and an unheld gate. Keep the four existing BookMyShow workflows disabled during a personal-host cutover. Confirm the hosted Streamlit deployment follows `main` before using this path. Task registration, credentials and production data remain untouched.

## Provider decision

There is no presently verified, permitted live integration for this deployment. The recovered BookMyShow adapter is executable but a recorded HTTP 403 refusal remains held. Access rights, allowed rate, display and cache rights, and response stability need written confirmation before a canary. No refusal is cleared here.

[ALLU's official site](https://allucinemas.com/) identifies its Dolby screen but sends booking to BookMyShow. ALLU could directly supply an authorized venue feed or sale-opening webhook. That would cover the priority screen only, not all Hyderabad theatres, and no such feed or permission is confirmed. [MovieGlu's API](https://developer.movieglu.com/v2/api-index/quick-start-guide/) offers film and cinema showtimes with credentials, but its [evaluation terms](https://developer.movieglu.com/company/terms-of-use/) forbid public publication and storage. It cannot legally feed this repository-backed website on an evaluation key. Its displayed API scope does not establish live seat availability or exact ALLU Dolby classification. A commercial agreement cannot be assumed and may cost money. A permitted city-wide provider must supply complete event IDs, venue and auditorium identifiers, explicit Dolby Cinema identity, date/showtime changes, availability semantics, and storage/publication rights. Alternatively, ALLU could provide a narrow direct alert feed while a separate authorized source covers the city; that would no longer be one shared provider.

## Verification boundary

Offline tests use a fake publishing transport and a local incomplete-sync fixture. No BookMyShow, production Firestore, email or GitHub publication request occurs. Linux-specific POSIX locking and timezone tests are skipped by Windows; the full Ubuntu suite passed on the preceding recovery commit. WSL and Docker are unavailable on the current laptop. The deployment's actual branch, commit-triggered site refresh, token scope, branch protection, live provider rights, rate and availability still require owner verification and permission.

## Pillow advisory and shortest activation path

The [reviewed advisory](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9) lists `CVE-2026-137940`, affecting Pillow through 13.0.0, with no patched release. PyPI currently offers 13.0.0 as its latest version. The flaw requires `ImageMath` integer division or modulo with a negative-one divisor on a crafted mode-I image. The dependency audit remains active and red. No unverified downgrade or advisory suppression was applied. Upgrade the hashed lock only after a patched release exists and compatibility tests pass.

The shortest practical live path is written BookMyShow permission covering city listing, event and venue reads, exact ALLU Dolby format identity, availability semantics, cache and public display, plus an allowed rate. Then obtain explicit owner approval for a bounded canary, review the recorded refusal and gate, verify the site's deployed branch and GitHub token scope, test a complete Hyderabad sync and one publication, and only then register the two Windows schedules. If BookMyShow declines, request an authorized ALLU booking-opening feed for a narrow alert first; full city coverage still needs another permitted source. No present source makes a zero-intervention production launch possible.
