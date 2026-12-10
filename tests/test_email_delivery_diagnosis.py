"""Why a send failed, said precisely — and a dropped connection before login
retried once, never anything that could duplicate a message.

Every case drives the real ``smtplib`` protocol against a scripted socket
(``tests/smtp_protocol.py``). No test opens a network connection or sends mail.

Background: the Settings page showed "Could not send mail:
SMTPServerDisconnected". smtplib raises that one exception for three different
Gmail answers — a 421 refusal of the server's address at EHLO, a rejected
login (Gmail answers 535/534 to PLAIN and hangs up, so smtplib's LOGIN
fallback meets a closed socket), and a connection dropped at the greeting.
The message hid which one it was.
"""

import base64
import smtplib

import pytest

from notifications import email as mail
from tests.smtp_protocol import install_smtp

PASSWORD = "fixture-password"


def send():
    mail.send_email("you@example.com", "subject", "<p>html part</p>", "plain part")


def _no_secret_in(text: str) -> None:
    assert PASSWORD not in text
    plain = base64.b64encode(f"\0sender@example.com\0{PASSWORD}".encode()).decode()
    assert plain not in text
    assert base64.b64encode(PASSWORD.encode()).decode() not in text


# ── The four ways "SMTPServerDisconnected" happened, told apart ──────────
@pytest.mark.parametrize(("outcome", "says", "connections"), [
    ("ehlo_421", "Gmail answered EHLO with SMTP 421 4.7.0", 2),
    ("auth_reject_close", "Gmail rejected the login (SMTP 535 5.7.8)", 1),
    ("auth_534_close", "Gmail rejected the login (SMTP 534 5.7.9)", 1),
    ("greeting_close", "Gmail closed the connection while connecting", 2),
])
def test_a_dropped_connection_names_gmails_actual_answer(monkeypatch, capsys, outcome, says, connections):
    smtp = install_smtp(monkeypatch, outcome)
    with pytest.raises(mail.NotificationError) as error:
        send()
    assert type(error.value) is mail.NotificationError          # never DeliveryUncertain: nothing was sent
    assert says in str(error.value)
    assert smtp.connections == connections
    assert smtp.accepted == 0 and "MAIL" not in smtp.commands
    _no_secret_in(str(error.value) + capsys.readouterr().out)


def test_a_421_is_reported_as_an_address_refusal_not_a_password_problem(monkeypatch):
    install_smtp(monkeypatch, "ehlo_421")
    with pytest.raises(mail.NotificationError, match="not a password problem"):
        send()


def test_a_rejected_login_that_stays_connected_is_still_an_auth_failure(monkeypatch):
    smtp = install_smtp(monkeypatch, "auth_reject")
    with pytest.raises(mail.NotificationError, match=r"rejected the login \(SMTP 535 5\.7\.8\)"):
        send()
    assert smtp.connections == 1                                 # a rejected credential is never retried
    assert smtp.commands.count("AUTH") == 2                      # PLAIN, then LOGIN — smtplib's own fallback


def test_a_mechanism_that_succeeds_after_another_was_refused_delivers(monkeypatch):
    """PLAIN refused, LOGIN accepted: the earlier refusal must not be
    reported, and the message goes out."""
    smtp = install_smtp(monkeypatch, "auth_plain_refused")
    send()
    assert smtp.commands.count("AUTH") == 2 and smtp.accepted == 1


def test_534_points_at_creating_an_app_password(monkeypatch):
    install_smtp(monkeypatch, "auth_534_close")
    with pytest.raises(mail.NotificationError, match="app password"):
        send()


def test_a_refused_tcp_connection_names_the_stage(monkeypatch):
    smtp = install_smtp(monkeypatch, "connect_failure")
    with pytest.raises(mail.NotificationError,
                       match="ConnectionRefusedError — the connection failed while connecting"):
        send()
    assert smtp.connections == 2


def test_a_greeting_refusal_reports_gmails_code(monkeypatch):
    def refuse(*_a, **_k):
        raise smtplib.SMTPConnectError(421, b"4.7.0 fixture busy")

    monkeypatch.setenv("GMAIL_ADDRESS", "sender@example.com")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", PASSWORD)
    monkeypatch.setattr(mail, "_DeliverySMTP", refuse)
    monkeypatch.setattr(mail, "_DeliverySTARTTLS", refuse)
    with pytest.raises(mail.NotificationError, match="Gmail answered CONNECT with SMTP 421"):
        send()


def test_the_auth_exchange_is_never_recorded(monkeypatch):
    """The diagnosis keeps the verb of the last command, never its argument —
    AUTH PLAIN carries the credential, base64-encoded, as its argument."""
    smtp = install_smtp(monkeypatch, "auth_reject_close")
    seen = []
    real = mail._DeliverySMTP.putcmd

    def spy(server, cmd, args=""):
        real(server, cmd, args)
        seen.append(server.last_verb)

    monkeypatch.setattr(mail._DeliverySMTP, "putcmd", spy)
    with pytest.raises(mail.NotificationError):
        send()
    assert set(seen) <= {"EHLO", "AUTH", "QUIT", "HELO"}
    assert smtp.connections == 1


# ── The single reconnect: only before any credential was offered ─────────
@pytest.mark.parametrize("first", ["greeting_close", "ehlo_421", "connect_failure"])
def test_a_failure_before_login_is_retried_once_and_delivers_once(monkeypatch, capsys, first):
    smtp = install_smtp(monkeypatch, [first, "confirmed"])
    send()
    assert smtp.connections == 2 and smtp.ports == [465, 587]      # then Gmail's STARTTLS port
    assert smtp.tls_upgrades == 1
    assert smtp.accepted == 1 and smtp.commands.count("BODY") == 1
    assert "Trying port 587 (STARTTLS)" in capsys.readouterr().out


def test_the_reconnect_happens_at_most_once(monkeypatch):
    smtp = install_smtp(monkeypatch, ["greeting_close", "greeting_close", "confirmed"])
    with pytest.raises(mail.NotificationError):
        send()
    assert smtp.connections == 2 and smtp.accepted == 0


def test_the_reconnect_waits_before_connecting_again(monkeypatch):
    waits = []
    monkeypatch.setattr(mail, "_sleep", waits.append)
    install_smtp(monkeypatch, ["greeting_close", "confirmed"])
    send()
    assert waits == [mail.CONNECT_RETRY_PAUSE]


@pytest.mark.parametrize(("outcome", "classification"), [
    ("auth_reject_close", mail.NotificationError),
    ("mail_disconnect", mail.NotificationError),
    ("rcpt_disconnect", mail.NotificationError),
    ("data_disconnect", mail.NotificationError),
    ("body_disconnect", mail.DeliveryUncertain),
    ("final_reply_lost", mail.DeliveryUncertain),
])
def test_nothing_after_login_is_ever_retried_here(monkeypatch, outcome, classification):
    """After AUTH, a retry belongs to the caller (the worker's next check),
    which knows whether the alert is still owed. Retrying here could send a
    message Gmail had already accepted."""
    smtp = install_smtp(monkeypatch, [outcome, "confirmed"])
    with pytest.raises(classification) as error:
        send()
    assert type(error.value) is classification
    assert smtp.connections == 1


def test_mid_session_failures_name_the_stage(monkeypatch):
    install_smtp(monkeypatch, "mail_disconnect")
    with pytest.raises(mail.NotificationError, match="Gmail closed the connection while sending"):
        send()


# ── A confirmed delivery, and only a confirmed delivery, returns ─────────
def test_a_confirmed_delivery_goes_to_the_one_recipient_from_the_configured_sender(monkeypatch, capsys):
    smtp = install_smtp(monkeypatch, "confirmed")
    send()
    assert smtp.connections == 1 and smtp.accepted == 1
    assert b"To: you@example.com" in smtp.message
    assert b"sender@example.com" in smtp.message.split(b"\r\n\r\n")[0]
    assert "[email] sent 'subject' to y***@example.com" in capsys.readouterr().out


@pytest.mark.parametrize("outcome", [
    "ehlo_421", "auth_reject", "auth_reject_close", "greeting_close", "mail_reject", "rcpt_reject",
    "data_reject", "final_reject", "body_disconnect", "final_reply_lost",
])
def test_send_email_never_returns_normally_without_a_250(monkeypatch, capsys, outcome):
    install_smtp(monkeypatch, outcome)
    with pytest.raises(mail.NotificationError):
        send()
    assert "[email] sent" not in capsys.readouterr().out


def test_missing_configuration_never_opens_a_connection(monkeypatch):
    smtp = install_smtp(monkeypatch, "confirmed")
    monkeypatch.delenv("GMAIL_ADDRESS")
    monkeypatch.delenv("GMAIL_APP_PASSWORD")
    monkeypatch.setattr(mail, "credentials", mail.credentials)  # no Streamlit secrets in tests
    with pytest.raises(mail.NotificationError, match="Email is not configured"):
        send()
    assert smtp.connections == 0


@pytest.mark.parametrize("recipient", ["", "a@x.com, b@y.com", "Name <a@x.com>", "a@x.com\r\nBcc: b@y.com"])
def test_an_unusable_recipient_never_opens_a_connection(monkeypatch, recipient):
    smtp = install_smtp(monkeypatch, "confirmed")
    with pytest.raises(mail.NotificationError):
        mail.send_email(recipient, "s", "<p>h</p>", "t")
    assert smtp.connections == 0


# ── The Settings page's test button ──────────────────────────────────────
def test_the_test_button_sends_to_the_accounts_own_address(monkeypatch):
    monkeypatch.setattr(mail, "_TEST_LIMITER", mail.TestEmailLimiter(clock=lambda: 0.0))
    smtp = install_smtp(monkeypatch, "confirmed")
    assert mail.send_account_test_email("uid-1", "me@example.com") == "me@example.com"
    assert smtp.accepted == 1 and b"To: me@example.com" in smtp.message
    assert b"Email is working" in smtp.message


@pytest.mark.parametrize("outcome", ["ehlo_421", "auth_reject_close", "greeting_close"])
def test_the_test_button_raises_the_diagnosis_instead_of_reporting_success(monkeypatch, outcome):
    """app.py flashes "Test email sent" only when this returns; every failure
    raises NotificationError, whose text the page shows."""
    monkeypatch.setattr(mail, "_TEST_LIMITER", mail.TestEmailLimiter(clock=lambda: 0.0))
    install_smtp(monkeypatch, outcome)
    with pytest.raises(mail.NotificationError) as error:
        mail.send_account_test_email("uid-1", "me@example.com")
    assert "SMTP" in str(error.value) or "Gmail closed" in str(error.value)


def test_a_test_button_retry_costs_one_rate_limit_slot(monkeypatch):
    limiter = mail.TestEmailLimiter(clock=lambda: 0.0)
    monkeypatch.setattr(mail, "_TEST_LIMITER", limiter)
    install_smtp(monkeypatch, ["greeting_close", "confirmed"])
    mail.send_account_test_email("uid-1", "me@example.com")
    assert len(limiter._per_uid["uid-1"]) == 1


def test_the_test_button_has_no_recipient_but_the_account(monkeypatch):
    monkeypatch.setattr(mail, "_TEST_LIMITER", mail.TestEmailLimiter(clock=lambda: 0.0))
    smtp = install_smtp(monkeypatch, "confirmed")
    with pytest.raises(mail.NotificationError, match="no usable email"):
        mail.send_account_test_email("uid-1", "")
    assert smtp.connections == 0


# ── Port 587 with STARTTLS ───────────────────────────────────────────────
def test_on_587_the_credential_is_sent_only_after_the_tls_upgrade(monkeypatch):
    smtp = install_smtp(monkeypatch, ["greeting_close", "confirmed"])
    send()
    second = smtp.commands[smtp.commands.index("EHLO"):]
    assert second[:4] == ["EHLO", "STARTTLS", "EHLO", "AUTH"]
    assert smtp.tls_upgrades == 1


def test_a_587_server_that_refuses_starttls_never_sees_the_credential(monkeypatch):
    smtp = install_smtp(monkeypatch, ["greeting_close", "starttls_refused"])
    with pytest.raises(mail.NotificationError) as error:
        send()
    assert "AUTH" not in smtp.commands and smtp.auth_lines == []
    assert "Port 465 first" in str(error.value)


def test_both_ports_failing_reports_both(monkeypatch):
    smtp = install_smtp(monkeypatch, ["ehlo_421", "greeting_close"])
    with pytest.raises(mail.NotificationError) as error:
        send()
    assert smtp.ports == [465, 587]
    assert "SMTP 421" in str(error.value) and "closed the connection while connecting" in str(error.value)


def test_a_timeout_before_login_falls_back_to_587(monkeypatch):
    smtp = install_smtp(monkeypatch, ["greeting_timeout", "confirmed"])
    send()
    assert smtp.ports == [465, 587] and smtp.accepted == 1


def test_a_timeout_after_the_body_is_uncertain_and_not_retried(monkeypatch):
    smtp = install_smtp(monkeypatch, ["final_reply_timeout", "confirmed"])
    with pytest.raises(mail.DeliveryUncertain):
        send()
    assert smtp.ports == [465]


# ── The stored credential, as pasted ─────────────────────────────────────
def _plain_password(smtp) -> str:
    line = smtp.auth_lines[0].split()[2]
    return base64.b64decode(line).split(b"\0")[2].decode()


@pytest.mark.parametrize("stored", [
    "abcd efgh ijkl mnop", "abcdefghijklmnop", " abcd\u00a0efgh\u00a0ijkl\u00a0mnop ",
    "\u200babcdefghijklmnop\ufeff", "abcd efgh ijkl mnop\n",
])
def test_an_app_password_is_sent_as_its_16_letters_however_it_was_pasted(monkeypatch, stored):
    smtp = install_smtp(monkeypatch, "confirmed")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", stored)
    send()
    assert _plain_password(smtp) == "abcdefghijklmnop"


def test_a_password_that_is_not_an_app_password_is_sent_as_typed(monkeypatch):
    smtp = install_smtp(monkeypatch, "confirmed")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "  my pass word ")
    send()
    assert _plain_password(smtp) == "my pass word"


def test_a_non_ascii_password_is_refused_before_connecting(monkeypatch):
    smtp = install_smtp(monkeypatch, "confirmed")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "abcdéfghijklmnop")
    with pytest.raises(mail.NotificationError, match="16-letter app password"):
        send()
    assert smtp.connections == 0


@pytest.mark.parametrize("stored", ['"sender@example.com"', " sender@example.com\u200b", "'sender@example.com'"])
def test_a_quoted_or_padded_sender_address_is_cleaned(monkeypatch, stored):
    smtp = install_smtp(monkeypatch, "confirmed")
    monkeypatch.setenv("GMAIL_ADDRESS", stored)
    send()
    assert b"<sender@example.com>" in smtp.message.split(b"\r\n\r\n")[0]


# ── Login check: proves the credential without sending anything ─────────
def test_verify_login_authenticates_and_sends_no_message(monkeypatch):
    smtp = install_smtp(monkeypatch, "confirmed")
    assert mail.verify_login() == "smtp.gmail.com:465"
    assert smtp.commands == ["EHLO", "AUTH", "QUIT"]
    assert smtp.accepted == 0 and smtp.message == b""


def test_verify_login_reports_a_rejected_credential(monkeypatch):
    install_smtp(monkeypatch, "auth_reject_close")
    with pytest.raises(mail.NotificationError, match=r"rejected the login \(SMTP 535"):
        mail.verify_login()


def test_verify_login_uses_587_when_465_is_refused(monkeypatch):
    smtp = install_smtp(monkeypatch, ["ehlo_421", "confirmed"])
    assert mail.verify_login() == "smtp.gmail.com:587"
    assert "MAIL" not in smtp.commands and smtp.accepted == 0
