#!/usr/bin/env python3
"""Send one mail that says it is a test, to the owner's own alert address.

    python tools/mail_diagnostic.py            # says what it would do
    CONFIRM=SEND python tools/mail_diagnostic.py

Run by the manual "Mail diagnostic" workflow, through the very code that sends
a ticket alert. It proves the way to Gmail and names no film, theatre or
ticket. The address is never typed: it is that of the one administrator who
owns stored monitors, from Firebase's account record, as for an alert. None, or
more than one, and nothing is sent. The store is only read, BookMyShow is not
asked, and the log, which is public, names nobody.
"""

from __future__ import annotations

import os
import sys
from collections import Counter
from html import escape
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

SUBJECT = "TicketRadar — Notification System Diagnostic"
SAYS = ("This is a test of TicketRadar's mail, sent by hand by its owner. It is not a ticket alert: "
        "nothing was checked at BookMyShow, and no tickets were found. Nothing needs to be done.")


class Refused(Exception):
    pass


def owner_address(monitors, resolver) -> str:
    """The one administrator's verified address among the monitors' owners."""
    owners = sorted({m.owner_uid for m in monitors if m.owner_uid})
    if not owners or not callable(resolver):
        raise Refused("no owner's account record can be read here")
    found = {i.email.strip().lower() for i in resolver(owners).values() if i.admin and i.usable}
    if len(found) != 1:
        raise Refused(f"{len(found)} administrators own monitors here; the mail goes to exactly one or to nobody")
    return found.pop()


def main() -> int:
    from config import publiclog, readonly
    from config.timezone import fmt_datetime, now_ist
    from monitor import policy, state
    from monitor.worker import require_worker_backend
    from notifications import email

    publiclog.protect()
    require_worker_backend(in_actions=True)
    with readonly.read_only():
        monitors = state.load_monitors()
        said = Counter(m.status.value for m in monitors)
        print(f"[mail] monitors stored: {len(monitors)} ({', '.join(f'{k} {n}' for k, n in sorted(said.items()))})")
        try:
            to = owner_address(monitors, policy.worker_resolver(state.backend_name()))
        except (Refused, policy.IdentityUnavailable) as exc:
            print(f"::error::nothing sent: {exc}")
            return 1
    same = to == email.credentials()[0].strip().lower()
    print(f"[mail] one recipient, the owner's own account ({'also' if same else 'not'} the sending address)")
    if os.environ.get("CONFIRM") != "SEND":
        print("[mail] not confirmed: nothing sent")
        return 0
    at = f"{fmt_datetime(now_ist())} IST"
    try:
        email.send_email(to, SUBJECT, f"<p><b>{escape(SUBJECT)}</b></p><p>{escape(SAYS)}</p><p>Sent {escape(at)}.</p>",
                         f"{SUBJECT}\n\n{SAYS}\n\nSent {at}.\n",
                         before_submit=lambda: print("[mail] logged in to Gmail; message generated, handing it over"))
    except email.DeliveryUncertain:
        print("::error::Gmail's answer was lost: the mail may or may not have been taken. Look in the inbox before sending again")
        return 1
    except email.NotificationError as exc:
        print(f"::error::not sent: {exc}")
        return 1
    print(f"::notice::accepted by Gmail (250) at {at}. Only the inbox can say that it arrived")
    return 0


if __name__ == "__main__":
    sys.exit(main())
