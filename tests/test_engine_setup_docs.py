"""The set-up is done by hand from ``docs/v3``: what it names must be what
``engine/deploy`` holds, file for file and name for name."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CODE = (ROOT / "engine/deploy/Code.js").read_text(encoding="utf-8")
MANIFEST = json.loads((ROOT / "engine/deploy/appsscript.json").read_text(encoding="utf-8"))
DOCS = {n: (ROOT / f"docs/v3/{n}.md").read_text(encoding="utf-8") for n in ("SETUP", "OPERATIONS", "CUTOVER")}
OWNER = (ROOT / "engine/src/05_owner.js").read_text(encoding="utf-8")
FUNCTIONS = set(re.findall(r"^function (\w+)\(", CODE, re.M))
BY_HAND = ["checkSetup", "startEngine", "stopEngine", "startCatalogue", "stopCatalogue",
           "authoriseCinemaAccess", "withdrawCinemaAccess", "verifyOneTheatre"]


def test_every_function_the_documents_name_exists_and_every_one_is_documented():
    named = {w for text in DOCS.values() for w in re.findall(r"`([a-z]+(?:[A-Z]\w+)+)(?:\(\))?`", text)}
    assert named <= FUNCTIONS | {"cinemaAccess"}, named - FUNCTIONS
    assert set(BY_HAND) <= named and set(BY_HAND) <= set(re.findall(r"^function (\w+)", OWNER, re.M))


def test_the_check_can_only_read_firestore():
    """In the file that is pasted: its store is opened for reading, and it
    names nothing that writes, starts or allows."""
    body = re.search(r"^function checkSetup\(\) \{\n(.*?)^\}", CODE, re.M | re.S).group(1)
    assert re.findall(r"openStore\(([^)]*)\)", body) == ["all, true"]
    assert not re.search(r"\.(commit|txn)\(|del: true|holdLease|runEngine|repairTriggers|newTrigger|askSource|desired|SOURCE_URL", body)
    assert "setup-check'" not in CODE
    assert "creates, changes or deletes no Firestore\ndocument" in DOCS["SETUP"]


def test_the_first_function_of_the_editors_list_is_the_harmless_check():
    assert re.findall(r"^function (\w+)", CODE, re.M)[0] == "checkSetup"


def test_every_property_of_the_documents_is_read_by_the_code_and_none_is_missing():
    table = set(re.findall(r"^\| `([A-Z_]+)` \|", DOCS["SETUP"], re.M))
    assert table == {"FIREBASE_KEY", "WAKE_SECRET", "ALERT_EMAIL", "CONFIG", "VERIFY_VENUE", "VERIFY_DATE"}
    needed = set(re.findall(r"^\| `([A-Z_]+)` \|.*\| yes \|$", DOCS["SETUP"], re.M))
    assert needed == {"FIREBASE_KEY", "WAKE_SECRET"}
    assert all(re.search(rf"\b{name}\b", CODE) for name in table)
    read = set(re.findall(r"\ball\.([A-Z][A-Z_]+)\b", CODE))
    assert read - table == {"NO_TIMEOUT_OPTION", "ACCESS_ALLOWED_AT", "VERIFIED_AT", "STARTED_AT", "SYNC_ASKED_AT", "CATALOGUE", "FIRESTORE_EMULATOR"}, "set by the engine itself, or by tests"


def test_the_manifest_asks_for_what_the_code_uses_and_no_more():
    needs = {"UrlFetchApp": "script.external_request", "ScriptApp": "script.scriptapp", "MailApp": "script.send_mail", "Session": "userinfo.email"}
    assert {f"https://www.googleapis.com/auth/{scope}" for service, scope in needs.items() if f"{service}." in CODE} == set(MANIFEST["oauthScopes"])
    assert not re.search(r"\b(GmailApp|DriveApp|SpreadsheetApp|DocumentApp|FirestoreApp)\b", CODE)
    assert MANIFEST["timeZone"] == "Asia/Kolkata" and MANIFEST["runtimeVersion"] == "V8"
    assert MANIFEST["webapp"] == {"access": "ANYONE_ANONYMOUS", "executeAs": "USER_DEPLOYING"}


def test_the_websites_secrets_are_the_ones_it_reads(monkeypatch):
    import tomllib

    from monitor import engine

    block = re.search(r"```toml\n(.*?)```", DOCS["SETUP"], re.S).group(1)
    given = tomllib.loads(block)["engine"]
    assert set(given) == {"enabled", "url", "secret"}
    for key, value in given.items():
        monkeypatch.setenv(f"TICKETRADAR_ENGINE_{key.upper()}", "s" * 40 if key == "secret" else str(value).replace("…", "AKfycb" + "x" * 40))
    assert engine.settings().enabled and engine.settings().can_wake


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node.js")
def test_the_file_to_paste_is_whole_and_holds_no_secret():
    subprocess.run(["node", "--check", str(ROOT / "engine/deploy/Code.js")], check=True, timeout=30)
    assert "PRIVATE KEY-----\\n" not in CODE and not re.search(r"AIza[\w-]{30}|[\w.]+@[\w-]+\.iam\.gserviceaccount\.com", CODE)
