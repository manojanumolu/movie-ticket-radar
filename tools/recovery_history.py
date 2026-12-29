"""Offline catalogue history and identical-input replay. Run from repository root."""
import ast
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from subprocess import check_output, Popen, PIPE
from types import SimpleNamespace

BASE = "639e96b"
REFS = "7a4ee95 5f52f97 8b4f82c 1f46501 3d69c8e 113f616 e0f7655 7dd1fa7 bbfa44a 639e96b".split()


def git(*args):
    return check_output(["git", *args]).decode("utf8")


def replay(ref):
    # Isolate the actual historical projection from all network and storage imports.
    path = "monitor/catalogue.py"
    source = git("show", f"{ref}:{path}") if ref else Path(path).read_text(encoding="utf8")
    tree = ast.parse(source)
    tree.body = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "listings_from_showtimes"]
    ns = {}
    exec(compile(tree, path, "exec"), ns)
    for size in (1, 2, 3, 5, 60):
        for _ in range(size):
            shows = [SimpleNamespace(date_code=d, venue_code=v, format_labels=[label])
                     for d in ("20261229", "20261230") for v in ("ALUC", "OTHER")
                     for label in ("2D", "Dolby Cinema", "Dolby Cinema", "IMAX", "4DX", "EPIQ", "3D")]
            actual = ns["listings_from_showtimes"](shows)
            assert actual == {d: {v: ["2D", "Dolby Cinema", "IMAX", "4DX", "EPIQ", "3D"]
                                  for v in ("ALUC", "OTHER")} for d in ("20261229", "20261230")}
    print(ref or "working", "projection OK")


def history():
    revisions = git("log", "--format=%H", "--reverse", BASE, "--", "data/catalogue.json").splitlines()
    with Popen(["git", "cat-file", "--batch"], stdin=PIPE, stdout=PIPE) as proc:
        for rev in revisions:
            proc.stdin.write(f"{rev}:data/catalogue.json\n".encode())
            proc.stdin.flush()
            head = proc.stdout.readline().split()
            if head[-1] == b"missing":
                continue
            data = json.loads(proc.stdout.read(int(head[-1])))
            proc.stdout.read(1)
            if not data.get("updated_at"):
                continue
            at = datetime.fromisoformat(data["updated_at"])
            ages = [(at - datetime.fromisoformat(m["resolved_at"])).total_seconds()
                    for m in data["movies"] if m.get("resolved_at")]
            state = data.get("sync", {}).get("hyderabad", {})
            print(rev[:8], at.astimezone(tz=timezone(timedelta(hours=5, minutes=30))).isoformat()[:16],
                  len(data["movies"]), *(sum(0 <= a <= minutes*60 for a in ages) for minutes in (5, 10, 15, 30, 60)),
                  state.get("status", "-"), "429" if "HTTP 429" in str(state) else "-")
        proc.stdin.close()


if __name__ == "__main__":
    for revision in [*REFS, None]:
        replay(revision)
    history()
