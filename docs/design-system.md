# TicketRadar — Visual Design System (V2)

The reference for the phased UI redesign. It supersedes the visual
direction in `ticketradar-ui-design-system-2/project/DESIGN-SPEC.md` (V1)
where the two disagree; V1's component and Streamlit notes still apply
unless a later phase says otherwise.

Status: **Phase 2 — avatars done.** The Login page and the avatar
preference are built on this document; the rest of the app is still V1.

**Since 3.3 (2 January 2027) this section comes first**, and what is below holds
where it does not disagree:

- *Calm before clever.* One reel far behind Home and one radar in its hero. No
  reels in the sidebar, no film strip, no formats riding a reel, no scan lines
  over cards; the twenty-four crafts are one quiet row at a page's foot.
- *Words are read.* Labels, pills and badges are sentences in Manrope, 12 px or
  more. DM Mono and capitals stay for versions, step numbers and counts.
- *One button* in three weights: plain, chosen or primary (crimson), and
  destructive (said by the colour of its words). 44 px high, corners 10 px;
  cards 14 and 18 px (`--tr-r-s`, `--tr-r-m`, `--tr-r-l`, `--tr-tap`).
- *Colour means something.* Emerald: tickets, success. Amber: slower, waiting.
  Coral: a problem. Crimson: what is chosen, and the one thing to do.
- *Everyday words.* No heartbeat, budget, runtime or watchdog outside Engine
  Control (`ui/control.py`). What doesn't work is said all the same (`ui/notices.py`).
- *A phone first.* A bar at the top with the page's name and the way to the
  sidebar, one with five places at the foot (`ui/nav.py`), nothing
  that scrolls sideways but rows of tabs, questions open where the thumb is.
- *Still when asked*: by the device, or under Settings, Preferences.

Tokens are in `ui/theme.py`, the shared pieces in `ui/design.py`.

## 1. Identity

> **TicketRadar = premium cinema × futuristic radar × dark glass × restrained
> red/pink lighting.**

The visual world is **movies, theatres, cinema, radar.** Hyderabad stays in
the copy and the branding, not in a landmark. The page should feel like the
moment before the lights go down: dark, expensive, quiet, with one thing
glowing.

It must **not** read as:

- a tourism site or a Hyderabad tourism page — no Charminar, no skyline
  illustration (the V1 login's `CHARMINAR` SVG went in Phase 1);
- a pencil-sketch or line-drawn theatre illustration;
- a generic SaaS dashboard;
- a gaming site drowned in neon — the red/pink is *lighting*, not a theme;
- a movie catalogue that changes with the week — the Login posters are
  fixed brand assets (`static/login/posters/`), never BookMyShow's.

Hierarchy rule from V1 still holds: exactly one thing is loudest on screen.

## 2. Tokens

The live tokens are `ui.theme.TOKENS` and the `--tr-*` custom properties
`ui/theme.py` injects. V2 keeps every value below; a later phase that needs
a new one adds it there, in one place, and here.

| Token | Value | Use |
|---|---|---|
| `bg` | `#08080A` | page ground |
| `surface` | `#101014` | cards, panels |
| `sunken` | `#0A0A0D` | inputs, rows |
| `shell` | `#0B0B0E` | app shell |
| `border` / `border_strong` | `rgba(255,255,255,.07)` / `.14` | hairlines |
| `text` … `text_4` | `#F2F2F4` `#B0B0BA` `#8E8E98` `#6E6E7A` | type ramp |
| `accent` / `accent_soft` / `accent_deep` | `#FF3355` `#FF6B85` `#D4123F` | intent, CTA, radar |
| `success` | `#3ED598` | only "tickets available / good news" |
| `warning` | `#E8B25C` | only time / expiry |

Planned additions for the glass surfaces (Phase 1 introduces them; values
are the target, not yet in `TOKENS`):

| Token | Target | Use |
|---|---|---|
| `glass` | `rgba(16,16,20,.55)` + `backdrop-filter: blur(18px)` | the login panel, floating cards |
| `glass_border` | `rgba(255,255,255,.10)` | glass edge |
| `glow` | `0 0 60px -20px rgba(255,51,85,.55)` | the radar, the primary CTA |
| `light_pink` | `rgba(255,107,133,.10–.18)` | ambient lighting on dark ground |

Restraint: glow on the radar and the primary CTA only; ambient pink at
≤ 18 % opacity; never on text.

Phase 1 settled the panel: it is **charcoal, not glass** — an opaque
gradient (`#17131A → #0F0D12`) with a hairline, a top light line and a
pink corner light, no `backdrop-filter`. Two reasons: readability, and a
filtered or transformed panel becomes a containing block that traps the
fixed loading veil (`.tr-auth-veil`). The panel's entrance is opacity only
with `animation-fill-mode: backwards`. Glass is reserved for the veil.

## 3. Typography

**Manrope** (500–800) for everything read; **DM Mono** (400/500) sparingly
for eyebrows, badges, timers and step numbers. Both from Google Fonts with
`display=swap` (`ui.theme.FONTS`). V1's Archivo / JetBrains Mono are
superseded — the deployed app has shipped on Manrope / DM Mono and nothing
technical argues for a change.

| Role | Face | Example |
|---|---|---|
| Page and card headings, titles | Manrope 800 | "Select movie", movie titles |
| Body, descriptions, metadata that is read | Manrope 500–600 | "What's on in Hyderabad right now.", "Telugu · 81 theatres" |
| Buttons, navigation, inputs | Manrope 600–700 | step rail labels, "Back to Location" |
| Eyebrows and field labels (upper-case, tracked) | DM Mono 500 | "SEARCH MOVIES", "1 · LOCATION", "COMING SOON" |
| Badges, pills, counts, step numbers and ✓ pips | DM Mono 500 | "PROBLEM OCCURRED", "ADMIN", "2" |
| Times and technical facts | DM Mono 400–500 | "17 Oct · 01:12 AM", "V2.6.0" |

**How it is enforced.** The theme's last rule sets every element in `.stApp`
to Manrope with `!important`, then lists the DM Mono classes. A rule that
declares `--tr-mono` without being on that list silently renders in
Manrope, so the same role ends up in two faces — the October 2026 audit
found "Coming soon", the ✓ pips, avatar initials and the ADMIN badge split
that way. Pop-overs and `st.dialog` render *outside* `.stApp`, where only
their own rules apply. DM Mono has no 600/700: a mono rule never sets a
heavier weight, or the browser fakes a bold. `tests/test_typography.py`
checks all three. The login page is the exception by design: its labels
have always rendered in Manrope and that is the approved look.

If Google Fonts fails, Manrope falls back to Segoe UI / system-ui and DM
Mono to Cascadia Mono / Consolas — the same pair everywhere, including
pop-overs (verified by blocking the font host in a browser).

## 4. Assets

Hand-prepared artwork lives in `static/` (the one folder Streamlit
serves) and is reached through `ui.assets_registry` by semantic key —
never by a literal path on a page.

```python
from ui import assets_registry as art

art.posters()                    # the Login wall, in display order
art.poster("interstellar")       # → Asset(key, kind, category, path, .mime, .size, .label)
art.avatars_by_category()        # {"animation": [...], "cartoon": [...], "marvel": [...], "dc": [...]}
art.avatar("batman").category    # "dc"
art.static_url(asset)            # app/static/…?v=<fingerprint> — the browser caches it
art.data_uri(asset)              # inline, for a tiny image only; see the size rule below
```

Rules:

- **Keys are stems**: `static/avatars/marvel/iron_man.jpg` is
  `avatar("iron_man")`. Lowercase snake_case, no spaces.
- **Categories are folders**: `AVATAR_CATEGORIES` fixes the picker order
  (`animation, cartoon, marvel, dc, tollywood`); an empty folder is not a
  group.
- **Type comes from bytes** (`sniff`), never the extension.
- **Serve, don't embed**: `static_url()` is how a page shows an image.
  `enableStaticServing = true` (`.streamlit/config.toml`) serves `static/`
  at `app/static/…`; Starlette answers with `ETag`/`Last-Modified`, so a
  poster is one fetch per browser, not 400 KB of base64 per rerun. The
  `?v=` fingerprint busts a stale cache when a file is swapped.
- **Fetch only what the viewport shows**: a card is a `<picture>` whose
  `<source media>` names the viewport it appears on, over a transparent
  pixel. The Login page fetches six posters on a desktop, three on a phone,
  none on a tablet. `loading="lazy"` alone did not achieve this.
- **Size rule**: `oversized()` lists anything above `EMBED_LIMIT`
  (300 KB). The avatars are all ≤ 512 px and < 150 KB since Phase 2
  (`tools/optimize_avatars.py`); two Login posters remain over the line
  and are served, never embedded. See `static/README.md`.
- **Avatar keys**: a stored `avatar_key` becomes an image only through
  `resolve_avatar()` — a registered stem or nothing. `ui/avatar.py` reads
  it off the settings document the app already loads, shows the initial
  when it is absent or invalid, and writes it once, on Save, only when
  it changed. Google's `photo_url` is separate and untouched.
- The platform logos (`ui/assets/logo-*.png`, via `components.asset_uri`)
  are UI chrome, not brand artwork, and stay where they are.

### The Login room (Phase 1 refinement)

The left column is one environment, layered back to front, all of it CSS
and inline SVG: a projector cone from the top right (`.beam`), the radar's
sweep continued across the room as a slow conic wedge on the same 6.5 s
clock as the dish (`.scan`), a curved film strip — one path stroked five
times: halo, band, sprocket holes, film, frame lines (`_strip`) — a faint
aperture in the dark on the right (`_reel`), the radar, the six posters at
three depths hung along the strip (`FAN`: the lead largest and in front,
two flanking a step back, three lower and further back; corners may
overlap, never more than 12 % of a card), the crafts in the negative
space, the headline, and two rows of rim-lit theatre seats fading into the
floor (`_seats`). No Charminar, no skyline, no photograph. Poster hover
lifts the card: the deal-in animation uses `fill-mode: backwards` so it
cannot keep holding `transform` against `:hover`.

The room is not clipped at its own box (October 2026): the sweep (`.scan`,
2600 px) and the dish's rings continued outward (`_field`, `FIELD_RINGS`)
run on behind the posters, the panel and the page's edges. The page's
container clips them — full width (the 1600 px column kept by padding), at
least one screen tall, `flex-shrink:0` — so they never add a scrollbar.
Doraemon hangs in what was Avatar's slot.

## 5. The radar

There is deliberately **no radar image**. The radar is code: an inline SVG
(rings, axes, sweep, blips) driven by CSS `@keyframes` — rotate, pulse,
glow — with `transform` and `opacity` only, so it stays on the compositor.
It scales with its container (`viewBox`, `width: 100%`), doubles as the
loading state, and never becomes a GIF, a video or a raster.

It exists: `ui/radar.py`. `radar.svg(size=, state=, tag=, cls=)` returns
the markup; `radar.CSS` is the stylesheet fragment a page folds into its
one `<style>` block. States are one attribute, `data-state`: `idle`,
`scanning` (the Login hero), `detecting` (a call in flight), `success`.
The `mark` class is the small form (≤ 60px: fewer, heavier rings) for
brand lockups and status lines. Every instance names its own gradient ids,
so a hidden twin cannot shadow a visible one. `prefers-reduced-motion`
freezes the sweep at a composed angle. Later phases reuse this; nobody
draws a second radar.

## 6. Icons — the 24 crafts

No icon library is introduced. The project already has one icon system:
`ui.components.ICON_PATHS` — 24-grid line icons, round caps, 1.7–1.8 px
stroke, rendered inline by `icon(name, size, color)` and, for CSS
backgrounds, `ui.theme._svg_uri`. It is stylistically consistent with the
sidebar and costs nothing to load.

The 24 filmmaking crafts live in `ui/crafts.py` as hand-written paths in
that grid, each with a label and one line of copy (`Craft.tip`:
"Cinematography — The visual language of a film."). `constellation()`
places them at fixed fractions of the Login visual (`LAYOUT`), in the
negative space; the tooltip is CSS (`data-tip` → `::after`), opens
inward near an edge, and works on hover and keyboard focus. Phones get
`strip()` — eight icons, no tooltips, decoration only. Inline SVG, no
icon font, no JS.

### The avatar picker (Phase 2)

A dialog from the account menu ("Change avatar"): the current face large,
then one row per category that has files, in the theme's `pick_` tile
mechanics — a circular 74 px ring, a name under it, a red ring + check +
lift when selected, seven a row on a desktop and three on a phone. Its
CSS rides inside the dialog, so the page never carries it; the thumbnails
are the served static files. Nothing is written on select; Save writes
the one field, and only if it differs.

### Monitor details (Phase 3 — Home)

The rail card stays a card: film, phase, last/next check, the theatre
rows. Everything else a monitor knows sits behind one quiet action,
"View details" — a dashed, mono-labelled button under the card, deliberately
smaller than Stop — which opens a dialog (`ui/detail.py`): the film row
watched, the whole schedule, every theatre × format with its current
answer and, for a live target, the showtime chips and a `tr-book`
BOOK ON BOOKMYSHOW. The link is the stored `TargetState.booking_url` — the
value the alert email carried — shown only when it passes the mail's own
`is_bookmyshow_url` test; anything else is an honest "no booking link yet".
The dialog draws the `Monitor` and `MonitorState` the page already loaded
(no read of its own), two columns on a desktop and one on a phone, and its
CSS rides inside it. The box is the Login panel's charcoal with its top
light line and one pink corner light; each panel eyebrow carries a 3 px
accent bar; every target's answer is a mono pill whose colour is
semantic — green live, amber sold out, red only for a failure, neutral for
anything still watched. Red stays lighting, never a state.

### Home — the original Home, made alive (Phase 3)

Home is the page built before Phase 3, unchanged in what it shows: the
hero ("Movie Ticket Monitor · Know the moment your tickets go live" and
the SOME STORIES ARE WORTH THE WAIT mark), the Platform shelf with the
BookMyShow (connected, with its light sweep), District and PVR logo
cards, the live card, the always-open Create Monitor wizard, and the
rail — the monitor card, View details (quiet, dashed), Stop monitoring
(red), theatres, recent history. All of it is `ui.components` and
`ui.flow`, as before.

What Phase 3 adds is `ui/home.py`, a layer that replaces nothing:

- **Ambience** behind every card — the Login's projector beam, a breathing
  glow, film grain — as pseudo-layers on the Home root; Home's children
  are lifted above them.
- **The radar** (`ui.radar`, 120px) in the hero's unused top-right, above
  the mark, its sweep continuing faintly across the hero; `scanning` with
  a monitor running, `success` when a target is live, `idle` otherwise.
  The hero grows to 256px so the radar has the corner to itself.
- **All twenty-four crafts** (`ui.crafts.CRAFTS`), each with a line of
  cinema as its tooltip on hover and focus, placed only in negative
  space: the band above the hero (8), the foot of the rail under recent
  history (8), the ledge under the wizard (8). A tablet keeps the band
  and the ledge (16); a phone gets a tap-friendly strip of eight under
  the hero.
- **Layout** in reading order inside keyed containers, no `st.columns`;
  from 1150px a grid puts the rail beside the hero from the top at
  ≥320px wide, so it is never the 117px strip it once was.

Everything is CSS and inline SVG over data the page already holds — no
reads, no widgets, no script.

The polish pass layered the house itself behind the interface: a large
film reel (stroke geometry — rim, highlight arc, ring, six perforations,
hub) turning once every 84 s at the bottom right, a smaller one turning
the other way at the left, the film strip leaving the big reel as one
curve drawn three times. The premium formats ride the big reel itself:
eight badges set into its outer track, one every 45°, each with its own
minimal pictogram (`ui.home.FORMAT_MARKS` — a wide frame, a screen with a
wave, a moving seat, three panels, a light, a radial sound field, a beam,
a large frame) and its name; the reel turns beneath them while a
counter-rotation keeps each badge upright. A motif, never a claim — the
Formats step and the catalogue decide what a theatre lists — and the
badges are hidden on a phone, where the reel is only a cropped edge. The
crafts' tips on Home became subtitle cards (`ui.home.LINES`): a short
famous line, who said it, and its house — Marvel leads (9), Tollywood in
transliteration (6), two Batman lines, the rest iconic Hollywood — spread
across the three zones; the Login constellation keeps the crafts' own
names. A monitor that is
watching carries a slow green scan down its card (`:has(.tr-pill.ok)`, so
sold out, waiting, trouble and finished never turn green). The wizard's
steps, the answered chips and the card's metrics carry small icons drawn
from `components.ICON_PATHS` as data URIs; the words are untouched. The
Monitor Details dialog gained a pointer-transparent backdrop (a faint
sweep, a scan line every 8 s, a reel in the dark), tech marks from
numbers already on the card (LIVE MONITOR · SCANNING · CHECK #n · NEXT
SCAN), icons on its sections and facts, a small sweep beside each target
still being watched, and living states — green breathing while watching
or found, amber for sold out, still when finished. Saving a monitor and
asking the worker to retry — the two genuinely slow operations — show
the radar over a dimmed page, held invisible for 600 ms so a quick answer
never shows it. The dialog's Close is one of the room's controls: a
compact charcoal pill at the right with the X's pink mark, Manrope, a
visible focus ring; full width on a phone. Everything stops under
`prefers-reduced-motion`.

## 7. Performance rules (every phase)

Learned the hard way and not negotiable:

- no unnecessary reruns; keep `st.rerun()` to state changes that need it;
- no duplicate rendering; one `st.markdown` per card;
- one CSS payload per run (`theme.inject`) — page-specific CSS rides
  inside that page's own markdown block, not a second stylesheet;
- no Firestore reads for decoration; the registry is filesystem only;
- never touch `st.session_state` from worker code;
- no deprecated Streamlit APIs;
- no image heavier than `EMBED_LIMIT` inline; see §4;
- animation is CSS `transform`/`opacity` on SVG, never JS timers;
- no JavaScript framework, no icon font, no new dependency without a
  reason written here.

## 8. Phases

| Phase | Scope | Status |
|---|---|---|
| 0 | asset foundation, registry, this document | done |
| 1 | Login / Sign-up — radar, poster hand, crafts, charcoal panel, honest wait | done |
| 2 | Avatar system — `ui/avatar.py`, one field on `users/{uid}` | done |
| 3 | Home | in progress — the original Home + ambience, radar, 24 crafts with lines |
| 4 | My Monitors | |
| 5 | Create Monitor wizard | |
| 6 | History | |
| 7 | Settings | |
| 8 | micro-interactions, loading states, tooltips | |
| 9 | performance, regression, production audit | |

Frozen throughout: `auth/` architecture, `firestore.rules`, the Firestore
model, `platforms/`, `monitor/`, `run_monitor.py`, `notifications/`,
`.github/workflows/`, the monitor limit, all monitor data.
