"""History is read only on the pages that show it (Home's rail, History).

On Firestore a history read is a query over every one of the account's
history records, sorted to keep 50; Showtime Explorer, My Monitors and
Settings never show history, so they must not pay for it. Driven through the
real app with Streamlit's AppTest.
"""

from __future__ import annotations

import pytest

from monitor import state as state_mod
from tests.test_app import run, text

AppTest = pytest.importorskip("streamlit.testing.v1").AppTest


@pytest.fixture
def history_reads(monkeypatch):
    calls: list[str] = []
    real = state_mod.READERS["history"]

    def counted(store):
        calls.append("history")
        return real(store)
    monkeypatch.setitem(state_mod.READERS, "history", counted)
    real_load = state_mod.load_history

    def direct():
        calls.append("history")
        return real_load()
    monkeypatch.setattr(state_mod, "load_history", direct)
    return calls


@pytest.mark.parametrize("page", ["Home", "Showtime Explorer", "My Monitors", "Settings", "Engine Control"])
def test_pages_without_history_do_not_read_it(history_reads, page):
    app = run(page)
    assert not app.exception
    assert history_reads == []


@pytest.mark.parametrize("page", ["History"])
def test_pages_with_history_still_read_it(history_reads, page):
    app = run(page)
    assert not app.exception
    assert len(history_reads) == 1                       # once, not twice


def test_history_still_renders_in_order_on_the_history_page(make_monitor):
    from datetime import timedelta

    from config.timezone import now_ist

    monitor = make_monitor()
    state_mod.upsert_monitor(monitor, mirror=False)
    state_mod.record_history(monitor, "STOPPED", "stopped", mirror=False, at=now_ist() - timedelta(hours=2))
    state_mod.record_history(monitor, "EXPIRED", "expired", mirror=False, at=now_ist() - timedelta(hours=1))
    app = run("History")
    assert not app.exception
    page = text(app)
    assert "Monitoring stopped" in page and "Monitoring ended" in page
    assert page.index("Monitoring ended") < page.index("Monitoring stopped")     # newest first, as before


def test_navigating_from_a_page_without_history_to_history_reads_it(history_reads):
    app = run("My Monitors")
    assert history_reads == []
    app.session_state["page"] = "History"
    app.run()
    assert not app.exception and len(history_reads) == 1
