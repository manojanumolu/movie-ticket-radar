"""The five-step setup flow.

    1 Location → 2 Movie → 3 Theatres → 4 Formats → 5 Monitoring

Each step is a function that renders itself and reports whether it is
satisfied. ``app.py`` owns the page; this module owns the wizard, so the two
can change independently.

Two rules run through all of it:

* **No URL, ever.** The user picks a city and then a movie from the catalogue
  the backend synced. Nothing in this flow asks anyone for a BookMyShow link,
  an event code, or any other internal identifier.
* **Nothing is invented.** Movies, theatres and formats are only ever rendered
  from what a provider returned. When the catalogue could not be built, the
  UI says so — it never falls back to an empty grid that reads as "nothing's
  on". The featured-theatre shelf is a shortcut into that same list: a
  featured theatre that isn't screening the chosen film says so and cannot
  be picked.

Selectable tiles use the *pick* pattern from ``ui/theme.py``: the design's
exact HTML inside ``st.container(key="pick_…")`` plus one ``st.button`` that
the CSS stretches over the tile, so the whole tile is the hit target. The
numbered step rail uses the same pattern, which is what makes it a working
breadcrumb and not just a progress indicator.

Catalogue reads go through ``ui.catalogue_view`` — parsed once per file, so
every rerun (each click is one) costs a dictionary lookup, not a JSON parse.
"""

from __future__ import annotations

from datetime import datetime, time as dtime, timedelta

import streamlit as st

from config import screens as auditoriums, seat_sections
from config.locations import LOCATIONS, enabled_locations, get_location
from config.theatre_capabilities import format_aliases, premium_formats
from platforms import DEFAULT_PLATFORM, enabled_platforms, platform_name
from config.timezone import IST, now_ist, parse_iso
from explorer.snapshot import MAX_AGE
from monitor import engine, policy
from monitor.models import (ANY_FORMAT, Venue, date_codes_between, dedupe, describe_date_codes, is_infinity_vision,
                            is_marvel_title, normalise_format, short_date)
from ui import catalogue_health
from ui import catalogue_view as cv
from ui import components as C

STEPS = ["Location", "Movie", "Theatres", "Formats", "Monitoring"]
INTERVALS = [10, 15, 30]
ADMIN_INTERVALS = [2, 5, 10, 15, 30]

#: How many posters the "Now showing" shelf holds.
POPULAR_LIMIT = 6
#: Posters per row in the movie grids.
GRID_COLUMNS = 6
#: A movie's full theatre list stays behind "View all" once it is longer than
#: this — the six featured tiles are the first screen.
VIEW_ALL_THRESHOLD = 6
#: The city's full poster grid stays behind "Browse all" once it is longer
#: than this (two rows). Every tile is a container, an HTML block, a button
#: and a column — a 52-film city is ~220 deltas and most of the movie step's
#: render time in the browser, for posters nobody has asked to see yet. The
#: shelf and the search box are the first screen; the grid is drawn when
#: opened, exactly as the theatre step's "View all" is.
BROWSE_ALL_THRESHOLD = 12

#: Session keys the wizard owns, and what they reset to.
DEFAULTS = {
    "step": 1,
    "furthest": 1,
    "location": "",
    "movie_id": "",
    "theatres": [],
    "formats": {},
    "interval": 10,
    "engine_interval": policy.ENGINE_DEFAULT_INTERVAL,   # the same choice while the engine checks (monitor.engine)
    "movie_query": None,    # the search box: a catalogue label, free text, or nothing
    "theatre_nonce": 0,     # bumps to clear the theatre search box after a pick
    "show_all_theatres": False,   # the full movie-specific list, behind "View all"
    "show_all_movies": False,     # the city's full poster grid, behind "Browse all"
    "start_now": True,
    "date_mode": "any",     # any · single · range — which show dates count
    "show_dates": [],       # YYYYMMDD codes; [] = every date BookMyShow offers
}


#: Widget-backed keys the monitoring step owns. They are not in DEFAULTS
#: because Streamlit initialises them from the widget's ``value`` argument
#: when the widget is drawn — but they persist in the session exactly like
#: the keys above, so a reset has to drop them too.
WIDGET_KEYS = ("notify_email", "notify_email_draft", "until_date", "until_time",
               "start_now_toggle", "show_date_single", "show_date_range",
               "catwatch_categories", "catwatch_show_time",
               "eng_times_mode", "eng_from", "eng_to", "eng_high", "eng_high_hours", "eng_repeat")
#: Prefixes of the per-venue / per-nonce widget keys (format checkboxes,
#: theatre search boxes) — the exact keys depend on what was picked.
WIDGET_PREFIXES = ("fmt_", "theatre_query_", "catwatch_dim_", "eng_screen_")
RESET_FLAG = "wizard_reset_pending"
#: Set by a wizard callback whose entire effect is a change to *this
#: session's own* picks — the city, the film, a theatre, a format, an
#: interval, the step. Nothing stored moved, so the run that follows needs
#: no fresh read of the account's monitors, state, history or settings: the
#: page reuses the snapshot it drew a moment ago (``app.load_view``). On
#: Firestore that read is a network round trip, and the read cache lapses
#: after five seconds — long enough that anybody deliberating over a poster
#: paid for four of them on every click. Consumed once, by the run it was
#: set for; anything that writes (starting, stopping, extending or deleting
#: a monitor, saving settings or an avatar) never sets it and is read fresh
#: exactly as before.
UI_ONLY_KEY = "wizard_ui_only_run"


def boot() -> None:
    """Prepare the wizard's session keys for this run.

    Runs before any widget is drawn, so this is also where a reset asked for
    on the previous run (``request_reset``) is carried out: widget-backed keys
    cannot be touched while their widget is on screen.
    """
    if st.session_state.pop(RESET_FLAG, False):
        reset_wizard()
    for key, value in DEFAULTS.items():
        st.session_state.setdefault(key, value.copy() if isinstance(value, (list, dict)) else value)


def wizard_keys() -> list[str]:
    """Every session key that describes the monitor being set up."""
    dynamic = [k for k in st.session_state.keys()
               if isinstance(k, str) and k.startswith(WIDGET_PREFIXES)]
    return [k for k in DEFAULTS if k != "location"] + list(WIDGET_KEYS) + dynamic


def reset_wizard() -> None:
    """Forget the monitor that was being set up — every pick, every widget.

    Called once a monitor has been saved (and by anything else that wants a
    clean wizard). Only the city survives: it is where the person is, not
    something about the monitor they just made. Everything else — movie,
    theatres, formats, dates, interval, end time, email, step — goes, so the
    next monitor starts from nothing rather than inheriting the last one's
    details behind a step-1 screen.
    """
    for key in wizard_keys():
        st.session_state.pop(key, None)
    for key, value in DEFAULTS.items():
        if key != "location":
            st.session_state[key] = value.copy() if isinstance(value, (list, dict)) else value


def request_reset() -> None:
    """Ask for :func:`reset_wizard` at the start of the next run."""
    st.session_state[RESET_FLAG] = True


def mark_ui_only() -> None:
    """"The next run changes nothing stored." Set by the wizard's own
    callbacks; see :data:`UI_ONLY_KEY`."""
    st.session_state[UI_ONLY_KEY] = True


def take_ui_only() -> bool:
    """Whether this run is one of those, consuming the mark."""
    return bool(st.session_state.pop(UI_ONLY_KEY, False))


def goto(step: int, *, rerun: bool = True) -> None:
    """Move the wizard to ``step``.

    From an ``on_click`` callback pass ``rerun=False``: a callback runs
    *before* the script, so the run that follows already draws the new
    step — asking for another would be a second full run for nothing.
    """
    st.session_state["step"] = step
    st.session_state["furthest"] = max(st.session_state.get("furthest", 1), step)
    mark_ui_only()
    if rerun:
        st.rerun()


def watch_listed(movie_id: str, theatres: list[str], date_code: str) -> None:
    """Begin a monitor from a show that was found in the Explorer: the film,
    its cinemas and the day are chosen, and the formats are next. Nothing is
    saved. A button's callback, so the page can still be changed."""
    reset_wizard()
    st.session_state.update(location="hyderabad", movie_id=movie_id, theatres=list(theatres), date_mode="single",
                            show_date_single=datetime.strptime(date_code, "%Y%m%d").date(), page="Home")
    goto(4, rerun=False)


def _go(step: int) -> None:
    """``goto`` as a button callback."""
    goto(step, rerun=False)


def reset_from(step: int) -> None:
    """Clear everything downstream of a step the user just changed.

    Changing the city has to drop the movie, and changing the movie has to
    drop theatres and formats — carrying them forward would silently attach a
    monitor to theatres that do not screen the newly chosen film. Merely
    *revisiting* a step (the Back button, the step rail) resets nothing.
    """
    if step <= 1:
        st.session_state["movie_id"] = ""
        st.session_state["show_all_movies"] = False
    if step <= 2:
        st.session_state["theatres"] = []
        st.session_state["formats"] = {}
        st.session_state["show_all_theatres"] = False
    if step <= 3:
        st.session_state["formats"] = {
            k: v for k, v in st.session_state.get("formats", {}).items()
            if k in st.session_state.get("theatres", [])
        }


def grid(items, per_row: int, key: str, *, gap: str = "small"):
    """Yield ``(column, item)`` row by row: one ``st.columns`` per row of
    ``per_row``, each row inside ``st.container(key=f"trgrid_{key}_{row}")``.

    Row-major on purpose. One tall ``st.columns`` with items dealt into it
    by ``index % n`` reads the same on a desktop — but a phone folds every
    column set to two per row, and then column-major order puts item 6 next
    to item 0. Separate rows fold in reading order, and the ``trgrid_`` key
    is what the theme's mobile rules size (``--tr-cols``).
    """
    items = list(items)
    for row in range(0, len(items), per_row):
        with st.container(key=f"trgrid_{key}_{row // per_row}"):
            columns = st.columns(per_row, gap=gap)
            for column, item in zip(columns, items[row:row + per_row]):
                yield column, item


def pick(key: str, label: str, render, *, disabled: bool = False,
         on_click=None, args: tuple = ()) -> bool:
    """Render a tile and return True when it was clicked.

    ``render`` draws the design HTML; the button underneath is what Streamlit
    sees. ``key`` is the button's key (what tests click); the container gets
    ``pick_<key>`` so the theme can find the pair.

    ``on_click`` is where a tile's effect belongs. A callback runs before
    the script, so the one run that follows the click already draws the
    result. The old shape — ``if pick(...): change state; st.rerun()`` —
    drew the page with the stale selection first and then ran it all again
    (two full runs, twice the page's CSS over the wire) for every click.
    """
    with st.container(key=f"pick_{key}"):
        render()
        if disabled:
            return False
        return st.button(label, key=key, use_container_width=True, on_click=on_click, args=args)


# ──────────────────────────────────────────────────────────────────────────
# Navigation: the step rail and the Back button
# ──────────────────────────────────────────────────────────────────────────
def step_rail(step: int, furthest: int) -> None:
    """The 1–5 rail, and a second way back.

    Every step already reached is a button: clicking *2 Movie* from *3
    Theatres* returns to the movie step with the movie, theatres and formats
    still selected. Steps not yet reached are inert — there is nothing there
    to go to.
    """
    with st.container(key="trsteps"):
        columns = st.columns(len(STEPS), gap="small")
        for index, (column, label) in enumerate(zip(columns, STEPS), start=1):
            state = "now" if index == step else ("done" if index <= furthest else "todo")
            with column:
                reachable = state == "done"
                pick(f"step_{index}", f"Go to step {index}: {label}",
                     lambda i=index, lb=label, s=state: C.step_pip(i, lb, s),
                     disabled=not reachable, on_click=_go, args=(index,))
        C.html(f'<div class="tr-step-mobile">Step {step} of {len(STEPS)} · {C.e(STEPS[step - 1])}</div>')


def back_button(step: int) -> None:
    """The explicit way back, at the top of every step after the first."""
    if step <= 1:
        return
    with st.container(key="trback"):
        st.button(f"Back to {STEPS[step - 2]}", key="back", icon=":material/arrow_back:",
                  on_click=_go, args=(step - 1,))


# ──────────────────────────────────────────────────────────────────────────
# 1 · Location
# ──────────────────────────────────────────────────────────────────────────
def _choose_location(slug: str) -> None:
    mark_ui_only()
    if slug != st.session_state.get("location", ""):
        st.session_state["location"] = slug
        reset_from(1)
    goto(2, rerun=False)


def _platform_label() -> str:
    """The name of the platform being set up — 'BookMyShow' unless another
    enabled platform was chosen."""
    return platform_name(cv.current_platform())


def _choose_platform(slug: str) -> None:
    """Pick the ticketing platform. A different platform is a different
    catalogue: the movie, theatres and formats picked so far go."""
    mark_ui_only()
    if slug != st.session_state.get("platform", DEFAULT_PLATFORM):
        st.session_state["platform"] = slug
        reset_from(1)


def platform_choice() -> None:
    """The platform tiles — drawn only when more than one platform is
    enabled. With BookMyShow alone (PVR INOX disabled) nothing is drawn and
    the step is exactly what it always was."""
    platforms = enabled_platforms()
    if len(platforms) < 2:
        return
    current = cv.current_platform()
    for column, p in grid(platforms, len(platforms), "platform"):
        with column:
            selected = p.slug == current
            pick(f"platform_{p.slug}", "Selected" if selected else f"Choose {p.name}",
                 lambda p=p, selected=selected: C.choice_tile(p.name, p.city or "", selected),
                 on_click=_choose_platform, args=(p.slug,))


def step_location() -> None:
    C.step_header(1, "Where are you watching?", "Pick your city and we'll load what's on.")
    platform_choice()

    locations = enabled_locations()
    coming = [loc for loc in LOCATIONS if not loc.enabled][:2]
    current = st.session_state.get("location", "")

    tiles = [(loc, True) for loc in locations] + [(loc, False) for loc in coming]
    for column, (loc, enabled) in grid(tiles, max(3, len(tiles)), "loc"):
        with column:
            if not enabled:
                C.location_tile(loc.name, loc.state, selected=False, enabled=False)
                continue
            selected = loc.slug == current
            pick(f"loc_{loc.slug}", "Selected" if selected else f"Choose {loc.name}",
                 lambda loc=loc, selected=selected: C.location_tile(loc.name, loc.state, selected),
                 on_click=_choose_location, args=(loc.slug,))

    if current:
        st.button("Continue to movies", type="primary", use_container_width=True,
                  key="loc_continue", icon=":material/arrow_forward:", on_click=_go, args=(2,))


# ──────────────────────────────────────────────────────────────────────────
# 2 · Movie
# ──────────────────────────────────────────────────────────────────────────
def _select_movie(movie_id: str) -> None:
    """A tile's ``on_click`` / the search box's ``on_change``: pick the movie
    and move on. Callback-only — ``goto(..., rerun=False)`` relies on the
    run that follows the callback drawing the theatre step; called from the
    script body it would set ``step`` after the page had already chosen
    which step to draw, and the click would look like it did nothing."""
    mark_ui_only()
    if movie_id != st.session_state.get("movie_id", ""):
        st.session_state["movie_id"] = movie_id
        reset_from(2)
    goto(3, rerun=False)


def _pick_from_movie_search() -> None:
    """The search box's ``on_change``.

    A catalogue label selects that movie; free text (``accept_new_options``)
    or a cleared box changes nothing — the grid below filters on it. This
    has to be a callback, not a check in the script: the choice lands before
    the page reads ``step``, so the same run draws the theatre step.
    """
    choice = st.session_state.get("movie_query") or ""
    chosen_id = cv.movie_for_label(choice, st.session_state.get("location", ""))
    if chosen_id:
        _select_movie(chosen_id)


def _set_show_all_movies(value: bool) -> None:
    mark_ui_only()
    st.session_state["show_all_movies"] = value


def _poster_grid(cards: list[cv.MovieCard], selected: str, *, compact: bool = False,
                 prefix: str = "movie_") -> None:
    """``prefix`` keeps the shelf's buttons distinct from the full grid's —
    the same movie can legitimately appear in both."""
    for column, card in grid(cards, GRID_COLUMNS, prefix.rstrip("_")):
        with column:
            is_sel = card.id == selected
            pick(f"{prefix}{card.id}", "Selected" if is_sel else f"Select {card.title}",
                 lambda c=card, is_sel=is_sel: C.poster_tile(
                     c.title, c.meta, is_sel, c.poster_url, compact=compact, new=c.new, language=c.language, upcoming=c.shelf == "upcoming"),
                 on_click=_select_movie, args=(card.id,))


#: Tiles of one section before "Show all".
SHELF_TILES = GRID_COLUMNS * 3


def _set_shelf(value: str) -> None:
    mark_ui_only()
    st.session_state["movie_shelf"] = value
    st.session_state["show_all_movies"] = False


def engine_health():
    return catalogue_health.engine_catalogue(st.session_state.get(cv.STATUS_KEY), len(cv.engine_readings().venues))


def step_engine_movie(location) -> bool:
    """The movie step while the engine is on: what its theatres list comes
    first, and a film known only from before is never called current."""
    C.step_header(2, "Select movie", "What's on at the cinemas TicketRadar checks, and every film it knows from before.")
    found = cv.view(location.slug)
    health = engine_health()
    C.notice(health.tone, health.title, " · ".join(health.lines))
    if not found.movies:
        st.caption("No film is known yet. They appear here by themselves after the next round.")
        return False

    selected = st.session_state.get("movie_id", "")
    C.html('<div class="tr-field-label">Search movies</div>')
    choice = st.selectbox(
        "Search movies", [m.label for m in found.movies], index=None, key="movie_query",
        placeholder="Search every film, new ones included…", label_visibility="collapsed",
        accept_new_options=True, filter_mode="contains", on_change=_pick_from_movie_search,
    )
    query = "" if cv.movie_for_label(choice or "", location.slug) else (choice or "")
    if selected and (current := cv.card(selected, location.slug)) is not None:
        C.selected_movie_card(current.title, current.meta, current.poster_url)
        st.button("Continue to theatres", type="primary", use_container_width=True,
                  key="movie_continue", icon=":material/arrow_forward:", on_click=_go, args=(3,))
    if query:
        matches = cv.search_movies(query, location.slug)
        if not matches:
            st.caption(f"No film matches “{query}”. An admin can add one by its link in Settings.")
            return bool(selected)
        st.caption(f"{len(matches)} film(s) matching “{query}” · tap a poster to select it")
        _poster_grid(matches[:GRID_COLUMNS * 4], selected)
        return bool(selected)

    shelves = {name: cv.on_shelf(location.slug, name) for name in cv.SHELF_NAMES}
    open_ = st.session_state.get("movie_shelf")
    if open_ not in shelves or not shelves[open_]:
        open_ = next((name for name, cards in shelves.items() if cards), "saved")
    with st.container(key="trshelves"):
        for column, name in zip(st.columns(len(shelves), gap="small"), shelves):
            column.button(f"{cv.SHELF_NAMES[name]} · {len(shelves[name])}", key=f"shelf_{name}", use_container_width=True,
                          type="primary" if name == open_ else "secondary", disabled=not shelves[name],
                          on_click=_set_shelf, args=(name,))
    st.caption({
        "now": "Listed today at a supported cinema, as it was last read.",
        "new": "Seen at a supported cinema for the first time lately.",
        "soon": "Listed for a later date, at a supported cinema or in the older catalogue.",
        "saved": "Known from before. Nothing says that they are showing now; one can still be watched for.",
    }[open_])
    cards = shelves[open_]
    all_ = st.session_state.get("show_all_movies", False) or len(cards) <= SHELF_TILES
    _poster_grid(cards if all_ else cards[:SHELF_TILES], selected, compact=open_ == "saved", prefix=f"{open_}_")
    if not all_:
        with st.container(key="trbrowseall"):
            st.button(f"Show all {len(cards)}", key="browse_all_movies", use_container_width=True, icon=":material/expand_more:",
                      on_click=_set_show_all_movies, args=(True,))
    return bool(selected)


def step_movie() -> bool:
    location = get_location(st.session_state["location"])
    if engine.enabled() and cv.current_platform() == "bookmyshow":
        return step_engine_movie(location)
    C.step_header(2, "Select movie", f"What's on in {location.name} right now.")

    catalogue = cv.view(location.slug)
    state = catalogue.sync
    C.catalogue_banner(*catalogue_health.banner(state, catalogue_health.health(catalogue)), ago(state["at"]),
                       len(catalogue.movies))

    if not catalogue.movies:
        # Never let an unreadable catalogue masquerade as "no movies".
        if state["status"].is_failure or catalogue_health.held(state):
            st.caption(
                "The background sync tries again once BookMyShow may be asked. An admin can also start it "
                "from **Settings → Refresh catalogue**."
            )
        else:
            st.caption("Nothing cached for this city yet — run a sync from **Settings**.")
        return False

    selected = st.session_state.get("movie_id", "")

    # ── search: the whole catalogue, filtered in the browser as you type ──
    # A selectbox filters its options client-side on every keystroke, so
    # "av" shows "Avengers Endgame: Encore" immediately with no round trip.
    # Choosing a suggestion selects the movie (``on_change``, so the run
    # that follows already shows the theatre step); pressing Enter on free
    # text (accept_new_options) filters the grid below instead.
    C.html('<div class="tr-field-label">Search movies</div>')
    choice = st.selectbox(
        "Search movies", [m.label for m in catalogue.movies], index=None, key="movie_query",
        placeholder=f"Search movies playing in {location.name}…", label_visibility="collapsed",
        accept_new_options=True, filter_mode="contains", on_change=_pick_from_movie_search,
    )
    query = "" if cv.movie_for_label(choice or "", location.slug) else (choice or "")

    if selected:
        current = cv.card(selected, location.slug)
        if current is not None:
            C.selected_movie_card(current.title, current.meta, current.poster_url)
            st.button("Continue to theatres", type="primary", use_container_width=True,
                      key="movie_continue", icon=":material/arrow_forward:", on_click=_go, args=(3,))

    if query:
        matches = cv.search_movies(query, location.slug)
        if not matches:
            st.caption(f"No movie in the {location.name} listing matches “{query}”.")
            return bool(selected)
        st.caption(f"{len(matches)} movie(s) matching “{query}” · tap a poster to select it")
        _poster_grid(matches[:GRID_COLUMNS * 4], selected)
    else:
        shelf = cv.popular(location.slug, POPULAR_LIMIT)
        if shelf:
            C.rule("Or change selection" if selected else "Now showing")
            _poster_grid(shelf, selected, prefix="pop_")
        rest = catalogue.movies
        st.caption(f"{len(rest)} movie(s) · tap a poster to select it")
        # The full grid is drawn only once asked for. A collapsed expander
        # still renders every tile underneath — for a 52-film city that was
        # three quarters of the step's elements, hidden.
        show_all = (st.session_state.get("show_all_movies", False)
                    or not shelf or len(rest) <= BROWSE_ALL_THRESHOLD)
        if not show_all:
            with st.container(key="trbrowseall"):
                st.button(f"Browse all {len(rest)} movies in {location.name}", key="browse_all_movies",
                          use_container_width=True, icon=":material/expand_more:",
                          on_click=_set_show_all_movies, args=(True,))
        else:
            if shelf and len(rest) > BROWSE_ALL_THRESHOLD:
                with st.container(key="trbrowseall"):
                    st.button(f"All {len(rest)} movies in {location.name}", key="hide_all_movies",
                              use_container_width=True, icon=":material/expand_less:",
                              on_click=_set_show_all_movies, args=(False,))
            _poster_grid(rest, selected, compact=True)

    return bool(selected)


# ──────────────────────────────────────────────────────────────────────────
# 3 · Theatres
# ──────────────────────────────────────────────────────────────────────────
def _toggle_theatre(code: str, listed: list[Venue]) -> None:
    """Select or deselect one theatre.

    The chosen list keeps the movie's listed theatres first, in listing
    order, then any theatre being watched for release (one the catalogue
    knows from other films but that hasn't listed this movie yet), in the
    order they were picked.
    """
    mark_ui_only()
    chosen = list(st.session_state.get("theatres", []))
    if code in chosen:
        chosen.remove(code)
        st.session_state["formats"].pop(code, None)
    else:
        chosen.append(code)
    listed_codes = [v.code for v in listed]
    st.session_state["theatres"] = (
        [c for c in listed_codes if c in chosen] + [c for c in chosen if c not in listed_codes]
    )


def _select_all(venues: list[Venue]) -> None:
    """Every theatre listed for the film — or none, when they all already
    are; release-watch picks stay as they are."""
    mark_ui_only()
    chosen = list(st.session_state.get("theatres", []))
    every = [v.code for v in venues]
    extra = [c for c in chosen if c not in every]
    listed_now = [] if set(every) <= set(chosen) and every else every
    st.session_state["theatres"] = listed_now + extra


def _pick_from_search(nonce: int, venues: list[Venue]) -> None:
    """The search box's ``on_change``: toggle the picked theatre and bump
    the box's key so the run that follows draws it empty again."""
    code = st.session_state.get(f"theatre_query_{nonce}")
    if code:
        st.session_state["theatre_nonce"] = nonce + 1
        _toggle_theatre(code, venues)


def _set_show_all(value: bool) -> None:
    mark_ui_only()
    st.session_state["show_all_theatres"] = value


def _theatre_label(venue: Venue, city: str, listed: bool, unsure: bool = False) -> str:
    """What the theatre search shows: name · area · status or premium format."""
    parts = [venue.name, venue.area or city]
    if not listed:
        parts.append(C.UNCONFIRMED if unsure else "Coming soon")
    shown = venue.formats if listed else premium_formats(venue.code)
    if shown:
        parts.append(shown[0])
    return " · ".join(parts)


def part_unread(entry: dict | None, dates: list[str]) -> bool:
    """Is part of this film's listing unread, or read too long ago to go by —
    anywhere the catalogue covers, or on the chosen dates? Then a theatre
    not seen for it may be selling it all the same, and the pages must not
    say otherwise."""
    entry = entry or {}
    pending = set(entry.get("pending_dates") or ())
    read_at = parse_iso(entry.get("resolved_at"))
    return bool(entry.get("detail_incomplete") or read_at is None or now_ist() - read_at > MAX_AGE
                or (pending & set(dates) if dates else pending))


def unsure(movie_id: str, slug: str, codes: list[str], dates: list[str]) -> bool:
    """May one of these theatres be selling the film without our knowing? By
    the engine's own readings while it is on, by the city catalogue's age
    otherwise (:func:`part_unread`)."""
    if engine.enabled() and cv.current_platform() == "bookmyshow":
        return cv.engine_unread(codes, dates)
    return part_unread(cv.entry(movie_id, slug), dates)


def step_engine_theatres(movie, slug: str) -> list[Venue]:
    """The theatre step while the engine is on: the theatres it can check.
    The city's others are named for what they are, and cannot be picked into
    a monitor nobody could run."""
    dates = list(st.session_state.get("show_dates", []))
    every = cv.engine_venues(slug)
    codes = [v.code for v in every]
    missing = cv.coming_soon_codes(movie.id, slug, codes, dates)
    own = {v.code: v for v in cv.selected_venues(movie.id, slug, codes, dates)}
    shown = sorted((own.get(v.code, v) for v in every), key=lambda v: (v.code in missing, v.name.lower()))
    listed = [v for v in shown if v.code not in missing]
    head, action = st.columns([3.2, 1], vertical_alignment="center")
    with head:
        C.step_header(3, "Where do you want to watch?",
                      f"The cinemas TicketRadar can check. One that doesn't list {movie.title} yet is watched until it does.")
    with action:
        st.button("Select all", key="select_all", use_container_width=True, icon=":material/done_all:",
                  on_click=_select_all, args=(shown,), help="Select every cinema here (again to clear)")
    chosen = list(st.session_state.get("theatres", []))
    C.rule(f"Supported cinemas · {len(shown)}")
    for column, venue in grid(shown, 3, "feat"):
        with column:
            is_sel, here = venue.code in chosen, venue.code not in missing
            pick(f"feat_{venue.code}", "Selected ✓" if is_sel else f"Select {venue.name}" if here else f"Watch {venue.name} for release",
                 lambda v=venue, is_sel=is_sel, here=here: C.featured_tile(
                     v.name, v.area, v, is_sel, released=here, unsure=cv.engine_unread([v.code], dates)),
                 on_click=_toggle_theatre, args=(venue.code, listed))
    others = len(set(cv.view(slug).directory) - set(codes))
    if others:
        st.caption(f"{others} other Hyderabad theatres are known from the historical catalogue only. They cannot be checked yet: "
                   "see Settings, Theatres.")
    picked = cv.selected_venues(movie.id, slug, chosen)
    if picked:
        st.caption(f"{len(picked)} theatre(s) selected: " + ", ".join(v.name for v in picked))
        engine_support_note(picked)
        st.button("Continue to formats", type="primary", use_container_width=True,
                  key="th_continue", icon=":material/arrow_forward:", on_click=_go, args=(4,))
    else:
        st.caption("Select at least one theatre to continue.")
    return picked


def step_theatres() -> list[Venue]:
    slug = st.session_state.get("location", "")
    movie = cv.movie(st.session_state.get("movie_id", ""), slug)
    if movie is None:
        st.caption("Pick a movie first.")
        return []
    if engine.enabled() and movie.platform == "bookmyshow":
        return step_engine_theatres(movie, slug)

    catalogue_view = cv.view(slug)
    entry = catalogue_view.by_id.get(movie.id, {})

    # Every theatre the catalogue holds for *this* movie — the whole film,
    # every format, nothing added and nothing left out. When show dates were
    # chosen (a return from the last step), "listed" means listed on them.
    dates = list(st.session_state.get("show_dates", []))
    incomplete = part_unread(entry, dates)
    venues = cv.venues(movie.id, slug)
    not_on_dates = cv.coming_soon_codes(movie.id, slug, [v.code for v in venues], dates) if dates else set()
    venues = [v for v in venues if v.code not in not_on_dates]
    directory = catalogue_view.directory

    head, action = st.columns([3.2, 1], vertical_alignment="center")
    with head:
        C.step_header(3, "Where do you want to watch?",
                      f"Theatres showing {movie.title} in {movie.city} — or ones you want watched "
                      "until they release it.")
    with action:
        st.button("Select all", key="select_all", use_container_width=True,
                  icon=":material/done_all:", on_click=_select_all, args=(venues,),
                  help="Select every theatre showing this movie (again to clear)")
    if incomplete:
        st.warning("This movie's theatre details are incomplete: part of its listing hasn't been read lately, so some "
                   "theatres or formats may be missing. "
                   "You can still pick a theatre: the monitor reads BookMyShow itself.")
    if not venues and not directory:
        problem = st.session_state.get("detail_problem", "")
        if problem:
            C.catalogue_banner("BLOCKED", problem, "", 0)
        elif not incomplete:
            C.catalogue_banner("EMPTY", "", ago(cv.view(movie.region_slug).sync["at"]), 0)
            st.caption(
                f"{platform_name(movie.platform)} lists **{movie.title}** but hasn't published any theatres for "
                "it yet — that's normal before a release opens. The background sync will "
                "pick them up as soon as they appear."
            )
        return []

    chosen = list(st.session_state.get("theatres", []))

    # ── search: client-side, over every theatre the city catalogue knows ──
    # A theatre not yet listed for this movie is offered as "coming soon":
    # picking it watches it until BookMyShow releases tickets there.
    listed_codes = {v.code for v in venues}
    by_code = {**directory, **{v.code: v for v in venues}}
    search_codes = [v.code for v in venues] + sorted(
        (c for c in directory if c not in listed_codes), key=lambda c: directory[c].name.lower())
    nonce = st.session_state.get("theatre_nonce", 0)
    C.html('<div class="tr-field-label">Search theatres</div>')
    st.selectbox(
        "Search theatres", search_codes, index=None,
        format_func=lambda c: _theatre_label(by_code[c], movie.city, c in listed_codes, incomplete),
        key=f"theatre_query_{nonce}", placeholder=f"Search theatres in {movie.city}…",
        label_visibility="collapsed", filter_mode="contains",
        on_change=_pick_from_search, args=(nonce, venues),
    )

    # ── featured quick-picks: released, coming soon, or unknown ──────────
    shelf = cv.featured(venues, directory)
    C.rule("Featured theatres")
    for column, match in grid(shelf, 3, "feat"):
        with column:
            if match.venue is None:
                C.featured_tile(match.pick.name, match.pick.area, None, False, released=False)
                continue
            is_sel = match.venue.code in chosen
            label = "Selected ✓" if is_sel else (
                f"Select {match.venue.name}" if match.released else f"Watch {match.venue.name} for release")
            pick(f"feat_{match.venue.code}", label,
                 lambda m=match, is_sel=is_sel: C.featured_tile(
                     m.pick.name, m.pick.area, m.venue, is_sel, released=m.released, unsure=incomplete),
                 on_click=_toggle_theatre, args=(match.venue.code, venues))

    # ── the full list: behind "View all" when it is long ─────────────────
    # Six featured tiles are the first screen. A film playing at 70 theatres
    # is a wall of cards nobody asked to see yet; a film playing at three is
    # not worth hiding. The full, movie-specific list is unchanged either way.
    featured_codes = {m.venue.code for m in shelf if m.venue is not None}
    show_all = st.session_state.get("show_all_theatres", False) or len(venues) <= VIEW_ALL_THRESHOLD
    if not venues:
        C.rule("All theatres · 0")
        st.caption((f"The theatres for **{movie.title}** haven't been read lately" if incomplete else
                    f"No theatre has listed **{movie.title}** yet") + " — pick the ones you want "
                   "watched, above, and we'll tell you the moment tickets open.")
    elif not show_all:
        with st.container(key="trviewall"):
            st.button(f"View all {len(venues)} theatres", key="view_all_theatres",
                      use_container_width=True, icon=":material/expand_more:",
                      on_click=_set_show_all, args=(True,))
    else:
        head, hide = st.columns([3, 1], vertical_alignment="center")
        with head:
            C.rule(f"All theatres · {len(venues)}")
        with hide:
            if len(venues) > VIEW_ALL_THRESHOLD:
                st.button("Show fewer", key="hide_all_theatres", use_container_width=True,
                          icon=":material/expand_less:", on_click=_set_show_all, args=(False,))
        for column, venue in grid(venues, 2, "th"):
            with column:
                is_sel = venue.code in chosen
                label = "Selected ✓" if is_sel else f"Select {venue.name}"
                pick(f"th_{venue.code}", label,
                     lambda v=venue, is_sel=is_sel: C.theatre_row(
                         v.name, v.area, list(v.formats), is_sel, v.abbr,
                         featured=v.code in featured_codes),
                     on_click=_toggle_theatre, args=(venue.code, venues))

    # ── theatres being watched for release (chosen, not listed yet) ──────
    watching = [by_code[c] for c in chosen if c not in listed_codes and c in by_code]
    if watching:
        C.rule(f"Watching for release · {len(watching)}")
        for column, venue in grid(watching, 2, "watch"):
            with column:
                pick(f"th_{venue.code}", "Selected ✓",
                     lambda v=venue: C.theatre_row(v.name, v.area, list(premium_formats(v.code)), True, v.abbr,
                                                   featured=v.code in featured_codes, coming=True, unsure=incomplete),
                     on_click=_toggle_theatre, args=(venue.code, venues))

    picked = cv.selected_venues(movie.id, slug, chosen)
    if picked:
        st.caption(f"{len(picked)} theatre(s) selected: " + ", ".join(v.name for v in picked))
        engine_support_note(picked)
        st.button("Continue to formats", type="primary", use_container_width=True,
                  key="th_continue", icon=":material/arrow_forward:", on_click=_go, args=(4,))
    else:
        st.caption("Select at least one theatre to continue.")
    return picked


# ──────────────────────────────────────────────────────────────────────────
# 4 · Formats
# ──────────────────────────────────────────────────────────────────────────
#: Theatres where BookMyShow's "3D" and "<screen> 3D" labels name a
#: screening's dimension, not an auditorium. Verified for ALLU Cinemas from
#: BookMyShow's own listings (data/showtimes.json, 6 Nov 2026): every 3D show
#: there runs on its Dolby Cinema or its Laser 4K Atmos screen, and a target
#: on the screen already matches its 3D shows (``TheatreTarget.matches_show``
#: reads the screen label). So the screen is the choice, 2D/3D is not.
DIMENSION_IS_ATTRIBUTE = frozenset({"ALUC"})
DIMENSIONS = ("2D", "3D")
#: A screen certified for Marvel Studios' Infinity Vision presentations, as
#: the theatre's owner confirmed (6 Nov 2026). Said on Marvel films only.
INFINITY_VISION_CERTIFIED = {"ALUC": "Dolby Cinema"}


def screen_options(venue_code: str, options: list[str]) -> list[str]:
    """``options`` without the ones that only add a dimension to a screen
    ("3D", "Dolby Cinema 3D") — at the theatres where that is verified;
    everywhere else, unchanged."""
    if venue_code not in DIMENSION_IS_ATTRIBUTE:
        return options
    screens = [o for o in options if normalise_format(o) not in {normalise_format(d) for d in DIMENSIONS}]
    if not screens:
        return options

    def is_screen_plus_dimension(option: str) -> bool:
        return any(normalise_format(option) == normalise_format(f"{screen} {dim}")
                   for screen in screens for dim in DIMENSIONS if screen != option)

    kept = [o for o in screens if not is_screen_plus_dimension(o)]
    return kept or options


def format_display_name(venue_code: str, fmt: str, title: str) -> str:
    """The option's label: the format, plus Infinity Vision certification for
    a Marvel film at a certified screen. The value stays the format."""
    if INFINITY_VISION_CERTIFIED.get(venue_code) == fmt and is_marvel_title(title):
        return f"{fmt} (Infinity Vision Certified)"
    return fmt


def format_option(venue_code: str, fmt: str, title: str) -> str:
    """As the picker shows it: with the number of the auditorium, where the
    format is one auditorium's name."""
    number = auditoriums.number_of(venue_code, fmt)
    return format_display_name(venue_code, fmt, title) + (f" · Screen {number}" if number else "")


def infinity_vision_note(venues: list[Venue]) -> None:
    """For a Marvel film only: which of the chosen theatres BookMyShow lists
    an Infinity Vision screen at, 2D and 3D, from the catalogue's own format
    strings — nothing is inferred from a theatre's name. Silent when the
    film is not Marvel's or no chosen theatre lists one."""
    movie = cv.movie(st.session_state.get("movie_id", ""), st.session_state.get("location", ""))
    if movie is None or movie.platform != "bookmyshow" or not is_marvel_title(movie.title):
        return
    where = [(v.name, [f for f in v.formats if is_infinity_vision(f)]) for v in venues]
    where = [(name, fmts) for name, fmts in where if fmts]
    if not where:
        return
    listed = " · ".join(f"{name} ({', '.join(f.replace('Infinity Vision ', '') for f in fmts)})" for name, fmts in where)
    C.html(f'<div class="tr-cta-help">{C.icon("format", 15, "#E8B25C")}<span><b>Infinity Vision</b> — '
           f"BookMyShow lists it at {C.e(listed)}. Pick it below to watch that screen.</span></div>")


def unknown_formats(venue: Venue, chosen: list[str], capable: tuple[str, ...] = (),
                    watchable: tuple[str, ...] = ()) -> list[str]:
    """The chosen formats this theatre is not known to run at all.

    ``venue.formats`` is what this movie lists at the theatre, ``capable``
    the theatre's verified premium screens plus every format BookMyShow has
    been seen to use there, and ``watchable`` the formats BookMyShow sells
    *this film* in in this city through its own sibling events
    (``catalogue_view.release_watch_formats`` — Infinity Vision), which may
    be watched at a chosen theatre before that theatre lists them. A format
    outside all of that is not "unreleased" — it has no basis — and is the
    one thing the monitoring step refuses. Any format always passes, and a
    theatre with no known formats has nothing reliable to check against, so
    everything passes for it: the existing behaviour, unchanged.
    """
    known = {normalise_format(f) for f in (*venue.formats, *capable, *watchable)}
    if not known:
        return []
    return [f for f in chosen if f != ANY_FORMAT and normalise_format(f) not in known]


def step_formats(venues: list[Venue], coming: set[str] | None = None,
                 listed: dict[str, tuple[str, ...]] | None = None,
                 capable: dict[str, tuple[str, ...]] | None = None,
                 dates_by_venue: dict[str, dict[str, tuple[str, ...]]] | None = None,
                 dates: list[str] | None = None,
                 release: tuple[str, ...] = (), unsure: bool = False) -> dict[str, list[str]]:
    """``venues`` carry exactly the formats BookMyShow lists *this movie* in
    at each theatre — on the chosen show dates when there are any, else on
    the dates the catalogue read (see ``catalogue_view.selected_venues``);
    those are the options. ``coming`` names the theatres the movie is not
    listed at (on those dates); ``capable`` is what each theatre runs for
    other films, shown as such and never offered; ``dates_by_venue`` is
    date -> formats per theatre, for the hints; ``release`` is the formats
    BookMyShow sells *this film* in in this city through its own sibling
    events (``catalogue_view.release_watch_formats``), offered at every
    chosen theatre that has not listed them yet — the format-release
    watch. ``unsure``: part of the movie's listing is unread
    (:func:`part_unread`)."""
    coming = coming or set()
    capable = capable or {}
    dates_by_venue = dates_by_venue or {}
    dates = [d for d in (dates or []) if d]
    C.step_header(4, "Formats, per theatre",
                  f"The formats {_platform_label()} lists this movie in at that theatre"
                  + (f" on {describe_date_codes(dates)}" if dates else "") + ". A theatre that hasn't "
                  "listed the movie yet offers its premium screens to wait for, or every format.")

    if not venues:
        st.caption("Pick a theatre first.")
        return {}

    infinity_vision_note(venues)
    movie = cv.movie(st.session_state.get("movie_id", ""), st.session_state.get("location", ""))
    formats: dict[str, list[str]] = dict(st.session_state.get("formats", {}))
    for venue in venues:
        premium = list(capable.get(venue.code, ()))
        listed = dedupe(venue.formats)
        is_coming = venue.code in coming
        unknown = not listed and not is_coming          # listed here, formats not read: never "not listed"

        def covered(fmt: str) -> bool:
            """Is this premium screen what the movie is listed in here, under
            its own name or BookMyShow's other name for it ("Led Screen
            Dolby Atmos" is AAA's EPIQ)?"""
            names = [fmt, *format_aliases(venue.code, fmt)]
            return any(normalise_format(n) in normalise_format(label) for n in names for label in listed)

        def is_alias_label(label: str) -> bool:
            """A listed label that only names a premium screen by its other
            name folds into that screen's option."""
            return any(normalise_format(a) in normalise_format(label)
                       for f in premium for a in format_aliases(venue.code, f))

        # The options: every verified premium screen — a permanent watch
        # target, listed or not — then the formats BookMyShow sells this
        # film in in this city that no capability list can name (Infinity
        # Vision), also watchable before this theatre lists them, then
        # whatever else BookMyShow lists the movie in here (the ordinary
        # formats). Nothing else.
        watch = dedupe([*premium, *[f for f in release
                                    if not any(normalise_format(q) == normalise_format(f) for q in premium)]])
        options = dedupe([*watch, *[f for f in listed if not is_alias_label(f)
                                    and not any(normalise_format(q) == normalise_format(f) for q in watch)]])
        options = screen_options(venue.code, options)
        current = {f for f in options if (f in watch and covered(f)) or (f not in watch)}
        waiting = [f for f in watch if not covered(f)]
        listed_on = dates_by_venue.get(venue.code, {})
        when = ""
        if dates and is_coming:
            when = describe_date_codes(dates)
        elif listed_on and not is_coming:
            when = "on " + ", ".join(short_date(d) for d in sorted(listed_on))
        with st.container(key=f"trpanel_{venue.code}"):
            left, right = st.columns([1, 1.6], gap="medium")
            with left:
                C.format_panel_head(venue.name, venue.area, listed[0] if listed else "",
                                    coming=is_coming, expected=waiting if not (is_coming or unknown) else [], when=when,
                                    premium=premium if is_coming or unknown else [], unsure=unsure,
                                    unknown=unknown)
                if venue.code in DIMENSION_IS_ATTRIBUTE:
                    st.caption("2D and 3D are the screening, not the screen: each screen below is watched "
                               "for its 2D and 3D shows.")
                if movie is not None and movie.language:
                    others = cv.other_language_listings(movie, venue.code, st.session_state.get("location", ""))
                    if others:
                        st.caption(f"Watching the {movie.language} listing. {movie.title} is also listed here in "
                                   f"{', '.join(others)} — a separate {_platform_label()} listing; choose it in "
                                   "step 2 to watch those shows.")
            with right:
                if not options:
                    st.caption("The formats here aren't known yet — watching every format." if unknown or unsure else
                               "Not listed for this movie here yet, and no premium screen to wait for — "
                               "watching every format until it opens.")
                    formats[venue.code] = [ANY_FORMAT]
                    continue

                # Widget keys are namespaced by venue code, which is what keeps
                # "AMB → HDR by Barco" from ever leaking into "Allu → Dolby Cinema".
                chosen: list[str] = []
                any_key = f"fmt_{venue.code}_any"
                any_on = st.checkbox("Any format", key=any_key,
                                     value=ANY_FORMAT in formats.get(venue.code, []),
                                     help="Watch every format this theatre runs — alerts on the first to open.")
                for fmt in options:
                    # Said at the box itself: CURRENTLY LISTED — the dates
                    # BookMyShow lists this movie in this format here — or
                    # a premium screen the movie is not in yet, watched
                    # until it opens.
                    names = [fmt, *format_aliases(venue.code, fmt)]
                    on = sorted(d for d, fmts in listed_on.items()
                                if any(normalise_format(n) in normalise_format(f) for n in names for f in fmts))
                    if fmt in current:
                        # BookMyShow's own label for it, when that differs — the listing is the source
                        under = dedupe(f for fmts in listed_on.values() for f in fmts
                                       if any(normalise_format(n) in normalise_format(f) for n in names)
                                       and normalise_format(f) != normalise_format(fmt))
                        as_named = f" as “{under[0]}” on {_platform_label()}" if under else ""
                        hint = ("Currently listed for this movie here on " + ", ".join(short_date(d) for d in on)
                                + as_named + "." if on else f"Currently listed for this movie at this theatre{as_named}.")
                    elif fmt in premium:
                        hint = (f"{venue.name}'s {fmt} screen (HyderabadTheatres). Not yet listed for this movie — "
                                "watching until it opens here in this format.")
                    else:
                        # A format-release watch: BookMyShow sells this film
                        # in it in this city, this theatre has not listed it.
                        hint = (f"{_platform_label()} sells this movie in {fmt} in this city but hasn't listed it at "
                                f"{venue.name} — watching until it appears here in this format.")
                    if st.checkbox(format_option(venue.code, fmt, movie.title if movie else ""),
                                   key=f"fmt_{venue.code}_{fmt}",
                                   value=fmt in formats.get(venue.code, []), help=hint):
                        chosen.append(fmt)
                if any_on:
                    chosen = [ANY_FORMAT]
                formats[venue.code] = chosen

    st.session_state["formats"] = formats
    unset = [v.name for v in venues if not formats.get(v.code)]
    if unset:
        st.caption("Pick at least one format for: " + ", ".join(unset) + ".")
        return formats

    total = sum(len(formats[v.code]) for v in venues)
    st.caption(f"Watching {total} theatre/format combination(s) independently.")
    st.button("Continue to monitoring", type="primary", use_container_width=True,
              key="fmt_continue", icon=":material/arrow_forward:", on_click=_go, args=(5,),
              help="Next: how often to check, until when, and where to email you")
    return formats


# ──────────────────────────────────────────────────────────────────────────
# 5 · Monitoring
# ──────────────────────────────────────────────────────────────────────────
DATE_MODES = [("any", "Any date", "Next date on sale"),
              ("single", "Single date", "One show date"),
              ("range", "Date range", "First to last day")]


def _set(key: str, value) -> None:
    """A tile that sets one value — as a callback, so one run draws it."""
    mark_ui_only()
    st.session_state[key] = value


def unsupported(venues: list[Venue]) -> list[Venue]:
    """The chosen theatres the engine cannot ask for; none while it is off."""
    if not engine.enabled():
        return []
    from ui import engine_panel

    known = engine.venues(engine_panel.added_venues())
    return [v for v in venues if v.code not in known]


def engine_support_note(venues: list[Venue]) -> None:
    """Said where the theatre is chosen, not after the monitor is saved."""
    if missing := unsupported(venues):
        st.warning(f"Not supported by the monitoring engine yet: {', '.join(v.name for v in missing)}. Its company code on "
                   "BookMyShow is not known, so it cannot be checked. Take it out to go on; see Settings, Monitoring engine.")


#: Reminders while tickets stay available: minutes, and how it is said.
REMINDERS = {0: "No reminders", 30: "Every 30 minutes", 60: "Every hour", 180: "Every 3 hours"}


def _hm(value) -> str:
    return value.strftime("%H%M") if value is not None else ""


def step_engine_options(venues: list[Venue], dates: list[str], interval: int) -> tuple[dict, dict[str, str]]:
    """What the engine's monitors have beyond the others: show times, one
    auditorium, the high-priority hours and reminders. Returns
    ``(Monitor.watch, {venue code: screen})``."""
    C.rule("Show times and priority")
    C.step_header("clock", "Which show times?", "Shows outside these times are left out. You don't need to know a show yet.")
    watch: dict = {}
    mode = st.radio("Show times", ["Any time", "Between two times"], horizontal=True, key="eng_times_mode", label_visibility="collapsed")
    if mode == "Between two times":
        a, b = st.columns(2, gap="small")
        first = a.time_input("From", value=dtime(9, 0), step=timedelta(minutes=15), key="eng_from")
        last = b.time_input("To", value=dtime(23, 45), step=timedelta(minutes=15), key="eng_to")
        if first and last and first > last:
            st.warning("The first time is after the last one.")
        watch.update(time_from=_hm(first), time_to=_hm(last))
    screens: dict[str, str] = {}
    known = engine_screens()
    choices = [(v, known.get(v.code, [])) for v in venues if known.get(v.code)]
    for column, (venue, names) in grid(choices, 2, "engscreens"):
        with column:
            picked = st.selectbox(f"Screen at {venue.name}", ["Any screen", *names], key=f"eng_screen_{venue.code}",
                                  format_func=lambda n, code=venue.code: auditoriums.room_of(code, n).line or n,
                                  help="The screens seen in this theatre's own listings")
            if picked != "Any screen":
                screens[venue.code] = picked
    left, right = st.columns(2, gap="large")
    with left:
        high = st.toggle("High priority before the show", value=True, key="eng_high",
                         help="Theatres sometimes release blocked seats a few hours before a show. In those hours it is checked "
                              "every minute as far as the day's quota allows. The interval you chose comes first.")
        watch["high_priority"] = bool(high)
        if high:
            hours = st.slider("Hours before the show", 1, 12, engine.HIGH_WINDOW_HOURS, key="eng_high_hours")
            watch["high_window_min"] = int(hours) * 60
    with right:
        repeat = st.selectbox("Remind me while tickets stay available", list(REMINDERS), format_func=REMINDERS.get, key="eng_repeat",
                              help="Off by default. Reminders stop by themselves when few emails are left for the day.")
        if repeat:
            watch["repeat_minutes"] = int(repeat)
    asks = len({v.code for v in venues}) * (len(dates) or engine.ANY_DATE_SPAN)
    st.caption(f"This monitor covers {asks} theatre-and-date pair{'s' if asks != 1 else ''}: {asks} request{'s' if asks != 1 else ''} every "
               f"{interval} minute{'s' if interval != 1 else ''}, shared with your other monitors of the same theatre and date.")
    if asks * (60 / interval) > 300:
        st.warning("That is a lot for one day's quota, so the engine would check less often than you chose, and say so. "
                   "Fewer dates or a longer interval keep your choice.")
    return watch, screens


def engine_screens() -> dict[str, list[str]]:
    """The auditoriums seen in the engine's own readings, by theatre."""
    out: dict[str, list[str]] = {}
    for day in cv.engine_days():
        for film in day.get("films") or []:
            for name in film.get("screens") or []:
                if isinstance(name, str) and name and name not in out.setdefault(str(day.get("venue")), []):
                    out[str(day.get("venue"))].append(name)
    return {code: sorted(names) for code, names in out.items()}


def step_monitoring(default_email: str, *, is_admin: bool = False) -> tuple[int, datetime, str, bool, list[str]]:
    on_engine = engine.enabled()
    C.rule("Schedule")
    left, right = st.columns(2, gap="large")

    with left:
        C.step_header(5, "How often should I check?", "Checks run automatically in the background.")
        intervals = ADMIN_INTERVALS if is_admin else INTERVALS
        chosen_key, current = "interval", st.session_state.get("interval", 10)
        if on_engine:
            intervals = [n for n in policy.ENGINE_INTERVALS if is_admin or n in policy.MEMBER_INTERVALS]
            chosen_key, current = "engine_interval", st.session_state.get("engine_interval", policy.ENGINE_DEFAULT_INTERVAL)
        if current not in intervals:
            current = policy.ENGINE_DEFAULT_INTERVAL if policy.ENGINE_DEFAULT_INTERVAL in intervals and on_engine else 10
        for column, minutes in grid(intervals, min(len(intervals), 3), "interval"):
            with column:
                pick(f"interval_{minutes}", f"Every {minutes} minute{'s' if minutes != 1 else ''}",
                     lambda m=minutes, sel=(minutes == current): C.interval_tile(m, sel),
                     on_click=_set, args=(chosen_key, minutes))
        interval = current
        st.caption("The first check runs as soon as you start; after that, about every "
                   + (f"{interval} minutes." if interval != 1 else "minute."))

    with right:
        C.step_header("clock", "Monitor until", "The monitor stops itself after this time.")
        with st.container(key="trpair_until"):
            date_col, time_col = st.columns([1.5, 1], gap="small")
        latest = policy.max_until()
        end_date = date_col.date_input("End date", value=(now_ist() + timedelta(days=1)).date(),
                                       min_value=now_ist().date(), max_value=latest.date(),
                                       format="DD/MM/YYYY",
                                       key="until_date", label_visibility="collapsed",
                                       help="The last day this monitor keeps checking")
        end_time = time_col.time_input("End time", value=dtime(23, 59), step=timedelta(minutes=15),
                                       key="until_time", label_visibility="collapsed",
                                       help="The time on that day it stops")
        until = datetime.combine(end_date, end_time, tzinfo=IST)
        if until > latest:
            # The last allowed day, later in the day than the cap: stop at
            # the cap itself. The store refuses anything beyond it anyway.
            until = latest
            st.caption(f"Monitors run for at most {policy.MAX_MONITOR_DAYS} days — this one stops "
                       f"{latest.strftime('%d %b, %I:%M %p').lstrip('0')}.")
        start_now = st.toggle("Start checking immediately", key="start_now_toggle",
                              value=bool(st.session_state.get("start_now", True)),
                              help="Runs the first check the moment you press Start, "
                                   "instead of waiting for the next scheduled run.")
        st.session_state["start_now"] = bool(start_now)

    # Which *show* dates to watch — a different thing from how long to monitor.
    C.rule("Show dates")
    C.step_header("calendar", "Which show dates?",
                  f"Only shows on these dates count. Any date watches today and the next {engine.ANY_DATE_SPAN - 1} days, moving on "
                  "every day; to be told about a later day, pick it here." if on_engine else
                  "Only shows on these dates count. Any date reads the first date on sale at each check; "
                  "to be told about a later day, pick it here.")
    mode = st.session_state.get("date_mode", "any")
    if mode not in {m for m, _, _ in DATE_MODES}:
        mode = "any"
    for column, (value, label, sub) in grid(DATE_MODES, 3, "datemode"):
        with column:
            pick(f"datemode_{value}", label,
                 lambda label=label, sub=sub, sel=(value == mode): C.choice_tile(label, sub, sel),
                 on_click=_set, args=("date_mode", value))
    tomorrow = (now_ist() + timedelta(days=1)).date()
    show_dates: list[str] = []
    if mode == "single":
        st.session_state.setdefault("show_date_single", tomorrow)      # or the day the Explorer came with
        day = st.date_input("Show date", min_value=now_ist().date(),
                            format="DD/MM/YYYY", key="show_date_single", label_visibility="collapsed")
        show_dates = date_codes_between(day, day)
    elif mode == "range":
        picked = st.date_input("Show dates", value=(tomorrow, tomorrow + timedelta(days=3)),
                               min_value=now_ist().date(), format="DD/MM/YYYY",
                               key="show_date_range", label_visibility="collapsed")
        if isinstance(picked, (tuple, list)) and len(picked) == 2:
            show_dates = date_codes_between(picked[0], picked[1])
        elif isinstance(picked, (tuple, list)) and len(picked) == 1:
            show_dates = date_codes_between(picked[0], picked[0])
            st.caption("Pick the last day of the range too.")
    st.session_state["show_dates"] = show_dates
    if show_dates:
        st.caption(f"Watching shows on {describe_date_codes(show_dates)} "
                   f"({len(show_dates)} day{'s' if len(show_dates) != 1 else ''}).")
        date_listing_note(show_dates)
    elif on_engine:
        st.caption(f"Watching today and the next {engine.ANY_DATE_SPAN - 1} days. Pick dates to watch later ones.")
    else:
        st.caption(f"Watching the first date {_platform_label()} has on sale at each check. Pick dates to watch later ones.")

    C.rule("Alerts")
    C.step_header("mail", "Where should we email you?", "One message the moment tickets open — nothing else.")
    C.html('<div class="tr-field-label">Notification email</div>')
    # Alerts go to the verified address the person signed in with, and only
    # there: shown, not editable. (Saving ignores this box regardless — the
    # store binds every monitor to the account's own address.)
    st.session_state["notify_email"] = default_email
    email = st.text_input("Notification email", key="notify_email", disabled=True,
                          label_visibility="collapsed",
                          help="Alerts go to the verified email address you sign in with.")
    return interval, until, (email or "").strip(), bool(start_now), show_dates


def date_listing_note(show_dates: list[str]) -> None:
    """For the chosen show dates, which chosen theatre/format pairs BookMyShow
    does not list this movie in yet — from the catalogue's per-date
    listings; nothing is fetched. The monitor watches for them; the person
    is told, not blocked."""
    slug = st.session_state.get("location", "")
    movie_id = st.session_state.get("movie_id", "")
    codes = list(st.session_state.get("theatres", []))
    formats: dict[str, list[str]] = st.session_state.get("formats", {})
    if not (movie_id and codes):
        return
    known = cv.listings(movie_id, slug)
    if (not any(d in known for d in show_dates) and not engine.enabled()) or unsure(movie_id, slug, codes, show_dates):
        return                                   # the catalogue has not read these dates: nothing to say
    listed = cv.listed_formats(movie_id, slug, codes, show_dates)
    names = {v.code: v.name for v in cv.selected_venues(movie_id, slug, codes)}
    missing = []
    for code in codes:
        here = {normalise_format(f) for f in listed.get(code, ())}
        for fmt in formats.get(code) or [ANY_FORMAT]:
            if fmt == ANY_FORMAT:
                if not here:
                    missing.append(names.get(code, code))
            elif normalise_format(fmt) not in here:
                missing.append(f"{names.get(code, code)} · {fmt}")
    if missing:
        st.caption(f"Not listed on {describe_date_codes(show_dates)} yet: " + "; ".join(dedupe(missing))
                   + " — you'll be emailed when it is.")


# ──────────────────────────────────────────────────────────────────────────
# Category watch — admin only
# ──────────────────────────────────────────────────────────────────────────
#: The admin's picks on the Monitoring step: the seat categories a show must
#: have bookable, and optionally one show time. Both are session widgets and
#: are dropped with the rest of the wizard on reset.
CATEGORY_WATCH_KEY = "catwatch_categories"
SHOW_TIME_KEY = "catwatch_show_time"
CATEGORY_WATCH_TITLE = "Category watch"


def _price_text(categories) -> str:
    """"₹395" — or "₹335–395" when this screen's shows differ — across every
    block of a section; "" when BookMyShow gave no price."""
    values = sorted(float(p) for c in categories for p in (c.price, c.price_high) if _is_number(p))
    if not values:
        return ""
    low, high = f"{values[0]:g}", f"{values[-1]:g}"
    return f"₹{low}–{high}" if high != low else f"₹{low}"


def _is_number(text: str) -> bool:
    try:
        float(text)
    except (TypeError, ValueError):
        return False
    return True


def section_choices(venue: Venue, formats: list[str], dimension: str = "") -> tuple[dict[str, str], tuple[str, ...], str]:
    """A verified theatre's logical sections (``config.seat_sections``) for
    the chosen formats: (label -> stored entry, dimensions listed, warning).

    Offered only when the formats name exactly one verified auditorium —
    an area number means different seats in another one. Prices are that
    auditorium's in the screening's dimension (2D or 3D, never both in one
    list); none yet means the catalogue has not synced them, said plainly.
    """
    screens = {seat_sections.screen_for(venue.code, f) for f in formats} if formats else {""}
    if len(screens) != 1 or "" in screens:
        return {}, (), (f"{venue.name}: seat sections differ between its auditoriums, and only "
                        + ", ".join(screen for code, screen in seat_sections.SECTIONS if code == venue.code)
                        + " is verified. Choose that format alone in step 4 to watch its sections; "
                        "the other auditorium's sections are not verified, so they are not offered.")
    screen = screens.pop()
    dims = tuple(d for d in DIMENSIONS if venue.categories_on(screen, d))
    dim = dimension if dimension in dims else (dims[0] if len(dims) == 1 else "")
    listed = venue.categories_on(screen, dim) if dim else ()
    options: dict[str, str] = {}
    for section in seat_sections.sections(venue.code, screen):
        blocks = [c for c in listed if c.area_code == section.area_code]
        price = _price_text(blocks) if blocks else ""
        parts = [section.name, price or ("price after the next catalogue sync" if not dims else
                                         "not listed in this dimension" if dim else "choose 2D or 3D")]
        if section.where:
            parts.append(section.where)
        options[" · ".join(parts)] = seat_sections.entry_for(venue.code, screen, section)
    return options, dims, ""


def _stem(name: str) -> str:
    return "".join(ch for ch in name.casefold() if ch.isalnum())


def sibling_sections(chosen_keys: list[str], categories) -> list[str]:
    """Warnings for a chosen section whose near-twin is not chosen: ALLU
    Cinemas sells two Gold blocks as "3D GOLD" (area 3) and "3D GOLD."
    (area 5) — two sections, and watching one never covers the other. Said,
    never decided for the user."""
    by_key = {c.key: c for c in categories}
    out = []
    for key in chosen_keys:
        mine = by_key.get(key)
        if mine is None:
            continue
        twins = sorted({c.label for c in categories
                        if c.key != key and c.key not in chosen_keys and _stem(c.name) == _stem(mine.name)})
        if twins:
            out.append(f"Heads up: {mine.label} is one section. BookMyShow also sells {', '.join(twins)} — a "
                       "different block with almost the same name, not covered unless you choose it too.")
    return out


def step_category_watch(venues: list[Venue], *, is_admin: bool = False) -> tuple[list[str], str]:
    """Admin only: turn this monitor into a *category watch* — an alert when
    one of the chosen seat categories (GOLD, PLATINUM…) becomes bookable at
    the theatres, format and dates already picked, optionally at one show
    time. Draws nothing for anyone else. The choices are the categories the
    catalogue has seen those theatres list; the worker reads the live ones
    from the same response it already fetches. Returns (categories, show
    time); empty means an ordinary monitor.
    """
    if not is_admin:
        return [], ""
    C.rule(f"{CATEGORY_WATCH_TITLE} · admin")
    C.step_header("ticket", "Watch specific seat categories?",
                  "Leave empty for every category. With categories chosen, you're emailed only about those: at once if one "
                  "is already available, then when one opens or comes back." if engine.enabled() else
                  "Leave empty for a normal monitor. With categories chosen, you're emailed only when one "
                  "of them opens up — not on the first check, and not again while it stays open.")
    chosen_formats = st.session_state.get("formats", {}) or {}
    seen: dict[str, str] = {}
    raw: list = []
    notes: list[str] = []
    dims_shown: list[str] = []
    for v in venues:
        if v.code not in seat_sections.VERIFIED_VENUES:
            seen.update({c.label: c.key for c in v.categories})
            raw.extend(v.categories)
            continue
        options, dims, warning = section_choices(v, list(chosen_formats.get(v.code, [])))
        if warning:
            notes.append(warning)
            continue
        if len(dims) > 1:
            dim = st.radio(f"Screening at {v.name}", list(dims), horizontal=True, key=f"catwatch_dim_{v.code}",
                           help="Prices differ between 2D and 3D shows; the sections are the same seats.")
            options, dims, _w = section_choices(v, list(chosen_formats.get(v.code, [])), dim)
            dims_shown.append(f"{v.name}: {dim} prices")
        elif dims:
            dims_shown.append(f"{v.name}: {dims[0]} prices")
        prefix = f"{v.name}: " if len(venues) > 1 else ""
        seen.update({prefix + label: entry for label, entry in options.items()})
    for note in notes:
        st.warning(note)
    if not seen:
        if not notes:
            st.caption("The catalogue hasn't seen seat categories at these theatres yet — the next sync "
                       "will list them. A normal monitor is still available.")
        st.session_state[CATEGORY_WATCH_KEY] = []
        return [], st.session_state.get(SHOW_TIME_KEY, "").strip()
    with st.container(key="trpair_catwatch"):
        left, right = st.columns([1.6, 1], gap="small")
    chosen = left.multiselect("Seat categories", list(seen), key=CATEGORY_WATCH_KEY,
                              placeholder="Choose categories…", label_visibility="collapsed",
                              help="Only the categories BookMyShow lists at the chosen theatres")
    show_time = right.text_input("Show time", key=SHOW_TIME_KEY, placeholder="Show time, e.g. 07:15 PM",
                                 label_visibility="collapsed",
                                 help="Optional. One show only; leave empty to watch every show at the theatre.")
    if any(entry.startswith("@") for entry in seen.values()):
        st.caption("ALLU Cinemas, Dolby Cinema: each option is one physical section, checked across every "
                   "BookMyShow block in it, 2D or 3D. Prices are BookMyShow's for this auditorium"
                   + (f" ({'; '.join(dims_shown)})" if dims_shown else "") + " — a range when its shows differ.")
    if raw:
        st.caption("Each other option is one BookMyShow section: its name, its price (a range when shows "
                   "differ) and its area number. The section is what is watched; the price is not part of it.")
    for warning in sibling_sections([seen[label] for label in chosen if label in seen], raw):
        st.caption(warning)
    if chosen:
        st.caption(f"Category watch: {', '.join(chosen)}"
                   + (f" at {show_time.strip()}" if show_time.strip() else " at every show")
                   + " — for the theatres, format and dates above."
                   + (" A section is every BookMyShow block in it; Gold Area 1 and Gold Area 2 are "
                      "separate sections, so choose both to watch either."
                      if any(seen[label].startswith("@") for label in chosen if label in seen) else
                      " A category is everything BookMyShow sells under it: where a theatre sells two "
                      "blocks as one category, a seat in either block counts."))
    return [seen[label] for label in chosen if label in seen], show_time.strip()


# ──────────────────────────────────────────────────────────────────────────
def summary(step: int) -> None:
    """Everything already answered, as one compact strip above the step card."""
    slug = st.session_state.get("location", "")
    items: list[tuple[int, str, str]] = []
    if step > 1 and slug:
        items.append((1, "Location", get_location(slug).label))
    movie = cv.movie(st.session_state.get("movie_id", ""), slug) if step > 2 else None
    if movie is not None:
        items.append((2, "Movie", f"{movie.title}{f' · {movie.language}' if movie.language else ''}"))
    codes = list(st.session_state.get("theatres", []))
    names = {v.code: v.name for v in cv.selected_venues(st.session_state.get("movie_id", ""), slug, codes)}
    if step > 3 and codes:
        items.append((3, "Theatres", ", ".join(names.get(c, c) for c in codes)))
    if step > 4 and st.session_state.get("formats"):
        parts = [
            f"{names.get(code, code)} → {', '.join(fmts)}"
            for code, fmts in st.session_state["formats"].items()
            if fmts
        ]
        items.append((4, "Formats", " · ".join(parts)))
    C.summary_strip(items)


def ago(when) -> str:
    if when is None:
        return "never"
    delta = (now_ist() - when).total_seconds()
    if delta < 90:
        return "just now"
    if delta < 3600:
        return f"{int(delta // 60)} min ago"
    if delta < 86400:
        return f"{int(delta // 3600)}h ago"
    return f"{int(delta // 86400)}d ago"


__all__ = [
    "INTERVALS",
    "CATEGORY_WATCH_KEY",
    "section_choices",
    "CATEGORY_WATCH_TITLE",
    "SHOW_TIME_KEY",
    "STEPS",
    "VIEW_ALL_THRESHOLD",
    "ago",
    "back_button",
    "boot",
    "date_listing_note",
    "goto",
    "grid",
    "infinity_vision_note",
    "pick",
    "request_reset",
    "reset_from",
    "reset_wizard",
    "step_engine_options",
    "step_formats",
    "step_location",
    "step_monitoring",
    "step_movie",
    "step_category_watch",
    "step_rail",
    "step_theatres",
    "summary",
    "unknown_formats",
    "wizard_keys",
]
