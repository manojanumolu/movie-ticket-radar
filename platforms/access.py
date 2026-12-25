"""May this project ask BookMyShow anything? Not until the owner says so.

BookMyShow publishes no API for this. The app used to be answered because it
posed as a browser; it no longer does (``platforms.http``), and whether an
openly automated client may read these pages has not been established. Until
it has, nothing is requested: the worker ends at once, the catalogue keeps
what it has, monitors and history stay as they are, and the pages say so.

To allow requests, with BookMyShow's permission or terms that allow this use,
set :data:`BOOKMYSHOW_APPROVED` to True in a reviewed change. The request
limits, the HTTP 429 pause and the pause after a refusal then apply.
"""

from __future__ import annotations

BOOKMYSHOW_APPROVED = False

PAUSED = "BookMyShow checks are switched off until access to BookMyShow is approved"
#: For the pages.
NOTICE = ("BookMyShow checks are paused. TicketRadar is not asking BookMyShow for anything until access is "
          "approved, so no alerts are sent. Your monitors and their history are kept.")


def approved() -> bool:
    return BOOKMYSHOW_APPROVED
