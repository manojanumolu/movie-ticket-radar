"""The second channel: a ticket alert Gmail could not confirm still reaches
the owner, as a GitHub issue (GitHub notifies the owner by its own email and
app). And the worker proves its Gmail login every segment without sending.

A fake GitHub API stands in; no network, no real issue, no real email.
"""

from pathlib import Path

import pytest
import yaml

from notifications import fallback
from tests.smtp_protocol import install_smtp


class FakeGitHub:
    def __init__(self, open_titles=(), fail=False, author="github-actions[bot]"):
        self.issues = [{"number": n + 1, "title": t, "body": "", "user": {"login": author}, "state": "open"}
                       for n, t in enumerate(open_titles)]
        self.posts = []
        self.patches = []
        self.fail = fail

    def __call__(self, path, *, method="GET", data=None):
        if self.fail:
            raise OSError("fixture GitHub down")
        if method == "POST":
            assert path == "/issues"
            self.posts.append(data)
            self.issues.append({"number": len(self.issues) + 1, "title": data["title"], "body": data["body"],
                                "user": {"login": "github-actions[bot]"}, "state": "open"})
            return dict(self.issues[-1])                                 # GitHub answers with the issue
        if method == "PATCH":
            number = int(path.rsplit("/", 1)[1])
            issue = next(i for i in self.issues if i["number"] == number)
            assert issue["user"]["login"] == "github-actions[bot]"       # never someone else's issue
            self.patches.append((number, data))
            issue.update(data)
            return dict(issue)
        if path.startswith("/issues/"):                                  # one issue, read fresh
            number = int(path.rsplit("/", 1)[1])
            return dict(next(i for i in self.issues if i["number"] == number))
        assert path.startswith("/issues?state=open")
        return [dict(i) for i in self.issues if i.get("state", "open") == "open"]


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(fallback, "_announced", set())
    monkeypatch.setattr(fallback, "_published", {})


def test_an_issue_is_opened_once_per_title(monkeypatch):
    api = FakeGitHub()
    assert fallback.open_issue("T", "body", api=api) == "opened"
    assert fallback.open_issue("T", "body", api=api) == "exists"
    assert len(api.posts) == 1


def test_an_issue_already_open_from_an_earlier_segment_is_not_repeated():
    api = FakeGitHub(open_titles=["T"])
    assert fallback.open_issue("T", "body", api=api) == "exists"
    assert api.posts == []


def test_a_github_failure_never_raises():
    assert fallback.open_issue("T", "body", api=FakeGitHub(fail=True)) == "failed"


@pytest.mark.parametrize(("actions", "ref", "on"), [
    ("true", "owner/repo/.github/workflows/bookmyshow-monitor.yml@refs/heads/main", True),
    ("true", "owner/repo/.github/workflows/bookmyshow-monitor.yml@refs/heads/feature", False),  # not main
    ("true", "owner/repo/.github/workflows/tests.yml@refs/pull/27/merge", False),   # CI's own pytest
    ("", "", False),                                                                # a laptop, Streamlit
])
def test_only_the_production_worker_workflow_turns_the_safeguards_on(monkeypatch, actions, ref, on):
    monkeypatch.delenv(fallback.ENABLE, raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", actions)
    monkeypatch.setenv("GITHUB_WORKFLOW_REF", ref)
    monkeypatch.setenv("GITHUB_TOKEN", "fixture")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    assert fallback.enabled() is on
    if not on:
        assert fallback.open_issue("T", "body") == "unavailable"


def test_the_login_check_is_off_unless_the_workflow_turns_it_on(monkeypatch):
    started = []
    monkeypatch.delenv(fallback.ENABLE, raising=False)
    monkeypatch.delenv("GITHUB_WORKFLOW_REF", raising=False)
    monkeypatch.setattr("threading.Thread.start", lambda self: started.append(self))
    fallback.check_login_in_background()
    assert started == []
    monkeypatch.setenv(fallback.ENABLE, "1")
    fallback.check_login_in_background()
    assert [t.name for t in started] == ["gmail-login-check"]


@pytest.mark.parametrize("reason, code", [
    ("(535, b'5.7.8 Username and Password not accepted someone@example.com - gsmtp')", "535"),
    ("Gmail refused someone@example.com and <x@y.z>", ""), ("", ""), (None, ""), ("in 2026 at 12345", "")])
def test_of_an_error_only_its_number_goes_public(reason, code):
    assert fallback._smtp_code(reason) == code


# ── Login check ──────────────────────────────────────────────────────────
def test_a_good_login_is_logged_and_opens_nothing(monkeypatch, capsys):
    smtp = install_smtp(monkeypatch, "confirmed")
    api = FakeGitHub()
    assert fallback.login_check(api=api) is True
    assert "Gmail login OK via smtp.gmail.com:465 — no message sent" in capsys.readouterr().out
    assert api.posts == [] and smtp.accepted == 0 and "MAIL" not in smtp.commands


@pytest.mark.parametrize("outcome", ["auth_reject_close", "auth_534_close"])
def test_a_rejected_login_raises_an_error_annotation_and_an_issue(monkeypatch, capsys, outcome):
    install_smtp(monkeypatch, outcome)
    api = FakeGitHub()
    assert fallback.login_check(api=api) is False
    out = capsys.readouterr().out
    assert "::error::Gmail login check failed" in out
    [issue] = api.posts
    assert issue["title"] == fallback.LOGIN_TITLE
    assert "GMAIL_APP_PASSWORD" in issue["body"] and "SMTP 53" in issue["body"]
    assert "fixture-password" not in issue["body"] and "sender@example.com" not in issue["body"]


def test_the_login_check_never_raises(monkeypatch):
    def boom():
        raise RuntimeError("anything at all")

    monkeypatch.setattr("notifications.email.verify_login", boom)
    assert fallback.login_check(api=FakeGitHub()) is False


# ── The production workflow turns both on ────────────────────────────────
def test_the_monitor_workflow_may_open_the_fallback_issue():
    wf = yaml.safe_load(Path(".github/workflows/bookmyshow-monitor.yml").read_text())
    assert wf["permissions"] == {"contents": "write", "actions": "write", "issues": "write"}
    step = next(s for s in wf["jobs"]["check"]["steps"] if s.get("id") == "monitor")
    assert "--max-minutes 50 --poll-seconds 30" in step["run"]          # the chain is unchanged
    assert step["env"]["GITHUB_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}"


def test_a_look_alike_issue_from_anyone_does_not_suppress_the_fallback():
    """Public repository: an issue someone else opened under the alert's
    title must not stop the bot's own alert issue."""
    api = FakeGitHub(open_titles=["T"], author="someone")
    assert fallback.open_issue("T", "body", api=api) == "opened"
    assert len(api.posts) == 1
