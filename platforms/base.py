"""The contract every ticketing platform must satisfy."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from monitor.models import MovieRef, Snapshot  # noqa: F401 - used in the Protocol


class PlatformError(Exception):
    """We could not get an answer from the platform.

    Raised — never swallowed into an empty result — so the checker can record
    ``ERROR`` instead of mistaking a failure for "no tickets".
    """


class PlatformBlocked(PlatformError):
    """The platform refused us (WAF / bot check / rate limit).

    Separate from a generic error because the remedy is different: retrying
    harder makes it worse, and the honest UI copy is "we couldn't look",
    not "try again now".
    """


class PlatformRateLimited(PlatformError):
    """The platform answered HTTP 429, or the request gate held the request
    back because a rate-limit pause is in force (``platforms.request_gate``).

    Always an error to the caller — never "no tickets", never a success — and
    separate from :class:`PlatformBlocked`: a bot check (403) is not a rate
    limit, and the remedy differs.

    * ``refused`` — True when no request was sent at all: the gate held it
      (a pause in force, a recovery probe elsewhere, or a pause that could
      not be verified). False when BookMyShow itself answered 429.
    * ``retry_after`` — the server's ``Retry-After`` in seconds, if valid.
    * ``at`` — when BookMyShow answered (the response's own moment), or when
      the gate refused.
    * ``until`` — when the pause in force ends, if known.
    """

    def __init__(self, message: str, *, refused: bool = False, retry_after: float | None = None,
                 at=None, until=None, reason: str = ""):
        super().__init__(message)
        self.refused = refused
        self.retry_after = retry_after
        self.at = at
        self.until = until
        self.reason = reason


class PlatformNotFound(PlatformError):
    """The platform said the thing asked for does not exist (HTTP 404).

    Still an error for the event a monitor is *on* — a listing that has gone
    is not a "no tickets" answer. For a premium-format sibling event it is
    the one failure that is itself an answer: an event that does not exist
    holds no shows, so its absence leaves the rest of the read complete.
    """


@dataclass(frozen=True)
class Platform:
    slug: str
    name: str
    enabled: bool = False
    city: str = ""
    # Interface capabilities only. Enablement and access permission are separate.
    capabilities: tuple[str, ...] = ()


class Provider(Protocol):
    """A ticketing source.

    Implementations must raise :class:`PlatformError` on any failure and only
    return a :class:`Snapshot` when they genuinely read the listing.
    """

    slug: str
    name: str

    def list_movies(self, region_slug: str) -> list[MovieRef]:
        """Every movie currently listed in a city.

        An empty list means the city genuinely has nothing on. Not being able
        to ask must raise :class:`PlatformError` instead — the difference is
        what stops the UI showing an empty grid for a bot check.
        """
        ...

    def resolve(self, url: str) -> Snapshot:
        """Turn a listing URL into a full snapshot. Admin path, not user-facing."""
        ...

    def fetch(self, movie: MovieRef, date_codes: list[str] | None = None) -> Snapshot:
        """Re-read the listing for an already known movie."""
        ...

    def booking_url(self, movie: MovieRef, date_code: str = "") -> str:
        """A link the user can actually click. Must be derived, never invented."""
        ...


__all__ = ["Platform", "PlatformBlocked", "PlatformError", "PlatformNotFound", "PlatformRateLimited", "Provider"]
