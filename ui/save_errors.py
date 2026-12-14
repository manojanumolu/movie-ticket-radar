"""What the app says when saving a new monitor failed (``app.start_monitor``).

Kept apart from ``app.py`` so it can be imported and tested without running
the page. The message never carries the raw error: it can hold document
paths, and nothing was saved either way.
"""

from __future__ import annotations

from config.firestore import FirestoreError

#: Intervals the published Firestore rules may not accept yet: the
#: administrator's two-minute interval exists in ``firestore.rules`` since the
#: 14 Dec release, but rules are published by hand (never by a deploy).
UNPUBLISHED_RULE_INTERVALS = (2,)


def save_failure_message(exc: Exception, interval: int) -> str:
    """What to tell the person when saving a new monitor failed. Never the
    raw error: it can carry document paths."""
    denied = isinstance(exc, FirestoreError) and (exc.status == 403 or exc.reason == "PERMISSION_DENIED")
    if denied and interval in UNPUBLISHED_RULE_INTERVALS:
        return (f"Not saved: Firestore's security rules refused a {interval}-minute interval, so nothing was "
                "saved and no check was started. The updated rules that allow it have not been published "
                "yet — choose 5 minutes or longer, or publish the updated Firestore rules first.")
    if denied:
        return ("Not saved: Firestore refused this monitor (permission denied), so nothing was saved and no "
                "check was started. Sign out and back in, then try again.")
    return ("Not saved: the monitor could not be written just now, so nothing was saved and no check was "
            "started. Please try again in a moment.")
