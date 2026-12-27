"""A poster is a picture on BookMyShow's public image servers, loaded by the
reader's own browser as in the original app, whether live checks are on or
off. No other address is ever handed out, and the app itself loads none."""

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


def test_only_bookmyshow_s_own_pictures_are_given_out(approved):
    assert access.image_url(POSTER) == POSTER
    assert not any(map(access.image_url, EVIL))


@pytest.mark.parametrize("draw", ["poster_tile", "selected_movie_card", "thumb", "email"])
def test_every_card_and_mail_shows_the_poster_and_nothing_from_elsewhere(approved, monkeypatch, make_monitor, draw):
    seen = []
    monkeypatch.setattr(C, "html", seen.append)
    assert "evil" not in C.thumb(EVIL[1]) and "<img" not in C.thumb(EVIL[1])      # the drawn placeholder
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
    assert POSTER in html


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


def test_the_explorer_uses_the_same_rule():
    from explorer import source

    assert source.image_url is access.image_url
    text = (ROOT / "explorer/source.py").read_text(encoding="utf-8")
    assert len(re.findall(r"poster_url=", text)) == text.count("poster_url=image_url(poster)") == 2
