"""Scripted socket for the real smtplib SMTP protocol, without a network connection."""

from collections import deque
import smtplib


SMTP_SSL = smtplib.SMTP_SSL


class SMTPProtocol:
    def __init__(self, outcome):
        self.outcome = outcome
        self.commands = []
        self.replies = deque([b"220 fixture.example ESMTP\r\n"])
        self.accepted = 0
        self.message = b""
        self._body_next = False

    def connect(self, _host, _port, _timeout):
        if self.outcome == "connect_failure":
            raise ConnectionRefusedError("fixture refused connection")
        return self

    def sendall(self, data):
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
            self.replies.extend([b"250-fixture.example\r\n", b"250 AUTH PLAIN\r\n"])
        elif command == "AUTH":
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
