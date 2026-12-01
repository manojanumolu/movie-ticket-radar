"""The authenticated boundary around the app.

``require_user()`` is the one call ``app.py`` makes before it renders
anything of its own. Either somebody is signed in — from this session, or
restored from the cookie Google just re-validated — and the app continues
with their :class:`AuthUser`; or the login page is drawn and the script
stops right there. Nothing below the call runs for a visitor.

Three fixed, always-present slots
---------------------------------
Every page renders inside keyed containers this gate creates
*unconditionally, in the same order, every run*:

* ``tr_chrome`` — the zero-height cookie writer.
* ``tr_page``   — the login page, the restoring beat or its recovery screen.
* ``tr_app``    — the signed-in app.

Streamlit reconciles the DOM by an element's position. A keyed
``st.container`` that moves position between runs — which is exactly what
happened when the cookie writer's iframe appeared on one run and not the next
— is not garbage-collected, so the previous page's account chip and the login
shell piled up on top of each other after a sign-out/sign-in. Pinning the
slots to a fixed position keeps every login⇄app transition a clean swap: the
app renders inside :func:`app_container`.

The app has a slot of its own (Phase 6). When it shared ``tr_page`` with the
login page, the app's first element replaced the login page's stylesheet and
its first keyed container took over the login shell's block, old children and
all, while the run was still waiting on the store: for a moment the login page
was bare text beside the rail. In its own slot the app never touches the login
page's elements. The theme keeps ``tr_app`` hidden while ``tr_page`` still
holds the previous page (stale, and still styled), and Streamlit removes that
page at the end of the run — so the swap from the styled login page (or the
restoring beat) to the finished app happens in one step, with no blank frame
between them.
"""

from __future__ import annotations

import threading

import streamlit as st

from auth import firebase, session
from auth.session import AuthUser

#: The slots from the current run — ``page`` (``tr_page``) for the login page and
#: the restoring beat, ``container`` (``tr_app``) for the app — so ``main()`` can
#: render the app into the very container the gate reserved. Valid only within one run —
#: and held per *thread*, because Streamlit runs every session's script on
#: its own thread and all of them share this module. A plain module global
#: here was one slot for the whole process: with two sessions running at
#: once (a second tab; the Google popup and the tab that opened it, which
#: rerun together by design) one session could set it, spend a few hundred
#: milliseconds in ``restore()``, and then render its whole page into the
#: container the *other* session had meanwhile put there.
_page = threading.local()


def app_container():
    """The fixed ``tr_app`` slot the authenticated app renders into."""
    return getattr(_page, "container", None)


def require_user() -> AuthUser:
    firebase.log_config_once()
    # A sign-out or a sign-in on the previous run asked for the session to
    # be wiped; this is the first thing that runs, before any widget.
    session.apply_pending_reset()

    from ui import login

    # A return from Firebase's "email verified" page may sign the user in
    # (or prefill the sign-in form). It has to run before we decide who is
    # signed in, and before either page is drawn.
    login.handle_verified_return()

    # The three fixed slots, always here and always in this order.
    chrome = st.container(key="tr_chrome")
    _page.page = st.container(key="tr_page")
    _page.container = st.container(key="tr_app")

    # The in-memory session is the fast path: while this Streamlit session is
    # authenticated nothing is read from the browser at all.
    from_memory = session.current_user()

    # A Google popup whose sign-in has just succeeded: not the app — one
    # line, the signal to the opener, and the popup closes itself.
    popup_done = from_memory is not None and bool(st.session_state.get(session.POPUP_DONE_KEY))

    with chrome:
        login.entrance()
        if from_memory is None:
            # Somebody may be about to see the login page, and its Google link
            # needs a ``state`` the browser already holds when it is clicked.
            # Minting it here — before the bridge renders — means the same
            # bridge pass that reports the jar also writes it, so the link
            # and its cookie agree from the first paint. If a restore then
            # signs the person in, an unused ten-minute cookie is all it cost.
            # On a return from Google this mints nothing: the cookie the
            # link was made with is the one about to be compared.
            login.prepare_google()
            # A frame that is out of time is replaced on this very run.
            session.watch_bridge()
        # Queue any pending cookie write, then run the bridge once. The bridge
        # performs the writes and brings back what the browser holds — on
        # Community Cloud that is the only way the cookie ever reaches Python.
        session.flush_cookie()
        session.run_bridge(signal=session.GOOGLE_SIGNAL if popup_done else "")

    if popup_done:
        with _page.page:
            login.popup_done()
        st.stop()

    user = from_memory
    if user is None:
        if session.google_signal_pending():
            # The popup told this tab it has signed in. That is not proof of
            # anything; it is a reason to look at the jar once more, and to
            # let restore() — Google's answer to the refresh token — decide.
            print("[auth] gate: google popup signalled; restoring", flush=True)
            session.allow_restore_again()
        # A restore that Google could not answer is asked again when its
        # retry is due — and only then.
        session.watch_restore()
        user = session.restore()
        if user is None and session.BRIDGE_ENABLED and not session.bridge_answered():
            # The browser has not answered yet. Rendering the login page now
            # would be a guess, and no answer is not a session either. Nobody
            # gets in on this path: it ends with the beat, the recovery screen,
            # or, if the person asks for it, the login page.
            if not session.bridge_skipped():
                runs = int(st.session_state.get(session.BRIDGE_RUNS_KEY, 0)) + 1
                st.session_state[session.BRIDGE_RUNS_KEY] = runs
                print(f"[auth] gate: waiting for the browser bridge (run {runs} "
                      f"mount={session.bridge_mount()})", flush=True)
                with _page.page:
                    if session.bridge_needs_recovery():
                        _recovery()
                    else:
                        _restoring()
                    if session.bridge_deadline() is not None:
                        _bridge_watchdog()
                st.stop()
            print("[auth] gate: no browser answer; login page by request", flush=True)
        if user is None and session.restore_unavailable():
            # The browser holds a session cookie, but Google could not be
            # reached to confirm it. That is not "signed out": showing the
            # login form here is what made a signed-in person look signed out
            # until they happened to reload. Still closed — no app, no account
            # — and the retries are a fixed, short schedule.
            print("[auth] gate: sign-in service unavailable; waiting to retry the restore", flush=True)
            with _page.page:
                if session.restore_needs_recovery():
                    _restore_recovery()
                else:
                    _restoring()
                if session.restore_deadline() is not None:
                    _restore_watchdog()
            st.stop()
        if user is None:
            # Back from Google? The browser has answered, so the state cookie
            # is readable; a genuine return signs in and reruns, anything
            # else becomes a line on the login page.
            user = login.handle_google_return()

    session.log_cookie_report()
    # Closes the loop on the two cases a restore log alone cannot show: a user
    # that was restored but is not rendered, and a user cleared after this
    # point. Booleans only — never a UID, an email or a token.
    print(f"[auth] gate: in_memory={from_memory is not None} user_present={user is not None} "
          f"admin={str(bool(user is not None and user.admin)).lower()} "
          f"renders={'app' if user is not None else 'login'}", flush=True)

    if user is None:
        with _page.page:
            login.render()
            _diag_panel()
        st.stop()
    return user


@st.fragment(run_every=session.BRIDGE_TICK_SECONDS)
def _bridge_watchdog() -> None:
    """What makes the wait end.

    A frame that never loads never answers, and no answer means no rerun: a
    wait that only counted script runs stayed on its first run for as long as
    the tab was open. This asks the page to check the clock on a timer, and
    it is drawn only while a deadline is pending, so the checks stop when the
    schedule ends. It decides nothing about who is signed in: it either does
    nothing or asks for one normal run of the gate.
    """
    if session.bridge_due():
        st.rerun(scope="app")


@st.fragment(run_every=session.BRIDGE_TICK_SECONDS)
def _restore_watchdog() -> None:
    """Ends a wait for Google: when the next retry is due, one normal run of
    the gate. Checks the clock only; drawn only while a retry is scheduled."""
    if session.restore_due():
        st.rerun(scope="app")


def _restore_recovery() -> None:
    """Google has not answered for a while. Still closed; the buttons only
    choose what happens next, and the session cookie is untouched."""
    from ui import restoring

    restoring.recovery(on_retry=session.retry_restore, on_sign_in=session.skip_restore_wait,
                       retrying=session.restore_deadline() is not None,
                       title=restoring.UNAVAILABLE_TITLE, body=restoring.UNAVAILABLE_BODY,
                       hint=restoring.UNAVAILABLE_HINT)


def _recovery() -> None:
    """The wait has gone on too long to keep calling it a wait. Still closed:
    no app, no account, and the buttons only choose what happens next."""
    from ui import restoring

    restoring.recovery(on_retry=session.retry_bridge, on_sign_in=session.skip_bridge_wait,
                       retrying=session.bridge_deadline() is not None)


def _restoring() -> None:
    """The beat while the browser is asked what it holds.

    On Community Cloud this is the first thing a returning person sees, for
    as long as one component round trip and one more script run take. It
    used to draw nothing at all — a dark page with the bridge's placeholder
    bar, measured at a couple of seconds on the deployed app — and then a
    logo and one grey status line, which still read like something had
    stalled. ``ui.restoring`` draws the wait on purpose instead: the app's
    own radar, sweeping, and two lines that settle on what is actually
    happening.

    It is a cover, never a delay. The beat itself waits for nothing: it is
    one CSS animation on one block of markup, and the run that finishes the
    restore replaces it with the app wherever the sweep happens to be. Ending
    the wait is :func:`_bridge_watchdog`'s job. The login page still stays out
    of this path — showing a sign-in form to somebody already signed in is the
    bug it exists to avoid — and there is nothing private on screen: the radar
    and the brand are both on the login page.

    ``st.markdown`` runs a fragment through a Markdown parser first and an
    indented line becomes a code block, so the markup is built in
    ``ui.restoring`` and rendered through ``ui.components.html``, which
    cleans it.
    """
    from ui import restoring

    restoring.screen()


def _diag_panel() -> None:
    """``?diag=1``: the same value-free facts the log carries, on screen.

    For diagnosing a deployment whose logs are not to hand. It shows counts and
    booleans only — no cookie value, token, key, UID or address — and nothing
    at all unless the parameter is present.
    """
    try:
        if str(st.query_params.get("diag") or "") != "1":
            return
    except Exception:  # noqa: BLE001
        return
    report = session.cookie_report()
    st.caption("cookie diagnostics — " + " · ".join(f"{k}={v}" for k, v in report.items()))


__all__ = ["app_container", "require_user"]
