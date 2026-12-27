"""The pages say what is known, as of now (owner-reported defects A, B, C, G).

A  a one-theatre monitor never says it still watches "your other theatres"
B  no countdown to a check that falls after the monitor's own end
C  how much of the catalogue is out of date is counted when the page is
   drawn, not when the last sync ran
G  a theatre whose formats, or whose listing, has not been read is not
   called "Coming soon" or "Not listed"

plus the expected pace, the administrator's diagnostics and the paged list of
finished monitors. Synthetic data only.
"""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import timedelta

import pytest

from config.timezone import now_ist, to_iso
from explorer import snapshot as snap
from monitor import catalogue, reads, refresh
from monitor.models import Availability, MonitorStatus, TheatreTarget
from monitor.state import MonitorState, TargetState
from tests.conftest import APP_SCRIPT
from tests.test_app import section
from ui import catalogue_health as H, components as C, detail, flow

AppTest = pytest.importorskip("streamlit.testing.v1").AppTest

ALLU = TheatreTarget("ALUC", "Allu Cinemas", "Kokapet", "Dolby Cinema")
ALLU_4K = replace(ALLU, fmt="Laser 4K")
AMB = TheatreTarget("AMBH", "AMB Cinemas", "Gachibowli", "HDR By Barco")
PCX = TheatreTarget("PRHN", "Prasads", "Khairtabad", "PCX")


def state(at, live=(), ago=1):
    ms = MonitorState()
    ms.last_check_at = ms.last_success_at = at - timedelta(minutes=ago)
    ms.check_count = ms.success_count = 3
    ms.targets = {t.key: TargetState(availability=Availability.AVAILABLE) for t in live}
    return ms


# ── A ─────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("targets,live,said", [
    ([ALLU], [ALLU], "Still checking for new showtimes"),
    ([ALLU, ALLU_4K], [ALLU], "Still watching your other format"),
    ([ALLU, AMB], [ALLU], "Still watching your other theatre"),
    ([ALLU, AMB, PCX], [ALLU], "Still watching your other theatres"),
    ([ALLU, AMB], [ALLU, AMB], "Still checking for new showtimes"),
])
def test_what_goes_on_after_tickets_are_found(make_monitor, at, targets, live, said):
    m = make_monitor(targets=targets)
    assert C.still_watching(m, state(at, live)) == said


# ── B ─────────────────────────────────────────────────────────────────────
def test_no_countdown_past_the_monitors_end(make_monitor, at):
    m = make_monitor(interval=10, until=at + timedelta(minutes=30))
    assert C.next_check_text(m, state(at), at)[1] == "mono"                       # due in 9: before the end
    m.monitor_until = at + timedelta(minutes=5)
    assert C.next_check_text(m, state(at), at) == ("none — it ends first", "soft")
    m.monitor_until = at + timedelta(minutes=9)                                   # due exactly at the end
    assert C.next_check_text(m, state(at), at)[0].startswith("none")
    assert "NEXT SCAN" not in detail.markup(m, state(at), at=at)


# ── C ─────────────────────────────────────────────────────────────────────
def film(code, hours, *, sync_message="", dates=("20260926",)):
    movie = catalogue.MovieRef(platform="bookmyshow", event_code=code, title=code, region_code="HYD",
                               region_slug="hyderabad", language="Telugu")
    entry = {"movie": movie.__dict__, "venues": [], "listings": {}}
    rec = None
    if hours is not None:
        read = to_iso(now_ist() - timedelta(hours=hours))
        entry["resolved_at"] = read
        rec = refresh.blank(movie)
        rec["read_at"] = read
        rec["events"][code] = {"at": read, "dates": list(dates), "closed": []}
        rec["parts"] = {f"{code}|{d}": {"read_at": read} for d in dates}
    return movie, entry, rec


def seed(*films, status="PARTIAL", message="", **sync):
    data = {"movies": [e for _, e, _ in films], "updated_at": to_iso(now_ist()),
            "sync": {"hyderabad": {"status": status, "message": message, "at": to_iso(now_ist()),
                                   "movie_count": len(films), **sync}}}
    catalogue.save_catalogue(data, mirror=False)
    snap.save({"version": 1, "movies": {m.id: r for m, _, r in films if r}}, at=now_ist())


STORED = "1 movie(s) have details older than 30 h or none yet; they are refreshed a few per sync."


def test_ageing_is_counted_when_the_page_is_drawn(monkeypatch):
    films = [film("ET1", 2), film("ET2", 29), film("ET3", 40), film("ET4", None)]
    data = {"movies": {m.id: r for m, _, r in films if r}}
    entries, now = [e for _, e, _ in films], now_ist()
    known = H.measure(entries, data, now)
    assert (known.films, known.current, known.overdue, known.never) == (4, 2, 1, 1)
    later = H.measure(entries, data, now + timedelta(hours=2))
    assert (later.current, later.overdue) == (1, 2)                                # nothing synced: it still aged


def test_the_banner_replaces_the_stored_count_and_keeps_why_the_sync_stopped():
    stopped = "BookMyShow rate-limited the refresh (HTTP 429); it stopped early and skipped 3 movie refresh(es)."
    sync = {"status": catalogue.SyncStatus.PARTIAL, "message": f"{stopped} {STORED}"}
    status, said = H.banner(sync, H.Health(films=10, never=2, overdue=5))
    assert status == "PARTIAL" and stopped in said and "older than" not in said
    assert "5 films last read" in said and "2 films not read yet" in said and "3 films up to date" in said
    assert H.banner({"status": catalogue.SyncStatus.PARTIAL, "message": STORED}, H.Health(films=3)) == ("OK", "")
    ok = {"status": catalogue.SyncStatus.OK, "message": ""}
    assert H.banner(ok, H.Health(films=3, overdue=1))[0] == "PARTIAL"
    assert H.banner({"status": catalogue.SyncStatus.BLOCKED, "message": "no"}, H.Health(films=3, overdue=1)) \
        == ("BLOCKED", "no")


@pytest.mark.parametrize("damage", [{}, {"movies": {"bookmyshow:ET1": {"parts": {}, "events": 3}}},
                                    {"movies": {"bookmyshow:ET1": {"parts": {"x": 1}, "events": {"y": 2}}}}])
def test_a_damaged_record_is_counted_as_unknown(damage):
    assert H.measure([film("ET1", 2)[1]], damage, now_ist()).films == 1


def app(**session):
    page = AppTest.from_file(APP_SCRIPT, default_timeout=60)
    for k, v in session.items():
        page.session_state[k] = v
    page.run()
    assert not page.exception, [str(e) for e in page.exception]
    return page


def text(page):
    return " ".join(m.value for m in page.markdown if "<style>" not in m.value[:400])


def test_the_movie_step_shows_the_live_count():
    seed(film("ET1", 2), film("ET2", 40), film("ET3", 40), message=STORED)
    body = text(app(page="Home", step=2, furthest=2, location="hyderabad"))
    assert "2 films last read more than 30 hours ago" in body and "1 movie(s) have" not in body


# ── G ─────────────────────────────────────────────────────────────────────
def test_unread_listings_are_not_called_coming_soon():
    movie, entry, rec = film("ET1", 2)
    other, other_entry, other_rec = film("ET2", 2)
    other_entry["venues"] = [{"code": "ALUC", "name": "Allu Cinemas", "area": "Kokapet", "formats": ["2D"]}]
    entry["detail_incomplete"] = True
    seed((movie, entry, rec), (other, other_entry, other_rec))
    page = app(page="Home", step=3, furthest=3, location="hyderabad", movie_id=movie.id)
    body = text(page)
    assert C.UNCONFIRMED in body and "may already be on sale here" in body
    assert 'tr-badge soon">Coming soon' not in body
    assert "haven't been read lately" in " ".join(c.value for c in page.caption)
    entry.pop("detail_incomplete")
    seed((movie, entry, rec), (other, other_entry, other_rec))
    assert 'tr-badge soon">Coming soon' in text(app(page="Home", step=3, furthest=3, location="hyderabad", movie_id=movie.id))


def test_a_listed_theatre_with_unread_formats_is_not_called_unlisted():
    movie, entry, rec = film("ET1", 2)
    entry["venues"] = [{"code": "ALUC", "name": "Allu Cinemas", "area": "Kokapet", "formats": []}]
    entry["listings"] = {"20260926": {"ALUC": []}}
    seed((movie, entry, rec))
    body = text(app(page="Home", step=4, furthest=4, location="hyderabad", movie_id=movie.id, theatres=["ALUC"]))
    assert "Formats not read yet" in body and "listed here, but its formats" in body
    assert 'tr-badge soon">Coming soon' not in body and "Not listed for this movie" not in body


@pytest.mark.parametrize("entry,dates,unread", [
    (None, [], True), ({"resolved_at": "OLD"}, [], True), ({"resolved_at": "x"}, [], False), ({"resolved_at": "x", "detail_incomplete": True}, [], True),
    ({"resolved_at": "x", "pending_dates": ["20260927"]}, ["20260926"], False),
    ({"resolved_at": "x", "pending_dates": ["20260927"]}, ["20260927"], True),
    ({"resolved_at": "x", "pending_dates": ["20260927"]}, [], True),
])
def test_part_unread(entry, dates, unread):
    if entry:
        hours = 31 if entry["resolved_at"] == "OLD" else 1       # older than the Explorer offers
        entry = {**entry, "resolved_at": to_iso(now_ist() - timedelta(hours=hours))}
    assert flow.part_unread(entry, dates) is unread


# ── pace ──────────────────────────────────────────────────────────────────
def test_the_expected_pace_is_said_only_when_it_is_slower(make_monitor, at):
    m = make_monitor(interval=5, until=at + timedelta(days=1), targets=[ALLU])
    m = replace(m, movie=replace(m.movie, variants=()), date_codes=["20260926"])
    others = [replace(m, id=f"o{i}", movie=replace(m.movie, event_code=f"ET9{i}")) for i in range(8)]
    assert reads.expected_minutes(m, [], at) is None
    assert reads.expected_minutes(m, others[:4], at) is None                       # five films and a city listing: 36 in 30 min
    assert reads.expected_minutes(m, others[:5], at) == 6                          # six: 42 for room of 36
    assert reads.expected_minutes(m, others, at) == 8                              # nine: 60
    assert reads.expected_minutes(m, [m], at) is None                              # itself is not another monitor
    stopped = [replace(o, status=MonitorStatus.STOPPED) for o in others]
    assert reads.expected_minutes(m, stopped, at) is None
    assert "About every 8 min" in detail.markup(m, state(at), at=at, pace=8)
    assert "Expected pace" not in detail.markup(m, state(at), at=at)


def test_how_late_a_show_under_another_listing_can_be_noticed_is_said(make_monitor, at, monkeypatch):
    m = make_monitor(interval=5, until=at + timedelta(days=1), targets=[ALLU])
    m = replace(m, movie=replace(m.movie, variants=()), date_codes=["20260926"])
    many = replace(m, movie=replace(m.movie, variants=tuple((f"ET{i}", f"{n} 3D") for i, n in enumerate(
        ("4DX", "IMAX", "Dolby Cinema", "EPIQ", "ICE", "Barco")))))
    films = [replace(many, id=f"o{i}", movie=replace(many.movie, event_code=f"ET9{i}", variants=tuple(
        (f"ET9{i}{k}", name) for k, (_, name) in enumerate(many.movie.variants)))) for i in range(5)]
    assert reads.refresh_minutes(m, [], at) == 0                                   # one listing: always read
    assert reads.refresh_minutes(many, [], at) == 10
    assert reads.refresh_minutes(many, films[:1], at) == 30
    assert reads.refresh_minutes(many, films, at) == 90                            # no room: an hour and a half or more
    assert "Read about every 20 min" in detail.markup(many, state(at), at=at, others=20)
    assert "Read about every 90 min or more" in detail.markup(many, state(at), at=at, others=90)
    said = []
    for kind in ("error", "warning", "info"):
        monkeypatch.setattr(flow.st, kind, lambda text, kind=kind: said.append((kind, text)))
    flow.pace_note(5, None, 0, 0)
    assert said == []
    flow.pace_note(5, 8, 0, 90)
    assert [k for k, _ in said] == ["warning", "info"]
    assert "every 8 minutes, not every 5" in said[0][1] and "about every 90 minutes or more" in said[1][1]


def test_a_monitor_no_run_could_ever_check_is_named_as_one(make_monitor, at):
    m = make_monitor(interval=5, until=at + timedelta(days=1), targets=[ALLU])
    m = replace(m, movie=replace(m.movie, variants=()), date_codes=[f"202609{d:02d}" for d in range(1, 19)])
    assert reads.too_large(m) == 0                                                 # 18 of 18
    m = replace(m, date_codes=[*m.date_codes, "20260919"])
    assert reads.too_large(m) == 19
    page = detail.markup(m, state(at), at=at, pace=30, too_large=19)
    assert "Cannot be checked" in page and "needs 19 BookMyShow requests" in page and "Expected pace" not in page


# ── diagnostics ───────────────────────────────────────────────────────────
def test_a_finished_batch_is_not_a_full_catalogue():
    rows = dict(H.diagnostics({"outcome": "complete", "requests_planned": 12, "requests_sent": 9,
                               "requests_answered": 8, "requests_reserved": 6},
                              H.Health(films=40, never=9, overdue=20, parts=100, unread=30, expired=20)))
    assert rows["Last batch"] == "Finished what it planned" and rows["Films up to date now"] == "11 of 40"
    assert rows["Requests planned / sent / answered"] == "12 / 9 / 8" and rows["Planned but not sent"] == "3"
    assert rows["Date pages not too old to show"] == "50 of 100" and rows["Kept for or used by monitors"] == "6"
    assert "not recorded" in dict(H.diagnostics({}, H.Health()))["Requests planned / sent / answered"]


# ── finished monitors ─────────────────────────────────────────────────────
def test_finished_monitors_are_drawn_ten_at_a_time(make_monitor):
    from monitor.state import save_monitors

    done = []
    for i in range(23):
        m = make_monitor()
        m = replace(m, id=f"f{i:02d}")
        m.stop()
        done.append(m)
    save_monitors(done, mirror=False)
    page = app(page="My Monitors")

    def cards():
        return len([b for b in page.button if re.match("m_del_", b.key or "")])

    assert section(text(page), "Finished") == "23" and cards() == 10
    page.button(key="m_more_finished").click().run()
    assert cards() == 20 and page.button(key="m_more_finished").label == "Show 3 more finished"
    page.button(key="m_more_finished").click().run()
    assert cards() == 23 and not [b for b in page.button if b.key == "m_more_finished"]
