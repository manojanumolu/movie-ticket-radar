"""Any order of answers, restarts and store failures: what must always hold.

The real adapter behind the real shared gate, several processes in turn on one
shared record, against a site that answers anything. No request leaves the
test, and nothing of it follows the other tests' scenarios."""

from __future__ import annotations

import os
import random
from datetime import timedelta

import pytest
import requests

from monitor import allowance, ratelimit
from monitor.state import worker_store
from platforms import request_gate as rg
from platforms.base import PlatformBlocked, PlatformError, PlatformRateLimited
from platforms.bookmyshow import BookMyShowProvider
from tests.conftest import QUICKBOOK_HYD, FakeResponse, build_payload
from tests.test_event_reads import DAY, NAMES, film, show

GOOD = build_payload([show()], bookable_dates=(DAY,), closed_dates=())
CHALLENGE = "<html><head><title>Just a moment...</title></head></html>"
#: kind -> (how often, how it is answered)
ANSWERS = {
    "good": 60, "empty": 6, "404": 3, "500": 5, "cut": 3, "shape": 3, "timeout": 5, "302": 2, "page": 2,
    "429": 4, "429 long": 1, "503 wait": 1, "403": .5, "401": .2, "challenge": .4, "json challenge": .3}
REFUSED = {"403", "401", "challenge", "json challenge"}


class Site:
    def __init__(self, draw, clock, answers):
        self.draw, self.clock, self.answers, self.log = draw, clock, answers, []

    def get(self, url, headers=None, params=None, timeout=None):
        kind = self.draw.choices(list(self.answers), list(self.answers.values()))[0]
        self.log.append((self.clock(), kind))
        listing = "eventCode" not in (params or {})
        if kind == "timeout":
            raise requests.Timeout("synthetic")
        if kind in ("good", "empty"):
            return FakeResponse(200, QUICKBOOK_HYD if listing else GOOD if kind == "good" else build_payload(
                [], bookable_dates=(DAY,), closed_dates=()))
        status, payload, text, extra = {
            "404": (404, None, "", {}), "500": (500, None, "", {}), "cut": (200, None, "{cut", {}),
            "shape": (200, {"data": []}, "", {}), "302": (302, None, "", {"Location": "https://elsewhere.example/"}),
            "page": (200, None, "<html><body>hello</body></html>", {}), "429": (429, None, "", {}),
            "429 long": (429, None, "", {"Retry-After": "14400"}), "503 wait": (503, None, "", {"Retry-After": "900"}),
            "403": (403, None, "", {}), "401": (401, None, "", {}), "challenge": (200, None, CHALLENGE, {}),
            "json challenge": (200, {"captcha": "x"}, "", {})}[kind]
        answer = FakeResponse(status, payload, **({"text": text} if text else {}))
        answer.headers = extra
        return answer


@pytest.mark.parametrize("seed", range(int(os.environ.get("FUZZ", "40"))))
def test_whatever_comes(seed, at, monkeypatch, tmp_path):
    # Every other run is in a hurry and meets few troubles: the limits are what is tried.
    hurried, draw, now = seed % 2 == 1, random.Random(seed), [at]
    gates: list[ratelimit.SharedGate] = []

    def clock():
        return gates[-1].now() if gates else now[0]
    site = Site(draw, clock, {"good": 95, "500": 4, "timeout": 1} if hurried else ANSWERS)
    cls, broken = type(worker_store()), [0]
    real_update, real_read = cls.update_worker_doc, cls.load_worker_doc_strict

    def flaky(real):
        def call(self, *args):
            if broken[0] > 0:
                broken[0] -= 1
                raise OSError("synthetic: the store does not answer")
            return real(self, *args)
        return call
    monkeypatch.setattr(cls, "update_worker_doc", flaky(real_update))
    monkeypatch.setattr(cls, "load_worker_doc_strict", flaky(real_read))
    # Without the runner's own plan the shared count stands alone. (Unset, that
    # is: "off" makes conftest leave the count out.)
    if seed % 4 > 1:
        monkeypatch.delenv(allowance.LEDGER_ENV)
    else:
        monkeypatch.setenv(allowance.LEDGER_ENV, str(tmp_path / "plan.json"))
    monkeypatch.setenv(ratelimit.SPOOL_ENV, str(tmp_path / "spool"))

    def process():
        now[0] = clock()
        ratelimit.reset_memory()
        gate = ratelimit.SharedGate(clock=lambda: now[0], owner=f"p{len(gates)}", virtual_sleep=True)
        gates.append(gate)
        rg.set_request_gate(gate)
    process()
    provider = BookMyShowProvider(session=site, sleeper=lambda s: None)
    for _ in range(120):
        now[0] += timedelta(seconds=draw.choice([1, 5, 30, 120] if hurried else [5, 30, 60, 300, 1800, 7200]))
        if draw.random() < .1:
            process()
        if draw.random() < .15:
            broken[0] = draw.randrange(1, 6)
        before = len(site.log)
        try:
            if draw.random() < .2:
                assert provider.list_movies("hyderabad") or site.log[-1][1] == "empty"
            else:
                got = provider.fetch(film(NAMES[:2]), [DAY])
                kinds = [k for _, k in site.log[before:]]
                # Tickets only out of a listing that has them, and every read that failed is named.
                assert bool(got.showtimes) == ("good" in kinds)
                assert len(got.failures) + len(got.missing) + kinds.count("good") + kinds.count("empty") >= 3, kinds
                assert not got.failures or "good" in kinds or "empty" in kinds or "404" in kinds
        except (PlatformBlocked, PlatformRateLimited, PlatformError):
            pass
        broken[0] = 0
    sent = [t for t, _ in site.log]
    for window, limit in allowance.LIMITS:
        assert all(b - a >= window for a, b in zip(sent, sent[limit:])), (window, limit)
    assert not hurried or len(sent) > 60
    stop = next((n for n, (_, kind) in enumerate(site.log) if kind in REFUSED), None)
    assert stop is None or len(site.log) == stop + 1, "asked again after a refusal"
    for n, (t, kind) in enumerate(site.log[:-1]):
        wait = {"429 long": 14400, "503 wait": 900, "429": 60}.get(kind)
        assert wait is None or sent[n + 1] - t >= timedelta(seconds=wait), kind
    if stop is not None:
        broken[0] = 0
        process()
        now[0] += timedelta(days=400)
        with pytest.raises(PlatformRateLimited) as held:
            provider.list_movies("hyderabad")
        assert held.value.refused and len(site.log) == stop + 1
