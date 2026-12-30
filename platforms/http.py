"""The HTTP client BookMyShow is asked with: ``curl_cffi`` as an ordinary HTTP
library, and a name that says what is asking.

``curl_cffi`` was this app's client until December 2026, when it replayed
browsers' TLS handshakes and, when refused, tried again as another browser.
The library is back; that is not. No browser profile is ever chosen, libcurl's
own handshake is what is sent, and one call is one request: a refusal is an
answer, and it is not worked around. It is reported as a refusal and pauses
every request (``BookMyShowProvider._send``).
"""

from __future__ import annotations

from typing import Any, Protocol

import requests
from curl_cffi import requests as _curl

#: Who is asking. No browser's name, and nobody's personal details.
USER_AGENT = "TicketRadar/1.0 (automated; personal ticket-availability monitor)"

#: "The request did not complete." Both libraries' errors: PVR's reader and the
#: fakes of the tests raise those of ``requests``.
REQUEST_ERRORS = (requests.RequestException, _curl.exceptions.RequestException)


class HttpSession(Protocol):
    def get(self, url: str, headers: dict[str, str] | None = ...,
            params: dict[str, Any] | None = ..., timeout: int | float = ...) -> Any: ...


class _Session:
    """One call, one request. A redirect is not followed: each step would be
    a request that never passed the gate, perhaps to another
    site. It is an answer that cannot be used, never "no tickets"."""

    def __init__(self) -> None:
        # default_headers=False: only the headers given here are sent.
        self._curl = _curl.Session(default_headers=False)

    def get(self, url, headers=None, params=None, timeout=20):
        try:
            return self._curl.get(url, headers={"User-Agent": USER_AGENT, **(headers or {})}, params=params,
                                  timeout=timeout, allow_redirects=False)
        except _curl.exceptions.RequestException as exc:
            resp = getattr(exc, "response", None)
            if getattr(resp, "status_code", 0) in (0, 200):
                raise                                       # no answer without it
            # The status is the answer: a 403 whose body breaks off is a 403,
            # not a failed connection to be tried again.
            resp.content = b""
            return resp

    def close(self) -> None:
        self._curl.close()


def build_session() -> HttpSession:
    return _Session()


__all__ = ["HttpSession", "REQUEST_ERRORS", "USER_AGENT", "build_session"]
