"""What an answer from BookMyShow is, before anything is read out of it.

Three kinds are no listing, and none of them may ever pass for "no tickets":

* a **refusal** (:func:`refusal`): HTTP 401, 403 or 451, or a bot check or
  access-denied page under any status, HTTP 200 included. It is taken at its
  word: every request stops until the owner allows it again. Nothing here or
  anywhere else tries to solve, pass or get around such a page.
* a **wait** (:func:`asked_to_wait`): HTTP 503 with ``Retry-After``.
* an answer that is **not data** (:func:`not_data`): a web page or a redirect
  where JSON was asked for, and nothing says why.

Only marks that a page carries *because* it is a block page count. Scripts
that protected sites put into ordinary pages too (Cloudflare's
``challenge-platform``, Imperva's ``_Incapsula_Resource``, reCAPTCHA) do not,
and neither does a word in a film's data.
"""

from __future__ import annotations

import re
from typing import Any

REFUSED_STATUS = frozenset({401, 403, 451})

#: How such a page calls itself (its ``<title>``, whole or its beginning).
_TITLES = ("access denied", "access to this page has been denied", "attention required! | cloudflare",
           "just a moment", "pardon our interruption", "robot or human", "are you a robot", "security check",
           "human verification", "verify you are human", "verifying you are human", "captcha", "403 forbidden",
           "forbidden", "request unsuccessful", "you have been blocked")
#: Parts of the page itself: its own form, its reference number.
_MARKS = ("_cf_chl_opt", "px-captcha", "captcha-delivery.com", "incapsula incident id", "errors.edgesuite.net",
          "sec-cp-challenge", "sec-if-cpt-container")
#: The same as JSON: a key of its own, or what its message says.
_KEYS = frozenset({"captcha", "challenge", "blockscript", "sec-cp-challenge"})
_SAYS = ("access denied", "forbidden", "captcha", "you have been blocked", "bot detected")

_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)
#: A listing is far longer than a block page's JSON.
_SHORT = 20_000


def _header(resp: Any, name: str) -> str:
    try:
        return str((getattr(resp, "headers", None) or {}).get(name) or "").strip().lower()
    except Exception:  # noqa: BLE001 - a header decides nothing by failing
        return ""


def _is_page(text: str) -> bool:
    return text[:200].lstrip("\ufeff \t\r\n").startswith("<")


def _challenge(resp: Any, text: str) -> str:
    """What makes this a bot check or access-denied page, or ""."""
    if "challenge" in _header(resp, "cf-mitigated"):
        return "cf-mitigated"
    if _header(resp, "x-amzn-waf-action") in ("challenge", "captcha"):
        return "x-amzn-waf-action"
    if _is_page(text):
        page = text[:_SHORT * 5].lower()
        title = _TITLE.search(page)
        said = " ".join(title.group(1).split()) if title else ""
        return next((t for t in _TITLES if said.startswith(t)), "") or next((m for m in _MARKS if m in page), "")
    if len(text) > _SHORT:
        return ""
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001 - not JSON: nothing to recognise
        return ""
    if not isinstance(data, dict) or "data" in data or "moviesData" in data:
        return ""
    named = {str(k).lower() for k in data} & _KEYS
    if named:
        return sorted(named)[0]
    told = [str(data[k]).strip().lower() for k in data if str(k).lower() in ("message", "error", "title", "url")]
    return next((s for t in told for s in _SAYS if t.startswith(s) or "captcha-delivery.com" in t), "")


def refusal(resp: Any, text: str = "") -> str:
    """Why this answer is a refusal ("HTTP 403, …"), or ""."""
    status = getattr(resp, "status_code", None)
    if status in REFUSED_STATUS:
        return f"HTTP {status}, refused by BookMyShow"
    mark = _challenge(resp, text)
    return f"HTTP {status}, a bot check or access-denied page ({mark})" if mark else ""


def asked_to_wait(resp: Any) -> bool:
    return getattr(resp, "status_code", None) == 503 and bool(_header(resp, "Retry-After"))


def not_data(resp: Any, text: str) -> str:
    """What came where JSON was asked for, or "" (JSON, or an error status)."""
    status = getattr(resp, "status_code", None) or 0
    if 300 <= status < 400:
        return "a redirect"
    return "a web page" if status == 200 and _is_page(text) else ""


def not_the_page(resp: Any, text: str, about: str) -> str:
    """What came where a booking page was asked for, or "" (such a page with
    its data, or an error status). ``about`` names the page's event. A
    redirect to another address of the same page is ordinary: that read
    fails, and nothing more is concluded from it."""
    status = getattr(resp, "status_code", None) or 0
    if 300 <= status < 400:
        return "" if about.lower() in _header(resp, "Location") else "a redirect"
    return "a web page" if status == 200 and _is_page(text) and "__INITIAL_STATE__" not in text else ""


__all__ = ["REFUSED_STATUS", "asked_to_wait", "not_data", "not_the_page", "refusal"]
