"""What proves a release from outside: the website's fingerprint, and one mail
that says it is a test. Neither asks BookMyShow anything."""

from __future__ import annotations

import subprocess
import sys

import pytest

from config import revision
from monitor import policy, state
from notifications import email
from tests.smtp_protocol import install_smtp
from tools import mail_diagnostic


# ── the fingerprint ───────────────────────────────────────────────────────
def test_the_login_page_names_the_code_that_draws_it():
    from ui import login

    assert len(revision.CODE) == 12 and f'data-code="{revision.CODE}"' in login._topbar()
    said = subprocess.run([sys.executable, "-m", "config.revision"], cwd=revision.ROOT, capture_output=True, text=True)
    assert said.stdout.strip() == revision.CODE


def test_any_change_of_the_code_changes_it_and_data_does_not(tmp_path):
    tmp_path = tmp_path / "checkout"
    for part in ("ui", "monitor", "data"):
        (tmp_path / part).mkdir(parents=True)
        (tmp_path / part / "a.py").write_bytes(b"x = 1\n")
    for part in revision.PARTS:
        if part.endswith(".py"):
            (tmp_path / part).write_bytes(b"")
    before = revision.fingerprint(tmp_path)
    (tmp_path / "data" / "a.py").write_bytes(b"x = 2\n")
    (tmp_path / "ui" / "a.py").write_bytes(b"x = 1\r\n")                    # a checkout on Windows
    assert revision.fingerprint(tmp_path) == before
    (tmp_path / "monitor" / "a.py").write_bytes(b"x = 2\n")
    assert revision.fingerprint(tmp_path) != before


# ── the mail ──────────────────────────────────────────────────────────────
ADMIN = policy.OwnerIdentity("owner@example.com", True, admin=True)
MEMBER = policy.OwnerIdentity("member@example.com", True)


@pytest.fixture
def mail(make_monitor, monkeypatch):
    smtp = install_smtp(monkeypatch, "confirmed")
    monkeypatch.setattr("monitor.worker.require_worker_backend", lambda **_k: "firestore")

    def run(accounts, confirm="SEND"):
        monkeypatch.setattr(state, "load_monitors", lambda: [make_monitor(owner_uid=uid) for uid in accounts])
        monkeypatch.setattr(policy, "worker_resolver", lambda _b: lambda uids: {u: accounts[u] for u in uids})
        monkeypatch.setenv("CONFIRM", confirm)
        return mail_diagnostic.main(), smtp
    return run


def test_one_mail_goes_to_the_owner_and_says_that_it_is_a_test(mail, capsys):
    code, smtp = mail({"a": ADMIN, "b": MEMBER})
    assert code == 0 and smtp.accepted == 1 and smtp.commands.count("RCPT") == 1
    assert b"To: owner@example.com" in smtp.message
    import email as mime
    from email import policy as rules

    message = mime.message_from_bytes(smtp.message, policy=rules.default)
    assert message["Subject"] == "TicketRadar — Notification System Diagnostic"
    body = message.get_body(("plain",)).get_content()
    assert "not a ticket alert" in body and "Avengers" not in body
    out = capsys.readouterr().out
    assert "accepted by Gmail (250)" in out and "owner@example.com" not in out


@pytest.mark.parametrize("accounts", [
    {"b": MEMBER}, {}, {"a": ADMIN, "c": policy.OwnerIdentity("second@example.com", True, admin=True)},
    {"a": policy.OwnerIdentity("owner@example.com", False, admin=True)}])
def test_without_exactly_one_owner_nothing_is_sent(mail, accounts):
    code, smtp = mail(accounts)
    assert code == 1 and smtp.connections == 0


def test_unconfirmed_nothing_is_sent(mail):
    code, smtp = mail({"a": ADMIN}, confirm="send")
    assert code == 0 and smtp.connections == 0


@pytest.mark.parametrize("trouble, words", [("final_reply_lost", "may or may not"), ("auth_reject", "not sent")])
def test_it_never_claims_more_than_gmail_said(mail, monkeypatch, capsys, trouble, words):
    install = mail.__closure__                                             # the scripted server of this test
    smtp = next(c.cell_contents for c in install if hasattr(c.cell_contents, "outcome"))
    smtp.outcome = trouble
    assert mail({"a": ADMIN})[0] == 1
    out = capsys.readouterr().out
    assert words in out and "accepted by Gmail" not in out
    assert email.SMTP_HOST == "smtp.gmail.com"
