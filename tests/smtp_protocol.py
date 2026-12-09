"""Scripted socket for the real smtplib SMTP protocol, without a network connection."""

from collections import deque
import smtplib


SMTP_SSL = smtplib.SMTP_SSL


#: Gmail's own wording for the refusals these outcomes stand in for.
GMAIL_421_EHLO = b"421 4.7.0 Try again later, closing connection. (EHLO) fixture-gsmtp\r\n"
GMAIL_535 = b"535 5.7.8 Username and Password not accepted. fixture-gsmtp\r\n"
GMAIL_534 = b"534 5.7.9 Application-specific password required. fixture-gsmtp\r\n"


class SMTPProtocol:
    """One scripted server. ``outcome`` is a single outcome for every
    connection, or a sequence giving each new connection the next one."""

    def __init__(self, outcome):
        self._sequence = deque(outcome) if isinstance(outcome, (list, tuple)) else None
        self.outcome = self._sequence[0] if self._sequence else outcome
        self.commands = []
        self.connections = 0
        self.accepted = 0
        self.message = b""
        self._reset()

    def _reset(self):
        greeting = b"" if self.outcome == "greeting_close" else b"220 fixture.example ESMTP\r\n"
        self.replies = deque([greeting])
        self._body_next = False
        self.closed = False

    def connect(self, _host, _port, _timeout):
        if self._sequence:
            self.outcome = self._sequence.popleft() if len(self._sequence) > 1 else self._sequence[0]
        self.connections += 1
        self._reset()
        if self.outcome == "connect_failure":
            raise ConnectionRefusedError("fixture refused connection")
        return self

    def _close_after(self, reply):
        """The server answers, then hangs up: every later read is end-of-file."""
        self.replies.append(reply)
        self.closed = True

    def sendall(self, data):
        if self.closed:
            # The peer has gone; the bytes vanish and the next read sees EOF.
            self.commands.append(data.split(maxsplit=1)[0].decode("ascii", "replace").upper())
            return
        if self._body_next:
            self._body_next = False
            self.commands.append("BODY")
            assert data.endswith(b"\r\n.\r\n")
            if self.outcome == "body_disconnect":
                self.message = data[:len(data) // 2]
                raise ConnectionResetError("fixture dropped connection during message body")
            self.message = data
            if self.outcome == "final_reject":
                self.replies.append(b"451 fixture rejected completed message\r\n")
            else:
                self.accepted += 1
                if self.outcome == "final_reply_lost":
                    self.replies.append(b"")
                elif self.outcome == "final_reply_timeout":
                    self.replies.append(TimeoutError("waiting for final DATA reply"))
                else:
                    self.replies.append(b"250 fixture accepted message\r\n")
            return

        command = data.split(maxsplit=1)[0].decode("ascii").upper()
        self.commands.append(command)
        if command == "EHLO":
            if self.outcome == "ehlo_421":
                self._close_after(GMAIL_421_EHLO)
            elif self.outcome.startswith("auth_"):
                # Gmail advertises both; smtplib tries PLAIN, then LOGIN.
                self.replies.extend([b"250-fixture.example\r\n", b"250 AUTH LOGIN PLAIN\r\n"])
            else:
                self.replies.extend([b"250-fixture.example\r\n", b"250 AUTH PLAIN\r\n"])
        elif command == "AUTH":
            if self.outcome == "auth_reject":
                self.replies.append(GMAIL_535)
            elif self.outcome == "auth_reject_close":
                self._close_after(GMAIL_535)
            elif self.outcome == "auth_534_close":
                self._close_after(GMAIL_534)
            elif self.outcome == "auth_plain_refused" and self.commands.count("AUTH") == 1:
                self.replies.append(GMAIL_535)
            else:
                self.replies.append(b"235 authenticated\r\n")
        elif command in {"MAIL", "RCPT", "DATA"}:
            if self.outcome == f"{command.lower()}_disconnect":
                self.replies.append(b"")
            elif self.outcome == f"{command.lower()}_timeout":
                self.replies.append(TimeoutError(f"waiting for {command} reply"))
            elif self.outcome == f"{command.lower()}_reject":
                self.replies.append(b"450 fixture rejected command\r\n")
            elif command == "DATA":
                self._body_next = True
                self.replies.append(b"354 send message\r\n")
            else:
                self.replies.append(b"250 OK\r\n")
        elif command == "RSET":
            self.replies.append(b"250 reset\r\n")
        elif command == "QUIT":
            self.replies.append(b"221 closing\r\n")
        else:
            raise AssertionError(f"unexpected SMTP command {command}")

    def makefile(self, _mode):
        return self

    def readline(self, _limit):
        if not self.replies and self.closed:
            return b""
        reply = self.replies.popleft()
        if isinstance(reply, Exception):
            raise reply
        return reply

    def close(self):
        pass


def install_smtp(monkeypatch, outcome):
    transport = SMTPProtocol(outcome)
    monkeypatch.setenv("GMAIL_ADDRESS", "sender@example.com")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "fixture-password")
    monkeypatch.setattr(SMTP_SSL, "_get_socket", staticmethod(transport.connect))
    return transport
