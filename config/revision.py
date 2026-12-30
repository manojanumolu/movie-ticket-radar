"""Which code is this? A fingerprint of the application's own source files.

A push is not a deployment: the website is a server of its own that takes the
new files when it does. The login page carries the fingerprint of the code
that draws it (``data-code``, not shown), so anybody can compare the two:

    python -m config.revision        # in a checkout of the commit in question

It is taken when this module is loaded, with the code that runs
(``ui.stale_modules`` loads all of it anew when a file changes).
"""

from __future__ import annotations

import hashlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
#: What the website is made of. Not ``data``: that changes without a release.
PARTS = ("app.py", "auth", "config", "content", "explorer", "monitor", "notifications", "platforms", "ui")


def fingerprint(root: Path = ROOT) -> str:
    """Twelve digits over every source file's name and content, or "" when
    they cannot be read. The same on every machine."""
    total = hashlib.sha256()
    try:
        for part in PARTS:
            path = root / part
            for file in [path] if path.is_file() else sorted(path.rglob("*.py"), key=lambda p: p.relative_to(root).as_posix()):
                body = file.read_bytes().replace(b"\r\n", b"\n")
                total.update(f"{file.relative_to(root).as_posix()}\0{len(body)}\0".encode())
                total.update(body)
    except OSError:
        return ""
    return total.hexdigest()[:12]


CODE = fingerprint()


if __name__ == "__main__":
    print(CODE)
