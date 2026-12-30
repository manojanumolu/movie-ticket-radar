"""The HTTP client BookMyShow is asked with: plain ``requests``, and a name
that says what is asking.

Until December 2026 this replayed browsers' TLS handshakes (``curl_cffi``)
and, when refused, tried again as another browser. That is gone on purpose: a
refusal is an answer, and it is not worked around. In September 2026 plain
requests were refused (HTTP 403) from GitHub's runners in both test runs, so
BookMyShow may refuse this client. That is then reported as a refusal and
pauses every request (``BookMyShowProvider._send``).

If BookMyShow issues access to this app, its key goes in one secret,
:data:`ACCESS_SECRET`, as the header BookMyShow names: ``Name: value``. It goes
to BookMyShow's own site and nowhere else. It adds permission, not another
identity: the name above stays, and a refusal still stops everything.
"""

from __future__ import annotations

import os
import re
from typing import Any, Protocol
from urllib.parse import urlsplit

import requests

#: Who is asking. No browser's name, and nobody's personal details.
USER_AGENT = "TicketRadar/1.0 (automated; personal ticket-availability monitor)"

#: The environment variable with the key BookMyShow issued. Not set: no key.
ACCESS_SECRET = "BOOKMYSHOW_ACCESS"
ACCESS_SITE = "in.bookmyshow.com"
#: Headers that say who is asking or from where; no key is one of these.
NOT_A_KEY = ("user-agent", "cookie", "referer", "origin", "host")

#: "The request did not complete."
REQUEST_ERRORS = (requests.RequestException,)


class HttpSession(Protocol):
    def get(self, url: str, headers: dict[str, str] | None = ...,
            params: dict[str, Any] | None = ..., timeout: int | float = ...) -> Any: ...


def issued_access() -> dict[str, str]:
    """The header with the key BookMyShow issued, or none. One that cannot be
    used is reported without its value, and nothing is sent in its place."""
    raw = os.environ.get(ACCESS_SECRET, "").strip()
    if not raw:
        return {}
    name, _, value = (part.strip() for part in raw.partition(":"))
    if (not re.fullmatch(r"[A-Za-z0-9-]{1,64}", name) or not re.fullmatch(r"[\x21-\x7e]([\x20-\x7e]*[\x21-\x7e])?", value)
            or name.lower() in NOT_A_KEY or name.lower().startswith("sec-")):
        print(f"::warning::{ACCESS_SECRET} is not used: it must be one header, 'Name: value', "
              "as BookMyShow issued it", flush=True)
        return {}
    return {name: value}


class _Session(requests.Session):
    """One call, one request. A redirect is not followed: each step would be
    a request that never passed the gate, perhaps to another
    site. It is an answer that cannot be used, never "no tickets"."""

    #: The key BookMyShow issued (:func:`issued_access`).
    access: dict[str, str] = {}

    def request(self, method, url, *args, **kwargs):
        to = urlsplit(url)
        if self.access and to.scheme == "https" and to.netloc.lower() == ACCESS_SITE:
            kwargs["headers"] = {**(kwargs.get("headers") or {}), **self.access}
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
    session.access = issued_access()
    return session


__all__ = ["ACCESS_SECRET", "HttpSession", "REQUEST_ERRORS", "USER_AGENT", "build_session", "issued_access"]
