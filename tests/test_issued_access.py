"""The key BookMyShow may issue: sent to BookMyShow's site only, never printed,
and never a change of who is asking."""

from __future__ import annotations

import pytest
import requests

from platforms import http

#: The real one: the suite replaces it in every test. ``sent`` is the wire here.
build_session = http.build_session


@pytest.fixture
def sent(monkeypatch):
    seen = []

    def send(self, method, url, **kwargs):
        # What requests puts on the wire: the session's headers under the call's.
        seen.append(self.prepare_request(requests.Request(method, url, headers=kwargs.get("headers"))))
        answer = requests.Response()
        answer.status_code, answer._content = 200, b"{}"
        return answer
    monkeypatch.setattr(requests.Session, "request", send)
    return seen


def test_without_a_key_the_request_is_as_before(sent, monkeypatch):
    monkeypatch.delenv(http.ACCESS_SECRET, raising=False)
    build_session().get("https://in.bookmyshow.com/x", headers={"Accept": "a"})
    assert sent[0].headers["User-Agent"] == http.USER_AGENT and "X-Partner-Key" not in sent[0].headers


def test_the_key_goes_to_bookmyshow_and_nowhere_else(sent, monkeypatch, capsys):
    monkeypatch.setenv(http.ACCESS_SECRET, "X-Partner-Key: Bearer s3cr3t:with colon")
    session = build_session()
    for url in ("https://in.bookmyshow.com/x", "http://in.bookmyshow.com/x", "https://in.bookmyshow.com.evil.test/x",
                "https://in.bookmyshow.com@evil.test/x", "https://support.bookmyshow.com/x"):
        session.get(url, headers={"Accept": "a"})
    assert [r.headers.get("X-Partner-Key") for r in sent] == ["Bearer s3cr3t:with colon", None, None, None, None]
    assert {r.headers["User-Agent"] for r in sent} == {http.USER_AGENT}
    assert "s3cr3t" not in capsys.readouterr().out


@pytest.mark.parametrize("raw", ["s3cr3t", ": s3cr3t", "X-Key:", "X Key: s3cr3t", "X-Key: s3\ncr3t",
                                 "User-Agent: Mozilla s3cr3t", "Cookie: s3cr3t", "Sec-CH-UA: s3cr3t"])
def test_what_is_not_a_key_is_not_sent_and_not_printed(raw, monkeypatch, capsys):
    monkeypatch.setenv(http.ACCESS_SECRET, raw)
    assert http.issued_access() == {}
    out = capsys.readouterr().out
    assert "is not used" in out and "s3cr3t" not in out and "cr3t" not in out
