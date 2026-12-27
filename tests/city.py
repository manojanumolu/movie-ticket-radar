"""A synthetic BookMyShow that sells one real city programme: the 45 films,
68 events and 4,388 shows Hyderabad had on 27 Nov 2026, as the last complete
sync (catalogue-sync run #229) stored them. It answers the adapter's own two
requests in BookMyShow's shape. Not a test module; nothing leaves the process.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime
from pathlib import Path

from tests.conftest import FakeResponse, build_payload, build_quickbook

FIXTURE = Path(__file__).parent / "fixtures" / "city_catalogue_2026-11-27.json"
#: What is on sale, counted from the fixture itself.
FILMS, EVENTS, READS, SHOWS = 45, 68, 183, 4388


def load() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


class Site:
    """The session given to the real ``BookMyShowProvider``."""

    def __init__(self, data: dict | None = None):
        self.data = data or load()
        self.at = datetime.fromisoformat(self.data["at"])
        self.events = {e["code"]: (film, e) for film in self.data["films"] for e in film["events"]}
        self.asked: list[tuple[str, str]] = []           # (event, date) of every showtime request
        self.listings = 0
        #: ``answer(event, date, how often it was asked) -> response | exception | None``
        self.answer = lambda event, date, nth: None
        self._times: Counter = Counter()

    # -- what is true, for a test to compare with -------------------------------
    def required(self, day: str = "") -> set[tuple[str, str]]:
        """Every event on its film's first three dates on sale."""
        out = set()
        for film in self.data["films"]:
            window = sorted({d for e in film["events"] for d in e["dates"] if d >= day})[:3]
            for e in film["events"]:
                out |= {(e["code"], d) for d in e["dates"] if d in window}
        return out

    def shows(self, film: dict) -> set[tuple]:
        """(venue, date, time, screen or event format, session, event) of every show."""
        return {(s[0], s[1], s[2], self.data["formats"][s[4]], s[5], e["code"]) for e in film["events"] for s in e["shows"]}

    # -- the answers --------------------------------------------------------------
    def get(self, url, headers=None, params=None, timeout=None):
        params = params or {}
        if params.get("cmd") == "QUICKBOOK":
            self.listings += 1
            return FakeResponse(200, build_quickbook([
                {"title": f["title"], "url": f["url"], "group": f"EG{n:08d}", "children": [
                    {"code": e["code"], "language": f["language"], "dimension": e["format"]} for e in f["events"]]}
                for n, f in enumerate(self.data["films"])]))
        event, date = params["eventCode"], params["dateCode"]
        self.asked.append((event, date))
        self._times[(event, date)] += 1
        other = self.answer(event, date, self._times[(event, date)])
        if isinstance(other, BaseException):
            raise other
        if other is not None:
            return other
        if event not in self.events:
            return FakeResponse(404)
        film, sold = self.events[event]
        day = date if date in sold["dates"] else min(sold["dates"], default="")
        payload = build_payload([self._show(film, s) for s in sold["shows"] if s[1] == day],
                                bookable_dates=tuple(sold["dates"]), closed_dates=())
        for card in payload["data"]["showtimeWidgets"][1]["data"][0]["data"]:
            prices = film["prices"].get(card["additionalData"]["venueCode"]) or [["GOLD", "200.00"]]
            for show in card["showtimes"]:
                sold_out = show["additionalData"]["availStatus"] == "0"
                show["additionalData"]["categories"] = [
                    {"priceDesc": name, "curPrice": price, "availStatus": "0" if sold_out else "3"} for name, price in prices]
        return FakeResponse(200, payload)

    def _show(self, film: dict, s: list) -> dict:
        name, area = self.data["venues"][s[0]]
        return {"venue_code": s[0], "venue_name": name, "area": area, "time": s[3], "time_code": s[2], "date": s[1],
                "fmt": self.data["formats"][s[4]], "status": "0" if s[6] else "3", "session_id": s[5]}
