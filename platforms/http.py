"""The HTTP client BookMyShow is asked with: plain ``requests``, and a name
that says what is asking.

Until December 2026 this replayed browsers' TLS handshakes (``curl_cffi``)
and, when refused, tried again as another browser. That is gone on purpose: a
refusal is an answer, and it is not worked around. In September 2026 plain
requests were refused (HTTP 403) from GitHub's runners in both test runs, so
BookMyShow may refuse this client. That is then reported as a refusal and
pauses every request (``BookMyShowProvider._send``).
"""

from __future__ import annotations

from typing import Any, Protocol

import requests

#: Who is asking. No browser's name, and nobody's personal details.
USER_AGENT = "TicketRadar/1.0 (automated; personal ticket-availability monitor)"

#: "The request did not complete."
REQUEST_ERRORS = (requests.RequestException,)


class HttpSession(Protocol):
    def get(self, url: str, headers: dict[str, str] | None = ...,
            params: dict[str, Any] | None = ..., timeout: int | float = ...) -> Any: ...


class _Session(requests.Session):
    """One call, one request. A redirect is not followed: each step would be
    a request nobody counted (``monitor.allowance``), perhaps to another
    site. It is an answer that cannot be used, never "no tickets"."""

    def request(self, method, url, *args, **kwargs):
        resp = super().request(method, url, *args, **{**kwargs, "allow_redirects": False, "stream": True})
        try:
            resp.content                                    # noqa: B018 - reads the body now
        except requests.RequestException:
            if resp.status_code == 200:
                raise                                       # no answer without it
            # The status is the answer: a 403 whose body breaks off is a 403,
            # not a failed connection to be tried again.
            resp._content = b""
        return resp


def build_session() -> HttpSession:
    session = _Session()
    session.headers["User-Agent"] = USER_AGENT
    return session


__all__ = ["HttpSession", "REQUEST_ERRORS", "USER_AGENT", "build_session"]
