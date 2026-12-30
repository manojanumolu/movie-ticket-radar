"""Replay actual sync_region implementations offline, isolated from local data."""
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile


def replay_intervals(at):
    """Compare each historical due predicate on the same ideal one-minute clock."""
    from datetime import timedelta
    from statistics import median, quantiles
    from monitor.state import MonitorState

    for count in (1, 2, 3, 5):
        intervals = (5, 2, 10, 5, 5)[:count]
        watches = [MonitorState() for _ in intervals]
        samples = [[] for _ in intervals]
        for minute in range(50):
            when = at + timedelta(minutes=minute)
            for watch, interval, observations in zip(watches, intervals, samples):
                if watch.is_due(interval, when):
                    observations.append(minute)
                    watch.last_check_at = when
        for interval, observations in zip(intervals, samples):
            assert observations == list(range(0, 50, interval)), observations
        first = samples[0]
        gaps = [b - a for a, b in zip(first, first[1:])]
        assert (median(gaps), quantiles(gaps, n=100)[94], max(gaps)) == (5, 5, 5)
        print("watches", count, "due", sum(map(len, samples)), "five-minute gaps", min(gaps), max(gaps))


def child():
    import socket
    import time
    from datetime import timedelta

    def deny(*args, **kwargs):
        raise AssertionError("network forbidden")

    socket.socket.connect = socket.socket.connect_ex = socket.getaddrinfo = deny
    sys.path.insert(0, os.getcwd())
    from monitor import catalogue as cat
    from monitor.models import MovieRef, Snapshot, Showtime, Availability, Venue
    from platforms.base import PlatformError

    time.sleep = lambda seconds: None
    days = [(cat.now_ist() + timedelta(days=i)).strftime("%Y%m%d") for i in (0, 1)]

    class Fixture:
        slug = "bookmyshow"
        calls = []
        def list_movies(self, region):
            return [MovieRef(self.slug, f"ET{i:08}", f"Film {i}", "HYD", region) for i in range(1, 6)]

        def fetch(self, movie, date_codes=None, **kwargs):
            dates = date_codes or days[:1]
            self.calls.extend((movie.event_code, d) for d in dates)
            if movie.title == "Film 5":
                raise PlatformError("temporary timeout")
            shows = [Showtime(v, v, v+d, d, "07:00 PM", "1900", "2D", Availability.AVAILABLE)
                     for d in dates for v in ("ALUC", "SECOND")]
            return Snapshot(movie, [Venue(v, v) for v in ("ALUC", "SECOND")], shows, days)

    replay_intervals(cat.now_ist())
    site = Fixture()
    cat.get_provider = lambda slug: site
    outcome = cat.sync_region("hyderabad", mirror=False, on_progress=lambda msg: None)
    rows = cat.list_entries("hyderabad")
    answered = sum(bool(row.get("resolved_at")) for row in rows)
    print(outcome["status"].value, len(rows), answered, len(site.calls), len(site.calls)-len(set(site.calls)))
    assert len(rows) == 5 and answered == 4, outcome


def run():
    for rev in ["7a4ee95", "5f52f97", "8b4f82c", "1f46501", "3d69c8e", "113f616", "e0f7655", "639e96b", "HEAD"]:
        with tempfile.TemporaryDirectory() as folder:
            raw = subprocess.check_output(["git", "archive", "--format=zip", rev])
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                for name in archive.namelist():
                    if name.endswith(".py") and not name.startswith(("tests/", "worker_candidate/")):
                        archive.extract(name, folder)
            env = {k: v for k, v in os.environ.items() if k.upper() in
                   {"SYSTEMROOT", "TEMP", "TMP", "PATH", "WINDIR", "LANG"}}
            env.update(TICKETRADAR_LOCAL_JSON_STORE="1", HOME=folder, USERPROFILE=folder)
            print(rev, flush=True)
            subprocess.run([sys.executable, "-I", "-X", "utf8", str(Path(__file__).resolve()), "child"],
                           cwd=folder, env=env, check=True, timeout=90)


if __name__ == "__main__":
    child() if sys.argv[1:] == ["child"] else run()
