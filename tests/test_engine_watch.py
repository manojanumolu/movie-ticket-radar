"""The outside eye on the Apps Script engine (monitor/engine_watch.py).

What it judges is what the engine itself wrote: ``engine/deploy/Code.js`` is
run through each situation by Node.js and its own record is given to the
watchdog. GitHub, Firestore and Gmail are pretend; nothing reaches a network."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml

from config.firestore import FirestoreError
from config.timezone import IST
from monitor import engine_watch as W
from notifications.email import DeliveryUncertain, NotificationError

ROOT = Path(__file__).resolve().parent.parent
FLOW = (ROOT / ".github/workflows/engine-watchdog.yml").read_text(encoding="utf-8")
AT = datetime(2027, 1, 1, 12, 0, tzinfo=IST)

SCENES = r"""
const { World, cat, show, answer } = require(process.argv[1]);
const A = 'aaaaaaaaaaaa', B = 'bbbbbbbbbbbb', CFG = { props: { CONFIG: '{"catalogueDays":0}' } };
const good = q => ({ c: 200, b: answer(q.date, [{ shows: [show('1920', [cat(3, 'GOLD', 0)])] }]) }), bad = c => () => ({ c, b: '' });
const out = {}, keep = (name, w) => { out[name] = { now: w.now, raw: w.status() }; };
const on = (source = good) => { const w = new World(undefined, CFG); w.source = source; w.save(A).start(); return w; };
let w = new World(undefined, CFG); keep('never started', w);
w = on(); w.run(30); keep('checking', w); w.save(A, { status: 'STOPPED', paused_at: 'x' }); w.run(90); keep('every monitor paused', w); w.save(A, { status: 'ACTIVE' }); w.run(3); keep('resumed', w);
w = on(); w.run(30); w.call('stopEngine'); keep('stopped', w); w.now += 3 * 864e5; keep('stopped for three days', w); w.call('startEngine'); w.run(2); keep('started again', w);
w = on(); w.run(30); let once = false; w.source = q => { if (!once) { once = true; w.call('stopEngine'); } return good(q); }; w.run(40); keep('stopped during a run', w);
w = new World(undefined, CFG); w.save(A); w.db.set('worker_runtime/bookmyshow_cooldown', { open: true, refused_at: '2026-12-31T02:42:24+05:30', reason: 'HTTP 403, refused by BookMyShow' }); w.call('startEngine'); w.run(120); keep('refused before, not allowed yet', w);
w.call('authoriseCinemaAccess'); w.run(120); keep('allowed, not proven', w);
w = on(); w.run(30); w.triggers = []; w.now += 15 * 6e4; keep('silent for 15 minutes', w); w.now += 10 * 6e4; keep('both triggers gone', w);
w = on(); w.run(30); w.fsDown = true; w.run(40); keep('the engine cannot reach Firestore', w);
w = on(); w.run(20); const sendEmail = w.ctx.MailApp.sendEmail; w.source = bad(403); w.run(60); keep('refused, and the engine said so', w);
w = on(); w.run(20); w.mailFails = () => true; w.source = bad(403); w.run(60); keep('refused, and its email did not go out', w);
w = on(); w.run(20); w.source = bad(500); w.run(20); keep('no answer for 20 minutes', w); w.run(60); keep('no answer for 80 minutes', w); w.source = good; w.run(70); keep('answering again', w);
w = on(); w.run(20); w.source = () => ({ c: 429, b: '', h: { 'Retry-After': '10800' } }); w.run(70); keep('told to wait for three hours', w);
w = on(q => q.venue === 'AMBH' ? { c: 200, b: '{"x":1}' } : good(q)); w.save(B, { targets: [{ venue_code: 'AMBH', venue_name: 'AMB', area: '', fmt: 'Any format' }] }); w.run(80); keep('one theatre unreadable', w);
w = on(); w.run(20); const u = w.prop('usage'); u[0][1] += 5300; w.props.usage = JSON.stringify(u); w.run(40); keep('runtime used up', w);
w = on(); w.run(20); w.quota = 4; w.run(10); keep('emails used up', w);
w = on(); w.run(20); w.source = q => ({ c: 200, b: answer(q.date, [{ shows: [show('1920', [cat(3, 'GOLD', 3)])] }]) }); const digest = w.ctx.Utilities.computeDigest; w.ctx.Utilities.computeDigest = () => { throw new Error('broken'); }; w.run(6); keep('a run failed a moment ago', w); w.run(40); keep('runs fail', w);
w = on(); w.run(20); for (let i = 0; i < 40; i++) { w.killAt = 'before fetch'; w.run(1); } keep('every run is killed', w);
console.log(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def scenes():
    if shutil.which("node") is None:
        pytest.skip("needs Node.js")
    done = subprocess.run(["node", "-e", SCENES, str(ROOT / "engine/test/world.js")], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout)


@pytest.mark.parametrize("name, state, kind", [
    ("checking", "ok", ""), ("resumed", "ok", ""), ("started again", "ok", ""), ("answering again", "ok", ""),
    # Silence or nothing to do on purpose is no outage.
    ("never started", "idle", ""), ("every monitor paused", "ok", ""), ("stopped", "idle", ""), ("stopped for three days", "idle", ""),
    ("stopped during a run", "idle", ""), ("refused before, not allowed yet", "idle", ""), ("allowed, not proven", "idle", ""),
    ("refused, and the engine said so", "idle", ""),
    # Too early to say.
    ("silent for 15 minutes", "ok", ""), ("no answer for 20 minutes", "ok", ""), ("a run failed a moment ago", "unsettled", ""),
    # Outages.
    ("both triggers gone", "problem", "stale"), ("the engine cannot reach Firestore", "problem", "stale"), ("every run is killed", "problem", "stale"),
    ("no answer for 80 minutes", "problem", "checks"), ("told to wait for three hours", "problem", "checks"), ("one theatre unreadable", "problem", "checks"),
    ("runtime used up", "problem", "quota"), ("emails used up", "problem", "quota"), ("runs fail", "problem", "failing"),
    ("refused, and its email did not go out", "problem", "refused")])
def test_what_the_engine_wrote_is_judged_rightly(scenes, name, state, kind):
    scene = scenes[name]
    verdict = W.judge(scene["raw"], datetime.fromtimestamp(scene["now"] / 1000, IST))
    assert (verdict.state, verdict.kind) == (state, kind), verdict


@pytest.mark.parametrize("raw", [[], "x", 5, {}, {"heartbeat_at": 5}, {"heartbeat_at": "nonsense"}, {"heartbeat_at": (AT + timedelta(hours=2)).isoformat()}])
def test_a_record_that_cannot_be_understood_is_never_taken_for_health(raw):
    assert W.judge(raw, AT).kind == "unreadable"


def test_odd_parts_of_a_record_break_nothing():
    for odd in ({"groups": 5, "source": None, "quota": "x"}, {"groups": {"a": 1, "b": {"last_ok": 7, "effective_minutes": "x"}}, "active_monitors": "3"}):
        assert W.judge({"heartbeat_at": AT.isoformat(), "mode": "ok", "active_monitors": 1, **odd}, AT).state in ("ok", "problem")


# ── One warning, one recovery ─────────────────────────────────────────────
class GitHub:
    """The managed issue, as GitHub's API shows it."""

    def __init__(self):
        self.issues, self.writes, self.down = [], 0, None

    def __call__(self, path, *, method="GET", data=None):
        if self.down and self.down(method):
            raise urllib.error.HTTPError("https://api.github.com", 502, "bad gateway", {}, None)
        if method == "GET":
            assert path.startswith("/issues?"), path
            return [dict(i) for i in self.issues]
        self.writes += 1
        if method == "POST":
            assert path == "/issues"
            self.issues.append({"number": len(self.issues) + 1, "user": {"login": "github-actions[bot]"}, **data})
            return dict(self.issues[-1])
        assert method == "PATCH" and re.fullmatch(r"/issues/\d+", path)
        issue = self.issues[int(path.rsplit("/", 1)[1]) - 1]
        issue.update(data)
        return dict(issue)


class World:
    def __init__(self):
        self.github, self.mails, self.at, self.raw, self.fail, self.log = GitHub(), [], AT, None, None, []
        self.ok()

    def ok(self, **changes):
        self.health = lambda: {"heartbeat_at": self.at.isoformat(), "mode": "ok", "active_monitors": 1, "last_ok_check_at": self.at.isoformat(), "source": {"state": "ok"},
                               "groups": {"g": {"last_ok": self.at.isoformat(), "effective_minutes": 5}}, "quota": {"mail_left": 90, "mail_reserve": 10}, **changes}
        return self

    def frozen(self):
        """The engine is gone: its last report stays."""
        last = self.health()
        self.health = lambda: last
        return self

    def raising(self, exc):
        def read():
            raise exc
        self.health = read
        return self

    def send(self, subject, text):
        if self.fail:
            raise self.fail
        self.mails.append((subject, text))

    def look(self, times=1, **options):
        codes = []
        for _ in range(times):
            codes.append(W.run(read=lambda: self.health(), api=self.github, send=self.send, at=self.at, say=self.log.append, **options))
            self.at += timedelta(minutes=15)
        return codes

    @property
    def subjects(self):
        return [s for s, _ in self.mails]


OUTAGES = {
    "gone": lambda w: w.frozen(), "quota": lambda w: w.ok(mode="quota", error="the day's runtime quota is used up"),
    "failing": lambda w: w.ok(failing="broken", unhealthy_since=(AT - timedelta(hours=1)).isoformat()),
    "no answers": lambda w: w.ok(groups={"g": {"last_ok": (AT - timedelta(hours=2)).isoformat(), "effective_minutes": 5}}, last_ok_check_at=(AT - timedelta(hours=2)).isoformat()),
    "Firestore away": lambda w: w.raising(FirestoreError("unavailable", 503, "UNAVAILABLE")),
}


@pytest.mark.parametrize("name", OUTAGES)
def test_an_outage_of_two_days_is_told_once_and_its_end_once(name):
    w = World()
    assert w.look(8) == [True] * 8 and w.mails == [] and w.github.writes == 0, "health costs no write at all"
    OUTAGES[name](w)
    assert all(w.look(2 * 24 * 4)) and len(w.mails) == 1 and "working again" not in w.subjects[0]
    w.ok()
    assert all(w.look(2 * 24 * 4)) and len(w.mails) == 2 and w.subjects[1] == "TicketRadar engine is working again"
    OUTAGES[name](w)
    w.look(6)
    assert len(w.mails) == 3, "the next outage is a new one"


def test_one_trouble_turning_into_another_is_one_outage():
    w = World()
    for name in ("no answers", "quota", "gone", "Firestore away", "failing", "gone"):
        if name == "gone":
            w.ok(heartbeat_at=(w.at - timedelta(hours=1)).isoformat()).frozen()
        else:
            OUTAGES[name](w.ok())
        w.look(5)
    assert len(w.mails) == 1
    w.ok().look(5)
    assert w.subjects[1:] == ["TicketRadar engine is working again"]


def test_an_engine_that_comes_and_goes_is_not_mailed_about_each_time():
    w = World()
    for _ in range(20):
        w.ok(mode="quota", error="x").look(2)
        w.ok().look(1)
    assert len(w.mails) == 1


def test_recovery_needs_a_valid_answer_from_after_the_outage_and_two_looks():
    w = World()
    w.frozen().look(4)
    old = w.health()["last_ok_check_at"]
    w.ok(last_ok_check_at=old, groups={"g": {"last_ok": old, "watched_since": (w.at).isoformat(), "effective_minutes": 5}}).look(2)
    assert len(w.mails) == 1, "it reports again, and has not checked anything yet"
    w.ok().look(1)
    assert len(w.mails) == 1
    w.look(1)
    assert len(w.mails) == 2


def test_one_moment_without_firestore_is_no_outage():
    w = World()
    for _ in range(5):
        OUTAGES["Firestore away"](w).look(1)
        w.ok().look(3)
    assert w.mails == []


@pytest.mark.parametrize("how", [lambda w: w.ok(mode="stopped"), lambda w: w.ok(source={"state": "not_authorised"}), lambda w: w.ok(source={"state": "refused", "told": True})])
def test_a_stop_or_the_owners_decision_ends_an_outage_without_a_mail(how):
    w = World()
    w.frozen().look(4)
    how(w)
    w.look(10)
    assert len(w.mails) == 1
    w.ok().look(5)
    assert len(w.mails) == 1, "started again later: nobody was waiting for that news"


def test_a_warning_that_was_refused_is_tried_again_and_the_run_is_red_once():
    w = World()
    w.fail = NotificationError("Gmail refused the sign-in")
    w.frozen()
    assert w.look(6) == [True, True, False, True, True, True] and w.mails == []      # two looks inside the 20 minutes
    w.fail = None
    w.look(4)
    assert len(w.mails) == 1
    w.ok()
    w.fail = NotificationError("again")
    assert w.look(3) == [True, False, True]
    w.fail = None
    w.look(3)
    assert len(w.mails) == 2


def test_an_outage_that_was_never_told_is_not_taken_back():
    w = World()
    w.fail = NotificationError("x")
    w.frozen().look(4)
    w.fail = None
    w.ok().look(4)
    assert w.mails == []


def test_a_mail_that_may_have_gone_out_is_not_sent_twice():
    w = World()
    w.fail = DeliveryUncertain("unknown")
    w.frozen().look(4)
    w.fail = None
    w.look(20)
    assert w.mails == []
    w.ok().look(4)
    assert w.subjects == ["TicketRadar engine is working again"]


@pytest.mark.parametrize("which", ["warning", "recovery"])
def test_a_run_that_dies_while_sending_leads_to_no_second_mail(which):
    w = World()
    w.frozen()
    if which == "recovery":
        w.look(4)
        w.ok().look(1)
    before = len(w.mails)

    def dies(subject, text):
        w.mails.append((subject, text))
        raise SystemExit

    real, w.send = w.send, dies
    with pytest.raises(SystemExit):
        w.look(4)
    w.send = real
    w.look(20)
    assert len(w.mails) == before + 1


@pytest.mark.parametrize("down", [lambda method: True, lambda method: method != "GET"])
def test_without_its_memory_it_sends_nothing_and_says_so(down):
    w = World()
    w.frozen().look(1)
    w.github.down = down
    assert False in w.look(6) and w.mails == []
    w.github.down = None
    w.look(5)
    assert len(w.mails) == 1


def test_an_issue_that_was_tampered_with_or_copied_stops_it_from_guessing():
    w = World()
    w.frozen().look(4)
    w.github.issues[0]["body"] = w.github.issues[0]["body"].replace('"phase": "open"', '"phase": "nonsense"')
    assert w.look(2) == [False, False] and len(w.mails) == 1
    w = World()
    w.frozen().look(4)
    w.github.issues.append({**w.github.issues[0], "number": 2})
    assert w.look(1) == [False] and len(w.mails) == 1
    # Somebody else's issue of the same name is not its memory.
    w = World()
    w.github.issues.append({"number": 1, "title": W.ISSUE_TITLE, "user": {"login": "stranger"}, "body": "x"})
    assert all(w.frozen().look(4)) and len(w.mails) == 1


def test_a_dry_run_looks_and_changes_nothing():
    w = World()
    w.frozen()
    assert all(w.look(6, dry_run=True)) and w.mails == [] and w.github.writes == 0 and any("problem: stale" in line for line in w.log)


def test_the_mail_says_what_is_wrong_and_the_public_places_do_not(scenes):
    w = World()
    w.ok(failing="Secret Film at ALLU broke", unhealthy_since=(AT - timedelta(hours=1)).isoformat()).look(2)
    assert "Secret Film" in w.mails[0][1] and 'not a "no tickets" answer' in w.mails[0][1]
    public = "\n".join(w.log) + w.github.issues[0]["body"] + w.github.issues[0]["title"]
    assert "Secret Film" not in public and "ALLU" not in public
    for name, scene in scenes.items():
        verdict = W.judge(scene["raw"], datetime.fromtimestamp(scene["now"] / 1000, IST))
        if verdict.state == "problem":
            subject, text = W._warning(verdict, AT)
            assert "\n" not in subject and len(subject) < 90 and "None" not in text, (name, text)


# ── What it may do ────────────────────────────────────────────────────────
def child(code: str, **env) -> subprocess.CompletedProcess:
    clean = {k: v for k, v in os.environ.items() if "proxy" not in k.lower() and not k.startswith(("GITHUB_", "GMAIL_", "FIREBASE_"))}
    return subprocess.run([sys.executable, "-c", code], cwd=ROOT, env={**clean, **env}, capture_output=True, text=True, timeout=90)


def test_it_reads_one_document_and_loads_nothing_of_the_ticket_checks():
    code = """if 1:
        import sys
        from config import firestore as fs
        from monitor import engine_watch
        calls = []
        fs.FirestoreClient.__init__.__defaults__ = (lambda method, url, token, body: calls.append((method, url, body)) or (404, {}),)
        fs.service_account_token_getter = lambda info: lambda: 't'
        assert engine_watch._read() is None
        assert calls == [('GET', 'https://firestore.googleapis.com/v1/projects/p/databases/(default)/documents/engine_status/main', None)], calls
        bad = [m for m in sys.modules if m.startswith(('platforms', 'curl_cffi', 'streamlit', 'explorer', 'monitor.checker', 'monitor.worker', 'monitor.dispatch'))]
        assert not bad, bad
    """
    done = child(code, FIREBASE_PROJECT_ID="p", FIREBASE_SERVICE_ACCOUNT='{"client_email": "x"}')
    assert done.returncode == 0, done.stderr[-1500:]


def test_a_whole_run_reaches_for_google_and_github_only():
    """Every name looked up by a real run, reading, remembering and mailing,
    with the network cut off at the socket."""
    code = """if 1:
        import json, socket, sys, time
        hosts = set()
        def cut(host, *a, **k):
            hosts.add(host); raise OSError('cut')
        socket.getaddrinfo = cut
        socket.create_connection = lambda address, *a, **k: cut(address[0])
        time.sleep = lambda s: None
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        import os
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
        os.environ['FIREBASE_SERVICE_ACCOUNT'] = json.dumps({'client_email': 'a@p.iam.gserviceaccount.com', 'private_key': key, 'token_uri': 'https://oauth2.googleapis.com/token', 'type': 'service_account'})
        from config import firestore as fs
        from monitor import engine_watch
        fs._sleep = lambda s: None
        assert engine_watch.main() == 1                       # no memory: nothing sent
        fs.service_account_token_getter = lambda info: lambda: 't'
        try: engine_watch._read()
        except fs.FirestoreError: pass
        from notifications import email
        email._sleep = lambda s: None
        try: engine_watch._send('x', 'y')
        except email.NotificationError: pass
        print(json.dumps(sorted(str(h) for h in hosts)))
    """
    done = child(code, FIREBASE_PROJECT_ID="p", GITHUB_TOKEN="t", GITHUB_REPOSITORY="o/r", GMAIL_ADDRESS="a@example.com", GMAIL_APP_PASSWORD="abcdefghijklmnop")
    assert done.returncode == 0, done.stderr[-1500:]
    assert json.loads(done.stdout.splitlines()[-1]) == ["api.github.com", "firestore.googleapis.com", "oauth2.googleapis.com", "smtp.gmail.com"]


def test_the_workflow_is_off_until_switched_on_and_may_do_little():
    flow = yaml.safe_load(FLOW)
    on = flow.get("on", flow.get(True))
    assert on["schedule"] == [{"cron": "4,19,34,49 * * * *"}] and set(on) == {"schedule", "workflow_dispatch"}
    assert on["workflow_dispatch"]["inputs"]["dry_run"]["default"] is True
    assert flow["permissions"] == {"contents": "read", "issues": "write", "actions": "write"} and flow["concurrency"]["cancel-in-progress"] is False
    (job,) = flow["jobs"].values()
    assert job["if"] == "(github.event_name == 'workflow_dispatch' && inputs.dry_run) || vars.ENGINE_WATCHDOG == 'on' || vars.ENGINE_WATCHDOG == 'light'" and job["environment"] == "production"
    *_, looks, next_ = job["steps"]
    assert looks["run"] == "python -m monitor.engine_watch" and W.STAY < timedelta(minutes=job["timeout-minutes"] - 10) and job["timeout-minutes"] < 360
    assert re.findall(r"actions/workflows/([\w.-]+)/dispatches", FLOW) == ["engine-watchdog.yml"], "its own successor, and no other workflow"
    assert on["workflow_dispatch"]["inputs"]["by"]["options"] == ["hand", "website", "watchdog"] and "inputs.by" in flow["run-name"]
    assert "inputs.by" not in next_["run"] and looks["env"]["PYTHONUNBUFFERED"] == "1", "a value from outside never becomes a command"
    assert "steps.look.outputs.again == 'true'" in next_["if"] and "refs/heads/main" in next_["if"]
    assert set(re.findall(r"secrets\.(\w+)", FLOW)) == {"FIREBASE_PROJECT_ID", "FIREBASE_SERVICE_ACCOUNT", "GMAIL_ADDRESS", "GMAIL_APP_PASSWORD"}, "the ones the older watchdog has"


class Clock:
    def __init__(self):
        self.at, self.looks = AT, []

    def now(self):
        return self.at

    def sleep(self, seconds):
        assert seconds >= 0
        self.at += timedelta(seconds=seconds)

    def watch(self, *answers, **options):
        """``answers``: (fine, worth staying) per look; the last one stays."""
        def one(at):
            self.looks.append(at)
            self.at += timedelta(seconds=40)                    # a look takes its time
            return answers[min(len(self.looks), len(answers)) - 1]
        return W.watch(one, now=self.now, sleep=self.sleep, **options)


def test_it_stays_while_something_is_watched_and_hands_over_before_the_limit():
    c = Clock()
    assert c.watch((True, True)) == (True, True)
    gaps = {b - a for a, b in zip(c.looks, c.looks[1:])}
    assert gaps == {timedelta(minutes=15)} and timedelta(hours=5) < c.at - AT <= W.STAY


def test_with_nothing_to_watch_it_ends_at_once_and_starts_no_other():
    c = Clock()
    assert c.watch((True, False)) == (True, False) and len(c.looks) == 1
    c = Clock()
    assert c.watch((True, True), (True, True), (True, False)) == (True, False) and len(c.looks) == 3


def test_a_run_that_is_quicker_than_the_engine_waits_for_the_monitor_it_was_started_for():
    """The website starts it as a monitor begins; the engine may not have
    reported that monitor yet."""
    c = Clock()
    assert c.watch((True, False), (True, False), (True, True), (True, False), settle=W.SETTLE) == (True, False)
    assert len(c.looks) == 4 and c.looks[1] - c.looks[0] < timedelta(minutes=3) and c.looks[3] - c.looks[2] == timedelta(minutes=15)
    c = Clock()
    assert c.watch((True, False), settle=W.SETTLE) == (True, False) and timedelta(minutes=5) < c.at - AT < timedelta(minutes=10), "nobody came: it ends soon"


def test_only_a_run_the_website_started_waits_like_that(monkeypatch):
    for by, dry, mode, settle in (("website", "false", "on", W.SETTLE), ("website", "true", "on", timedelta(0)), ("hand", "false", "on", timedelta(0)),
                                  ("watchdog", "false", "on", timedelta(0)), ("website", "false", "light", timedelta(0)), ("", "", "on", timedelta(0))):
        given = {}
        monkeypatch.setattr(W, "watch", lambda one, **o: given.update(o) or (True, False))
        for k, v in {"GITHUB_TOKEN": "t", "GITHUB_REPOSITORY": "o/r", "DRY_RUN": dry, "ENGINE_WATCHDOG": mode, "STARTED_BY": by}.items():
            monkeypatch.setenv(k, v)
        assert W.main() == 0 and given["settle"] == settle, (by, dry, mode)


def test_a_light_watch_looks_once_and_never_starts_another():
    c = Clock()
    assert c.watch((True, True), stay=timedelta(0)) == (True, False) and len(c.looks) == 1


def test_a_fault_in_one_look_makes_the_run_red_at_its_end_and_stops_no_look():
    c = Clock()
    assert c.watch((True, True), (False, True), (True, True)) == (False, True) and len(c.looks) > 20


def test_what_is_worth_staying_for():
    w = World()
    look = lambda **o: W.look(read=lambda: w.health(), api=w.github, send=w.send, at=w.at, say=w.log.append, **o)[1]      # noqa: E731
    assert look() and not look(dry_run=True)
    w.ok(active_monitors=0, groups={})
    assert not look(), "an idle engine"
    w.ok(mode="stopped")
    assert not look()
    w.ok(mode="quota", error="x")
    assert look(), "an outage is seen to its end"
    w.ok(active_monitors=0, groups={})
    assert look(), "its end is told only after a second look"
    w.look(2)
    assert not look()


def test_an_outage_in_the_middle_of_a_long_run_is_told_within_the_half_hour():
    w, seen = World(), []

    def one(at):
        w.at = at
        if at - AT > timedelta(hours=2) and not seen:
            seen.append(at)
            w.frozen()
        return W.look(read=lambda: w.health(), api=w.github, send=lambda s, t: w.mails.append((at, s)), at=at, say=w.log.append)

    c = Clock()
    W.watch(one, now=c.now, sleep=c.sleep)
    assert len(w.mails) == 1 and w.mails[0][0] - seen[0] <= timedelta(minutes=35)


def test_nothing_else_watches_from_outside():
    """Healthchecks.io is gone, from the code and from the instructions."""
    files = subprocess.run(["git", "ls-files", "engine", "monitor", "ui", "docs/v3", "app.py", "README.md", "AGENTS.md", ".github", "tools", "config"],
                           cwd=ROOT, capture_output=True, text=True, check=True).stdout.split()
    assert [f for f in files if re.search(r"healthcheck|hc-ping", (ROOT / f).read_text(encoding="utf-8", errors="ignore"), re.I)] == []


def test_main_needs_its_credentials(monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    assert W.main() == 1 and "not configured" in capsys.readouterr().out
