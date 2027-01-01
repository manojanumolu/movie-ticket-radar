"""Movie Ticket Radar — Streamlit front end.

Flow (ticketradar-ui-design-system-2, led by location):

    1 Location → 2 Movie → 3 Theatres → 4 Formats → 5 Monitoring → START

The user never sees a BookMyShow URL, an event code, or anything about how
the data got here. They pick a city, and the movies showing in it are already
there — synced into ``data/catalogue.json`` by a scheduled GitHub Action,
because BookMyShow's bot check cannot be relied on to answer a browser-facing
host. ``ui/flow.py`` owns the wizard; this module owns the page and the rail.

The app only ever *configures* monitoring and *reports* what the worker saw.
It never claims a check happened: every timestamp on screen comes from
``data/state.json``, which only the worker writes. What it *does* do, the
moment a monitor is saved, is ask the worker to run right now — so the first
check is a minute away, not the next time GitHub's scheduler gets round to it.

Speed
-----
A Streamlit interaction is a rerun of this whole script, so a rerun has to be
cheap. Three things keep it so: the catalogue is parsed once per file
(``ui.catalogue_view``), the GitHub read-through that keeps "Last checked"
honest runs off the request thread after the first paint, and the Settings
page's GitHub probe is cached. Nothing here makes a BookMyShow request.
"""

from __future__ import annotations

import os
import threading

import streamlit as st

st.set_page_config(
    page_title="TicketRadar — Movie Ticket Monitor",
    page_icon="🎟️",
    layout="wide",
    # "auto": open on a desktop, an overlay a phone opens from the top-left —
    # "expanded" would pin a 244px sidebar over a 390px page.
    initial_sidebar_state="auto",
)

# Before any project import: a deploy pulled into the running server leaves
# the old ``ui.*``/``monitor.*`` modules loaded under the new app.py unless
# a session happened to rerun after it (see ui/stale_modules.py).
from ui import stale_modules as _stale_modules  # noqa: E402

_stale_modules.drop_stale()

from auth import firebase  # noqa: E402
from auth.firebase import AuthError  # noqa: E402
from auth import session as auth_session  # noqa: E402
from auth.gate import app_container, require_user  # noqa: E402
from config.firestore import FirestoreError  # noqa: E402
from config.locations import get_location  # noqa: E402
from config.version import VERSION  # noqa: E402
from config.store import (  # noqa: E402
    github_status,
    github_token,
    sync_from_github,
)
from datetime import datetime, timedelta  # noqa: E402
from config.timezone import fmt_datetime, fmt_time, now_ist, parse_iso  # noqa: E402
from monitor import catalogue  # noqa: E402
from monitor import dispatch as dispatcher  # noqa: E402
from monitor import engine  # noqa: E402
from monitor import policy  # noqa: E402
from monitor.models import (  # noqa: E402
    ANY_FORMAT,
    ENGINE_V3,
    Monitor,
    MonitorStatus,
    TheatreTarget,
    Venue,
    category_display,
)
from monitor import state as state_store  # noqa: E402
from monitor.state import (  # noqa: E402
    MonitorLimitError,
    MonitorState,
    Scope,
    delete_monitor,
    EXTENSION_DAYS,
    expire_due_monitors,
    extend_monitor_by,
    load_monitors,
    load_settings,
    record_history,
    stop_monitor,
)
from notifications.email import NotificationError, is_configured, send_account_test_email  # noqa: E402
from platforms import PLATFORMS, access, is_enabled  # noqa: E402
from ui import account  # noqa: E402
from ui import avatar  # noqa: E402
from ui import live_poll  # noqa: E402
from ui import save_errors  # noqa: E402
from ui import detail  # noqa: E402
from ui import engine_panel  # noqa: E402
from ui import explorer  # noqa: E402
from ui import home  # noqa: E402
from ui import catalogue_schedule as schedule  # noqa: E402
from ui import catalogue_health  # noqa: E402
from ui import catalogue_view as cv  # noqa: E402
from ui import components as C  # noqa: E402
from ui import flow  # noqa: E402
from ui import widget_state  # noqa: E402
from ui.theme import inject  # noqa: E402

_stale_modules.remember()

APP_VERSION = VERSION

inject()


def local_json_store_allowed() -> bool:
    """Development only: ``TICKETRADAR_LOCAL_JSON_STORE=1`` lets a signed-in
    session keep its data in the local ``data/*.json`` files (never mirrored
    to GitHub) on a machine that has Firebase sign-in configured but no
    Firestore. A deployment never sets it, and without it such a host fails
    closed rather than store anyone's monitors outside Firestore."""
    return os.environ.get("TICKETRADAR_LOCAL_JSON_STORE", "").strip() == "1"


def _scope() -> Scope | None:
    """Whose data a store call is for: the signed-in Firebase account, read
    from Streamlit's own session (so it is right for the thread asking),
    in the configured Firebase project. None → nobody signed in, or no
    project configured (tests, a laptop without secrets) → the JSON files."""
    # Firebase Authentication and Firestore are separate products. A project
    # id alone must not switch a working login deployment to Firestore before
    # its database and rules have been provisioned.
    enabled = os.environ.get("TICKETRADAR_FIRESTORE_ENABLED", "").strip().lower()
    if enabled not in {"1", "true", "yes", "on"}:
        try:
            enabled = str(st.secrets.get("firestore", {}).get("enabled", "")).strip().lower()
        except Exception:  # noqa: BLE001 - no secrets file in tests/local runs
            enabled = ""
    user = auth_session.current_user()
    project = firebase.config().project_id
    if user is None:
        return None
    return Scope(project, user.uid, auth_session.id_token,
                 firestore_enabled=enabled in {"1", "true", "yes", "on"},
                 # Firebase's account record said so at sign-in; nothing on a
                 # page can. Lifts the active-monitor limit, nothing else.
                 admin=user.admin,
                 # The verified address on that same record: where this
                 # person's alerts go, and the only place they can go.
                 email=user.email,
                 # A host with Firebase sign-in is a real deployment: its
                 # users' data lives in Firestore or nowhere — never in the
                 # repository's (public) JSON files. Only a developer's
                 # machine may opt into the local, never-mirrored JSON view.
                 deployment=firebase.is_configured() and not local_json_store_allowed())


state_store.set_scope_provider(_scope)


# ──────────────────────────────────────────────────────────────────────────
# Session
# ──────────────────────────────────────────────────────────────────────────
def flash(kind: str, message: str) -> None:
    st.session_state["flash"] = (kind, message)


QUOTA_MESSAGE = ("TicketRadar has reached its database's free daily limit, so this page can't load just "
                 "now. Nothing is lost: your monitors and their history are saved. The limit resets at "
                 "1:30 PM IST (midnight Pacific).")


def _quota_exhausted(exc: Exception) -> bool:
    """Firestore refused for its daily quota (HTTP 429 RESOURCE_EXHAUSTED)."""
    return isinstance(exc, FirestoreError) and (exc.status == 429 or exc.reason == "RESOURCE_EXHAUSTED")


def drain_flash() -> None:
    payload = st.session_state.pop("flash", None)
    if not payload:
        return
    kind, message = payload
    # The design's own voice for feedback; st.warning/st.error stay for the
    # tests' sake and are restyled by the theme.
    if kind == "warning":
        st.warning(message)
    elif kind == "error":
        st.error(message)
    else:
        C.flash(kind, message)


def mirrored() -> bool:
    return bool(github_token())


_refresh_lock = threading.Lock()
_refresh_thread: threading.Thread | None = None


def refresh_from_github() -> None:
    """Pull the worker's latest observations without holding up the rerun.

    The read-through is rate-limited inside ``sync_from_github`` and is what
    keeps "Last checked" honest on a host whose checkout may be behind. It
    costs one to three GitHub round trips, which is exactly the delay that
    made switching pages feel slow — so after the first paint of a session
    it runs on a background thread and the *next* rerun (every click is one)
    sees the fresh files. The data on screen is still only ever the worker's
    own; it is at most one interaction staler than before.
    """
    global _refresh_thread
    if state_store.backend_name() == "firestore" or auth_session.current_uid():
        # Firestore is read directly. And a signed-in person's JSON view
        # (a developer's machine) is never mirrored to the repository, so
        # pulling the repository's files over it would only erase it.
        return
    if not st.session_state.get("_synced_once"):
        # The first paint waits, so a fresh tab never shows a stale monitor.
        sync_from_github()
        st.session_state["_synced_once"] = True
        return
    with _refresh_lock:
        if _refresh_thread is not None and _refresh_thread.is_alive():
            return
        _refresh_thread = threading.Thread(target=sync_from_github, name="tr-read-through",
                                           daemon=True)
        _refresh_thread.start()


#: The last view this session drew, with the UID it was read for.
VIEW_KEY = "_tr_view_snapshot"
#: What the Apps Script engine last said of itself (``monitor.engine``), read
#: with the page; None while it is switched off or has never run.
ENGINE_KEY = cv.STATUS_KEY

#: The only pages that show history: Home (the rail's "Recent history") and
#: History. Everywhere else the read is skipped — on Firestore it is a query
#: over every one of the account's history records, sorted to keep 50.
HISTORY_PAGES = frozenset({"Home", "History"})


def load_view(page: str = "Home"):
    """Persisted config + state + settings, expiring anything past its end time.

    Expiry runs here as well as in the worker, so a monitor can never look
    alive in the UI merely because no run has happened yet.

    The four reads go out together (``load_many``). They have no order between
    them, and on Firestore each one is a network round trip — fetched one
    after another they were the largest part of what every click cost.

    A run the wizard asked for skips the read entirely. Picking a city, a
    film, a theatre, a format or an interval changes only this session's own
    picks (``ui.flow.mark_ui_only``); nothing stored moved, so the page draws
    the snapshot it drew a moment ago. The store's own read cache lapses
    after five seconds, which is less than the time it takes to look at a
    poster — so browsing films was paying for four network round trips per
    click for records that could not have changed. The snapshot is keyed on
    the UID it was read for and never survives a sign-out (the session is
    wiped), and every write — starting, stopping, extending or deleting a
    monitor, saving settings, choosing an avatar — goes through a run that
    was never marked, so it is read fresh exactly as before. The rail's live
    card is unaffected either way: it re-reads the states that can have changed
    on its own one-minute fragment (``ui.live_poll``).
    """
    needs_history = page in HISTORY_PAGES
    if st.session_state.pop(HOME_REFRESH_KEY, False):
        # The rail fragment saw Home's status change: draw the same fresh state.
        flow.take_ui_only()
        state_store.invalidate_cache("state")
    elif flow.take_ui_only():
        snapshot = st.session_state.get(VIEW_KEY)
        if (isinstance(snapshot, tuple) and snapshot[0] == auth_session.current_uid()
                and (snapshot[1][2] is not None or not needs_history)):
            return snapshot[1]
    refresh_from_github()
    kinds = ("monitors", "state", "history", "settings") if needs_history else ("monitors", "state", "settings")
    if engine.enabled():
        kinds += ("engine",)
    data = state_store.load_many(*kinds)
    monitors, _ = expire_due_monitors(data["monitors"], mirror=mirrored())
    # The engine's own word over the stored records (monitor.engine.overlay):
    # a record is written when something changes, not at every check.
    st.session_state[ENGINE_KEY] = engine.read_status(data.get("engine"))
    states = engine.overlay(monitors, data["state"], st.session_state[ENGINE_KEY]) if engine.enabled() else data["state"]
    # ``None``: not read on this page (never an empty history standing in for it).
    view = (monitors, states, data.get("history"), data["settings"])
    st.session_state[cv.ADDED_KEY] = list(data["settings"].get(engine_panel.ADDED_FILMS) or []) if isinstance(data["settings"], dict) else []
    st.session_state[VIEW_KEY] = (auth_session.current_uid(), view)
    return view


@st.cache_data(ttl=300, show_spinner=False)
def cached_github_status() -> tuple[bool, str]:
    """Settings-page probe. One GitHub round trip per five minutes, not per click."""
    return github_status()


# ──────────────────────────────────────────────────────────────────────────
# Sidebar
# ──────────────────────────────────────────────────────────────────────────
PAGES = ["Home", "Showtime Explorer", "My Monitors", "History", "Settings"]


def sidebar(active_count: int) -> str:
    """The navigation. Its five option labels never change.

    The active-monitor count next to *My Monitors* used to be part of the
    option's label (``format_func`` → "My Monitors `3`"). Streamlit 1.64
    keeps a radio's state in the browser as the *formatted label*, so the
    moment the count changed — stopping a monitor, one expiring, starting
    one — the browser's stored selection no longer matched any option, and
    the next click's rerun reset the radio to its default: Home. That is the
    "stop a few monitors and land on Home" bug, reproduced in a real browser.
    The count is now drawn by the theme from a CSS variable instead, so the
    badge looks the same and the option's identity is just "My Monitors".
    """
    with st.sidebar:
        badge = f'"{active_count}"' if active_count else "none"
        C.logo(css=f":root{{--tr-nav-count:{badge};}}")
        choice = st.radio("Navigation", PAGES, key="page", label_visibility="collapsed")
        C.html(
            '<div class="tr-side-foot">'
            '<div class="tr-quote">“Good movies find their audience. '
            "You just have to be faster.”</div>"
            f'<div class="tr-version"><span>V{APP_VERSION}</span>'
            f"<span>{C.e(get_location(st.session_state.get('location') or 'hyderabad').name.upper())}</span></div>"
            "</div>"
            # The rail's film mechanism: Home's own reel drawing, twice —
            # behind the navigation and below the footer — joined by a strip
            # of film down the rail's empty right-hand gutter (``home.rail_rig``).
            # Carried in this block so it adds no element (and no gap) to
            # the rail; the theme fixes it behind everything and clips it to
            # the rail (``.tr-side-ambience``).
            '<div class="tr-side-ambience" aria-hidden="true">'
            + home.rail_rig()
            + "</div>"
        )
        return choice


def open_account_settings() -> None:
    """The account menu's "Account settings": the existing Settings page,
    until a dedicated account page exists. Runs as an ``on_click``, before
    the nav radio is drawn, so the radio can be moved."""
    st.session_state["page"] = "Settings"


DELETE_KEY = "acct_delete_open"
#: Typed into the confirmation box before the destructive button does anything.
DELETE_WORD = "DELETE"


def ask_delete_account() -> None:
    """An ``on_click``: open the confirmation panel. Nothing is deleted here."""
    st.session_state[DELETE_KEY] = True


def cancel_delete_account() -> None:
    st.session_state[DELETE_KEY] = False
    st.session_state.pop("acct_delete_word", None)


def delete_account_panel() -> None:
    """The confirmation for a destructive, irreversible action.

    Deliberately two gates: the word DELETE has to be typed, and only then does
    the red button do anything. Whose account is deleted is decided by
    ``auth.session`` from the signed-in Firebase user — nothing on this page
    names an account.
    """
    user = auth_session.current_user()
    if user is None or not st.session_state.get(DELETE_KEY):
        return
    with st.container(border=True, key="trcard_delacct"):
        C.html(
            '<div class="tr-danger">'
            '<div class="t">Delete your account?</div>'
            '<div class="s">This permanently deletes your TicketRadar account and its personal '
            f'data — your monitors, their history and your settings — for <b>{C.e(user.email)}</b>. '
            'Your alerts stop immediately. <b>This action cannot be undone.</b></div></div>'
        )
        C.html('<div class="tr-field-label">Type DELETE to confirm</div>')
        typed = st.text_input("Type DELETE to confirm", key="acct_delete_word",
                              placeholder=DELETE_WORD, label_visibility="collapsed")
        armed = (typed or "").strip().upper() == DELETE_WORD
        a, b = st.columns(2, gap="small")
        a.button("Cancel", key="acct_delete_cancel", use_container_width=True,
                 on_click=cancel_delete_account)
        if b.button("Delete account", key="acct_delete_confirm", use_container_width=True,
                    type="primary", disabled=not armed, icon=":material/delete_forever:"):
            try:
                removed = auth_session.delete_account()
            except AuthError as exc:
                # Firebase can require a recent sign-in for a destructive change.
                # Say so; never work around it.
                st.session_state[DELETE_KEY] = False
                flash("error", str(exc))
            else:
                print(f"[app] account deleted; removed {removed}", flush=True)
            st.rerun()
        if not armed:
            st.caption(f"Type {DELETE_WORD} above to enable the button.")


def account_bar(settings: dict | None = None) -> None:
    """The account control, top-right of the main content: who Firebase
    says you are — never a name the browser supplied — as a compact chip
    that opens a small menu with Change avatar, Account settings, Delete
    account and Sign out. It is part of the TicketRadar page, not the
    sidebar and not Streamlit's toolbar. The face on the chip is the
    avatar chosen in ``settings`` (``ui.avatar``), else the initial.

    Two things vary, and both from the same fact — Firebase's ``admin``
    claim on this session's account record (``ui.account.is_admin``), which
    lives in server-side session state and which no page can set. The admin
    keeps the same display-name hierarchy as every other account, with a
    small green admin badge beside it.
    An ordinary member sees Change avatar, Account settings, Sign out and
    Delete account — the menu it has always had. The label changes nothing
    about authorization: every gate still asks the claim itself.
    """
    user = auth_session.current_user()
    if user is None:
        return
    settings = settings or {}
    admin = account.is_admin(user)
    name = account.display_name(user, settings)
    with st.container(key="tracct_top"):
        C.html(
            '<div class="tr-acct-chip">'
            f'{avatar.mark(user, settings)}'
            f'<div class="n">{C.e(account.chip_label(user, settings))}</div>'
            + ('<span class="tr-admin-tag" title="This is the admin account">ADMIN</span>'
               if admin else '')
            + f'<div class="chev">{C.icon("chevron", 14, "currentColor", "2")}</div></div>'
        )
        with st.popover("Account", key="acct_menu"):
            C.html(
                '<div class="tr-acct-menu">'
                f'{avatar.mark(user, settings, cls="av big")}'
                f'<div><div class="n">{C.e(name)}'
                + ('<span class="tr-admin-tag">ADMIN</span>' if admin else '')
                + f'</div>'
                f'<div class="m">{C.e(user.email)}</div></div></div>'
            )
            st.button("Change avatar", key="acct_avatar", use_container_width=True,
                      icon=":material/face:", on_click=avatar.open_picker, args=(settings,),
                      help="Pick the character that stands for you")
            st.button("Account settings", key="acct_settings", use_container_width=True,
                      icon=":material/manage_accounts:", on_click=open_account_settings,
                      help="Change your display name and where alerts go")
            if st.button("Sign out", key="auth_signout", use_container_width=True, icon=":material/logout:",
                         help="Sign out of TicketRadar in this browser"):
                auth_session.sign_out()
                st.rerun()
            # Destructive, so it is set apart from the ordinary actions.
            C.html('<div class="tr-acct-sep"></div>')
            st.button("Delete account", key="acct_delete", use_container_width=True,
                      icon=":material/delete_forever:", on_click=ask_delete_account,
                      help="Permanently delete your TicketRadar account and its data")


# ──────────────────────────────────────────────────────────────────────────
# Starting a monitor
# ──────────────────────────────────────────────────────────────────────────
def start_monitor(interval: int, until, email: str, start_now: bool,
                  date_codes: list[str] | None = None,
                  settings: dict | None = None,
                  categories: list[str] | None = None, show_time: str = "",
                  watch: dict | None = None, screens: dict[str, str] | None = None) -> None:
    """Save a monitor and get its first check moving.

    ``settings`` is the page's already-loaded settings. It is passed in rather
    than read again: this runs in the middle of the same script run that
    loaded them, and on Firestore reading them a second time is another
    network round trip for data already in hand.
    """
    # Where the alert goes is not the page's to say: the signed-in account's
    # verified address, from Firebase's record. Whatever ``email`` the form
    # carried is ignored.
    user = auth_session.current_user()
    try:
        email = policy.normalise_recipient(user.email if user is not None else "")
    except policy.InvalidRecipient:
        email = ""
    slug = st.session_state.get("location", "")
    movie_id = st.session_state.get("movie_id", "")
    entry = cv.entry(movie_id, slug)
    # Listed theatres and theatres being watched for release alike: the
    # worker matches on the venue code either way, and a theatre that isn't
    # listed yet simply reads THEATRE_NOT_AVAILABLE until the day it is.
    venues = {v.code: v for v in cv.selected_venues(movie_id, slug, st.session_state.get("theatres", []))}
    codes_chosen = st.session_state.get("theatres", [])
    capable = {code: (*cv.capabilities(slug, [code])[code], *cv.seen_formats(slug, [code])[code])
               for code in codes_chosen}
    formats: dict[str, list[str]] = st.session_state.get("formats", {})

    problems = []
    if entry is None:
        problems.append("pick a movie")
    elif not is_enabled(catalogue.movie_from_entry(entry).platform):
        # Refused here, whatever the page carried: a platform that is switched
        # off gets no monitors.
        problems.append("that platform isn't available yet")
    if not st.session_state.get("theatres"):
        problems.append("pick at least one theatre")
    if until <= now_ist():
        problems.append("choose an end time in the future")
    elif not policy.until_allowed(until):
        problems.append(f"choose an end time within {policy.MAX_MONITOR_DAYS} days")
    if not email:
        problems.append("your account has no usable email address for alerts")
    # A format the theatre has never been seen to run is not a target, it is
    # a typo's worth of stale state — refused here, on the server, whatever
    # the page showed. A format the theatre runs but this movie has not
    # listed there *yet* is exactly what a release monitor waits for, and
    # passes; so does Any format; so does a theatre whose formats the
    # catalogue does not know at all (nothing reliable to check against).
    # Existing monitors are never touched by this: it only guards creation.
    for code in st.session_state.get("theatres", []):
        venue = venues.get(code)
        if venue is None:
            continue
        unknown = flow.unknown_formats(venue, formats.get(code) or [ANY_FORMAT], capable.get(code, ()),
                                       cv.release_watch_formats(movie_id, slug))
        if unknown:
            problems.append(f"{venue.name} isn't known to run {', '.join(unknown)} — pick a format it lists")
    # The engine checks new monitors while it is switched on (monitor.engine);
    # a theatre it cannot ask for would never be checked, so it is not saved.
    on_engine = engine.enabled()
    for venue in flow.unsupported([v for c, v in venues.items() if c in codes_chosen]):
        problems.append(f"{venue.name} isn't supported by the monitoring engine yet")
    if problems:
        flash("warning", "Almost — " + ", ".join(problems) + ".")
        st.rerun()

    # One target per theatre × format. They are watched independently, so a
    # theatre going live in IMAX never mutes the same theatre's 2D screen,
    # let alone a different theatre.
    targets = []
    for code in st.session_state["theatres"]:
        venue = venues.get(code)
        if venue is None:
            continue
        for fmt in formats.get(code) or [ANY_FORMAT]:
            targets.append(
                TheatreTarget(venue_code=venue.code, venue_name=venue.name, area=venue.area, fmt=fmt,
                              screen=(screens or {}).get(venue.code, "") if on_engine else "")
            )
    if not targets:
        flash("warning", "Pick at least one format.")
        st.rerun()

    movie = catalogue.movie_from_entry(entry)
    category_watch_allowed = auth_session.is_admin() and movie.platform == "bookmyshow"
    monitor = Monitor(
        movie=movie,
        targets=targets,
        interval_minutes=interval,
        monitor_until=until,
        notify_email=email,
        start_immediately=start_now,
        date_codes=list(date_codes or []),
        # Ownership: the verified Firebase UID, nothing typed on this page.
        owner_uid=auth_session.current_uid(),
        # A category watch is the administrator's alone: whatever the page
        # carried, only the admin claim — Firebase's record — lets it through.
        # It reads BookMyShow's seat categories, so it is BookMyShow's alone too.
        categories=[c for c in (categories or []) if c] if category_watch_allowed else [],
        show_time=(show_time or "").strip() if category_watch_allowed else "",
        engine=ENGINE_V3 if on_engine else "",
        watch=dict(watch or {}) if on_engine else {},
    )
    # 1. Persist. In Firestore the monitor is the signed-in person's and the
    #    worker reads it from there; with the JSON store it is mirrored to
    #    the repo, and that commit is itself what starts the worker (the
    #    workflow listens for pushes to data/monitors.json).
    if start_now:
        monitor.first_check_requested_at = now_ist()
    # Saving, mirroring and asking the worker to start take a second or
    # three: the radar over a dimmed page says so (it stays invisible for
    # the first 600 ms, so a quick save never shows it). The rerun below
    # clears it.
    home.busy("Saving your monitor")
    try:
        state_store.upsert_monitor(monitor, mirror=mirrored())
    except (MonitorLimitError, policy.MonitorNotAllowed) as exc:
        # Refused in the store, before anything was written — the button
        # above is only a courtesy; this is the guard.
        flash("error", str(exc))
        st.rerun()
    except (FirestoreError, state_store.StoreWriteError) as exc:
        # The write was refused or never confirmed. The commit is one atomic
        # write of this monitor alone, so nothing was saved: say so, start
        # nothing, record no history, and keep the wizard's choices so it can
        # be corrected and saved again — never Streamlit's error page under a
        # spinner. Status and canonical reason only: the log is not private.
        print(f"[app] monitor not saved: {type(exc).__name__} {getattr(exc, 'status', '')} "
              f"{getattr(exc, 'reason', '')} interval={interval}", flush=True)
        flash("error", save_errors.save_failure_message(exc, interval))
        st.rerun()
    # A signed-in person's monitor is never committed to the repository (it
    # is public), so no commit starts the worker: the dispatch below does.
    mirror = {"committed": False, "error": ""}
    record_history(monitor, "CREATED", "Monitor created.", mirror=mirrored())

    # 2. Make sure a check is actually on its way. The commit above triggers
    #    the workflow by itself; a workflow_dispatch is tried as well when the
    #    commit didn't happen (or as belt-and-braces when the token allows).
    #    If *neither* worked, that is a problem and is shown as one — never as
    #    "waiting for first check".
    started_by = ""
    reasons: list[str] = []
    if start_now:
        if mirror.get("committed"):
            started_by = "push"
        elif mirror.get("error"):
            reasons.append(f"Saving the monitor to GitHub failed — {mirror['error']}")
        ok, why = request_check(monitor.id)
        if ok:
            started_by = started_by or "dispatch"
        elif not started_by:
            reasons.append(f"Starting the {'engine' if on_engine else 'worker'} on demand failed — {why}")
        if not started_by:
            # Only that, on the stored record: written whole it would undo what
            # was changed meanwhile, and bring a deleted monitor back.
            state_store.record_first_check_problem(monitor.id, " ".join(reasons) or "Unknown reason.", mirror=mirrored())

    where = (f"Watching **{monitor.movie.title}** across {len(targets)} theatre/format "
             f"combination(s), every {interval} minute{'s' if interval != 1 else ''}, until {fmt_datetime(until)}"
             + (f", shows on {monitor.date_range_label}" if monitor.date_range_label else "") + ".")
    if started_by and on_engine:
        flash("success", f"{where} {why} The card says so when the first valid answer is in.")
    elif started_by:
        flash("success", where + " First check is starting now.")
    elif start_now:
        flash("error", where + " PROBLEM: the first check could not be started — see the "
              "monitor card for the reason.")
    else:
        flash("success", where + (" The engine finds it within a minute." if on_engine else " The scheduled worker will pick it up."))

    # The monitor is saved; nothing about it belongs in the wizard any more.
    # Applied at the top of the next run (widget keys are on screen now), so
    # the next monitor starts from a clean step 1 with only the city kept.
    flow.request_reset()
    st.rerun()


# ──────────────────────────────────────────────────────────────────────────
# Problems
# ──────────────────────────────────────────────────────────────────────────
def request_check(monitor_id: str = "") -> tuple[bool, str]:
    """Ask the worker for a check now — through ``monitor.dispatch``, which
    decides on the server whether this person may (their own running
    monitor; every monitor only for the admin)."""
    try:
        return dispatcher.check_now(monitor_id)
    except dispatcher.DispatchNotAllowed as exc:
        return False, str(exc)


def retry_check(monitor: Monitor) -> None:
    """Ask for a check again and clear a stale problem if that worked."""
    home.busy("Asking the worker to check again")
    try:
        ok, msg = dispatcher.check_now(monitor.id)
    except dispatcher.DispatchNotAllowed as exc:
        # Refused before anything was attempted (asked again too soon, or the
        # monitor is no longer running): nothing went wrong with the monitor.
        flash("warning", str(exc))
        st.rerun()
    try:
        # Only the retry fields, on the stored record — never this card's
        # copy, which may be older than an extension or a discovered event.
        stored = state_store.record_retry(monitor.id, ok=ok, message=msg, mirror=mirrored())
        if stored is None:
            flash("warning", "That monitor is no longer here.")
        elif ok:
            flash("success", msg if monitor.on_engine else "Retry requested — the worker is checking again.")
        else:
            flash("error", f"PROBLEM: {msg}")
    except (MonitorLimitError, policy.MonitorNotAllowed) as exc:
        # A monitor saved before today's limits (Phase 5) can no longer be
        # saved as it is: say why, as Create and Extend do, rather than end
        # on Streamlit's error page. Stop and Delete still work on it.
        flash("error", str(exc))
    except (FirestoreError, state_store.StoreWriteError) as exc:
        print(f"[app] retry not recorded: {type(exc).__name__} {getattr(exc, 'status', '')}", flush=True)
        flash("error", ("The check was requested, but" if ok else "The check could not be requested, and")
              + " saving that on the monitor failed. Refresh My Monitors before trying again.")
    st.rerun()


def problem_panel(monitor: Monitor, state: MonitorState) -> None:
    """A red PROBLEM OCCURRED button; pressing it opens the actual causes."""
    problems = C.problems_for(monitor, state)
    if not problems:
        return
    key = f"show_problem_{monitor.id}"
    label = f"!  PROBLEM OCCURRED ({len(problems)})" if len(problems) > 1 else "!  PROBLEM OCCURRED"
    if st.button(label, key=f"prob_{monitor.id}", use_container_width=True,
                 help="See what went wrong, and retry"):
        st.session_state[key] = not st.session_state.get(key, False)
    if st.session_state.get(key):
        C.problem_card(problems)
        if st.button("Retry now", key=f"retry_{monitor.id}", use_container_width=True, icon=":material/refresh:",
                     help="Ask the background worker to check this monitor again now"):
            retry_check(monitor)


# ──────────────────────────────────────────────────────────────────────────
# Right rail
# ──────────────────────────────────────────────────────────────────────────
#: What Home last drew for the hero radar and the live banner (see
#: ``home_live_status``), so the rail's 30-second fragment can tell when it
#: has gone out of date.
HOME_STATUS_KEY = "_tr_home_status"
#: Set by the rail fragment when it asks for a whole-app run because Home's
#: status changed: that run's ``load_view`` reads state fresh (once), so it
#: draws what the fragment saw. The fragment itself never touches the cache.
HOME_REFRESH_KEY = "_tr_home_refresh"


def _renewal_pending(exc: BaseException) -> bool:
    """The session's ID token has expired and could not be renewed just now
    (``auth.session.TokenUnavailable``): raised directly where the token is
    read outside the Firestore client (the parallel page read), or wrapped by
    the client as exactly this credential failure. Anything else — another
    credential failure, a real Firestore error — is not this, and surfaces."""
    if isinstance(exc, auth_session.TokenUnavailable):
        return True
    return isinstance(exc, FirestoreError) and "credential unavailable (TokenUnavailable)" in str(exc)


def _home_status_changed(fresh_states: dict[str, MonitorState]) -> bool:
    """See ``home.status_changed``: this session's page, snapshot and drawn status."""
    return home.status_changed(st.session_state.get(HOME_STATUS_KEY), st.session_state.get("page"),
                               st.session_state.get(VIEW_KEY), fresh_states)


@st.fragment(run_every=live_poll.POLL_SECONDS)
def live_monitor_panel(monitor: Monitor, state: MonitorState) -> None:
    """The rail's live region, waking every minute (DESIGN-SPEC §10).

    Everything here changes underneath an open browser: the worker runs a
    check, a theatre goes AVAILABLE, "last checked" moves. The person must
    see that without pressing refresh — the whole point of watching a booking
    page for them is that they do not have to sit on it.

    So the state is re-read here rather than taken from the argument. A
    Streamlit fragment replays with the arguments it was *first* called with,
    which means ``state`` is the snapshot the page loaded minutes ago and
    re-rendering it would show the same thing for as long as the tab stayed
    open. ``state`` is still the argument because it is what the first paint
    draws and what a read failure falls back to.

    It reads only what can have changed (``ui.live_poll``): the state of each
    monitor — the rail's and every other one that can supply Home's radar or
    live banner — whose next check has come due, one document read each, and
    a due one whose state has not moved again after 1, 2, then every 5
    minutes. A wake with nothing due reads nothing. "Refresh status" reads
    them all at once. Not a page load: no monitors, no history, no settings,
    no catalogue, and nothing here disturbs the read cache those use.
    """
    snapshot = st.session_state.get(VIEW_KEY)
    sources = home.banner_sources(snapshot)
    watched = {m.id: m for m in (snapshot[1][0] if isinstance(snapshot, tuple) else []) if m.id in sources}
    watched.setdefault(monitor.id, monitor)
    at = now_ist()
    poll = live_poll.tracker(st.session_state)
    live_poll.forget_others(poll, watched)
    live_poll.seed(poll, watched.values(), {**(snapshot[1][1] if isinstance(snapshot, tuple) else {}),
                                            monitor.id: state})
    asked = live_poll.due_ids(poll, watched.values(), at, force=bool(st.session_state.pop(live_poll.FORCE_KEY, False)))
    read_failed = False
    try:
        fresh_states = state_store.load_states_for(asked) if asked else {}
        if any(m.on_engine for m in watched.values()):
            # One small document, whatever is due: how the engine is now.
            st.session_state[ENGINE_KEY] = engine.read_status(state_store.load_engine_status())
            known_now = {**poll.known, **fresh_states}
            seen = engine.overlay(watched.values(), {i: known_now[i] for i in watched if i in known_now}, st.session_state[ENGINE_KEY], at)
            fresh_states = {i: s for i, s in seen.items() if i in asked or watched[i].on_engine}
            asked = list(dict.fromkeys([*asked, *fresh_states]))
        live_poll.record(poll, watched.values(), asked, fresh_states, at)
    except (FirestoreError, auth_session.TokenUnavailable) as exc:
        read_failed = True
        live_poll.failed(poll, asked, at)
        if _quota_exhausted(exc):
            # Keep the last state on screen; the next tick tries again.
            fresh_states = {}
            st.caption("Live updates are paused: the database's free daily limit is reached.")
        elif not _renewal_pending(exc):
            raise
        else:
            # Sign-in renewal pending: keep showing the last state, judge nothing
            # new, and try again on the next tick. Never a crash, never empty.
            fresh_states = {}
            st.caption("Sign-in is being renewed — showing the last update.")
    known = {i: poll.known[i] for i in watched if i in poll.known}
    fresh = known.get(monitor.id, state)
    if not read_failed and known and _home_status_changed(known):
        # The hero radar and the live banner sit outside this fragment (their
        # layout depends on it); one whole-app run redraws them. That run reads
        # state fresh (see HOME_REFRESH_KEY), so it draws what this read saw — and,
        # with this check inline in it, agrees with itself: never a loop.
        st.session_state[HOME_REFRESH_KEY] = True
        st.rerun(scope="app")
    C.active_monitor_card(monitor, fresh, pace=achieved_pace(monitor, snapshot[1][0] if isinstance(snapshot, tuple) else []))
    problem_panel(monitor, fresh)

    # The rest of what this monitor knows — the film row, the whole
    # schedule, every target's answer and a live target's booking link —
    # sits behind one quiet action, so the card stays a card. The dialog
    # is the page's (``detail.dialog`` in ``page_home``), drawn from the
    # data the page already holds; from inside this fragment the callback
    # asks for the whole app so it appears on this run.
    # Reads every running monitor's state now, not when it next comes due.
    st.button("Refresh status", key=f"live_refresh_{monitor.id}", use_container_width=True,
              icon=":material/refresh:", on_click=st.session_state.__setitem__, args=(live_poll.FORCE_KEY, True),
              help="Read the latest check results now. The panel also updates by itself when a check is due.")
    st.button("View details", key=f"detail_{monitor.id}", use_container_width=True,
              icon=":material/open_in_full:", on_click=detail.open_detail, args=(monitor.id,),
              help="Everything this monitor knows: show dates, schedule, every theatre and format, and the booking link once tickets are live.")

    # The callback asks for a whole-app rerun (the rail's header, the live
    # card and My Monitors' count all change), exactly as the inline
    # ``st.rerun()`` it replaces did — but from a callback, before the script
    # starts, so no run is ever interrupted part-way through.
    st.button("Stop monitoring", key=f"stop_{monitor.id}", use_container_width=True, icon=":material/stop:",
              on_click=do_stop_monitor_from_rail, args=(monitor.id,),
              help="Stop checking this monitor. The background worker skips it from now on.")

    C.target_rows(monitor, fresh)


def languages_of(monitors: list[Monitor]) -> dict[str, str]:
    """monitor id -> the language of the row it watches, for history lines
    written before history recorded it. Real stored data, never a guess."""
    return {m.id: m.movie.language for m in monitors if m.movie.language}


def recent_activity(monitors: list[Monitor], history: list[dict]) -> list[dict]:
    """The rail's "Recent history": the history of the monitors that exist.

    History is the permanent record and the History page shows all of it —
    a deleted monitor's lines included, exactly as before. The rail is not
    a record; it is the current state of *this person's monitors*, and a
    monitor that has been deleted is not one of them. Its lines therefore
    stop here, at the data, before anything is drawn. Attribution is the
    ``monitor_id`` every history record carries; a record that has none
    cannot be tied to a current monitor and is left to the History page.
    """
    current = {m.id for m in monitors}
    return [item for item in history if item.get("monitor_id") in current]


def rail(monitors: list[Monitor], states: dict[str, MonitorState], history: list[dict]) -> None:
    history = recent_activity(monitors, history)
    active = [m for m in monitors if m.is_running()]
    if not active:
        C.html('<div class="tr-rail-title"><span class="tr-dot grey"></span><span>Active monitor</span></div>')
        C.empty_card()
        if history:
            with st.container(key="tr_home_history"):
                C.html('<div class="tr-rail-head" style="margin-top:18px;"><span class="tr-eyebrow">Recent history</span></div>')
                C.history_rows(history, languages=languages_of(monitors))
        return

    monitor = active[0]
    state = states.get(monitor.id, MonitorState())
    C.html(
        '<div class="tr-rail-title">'
        '<span class="tr-dot ok live big"></span>'
        '<span>Active monitor</span>'
        f'<span class="tr-count">{len(active)}</span></div>'
    )
    live_monitor_panel(monitor, state)

    if len(active) > 1:
        st.caption(f"+{len(active) - 1} more active — see **My Monitors**.")
    if history:
        with st.container(key="tr_home_history"):
            C.html('<div class="tr-rail-head" style="margin-top:14px;"><span class="tr-eyebrow">Recent history</span></div>')
            C.history_rows(history, languages=languages_of(monitors))


# ──────────────────────────────────────────────────────────────────────────
# Pages
# ──────────────────────────────────────────────────────────────────────────
def page_home(monitors, states, history, settings) -> None:
    """Home: the original page — hero, Platform shelf, live card, the
    wizard, the rail — with ``ui.home``'s cinematic layer around it.

    The pieces are drawn in reading order inside keyed containers; that
    order *is* the page on a phone and a tablet, and from 1150px
    ``ui.home.CSS`` lays the same containers out as a grid with the rail
    at least 320px wide. Nothing about what each piece shows has changed.
    """
    detail.dialog(monitors, states)
    city = get_location(st.session_state.get("location") or "hyderabad")

    # A live target is the loudest thing on screen when it happens — a
    # current one only: an AVAILABLE from a check too old to stand is not.
    status = home.live_status(monitors, states)
    st.session_state[HOME_STATUS_KEY] = status
    live = status[1]
    live_monitor = next((m for m in monitors if live and m.id == live[0]), None)

    with st.container(key="trhome"):
        home.ambience()                       # the room's light and reel, behind everything below
        with st.container(key="trstatus"):
            C.hero("Movie Ticket Monitor", "Know the moment your tickets go live.",
                   "We watch the booking page for you, so you don't have to.", after=home.hero_lines())
            home.hero_radar(monitors, states, mood=status[0])
            home.band()
            drain_flash()

            C.rule("Platform")
            if engine.enabled():
                known = flow.engine_health()
                C.platform_selector(PLATFORMS, "bookmyshow", 0, city.name, listings=engine_panel.updated_pill(known),
                                    coverage=f"{city.name} · {known.cinemas} supported cinema{'s' if known.cinemas != 1 else ''}")
            else:
                C.platform_selector(PLATFORMS, "bookmyshow", cv.view(city.slug).theatre_count, city.name,
                                    listings=catalogue_health.listings_age(cv.view(city.slug)))
            engine_panel.strip(st.session_state.get(ENGINE_KEY), monitors)

        if live_monitor is not None:
            with st.container(key="trlive"):
                C.live_card(live_monitor, states[live_monitor.id], live[1])
                st.caption("One theatre going live doesn't stop the others — the rest keep "
                           f"being checked until {fmt_datetime(live_monitor.monitor_until)}.")

        with st.container(key="trrail"):
            rail(monitors, states, history)
            home.rail_foot()

        with st.container(key="trwizard"):
            wizard(monitors, settings=settings)

        with st.container(key="trfoot"):
            home.foot()


def achieved_pace(monitor: Monitor, monitors) -> int | None:
    """Minutes between checks as they really were, once there have been a
    dozen, when that is more than the chosen interval; else None."""
    if monitor.on_engine:
        # Said by the engine itself, with its reason (C.engine_pace_pill).
        state = next((s for i, s in (st.session_state.get(VIEW_KEY) or (0, (0, {})))[1][1].items() if i == monitor.id), None)
        return engine.every(monitor, state) if state is not None and engine.slower_because(monitor, state) else None
    try:
        state = state_store.get_monitor_state(monitor.id)
        if state.pace and state.check_count >= 12:
            return round(state.pace) if state.pace > monitor.interval_minutes * C.PACE_SLACK else None
        return None
    except Exception as exc:  # noqa: BLE001 - an estimate; a card without it is still right
        print(f"[app] no pace estimate: {type(exc).__name__}", flush=True)
        return None


def wizard(monitors, *, settings: dict) -> None:
    """The Create Monitor wizard, exactly as before — its steps, rail and
    summary are ``ui.flow``'s."""
    step = st.session_state.get("step", 1)
    flow.step_rail(step, st.session_state.get("furthest", 1))
    flow.summary(step)

    with st.container(border=True, key="trcard_step"):
        home.step_icon_css(step)
        flow.back_button(step)
        if step == 1:
            flow.step_location()
        elif step == 2:
            flow.step_movie()
        elif step == 3:
            flow.step_theatres()
        elif step == 4:
            slug = st.session_state.get("location", "")
            movie_id = st.session_state.get("movie_id", "")
            codes = st.session_state.get("theatres", [])
            dates = list(st.session_state.get("show_dates", []))
            flow.step_formats(cv.selected_venues(movie_id, slug, codes, dates),
                              coming=cv.coming_soon_codes(movie_id, slug, codes, dates),
                              capable=cv.capabilities(slug, codes),  # BookMyShow's table; empty elsewhere
                              dates_by_venue={c: cv.listed_dates(movie_id, slug, c) for c in codes},
                              dates=dates,
                              release=cv.release_watch_formats(movie_id, slug),
                              unsure=flow.unsure(movie_id, slug, codes, dates))
        else:
            # Alerts go to the address the person signed in with — from
            # Firebase's record, never from anything typed here. The box
            # shows it; ``start_monitor`` uses it regardless.
            user = auth_session.current_user()
            account_email = user.email if user else ""
            interval, until, email, start_now, dates = flow.step_monitoring(
                account_email, is_admin=auth_session.is_admin())
            # Admin only: a category watch. Gated here and again inside, and
            # once more where the monitor is saved — an ordinary account
            # never sees it and can never create one.
            categories, show_time = [], ""
            if auth_session.is_admin() and cv.current_platform() == "bookmyshow":
                categories, show_time = flow.step_category_watch(
                    cv.selected_venues(st.session_state.get("movie_id", ""), st.session_state.get("location", ""),
                                       st.session_state.get("theatres", [])),
                    is_admin=True)
            watch, screens = {}, {}
            if engine.enabled():
                chosen_venues = cv.selected_venues(st.session_state.get("movie_id", ""), st.session_state.get("location", ""),
                                                   st.session_state.get("theatres", []))
                watch, screens = flow.step_engine_options(chosen_venues, dates, interval)
                flow.engine_support_note(chosen_venues)
            # Ordinary accounts have a ceiling on running monitors; the
            # store refuses past it whatever this page shows, so this is
            # the explanation, not the enforcement. An admin account has
            # no ceiling and never sees this.
            at_limit = state_store.monitor_limit_reached(monitors)
            # New monitors are the admin's to create; the store and the
            # Firestore rules refuse anyone else whatever this page shows.
            may_create = state_store.may_create_monitors()
            if not may_create:
                st.info(state_store.CREATE_MESSAGE)
            elif at_limit:
                st.warning(state_store.LIMIT_MESSAGE.format(limit=state_store.ACTIVE_MONITOR_LIMIT))
            cta, helper = st.columns([2.2, 1], gap="medium")
            with cta:
                if st.button("Start monitoring", type="primary", disabled=at_limit or not may_create,
                             use_container_width=True, key="start", icon=":material/play_arrow:",
                             help="Save this monitor. The first check runs right away, then on the "
                                  "schedule you chose, until the end time."):
                    start_monitor(interval, until, email, start_now, dates,
                                  settings=settings, categories=categories, show_time=show_time,
                                  watch=watch, screens=screens)
            with helper:
                C.html(
                    f'<div class="tr-cta-help">{C.icon("bolt", 15, "#E8B25C")}<span>You\'ll get an email the second '
                    "tickets appear — and the monitor keeps running for the other theatres.</span></div>"
                )


# Card actions run as ``on_click`` callbacks: the store is written *before*
# the script runs, and the one run that follows draws the result. They used
# to run inline and end with ``st.rerun()``, which interrupts the script
# mid-run. Measured in a real browser (Streamlit 1.64): once the Home rail's
# live fragment had rendered in a session, the second such interrupted stop
# on My Monitors lost the sidebar's widget state and the next run opened on
# Home. A callback never interrupts anything, so the page the person is on
# is the page they stay on.
def do_stop_monitor(monitor_id: str) -> None:
    try:
        stopped = stop_monitor(monitor_id, mirror=mirrored())
    except (FirestoreError, state_store.StoreWriteError) as exc:
        # The stop may not have been saved: never claim it was.
        print(f"[app] stop not confirmed: {type(exc).__name__} {getattr(exc, 'status', '')}", flush=True)
        flash("error", "Couldn't confirm the stop just now — the monitor may still be running. "
              "Refresh My Monitors and try again.")
        return
    if stopped is None:
        flash("warning", "That monitor is no longer here.")
        return
    flash("success", "Monitoring stopped.")


def do_stop_monitor_from_rail(monitor_id: str) -> None:
    """The rail's button lives in a fragment, whose own rerun would redraw
    only the rail. Everything else on the page reads this monitor too, so
    ask for the whole app — the last thing the callback does."""
    do_stop_monitor(monitor_id)
    st.rerun(scope="app")


def forget_monitor_keys(monitor_ids: list[str] | None = None) -> None:
    """Drop the page's own per-monitor bookkeeping (the open/closed state of
    a card's problem panel) for these monitors — or, with None, for all —
    so no session key refers to a monitor that is no longer there."""
    prefixes = ("show_problem_", "prob_", "retry_")
    for key in [k for k in st.session_state.keys() if isinstance(k, str) and k.startswith(prefixes)]:
        if monitor_ids is None or any(key.endswith(f"_{mid}") for mid in monitor_ids):
            st.session_state.pop(key, None)


def do_delete_monitor(monitor_id: str) -> None:
    delete_monitor(monitor_id, mirror=mirrored())
    forget_monitor_keys([monitor_id])
    flash("success", "Monitor deleted.")


#: Which monitor card has its extension panel open (one at a time).
EXTEND_KEY = "m_extend_open"


def _days(n: int) -> str:
    return f"{n} day" + ("" if n == 1 else "s")


def open_extend(monitor_id: str) -> None:
    """An ``on_click``: show the extension choices. Nothing is changed here."""
    st.session_state[EXTEND_KEY] = monitor_id


def cancel_extend() -> None:
    st.session_state[EXTEND_KEY] = None


def do_extend_monitor(monitor_id: str, days: int = 1, seen_until: datetime | None = None) -> None:
    """The confirmed extension. A running monitor gets a later end time and
    nothing else — it is not restarted and no worker is started. A finished
    one is made active again and a check is started, as before.

    ``seen_until`` is the end time the confirmation showed: if the store's
    is different by now (a double click, another tab), nothing is changed."""
    st.session_state[EXTEND_KEY] = None
    try:
        result = extend_monitor_by(monitor_id, days, seen_until=seen_until, mirror=mirrored())
    except (MonitorLimitError, policy.MonitorNotAllowed) as exc:
        flash("error", str(exc))
        return
    except (FirestoreError, state_store.StoreWriteError) as exc:
        # The write may or may not have landed (an answer lost on the way):
        # say so plainly rather than crash the page or claim either outcome.
        print(f"[app] extension not confirmed: {type(exc).__name__} {getattr(exc, 'status', '')}", flush=True)
        flash("error", "Couldn't confirm the extension just now. Refresh My Monitors to see the saved "
              "end time before trying again.")
        return
    if result.outcome == "missing":
        flash("error", "That monitor no longer exists, so it was not extended.")
        return
    if result.outcome == "changed":
        flash("warning", "Not extended: this monitor's end time had already changed (to "
              f"{fmt_datetime(result.until)} IST) — probably another click or tab. Nothing was changed; "
              "open Extend again if you want more time.")
        return
    until = fmt_datetime(result.until)
    if result.outcome == "extended":
        flash("success", f"Extended by {_days(days)} — now monitoring until {until} IST. "
              "It kept running: no restart, nothing else changed.")
        return
    ok, _ = request_check(monitor_id)
    if ok:
        flash("success", f"Extended by {_days(days)} — monitoring is active again until {until} IST "
              "and a check is running now.")
    else:
        # Active again in the store, but no worker was started: say so. The
        # supervisor's schedule and the watchdog restart a stale monitor, but
        # GitHub runs those rarely — a check started by hand is faster.
        flash("warning", f"Extended by {_days(days)} — active again until {until} IST, but a check "
              "could not be started right away. Use \"Run a ticket check now\" in Settings to start one.")


def do_pause_monitor(monitor_id: str) -> None:
    _told(lambda: state_store.pause_monitor(monitor_id, mirror=mirrored()), {
        "paused": ("success", "Paused. Nothing is checked or mailed until you resume it."),
        "finished": ("warning", "That monitor was not running any more.")})


def do_resume_monitor(monitor_id: str) -> None:
    said = _told(lambda: state_store.resume_monitor(monitor_id, mirror=mirrored()), {
        "resumed": ("success", "Resumed. It is checked again now; what opened meanwhile is mailed."),
        "ended": ("warning", "Its end time has passed. Extend it to start it again."),
        "running": ("warning", "That monitor is not paused.")})
    if said == "resumed":
        request_check(monitor_id)


def do_move_to_engine(monitor_id: str) -> None:
    said = _told(lambda: state_store.move_to_engine(monitor_id, mirror=mirrored()), {
        "moved": ("success", "Moved to the new engine. If tickets are on sale already, you may get one more email about them."),
        "finished": ("warning", "Only a running monitor can be moved.")})
    if said == "moved":
        request_check(monitor_id)


def _told(change, words: dict[str, tuple[str, str]]) -> str:
    """Run one change of a stored monitor and say what became of it. Never
    says it is done when that is not known."""
    try:
        said = change()
    except (MonitorLimitError, policy.MonitorNotAllowed, ValueError) as exc:
        flash("error", str(exc))
        return "refused"
    except (FirestoreError, state_store.StoreWriteError) as exc:
        print(f"[app] change not confirmed: {type(exc).__name__} {getattr(exc, 'status', '')}", flush=True)
        flash("error", "Couldn't confirm the change just now. Refresh My Monitors to see what is saved.")
        return "unknown"
    flash(*words.get(said, {"missing": ("warning", "That monitor is no longer here."),
                            "same": ("warning", "Nothing was different, so nothing was changed."),
                            "other": ("warning", "Not changed: it was changed elsewhere meanwhile. Please look again.")}.get(
                                said, ("warning", "Not changed."))))
    return said


EDIT_KEY = "m_edit_open"


def open_edit(monitor_id: str) -> None:
    st.session_state[EDIT_KEY] = None if st.session_state.get(EDIT_KEY) == monitor_id else monitor_id


def edit_panel(monitor: Monitor) -> None:
    """What an engine monitor looks for: dates, times, categories, priority and
    reminders. Another film or theatre is another monitor."""
    if st.session_state.get(EDIT_KEY) != monitor.id:
        return
    now, watch, mid = now_ist(), monitor.watch, monitor.id
    days = sorted({*monitor.date_codes, *((now + timedelta(days=i)).strftime("%Y%m%d") for i in range(30))})
    slot = "%H%M"
    with st.form(f"edit_{mid}", border=True):
        st.multiselect("Show dates (none: today and the next days)", days, default=monitor.date_codes, format_func=detail.short_date,
                               key=f"ed_dates_{mid}")
        a, b = st.columns(2, gap="small")
        a.time_input("Shows from (empty: any time)", value=datetime.strptime(watch["time_from"], slot).time() if watch.get("time_from") else None,
                             step=timedelta(minutes=15), key=f"ed_from_{mid}")
        b.time_input("Shows until", value=datetime.strptime(watch["time_to"], slot).time() if watch.get("time_to") else None,
                            step=timedelta(minutes=15), key=f"ed_to_{mid}")
        venue_codes = {t.venue_code for t in monitor.targets}
        entry = cv.entry(monitor.movie.id, monitor.movie.region_slug)
        listed = {c.key: c.label for v in (catalogue.venues_from_entry(entry) if entry else []) if v.code in venue_codes for c in v.categories}
        choices = {**{c: category_display(c) for c in monitor.categories}, **{k: v for k, v in listed.items() if k not in monitor.categories}}
        st.multiselect("Seat categories (none: every one)", list(choices), default=list(monitor.categories),
                                    format_func=choices.get, key=f"ed_cats_{mid}")
        a.toggle("High priority before the show", value=watch.get("high_priority", True), key=f"ed_high_{mid}")
        a.slider("Hours before the show", 1, 24, max(1, round(watch.get("high_window_min", 60 * engine.HIGH_WINDOW_HOURS) / 60)), key=f"ed_hours_{mid}")
        reminders = sorted({*flow.REMINDERS, watch.get("repeat_minutes", 0)})
        b.selectbox("Reminders while available", reminders, index=reminders.index(watch.get("repeat_minutes", 0)),
                             format_func=lambda n: flow.REMINDERS.get(n, f"Every {n} minutes"), key=f"ed_rep_{mid}")
        st.caption("Changing dates, times or categories starts the watch anew: tickets already available are mailed once more.")
        stored = monitor.to_dict()
        st.form_submit_button("Save changes", type="primary", use_container_width=True, on_click=do_edit_monitor,
                              args=(mid, {k: stored[k] for k in ("date_codes", "categories", "watch")}))


def do_edit_monitor(monitor_id: str, seen: dict) -> None:
    """The form's own values, read before the page is drawn again. ``seen`` is
    what it was filled with: anything else stored by now is left alone."""
    form = {k: st.session_state.get(f"ed_{k}_{monitor_id}") for k in ("dates", "from", "to", "cats", "high", "hours", "rep")}
    watch = {**{k: v for k, v in seen["watch"].items() if k == "times"}, "high_priority": bool(form["high"]),
             "high_window_min": int(form["hours"] or engine.HIGH_WINDOW_HOURS) * 60}
    watch.update({k: v.strftime("%H%M") for k, v in (("time_from", form["from"]), ("time_to", form["to"])) if v is not None})
    if form["rep"]:
        watch["repeat_minutes"] = int(form["rep"])
    said = _told(lambda: state_store.edit_monitor(
        monitor_id, {"date_codes": sorted(form["dates"] or []), "categories": list(form["cats"] or []), "watch": watch}, seen=seen, mirror=mirrored()),
        {"changed": ("success", "Saved. The engine uses it from its next look."),
         "finished": ("warning", "That monitor has finished, so it was not changed.")})
    if said == "changed":
        st.session_state[EDIT_KEY] = None
        try:
            dispatcher.check_now(monitor_id)
        except dispatcher.DispatchNotAllowed:
            pass                                   # paused: it is looked at when it goes on


def extend_panel(monitor: Monitor, monitors) -> None:
    """Choose 1–5 days, see the exact new end time, then confirm."""
    if st.session_state.get(EXTEND_KEY) != monitor.id:
        return
    at = now_ist()
    running = monitor.is_running(at)
    options = list(EXTENSION_DAYS)
    with st.container(border=True, key=f"trcard_ext_{monitor.id}"):
        st.markdown(
            f"**Status:** {'Active — checking now' if running else 'Finished (' + monitor.status.value.lower() + ')'}  \n"
            f"**Current end time:** {fmt_datetime(monitor.monitor_until)} IST")
        days = st.radio("Extend by", options, index=0, horizontal=True, format_func=_days,
                        key=f"m_extdays_{monitor.id}")
        new_until = max(monitor.monitor_until, at) + timedelta(days=days)
        allowed = policy.until_allowed(new_until, at)
        st.markdown(f"**New end time:** {fmt_datetime(new_until)} IST"
                    + ("" if running else " (counted from the moment you confirm)"))
        if running:
            st.caption("This monitor keeps running exactly as it is — no restart, no extra check, "
                       "same movie, theatre, date and email. Only the end time moves.")
        else:
            st.caption("This monitor starts again and a check runs right away.")
        if not allowed:
            st.warning(f"A monitor can run for at most {policy.MAX_MONITOR_DAYS} days from now — "
                       "choose fewer days.")
        a, b, _ = st.columns([1.4, 1, 1.6], gap="small")
        a.button(f"Confirm: extend by {_days(days)}", key=f"m_extok_{monitor.id}", type="primary",
                 use_container_width=True, disabled=not allowed, on_click=do_extend_monitor,
                 args=(monitor.id, days, monitor.monitor_until))
        b.button("Cancel", key=f"m_extno_{monitor.id}", use_container_width=True, on_click=cancel_extend)


INTERVAL_KEY = "m_interval_open"


def open_interval(monitor_id: str) -> None:
    """An ``on_click``: show the choice. Nothing is changed here."""
    st.session_state[INTERVAL_KEY] = monitor_id


def cancel_interval() -> None:
    st.session_state[INTERVAL_KEY] = None


def do_change_interval(monitor_id: str, minutes: int, seen: int) -> None:
    st.session_state[INTERVAL_KEY] = None
    try:
        said = state_store.change_interval(monitor_id, minutes, seen=seen, mirror=mirrored())
    except (policy.MonitorNotAllowed, ValueError) as exc:
        flash("error", str(exc))
        return
    except (FirestoreError, state_store.StoreWriteError) as exc:
        print(f"[app] interval not confirmed: {type(exc).__name__} {getattr(exc, 'status', '')}", flush=True)
        flash("error", "Couldn't confirm the change just now. Refresh My Monitors to see the saved interval.")
        return
    if said == "changed":
        flash("success", f"Now set to a check every {minutes} minute{'s' if minutes != 1 else ''}. Nothing else about the monitor changed.")
    else:
        flash("warning", {"missing": "That monitor no longer exists, so nothing was changed.",
                          "finished": "That monitor has finished, so its interval was not changed."}.get(
                              said, "Not changed: the interval was already a different one. Please look again."))


def interval_panel(monitor: Monitor, monitors) -> None:
    """Another interval for a running monitor: choose, then confirm. Until
    then nothing is changed."""
    if st.session_state.get(INTERVAL_KEY) != monitor.id:
        return
    options = list(policy.ADMIN_INTERVALS if auth_session.is_admin() else policy.MEMBER_INTERVALS)
    if monitor.on_engine:
        options = [n for n in policy.ENGINE_INTERVALS if auth_session.is_admin() or n in policy.MEMBER_INTERVALS]
    with st.container(border=True, key=f"trcard_int_{monitor.id}"):
        st.markdown(f"**Set to:** a check every {monitor.interval_minutes} minute{'s' if monitor.interval_minutes != 1 else ''}")
        if monitor.interval_minutes not in options:
            st.caption(f"Every {monitor.interval_minutes} minutes can only be set by the administrator. Once you choose another "
                       "interval you can't set it back yourself.")
        minutes = st.radio("Check every", options, horizontal=True, format_func=lambda n: f"{n} min",
                           index=options.index(monitor.interval_minutes) if monitor.interval_minutes in options else None,
                           key=f"m_intsel_{monitor.id}")
        same = minutes in (None, monitor.interval_minutes)
        a, b, _ = st.columns([1.4, 1, 1.6], gap="small")
        a.button("Confirm" if same else f"Confirm: every {minutes} minute{'s' if minutes != 1 else ''}", key=f"m_intok_{monitor.id}", type="primary", use_container_width=True,
                 disabled=same, on_click=do_change_interval,
                 args=(monitor.id, minutes, monitor.interval_minutes))
        b.button("Cancel", key=f"m_intno_{monitor.id}", use_container_width=True, on_click=cancel_interval)


def do_check_now(monitor_id: str) -> None:
    """ "Check now" on one monitor of the engine: written on the record, so the
    engine sees it within a minute even if the call does not get through."""
    ok, said = request_check(monitor_id)
    if ok:
        _told(lambda: "asked" if state_store.record_retry(monitor_id, ok=True, mirror=mirrored()) else "missing", {"asked": ("success", said)})
    else:
        flash("warning", said)


def engine_actions(monitor: Monitor) -> None:
    """The second row of a running card: what only the engine's monitors can
    do, or, for the older worker's, the way to it."""
    if monitor.on_engine:
        p, q, r = st.columns(3, gap="small")
        p.button("Pause", key=f"m_pause_{monitor.id}", use_container_width=True, icon=":material/pause:",
                 on_click=do_pause_monitor, args=(monitor.id,), help="Check nothing until you resume it. It remembers what it has seen.")
        if auth_session.is_admin():
            q.button("Edit", key=f"m_edit_{monitor.id}", use_container_width=True, icon=":material/edit:",
                     on_click=open_edit, args=(monitor.id,), help="Dates, show times, seat categories, priority and reminders")
        r.button("Check now", key=f"m_check_{monitor.id}", use_container_width=True, icon=":material/bolt:",
                 on_click=do_check_now, args=(monitor.id,), help="Ask the engine to look at this monitor now")
        edit_panel(monitor)
    elif engine.enabled() and auth_session.is_admin() and not flow.unsupported(
            [Venue(t.venue_code, t.venue_name) for t in monitor.targets]):
        # It stays the older worker's until it is moved.
        st.button("Move to the new engine", key=f"m_move_{monitor.id}", use_container_width=True, icon=":material/swap_horiz:",
                  on_click=do_move_to_engine, args=(monitor.id,), help="The Apps Script engine checks it from then on")


def paused_actions(monitor: Monitor) -> None:
    if not monitor.is_paused:
        return
    a, b = st.columns(2, gap="small")
    a.button("Resume", key=f"m_resume_{monitor.id}", type="primary", use_container_width=True, icon=":material/play_arrow:",
             on_click=do_resume_monitor, args=(monitor.id,), help="Go on checking, with what it already knows")
    if auth_session.is_admin():
        b.button("Edit", key=f"m_edit_{monitor.id}", use_container_width=True, icon=":material/edit:", on_click=open_edit,
                 args=(monitor.id,), help="Dates, show times, seat categories, priority and reminders")
    edit_panel(monitor)


def monitor_actions(monitor: Monitor, state: MonitorState, monitors) -> None:
    """Stop / Extend / Delete / Interval for one card. Every action rewrites the store
    the worker reads before the page is drawn — so the card is gone (or
    changed) on the very next paint, never left on screen as a stale copy."""
    with st.container(key=f"tractions_{monitor.id}"):
        if monitor.is_running():
            problem_panel(monitor, state)
            a, c, b, d = st.columns([1, 1, 1, 1.2], gap="small")
            a.button("Stop", key=f"m_stop_{monitor.id}", use_container_width=True, icon=":material/stop:",
                     on_click=do_stop_monitor, args=(monitor.id,),
                     help="Stop checking this monitor. It stays listed under Finished and can be extended later.")
            c.button("Extend", key=f"m_ext_{monitor.id}", use_container_width=True,
                     icon=":material/more_time:", on_click=open_extend, args=(monitor.id,),
                     help="Add 1–5 days to the end time. The monitor keeps running; nothing is restarted.")
            b.button("Delete", key=f"m_del_{monitor.id}", use_container_width=True, icon=":material/delete:",
                     on_click=do_delete_monitor, args=(monitor.id,),
                     help="Remove this monitor for good. Its history entries are kept.")
            d.button("Interval", key=f"m_int_{monitor.id}", use_container_width=True, icon=":material/timer:",
                     on_click=open_interval, args=(monitor.id,),
                     help="Check this monitor more or less often. You see what it means before anything changes.")
            interval_panel(monitor, monitors)
            engine_actions(monitor)
        else:
            paused_actions(monitor)
            a, b, _ = st.columns([1.3, 1, 1.9], gap="small")
            a.button("Extend", key=f"m_ext_{monitor.id}", use_container_width=True,
                     icon=":material/more_time:", on_click=open_extend, args=(monitor.id,),
                     help="Start this monitor again for 1–5 more days.")
            b.button("Delete", key=f"m_del_{monitor.id}", use_container_width=True, icon=":material/delete:",
                     on_click=do_delete_monitor, args=(monitor.id,),
                     help="Remove this monitor for good. Its history entries are kept.")
        extend_panel(monitor, monitors)


DELETE_ALL_KEY = "m_delete_all_open"


def ask_delete_all() -> None:
    """An ``on_click``: open the confirmation. Nothing is deleted here."""
    st.session_state[DELETE_ALL_KEY] = True


def cancel_delete_all() -> None:
    st.session_state[DELETE_ALL_KEY] = False


def do_delete_all() -> None:
    """The confirmed action: every monitor the signed-in account owns —
    active ones included — and their state, in the store, before the page
    is drawn. Whose monitors is decided by the store's scope (the Firebase
    UID), never by what this page listed. Then the page's own bookkeeping
    about them goes too, so nothing on screen can refer to a monitor that
    is no longer there."""
    st.session_state[DELETE_ALL_KEY] = False
    try:
        count = state_store.delete_all_monitors(mirror=mirrored())
    except Exception as exc:  # noqa: BLE001 - the page must say so, not crash
        print(f"[app] delete all failed: {type(exc).__name__}", flush=True)
        flash("error", "Couldn't delete your monitors just now. Please try again.")
        return
    forget_monitor_keys()
    flash("success", f"Deleted {count} monitor(s). History keeps their record."
          if count else "There was nothing to delete.")


def delete_all_panel(monitors: list[Monitor]) -> None:
    """The confirmation for the one action that removes everything."""
    if not st.session_state.get(DELETE_ALL_KEY):
        return
    running = sum(1 for m in monitors if m.is_running())
    with st.container(border=True, key="trcard_delall"):
        C.html(
            '<div class="tr-danger">'
            f'<div class="t">Delete all {len(monitors)} monitor(s)?</div>'
            '<div class="s">This removes every monitor on this account'
            + (f' — including <b>{running} active</b>, whose alerts stop immediately' if running else '')
            + '. History keeps their record. <b>This cannot be undone.</b></div></div>'
        )
        a, b = st.columns(2, gap="small")
        a.button("Cancel", key="m_delete_all_cancel", use_container_width=True, on_click=cancel_delete_all)
        b.button(f"Delete all {len(monitors)}", key="m_delete_all_confirm", use_container_width=True,
                 type="primary", icon=":material/delete_forever:", on_click=do_delete_all,
                 help="Deletes every monitor on this account, active or finished.")


#: Finished monitors drawn at a time (each is a card with its own buttons),
#: and how many this session has asked to see.
FINISHED_PAGE, FINISHED_KEY = 10, "m_finished_shown"


def page_monitors(monitors, states) -> None:
    C.hero("My Monitors", "Everything you've asked us to watch.",
           "Active alerts first, then the ones that finished.")
    drain_flash()
    if not monitors:
        st.session_state[DELETE_ALL_KEY] = False
        C.empty_card()
        return

    active = sorted((m for m in monitors if m.is_running()), key=lambda m: m.created_at, reverse=True)
    finished = sorted((m for m in monitors if not m.is_running()),
                      key=lambda m: (m.stopped_at or m.created_at), reverse=True)

    head, clear = st.columns([3, 1], gap="small", vertical_alignment="center")
    with head:
        C.rule(f"Active · {len(active)}")
    with clear:
        # "All" means all of this account's monitors, active and finished:
        # the confirmation below says how many, and does the deleting.
        st.button("Delete all", key="m_delete_all", use_container_width=True,
                  icon=":material/delete_sweep:", on_click=ask_delete_all,
                  help="Delete every monitor on this account — active and finished. Asks first.")
    delete_all_panel(monitors)
    if not active:
        C.empty_card("Nothing is being watched right now. Set one up from Home.")
    for monitor in active:
        state = states.get(monitor.id, MonitorState())
        with st.container(key=f"trcard_mon_{monitor.id}"):
            C.monitor_card(monitor, state, pace=achieved_pace(monitor, active))
            monitor_actions(monitor, state, monitors)

    paused = [m for m in finished if m.is_paused]
    finished = [m for m in finished if not m.is_paused]
    if paused:
        C.rule(f"Paused · {len(paused)}")
    for monitor in paused:
        with st.container(key=f"trcard_mon_{monitor.id}"):
            C.monitor_card(monitor, states.get(monitor.id, MonitorState()))
            monitor_actions(monitor, states.get(monitor.id, MonitorState()), monitors)

    if finished:
        C.rule(f"Finished · {len(finished)}")
        shown = min(len(finished), max(FINISHED_PAGE, int(st.session_state.get(FINISHED_KEY) or 0)))
        for monitor in finished[:shown]:
            state = states.get(monitor.id, MonitorState())
            with st.container(key=f"trcard_mon_{monitor.id}"):
                C.monitor_card(monitor, state)
                monitor_actions(monitor, state, monitors)


        if shown < len(finished):
            st.button(f"Show {min(FINISHED_PAGE, len(finished) - shown)} more finished", key="m_more_finished",
                      use_container_width=True, icon=":material/expand_more:",
                      on_click=st.session_state.__setitem__, args=(FINISHED_KEY, shown + FINISHED_PAGE))


def page_history(history, monitors) -> None:
    C.hero("History", "What the radar has picked up.",
           "Every release, stop and expiry, newest first.")
    drain_flash()
    if not history:
        C.empty_card("History fills up once a monitor is set or finds something.", title="Nothing here yet")
        return
    C.history_rows(history, limit=50, languages=languages_of(monitors))


def page_settings(settings, monitors=(), states=None) -> None:
    C.hero("Settings", "Where alerts go, and what's wired up.",
           "Credentials live in secrets — never in this repository.")
    drain_flash()

    engine_panel.details(st.session_state.get(ENGINE_KEY), list(monitors), is_admin=auth_session.is_admin(), notify=flash)
    left, right = st.columns(2, gap="large")

    user = auth_session.current_user()
    if user is not None:
        with left:
            account.settings_card(user, settings, mirror=mirrored(), notify=flash)

    with left, st.container(border=True, key="trcard_notify"):
        C.step_header("mail", "Notifications", "The address every alert is sent to.")
        C.html('<div class="tr-field-label">Notification email</div>')
        # Alerts — and the test message — go to the account's own verified
        # address and nowhere else, so it is shown, not edited.
        account_email = user.email if user is not None else ""
        st.session_state["settings_email"] = account_email
        st.text_input("Notification email", key="settings_email", disabled=True,
                      label_visibility="collapsed",
                      help="Alerts go to the verified email address you sign in with.")
        with st.container(key="trpair_settings"):
            a, _ = st.columns(2, gap="small")
        if a.button("Send test email", use_container_width=True, key="test_email", icon=":material/send:",
                    help="Send one test message to your account's email address"):
            try:
                # The recipient is the signed-in account's own address, from
                # the server-side session; the send is rate-limited per
                # account and per server, not per browser.
                sent_to = send_account_test_email(user.uid if user is not None else "", account_email)
            except NotificationError as exc:
                flash("error", str(exc))
            else:
                flash("success", f"Test email sent to {sent_to}.")
            st.rerun()
        if engine.enabled():
            C.status_line("info", "Ticket alerts are sent by the engine from its own Google account. This button tests the website's "
                          "own sender, which the watchdog uses too." if is_configured() else
                          "Ticket alerts are sent by the engine from its own Google account. The website has no sender of its own, "
                          "so this button cannot send.")
        else:
            C.status_line("ok" if is_configured() else "wait",
                      "Gmail credentials are present here." if is_configured() else
                      "No Gmail credentials here. The UI only needs them for the test button; "
                      "the worker reads them from GitHub Actions secrets.")

    if engine.enabled():
        # The engine's catalogue and theatres. The older job's card, below, is
        # about a catalogue nothing refreshes any more.
        slug, status = st.session_state.get("location") or "hyderabad", st.session_state.get(ENGINE_KEY)
        with right:
            engine_panel.catalogue_card(status, settings, slug=slug, is_admin=auth_session.is_admin(), notify=flash, mirror=mirrored())
        engine_panel.theatres(status, list(monitors), states or {}, slug=slug, is_admin=auth_session.is_admin(), notify=flash)
        return

    with right, st.container(border=True, key="trcard_storage"):
        C.step_header("catalogue", "Movie catalogue", "What the movie and theatre pickers read.")
        slug = st.session_state.get("location") or "hyderabad"
        view = cv.view(slug)
        state = view.sync
        known = catalogue_health.health(view)
        C.catalogue_banner(*catalogue_health.banner(state, known), flow.ago(state["at"]), len(view.movies))
        C.status_line(*catalogue_health.goal_line(known))
        # When the next automatic sync is expected: read from the workflow's
        # crons and its due rule, display only (ui/catalogue_schedule.py).
        try:
            moment = now_ist()
            held = catalogue_health.held(state)
            after = max(moment, state["hold_until"] or moment) if held == "PAUSED" else moment
            upcoming = schedule.next_sync(catalogue.load_catalogue().get("sync"), after)
            for kind, text in schedule.lines(upcoming, moment, held):
                C.status_line(kind, text)
        except Exception:  # noqa: BLE001 - a display aid must never break the Settings page
            C.status_line("info", "Next catalogue sync: not available right now.")
        st.caption(
            "The movie list, the theatres each movie plays at and the formats they run "
            "are synced by a scheduled background job and stored in the repository. "
            "The app reads that file, so it works even when BookMyShow won't answer it "
            "directly."
        )
        C.status_line("info", "Catalogue freshness is separate from live monitor checks. An "
                      "active monitor checks its own targets on its own interval and never waits "
                      "for this sync. See each monitor's own “Last checked”.")
        if not access.CITY_LIST_VERIFIED:
            C.status_line("wait", "BookMyShow's list of films is not read for now, so new films and new versions "
                          "of a film are not found by themselves. Add them by their link.")
        # Both start a GitHub workflow for every account at once, so they are
        # the administrator's: drawn only for the admin claim, and refused by
        # ``monitor.dispatch`` for anyone else whatever the page sends.
        if auth_session.is_admin():
            with st.expander("Catalogue diagnostics", icon=":material/monitoring:"):
                record = (catalogue.load_catalogue().get("sync") or {}).get(slug)
                C.html('<div class="tr-diag">' + "".join(
                    f"<div><span>{C.e(k)}</span><b>{C.e(v)}</b></div>"
                    for k, v in catalogue_health.diagnostics(record if isinstance(record, dict) else {}, known))
                    + "</div>")
            a, b = st.columns(2, gap="small")
            if a.button("Refresh catalogue", use_container_width=True, key="sync_now", icon=":material/sync:",
                        help="Re-sync the movie/theatre/format catalogue. This is browsing data, "
                             "not a monitor check — active monitors check their targets on their own."):
                try:
                    ok, msg = dispatcher.refresh_catalogue(slug)
                except dispatcher.DispatchNotAllowed as exc:
                    ok, msg = False, str(exc)
                flash("success" if ok else "error", msg)
                st.rerun()
            if b.button("Run a ticket check now", use_container_width=True, key="run_now", icon=":material/bolt:",
                        help="Ask the background worker to check every active monitor now"):
                ok, msg = request_check()
                flash("success" if ok else "error",
                      "Check started — results land in the rail within a minute or two." if ok else msg)
                st.rerun()
            if not access.CITY_LIST_VERIFIED:
                # Films are not listed for now: a new one is added by its link. This
                # goes again with the list; the wizard itself never asks for a link.
                with st.form("add_film", border=False, clear_on_submit=True):
                    link = st.text_input("Add a film by its BookMyShow link", key="add_film_link", max_chars=300,
                                         placeholder="https://in.bookmyshow.com/movies/hyderabad/…/ET00…",
                                         help="Open the film on BookMyShow and copy the address. It is in Select "
                                              "movie a minute or two later.")
                    if st.form_submit_button("Add film", use_container_width=True, icon=":material/add:"):
                        try:
                            ok, msg = dispatcher.add_film(link)
                        except dispatcher.DispatchNotAllowed as exc:
                            ok, msg = False, str(exc)
                        flash("success" if ok else "error",
                              "The film is being read — look for it in Select movie in a minute or two." if ok else msg)
                        st.rerun()
        connected, message = cached_github_status()
        C.status_line("ok" if connected else "bad", message)
        if connected:
            C.status_line("info", "Starting a monitor asks the worker for its first check; that "
                          "needs the token to have the Actions: write permission.")


# ──────────────────────────────────────────────────────────────────────────
def main() -> None:
    # Nobody signed in → the login page, and nothing below this line runs.
    # Firebase is the source of truth: ``user.uid`` is the account's UID, and
    # ``auth.session.id_token()`` is a live token for the next step's Firestore.
    user = require_user()  # noqa: F841 - kept here so the boundary is visible
    # The gate reserved a fixed ``tr_page`` slot and already painted the cookie
    # writer and the sign-in animation into ``tr_chrome``. Rendering the whole
    # app inside that same slot keeps a login⇄app transition a clean swap, so
    # a previous session's account chip or the login shell can never linger.
    with app_container():
        flow.boot()
        # The nav radio's page is re-sent on every run, so a browser that
        # forgot the radio after a run that ended early (the gate's st.stop(),
        # storage unavailable) is told the page again instead of falling back
        # to Home on the next click (ui/widget_state.py).
        current = widget_state.hold("page", "Home", valid=lambda p: p in PAGES)
        st.session_state.setdefault("flash", None)

        try:
            monitors, states, history, settings = load_view(current)
        except (FirestoreError, auth_session.TokenUnavailable) as exc:
            if _quota_exhausted(exc):
                # Firestore's free daily quota is spent: every read is refused
                # until it resets (midnight Pacific). Nothing is lost and the
                # worker's monitors keep their stored state: say so plainly.
                print("[app] storage read refused: Firestore daily quota exhausted", flush=True)
                st.error(QUOTA_MESSAGE)
                st.stop()
            if not _renewal_pending(exc):
                raise
            # The session's ID token expired and Google could not renew it just
            # now (auth.session.TokenUnavailable). Not a sign-out, and never an
            # empty account: say so, write nothing; the next run tries again.
            print("[app] storage read deferred: sign-in renewal pending", flush=True)
            st.warning("Your sign-in is being renewed. Please try again in a moment.")
            st.stop()
        except state_store.StorageUnavailable:
            # Fail closed: a deployment with sign-in but no Firestore has
            # nowhere safe to keep anyone's monitors. Say so, write nothing.
            print("[app] storage unavailable: Firestore is not enabled for this deployment", flush=True)
            st.error("TicketRadar's storage isn't available right now, so monitors can't be "
                     "shown or saved. Please try again later.")
            st.stop()
        page = sidebar(sum(1 for m in monitors if m.is_running()))
        account_bar(settings)
        avatar.picker(user, settings, mirror=mirrored(), notify=flash)
        delete_account_panel()

        # Navigation lands at the top of the new page — the hero, on Home.
        if st.session_state.get("_page_seen") != page:
            st.session_state["_page_seen"] = page
            st.session_state["_nav_count"] = st.session_state.get("_nav_count", 0) + 1
        C.scroll_to_top(f"{page}#{st.session_state.get('_nav_count', 0)}")

        if page in HISTORY_PAGES and history is None:
            # The radio moved within this run (it cannot, today); read it now.
            history = state_store.load_history()
        if page == "Home":
            page_home(monitors, states, history, settings)
        elif page == "Showtime Explorer":
            # Browsing only: reads the catalogue and BookMyShow's listings,
            # writes nothing a monitor owns (ui/explorer.py).
            explorer.page()
        elif page == "My Monitors":
            page_monitors(monitors, states)
        elif page == "History":
            page_history(history, monitors)
        else:
            page_settings(settings, monitors, states)

        C.html(
            '<div class="tr-version tr-page-foot">'
            f"<span>MOVIE TICKET RADAR V{APP_VERSION}</span>"
            f"<span>{C.e(fmt_time(now_ist()))} IST</span></div>"
        )


main()
