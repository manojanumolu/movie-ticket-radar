"""Posters lie on BookMyShow's own servers, so loading one is a request to
BookMyShow, sent by every visitor's browser and every mail program. While
access is not approved nobody is given an address to load."""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path

import pytest

from monitor.models import now_ist
from platforms import access
from ui import components as C

ROOT = Path(__file__).resolve().parent.parent
POSTER = "https://in.bmscdn.com/events/moviecard/x.jpg"
EVIL = ("http://in.bmscdn.com/x.jpg", "https://evil.example/x.jpg", "javascript:alert(1)", "",
        "https://in.bmscdn.com.evil.example/x.jpg", "https://in.bmscdn.com@evil.example/x.jpg", None, "https://[")


@pytest.fixture(params=[False, True], ids=["access off", "access on"])
def approved(request, monkeypatch):
    monkeypatch.setattr(access, "BOOKMYSHOW_APPROVED", request.param)
    return request.param


def test_a_poster_is_given_out_only_while_access_is_approved(approved):
    assert access.image_url(POSTER) == (POSTER if approved else "")
    assert not any(map(access.image_url, EVIL))


@pytest.mark.parametrize("draw", ["poster_tile", "selected_movie_card", "thumb", "email"])
def test_every_card_and_mail_shows_its_placeholder_instead(approved, monkeypatch, make_monitor, draw):
    seen = []
    monkeypatch.setattr(C, "html", seen.append)
    if draw == "thumb":
        seen.append(C.thumb(POSTER))
    elif draw == "selected_movie_card":
        C.selected_movie_card("Synthetic Film", "English · 2D", POSTER)
    elif draw == "poster_tile":
        C.poster_tile("Synthetic Film", "English · 2D", False, POSTER)
    else:
        from notifications import email

        monitor = make_monitor()
        monitor.movie = replace(monitor.movie, poster_url=POSTER)
        seen.append(email._html(eyebrow="TICKETS ARE LIVE", title="t", lede="l", venue="v", fmt="2D", city="c", date_label="d",
                                times=["9:30 AM"], detected=now_ist(), booking_url="", monitor=monitor))
    html = "".join(seen)
    assert html and (POSTER in html) == approved and ("bmscdn" in html) == approved


def test_no_page_writes_an_image_address_of_its_own():
    """Every ``<img>`` in the code: this repository's own file, or a poster
    that went through ``access.image_url``."""
    found = []
    for path in [p for d in ("ui", "explorer", "notifications", "auth") for p in (ROOT / d).rglob("*.py")] + [
            ROOT / "app.py"]:
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"<img|st\.image\(|st\.logo\(|url\([\"']?https?:", line) and not re.search(
                    r"static_url\(|brand_url\(|BLANK|``|data:image", line):
                found.append((path.relative_to(ROOT).as_posix(), line.strip()[:40]))
    assert sorted(p for p, _ in found) == ["notifications/email.py", "ui/components.py"], found
    for name in ("notifications/email.py", "ui/components.py"):
        assert (ROOT / name).read_text(encoding="utf-8").count("access.image_url(") == 1


def test_the_explorer_hands_no_poster_on_either(approved, monkeypatch):
    from explorer import source

    assert source.image_url is access.image_url
    text = (ROOT / "explorer/source.py").read_text(encoding="utf-8")
    assert len(re.findall(r"poster_url=", text)) == text.count("poster_url=image_url(poster)") == 2
