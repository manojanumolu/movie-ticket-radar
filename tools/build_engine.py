#!/usr/bin/env python3
"""Put the Apps Script engine together: ``engine/src`` -> ``engine/deploy``.

    python tools/build_engine.py            # write engine/deploy
    python tools/build_engine.py --check    # say whether it is up to date

Apps Script has no modules and shows its files in one namespace, so the build
is a concatenation in name order, with the theatres of
``config/venue_registry.json`` and their formats' other names
(``config.theatre_capabilities``) written in as data. One file to paste, or
the folder to push with clasp. Nothing here holds a secret.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SRC, DIST = ROOT / "engine" / "src", ROOT / "engine" / "deploy"
HEAD = "// Built by tools/build_engine.py from engine/src. Change it there, not here.\n\n"


def venues() -> str:
    from config.theatre_capabilities import PREMIUM_SCREENS

    listed = json.loads((ROOT / "config" / "venue_registry.json").read_text(encoding="utf-8"))["venues"]
    out = {}
    for code, venue in sorted(listed.items()):
        aliases = {" ".join(fmt.lower().split()): list(names)
                   for fmt, names in PREMIUM_SCREENS.get(code, ("", {}))[1].items() if names}
        out[code] = {"name": venue["name"], "company_code": venue["company_code"], "slug": venue["slug"], "aliases": aliases}
    return "/** From config/venue_registry.json. */\nconst BUILTIN_VENUES = " + json.dumps(out, indent=2, ensure_ascii=False) + ";\n"


def sections() -> str:
    """Where a section is, for auditoriums somebody has verified
    (config.seat_sections): only to tell sections of one name apart."""
    from config.seat_sections import SECTIONS

    out: dict[str, list[dict]] = {}
    for (venue, screen), found in sorted(SECTIONS.items()):
        out.setdefault(venue, []).append({"screen": "".join(c for c in screen.lower() if c.isalnum()),
                                          "areas": {s.area_code: s.where.lower() for s in found if s.where}})
    return "/** From config/seat_sections.py, where the evidence is. */\nconst SEAT_SECTIONS = " + json.dumps(out, indent=2, ensure_ascii=False) + ";\n"


def rooms() -> str:
    """Names and equipment of the auditoriums (config.screens), without where
    that was read: it is for the alert's words only."""
    from config import screens

    out = {code: {number: {k: v for k, v in room.items() if k in ("name", "aliases", "large_format", "equipment", "supports") and v}
                  for number, room in sorted(venue["screens"].items(), key=lambda x: int(x[0]))}
           for code, venue in sorted(screens.venues().items())}
    return "/** From config/screen_registry.json, where the sources are. */\nconst SCREEN_ROOMS = " + json.dumps(out, indent=2, ensure_ascii=False) + ";\n"


def build() -> dict[str, str]:
    parts = [HEAD, venues(), sections(), rooms()]
    for path in sorted(SRC.glob("*.js")):
        parts.append(f"\n// ═══ {path.name} ═══\n" + path.read_text(encoding="utf-8"))
    return {"Code.js": "".join(parts), "appsscript.json": (ROOT / "engine" / "appsscript.json").read_text(encoding="utf-8")}


def main(argv: list[str]) -> int:
    files = build()
    if "--check" in argv:
        old = [n for n, body in files.items() if not (DIST / n).exists() or (DIST / n).read_text(encoding="utf-8") != body]
        print(f"out of date: {', '.join(old)}; run python tools/build_engine.py" if old else "engine/deploy is up to date")
        return 1 if old else 0
    DIST.mkdir(parents=True, exist_ok=True)
    for name, body in files.items():
        (DIST / name).write_text(body, encoding="utf-8", newline="\n")
        print(f"engine/deploy/{name}: {len(body.encode()):,} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
