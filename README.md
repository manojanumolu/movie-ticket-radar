# TicketRadar

TicketRadar is a personal movie-ticket monitoring application. You pick a
movie, the theatres you'd go to, the formats you care about (Dolby, IMAX,
4DX, …) and the dates you can make, and it watches the booking platform for
you — then emails you the moment matching tickets go on sale. It's a
Streamlit web app with sign-in, per-user cloud-backed data, and a
background worker that does the actual checking, so you don't have to keep
a booking page open and refreshing.

## Features

- **Movie, theatre and format monitoring** — one monitor covers several theatres and formats at once, each tracked independently.
- **Date preferences** — watch only the show dates you can attend.
- **Availability alerts by email** — a notification when tickets go live, and when new showtimes appear; no repeat mail for the same news.
- **Live status** — the open dashboard updates on its own as checks land.
- **Secure sign-in** — email/password or Google, with each person's monitors and history kept private to their account.
- **Showtime Explorer** — find showtimes across Hyderabad by movie or by theatre, for any date and time window, filtered by area, operator, theatre type, language and format (see `docs/showtime-explorer.md`).
- **Monitor and history management** — start, stop, extend and delete monitors; see what the radar has found.

Currently supports BookMyShow listings, starting with Hyderabad.

## Monitoring engine (V3)

A Google Apps Script in `engine/` can check the monitors in place of GitHub
Actions. It is off until its owner sets it up, and it asks BookMyShow nothing
without the owner's recorded decision. [Architecture](docs/v3/ARCHITECTURE.md),
[set-up](docs/v3/SETUP.md), [running it](docs/v3/OPERATIONS.md),
[cutover and way back](docs/v3/CUTOVER.md),
[what has been shown](docs/v3/VALIDATION.md),
[from 3.2 to 3.3](docs/v3/UPGRADE_3_3.md), [from 3.1 to 3.2](docs/v3/UPGRADE_3_2.md), [from 3.0 to 3.1](docs/v3/UPGRADE_3_1.md), [retiring the older worker](docs/v3/RETIREMENT.md).

## Live App

https://movie-ticket-radar.streamlit.app/
