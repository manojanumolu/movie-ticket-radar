"""Process-scoped references for public monitor logs."""

import hashlib
import secrets

_salt = secrets.token_bytes(16)


def monitor_ref(monitor_id: str) -> str:
    """Correlate messages within one process without exposing the stored ID."""
    return hashlib.blake2b(monitor_id.encode(), key=_salt, digest_size=6).hexdigest()
