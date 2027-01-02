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
from config.timezone import fmt_datetime, fmt_time, now_ist  # noqa: E402
from monitor import catalogue  # noqa: E402
from monitor import dispatch as dispatcher  # noqa: E402
from monitor import engine  # noqa: E402
from monitor import policy  # noqa: E402
from monitor.models import (  # noqa: E402
    ANY_FORMAT,
    ENGINE_V3,
    Monitor,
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
    record_history,
    stop_monitor,
)
from notifications.email import NotificationError, is_configured, send_account_test_email  # noqa: E402
from platforms import access, is_enabled  # noqa: E402
from config import screens  # noqa: E402
from ui import account  # noqa: E402
from ui import avatar  # noqa: E402
from ui import control  # noqa: E402
from ui import design  # noqa: E402
from ui import live_poll  # noqa: E402
from ui import nav  # noqa: E402
from ui import notices  # noqa: E402
from ui import prefs  # noqa: E402
from ui import timeline  # noqa: E402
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

#: The only page that shows history, and Engine Control while its theatres are
#: open (which cinema an email was about). Everywhere else the read is skipped:
#: on Firestore it is a query over the account's history records.
HISTORY_PAGES = frozenset({"History"})


def reads_history(page: str) -> bool:
    return page in HISTORY_PAGES or (page == nav.CONTROL and control.wants_history())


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
    needs_history = reads_history(page)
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
PAGES = nav.MEMBER_PAGES


def sidebar(active_count: int, settings: dict | None = None) -> str:
    """The navigation, and at its foot the account.

    The option labels never change: Streamlit keeps a radio's state in the
    browser as the *formatted label*, so a count in "My Monitors" reset the
    radio to Home whenever the count moved. The count is drawn by the theme
    from a CSS variable instead; the groups' names are drawn there too.
    """
    with st.sidebar:
        badge = f'"{active_count}"' if active_count else "none"
        C.logo(css=f":root{{--tr-nav-count:{badge};}}")
        choice = st.radio("Navigation", nav.pages(), key="page", label_visibility="collapsed")
        with st.container(key="trside_foot"):
            account_bar(settings)
            C.html(f'<div class="tr-version"><span>v{APP_VERSION}</span>'
                   f"<span>{C.e(get_location(st.session_state.get('location') or 'hyderabad').name)}</span></div>")
        return choice


def open_avatars(settings: dict) -> None:
    nav.close_menus()
    avatar.open_picker(settings)


def open_account_settings() -> None:
    """The account menu's "Account settings": the existing Settings page,
    until a dedicated account page exists. Runs as an ``on_click``, before
    the nav radio is drawn, so the radio can be moved."""
    nav.go("Settings")


DELETE_KEY = "acct_delete_open"
#: Typed into the confirmation box before the destructive button does anything.
DELETE_WORD = "DELETE"


def ask_delete_account() -> None:
    """An ``on_click``: open the confirmation panel. Nothing is deleted here."""
    st.session_state[DELETE_KEY] = True
    nav.close_menus()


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
    """The account, at the foot of the sidebar: who Firebase says you are,
    never a name the browser supplied. The block opens a small menu with Change
    avatar, Account settings, Sign out and Delete account.

    The administrator's badge is a label: every gate asks Firebase's own
    claim (``ui.account.is_admin``, server-side session state).
    """
    user = auth_session.current_user()
    if user is None:
        return
    settings = settings or {}
    admin = account.is_admin(user)
    name = account.display_name(user, settings)
    with st.container(key="tracct_side"):
        C.html(
            '<div class="tr-acct-chip">'
            f'{avatar.mark(user, settings)}'
            f'<div class="w"><div class="n" title="{C.e(name)}">{C.e(name)}</div>'
            f'<div class="e">{"Administrator" if admin else C.e(user.email)}</div></div>'
            f'<div class="chev">{C.icon("chevron", 14, "currentColor", "2")}</div></div>'
        )
        with st.popover("Account", key=nav.menu("acct_menu")):
            C.html(
                '<div class="tr-acct-menu">'
                f'{avatar.mark(user, settings, cls="av big")}'
                f'<div><div class="n">{C.e(name)}'
                + ('<span class="tr-admin-tag">ADMIN</span>' if admin else '')
                + f'</div>'
                f'<div class="m">{C.e(user.email)}</div></div></div>'
            )
            st.button("Change avatar", key="acct_avatar", use_container_width=True,
                      icon=":material/face:", on_click=open_avatars, args=(settings,),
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
        problems.append(f"{venue.name} can't be checked yet")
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
        flash("success", where + (" The engine finds it within three minutes." if on_engine else " The scheduled worker will pick it up."))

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
    home.busy("Asking for another check")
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
                     help="Check this monitor again now"):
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
    everybody = snapshot[1][0] if isinstance(snapshot, tuple) else [monitor]
    now_states = {**(snapshot[1][1] if isinstance(snapshot, tuple) else {}), **known, monitor.id: fresh}
    running = [m for m in everybody if m.is_running()] or [monitor]
    for m in sorted(running, key=lambda m: (m.id != monitor.id, -m.created_at.timestamp()))[:HOME_MONITORS]:
        mini_monitor(m, now_states.get(m.id, MonitorState()))
    with st.container(key="trrow_rail", horizontal=True):
        if len(running) > HOME_MONITORS:
            st.button(f"All {len(running)} monitors", key="home_all_monitors", use_container_width=True, on_click=open_page_from_rail, args=("My Monitors",))
        # Reads every running monitor's state now, not when it next comes due.
        st.button("Refresh status", key=f"live_refresh_{monitor.id}", use_container_width=True,
                  icon=":material/refresh:", on_click=st.session_state.__setitem__, args=(live_poll.FORCE_KEY, True),
                  help="Read the latest check results now. This also updates by itself when a check is due.")


#: Monitors on Home; the others are on My Monitors.
HOME_MONITORS = 3


def open_page_from_rail(page: str) -> None:
    nav.go(page)
    st.rerun(scope="app")


def mini_monitor(monitor: Monitor, state: MonitorState) -> None:
    """One monitor, small. Its buttons live in a fragment whose own rerun
    would redraw only the rail, so their callbacks ask for the whole app."""
    with st.container(key=f"trmini_{monitor.id}"):
        C.active_monitor_card(monitor, state, pace=achieved_pace(monitor, state))
        problem_panel(monitor, state)
        with st.container(key=f"trrow_{monitor.id}", horizontal=True):
            st.button("Details", key=f"detail_{monitor.id}", use_container_width=True, on_click=detail.open_detail, args=(monitor.id,),
                      help="Everything about this monitor: dates, every cinema and format, and the booking link once tickets are on sale")
            if monitor.on_engine:
                st.button("Pause", key=f"pause_{monitor.id}", use_container_width=True, on_click=do_pause_from_rail, args=(monitor.id,),
                          help="Check nothing until you resume it under My Monitors")
            st.button("Stop", key=f"stop_{monitor.id}", use_container_width=True, on_click=do_stop_monitor_from_rail, args=(monitor.id,),
                      help="Stop checking this monitor. It stays under My Monitors, Completed")


def languages_of(monitors: list[Monitor]) -> dict[str, str]:
    """monitor id -> the language of the row it watches, for history lines
    written before history recorded it. Real stored data, never a guess."""
    return {m.id: m.movie.language for m in monitors if m.movie.language}


def rail(monitors: list[Monitor], states: dict[str, MonitorState]) -> None:
    """What is being watched, newest first; or the way to the first one."""
    active = sorted((m for m in monitors if m.is_running()), key=lambda m: m.created_at, reverse=True)
    C.rule(f"Active monitors · {len(active)}" if active else "Active monitors")
    if not active:
        design.nothing("radar", "Nothing is being watched yet", "Choose a movie and your cinemas. You get an email as soon as tickets are on sale.")
        return
    live_monitor_panel(active[0], states.get(active[0].id, MonitorState()))


# ──────────────────────────────────────────────────────────────────────────
# Pages
# ──────────────────────────────────────────────────────────────────────────
#: Films with tickets on Home at once; every one is under My Monitors.
HOME_LIVE = 2


def user_notice(monitors, states) -> None:
    """What everybody is told when checks don't run as they should (ui/notices.py)."""
    if not engine.enabled():
        return
    found = notices.for_person(st.session_state.get(ENGINE_KEY), monitors, states, now_ist())
    if found is None:
        return
    design.notice(*found)
    if auth_session.is_admin():
        st.button("Open Engine Control", key="notice_control", icon=":material/speed:", on_click=nav.go, args=(nav.CONTROL,))


def page_home(monitors, states, settings) -> None:
    """Home: who, what was found, what is watched, and the next film to watch.
    While a monitor is being set up, the page is about that.

    The pieces are drawn in reading order inside keyed containers; that order
    *is* the page on a phone, and ``ui.home.CSS`` lays the same containers out
    as a grid on a desktop.
    """
    detail.dialog(monitors, states)
    city = get_location(st.session_state.get("location") or "hyderabad")
    making = flow.making()
    user = auth_session.current_user()

    # Tickets come first — current ones only: an AVAILABLE from a check too
    # old to stand is not.
    status = home.live_status(monitors, states)
    st.session_state[HOME_STATUS_KEY] = status
    live = [(m, keys) for m in monitors if (keys := C.live_target_keys(m, states.get(m.id, MonitorState())))]

    with st.container(key="trhome"):
        home.ambience()
        with st.container(key="trstatus"):
            if making:
                design.page_head("New monitor", "You get an email as soon as tickets like these are on sale.")
            else:
                home.header(account.first_name(user, settings), city.name, avatar.mark(user, settings), now_ist())
            drain_flash()
            user_notice(monitors, states)
            if not making:
                with st.container(key="trhero"):
                    home.hero(monitors, states, mood=status[0])
                    with st.container(key="trrow_hero", horizontal=True):
                        st.button("Start monitoring", key="hero_start", type="primary", icon=":material/notifications_active:", use_container_width=True, on_click=flow.begin)
                        st.button("Explore showtimes", key="hero_explore", use_container_width=True, on_click=nav.go, args=("Showtime Explorer",))

        if live and not making:
            with st.container(key="trlive"):
                for monitor, keys in live[:HOME_LIVE]:
                    C.live_card(monitor, states[monitor.id], *keys, seen={k: seen_there(monitor, states[monitor.id], k) for k in keys})
                if len(live) > HOME_LIVE:
                    st.button(f"Tickets for {len(live) - HOME_LIVE} more", key="home_more_live", use_container_width=True, icon=":material/arrow_forward:", on_click=open_available)

        if not making:
            with st.container(key="trrail"):
                rail(monitors, states)

        with st.container(key="trwizard"):
            wizard(monitors, settings=settings, making=making)

        if not making:
            with st.container(key="trfoot"):
                home.foot()


def open_available() -> None:
    st.session_state[MONITOR_TAB] = "available"
    nav.go("My Monitors")


def seen_there(monitor: Monitor, state: MonitorState, key: str) -> tuple[str, str]:
    """(room, seat types) the cinema's own listing gives for the shows that
    were found; "" where nothing was read. Not which of them are left."""
    target, ts = monitor.target(key), state.targets.get(key)
    if target is None or ts is None or not monitor.on_engine:
        return "", ""
    dates = set(ts.date_codes or [ts.date_code])
    code = monitor.movie.id.rpartition(":")[2]
    rooms, seats = [], []
    for day in cv.engine_days():
        if day.get("venue") != target.venue_code or str(day.get("date")) not in dates:
            continue
        for film in day.get("films") or []:
            if not isinstance(film, dict) or film.get("code") != code:
                continue
            for show in film.get("shows") or []:
                if _label_of(show.get("time")) in ts.time_labels:
                    rooms.append(screens.room_of(target.venue_code, str(show.get("screen") or "")).line)
            seats += [f"{c.get('name')}{' ₹' + str(c.get('price')) if c.get('price') else ''}" for c in film.get("categories") or [] if c.get("name")]
    rooms = list(dict.fromkeys(r for r in rooms if r))
    return rooms[0] if len(rooms) == 1 else "", ", ".join(list(dict.fromkeys(seats))[:6])


def _label_of(clock) -> str:
    """"0930" as the stored show times have it: "09:30 AM"."""
    try:
        return datetime.strptime(str(clock), "%H%M").strftime("%I:%M %p")
    except ValueError:
        return ""


def achieved_pace(monitor: Monitor, state: MonitorState) -> int | None:
    """Minutes between checks as they really are, when that is more than the
    chosen interval; else None. From the state the card is drawn of, so it asks
    the store for nothing."""
    if monitor.on_engine:
        return engine.every(monitor, state) if engine.slower_because(monitor, state) else None      # said by the engine itself
    if state.pace and state.check_count >= 12 and state.pace > monitor.interval_minutes * C.PACE_SLACK:
        return round(state.pace)
    return None


def wizard(monitors, *, settings: dict, making: bool = True) -> None:
    """Setting a monitor up, step by step (``ui.flow``). On Home the first
    step, the films, is there to browse; choosing one begins the monitor."""
    step = min(max(int(st.session_state.get("step") or 1), 1), len(flow.STEPS))
    slug, movie_id = st.session_state.get("location", ""), st.session_state.get("movie_id", "")
    codes, dates = st.session_state.get("theatres", []), list(st.session_state.get("show_dates", []))
    admin = auth_session.is_admin()
    if making:
        flow.step_rail(step, st.session_state.get("furthest", 1))
        flow.summary(step)

    with st.container(border=True, key="trcard_step"):
        if making:
            flow.back_button(step)
        if step == flow.MOVIE:
            flow.place_choice()
            flow.step_movie()
        elif step == flow.CINEMAS:
            flow.step_theatres()
        elif step == flow.DATES:
            flow.step_dates()
        elif step == flow.FORMATS:
            venues = cv.selected_venues(movie_id, slug, codes, dates)

            def seats() -> None:
                if engine.enabled():
                    flow.step_screens(cv.selected_venues(movie_id, slug, codes))
                # A category watch is the administrator's. Gated here and again
                # inside, and once more where the monitor is saved.
                if admin and cv.current_platform() == "bookmyshow":
                    flow.step_category_watch(cv.selected_venues(movie_id, slug, codes), is_admin=True)

            flow.step_formats(venues,
                              coming=cv.coming_soon_codes(movie_id, slug, codes, dates),
                              capable=cv.capabilities(slug, codes),  # BookMyShow's table; empty elsewhere
                              dates_by_venue={c: cv.listed_dates(movie_id, slug, c) for c in codes},
                              dates=dates,
                              release=cv.release_watch_formats(movie_id, slug),
                              unsure=flow.unsure(movie_id, slug, codes, dates), after=seats)
        else:
            # Alerts go to the address the person signed in with — from
            # Firebase's record, never from anything typed here.
            user = auth_session.current_user()
            interval, until, email, start_now = flow.step_monitoring(user.email if user else "", is_admin=admin)
            chosen_venues = cv.selected_venues(movie_id, slug, codes)
            watching_seats = admin and cv.current_platform() == "bookmyshow"
            categories = list(st.session_state.get("chosen_categories") or []) if watching_seats else []
            show_time = (st.session_state.get(flow.SHOW_TIME_KEY) or "").strip() if watching_seats else ""
            watch, rooms = {}, {}
            if engine.enabled():
                watch, rooms = flow.chosen_watch(), flow.chosen_screens(chosen_venues)
                flow.engine_support_note(chosen_venues)
            flow.review(chosen_venues, interval, until, email, categories, show_time)
            # Ordinary accounts have a ceiling on running monitors; the
            # store refuses past it whatever this page shows, so this is
            # the explanation, not the enforcement.
            at_limit = state_store.monitor_limit_reached(monitors)
            # New monitors are the admin's to create; the store and the
            # Firestore rules refuse anyone else whatever this page shows.
            may_create = state_store.may_create_monitors()
            if not may_create:
                st.info(state_store.CREATE_MESSAGE)
            elif at_limit:
                st.warning(state_store.LIMIT_MESSAGE.format(limit=state_store.ACTIVE_MONITOR_LIMIT))
            if st.button("Start monitoring", type="primary", disabled=at_limit or not may_create,
                         use_container_width=True, key="start", icon=":material/play_arrow:",
                         help="Save this monitor. The first check runs right away, then on the "
                              "schedule you chose, until the end time."):
                start_monitor(interval, until, email, start_now, dates,
                              settings=settings, categories=categories, show_time=show_time,
                              watch=watch, screens=rooms)
            st.caption("You get an email as soon as tickets appear. The monitor goes on for the other cinemas.")


# Card actions run as ``on_click`` callbacks: the store is written *before*
# the script runs, and the one run that follows draws the result. They used
# to run inline and end with ``st.rerun()``, which interrupts the script
# mid-run. Measured in a real browser (Streamlit 1.64): once the Home rail's
# live fragment had rendered in a session, the second such interrupted stop
# on My Monitors lost the sidebar's widget state and the next run opened on
# Home. A callback never interrupts anything, so the page the person is on
# is the page they stay on.
def do_stop_monitor(monitor_id: str) -> None:
    nav.close_menus()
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
    flash("success", "Monitoring stopped. The monitor is under Completed on My Monitors.")


def do_stop_monitor_from_rail(monitor_id: str) -> None:
    """The rail's button lives in a fragment, whose own rerun would redraw
    only the rail. Everything else on the page reads this monitor too, so
    ask for the whole app — the last thing the callback does."""
    do_stop_monitor(monitor_id)
    st.rerun(scope="app")


def do_pause_from_rail(monitor_id: str) -> None:
    do_pause_monitor(monitor_id)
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
    close_panels()
    forget_monitor_keys([monitor_id])
    flash("success", "Monitor deleted.")


#: Which monitor card has its extension panel open (one at a time).
EXTEND_KEY = "m_extend_open"


def _days(n: int) -> str:
    return f"{n} day" + ("" if n == 1 else "s")


def open_extend(monitor_id: str) -> None:
    """An ``on_click``: show the extension choices. Nothing is changed here."""
    close_panels()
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
              "could not be started right away. " + ("Press \"Check now\" on the monitor to start one." if engine.enabled() else
                                                     "The next scheduled run checks it; the administrator can start one on Engine Control."))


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
    was = st.session_state.get(EDIT_KEY)
    close_panels()
    st.session_state[EDIT_KEY] = None if was == monitor_id else monitor_id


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
    close_panels()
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
    engine sees it within three minutes even if the call does not get through."""
    ok, said = request_check(monitor_id)
    if ok:
        _told(lambda: "asked" if state_store.record_retry(monitor_id, ok=True, mirror=mirrored()) else "missing", {"asked": ("success", said)})
    else:
        flash("warning", said)


DELETE_KEY_ONE = "m_delete_open"


def ask_delete(monitor_id: str) -> None:
    close_panels()
    st.session_state[DELETE_KEY_ONE] = monitor_id


def delete_panel(monitor: Monitor) -> None:
    """Deleting cannot be undone, so it is asked once, on the card itself."""
    if st.session_state.get(DELETE_KEY_ONE) != monitor.id:
        return
    with st.container(border=True, key=f"trcard_del_{monitor.id}"):
        st.markdown(f"**Delete this monitor for good?** {'It is running: no more checks and no more emails. ' if monitor.is_running() else ''}"
                    "Its history is kept.")
        with st.container(key=f"tracts_del_{monitor.id}", horizontal=True):
            st.button("Delete monitor", key=f"m_delok_{monitor.id}", type="primary", use_container_width=True, on_click=do_delete_monitor, args=(monitor.id,))
            st.button("Keep it", key=f"m_delno_{monitor.id}", use_container_width=True, on_click=st.session_state.__setitem__, args=(DELETE_KEY_ONE, None))


def close_panels() -> None:
    """One panel on a card at a time, and no menu left open over it."""
    nav.close_menus()
    for key in (EXTEND_KEY, INTERVAL_KEY, EDIT_KEY, DELETE_KEY_ONE):
        st.session_state[key] = None


def monitor_actions(monitor: Monitor, state: MonitorState, monitors) -> None:
    """What can be done with one monitor: the everyday actions as buttons, the
    others under "More". Every action rewrites the store the worker reads
    before the page is drawn, so the card never stays on screen as a stale copy."""
    mid, admin, running = monitor.id, auth_session.is_admin(), monitor.is_running()
    with st.container(key=f"tractions_{mid}"):
        if running:
            problem_panel(monitor, state)
            interval_panel(monitor, monitors)
        # A question opens over the buttons, where the eye is: under them it
        # was below a phone's screen.
        if admin and monitor.on_engine and (running or monitor.is_paused):
            edit_panel(monitor)
        extend_panel(monitor, monitors)
        delete_panel(monitor)
        with st.container(key=f"tracts_{mid}", horizontal=True):
            st.button("View details", key=f"detail_{mid}", use_container_width=True, icon=":material/open_in_full:", on_click=detail.show, args=(mid,))
            if running and monitor.on_engine:
                st.button("Pause", key=f"m_pause_{mid}", use_container_width=True, icon=":material/pause:",
                          on_click=do_pause_monitor, args=(mid,), help="Check nothing until you resume it. It remembers what it has seen.")
                st.button("Check now", key=f"m_check_{mid}", use_container_width=True, icon=":material/bolt:",
                          on_click=do_check_now, args=(mid,), help="Look at this monitor now")
            if monitor.is_paused:
                st.button("Resume", key=f"m_resume_{mid}", type="primary", use_container_width=True, icon=":material/play_arrow:",
                          on_click=do_resume_monitor, args=(mid,), help="Go on checking, with what it already knows")
            if admin and monitor.on_engine and (running or monitor.is_paused):
                st.button("Edit", key=f"m_edit_{mid}", use_container_width=True, icon=":material/edit:",
                          on_click=open_edit, args=(mid,), help="Dates, show times, seat categories and reminders")
            if not running and not monitor.is_paused:
                st.button("Start again", key=f"m_ext_{mid}", use_container_width=True, icon=":material/more_time:",
                          on_click=open_extend, args=(mid,), help="Start this monitor again for 1–5 more days")
            with st.popover("More", key=nav.menu(f"m_more_{mid}"), icon=":material/more_horiz:", use_container_width=True):
                if running:
                    st.button("Change interval", key=f"m_int_{mid}", use_container_width=True, icon=":material/timer:", on_click=open_interval, args=(mid,))
                    st.button("Extend the end time", key=f"m_ext_{mid}", use_container_width=True, icon=":material/more_time:", on_click=open_extend, args=(mid,))
                    st.button("Stop monitoring", key=f"m_stop_{mid}", use_container_width=True, icon=":material/stop:", on_click=do_stop_monitor, args=(mid,))
                elif monitor.is_paused:
                    st.button("Extend the end time", key=f"m_ext_{mid}", use_container_width=True, icon=":material/more_time:", on_click=open_extend, args=(mid,))
                if running and not monitor.on_engine and engine.enabled() and admin and not flow.unsupported([Venue(t.venue_code, t.venue_name) for t in monitor.targets]):
                    # It stays the older worker's until it is moved.
                    st.button("Move to the new engine", key=f"m_move_{mid}", use_container_width=True, icon=":material/swap_horiz:",
                              on_click=do_move_to_engine, args=(mid,))
                st.button("Delete", key=f"m_del_{mid}", use_container_width=True, icon=":material/delete:", on_click=ask_delete, args=(mid,))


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


MONITOR_TAB = "monitors_tab"
MONITOR_TABS = {"active": "Active", "available": "Tickets available", "paused": "Paused", "completed": "Completed"}


def by_tab(monitors: list[Monitor], states: dict[str, MonitorState]) -> dict[str, list[Monitor]]:
    """Which monitors each tab shows. One whose tickets were found goes on
    watching, so it is under Active as well as under Tickets available."""
    running = sorted((m for m in monitors if m.is_running()), key=lambda m: m.created_at, reverse=True)
    rest = sorted((m for m in monitors if not m.is_running()), key=lambda m: (m.stopped_at or m.created_at), reverse=True)
    return {"active": running, "available": [m for m in running if C.live_target_keys(m, states.get(m.id, MonitorState()))],
            "paused": [m for m in rest if m.is_paused], "completed": [m for m in rest if not m.is_paused]}


NOTHING_THERE = {
    "active": ("radar", "Nothing is being watched right now", "Choose a movie and your cinemas, and you get an email as soon as tickets are on sale."),
    "available": ("ticket", "No tickets on sale yet", "As soon as a check finds some, they are here with the way to book, and in your inbox."),
    "paused": ("clock", "No monitor is paused", "A paused monitor remembers what it has seen and waits here until you resume it."),
    "completed": ("check", "No monitor has ended yet", "Monitors you stop, and those that reach their end time, are kept here."),
}


def page_monitors(monitors, states) -> None:
    detail.dialog(monitors, states)
    design.page_head("My Monitors", "Everything you asked us to watch.")
    drain_flash()
    user_notice(monitors, states)
    found = by_tab(monitors, states)
    tab = design.tabs(MONITOR_TAB, MONITOR_TABS, "active", counts={k: len(v) for k, v in found.items()}, then=close_panels)
    shown = found[tab]
    if not shown:
        design.nothing(*NOTHING_THERE[tab])
        if tab in ("active", "available"):
            st.button("Start monitoring", key="monitors_start", type="primary", icon=":material/add:", use_container_width=True, on_click=start_from_monitors)
    limit = max(FINISHED_PAGE, int(st.session_state.get(FINISHED_KEY) or 0)) if tab == "completed" else len(shown)
    for monitor in shown[:limit]:
        state = states.get(monitor.id, MonitorState())
        with st.container(key=f"trcard_mon_{monitor.id}"):
            if tab == "available":
                keys = C.live_target_keys(monitor, state)
                C.live_card(monitor, state, *keys, seen={k: seen_there(monitor, state, k) for k in keys})
            else:
                C.monitor_card(monitor, state, pace=achieved_pace(monitor, state) if monitor.is_running() else None)
            monitor_actions(monitor, state, monitors)
    if limit < len(shown):
        st.button(f"Show {min(FINISHED_PAGE, len(shown) - limit)} more", key="m_more_finished",
                  use_container_width=True, icon=":material/expand_more:",
                  on_click=st.session_state.__setitem__, args=(FINISHED_KEY, limit + FINISHED_PAGE))
    if monitors:
        # "All" means all of this account's monitors, in every tab: the
        # confirmation says how many, and does the deleting.
        with st.container(key="trdanger"):
            st.button("Delete all monitors", key="m_delete_all", icon=":material/delete_sweep:", on_click=ask_delete_all,
                      help="Delete every monitor on this account, active and finished. Asks first.")
        delete_all_panel(monitors)
    else:
        st.session_state[DELETE_ALL_KEY] = False


def start_from_monitors() -> None:
    nav.go("Home")
    flow.begin()


def page_history(history, monitors) -> None:
    design.page_head("History", "What happened with your monitors, newest first.")
    drain_flash()
    if not history:
        design.nothing("history", "Nothing here yet", "Tickets found, emails sent and monitors started or stopped are listed here.")
        return
    timeline.draw(history, languages_of(monitors), {m.id: m.movie.poster_url for m in monitors if m.movie.poster_url})


def page_settings(settings) -> None:
    """The person's own: name and face, where alerts go, how the page is, the
    account. What the engine does is on Engine Control."""
    design.page_head("Settings", "Your profile, your alerts and how TicketRadar looks for you.")
    drain_flash()
    user = auth_session.current_user()
    if user is None:
        return
    admin = auth_session.is_admin()
    left, right = st.columns(2, gap="medium")
    with left:
        account.settings_card(user, settings, mirror=mirrored(), notify=flash)
        prefs.card(settings, admin=admin, mirror=mirrored(), notify=flash)
    with right:
        notification_card(user)
        account_card(user, admin)


def notification_card(user) -> None:
    with st.container(border=True, key="trcard_notify"):
        C.step_header("mail", "Notifications", "You get an email as soon as tickets like yours are on sale.")
        # Alerts — and the test message — go to the account's own verified
        # address and nowhere else, so it is shown, not edited.
        st.session_state["settings_email"] = user.email
        st.text_input("Notification email", key="settings_email", disabled=True, help="Alerts go to the verified email address you sign in with.")
        if st.button("Send test email", use_container_width=True, key="test_email", icon=":material/send:",
                     help="Send one test message to your account's email address"):
            try:
                # The recipient is the signed-in account's own address, from
                # the server-side session; the send is rate-limited per
                # account and per server, not per browser.
                sent_to = send_account_test_email(user.uid, user.email)
            except NotificationError as exc:
                flash("error", str(exc))
            else:
                flash("success", f"Test email sent to {sent_to}.")
            st.rerun()
        if not is_configured():
            C.status_line("wait", "Test messages aren't set up on this website. Ticket alerts don't depend on them." if engine.enabled() else
                          "Test messages aren't set up on this website.")
        elif engine.enabled():
            C.status_line("info", "A test that arrives shows that your address works. Ticket alerts come from another sender, so look in Spam once if one seems missing.")


def account_card(user, admin: bool) -> None:
    with st.container(border=True, key="trcard_account"):
        C.step_header("user", "Account", "The account you are signed in with.")
        C.html(f'<div class="tr-diag"><div><span>Signed in as</span><b>{C.e(user.email)}</b></div>'
               f'<div><span>Kind of account</span><b>{"Administrator" if admin else "Member"}</b></div>'
               f'<div><span>TicketRadar</span><b>Version {C.e(APP_VERSION)}</b></div></div>')
        if admin:
            st.button("Open Engine Control", key="set_control", use_container_width=True, icon=":material/speed:", on_click=nav.go, args=(nav.CONTROL,))
        if st.button("Sign out", key="set_signout", use_container_width=True, icon=":material/logout:"):
            auth_session.sign_out()
            st.rerun()
        with st.container(key="trdanger_account"):
            st.button("Delete account", key="set_delete", use_container_width=True, icon=":material/delete_forever:", on_click=ask_delete_account,
                      help="Permanently delete your TicketRadar account and its data. Asks first.")


def page_control(monitors, states, history, settings) -> None:
    """Engine Control, for the administrator alone. Asked here too, and not
    only where the page is chosen: nothing below may be drawn for anybody else."""
    if not auth_session.is_admin():
        return
    drain_flash()
    control.page(list(monitors), states or {}, history, settings, admin=auth_session.is_admin(), mirror=mirrored(), notify=flash, older=storage_card)


def storage_card() -> None:
    """The catalogue of the older GitHub job: for a website without the engine."""
    with st.container(border=True, key="trcard_storage"):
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
                              "The film is being read — look for it among the movies in a minute or two." if ok else msg)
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
        # An address, an old session or a widget message that names a page this
        # account does not have ends at Home (ui/nav.py).
        current = widget_state.hold("page", "Home", valid=lambda p: nav.page_for(p) == p)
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
        design.inject(prefs.apply(settings, auth_session.is_admin()))
        page = nav.page_for(sidebar(sum(1 for m in monitors if m.is_running()), settings))
        avatar.picker(user, settings, mirror=mirrored(), notify=flash)
        delete_account_panel()

        # A new page, and a new step of a monitor being set up, begin at the top.
        place = f"{page}/{st.session_state.get('step')}" if page == "Home" and flow.making() else page
        if st.session_state.get("_page_seen") != place:
            st.session_state["_page_seen"] = place
            st.session_state["_nav_count"] = st.session_state.get("_nav_count", 0) + 1
        C.scroll_to_top(f"{page}#{st.session_state.get('_nav_count', 0)}")

        if reads_history(page) and history is None:
            # The radio moved within this run (it cannot, today); read it now.
            history = state_store.load_history()
        if page == "Home":
            page_home(monitors, states, settings)
        elif page == "Showtime Explorer":
            # Browsing only: reads the catalogue and BookMyShow's listings,
            # writes nothing a monitor owns (ui/explorer.py).
            drain_flash()
            explorer.page()
        elif page == "My Monitors":
            page_monitors(monitors, states)
        elif page == "History":
            page_history(history, monitors)
        elif page == nav.CONTROL:
            page_control(monitors, states, history, settings)
        else:
            page_settings(settings)

        C.html(
            '<div class="tr-version tr-page-foot">'
            f"<span>TicketRadar {APP_VERSION}</span>"
            f"<span>{C.e(fmt_time(now_ist()))} IST</span></div>"
        )
        nav.bottom_bar(page)


main()
