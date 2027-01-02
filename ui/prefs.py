"""A person's own choices about the page: how often a new monitor checks by
default, how close things stand, and whether anything moves.

They are kept on the person's own settings document (``users/{uid}``), beside
the display name and the avatar, so they are there on every device. An absent
or unknown value is the default; nothing here touches a monitor that exists.
"""

from __future__ import annotations

from typing import Any, Callable

import streamlit as st

from monitor import engine, policy
from monitor.state import invalidate_cache, load_settings, save_settings
from ui import components as C
from ui import design

FIELD = "ui_preferences"
#: Where the wizard finds the default interval (``ui.flow``).
INTERVAL_KEY = "pref_interval"
SPACING = {"comfortable": "Comfortable", "compact": "Compact"}
MOTION = {"on": "On", "off": "Off"}


def keep(field: str, value: Any, *, mirror: bool) -> None:
    """Change one field of the person's settings document and leave the rest.

    The store writes the document whole, and the page's copy may be as old as
    the page: a phone left open would undo what was changed on a laptop since.
    So the document is read again first. A read that fails raises, and nothing
    is written."""
    invalidate_cache("settings")
    save_settings({**load_settings(), field: value}, mirror=mirror)


def intervals(admin: bool) -> list[int]:
    """What this account may choose, as in the monitor's own step."""
    from ui import flow

    if engine.enabled():
        return [n for n in policy.ENGINE_INTERVALS if admin or n in policy.MEMBER_INTERVALS]
    return flow.ADMIN_INTERVALS if admin else flow.INTERVALS


def read(settings: Any, admin: bool) -> dict[str, Any]:
    raw = settings.get(FIELD) if isinstance(settings, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    usual = policy.ENGINE_DEFAULT_INTERVAL if engine.enabled() else 10
    allowed = intervals(admin)
    wanted = raw.get("interval")
    return {"interval": wanted if type(wanted) is int and wanted in allowed else usual if usual in allowed else allowed[0],
            "spacing": _one_of(raw.get("spacing"), SPACING, "comfortable"), "motion": _one_of(raw.get("motion"), MOTION, "on")}


def _one_of(value: Any, known: dict[str, str], usual: str) -> str:
    return value if isinstance(value, str) and value in known else usual


def apply(settings: Any, admin: bool) -> str:
    """Before the page is drawn: the styles this person's choices add. The
    default interval waits in the session for the next new monitor; one being
    set up keeps the interval it has."""
    mine = read(settings, admin)
    if st.session_state.get(INTERVAL_KEY) != mine["interval"]:
        st.session_state[INTERVAL_KEY] = mine["interval"]
        if st.session_state.get("step", 1) == 1:
            st.session_state["engine_interval" if engine.enabled() else "interval"] = mine["interval"]
    return (design.COMPACT if mine["spacing"] == "compact" else "") + (design.STILL if mine["motion"] == "off" else "")


def _save(admin: bool, mirror: bool, notify: Callable[[str, str], None]) -> None:
    mine = {"interval": st.session_state.get("pref_interval_pick"), "spacing": st.session_state.get("pref_spacing"), "motion": st.session_state.get("pref_motion")}
    mine = read({FIELD: mine}, admin)                     # only what this account may choose is ever stored
    try:
        keep(FIELD, mine, mirror=mirror)
    except Exception as exc:  # noqa: BLE001 - never claimed as saved
        print(f"[prefs] not saved ({type(exc).__name__})", flush=True)
        notify("error", "Your preferences could not be saved just now. Try again in a moment.")
        return
    notify("success", "Your preferences are saved.")


def card(settings: dict[str, Any], *, admin: bool, mirror: bool, notify: Callable[[str, str], None]) -> None:
    mine, allowed = read(settings, admin), intervals(admin)
    with st.container(border=True, key="trcard_prefs"):
        C.step_header("filter", "Preferences", "Saved with your account, on every device.")
        st.selectbox("Check new monitors every", allowed, index=allowed.index(mine["interval"]), key="pref_interval_pick",
                     format_func=lambda n: f"{n} minute{'s' if n != 1 else ''}", help="The starting choice for a new monitor. The ones you have keep theirs.")
        st.radio("Spacing", list(SPACING), index=list(SPACING).index(mine["spacing"]), key="pref_spacing", horizontal=True, format_func=SPACING.get)
        st.radio("Background animation", list(MOTION), index=list(MOTION).index(mine["motion"]), key="pref_motion", horizontal=True, format_func=MOTION.get,
                 help="Also off by itself when your device asks for less motion.")
        st.button("Save preferences", key="pref_save", use_container_width=True, icon=":material/save:", on_click=_save, args=(admin, mirror, notify))


__all__ = ["FIELD", "INTERVAL_KEY", "apply", "card", "intervals", "keep", "read"]
