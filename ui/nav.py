"""Where a person can go, and who may go there.

The pages are one radio in the sidebar, as they always were. ``Engine
Control`` is in it only for an account whose Firebase record carries the
``admin`` claim (``auth.session.is_admin``: server-side session state, which
no page, address or browser can set). Being left out of the list is not the
guard: ``page_for`` decides again on every run which page is drawn, and
``app.page_control`` asks once more before it reads anything.
"""

from __future__ import annotations

import streamlit as st

from auth import session as auth_session

MEMBER_PAGES = ["Home", "Showtime Explorer", "My Monitors", "History", "Settings"]
CONTROL = "Engine Control"

#: The phone's bar: key, page, label, icon. Engine Control is in the sidebar
#: and, for the administrator, on Settings.
BAR = (("home", "Home", "Home", ":material/home:"), ("explore", "Showtime Explorer", "Explore", ":material/local_movies:"),
       ("monitors", "My Monitors", "Monitors", ":material/notifications_active:"), ("history", "History", "History", ":material/history:"),
       ("settings", "Settings", "Settings", ":material/settings:"))


def pages() -> list[str]:
    return [*MEMBER_PAGES, CONTROL] if auth_session.is_admin() else list(MEMBER_PAGES)


def page_for(wanted: object) -> str:
    """The page that may be drawn: the wanted one when this account has it."""
    return wanted if isinstance(wanted, str) and wanted in pages() else "Home"


def go(page: str) -> None:
    """A button's callback: open ``page``, if this account has it."""
    st.session_state["page"] = page_for(page)
    close_menus()


MENU_KEY = "menus_used"


def menu(name: str) -> str:
    """A pop-over's key. Streamlit leaves one open after a button in it was
    pressed; with the next key it is another, and closed."""
    return f"{name}_{int(st.session_state.get(MENU_KEY) or 0)}"


def close_menus() -> None:
    st.session_state[MENU_KEY] = int(st.session_state.get(MENU_KEY) or 0) + 1


def bottom_bar(current: str) -> None:
    """The phone's navigation, fixed to the foot of the screen. Drawn always
    and shown by width alone, so turning the phone moves nothing."""
    with st.container(key="trbottom", horizontal=True):
        for key, page, label, glyph in BAR:
            st.button(label, key=f"nav_{key}", icon=glyph, type="primary" if page == current else "secondary", use_container_width=True,
                      on_click=go, args=(page,))


__all__ = ["BAR", "CONTROL", "MEMBER_PAGES", "bottom_bar", "close_menus", "go", "menu", "page_for", "pages"]
