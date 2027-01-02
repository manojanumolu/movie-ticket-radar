"""Showtime Explorer — "Find your movie. Find your theatre. Find your time."

A browsing page inside the TicketRadar shell. Two ways in:

* **By movie** — where and when a film is playing across Hyderabad;
* **By theatre** — every film and showtime at one theatre.

Both end in the same results: a time-first list across every theatre, or the
same shows grouped (by theatre for a film, by film for a theatre).

Rules this page keeps:

* It never writes anything a monitor owns. No import of the monitor store's
  write paths, no wizard key touched; its session keys all start ``sx_``.
* Filters never read BookMyShow. Only a new film/theatre/date — or the
  Refresh action — does, through ``explorer.source`` (cached, single-flight,
  budgeted). Every widget marks its rerun UI-only, so the page also skips
  the account's store reads (``app.load_view``).
* The public app may not ask BookMyShow at all (``explorer.source.
  can_read_live``). There the page shows what the scheduled catalogue sync
  saved — it says so, makes no attempt that would be refused, and its button
  is "Reload", which picks up newly saved showtimes.
* Every result says where it came from and when: live, cached, or the
  catalogue sync's snapshot — never "live" for data that is not.
* A listed show is not a claim that seats are free. The only seat fact shown
  is "Sold out", and only when every seat category BookMyShow returned said so.
* Prices are BookMyShow's listed ticket prices from the read on screen
  (``explorer.prices``) — a range, "₹X onwards", or "Price unavailable";
  never estimated, never from the snapshot, never carried between reads.
* Formats are filtered by what each show's own text names (``explorer.formats``),
  grouped in a compact picker; any chosen format matches (OR).
"""

from __future__ import annotations

from datetime import datetime, time as dtime, timedelta

import streamlit as st

from config.timezone import fmt_time, now_ist
from explorer import catalog, formats as F, prices as P, query as Q, source as S
from explorer import snapshot as snap_store
from explorer.classify import MULTIPLEX, SINGLE_SCREEN
from monitor import engine
from ui import catalogue_health
from ui import catalogue_view as cv
from ui import components as C
from ui import flow
from content import explorer_dialogues, format_directory as fmtdir
from ui import crafts, radar
from ui import home as home_ui
from ui import widget_state
from ui.theme import sheet

MODES = {
    "movie": ("By movie", "Find where and when a movie is playing.", "movie"),
    "theatre": ("By theatre", "See every movie and showtime at a theatre.", "cinema"),
}
DAYS = 7
PAGE_SIZE = 120
TYPE_CHOICES = ["All theatres", MULTIPLEX, SINGLE_SCREEN]

#: Every key this page owns. Nothing here touches any other key.
DEFAULTS = {
    "sx_mode": "movie",
    "sx_date": "",
    "sx_from": dtime(0, 0),
    "sx_to": dtime(23, 59),
    "sx_area": [],
    "sx_ops": [],
    "sx_type": TYPE_CHOICES[0],
    "sx_lang": [],
    "sx_fmt": [],
    "sx_view": "time",
    "sx_limit": PAGE_SIZE,
}
#: Filters that only mean something across many theatres (By movie).
CITY_FILTERS = ("sx_area", "sx_ops", "sx_type")
LOADED = "sx_loaded"
FORCE = "sx_force"
REFRESH_NOTE = "sx_refresh_note"


def _ui_only() -> None:
    flow.mark_ui_only()


#: The time window's widgets, re-sent to the browser on every run (``_boot``).
WINDOW_KEYS = ("sx_from", "sx_to")


def _boot() -> None:
    for key, value in DEFAULTS.items():
        if key not in WINDOW_KEYS:
            st.session_state.setdefault(key, list(value) if isinstance(value, list) else value)
    # The window is re-sent on every run. Otherwise a run that ended early
    # (st.stop() in the gate or on a storage error) leaves the server holding
    # the window while the browser has forgotten the inputs, and they come
    # back showing the server's clock ("now", UTC) — From = To, refused.
    # The person's own times are what is re-sent; only a missing or broken
    # value becomes the whole day (ui/widget_state.py).
    # A copy outside the widget keys (``…_keep``) also carries the window
    # across a visit to another page: Streamlit deletes a widget's key after
    # a run that did not draw it, which used to bring the person back to the
    # whole day instead of the window they chose.
    for key in WINDOW_KEYS:
        fallback = st.session_state.get(f"{key}_keep", DEFAULTS[key])
        if not isinstance(fallback, dtime):
            fallback = DEFAULTS[key]
        value = widget_state.hold(key, fallback, valid=lambda v: isinstance(v, dtime))
        st.session_state[f"{key}_keep"] = value
    dates = date_codes()
    if st.session_state.get("sx_date") not in dates:
        st.session_state["sx_date"] = dates[0]


def date_codes(at: datetime | None = None) -> list[str]:
    today = (at or now_ist()).date()
    return [(today + timedelta(days=i)).strftime("%Y%m%d") for i in range(DAYS)]


def date_label(code: str, at: datetime | None = None) -> tuple[str, str]:
    day = datetime.strptime(code, "%Y%m%d").date()
    today = (at or now_ist()).date()
    name = "Today" if day == today else "Tomorrow" if day == today + timedelta(days=1) else day.strftime("%a")
    return name, f"{day.day} {day.strftime('%b')}"


# ── callbacks: each changes only this page's own keys ───────────────────
def _set_mode(mode: str) -> None:
    _ui_only()
    if st.session_state.get("sx_mode") == mode:
        return
    st.session_state["sx_mode"] = mode
    # Area, operator and theatre type mean nothing for one theatre; the
    # date, the time window, language and format carry over.
    if mode == "theatre":
        for key in CITY_FILTERS:
            st.session_state[key] = DEFAULTS[key] if not isinstance(DEFAULTS[key], list) else []
    st.session_state["sx_limit"] = PAGE_SIZE


def _set_date(code: str) -> None:
    _ui_only()
    st.session_state["sx_date"] = code
    st.session_state["sx_limit"] = PAGE_SIZE


def _set_window(start: dtime, end: dtime) -> None:
    _ui_only()
    st.session_state["sx_from"], st.session_state["sx_to"] = start, end


def _set_view(view: str) -> None:
    _ui_only()
    st.session_state["sx_view"] = view


def _refresh() -> None:
    _ui_only()
    st.session_state[FORCE] = True


def _more() -> None:
    _ui_only()
    st.session_state["sx_limit"] = st.session_state.get("sx_limit", PAGE_SIZE) + PAGE_SIZE


def _clean(key: str, allowed: list[str]) -> None:
    """Drop a stored pick the current options no longer contain — before the
    widget is drawn, which is the only time Streamlit lets a page set it."""
    current = st.session_state.get(key) or []
    kept = [v for v in current if v in allowed]
    if kept != current:
        st.session_state[key] = kept


# ── drawing ─────────────────────────────────────────────────────────────
def _label(icon: str, text: str) -> None:
    """A field label in the panel: the product's icon, then the mono caption."""
    C.html(f'<div class="tr-field-label tr-sx-label">{C.icon(icon, 13)}<span>{C.e(text)}</span></div>')


def day_tile(code: str, selected: bool) -> None:
    """A date as a ticket stub: the day's name, its number, the month."""
    day = datetime.strptime(code, "%Y%m%d").date()
    name, _ = date_label(code)
    C.html(f'<div class="tr-sx-day{" selected" if selected else ""}"><span class="k">{C.e(name)}</span>'
           f'<b>{day.day}</b><span class="m tr-mono">{C.e(day.strftime("%b"))}</span></div>')


def mode_tile(mode: str, selected: bool) -> None:
    title, line, glyph = MODES[mode]
    C.html(
        f'<div class="tr-sx-mode{" selected" if selected else ""}">'
        f'<div class="ic">{C.icon(glyph, 20)}</div>'
        f'<div class="tx"><div class="t">{C.e(title)}</div><div class="s">{C.e(line)}</div></div>'
        f'<div class="tick">{C.icon("check", 13, "#fff", "2.4")}</div></div>'
    )


def _modes(mode: str) -> None:
    for column, key in flow.grid(list(MODES), 2, "sxmode"):
        with column:
            sel = key == mode
            flow.pick(f"sxmode_{key}", "Selected" if sel else f"Search {MODES[key][0].lower()}",
                      lambda k=key, s=sel: mode_tile(k, s), on_click=_set_mode, args=(key,))


def _dates(selected: str) -> None:
    _label("calendar", "Date")
    for column, code in flow.grid(date_codes(), DAYS, "sxdate"):
        with column:
            name, sub = date_label(code)
            sel = code == selected
            flow.pick(f"sxdate_{code}", "Selected" if sel else f"Show {name} {sub}",
                      lambda c=code, x=sel: day_tile(c, x),
                      on_click=_set_date, args=(code,))


def _window() -> tuple[int, int] | None:
    _label("clock", "Time window · IST")
    with st.container(key="trpair_sxwin"):
        a, b = st.columns(2, gap="small")
        a.time_input("From", key="sx_from", step=timedelta(minutes=15), on_change=_ui_only)
        b.time_input("To", key="sx_to", step=timedelta(minutes=15), on_change=_ui_only)
    with st.container(key="sxpresets"):
        cols = st.columns(len(Q.PRESETS), gap="small")
        current = (st.session_state.get("sx_from"), st.session_state.get("sx_to"))
        for col, (label, lo, hi) in zip(cols, Q.PRESETS):
            col.button(label, key=f"sxpre_{label.lower().replace(' ', '_')}", use_container_width=True,
                       type="primary" if current == (lo, hi) else "secondary",
                       help=f"{Q.fmt_clock(lo)} – {Q.fmt_clock(hi)}",
                       on_click=_set_window, args=(lo, hi))
    try:
        return Q.validate_window(st.session_state.get("sx_from"), st.session_state.get("sx_to"))
    except Q.WindowError as exc:
        C.status_line("bad", str(exc))
        return None


FILTER_ICONS = {"Area": "location", "Operator": "theatre", "Theatre type": "cinema",
                "Language": "language", "Format": "format"}


def _multiselect(column, label: str, key: str, opts: list[str], placeholder: str) -> None:
    _clean(key, opts)
    with column:
        _label(FILTER_ICONS.get(label, "filter"), label)
        st.multiselect(label, opts, key=key, placeholder=placeholder, label_visibility="collapsed",
                       on_change=_ui_only, disabled=not opts)


#: The format picker's pill groups, one widget each (``explorer.formats``).
FMT_KEYS = {group: f"sx_fmt_{key}" for group, key in F.GROUP_KEYS.items()}
FMT_AVAILABLE = "sx_fmt_avail"


def _fmt_set(values: list[str]) -> None:
    """Select all / Clear: the chosen formats, as one list this page owns."""
    _ui_only()
    st.session_state["sx_fmt"] = list(values)


def _fmt_changed() -> None:
    """A pill group's ``on_change``: the choice is every group's pills
    together. Only the groups offered on this run are read."""
    _ui_only()
    available = st.session_state.get(FMT_AVAILABLE) or []
    picked: list[str] = []
    for group, items in F.grouped(available):
        chosen = set(st.session_state.get(FMT_KEYS[group]) or [])
        picked.extend(v for v in items if v in chosen)          # the picker's order, not the click order
    st.session_state["sx_fmt"] = list(dict.fromkeys(picked))


def format_summary(selected: list[str], available: list[str]) -> str:
    """The picker's closed label: "All formats", "Dolby Atmos, 4K Laser", or
    "Dolby Atmos, 4K Laser +2" — compact, whatever is chosen."""
    chosen = F.effective(selected, available)
    if not chosen:
        return "All formats"
    head = ", ".join(chosen[:2])
    return head if len(chosen) <= 2 else f"{head} +{len(chosen) - 2}"


def _format_picker(column, available: list[str]) -> None:
    """Formats in four groups — Standard, Premium screen & projection, Premium
    audio, More formats — as pills in a popover, so the closed field stays one
    line and the open one is short. Select all and Clear sit at its top; any
    chosen format matches (OR); choosing all is the same as choosing none."""
    st.session_state[FMT_AVAILABLE] = list(available)
    current = [f for f in (st.session_state.get("sx_fmt") or []) if f in available]
    if current != st.session_state.get("sx_fmt"):
        st.session_state["sx_fmt"] = current
    with column:
        _label(FILTER_ICONS["Format"], "Format")
        label = format_summary(current, available)
        with st.popover(label, key="sx_fmt_pop", width="stretch", disabled=not available,
                        type="primary" if F.effective(current, available) else "secondary",
                        help="Choose formats — a show with any chosen format is listed"):
            C.html('<div class="tr-sx-fmtpop"><b>Formats</b><span>A show is listed when it has '
                   '<em>any</em> chosen format, as BookMyShow names it.</span></div>')
            with st.container(key="trpair_sxfmtact"):
                a, b = st.columns(2, gap="small")
                a.button("Select all", key="sx_fmt_all", on_click=_fmt_set, args=(list(available),),
                         use_container_width=True, disabled=bool(available) and set(available) <= set(current))
                b.button("Clear", key="sx_fmt_none", on_click=_fmt_set, args=([],),
                         use_container_width=True, disabled=not current)
            for group, items in F.grouped(available):
                key = FMT_KEYS[group]
                # Drawn from the one stored choice on every run, so Select
                # all, Clear and the chips outside always agree with the pills.
                st.session_state[key] = [f for f in current if f in items]
                st.pills(group, items, selection_mode="multi", key=key, on_change=_fmt_changed,
                         width="stretch")


def _active_formats(available: list[str]) -> None:
    """The chosen formats, compactly, under the filters — with a Clear that
    is always one tap away (the picker itself may be closed)."""
    chosen = F.effective(st.session_state.get("sx_fmt") or [], available)
    if not chosen:
        return
    with st.container(key="trpair_sxfmton"):
        left, right = st.columns([5, 1.2], gap="small", vertical_alignment="center")
        with left:
            C.html('<div class="tr-sx-fmton"><span class="k tr-mono">Formats · any of</span>'
                   + "".join(f'<span class="tr-badge">{C.e(f)}</span>' for f in chosen) + "</div>")
        with right:
            st.button("Clear formats", key="sx_fmt_clear", icon=":material/close:", use_container_width=True,
                      on_click=_fmt_set, args=([],))


def _filters(mode: str, shows: list[Q.ExplorerShow], languages: list[str], *, date_code: str = "",
             venue_code: str = "") -> dict[str, list[str]]:
    opts = Q.options(shows, date_code=date_code, venue_code=venue_code)
    with st.container(key="sxfilters"):
        C.html(f'<div class="tr-sx-refine">{C.icon("filter", 13)}<span>Refine</span></div>')
        if mode == "movie":
            cols = st.columns([1.15, 1.15, 1, 1, 1.15], gap="small")
            _multiselect(cols[0], "Area", "sx_area", opts["localities"], "All Hyderabad")
            _multiselect(cols[1], "Operator", "sx_ops", opts["operators"], "All operators")
            with cols[2]:
                _label("cinema", "Theatre type")
                st.selectbox("Theatre type", TYPE_CHOICES, key="sx_type", label_visibility="collapsed",
                             on_change=_ui_only)
            lang_col, fmt_col = cols[3], cols[4]
        else:
            lang_col, fmt_col = st.columns(2, gap="small")
        _multiselect(lang_col, "Language", "sx_lang", languages, "All languages")
        _format_picker(fmt_col, opts["formats"])
    _active_formats(opts["formats"])
    return opts


def _keep(key: str) -> None:
    """A search box's ``on_change``: remember the choice in a key this page owns.
    Streamlit forgets a widget's value on any run that does not draw it, and
    each mode's box is not drawn in the other mode — so without this, going
    to By theatre and back lost the movie (and the other way round)."""
    _ui_only()
    st.session_state[f"{key}_keep"] = st.session_state.get(key)


def _kept_index(key: str, labels: list[str]) -> int | None:
    kept = st.session_state.get(f"{key}_keep")
    if key not in st.session_state and kept in labels:
        return labels.index(kept)
    return None


def _searchbox(mode: str, titles: list[catalog.Title], theatres: list[catalog.Theatre]):
    if mode == "movie":
        _label("movie", "Movie")
        labels = [t.label for t in titles]
        _clean_single("sx_movie", labels)
        choice = st.selectbox("Movie", labels, index=_kept_index("sx_movie", labels), key="sx_movie",
                              label_visibility="collapsed", placeholder="Search movies playing in Hyderabad…",
                              on_change=_keep, args=("sx_movie",))
        return next((t for t in titles if t.label == choice), None)
    _label("cinema", "Theatre")
    labels = [t.label for t in theatres]
    _clean_single("sx_theatre", labels)
    choice = st.selectbox("Theatre", labels, index=_kept_index("sx_theatre", labels), key="sx_theatre",
                          label_visibility="collapsed", placeholder="Search theatres in Hyderabad — name or area…",
                          on_change=_keep, args=("sx_theatre",))
    return next((t for t in theatres if t.label == choice), None)


def _pick_film() -> None:
    """The "Find a movie" box's ``on_change``: remember the film, and open its
    shows grouped by language — the view that answers "when is it playing in
    my language?" at a glance."""
    _keep("sx_film")
    st.session_state["sx_limit"] = PAGE_SIZE
    if st.session_state.get("sx_film"):
        st.session_state["sx_view"] = "group"


def _filmbox(films: list[catalog.FilmAt]) -> catalog.FilmAt | None:
    """By theatre: narrow the theatre to one film. Only films the catalogue
    knows at this theatre are offered; none chosen keeps every film."""
    _label("movie", "Find a movie")
    labels = [f.label for f in films]
    _clean_single("sx_film", labels)
    choice = st.selectbox("Find a movie", labels, index=_kept_index("sx_film", labels), key="sx_film",
                          label_visibility="collapsed", placeholder="All movies at this theatre — or search one…",
                          on_change=_pick_film, disabled=not labels)
    return next((f for f in films if f.label == choice), None)


def _clean_single(key: str, labels: list[str]) -> None:
    if st.session_state.get(key) is not None and st.session_state.get(key) not in labels:
        st.session_state[key] = None


def _load(mode: str, wanted: list[S.Wanted], date_code: str) -> dict:
    """The read for this film/theatre and date: from this session when it is
    young enough, else through ``explorer.source`` — which serves its own
    cache first — or, where BookMyShow may not be read, from the saved
    file. Results that used the saved file are dropped the moment a newer one
    arrives. Filters never come through here."""
    force = bool(st.session_state.pop(FORCE, False))
    live, saved = S.can_read_live(), snap_store.signature()
    key = (mode, tuple(w.movie_id for w in wanted), date_code)
    loaded: dict = st.session_state.setdefault(LOADED, {})
    held = loaded.get(key)
    if held and not force and (now_ist() - held["at"]).total_seconds() < S.CACHE_TTL and (
            held["saved"] == saved or all(d.origin in (S.LIVE, S.CACHED) for d in held["days"])):
        return held
    if not live:
        loaded.pop(key, None)
        loaded[key] = held = {"days": S.read_many(wanted, date_code, live=False), "at": now_ist(),
                              "forced": force, "saved": saved}
        while len(loaded) > 6:
            loaded.pop(next(iter(loaded)))
        return held
    films = len(wanted)
    label = (f"Reading BookMyShow for {films} film{'s' if films != 1 else ''}…" if mode == "theatre"
             else "Reading BookMyShow showtimes…")
    with st.spinner(label):
        days = S.read_many(wanted, date_code, force=force)
    result = {"days": days, "at": now_ist(), "forced": force, "saved": saved}
    if force:
        failed = [d for d in days if d.error]
        st.session_state[REFRESH_NOTE] = (
            ("bad", f"Refresh failed at {fmt_time(now_ist())} — {failed[0].error}") if failed and
            len(failed) == len(days) else
            ("warn", f"Refresh at {fmt_time(now_ist())} could not read {len(failed)} of {len(days)} films.")
            if failed else ("ok", f"Refreshed at {fmt_time(now_ist())}."))
    loaded[key] = result
    while len(loaded) > 6:
        loaded.pop(next(iter(loaded)))
    return result


def saved_only(days: list[S.MovieDay]) -> bool:
    """Is all of this the saved file's, with no live read even tried?"""
    return bool(days) and all(d.origin in (S.SNAPSHOT, S.UNSAVED) and not d.error for d in days)


def _known(days: list[S.MovieDay]) -> bool:
    """Is "no shows" an answer here — every film read, whole, for the date?"""
    return all(d.origin not in (S.FAILED, S.UNSAVED) and not d.missing for d in days)


def _films(n: int) -> str:
    return f"{n} film{'s' if n != 1 else ''}"


def _read_when(moment: datetime | None, at: datetime) -> str:
    if moment is None:
        return ""
    day = "" if moment.date() == at.date() else f"{moment.day} {moment.strftime('%b')}, "
    return f"{day}{fmt_time(moment)} IST"


#: Saved showtimes read longer ago than this are called old. The scheduled
#: sync reads a date it covers more often than that.
STALE_AFTER = timedelta(hours=12)


def _saved_freshness(days: list[S.MovieDay], at: datetime) -> tuple[str, str, str]:
    """The strip where only saved showtimes are shown: when they were read,
    and which part of the selection they do not cover — not read yet, too old
    to show, or read in part — each said as what it is."""
    unread = [d for d in days if d.origin == S.UNSAVED and d.state != snap_store.EXPIRED]
    old = [d for d in days if d.origin == S.UNSAVED and d.state == snap_store.EXPIRED]
    shown = [d for d in days if d.origin == S.SNAPSHOT]
    if not shown:
        if old and not unread:
            newest = max((d.read_at for d in old if d.read_at), default=None)
            return ("warn", "Saved showtimes are out of date",
                    f"Last read {_read_when(newest, at)}. They are too old to show; "
                    + "the scheduled catalogue sync will read them again.")
        return ("wait", "Not read yet", "This date hasn't been read yet; "
                "the scheduled catalogue sync reads every film's first three dates on sale.")
    oldest = min((d.read_at for d in shown if d.read_at), default=None)
    parts = []
    if any(d.missing for d in shown):
        parts.append("Some shows may be missing: not every format of "
                     + ("this film" if len(days) == 1 else "every film") + " has been read for this date.")
    if unread:
        parts.append(f"{_films(len(unread))} not read yet for this date.")
    if old:
        parts.append(f"{_films(len(old))} last read too long ago to show.")
    stale = oldest is not None and at - oldest >= STALE_AFTER
    if stale:
        hours = round((at - oldest).total_seconds() / 3600)
        parts.insert(0, f"Read about {hours} hours ago, so shows may have been added or removed since.")
    detail = " ".join(["Not live. Times can change, so check BookMyShow before you go.", *parts])
    head = "Old saved showtimes" if stale else "Saved showtimes"
    return ("warn" if parts else "snap"), f"{head} · read {_read_when(oldest, at)}", detail


def freshness(days: list[S.MovieDay], at: datetime | None = None) -> tuple[str, str, str]:
    """(kind, headline, detail) for the strip above the results."""
    at = at or now_ist()
    if not days:
        return "wait", "Nothing read yet", ""
    if saved_only(days):
        return _saved_freshness(days, at)
    failed = [d for d in days if d.origin in (S.FAILED, S.UNSAVED)]
    snap = [d for d in days if d.origin == S.SNAPSHOT]
    live = [d for d in days if d.origin in (S.LIVE, S.CACHED)]
    if len(failed) == len(days):
        return "bad", "Couldn't read BookMyShow", failed[0].error or "No answer, and no earlier read to fall back on."
    times = [d.read_at for d in days if d.read_at is not None and d.origin != S.FAILED]
    oldest = min(times) if times else None
    when = f"read {fmt_time(oldest)} IST" if oldest else ""
    if snap and not live:
        reason = next((d.error for d in snap if d.error), "")
        detail = "Not live — the scheduled catalogue sync's read. BookMyShow itself has the latest."
        if reason:
            detail = f"Not live — BookMyShow couldn't be read just now ({reason}). Showing the scheduled sync's read."
        if any(d.missing for d in snap):
            detail += " The catalogue read was incomplete. Some shows may be missing."
        return "snap", f"From the catalogue sync · {when}", detail
    age = (at - oldest).total_seconds() if oldest else 0
    parts = []
    if snap:
        parts.append(f"{len(snap)} film{'s' if len(snap) != 1 else ''} from the catalogue sync (not live)")
    if failed:
        parts.append(f"{len(failed)} film{'s' if len(failed) != 1 else ''} couldn't be read")
    if any(d.missing for d in live):
        parts.append("some premium-format listings couldn't be read, so their shows are missing")
    if any(d.missing for d in snap):
        parts.append("the catalogue read was incomplete, so some shows may be missing")
    detail = "; ".join(parts).capitalize() + "." if parts else ""
    if age < S.FRESH_FOR:
        return ("warn" if parts else "ok"), f"Live from BookMyShow · {when}", detail
    return ("warn" if parts else "cached"), f"Cached · {when} ({flow.ago(oldest)})", detail


def _fresh_strip(days: list[S.MovieDay], date_code: str, window: tuple[int, int]) -> None:
    kind, head, detail = freshness(days)
    name, sub = date_label(date_code)
    lo, hi = window
    span = f"{Q.fmt_clock(dtime(lo // 60, lo % 60))} – {Q.fmt_clock(dtime(hi // 60, hi % 60))}"
    with st.container(key="trpair_sxfresh"):
        left, right = st.columns([5, 1.2], gap="small", vertical_alignment="center")
        with left:
            C.html(
                f'<div class="tr-sx-fresh {C.e(kind)}"><span class="dot"></span>'
                f'<div><div class="h">{C.e(head)}</div>'
                f'<div class="w">{C.e(name)} {C.e(sub)} · {C.e(span)}</div>'
                + (f'<div class="d">{C.e(detail)}</div>' if detail else "") + "</div></div>"
            )
        with right:
            saved = saved_only(days)
            st.button("Reload" if saved else "Refresh", key="sx_refresh", icon=":material/refresh:",
                      use_container_width=True, on_click=_refresh,
                      help="Show the newest saved showtimes" if saved else
                      "Read BookMyShow again for this selection")
    note = st.session_state.pop(REFRESH_NOTE, None)
    if note and note[0] != "ok":
        C.status_line(note[0], note[1])


def _book(url: str, text: str = "Book") -> str:
    if not url:
        return '<span class="tr-sx-book off" title="No verified BookMyShow link for this show">No link</span>'
    return (f'<a class="tr-sx-book" href="{C.e(url)}" target="_blank" rel="noopener noreferrer" '
            f'title="Book on BookMyShow" aria-label="{C.e(text)} on BookMyShow">{C.icon("ticket", 13)}'
            f'<span>{C.e(text)}</span></a>')


def _fmt_badges(show: Q.ExplorerShow, *, language: bool = True) -> str:
    """Dimension first (accent), then the language, then the screen BookMyShow
    named — only what the listing says; nothing is filled in."""
    out = ""
    screens = list(show.formats)
    if show.room is not None and not show.screens:          # the room's own name has its own badge
        out += f'<span class="tr-badge dim" title="How the film is shown">{C.e(show.room.shown)}</span>' if show.room.shown else ""
    elif show.dimension and screens and screens[0] == show.dimension:
        out += f'<span class="tr-badge dim" title="Dimension">{C.e(show.dimension)}</span>'
        screens = screens[1:]
    if language and show.language:
        out += f'<span class="tr-badge muted lang" title="Language">{C.e(show.language)}</span>'
    if show.room is not None:
        out += room_badges(show)
    else:
        out += "".join(f'<span class="tr-badge muted" title="Screen">{C.e(f)}</span>' for f in screens[:1])
    if show.sold_out:
        out += '<span class="tr-badge soon" title="Every seat category BookMyShow returned was sold out">Sold out</span>'
    return out


def room_badges(show: Q.ExplorerShow) -> str:
    """"Screen 6", "PCX", and what is installed there on hover: the room's,
    not a promise of how this film is shown."""
    room = show.room
    if show.screens:
        return f'<span class="tr-badge muted" title="The film is on these screens; which show is on which is not known">{C.e(" or ".join(s.title() for s in show.screens[:4]))}</span>'
    gear = f' title="Auditorium equipment: {C.e(" · ".join(room.gear))}"' if room.gear else ""
    out = f'<span class="tr-badge muted"{gear}>{C.e(room.label)}</span>' if room.label else ""
    if room.name and room.name.casefold() not in room.label.casefold():
        out += f'<span class="tr-badge room"{gear}>{C.e(room.name)}{" · large format" if room.large else ""}</span>'
    elif room.listed:
        out += f'<span class="tr-badge muted" title="As BookMyShow lists it">{C.e(room.listed)}</span>'
    return out


def price_markup(show: Q.ExplorerShow, saved: bool = False) -> str:
    """The show's listed price, beside its Book button: "₹150 – ₹450",
    "₹295", "₹150 onwards" or "Price unavailable" — each seat category in
    BookMyShow's own words on hover (``explorer.prices``)."""
    rng = show.price
    if saved and not rng.known:
        return '<div class="p none"></div>'      # said once, in the notes, not on every row
    if not rng.known:
        why = ("BookMyShow listed no price for this show in this read" if show.seats else
               "No price in this read — prices come only from a live BookMyShow read")
        return (f'<div class="p none" title="{C.e(why)}"><span class="na">{C.e(P.UNAVAILABLE)}</span></div>')
    tip = f"{P.detail(show.seats)}. Listed price per ticket; the final amount is shown at seat selection."
    if rng.kind == "from":
        main = f'<span class="a"><b>{C.e(P.rupees(rng.low))}</b> <span class="on">onwards</span></span>'
        sub = f"{rng.priced} of {rng.categories} seat types priced"
    else:
        main = f"<b>{C.e(rng.label)}</b>"
        sub = f"{rng.categories} seat type{'s' if rng.categories != 1 else ''}"
    return (f'<div class="p {rng.kind}" title="{C.e(tip)}">{main}'
            f'<span class="c">{C.e(sub)}</span></div>')


def price_summary_markup(shows: list[Q.ExplorerShow], days: list[S.MovieDay]) -> str:
    """The price line above the results: the range across every show listed,
    and how much of it is known — never more than the read says."""
    rng, priced, total = Q.price_summary(shows)
    live = any(d.origin in (S.LIVE, S.CACHED) for d in days)
    if not rng.known:
        note = ("Prices appear only with a live BookMyShow read." if not live else
                "BookMyShow listed no ticket prices for these shows.")
        return (f'<div class="tr-sx-pricesum none"><span class="k tr-mono">Tickets</span>'
                f'<b>{C.e(P.UNAVAILABLE)}</b><span class="d">{C.e(note)}</span></div>')
    coverage = (f"Listed for {priced} of {total} shows." if priced < total else "")
    note = " ".join(x for x in (coverage, "Listed price per ticket; final amount at seat selection.") if x)
    return (f'<div class="tr-sx-pricesum {rng.kind}"><span class="k tr-mono">Tickets</span>'
            f'<b>{C.e(rng.label)}</b><span class="d">{C.e(note)}</span></div>')


def _where(show: Q.ExplorerShow) -> str:
    """The theatre's second line: its locality only ("Gachibowli"). The
    first line carries the full official name ("PVR: Atrium") — see
    ``explorer.classify.venue_display``, which says where each comes from."""
    return show.theatre_where


def time_rows_markup(shows: list[Q.ExplorerShow], mode: str, saved: bool = False) -> str:
    parts = ['<div class="tr-sx-list">']
    for hour, items in Q.by_hour(shows):
        parts.append(f'<div class="tr-sx-hour"><span class="tr-eyebrow">{C.e(hour)}</span><span class="line"></span></div>')
        for s in items:
            clock, half = s.display_time
            if mode == "movie":
                primary, secondary = s.theatre_title, _where(s)
            else:
                primary, secondary = s.movie_title, ""
            # Name, then locality, then the show's facts on their own line;
            # the price and the Book button keep their own columns, so a long
            # name or many badges wrap without ever reaching them.
            parts.append(
                f'<div class="tr-sx-row"><div class="t"><b>{C.e(clock)}</b><span>{C.e(half)}</span></div>'
                f'<div class="m"><div class="n">{C.e(primary)}</div>'
                + (f'<div class="s">{C.e(secondary)}</div>' if secondary else "")
                + f'<div class="f">{_fmt_badges(s)}</div></div>'
                f'{price_markup(s, saved)}{_book(s.booking_url)}</div>'
            )
    parts.append("</div>")
    return "".join(parts)


def _way(s: Q.ExplorerShow) -> str:
    """Under a time: how it is shown, and where that is known, the room."""
    if s.room is not None and not s.screens:
        return s.room.line
    return s.dimension or (s.formats[0] if s.formats else "")


def group_markup(groups: list[Q.Group], mode: str) -> str:
    parts = ['<div class="tr-sx-groups">']
    for g in groups:
        n = len(g.shows)
        if mode == "movie":
            first = g.shows[0]
            meta = " · ".join(x for x in (_where(first), first.operator if not first.operator.startswith("Independent") else "") if x)
        else:
            meta = g.subtitle
        thumb = C.thumb(g.poster_url, small=True) if mode == "theatre" else ""
        rng, _priced, _total = Q.price_summary(g.shows)
        price = (f'<span class="pr">{C.e(rng.label)}</span>' if rng.known else "")
        times = "".join(
            (f'<a class="tr-sx-time{" sold" if s.sold_out else ""}" href="{C.e(s.booking_url)}" target="_blank" '
             f'rel="noopener noreferrer" title="{C.e(s.price.label)}">' if s.booking_url else
             f'<span class="tr-sx-time{" sold" if s.sold_out else ""}" title="{C.e(s.price.label)}">')
            + f'<b>{C.e(" ".join(s.display_time).strip())}</b>'
            + (f'<span>{C.e(_way(s))}</span>' if _way(s) else "")
            + ("</a>" if s.booking_url else "</span>")
            for s in g.shows
        )
        parts.append(
            f'<div class="tr-sx-group"><div class="h">{thumb}<div class="b"><div class="n">{C.e(g.title)}</div>'
            f'<div class="s">{C.e(meta)}{" · " if meta else ""}{n} show{"s" if n != 1 else ""}</div></div>'
            f'{price}</div>'
            f'<div class="times">{times}</div></div>'
        )
    parts.append("</div>")
    return "".join(parts)


def _empty(title: str, text: str, kind: str = "") -> None:
    """The page's empty states. ``kind`` "warn" (incomplete) or "bad" (couldn't
    read) changes the glyph and its colour, never only the colour."""
    glyph = {"warn": "warning", "bad": "error"}.get(kind, "clock")
    C.html(f'<div class="tr-state empty tr-sx-empty {C.e(kind)}"><div class="ring">{C.icon(glyph, 18)}</div>'
           f'<div class="h">{C.e(title)}</div><div class="p">{C.e(text)}</div></div>')


def shows_title(result: dict) -> str:
    return result.get("venue_name") or "This theatre"


def _chosen(mode: str, window: tuple[int, int], date_code: str, fmt_available: list[str] | None, venue: str,
            film: catalog.FilmAt | None) -> Q.Filters:
    """What the page's controls ask for. The supported cinemas and the older
    city list are both filtered by exactly this."""
    lo, hi = window
    city = mode == "movie"
    return Q.Filters(
        date_code=date_code, start=dtime(lo // 60, lo % 60), end=dtime(hi // 60, hi % 60),
        localities=tuple(st.session_state.get("sx_area") or ()) if city else (),
        operators=tuple(st.session_state.get("sx_ops") or ()) if city else (),
        theatre_type=(st.session_state.get("sx_type") if city and st.session_state.get("sx_type") in (MULTIPLEX, SINGLE_SCREEN) else ""),
        languages=tuple(st.session_state.get("sx_lang") or ()),
        # every offered format chosen is the same as none (Select all == All formats)
        formats=F.effective(st.session_state.get("sx_fmt") or (), fmt_available or ()),
        venue_code=venue, title_key=film.key if film is not None else "",
        hide_started_before=now_ist() if date_code == now_ist().strftime("%Y%m%d") else None,
    )


def _film_tile(film: catalog.Title | None, film_at: catalog.FilmAt | None, where: str) -> None:
    found = film_at or film
    if found is None:
        return
    poster = next((w.poster for w in found.rows if w.poster), "")
    over = f"At {where}" if film_at is not None else "Now showing" if getattr(film, "current", None) in (None, True) else "Not listed now"
    C.html(f'<div class="tr-sx-film">{C.thumb(poster)}<div class="b"><span class="tr-eyebrow">{C.e(over)}</span>'
           f'<div class="n">{C.e(found.title)}</div>'
           f'<div class="s">{C.e(" · ".join(found.languages) or Q.NO_LANGUAGE)}</div></div></div>')


def _view_toggle(mode: str, film_at: catalog.FilmAt | None) -> None:
    view = st.session_state.get("sx_view", "time")
    group_name = "By theatre" if mode == "movie" else "By language" if film_at is not None else "By movie"
    with st.container(key="trpair_sxview"):
        a, b = st.columns(2, gap="small")
        for col, key, label in ((a, "time", "By time"), (b, "group", group_name)):
            with col:
                flow.pick(f"sxview_{key}", "Selected" if view == key else f"Show {label.lower()}",
                          lambda lb=label, x=view == key: C.html(
                              f'<div class="tr-sx-seg{" selected" if x else ""}">{C.e(lb)}</div>'),
                          on_click=_set_view, args=(key,))


def _results(mode: str, result: dict, window: tuple[int, int], date_code: str,
             fmt_available: list[str] | None = None, *, older: bool = False) -> None:
    """``older``: the city-wide list while the engine reads some cinemas
    itself. It is history then, under the current results, with no film tile
    and no second set of view buttons.""" 
    days: list[S.MovieDay] = result["days"]
    shows = [s for d in days for s in d.shows]
    out = Q.apply(shows, _chosen(mode, window, date_code, fmt_available, result.get("venue", ""), result.get("film_at")))
    venues = {s.venue_code for s in out.shows}

    film = result.get("film")
    film_at: catalog.FilmAt | None = result.get("film_at")
    if not older:
        _film_tile(film, film_at, shows_title(result))
    with st.container(key="trpair_sxhead"):
        head, toggle = st.columns([3, 2], gap="small", vertical_alignment="center")
        with head:
            count = len(out.shows)
            langs = {s.language or Q.NO_LANGUAGE for s in out.shows}
            extra = (f" · {len(venues)} theatre{'s' if len(venues) != 1 else ''}" if mode == "movie" else
                     f" · {len(langs)} language{'s' if len(langs) != 1 else ''}" if film_at is not None else "")
            if count or _known(days):
                counted = f'<b>{count}</b> showtime{"s" if count != 1 else ""}{C.e(extra)}'
            else:                       # nothing found, but not everything was read: never "0"
                counted = "Showtimes not known"
            C.html(f'<div class="tr-sx-count">{counted}</div>'
                   + (price_summary_markup(out.shows, days) if out.shows and not saved_only(days) else ""))
        with toggle:
            if not older:
                _view_toggle(mode, film_at)
    _fresh_strip(days, date_code, window)

    failed = [d for d in days if d.origin == S.FAILED]
    saved = saved_only(days)
    if saved and all(d.origin == S.UNSAVED for d in days):
        _kind, head, detail = freshness(days)
        _empty(head, detail, kind="warn")
        return
    if days and len(failed) == len(days):
        _empty("BookMyShow couldn't be read", f"{failed[0].error or 'No answer'}, and there is no earlier read "
               "for this selection. Nothing is shown rather than a guess — try Refresh in a minute.", kind="bad")
        return
    if not out.shows:
        name, sub = date_label(date_code)
        # What this selection actually has, before the time window and filters:
        # for one theatre, only that theatre's shows (a theatre read is city-wide).
        venue = result.get("venue", "")
        on_date = [s for s in shows if s.date_code == date_code and (not venue or s.venue_code == venue)]
        lists = "The saved showtimes list" if saved else "BookMyShow lists"
        if failed:
            _empty("Results may be incomplete",
                   f"BookMyShow couldn't be read for {len(failed)} of {len(days)} film"
                   f"{'s' if len(days) != 1 else ''} ({failed[0].error}). None of the ones it did read has a "
                   "show matching this selection — try Refresh before relying on that.", kind="warn")
        elif saved and not _known(days):
            _empty("No matching show in what has been read", "Part of this selection hasn't been read yet, so "
                   "there may be shows that aren't listed here. BookMyShow has the full list.", kind="warn")
        elif any(d.missing for d in days):
            _empty("Results may be incomplete",
                   "Some listings could not be read. Try Refresh before relying on these results.", kind="warn")
        elif not on_date and any(d.origin == S.SNAPSHOT and d.state not in (
                snap_store.COMPLETE, snap_store.NOT_ON_SALE) for d in days):
            _empty("No showtimes in the saved results",
                   "The saved results may cover fewer dates than BookMyShow, which has the full list.",
                   kind="warn")
        elif not on_date and film_at is not None:
            _empty(f"{film_at.title} isn't playing here on this date",
                   f"{lists} no {film_at.title} shows at {shows_title(result)} on {name} {sub} — "
                   "bookings may not have opened yet, or try another date.")
        elif not on_date:
            where = f"{shows_title(result)} lists" if venue and not saved else lists
            _empty("Nothing listed for this date", f"{where} no shows for this selection on {name} {sub}"
                   " — bookings may not have opened yet.")
        elif out.already_started and not (out.outside_window or out.filtered_out):
            _empty("Today's shows have started", "Every show listed for today in this selection has already "
                   "begun. Pick tomorrow or a later date to see what's next.")
        else:
            _empty("No shows match", f"{len(on_date)} show{'s' if len(on_date) != 1 else ''} listed for {name} "
                   f"{sub}, none in this time window with these filters. Widen the window or clear a filter.")
        _notes(out, days)
        return

    limit = st.session_state.get("sx_limit", PAGE_SIZE)
    if st.session_state.get("sx_view") == "group":
        groups = (Q.group_by_theatre(out.shows) if mode == "movie" else
                  Q.group_by_language(out.shows) if film_at is not None else Q.group_by_movie(out.shows))
        C.html(group_markup(groups, mode))
    else:
        C.html(time_rows_markup(out.shows[:limit], mode, saved))
        if len(out.shows) > limit:
            st.button(f"Show {min(PAGE_SIZE, len(out.shows) - limit)} more", key="sx_more",
                      on_click=_more, icon=":material/expand_more:")
    _notes(out, days)


def _notes(out: Q.FilterResult, days: list[S.MovieDay]) -> None:
    notes = []
    saved = saved_only(days)
    if out.already_started:
        notes.append(f"{out.already_started} earlier show{'s' if out.already_started != 1 else ''} today "
                     "already started and aren't shown.")
    if out.unreadable_time:
        notes.append(f"{out.unreadable_time} show{'s' if out.unreadable_time != 1 else ''} had no readable "
                     "time and aren't placed in the window.")
    failed = [d for d in days if d.origin == S.FAILED]
    if failed and len(failed) < len(days):
        notes.append(f"BookMyShow couldn't be read for {len(failed)} film{'s' if len(failed) != 1 else ''} "
                     f"({failed[0].error}), so shows may be missing — try Refresh.")
    if any(d.missing for d in days if d.origin != S.SNAPSHOT):
        notes.append("Some premium-format listings could not be read, so their shows may be missing.")
    if not saved and any(d.missing for d in days if d.origin == S.SNAPSHOT):
        notes.append("The catalogue read was incomplete. Some shows may be missing.")
    skipped = [d for d in days if d.skipped]
    if skipped:
        notes.append(f"{len(skipped)} more film{'s' if len(skipped) != 1 else ''} weren't read live, to keep "
                     "requests to BookMyShow bounded — pick a language to narrow the list.")
    notes.append("A listed show isn't a promise of seats — BookMyShow confirms availability when you book.")
    notes.append("Saved showtimes carry no prices or seat availability; BookMyShow shows both." if saved else
                 P.NOTE + " A show from the catalogue sync, or one BookMyShow listed without prices, says "
                 "\"Price unavailable\".")
    C.html('<div class="tr-sx-notes">' + "".join(f"<div>{C.e(n)}</div>" for n in notes) + "</div>")


#: The tribute line under the hero's copy: recent Indian cinema, one line at
#: a time — the original words in Roman letters, then film, year, speaker
#: and language. No translations. The collection lives in
#: ``content.explorer_dialogues``, apart from Home's.
LINES = explorer_dialogues.DIALOGUES
#: How long each line holds the slot, in seconds.
LINE_SECONDS = 6


def _line_keyframes() -> str:
    """Each line holds the slot for its slice of the loop; opacity and a 3px
    rise only, never layout."""
    shown = 100 / len(LINES)
    fade = 1.2 / (len(LINES) * LINE_SECONDS) * 100
    return (f"@keyframes tr-sx-line {{ 0% {{ opacity:0; transform:translateY(3px); }} "
            f"{fade:.2f}% {{ opacity:1; transform:none; }} {shown - fade:.2f}% {{ opacity:1; transform:none; }} "
            f"{shown:.2f}%, 100% {{ opacity:0; transform:translateY(-3px); }} }}")

#: The Explorer's atmosphere: Home's own radar (``ui.radar``) — the same mark,
#: rings, sweep and glow, nothing drawn anew — once at hero size in the hero's
#: top-right, as Home has it, and once large and faint behind the page so the
#: rings carry on behind the results; plus Home's room light. No reel, no film
#: strip. Transform and opacity only (``radar.CSS``'s own keyframes); nothing
#: blurred; pointer-transparent; ``prefers-reduced-motion`` stills it all.
AMBIENCE_CSS = "<style>" + radar.CSS + crafts.CSS + """
@keyframes tr-sx-breathe { 0%,100% { opacity:.65; transform:scale(1); } 50% { opacity:1; transform:scale(1.05); } }
[class*="st-key-trsx_root"] { position:relative; isolation:isolate; }
/* No scroll anchoring on this page. A filter tap reruns the page and the
   results below it shrink or grow; Chrome then "kept" a row in view by
   scrolling the page ~800px on a phone, carrying the open format picker off
   screen mid-choice (measured in Chromium, iPhone 13 viewport). The page's
   own scroll position is what a person expects to keep. */
[data-testid="stMain"]:has(.tr-sx-ambience) { overflow-anchor:none; }
[class*="st-key-trsx_root"] > [data-testid="stElementContainer"],
[class*="st-key-trsx_root"] > [data-testid="stLayoutWrapper"] { position:relative; z-index:1; }
[class*="st-key-trsx_root"] > [data-testid="stElementContainer"]:has(> .stMarkdown .tr-sx-ambience) {
  position:absolute; inset:0; width:100%; height:100%; margin:0; z-index:0; pointer-events:none; }
.tr-sx-ambience { position:absolute; left:-60px; right:-60px; top:-140px; bottom:-120px; pointer-events:none; overflow:hidden; }
.tr-sx-ambience::before { content:""; position:absolute; right:-12%; top:-6%; width:80%; height:62%; opacity:.85;
  background: conic-gradient(from 200deg at 92% 4%, transparent 0deg, rgba(255,107,133,.10) 14deg, rgba(255,51,85,.04) 30deg,
  rgba(255,51,85,.01) 44deg, transparent 56deg);
  /* Home softens this layer's box edges with a blur; a mask does it without one */
  -webkit-mask-image: radial-gradient(ellipse 70% 80% at 92% 4%, #000 40%, transparent 100%);
  mask-image: radial-gradient(ellipse 70% 80% at 92% 4%, #000 40%, transparent 100%); }
.tr-sx-ambience::after { content:""; position:absolute; left:-8%; top:46%; width:52%; height:40%;
  background: radial-gradient(closest-side, rgba(255,51,85,.11), rgba(255,51,85,.03) 55%, transparent 75%);
  animation: tr-sx-breathe 9s ease-in-out infinite; }
.tr-sx-ambience .tr-radar.sxbg { position:absolute; right:-18%; top:640px; opacity:.2; }
.tr-sx-ambience .tr-radar.sxbg .r1, .tr-sx-ambience .tr-radar.sxbg .core { opacity:.5; }
[class*="st-key-trsx_hero"] { position:relative; }
[class*="st-key-trsx_hero"] > [data-testid="stElementContainer"]:has(> .stMarkdown .tr-sx-hero-radar) {
  position:absolute; inset:0 auto auto 0; width:100%; height:0; margin:0; z-index:2; }
.tr-sx-hero-radar { position:absolute; left:0; right:0; top:0; height:200px; border-radius:22px; overflow:hidden; pointer-events:none; }
.tr-sx-hero-radar .scan { position:absolute; right:-520px; top:-540px; width:1200px; height:1200px; border-radius:50%; opacity:.6;
  background: conic-gradient(from 0deg, transparent 0deg 292deg, rgba(255,51,85,.022) 334deg, rgba(255,51,85,.06) 359deg, transparent 360deg);
  animation: tr-radar-sweep 11s linear infinite; }
.tr-sx-hero-radar .tr-radar.sxhero { position:absolute; right:46px; top:22px; filter: drop-shadow(0 0 14px rgba(255,51,85,.32)); }
.tr-radar.sxhero .ring { stroke-width:1.6; } .tr-radar.sxhero .r4 { opacity:.34; } .tr-radar.sxhero .r3 { opacity:.42; }
[class*="st-key-trsx_hero"] .tr-hero-inner { min-height:150px; }
[class*="st-key-trsx_hero"] .tr-hero-inner > div:first-child { align-self:flex-start; }
.tr-sx-empty.warn { border-color:rgba(232,178,92,.34); }
.tr-sx-empty.warn .ring { color:var(--tr-warning); border-color:rgba(232,178,92,.4); }
.tr-sx-empty.bad { border-color:rgba(255,92,92,.34); }
.tr-sx-empty.bad .ring { color:var(--tr-danger); border-color:rgba(255,92,92,.4); }
/* Home's craft marks, at Home's positions: the band above the hero, a ledge
   below the results. Each explains one cinema format (``content.format_directory``)
   in Home's own card, on hover, keyboard focus or a tap. */
.tr-sx-crafts { position:relative; pointer-events:none; }
.tr-sx-crafts .tr-craft { opacity:.42; pointer-events:auto; cursor:default; outline:none;
  transition: opacity .18s var(--tr-ease), color .18s var(--tr-ease), transform .18s var(--tr-ease); }
.tr-sx-crafts .tr-craft::before, .tr-sx-crafts .tr-craft::after { display:none; }
.tr-sx-crafts .tr-craft .tr-ic, .tr-sx-fxstrip .tr-craft .tr-ic { width:17px; height:17px; fill:none; stroke:currentColor; stroke-width:1.7; stroke-linecap:round; stroke-linejoin:round; }
.tr-sx-crafts.band { position:absolute; left:0; right:250px; top:-108px; height:96px; }
.tr-sx-crafts.foot { height:150px; margin-top:18px; }
.tr-sx-crafts .tr-craft:hover, .tr-sx-crafts .tr-craft:focus, .tr-sx-crafts .tr-craft:focus-visible,
.tr-sx-fxstrip .tr-craft:hover, .tr-sx-fxstrip .tr-craft:focus, .tr-sx-fxstrip .tr-craft:focus-visible { opacity:1; color:#FF8CA0; z-index:6; }
.tr-sx-crafts .tr-craft:focus-visible, .tr-sx-fxstrip .tr-craft:focus-visible { box-shadow:0 0 0 2px rgba(255,51,85,.6); }
.tr-sx-crafts .tr-sub, .tr-sx-fxstrip .tr-sub { position:absolute; bottom:calc(100% + 12px); left:50%; transform:translate(-50%, 4px); z-index:6;
  display:flex; flex-direction:column; gap:4px; padding:10px 14px 9px; border-radius:11px; white-space:normal; width:max-content;
  max-width:min(320px, calc(100vw - 32px)); text-align:left; pointer-events:none; opacity:0; visibility:hidden;
  background: linear-gradient(168deg, #17131A, #0F0D12); border:1px solid rgba(255,255,255,.12);
  box-shadow: 0 18px 40px -16px rgba(0,0,0,1), 0 0 0 1px rgba(255,51,85,.10);
  transition: opacity .18s var(--tr-ease), transform .18s var(--tr-ease), visibility .18s; }
.tr-sx-crafts .tr-craft:hover .tr-sub, .tr-sx-crafts .tr-craft:focus .tr-sub, .tr-sx-crafts .tr-craft:focus-visible .tr-sub {
  opacity:1; visibility:visible; transform:translate(-50%, 0); }
.tr-sx-crafts .tr-craft.tip-r .tr-sub { left:-4px; transform:translate(0, 4px); }
.tr-sx-crafts .tr-craft.tip-l .tr-sub { left:auto; right:-4px; transform:translate(0, 4px); }
.tr-sx-crafts .tr-craft.tip-r:hover .tr-sub, .tr-sx-crafts .tr-craft.tip-r:focus .tr-sub,
.tr-sx-crafts .tr-craft.tip-l:hover .tr-sub, .tr-sx-crafts .tr-craft.tip-l:focus .tr-sub { transform:translate(0, 0); }
.tr-sx-crafts .tr-craft.tip-b .tr-sub { bottom:auto; top:calc(100% + 12px); }
.tr-sx-crafts .tr-sub .t, .tr-sx-fxstrip .tr-sub .t { font-size:13.5px; font-weight:700; line-height:1.3; color:#F2F2F4; }
.tr-sx-crafts .tr-sub .g, .tr-sx-fxstrip .tr-sub .g { font-family:var(--tr-mono); font-size:9.5px; letter-spacing:.18em; text-transform:uppercase; color:#FF8CA0; }
.tr-sx-crafts .tr-sub .d, .tr-sx-fxstrip .tr-sub .d { font-size:12.5px; line-height:1.45; color:#C8C8D0; }
.tr-sx-crafts .tr-sub .h, .tr-sx-fxstrip .tr-sub .h { font-size:11px; line-height:1.4; color:var(--tr-text-3); border-top:1px solid rgba(255,255,255,.08); padding-top:5px; }
@keyframes tr-sx-nod { 0% { transform:scale(1); } 45% { transform:scale(1.16) rotate(-6deg); } 100% { transform:scale(1); } }
.tr-sx-crafts .tr-craft:hover .tr-ic, .tr-sx-crafts .tr-craft:focus .tr-ic,
.tr-sx-fxstrip .tr-craft:hover .tr-ic, .tr-sx-fxstrip .tr-craft:focus .tr-ic { animation: tr-sx-nod .5s var(--tr-ease) 1; }
/* the phone's strip of the same 24 marks: the strip scrolls, so each card is
   anchored to the box around it, full width under the strip, never clipped */
.tr-sx-fxstrip { display:none; }
/* the tribute line: one fixed slot under the hero's copy, one line at a time */
.tr-sx-lines { position:relative; height:50px; margin-top:12px; overflow:hidden; pointer-events:none; }
.tr-sx-lines .ln { position:absolute; left:0; right:0; top:0; display:flex; flex-direction:column; gap:3px; opacity:0;
  animation: tr-sx-line """ + str(len(LINES) * LINE_SECONDS) + """s linear infinite; }
.tr-sx-lines .q { font-size:12.5px; line-height:17px; font-style:italic; font-weight:500; color:var(--tr-text-3); }
.tr-sx-lines .by { font-size:9.5px; line-height:13px; letter-spacing:.18em; text-transform:uppercase; color:var(--tr-accent-soft); opacity:.8; }
""" + _line_keyframes() + """
@media (max-width: 1200px) { .tr-sx-hero-radar .tr-radar.sxhero { width:88px !important; right:34px; } }
@media (max-width: 768px) {
  .tr-sx-hero-radar, .tr-sx-crafts { display:none; }
  .tr-sx-lines { height:90px; margin-top:12px; }
  .tr-sx-fxstrip { display:block; position:relative; margin-top:18px; }
  /* the strip's block sits above the results' blocks, so an open card is never under them */
  [class*="st-key-trsx_root"] > [data-testid="stElementContainer"]:has(.tr-sx-fxstrip) { z-index:3; }
  .tr-sx-fxstrip .row { display:flex; gap:8px; padding:6px 4px 10px; overflow-x:auto; scrollbar-width:none;
    border-bottom:1px solid rgba(255,255,255,.06); }
  .tr-sx-fxstrip .row::-webkit-scrollbar { display:none; }
  .tr-sx-fxstrip .tr-craft { position:static; flex-shrink:0; margin:0; width:34px; height:34px; opacity:.55; outline:none; }
  .tr-sx-fxstrip .tr-craft::before, .tr-sx-fxstrip .tr-craft::after { display:none; }
  /* upward: the version line that follows the page would paint over a card opening below */
  .tr-sx-fxstrip .tr-craft .tr-sub { left:0; right:0; top:auto; bottom:calc(100% + 6px); width:auto; max-width:none; transform:none !important; z-index:10; }
  .tr-sx-fxstrip .tr-craft:hover .tr-sub, .tr-sx-fxstrip .tr-craft:focus .tr-sub, .tr-sx-fxstrip .tr-craft:focus-visible .tr-sub { opacity:1; visibility:visible; }
  [class*="st-key-trsx_hero"] .tr-hero-inner { min-height:0; }
  .tr-sx-ambience .tr-radar.sxbg { right:-60%; top:1100px; opacity:.14; }
}
@media (prefers-reduced-motion: reduce) {
  .tr-sx-ambience::after, .tr-sx-hero-radar .scan, .tr-sx-lines .ln { animation:none !important; }
  .tr-sx-lines .ln:first-child { opacity:1; }
  .tr-sx-crafts .tr-craft .tr-ic, .tr-sx-fxstrip .tr-craft .tr-ic { animation:none !important; }
  .tr-sx-crafts .tr-craft, .tr-sx-crafts .tr-sub, .tr-sx-fxstrip .tr-sub { transition:none; }
}
</style>"""


#: Home's twenty-four crafts, as Home places them: eight in the band above the
#: hero (Home's ``band`` coordinates), sixteen in a two-row ledge under the
#: results (Home's ``rail`` and ``foot`` coordinates, one row each).
CRAFT_ROWS = {
    "band": [(k, x, y) for k, (z, x, y) in home_ui.HOME_LAYOUT.items() if z == "band"],
    "foot": ([(k, x, y * 0.5) for k, (z, x, y) in home_ui.HOME_LAYOUT.items() if z == "rail"]
             + [(k, x, 50 + y * 0.5) for k, (z, x, y) in home_ui.HOME_LAYOUT.items() if z == "foot"]),
}


def _side(x: float, zone: str) -> str:
    """Which way a card opens so it stays inside the window: a mark in the
    outer third anchors its card to its own edge (a format card is wider
    than Home's dialogue card), and the band, above the hero at the very top
    of the page, always opens downward."""
    side = "tip-l" if x > 66 else "tip-r" if x < 34 else ""
    return f"{side} tip-b".strip() if zone == "band" else side


def _format_mark(key: str, x: float | None = None, y: float | None = None, zone: str = "") -> str:
    """One craft mark carrying its format's card: name, category and group,
    what it is, and whether TicketRadar's Hyderabad data names it. The card
    is a real child element (hover, focus and a tap reveal it, in CSS); its
    text is spoken once, through the mark's ``aria-label``."""
    f = fmtdir.BY_CRAFT[key]
    where = fmtdir.availability(f)
    label = f"{f.name} — {f.category}, {f.group}. {f.description} {where}."
    positioned = x is not None
    side = _side(x, zone) if positioned else ""
    cls = f"tr-craft {side}".strip()
    style = f' style="left:{x}%;top:{y:.0f}%"' if positioned else ""
    return (f'<span class="{cls}"{style} tabindex="0" role="img" aria-label="{C.e(label)}">'
            f'{home_ui._icon(crafts.BY_KEY[key])}'
            f'<span class="tr-sub" aria-hidden="true"><span class="t">{C.e(f.name)}</span>'
            f'<span class="g">{C.e(f.category)} · {C.e(f.group)}</span>'
            f'<span class="d">{C.e(f.description)}</span><span class="h">{C.e(where)}</span></span></span>')


def craft_zone(zone: str) -> str:
    """Home's craft marks at their places (``ui.crafts`` paths, ``ui.home``'s
    markup for the icon), each explaining one cinema format."""
    marks = "".join(_format_mark(k, x, y, zone) for k, x, y in CRAFT_ROWS[zone])
    return (f'<div class="tr-sx-crafts {zone}" role="group" aria-label="Cinema formats, explained">'
            f'{marks}</div>')


def format_strip() -> str:
    """The phone's strip of the same 24 marks, in the same order."""
    keys = [k for zone in ("band", "foot") for k, _x, _y in CRAFT_ROWS[zone]]
    return ('<div class="tr-sx-fxstrip" role="group" aria-label="Cinema formats, explained"><div class="row">'
            + "".join(_format_mark(k) for k in keys) + '</div></div>')


def lines_markup() -> str:
    """The rotating tribute: every line in one fixed slot, each shown in turn by
    its own CSS delay — no script, no rerun, no layout shift."""
    spans = "".join(
        f'<span class="ln" style="animation-delay:{i * LINE_SECONDS}s"><span class="q">“{C.e(d.line)}”</span>'
        f'<span class="by tr-mono">{C.e(d.credit)}</span></span>'
        for i, d in enumerate(LINES))
    return f'<div class="tr-sx-lines" aria-hidden="true">{spans}</div>'


def ambience() -> None:
    """The room behind the page, drawn first so everything sits on top of it."""
    C.html(sheet(AMBIENCE_CSS) + '<div class="tr-sx-ambience" aria-hidden="true">'
           + radar.svg(size="min(78vw, 980px)", state="idle", cls="sxbg", label="") + "</div>")


def hero() -> None:
    with st.container(key="trsx_hero"):
        C.html('<div class="tr-sx-hero-radar" aria-hidden="true"><div class="scan"></div>'
               + radar.svg(size=104, state="idle", cls="sxhero", label="") + "</div>" + craft_zone("band"))
        # ``C.hero``'s own markup, with the tribute line in the copy's empty space
        C.html('<div class="tr-hero"><div class="tr-hero-inner"><div>'
               '<h1>Showtime Explorer</h1>'
               '<div class="tr-hero-lede">Find your movie. Find your theatre. Find your time.</div>'
               '<div class="tr-hero-sub">Showtimes across Hyderabad, read from BookMyShow.</div>'
               + lines_markup() + '</div>'
               '<div class="tr-hero-mark"><span>Some stories</span><span>are worth</span><b>the wait</b></div>'
               '</div></div>')


def page() -> None:
    _boot()
    with st.container(key="trsx_root"):
        ambience()
        hero()
        _page_body()
        C.html(craft_zone("foot") + format_strip())


@st.cache_resource(show_spinner=False, max_entries=4)
def _lookups(signature: tuple[str, str], slug: str) -> tuple[list, list]:
    """The movie and theatre pickers' contents, built once per catalogue file
    (``signature`` is its content digest) instead of on every rerun. Public
    catalogue data only — nothing about whoever is looking."""
    entries = cv.view(slug, "bookmyshow").entries
    on = engine.enabled()
    return catalog.titles(entries, engine_on=on), catalog.theatres(entries, frozenset(v.code for v in cv.engine_venues(slug)) if on else frozenset())


def _count(n: int, one: str) -> str:
    return f"{n} {one}{'s' if n != 1 else ''}"


def _current(mode: str, target, wanted: list, film: catalog.FilmAt | None, shows: list[Q.ExplorerShow], window: tuple[int, int],
             date_code: str, fmt_available: list[str]) -> None:
    """While the engine is on: what its cinemas list on the date, through the
    page's own filters. The first thing under the search, and the only one that
    is current."""
    name, sub = date_label(date_code)
    day, supported = f"{name} {sub}", {v.code: v.name for v in cv.engine_venues("hyderabad")}
    at_one = mode == "theatre"
    _film_tile(None if at_one else target, film, target.title if at_one else "")
    if at_one and target.code not in supported:
        _empty(f"{target.title} isn't read now", "Current showtimes come from " + ", ".join(supported.values()) + ". For this theatre there is only "
               "the older list below. An administrator can add a theatre in Settings.", kind="warn")
        return
    codes = [target.code] if at_one else list(supported)
    out = Q.apply(shows, _chosen(mode, window, date_code, fmt_available, target.code if at_one else "", film))
    found = {s.venue_code for s in out.shows}
    read, unread = cv.engine_read_at(date_code, codes), [supported[c] for c in codes if cv.engine_unread([c], [date_code])]
    with st.container(key="trpair_sxnow"):
        head, toggle = st.columns([3, 2], gap="small", vertical_alignment="center")
        with head:
            extra = "" if at_one else f" · {_count(len(found), 'supported cinema')}"
            counted = f"<b>{len(out.shows)}</b> showtime{'s' if len(out.shows) != 1 else ''}{C.e(extra)}" if out.shows or not unread else "Not read yet"
            C.html(f'<div class="tr-sx-count">{counted}</div>')
        with toggle:
            _view_toggle(mode, film)
    lo, hi = window
    span = f"{Q.fmt_clock(dtime(lo // 60, lo % 60))} – {Q.fmt_clock(dtime(hi // 60, hi % 60))}"
    what = f"Supported cinemas, read {_read_when(read[0], now_ist())}" if read else "Supported cinemas"
    C.html(f'<div class="tr-sx-fresh {"ok" if read and not unread else "warn"}"><span class="dot"></span><div><div class="h">{C.e(what)}</div>'
           f'<div class="w">{C.e(day)} · {C.e(span)}</div>'
           + (f'<div class="d">{C.e("Not read for this day yet: " + ", ".join(unread) + ". The engine reads today and the four days after it.")}</div>' if unread else "")
           + "</div></div>")
    if not out.shows:
        on_date = [s for s in shows if film is None or " ".join(s.movie_title.casefold().split()) == film.key]
        if on_date and out.already_started and not (out.outside_window or out.filtered_out):
            _empty("Today's shows have started", "Every show listed for today in this selection has already begun. Pick tomorrow or a later date.")
        elif on_date:
            why = [x for x in (f"{_count(out.outside_window, 'show')} outside {span}" if out.outside_window else "",
                               f"{_count(out.filtered_out, 'show')} of another language, format or place" if out.filtered_out else "",
                               f"{_count(out.already_started, 'show')} already begun" if out.already_started else "") if x]
            _empty("No shows match", f"The supported cinemas list {_count(len(on_date), 'show')} for {day}: {', '.join(why)}. Widen the window or clear a filter.")
        elif len(unread) == len(codes):
            _empty(f"Not read for {day} yet", "That is not the same as no shows. The engine reads today and the four days after it, four times a day.", kind="warn")
        else:
            _empty("Nothing listed for this date", f"The supported cinemas listed no show of this selection for {day} when they were last read. "
                   "Bookings may not have opened yet.")
        return
    limit = st.session_state.get("sx_limit", PAGE_SIZE)
    if st.session_state.get("sx_view") == "group":
        C.html(group_markup(Q.group_by_theatre(out.shows) if not at_one else Q.group_by_language(out.shows) if film is not None else Q.group_by_movie(out.shows), mode))
    else:
        C.html(time_rows_markup(out.shows[:limit], mode))
        if len(out.shows) > limit:
            st.button(f"Show {min(PAGE_SIZE, len(out.shows) - limit)} more", key="sx_now_more", on_click=_more, icon=":material/expand_more:")
    notes = ["Listed when the cinema was last read. Whether seats are left isn't kept here: a monitor or BookMyShow says that."]
    if any(s.screens for s in out.shows):
        notes.append("Where several screens are named, which show is on which isn't known yet.")
    if out.already_started:
        notes.append(f"{_count(out.already_started, 'earlier show')} today already started and {'are' if out.already_started != 1 else 'is'}n't shown.")
    C.html('<div class="tr-sx-notes">' + "".join(f"<div>{C.e(n)}</div>" for n in notes) + "</div>")
    _offer_monitor(out.shows, date_code)


def _offer_monitor(shows: list[Q.ExplorerShow], date_code: str) -> None:
    """From what is listed to a monitor for it: film, cinemas and day chosen."""
    films = {s.movie_id: s for s in shows}
    if len(films) > 4:
        st.caption("Find one movie above to set up a monitor for it from here.")
        return
    with st.container(key="sxwatch"):
        for movie_id, show in films.items():
            codes = list(dict.fromkeys(s.venue_code for s in shows if s.movie_id == movie_id))
            label = f"Monitor {show.movie_title}" + (f" ({show.language})" if show.language else "")
            st.button(label, key=f"sxwatch_{movie_id}", icon=":material/notifications_active:", on_click=flow.watch_listed, args=(movie_id, codes, date_code),
                      help=f"Opens the steps of a new monitor with this film, {_count(len(codes), 'cinema')} and the day chosen. Nothing starts yet.")


def _older(mode: str, result: dict | None, window: tuple[int, int], date_code: str, fmt_available: list[str]) -> None:
    """The city-wide list nobody updates any more: kept, folded, and dated."""
    found = cv.view("hyderabad", "bookmyshow")
    said = catalogue_health.older_catalogue(found, catalogue_health.health(found))
    C.rule("Other Hyderabad theatres")
    days = (result or {}).get("days", [])
    shows = Q.apply([s for d in days for s in d.shows], _chosen(mode, window, date_code, fmt_available, (result or {}).get("venue", ""), (result or {}).get("film_at"))).shows
    if not shows:
        st.caption(f"No showtimes are known there for this selection. {said}")
        return
    st.caption(said)
    with st.expander(f"{_count(len(shows), 'older showtime')}, not current", icon=":material/history:"):
        _results(mode, result, window, date_code, fmt_available=fmt_available, older=True)


def _page_body() -> None:
    slug = "hyderabad"
    view = cv.view(slug, "bookmyshow")
    titles, theatres = _lookups(cv.signature("bookmyshow"), slug)
    mode = st.session_state.get("sx_mode", "movie")

    _modes(mode)
    film: catalog.FilmAt | None = None
    with st.container(border=True, key="trcard_sx_query"):
        target = _searchbox(mode, titles, theatres)
        if mode == "theatre" and target is not None:
            here = catalog.films_at(view.entries, target.code, st.session_state["sx_date"])
            film = _filmbox(catalog.films_by_title(here))
        _dates(st.session_state["sx_date"])
        window = _window()
        date_code = st.session_state["sx_date"]

        if target is None:
            languages = sorted({w.movie.language for t in titles for w in t.rows if w.movie.language})
            opts = _filters(mode, [], languages)
            wanted, result = [], None
        else:
            if mode == "movie":
                languages = list(target.languages)
                chosen = set(st.session_state.get("sx_lang") or ()) & set(languages)
                wanted = [w for w in target.rows if not chosen or w.movie.language in chosen]
            else:
                films = list(film.rows) if film is not None else catalog.films_at(view.entries, target.code, date_code)
                languages = sorted({w.movie.language for w in films if w.movie.language}, key=str.casefold)
                chosen = set(st.session_state.get("sx_lang") or ()) & set(languages)
                wanted = [w for w in films if not chosen or w.movie.language in chosen]
            result = _load(mode, wanted, date_code) if wanted else None
            if result is not None and mode == "theatre":
                result = {**result, "venue": target.code, "venue_name": target.title, "film_at": film}
            elif result is not None:
                result = {**result, "film": target}
            shows = [s for d in (result or {}).get("days", []) for s in d.shows]
            if engine.enabled():
                now_shows = (cv.engine_shows(date_code, venue=target.code) if mode == "theatre" else
                             cv.engine_shows(date_code, codes={c for w in wanted for c in (w.movie.event_code, *w.movie.variant_codes)}))
                # What can be filtered is what is current; only without any, what once was.
                shows = now_shows or shows
            opts = _filters(mode, shows, languages, date_code=date_code,
                            venue_code=target.code if mode == "theatre" else "")

    if target is None:
        if not view.movies:
            _empty("The catalogue isn't ready", "The movie list for Hyderabad hasn't synced yet, so there is "
                   "nothing to search. It refreshes on its own several times a day.")
            return
        what = "a movie" if mode == "movie" else "a theatre"
        _empty(f"Choose {what} to begin", "Pick a date and a time window, and every matching show across "
               "Hyderabad appears here — in time order, or grouped." if mode == "movie" else
               "Pick a date and a time window to see every film and showtime it lists.")
        return
    if window is None:
        return
    if engine.enabled():
        _current(mode, target, wanted, film, now_shows, window, date_code, opts["formats"])
        _older(mode, result if wanted else None, window, date_code, opts["formats"])
        return
    # Films whose theatres are not (all) known yet: one of them may play here.
    unknown = sum(bool(row.get("detail_incomplete") or not row.get("resolved_at")) for row in view.entries)
    incomplete_catalogue = mode == "theatre" and unknown > 0
    if incomplete_catalogue:
        st.warning(f"The theatres of {_films(unknown)} aren't fully read yet, so a film playing here could be "
                   "missing.")
    if not wanted:
        if incomplete_catalogue:
            return
        name, sub = date_label(date_code)
        what = film.title if film is not None else "film"
        _empty("Nothing listed here", f"The catalogue has no {what} listed at {target.title} for {name} {sub}"
               + (" in the chosen languages." if st.session_state.get("sx_lang") else "."))
        return
    _results(mode, result, window, date_code, fmt_available=opts["formats"])


__all__ = ["DEFAULTS", "MODES", "date_codes", "date_label", "freshness", "group_markup", "page",
           "time_rows_markup"]
