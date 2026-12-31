"""Shared fixtures.

Two rules drive everything here:

1. **No network.** BookMyShow is replaced by a fake session that replays a
   payload shaped like the real one. Tests must be deterministic at 2am on a
   train, and must not poke a third party on every commit.
2. **No shared filesystem.** Every test gets its own ``data/`` directory via
   monkeypatched module paths, so a test run can never clobber real monitors.
"""

from __future__ import annotations

import json
import re
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

from urllib.parse import urlsplit

import pytest

from config.timezone import IST

#: Streamlit 1.64 resolves a relative ``AppTest.from_file`` path against the
#: *calling* file rather than the working directory, which put every test in
#: this package looking for ``tests/app.py``. The absolute path is version
#: independent.
APP_SCRIPT = str(Path(__file__).resolve().parent.parent / "app.py")


# ──────────────────────────────────────────────────────────────────────────
# The repository's data files are production's: no test may write them
# ──────────────────────────────────────────────────────────────────────────
REAL_DATA = Path(__file__).resolve().parent.parent / "data"
GUARDED = REAL_DATA                 # tests/test_real_data_guard.py points it at a copy
_WRITES: list[str] = []


def _refuse_real_data(event: str, args: tuple) -> None:
    """The last barrier, below every patched path: an attempt to write, move
    or delete a file of the repository's ``data/`` is refused as it happens."""
    if event == "open":
        path, mode, flags = args
        if not (any(c in mode for c in "wax+") if isinstance(mode, str)
                else (flags or 0) & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC)):
            return
        paths = (path,)
    elif event in ("os.rename", "os.link", "os.symlink"):
        paths = args[:2]
    elif event in ("os.remove", "os.truncate", "os.mkdir", "os.rmdir"):
        paths = args[:1]
    else:
        return
    for path in paths:
        if isinstance(path, (str, bytes, os.PathLike)):
            full = os.path.abspath(os.fsdecode(path))
            if full.startswith(str(GUARDED) + os.sep):
                _WRITES.append(f"{event} {os.path.basename(full)}")
                raise PermissionError(f"a test tried to write the repository's data/{os.path.basename(full)}")


def _real_data() -> dict[str, tuple[int, int]]:
    return {p.name: (p.stat().st_mtime_ns, p.stat().st_size) for p in REAL_DATA.iterdir()}


@pytest.fixture(autouse=True)
def the_repositorys_data_is_untouched():
    """Fails the test that tried, even where the code under test swallowed the
    refusal, and the one whose child process did what the barrier cannot see."""
    _WRITES.clear()
    before = _real_data()
    yield
    tried, after = list(_WRITES), _real_data()
    _WRITES.clear()
    assert not tried, f"this test tried to write the repository's data files: {tried}"
    assert after == before, "the repository's data files changed while this test ran"


@pytest.fixture(autouse=True)
def no_reload_of_edited_modules(monkeypatch):
    """``app.py`` drops the project's modules when a source file changed on
    disk. A file saved while the suite ran did that in the middle of a test:
    the modules came back without the patches below, with the real clock and
    the real ``data/``, and three made-up monitors were written there on 31
    December 2026. ``tests/test_stale_modules.py`` names its own folder."""
    from ui import stale_modules

    real = stale_modules.drop_stale
    monkeypatch.setattr(stale_modules, "drop_stale", lambda root=None, *a, **k: real(root, *a, **k) if root else [])


# ──────────────────────────────────────────────────────────────────────────
# Isolated data directory
# ──────────────────────────────────────────────────────────────────────────
@pytest.fixture(autouse=True)
def isolated_marker_state(tmp_path, monkeypatch):
    """config.store's local-write markers live in a per-user state folder;
    each test gets its own, never the real one (child processes inherit it)."""
    monkeypatch.setenv("TICKETRADAR_STATE_DIR", str(tmp_path / "marker-state"))
    # The shared gate's job-local spool of unpublished 429s: per test, never
    # the runner's real RUNNER_TEMP (child processes inherit it).
    monkeypatch.setenv("TICKETRADAR_GATE_SPOOL", str(tmp_path / "gate-spool.json"))


@pytest.fixture(autouse=True)
def fresh_relist_memory():
    """Discovery remembers, per process, cities to re-list (``_RELIST``);
    each test starts as a new worker process would."""
    from monitor import discovery

    discovery._RELIST.clear()
    yield
    discovery._RELIST.clear()


@pytest.fixture(autouse=True)
def fresh_orphan_sweep_clock():
    """The checker sweeps orphaned state at most once per interval per
    process; each test starts as a new worker process would (its first tick
    sweeps)."""
    from monitor import checker

    checker._orphan_swept_at = None
    yield
    checker._orphan_swept_at = None


@pytest.fixture(autouse=True)
def fresh_bookmyshow_cooldown(monkeypatch):
    """Each test starts as a new worker process would: no HTTP 429 pause in
    memory (the shared document lives in the test's own data directory)."""
    from monitor import ratelimit

    # Each test is a fresh process that may talk to BookMyShow: the shared
    # gate over the test's own isolated store, sleeping virtually (its
    # pacing waits advance its clock instead of the test's wall time).
    ratelimit.reset_memory()
    ratelimit.install().virtual_sleep = True
    yield
    ratelimit.reset_memory()                     # back to the fail-closed default


@pytest.fixture(autouse=True)
def isolated_data(tmp_path, monkeypatch):
    """Point every persistence path at a throwaway directory."""
    from config import store

    data = tmp_path / "data"
    data.mkdir()
    files = {
        "MONITORS_FILE": "monitors.json",
        "STATE_FILE": "state.json",
        "CATALOGUE_FILE": "catalogue.json",
        "HISTORY_FILE": "history.json",
        "SETTINGS_FILE": "settings.json",
        "DISCOVERY_FILE": "discovery.json",
    }
    for attr, name in files.items():
        monkeypatch.setattr(store, attr, data / name)
    monkeypatch.setattr(store, "DATA_DIR", data)

    # Re-point the modules that imported the paths by value.
    from monitor import state as state_mod

    monkeypatch.setattr(state_mod, "MONITORS_FILE", data / "monitors.json")
    monkeypatch.setattr(state_mod, "STATE_FILE", data / "state.json")
    # Without this one the JSON store's settings path stayed pointed at the
    # repository, and any test that saved settings for a UID wrote test
    # accounts into the real data/settings.json.
    monkeypatch.setattr(state_mod, "SETTINGS_FILE", data / "settings.json")
    monkeypatch.setattr(state_mod, "_HISTORY_FILE", data / "history.json")

    # Outside a script run Streamlit keeps one session for the whole process:
    # whoever an earlier test signed in there is not this test's person.
    if "streamlit" in sys.modules:
        sys.modules["streamlit"].session_state.clear()

    # Never mirror to GitHub from a test.
    monkeypatch.setattr(store, "push_to_github", lambda *a, **k: False)
    # The suite's signed-in sessions keep their data in these throwaway files
    # even where a test configures Firebase sign-in. A deployment never sets
    # this; tests/test_security_hardening.py removes it to prove that such a
    # host then refuses rather than fall back to JSON.
    monkeypatch.setenv("TICKETRADAR_LOCAL_JSON_STORE", "1")
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    return data


#: The suite's "now": the same moment as the ``at`` fixture below. The
#: fixtures describe a release weekend in late September 2026 (monitors that
#: run until 26 Sep, shows on 25–26 Sep), and every check of "is this still
#: running?" asks the clock. Left on the wall clock, that whole story expired
#: on 27 Sep 2026 and ~30 tests started failing for no reason but the date.
SUITE_NOW = datetime(2026, 9, 25, 22, 20, tzinfo=IST)


@pytest.fixture(autouse=True)
def pinned_clock(monkeypatch):
    """Anchor the application's clock at :data:`SUITE_NOW`.

    ``config.timezone.now_ist`` is the application's only clock and reads
    ``datetime`` from that module, so replacing that one name is enough. The
    clock stands still, as the ``at`` fixture always has: tests that age a
    record by "now minus five hours" get exactly five hours. ``isinstance`` keeps answering for real datetimes (``parse_iso`` relies
    on it). Nothing outside ``config.timezone`` is touched.
    """
    from config import timezone as tz

    real = datetime

    class _Meta(type):
        def __instancecheck__(cls, obj):
            return isinstance(obj, real)

        def __subclasscheck__(cls, sub):
            return issubclass(sub, real)

    class Pinned(real, metaclass=_Meta):
        @classmethod
        def now(cls, tz_=None):
            moment = SUITE_NOW
            return moment.astimezone(tz_) if tz_ is not None else moment.replace(tzinfo=None)

    monkeypatch.setattr(tz, "datetime", Pinned)


@pytest.fixture(autouse=True)
def no_film_remembered():
    """What the last check of a film saw (``monitor.reads``) ends with the
    worker's process; so it does with a test."""
    from monitor import reads

    reads._last.clear()
    yield


@pytest.fixture(autouse=True)
def clean_read_cache():
    """Every test starts with an empty store cache.

    ``monitor.state`` caches reads for a few seconds inside
    ``st.session_state``, which in a real deployment is one browser session
    and therefore one account. Outside a script run Streamlit keeps a single
    process-wide session_state, so without this a cached read would carry from
    one test into the next — a boundary production has and bare mode does not.
    """
    import streamlit as st

    from monitor import state as state_mod

    # Straight into bare mode's process-wide session state: with no scope
    # provider registered, ``invalidate_cache()`` deliberately never touches
    # Streamlit (that is the worker's path), so it cannot be the one to
    # clear what a previous test's signed-in run left behind.
    def clear() -> None:
        try:
            st.session_state.pop(state_mod.CACHE_KEY, None)
        except Exception:  # noqa: BLE001 - no session state at all
            pass

    clear()
    yield
    clear()


@pytest.fixture(autouse=True)
def signed_in(monkeypatch):
    """Every ``AppTest`` run starts behind the authentication gate. Here the
    session is *restored* the way a returning browser's would be — except the
    exchange with Google is replaced by a fixed account — so the wizard and
    page tests exercise the app exactly as a signed-in person sees it.
    ``tests/test_auth.py`` switches this off to test the gate itself."""
    from auth import firebase, session

    # Creating monitors is the admin's (admin-only monitor creation), so the
    # account that walks the wizard in these tests carries the admin claim.
    # Tests about ordinary accounts set ``signed_in.admin = False`` themselves.
    user = session.AuthUser(uid="uid-test-1", email="tester@example.com",
                            display_name="Test Person", id_token="id.token",
                            refresh_token="refresh.token", expires_at=4102444800.0,
                            admin=True)

    def restore():
        import streamlit as st

        # Once per session, like the real one — so signing out stays signed out.
        if st.session_state.get("auth_restore_tried"):
            return None
        st.session_state["auth_restore_tried"] = True
        st.session_state[session.USER_KEY] = user
        return user

    monkeypatch.setattr(session, "restore", restore)
    # No browser here, so no browser bridge: the gate must not wait for one.
    monkeypatch.setattr(session, "BRIDGE_ENABLED", False)
    # Never let a test reach Firebase: no key, and no transport.
    monkeypatch.delenv("FIREBASE_WEB_API_KEY", raising=False)

    def no_network(*args, **kwargs):
        raise AssertionError("a test tried to call Firebase over the network")

    monkeypatch.setattr(firebase, "_post", no_network)
    return user


@pytest.fixture(autouse=True)
def no_live_discovery(monkeypatch):
    """The worker re-lists a city on its own while a monitor is unresolved
    (``monitor.discovery``). By default that listing is unreachable here —
    exactly what BookMyShow's bot check does to a blocked host — so every
    scenario in the suite also proves a failed discovery changes nothing.
    Tests of discovery itself replace ``discovery.get_provider``."""
    from monitor import discovery
    from platforms.base import PlatformError

    class Unreachable:
        slug = "bookmyshow"

        def list_movies(self, region_slug):
            raise PlatformError("no city listing in tests")

    monkeypatch.setattr(discovery, "get_provider", lambda slug: Unreachable())


@pytest.fixture(autouse=True)
def no_live_explorer():
    """The Showtime Explorer's live reads (``explorer.source``) are refused by
    default — the way a blocked host is — so no test can reach BookMyShow
    through it. Tests of the Explorer install their own reader."""
    from explorer import source
    from platforms.base import PlatformError

    class Unreachable:
        def read_day(self, movie, date_code):
            raise PlatformError("no BookMyShow in tests")

    source.install(source.LiveReader(lambda bucket, slots: Unreachable()))
    yield
    source.install(None)


@pytest.fixture(autouse=True)
def owner_identities():
    """The worker's owner check (``monitor.policy``) without Firebase.

    In production the worker reads each owner's account record from Firebase
    Authentication; there is no such service here, and asking it would make
    every Firestore-backed worker test defer its monitors. By default the
    suite uses :data:`policy.LOCAL` — the stored address is *validated* but
    not bound, exactly what the JSON store does on a developer's machine.
    ``tests/test_security_hardening.py`` installs a fake account directory
    to test the binding itself.
    """
    from monitor import policy

    policy.set_identity_resolver(policy.LOCAL)
    policy._built = None
    yield
    policy.set_identity_resolver(None)
    policy._built = None


class _OfflineSession:
    """Stands in for every real ticketing-site HTTP session during the suite.

    Each request is recorded and refused with a connection error — what an
    offline machine would answer, so the code under test takes exactly the
    path it takes without a network. The ``no_live_ticketing`` fixture then
    fails the test that made it: the suite must never reach BookMyShow (or
    any other platform) for real, whatever the machine it runs on can reach.
    """

    def __init__(self, label: str, calls: list):
        self.label, self.calls = label, calls

    def _refuse(self, method: str, url: str):
        import requests

        self.calls.append(f"{self.label} {method} {url}")
        raise requests.ConnectionError(f"offline in tests: {url}")

    def get(self, url, *args, **kwargs):
        self._refuse("GET", url)

    def post(self, url, *args, **kwargs):
        self._refuse("POST", url)

    def request(self, method, url, *args, **kwargs):
        self._refuse(method, url)


@pytest.fixture(autouse=True)
def no_live_ticketing(monkeypatch, request):
    """No test reaches a ticketing site over the network (audit follow-up).

    ``platforms`` builds its providers once, at import, each with a live
    session, and ``get_provider`` hands those
    out. A test that called the checker before installing its fake — as
    ``test_a_blocked_check_does_not_report_unavailability`` did — made real
    requests to BookMyShow on every suite run. Here every such session, and
    every one built afresh through ``build_session``, is replaced by
    :class:`_OfflineSession`, and the test that used one fails at teardown,
    named, even when the code under test swallowed the refusal. Tests that
    need a listing install a fake (``provider_factory``) as they always have.
    ``live_ticketing_calls`` exposes the record to a test that asserts on it.
    """
    import platforms
    from platforms import bookmyshow, http

    calls: list[str] = []
    for slug, provider in platforms._PROVIDERS.items():
        if hasattr(provider, "_session"):
            monkeypatch.setattr(provider, "_session", _OfflineSession(f"{slug}-registry", calls))
    def offline(*args, **kwargs):
        return _OfflineSession("build_session", calls)

    monkeypatch.setattr(http, "build_session", offline)
    monkeypatch.setattr(bookmyshow, "build_session", offline)
    request.node.live_ticketing_calls = calls
    yield calls
    if calls:
        pytest.fail(f"this test tried to reach a ticketing site for real ({len(calls)} request(s)): "
                    f"{calls[0]}", pytrace=False)


@pytest.fixture
def live_ticketing_calls(no_live_ticketing):
    return no_live_ticketing


@pytest.fixture(autouse=True)
def plain_output():
    """What one test hides from its log (``config.publiclog``) ends with it."""
    from config import publiclog
    from monitor import metrics

    metrics.reset()
    yield
    publiclog.reset()


@pytest.fixture(autouse=True)
def no_retry_waits(monkeypatch):
    """A retried Firestore call or handover waits between attempts. In the
    suite those waits are recorded, never slept: ``retry_waits`` is every
    delay that would have been taken, in order."""
    from config import firestore as fs
    from monitor import worker

    waits: list[float] = []
    monkeypatch.setattr(fs, "_sleep", waits.append)
    monkeypatch.setattr(worker, "_sleep", waits.append)
    return waits


@pytest.fixture
def retry_waits(no_retry_waits):
    return no_retry_waits


@pytest.fixture(autouse=True)
def no_bookmyshow(monkeypatch):
    """Nothing in the suite may reach BookMyShow itself, whatever it forgets
    to replace: a real request is stopped where ``requests`` would send it."""
    from requests.adapters import HTTPAdapter

    real = HTTPAdapter.send

    def send(self, request, *args, **kwargs):
        host = (urlsplit(request.url).hostname or "").lower()
        assert not host.endswith(("bookmyshow.com", "bmscdn.com")), f"a test tried to reach {host}"
        return real(self, request, *args, **kwargs)

    monkeypatch.setattr(HTTPAdapter, "send", send)


@pytest.fixture(autouse=True)
def no_smtp(monkeypatch):
    """Fail loudly if a test ever tries to open a real SMTP connection."""
    import smtplib

    def explode(*args, **kwargs):
        raise AssertionError("a test tried to open a real SMTP connection")

    monkeypatch.setattr(smtplib.SMTP_SSL, "_get_socket", explode)
    monkeypatch.setattr(smtplib.SMTP, "_get_socket", explode)
    # The one reconnect after a pre-login failure waits a few seconds; never in a test.
    from notifications import email

    monkeypatch.setattr(email, "_sleep", lambda seconds: None)


# ──────────────────────────────────────────────────────────────────────────
# BookMyShow payload builder
# ──────────────────────────────────────────────────────────────────────────
FIXTURES = Path(__file__).parent / "fixtures"


def build_payload(shows: list[dict], *, title: str = "Avengers: Endgame Encore",
                  bookable_dates: tuple[str, ...] = ("20260925",),
                  closed_dates: tuple[str, ...] = ("20260926",)) -> dict:
    """Assemble a response with the same widget shape the real API returns.

    Each entry in ``shows`` is
    ``{venue_code, venue_name, area, time, time_code, date, fmt, status}``
    where ``status`` is BookMyShow's per-category ``availStatus``
    (``"3"`` available, ``"0"`` sold out, or ``None`` for "no categories",
    which is how a not-yet-on-sale listing looks).
    """
    venues: dict[str, dict] = {}
    for s in shows:
        # Live payloads put the locality in the venue name and carry no
        # separate area field — see tools/bms_shape2.py output.
        display_name = s["venue_name"]
        if s.get("area"):
            display_name = f'{s["venue_name"]}: {s["area"]}'
        card = venues.setdefault(
            s["venue_code"],
            {
                "type": "venue-card",
                "additionalData": {
                    "venueCode": s["venue_code"],
                    "venueName": display_name,
                    "isFnBAvailable": True,
                },
                "showtimes": [],
            },
        )
        categories = (
            []
            if s.get("status") is None
            else [{"priceDesc": "RECLINER", "curPrice": "450", "availStatus": s["status"]}]
        )
        card["showtimes"].append(
            {
                "title": s["time"],
                "screenAttr": s.get("fmt", ""),
                "styleId": "green-pill-with-border",
                "additionalData": {
                    "sessionId": s.get("session_id", f"S{s['venue_code']}{s['time_code']}"),
                    "availStatus": s.get("status") or "",
                    "showDateCode": s.get("date", "20260925"),
                    "showDateTime": f"{s.get('date', '20260925')}{s['time_code']}",
                    "showTimeCode": s["time_code"],
                    "showTime": s["time"],
                    "categories": categories,
                },
            }
        )

    date_widgets = [
        {"id": code, "styleId": "date-default", "data": ["Fri", "25", "Sep"]}
        for code in bookable_dates
    ] + [
        {"id": code, "styleId": "date-disabled", "data": ["Sat", "26", "Sep"]}
        for code in closed_dates
    ]

    return {
        "data": {
            "topStickyWidgets": [
                {"type": "horizontal-block-list", "data": date_widgets},
                {
                    "type": "horizontal-text-list",
                    "data": [{"leftText": {"data": [{"components": [
                        {"text": title}, {"text": "English • Re-release"}]}]}}],
                },
            ],
            "bottomSheetData": {
                "format-selector": {
                    "widgets": [
                        {"type": "vertical-text-list",
                         "data": [{"styleId": "bottomsheet-subtitle", "text": title}]}
                    ]
                }
            },
            "header": {"title": {"styleId": "header-title-v2", "text": title}},
            "additionalData": {"eventCode": "ET00478890", "dateCode": bookable_dates[0]
                               if bookable_dates else ""},
            "showtimeWidgets": [
                # Live responses lead with an ad slot; the parser must skip it.
                {"type": "adtech", "data": [{"id": "AD_MOVIE_SHOWTIMES_CARD"}]},
                {"type": "groupList", "data": [{"type": "venueGroup", "data": list(venues.values())}]},
                {"type": "info", "data": []},
            ],
        }
    }


NOT_ON_SALE = [
    {"venue_code": "ALLU", "venue_name": "Allu Cinemas", "area": "Attapur, Hyderabad",
     "time": "07:30 PM", "time_code": "1930", "fmt": "DOLBY CINEMA", "status": None},
    {"venue_code": "AMB", "venue_name": "AMB Cinemas", "area": "Gachibowli, Hyderabad",
     "time": "08:00 PM", "time_code": "2000", "fmt": "HDR BY BARCO", "status": None},
]

SOLD_OUT = [{**s, "status": "0"} for s in NOT_ON_SALE]

ALLU_LIVE = [
    {**NOT_ON_SALE[0], "status": "3"},
    NOT_ON_SALE[1],  # AMB still not on sale — proves one theatre doesn't mute the other
]

ALLU_LIVE_EXTRA_SHOW = ALLU_LIVE + [
    {"venue_code": "ALLU", "venue_name": "Allu Cinemas", "area": "Attapur, Hyderabad",
     "time": "09:45 PM", "time_code": "2145", "fmt": "DOLBY CINEMA", "status": "3"},
]


def agree(app):
    """Tick the "I understand what to expect" box if the page shows one."""
    for box in [b for b in app.checkbox if (b.key or "").startswith("admit_")]:
        box.check()
        app.run()
        break
    return app


class FakeResponse:
    def __init__(self, status_code: int, payload: dict | None = None, text: str = ""):
        self.status_code = status_code
        self._payload = payload
        self.text = text or json.dumps(payload or {})

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class FakeSession:
    """Replays a queue of responses and records every request."""

    def __init__(self, responses: list):
        self.responses = list(responses)
        self.calls: list[dict] = []

    def get(self, url, headers=None, params=None, timeout=None):
        self.calls.append({"url": url, "headers": headers or {}, "params": params or {}})
        if not self.responses:
            raise AssertionError("FakeSession ran out of queued responses")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture
def provider_factory():
    """Build a BookMyShowProvider backed by queued responses, with no sleeping."""
    from platforms.bookmyshow import BookMyShowProvider

    def make(responses):
        queue = [
            r if isinstance(r, (FakeResponse, Exception)) else FakeResponse(200, r)
            for r in responses
        ]
        session = FakeSession(queue)
        provider = BookMyShowProvider(session=session, sleeper=lambda _s: None)
        provider.session = session  # exposed for assertions
        return provider

    return make


@pytest.fixture
def listing_url():
    return "https://in.bookmyshow.com/movies/hyderabad/avengers-endgame/buytickets/ET00478890"


@pytest.fixture
def make_monitor(listing_url):
    from monitor.models import ANY_FORMAT, Monitor, MovieRef, TheatreTarget

    def make(*, interval=10, until=None, targets=None, email="watcher@example.com",
             owner_uid="uid-test-1"):
        # ``owner_uid`` defaults to the ``signed_in`` fixture's UID so a monitor
        # this factory creates is visible to that session — the JSON store, like
        # Firestore, only shows a signed-in person their own records. A test of
        # the ownerless/worker view passes ``owner_uid=""``.
        return Monitor(
            movie=MovieRef(
                platform="bookmyshow",
                event_code="ET00478890",
                title="Avengers: Endgame Encore",
                region_code="HYD",
                region_slug="hyderabad",
                city="Hyderabad",
                source_url=listing_url,
            ),
            targets=targets
            or [
                TheatreTarget("ALLU", "Allu Cinemas", "Attapur, Hyderabad", "Dolby Cinema"),
                TheatreTarget("AMB", "AMB Cinemas", "Gachibowli, Hyderabad", ANY_FORMAT),
            ],
            interval_minutes=interval,
            monitor_until=until or datetime(2026, 9, 26, 23, 59, tzinfo=IST),
            notify_email=email,
            owner_uid=owner_uid,
        )

    return make


@pytest.fixture
def at():
    """A fixed 'now' so nothing in the suite depends on the wall clock."""
    return datetime(2026, 9, 25, 22, 20, tzinfo=IST)


@pytest.fixture
def later(at):
    def step(minutes: int) -> datetime:
        return at + timedelta(minutes=minutes)

    return step


# ──────────────────────────────────────────────────────────────────────────
# QUICKBOOK city listing — mirrors the live shape captured by
# tools/bms_shape.py: moviesData.BookMyShow.arrEvents[], each a movie *group*
# whose ChildEvents are the per-language / per-premium-format bookable events.
# ──────────────────────────────────────────────────────────────────────────
def build_quickbook(groups: list[dict]) -> dict:
    """`groups` = [{title, url, children: [{code, language, dimension, image}]}]"""
    events = []
    for g in groups:
        children = [
            {
                "EventCode": c["code"],
                "EventImageCode": c.get("image", f"{g['url']}-{c['code'].lower()}-1789"),
                "EventType": "MT",
                "EventLanguage": c.get("language", "Telugu"),
                "EventStatus": "NS",
                "EventName": c.get("name", g["title"]),
                "EventDimension": c.get("dimension", "2D"),
                "EventURL": c.get("url", g["url"]),
                "EventDate": "2026-09-10",
            }
            for c in g["children"]
        ]
        events.append({
            "EventGroup": g.get("group", "EG00000001"),
            "EventTitle": g["title"],
            "EventCode": g["children"][0]["code"],
            "EventURLTitle": g["url"],
            "ChildEvents": children,
        })
    return {
        "moviesData": {"BookMyShow": {"arrLanguages": [], "arrEvents": events}},
        "preferredLanguages": None,
        "cinemas": {"BookMyShow": {"aiVN": {"venues": [], "error": None}}},
    }


#: A film listed in two languages with premium-format variants in each — the
#: exact shape that made a naive parser emit six rows for one movie.
QUICKBOOK_HYD = build_quickbook([
    {
        "title": "Mandaadi", "url": "mandaadi", "children": [
            {"code": "ET00514261", "language": "Telugu", "dimension": "2D"},
            {"code": "ET00516384", "language": "Telugu", "dimension": "EPIQ"},
            {"code": "ET00516197", "language": "Telugu", "dimension": "DOLBY CINEMA 2D"},
            {"code": "ET00442702", "language": "Tamil", "dimension": "2D"},
            {"code": "ET00516312", "language": "Tamil", "dimension": "HDR By Barco"},
        ],
    },
    {
        "title": "Hanuman Ansh", "url": "hanuman-ansh", "children": [
            {"code": "ET00507738", "language": "Hindi", "dimension": "2D"},
        ],
    },
])

#: Detail requests one full sync of QUICKBOOK_HYD makes: every row's base
#: event *plus* its premium-format siblings (Telugu 2D + EPIQ + Dolby Cinema,
#: Tamil 2D + HDR, Hindi 2D). Six, not three, because a sibling event's
#: theatres are not in the base event's answer — see
#: ``platforms.bookmyshow._primary_children``.
DETAIL_REQUESTS_HYD = 6
#: Which of those six reads are premium siblings, in the order a sync makes
#: them: Telugu 2D, EPIQ, Dolby Cinema 2D, Tamil 2D, HDR By Barco, Hindi 2D.
_HYD_SIBLING_READS = (False, True, True, False, True, False)


def hyd_detail(payload: dict) -> list[dict]:
    """The answers to a full detail sync of QUICKBOOK_HYD: ``payload`` for
    each row's base event and an empty listing for each premium sibling.

    BookMyShow answers a sibling event with that event's own theatres, never
    the base event's; replaying the base payload there would claim every
    theatre is also listed in EPIQ, Dolby Cinema 2D and HDR By Barco — which
    a show now keeps (``Showtime.event_format``) beside its screen's name.
    """
    return [build_payload([]) if sibling else payload for sibling in _HYD_SIBLING_READS]


# ──────────────────────────────────────────────────────────────────────────
# No network Git, for pytest and every process it starts
# ──────────────────────────────────────────────────────────────────────────
#: Git honours ``GIT_ALLOW_PROTOCOL`` in every command and every process that
#: inherits the environment — the worker's ``_git``, a raw ``subprocess``
#: call, a child Python — so with only ``file`` allowed, push, fetch, pull,
#: clone and ls-remote over https/ssh/git are refused inside Git, before any
#: connection, whatever repository or URL they name. Local paths and
#: ``file://`` remotes (the temporary bare repositories the Git tests use)
#: keep working, and read-only commands (``remote -v``, ``status``, ``log``)
#: are untouched. A segment test once pushed a checkout's HEAD to the real
#: main branch; this is what makes that impossible.
GIT_GUARD = {"GIT_ALLOW_PROTOCOL": "file", "GIT_TERMINAL_PROMPT": "0"}


def pytest_configure(config):
    os.environ.update(GIT_GUARD)
    # In the suite's own process only: a child that imports this file in a
    # throwaway checkout (tests/side_by_side_child.py) may write that one's.
    sys.addaudithook(_refuse_real_data)


@pytest.fixture(autouse=True)
def no_network_git(monkeypatch):
    """Re-applied for every test, so a test that edits the environment
    cannot carry a weakened guard into the next one."""
    for name, value in GIT_GUARD.items():
        monkeypatch.setenv(name, value)


# ── The page BookMyShow serves ───────────────────────────────────────────
#
# The adapter reads a film's booking page. The suite's fake sessions answer a
# question (event, date, city) with a listing, which is what matters to most
# tests; this puts the question back into words for them and delivers the
# listing inside a page, as BookMyShow does. An answer that is not a listing
# (an error, a block page, a page a test wrote itself) passes unchanged.

_PAGE = re.compile(r"^https://in\.bookmyshow\.com/movies/([a-z-]+)/(?:[^/]+/)?buytickets/(ET\w+)(?:/(\d{8}))?$")


def showtimes_page(payload: dict, event: str, date: str = "", region: str = "HYD") -> str:
    question = f"fetchPrimaryDynamic-{event}---{date}-{region}-"
    state = {"showtimesFunctionalApi": {"queries": {question: {"status": "fulfilled", "data": payload}}}}
    return (f"<!doctype html><html><head><title>Showtimes</title></head><body>"
            f"<script>window.__INITIAL_STATE__ = {json.dumps(state)}</script></body></html>")


class _AsPage:
    def __init__(self, answer, text: str):
        self._answer, self.text = answer, text

    def __getattr__(self, name):
        return getattr(self._answer, name)


class _PageSession:
    def __init__(self, inner):
        self._inner = inner

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def get(self, url, headers=None, params=None, timeout=None, **kwargs):
        from platforms.bookmyshow import region_for

        asked = _PAGE.match(url)
        if not asked:
            return self._inner.get(url, headers=headers, params=params, timeout=timeout, **kwargs)
        city, event, date = asked[1], asked[2], asked[3] or ""
        region = region_for(city)[0]
        answer = self._inner.get(url, headers=headers, timeout=timeout, **kwargs,
                                 params={"eventCode": event, "dateCode": date, "regionCode": region})
        try:
            listing = answer.json() if getattr(answer, "status_code", None) == 200 else None
        except Exception:  # noqa: BLE001 - not a listing
            listing = None
        if not isinstance(listing, dict) or not ({"data"} & set(listing)):
            return answer
        return _AsPage(answer, showtimes_page(listing, event, date, region))


def as_pages(session):
    """``session``, answering for booking pages. For a fake that a fixture
    does not reach: one in another process, or put in place afterwards."""
    return session if isinstance(session, _PageSession) else _PageSession(session)


@pytest.fixture(autouse=True)
def the_city_list_is_asked_for(monkeypatch):
    """Production does not ask for it yet (``platforms.access``); how it is
    read stays tested. ``tests/test_city_list_off.py`` tests the switch."""
    from platforms import access

    monkeypatch.setattr(access, "CITY_LIST_VERIFIED", True)
    monkeypatch.setattr(access, "CITY_LIST_NOT_BY", ())
    monkeypatch.setattr(access, "CATALOGUE_MAY_ASK", True)


@pytest.fixture(autouse=True)
def no_owners_word_yet(monkeypatch):
    """The suite lives in September: the owner's word of a later day would
    cover every refusal in it. Tests of it set their own; what production
    ships is read from the source (``tests/test_owner_stop.py``)."""
    from platforms import access

    monkeypatch.setattr(access, "RESUME_REFUSALS_UNTIL", "")


@pytest.fixture(autouse=True)
def listings_come_in_pages(monkeypatch):
    from platforms.bookmyshow import BookMyShowProvider

    made = BookMyShowProvider.__init__

    def init(self, *args, **kwargs):
        made(self, *args, **kwargs)
        self._session = as_pages(self._session)

    monkeypatch.setattr(BookMyShowProvider, "__init__", init)
