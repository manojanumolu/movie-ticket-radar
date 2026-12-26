"""What a public log must not say.

The repository is public, and so is every log of its Actions runs. A line
like "Film at Theatre, Dolby: not listed" tells everybody what somebody is
waiting for. The worker needs its log to be understood, not that.

:func:`protect` is told the names of what is watched. From then on everything
the process prints has a tag in their place, "film-3fa9c1", the same one in
every run, so lines can still be followed. It covers what is printed today and
what anybody adds tomorrow. Outside Actions nothing is changed.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import sys
from typing import Iterable

#: What the tags are derived with. A name can be guessed, so the tag of a
#: guess must not be computable: only the worker's job has this.
_KEY_ENV = "FIREBASE_SERVICE_ACCOUNT"
_random = os.urandom(16)

_known: dict[str, str] = {}
_pattern: re.Pattern | None = None


def public() -> bool:
    return os.environ.get("GITHUB_ACTIONS") == "true"


def tag(kind: str, name: str) -> str:
    key = os.environ.get(_KEY_ENV, "").encode() or _random
    return f"{kind}-{hmac.new(key, name.strip().lower().encode(), hashlib.sha256).hexdigest()[:6]}"


def protect(names: Iterable[tuple[str, str]]) -> None:
    """``(kind, name)`` of what must not be read in this process's output."""
    global _pattern
    if not public():
        return
    new = {name.strip(): tag(kind, name) for kind, name in names if len(name.strip()) >= 2} if names else {}
    if not new.keys() <= _known.keys():
        _known.update(new)
        # The longest first: a theatre's full name before the part of it.
        longest = sorted(_known, key=len, reverse=True)
        _pattern = re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, longest)) + r")(?!\w)", re.IGNORECASE)
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name)
        if not isinstance(stream, _Hidden):
            setattr(sys, name, _Hidden(stream))


def hide(text: str) -> str:
    if _pattern is None:
        return text
    lower = {k.lower(): v for k, v in _known.items()}
    return _pattern.sub(lambda m: lower[m.group(0).lower()], text)


class _Hidden:
    """A stream that says tags for names. print() writes its text in one piece."""

    def __init__(self, stream):
        self._stream = stream

    def write(self, text: str) -> int:
        self._stream.write(hide(text) if isinstance(text, str) else text)
        return len(text)

    def __getattr__(self, name):
        return getattr(self._stream, name)


def reset() -> None:
    """For tests."""
    global _pattern
    _known.clear()
    _pattern = None
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name)
        if isinstance(stream, _Hidden):
            setattr(sys, name, stream._stream)


__all__ = ["hide", "protect", "public", "reset", "tag"]
