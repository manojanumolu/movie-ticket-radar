"""Cloud Firestore over REST — user-owned data, keyed on the Firebase UID.

Two callers, two credentials, one client:

* **The Streamlit app** talks to Firestore as the signed-in person, with the
  Firebase *ID token* their sign-in produced. Firestore's security rules
  (``firestore.rules``) then only let that token read and write documents
  whose ``owner_uid`` is the token's UID. No service account exists in the
  app, so there is nothing there that could bypass the rules.
* **The worker** (GitHub Actions) needs every active monitor, whoever owns
  it, so it authenticates with a service account handed to it as a secret
  (``FIREBASE_SERVICE_ACCOUNT``, the JSON, in the environment only). The
  Admin path bypasses rules by design; it is the only privileged caller and
  it never runs where a browser could reach it.

The REST surface used is deliberately tiny — ``:runQuery``, ``:commit`` and
``GET`` of one document — so a test can stand in for the whole service with
a small in-memory fake. Documents are plain dicts; Firestore's typed value
format is folded away by :func:`encode` / :func:`decode`.
"""

from __future__ import annotations

import json
import os
import random
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

import requests
from requests.adapters import HTTPAdapter

BASE = "https://firestore.googleapis.com/v1"
TIMEOUT = 15.0
#: Every user-owned document carries this field; the rules and the client
#: both key ownership on it.
OWNER = "owner_uid"

#: Firestore forbids an array directly inside an array, and two of our fields
#: are naturally lists of pairs — ``variants`` is ``[[code, label], …]`` and
#: ``time_links`` is ``[[label, url], …]``. Writing them as they stand is
#: rejected with INVALID_ARGUMENT, so on the wire each pair becomes a small
#: map with these keys, and comes back as a pair on the way out. The
#: application's own representation never changes, and neither does the JSON
#: store: this is purely how the two fields are spelled inside Firestore.
PAIR_FIELDS: dict[str, tuple[str, str]] = {
    "variants": ("code", "label"),
    "time_links": ("label", "url"),
}


#: How a call that fails for a reason that passes is retried. Firestore
#: answers 429 when it is throttling and 5xx when it is having a moment; a
#: dropped connection or a timeout never reached it at all. All three clear
#: up by themselves, usually within a second or two — and before this, one
#: of them anywhere in a worker tick ended the whole fifty-minute segment
#: (audit REL-03). Everything else — 400, 401, 403, 404, 409 — is the
#: request's own fault and is the same answer however often it is asked, so
#: it is raised at once.
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
#: Answers to a *conditional* write (:meth:`FirestoreClient.update_fields`)
#: that mean "the document changed underneath you" rather than "the request
#: was wrong". They are never retried blindly: the caller re-reads.
CONFLICT_REASONS = frozenset({"FAILED_PRECONDITION", "NOT_FOUND", "ABORTED"})
MAX_ATTEMPTS = 4
BACKOFF_BASE = 0.5      # seconds: 0.5, 1, 2 between the four attempts…
BACKOFF_JITTER = 0.25   # …each plus up to this much, so callers don't retry in step

#: Replaced by the tests so a retry costs no wall-clock time.
_sleep: Callable[[float], None] = time.sleep


def backoff_delay(attempt: int) -> float:
    """Seconds to wait after the ``attempt``-th failed try (1-based)."""
    return BACKOFF_BASE * (2 ** (attempt - 1)) + random.uniform(0, BACKOFF_JITTER)


def _credential_status(exc: BaseException) -> int:
    """How a failure to mint the worker's access token should be treated.

    ``google-auth`` raises ``RefreshError`` when Google *answered* and
    refused the credential (a revoked or deleted key: ``invalid_grant``), and
    marks it ``retryable`` only for the few answers that pass. That refusal
    is reported as 401 — permanent, never retried — so a dead key stops the
    worker instead of being retried for ever. Everything else (a
    ``TransportError``: the exchange never reached Google) is 0, a failure
    that passes. Matched by name so the app never has to import google-auth.
    """
    names = {cls.__name__ for cls in type(exc).__mro__}
    if "RefreshError" in names and not getattr(exc, "retryable", False):
        return 401
    return 0


#: A document path inside a message or a request path. Logs from the worker
#: are public (GitHub Actions on a public repository): a document ID — a
#: monitor's, a person's UID — must never appear in one. Only the collection
#: survives redaction.
_DOC_PATH = re.compile(r"(?:projects/[^/\s'\"]+/databases/[^/\s'\"]+/documents)?/?"
                       r"(monitors|monitor_state|history|users|worker_runtime|[a-z_]+)/[^/\s'\"?:]+")


def redact(text: str) -> str:
    """``text`` with every document path reduced to its collection."""
    return _DOC_PATH.sub(lambda m: f"{m.group(1)}/…", str(text or ""))


class FirestoreError(Exception):
    def __init__(self, message: str, status: int = 0, reason: str = ""):
        super().__init__(redact(message))
        self.status = status
        #: Firestore's canonical error name (``error.status`` in the answer),
        #: e.g. ``FAILED_PRECONDITION`` or ``NOT_FOUND``. Empty when the call
        #: never got an answer or the answer did not say.
        self.reason = reason

    @property
    def conflict(self) -> bool:
        """Did a conditional write lose to a change made since it was read?

        ``FAILED_PRECONDITION``: the document's ``updateTime`` is no longer
        the one the write was based on (it was changed, or deleted).
        ``NOT_FOUND``: the document no longer exists. ``ABORTED``: Firestore
        resolved a concurrent write in the other writer's favour. In every
        case the right answer is to read the document again and decide anew.
        """
        return self.reason in CONFLICT_REASONS

    @property
    def transient(self) -> bool:
        """Could the same call succeed if made again? True for a call that
        never got an answer (``status`` 0) and for the statuses in
        :data:`RETRY_STATUSES`; False for a refusal of the request itself."""
        return self.status == 0 or self.status in RETRY_STATUSES


# ──────────────────────────────────────────────────────────────────────────
# Values
# ──────────────────────────────────────────────────────────────────────────
def _is_pair_list(value: Any) -> bool:
    """A non-empty list whose every item is a two-item sequence."""
    if not isinstance(value, (list, tuple)) or not value:
        return False
    return all(isinstance(item, (list, tuple)) and len(item) == 2 for item in value)


def encode(value: Any, *, field: str = "") -> dict[str, Any]:
    """A Python value → Firestore's typed ``Value``.

    ``field`` is the name the value is stored under. It matters only for
    :data:`PAIR_FIELDS`, whose list-of-pairs shape has to become a list of
    maps — Firestore will not take an array inside an array.
    """
    if value is None:
        return {"nullValue": None}
    if isinstance(value, bool):
        return {"booleanValue": value}
    if isinstance(value, int):
        return {"integerValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    if isinstance(value, str):
        return {"stringValue": value}
    if isinstance(value, (list, tuple)):
        if field in PAIR_FIELDS and _is_pair_list(value):
            first, second = PAIR_FIELDS[field]
            return {"arrayValue": {"values": [
                {"mapValue": {"fields": {first: encode(pair[0]), second: encode(pair[1])}}}
                for pair in value
            ]}}
        return {"arrayValue": {"values": [encode(v) for v in value]}}
    if isinstance(value, dict):
        # The key travels with the value so a pair field is recognised however
        # deeply it sits — ``movie.variants``, ``targets.<key>.time_links``.
        return {"mapValue": {"fields": {str(k): encode(v, field=str(k)) for k, v in value.items()}}}
    return {"stringValue": str(value)}


def decode(value: dict[str, Any], *, field: str = "") -> Any:
    """Firestore's typed ``Value`` → a Python value.

    A :data:`PAIR_FIELDS` field comes back as the list of pairs the
    application has always seen, whichever way it was written — a document
    stored before this encoding still reads correctly.
    """
    if "nullValue" in value:
        return None
    if "booleanValue" in value:
        return bool(value["booleanValue"])
    if "integerValue" in value:
        return int(value["integerValue"])
    if "doubleValue" in value:
        return float(value["doubleValue"])
    if "stringValue" in value:
        return value["stringValue"]
    if "timestampValue" in value:
        return value["timestampValue"]
    if "arrayValue" in value:
        items = value["arrayValue"].get("values") or []
        if field in PAIR_FIELDS:
            first, second = PAIR_FIELDS[field]
            pairs = []
            for item in items:
                if isinstance(item, dict) and "mapValue" in item:
                    inner = item["mapValue"].get("fields") or {}
                    pairs.append([decode(inner.get(first, {"stringValue": ""})),
                                  decode(inner.get(second, {"stringValue": ""}))])
                else:                      # an older document, or a plain value
                    pairs.append(decode(item))
            return pairs
        return [decode(v) for v in items]
    if "mapValue" in value:
        return {k: decode(v, field=k) for k, v in (value["mapValue"].get("fields") or {}).items()}
    return None


def fields_of(document: dict[str, Any]) -> dict[str, Any]:
    return {k: decode(v, field=k) for k, v in (document.get("fields") or {}).items()}


def doc_id(document: dict[str, Any]) -> str:
    return str(document.get("name", "")).rsplit("/", 1)[-1]


# ──────────────────────────────────────────────────────────────────────────
# Credentials
# ──────────────────────────────────────────────────────────────────────────
TokenGetter = Callable[[], str]


def service_account_token_getter(info: dict[str, Any]) -> TokenGetter:
    """An OAuth2 access token for the worker, from service-account JSON.
    ``google-auth`` is imported here and nowhere else, so the app never
    needs it and the worker only needs it when it actually has a key."""
    from google.auth.transport.requests import Request
    from google.oauth2 import service_account

    creds = service_account.Credentials.from_service_account_info(
        info, scopes=["https://www.googleapis.com/auth/datastore"])
    state: dict[str, Any] = {"token": "", "expires": 0.0}

    def token() -> str:
        if not state["token"] or time.time() > state["expires"]:
            creds.refresh(Request())
            state["token"] = creds.token
            expiry = creds.expiry.timestamp() if creds.expiry else time.time() + 3000
            state["expires"] = expiry - 120
        return str(state["token"])

    return token


def service_account_status() -> tuple[dict[str, Any] | None, str]:
    """``(info, problem)`` for ``FIREBASE_SERVICE_ACCOUNT``.

    ``problem`` is ``""`` when the value is structurally usable and otherwise
    says *what* is wrong with it — never any part of what it contains. It
    exists because a worker that cannot use its credential falls back to the
    legacy JSON files, and that fallback is indistinguishable from a healthy
    idle run unless somebody says out loud why it happened.

    The acceptance test is unchanged: a JSON object with a ``client_email``.
    """
    raw = os.environ.get("FIREBASE_SERVICE_ACCOUNT", "").strip()
    if not raw:
        return None, "FIREBASE_SERVICE_ACCOUNT is not set"
    try:
        info = json.loads(raw)
    except ValueError:
        return None, "FIREBASE_SERVICE_ACCOUNT is not valid JSON"
    if not isinstance(info, dict):
        return None, "FIREBASE_SERVICE_ACCOUNT is not a JSON object"
    if not info.get("client_email"):
        # By far the easiest one to do by accident: the Firebase *web app*
        # config is also JSON, also comes from the Firebase console, and has
        # no signing identity in it at all.
        return None, ("FIREBASE_SERVICE_ACCOUNT has no client_email — this looks like a "
                      "Firebase web app config rather than a service-account key")
    return info, ""


def service_account_from_env() -> dict[str, Any] | None:
    """The worker's credential: ``FIREBASE_SERVICE_ACCOUNT`` holds the JSON
    (a GitHub Actions secret). Never a file in the repository."""
    info, problem = service_account_status()
    if problem == "FIREBASE_SERVICE_ACCOUNT is not valid JSON":
        print(f"[firestore] {problem}", flush=True)
    return info


def project_from_env() -> str:
    return os.environ.get("FIREBASE_PROJECT_ID", "").strip()


# ──────────────────────────────────────────────────────────────────────────
# Transport — one function, so the tests can replace the service
# ──────────────────────────────────────────────────────────────────────────
#: One connection pool for the whole process, shared by every thread.
#:
#: ``requests.request`` opens a Session, uses it once and closes it, so every
#: Firestore call paid for a fresh TCP connection and TLS handshake. Keeping
#: the connection alive removes that handshake — but only if the thing holding
#: it outlives the caller, and this is where a thread-local one was not enough.
#:
#: Streamlit gives each browser interaction a **new script thread**: with
#: ``runner.fastReruns`` (the default, and this app does not override it) a
#: rerun stops the current ScriptRunner and starts another, and the old
#: thread exits. A thread-local session therefore began every click with an
#: empty pool and paid a full handshake — measured at ~490 ms against the live
#: endpoint, on top of the round trip, once per click. Only the *pool* kept at
#: module scope survives that.
#:
#: The PoolManager inside an ``HTTPAdapter`` is built for concurrent use, so
#: the adapter is the shared part. Each thread still gets its own
#: ``requests.Session``, so no requests-level state — cookies, default
#: headers, auth — is ever shared between threads, and so between users. What
#: they share is TCP connections to firestore.googleapis.com, which carry no
#: identity of their own: authorization is a per-request header, set below in
#: :func:`_http`, and Firestore evaluates its rules per request against that
#: token.
#:
#: ``pool_maxsize`` has room for several concurrent reads across several
#: simultaneous browser sessions; beyond it urllib3 opens a connection per
#: request as before, so the ceiling costs latency, never correctness.
POOL_MAXSIZE = 32
_ADAPTER = HTTPAdapter(pool_connections=4, pool_maxsize=POOL_MAXSIZE)
_sessions = threading.local()


def _session() -> requests.Session:
    session = getattr(_sessions, "session", None)
    if session is None:
        session = requests.Session()
        # Mount the shared adapter over both schemes so nothing can fall back
        # to this session's own private pool.
        session.mount("https://", _ADAPTER)
        session.mount("http://", _ADAPTER)
        _sessions.session = session
    return session


def _http(method: str, url: str, token: str, body: dict[str, Any] | None) -> tuple[int, Any]:
    response = _session().request(method, url, json=body, timeout=TIMEOUT,
                                  headers={"Authorization": f"Bearer {token}"})
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    return response.status_code, payload


# ──────────────────────────────────────────────────────────────────────────
# Client
# ──────────────────────────────────────────────────────────────────────────
@dataclass
class FirestoreClient:
    project_id: str
    token: TokenGetter
    transport: Callable[..., tuple[int, Any]] = _http

    @property
    def root(self) -> str:
        return f"projects/{self.project_id}/databases/(default)/documents"

    def _url(self, suffix: str) -> str:
        return f"{BASE}/{self.root}{suffix}"

    def _call(self, method: str, suffix: str, body: dict[str, Any] | None = None,
              *, absent: tuple[int, ...] = (404,)) -> Any:
        """One Firestore call, retried while the failure is one that passes.

        Every call this client makes is safe to repeat: a query reads, and a
        :meth:`commit` is whole-document sets and deletes with no precondition,
        so a write that did land before its answer was lost lands the same
        way again. The one conditional write, :meth:`update_fields`, is safe
        in a different way: a repeat of one that landed is refused as a
        conflict and never applied twice. A permanent refusal is raised on the
        first answer.
        """
        where = redact(suffix.split("?")[0])
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                return self._call_once(method, suffix, body, absent=absent)
            except FirestoreError as exc:
                if exc.reason == "RESOURCE_EXHAUSTED" or not exc.transient or attempt == MAX_ATTEMPTS:
                    if exc.transient:
                        print(f"[firestore] {method} {where}: giving up after {attempt} attempts "
                              f"({'HTTP ' + str(exc.status) if exc.status else 'unreachable'})", flush=True)
                    raise
                delay = backoff_delay(attempt)
                print(f"[firestore] {method} {where}: "
                      f"{'HTTP ' + str(exc.status) if exc.status else 'unreachable'} — "
                      f"retry {attempt}/{MAX_ATTEMPTS - 1} in {delay:.1f}s", flush=True)
                _sleep(delay)
        raise AssertionError("unreachable")  # pragma: no cover - the loop returns or raises

    def _call_once(self, method: str, suffix: str, body: dict[str, Any] | None = None,
                   *, absent: tuple[int, ...] = (404,)) -> Any:
        try:
            token = self.token()
        except FirestoreError:
            raise
        except Exception as exc:  # noqa: BLE001 - the credential exchange is a network call too
            # Type only: a credential error's text is not for a log.
            raise FirestoreError(f"Firestore credential unavailable ({type(exc).__name__})",
                                 _credential_status(exc)) from None
        try:
            status, payload = self.transport(method, self._url(suffix), token, body)
        except (requests.RequestException, OSError) as exc:
            raise FirestoreError(f"Firestore unreachable ({type(exc).__name__})") from None
        if method == "GET" and status in absent:
            return None
        if status >= 400:
            error = (payload or {}).get("error") if isinstance(payload, dict) else None
            message = (error or {}).get("message") or f"HTTP {status}"
            reason = (error or {}).get("status") if isinstance(error, dict) else ""
            # The service's message can quote the document path; only the
            # status and its canonical reason reach the (public) log.
            print(f"[firestore] {method} {redact(suffix.split('?')[0])}: HTTP {status} {reason or ''}".rstrip(),
                  flush=True)
            raise FirestoreError(str(message), status, str(reason or ""))
        return payload

    # -- documents ----------------------------------------------------------
    def get(self, collection: str, doc: str, *, absent_if_denied: bool = False) -> dict[str, Any] | None:
        """One document, or None when it is not there.

        ``absent_if_denied`` says that, for this read, *denied* and *not
        there* are the same answer and both mean None. That is not a
        convenience: on the rules in ``firestore.rules`` it is what the
        service actually does. ``allow read: if ownsExisting()`` dereferences
        ``resource.data.owner_uid``, and on a document that was never written
        ``resource`` is null — the expression errors, the rule denies, and
        Firestore returns 403 PERMISSION_DENIED rather than 404. A caller that
        cannot tell the two apart (and under these rules no caller can) should
        say so, rather than treat an ordinary "not yet" as a failure and log
        it as one.

        It is only ever right for a caller reading with a *user's* token: the
        worker's service account bypasses the rules, so a 403 there is a real
        fault and must still be raised.
        """
        absent = (404, 403) if absent_if_denied else (404,)
        payload = self._call("GET", f"/{collection}/{doc}", absent=absent)
        return fields_of(payload) if payload else None

    def query(self, collection: str, *, equals: dict[str, Any] | None = None,
              limit: int = 0, id_from: str = "", newest_first: bool = False) -> dict[str, dict[str, Any]]:
        """``{doc_id: fields}`` for a collection, optionally filtered on
        equality — only ever ``owner_uid`` or ``status`` here, each of which
        Firestore indexes on its own.

        ``id_from``: only documents whose id sorts at or after it. Every
        single-field index ends in the document name, so this range rides the
        equality filter's own index (no composite index). For ids that start
        with their timestamp (history) it reads only the recent ones: every
        document a query returns is a billed read."""
        query: dict[str, Any] = {"from": [{"collectionId": collection}]}
        filters = [
            {"fieldFilter": {"field": {"fieldPath": k}, "op": "EQUAL", "value": encode(v)}}
            for k, v in (equals or {}).items()
        ]
        if id_from:
            filters.append({"fieldFilter": {
                "field": {"fieldPath": "__name__"}, "op": "GREATER_THAN_OR_EQUAL",
                "value": {"referenceValue": f"{self.root}/{collection}/{id_from}"}}})
        if len(filters) == 1:
            query["where"] = filters[0]
        elif filters:
            query["where"] = {"compositeFilter": {"op": "AND", "filters": filters}}
        if limit:
            query["limit"] = limit
        if newest_first:
            query["orderBy"] = [{"field": {"fieldPath": "__name__"}, "direction": "DESCENDING"}]
        rows = self._call("POST", ":runQuery", {"structuredQuery": query}) or []
        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            document = row.get("document") if isinstance(row, dict) else None
            if document:
                out[doc_id(document)] = fields_of(document)
        return out

    #: Firestore's own limits on one query: alternatives, and filters in all.
    MAX_ALTERNATIVES = 30
    MAX_FILTERS = 100

    def count(self, collection: str, *, equals: dict[str, Any] | None = None,
              any_of: list[dict[str, Any]] | None = None) -> int:
        """How many documents match, without reading them: Firestore bills an
        aggregation as one read per 1,000 index entries, at least one.

        ``equals``: every field has this value. ``any_of``: instead, all the
        fields of at least one of these (within the two limits above).
        Equalities only, so the automatic single-field indexes serve both."""
        def alike(fields: dict[str, Any]) -> dict[str, Any]:
            filters = [
                {"unaryFilter": {"field": {"fieldPath": k}, "op": "IS_NULL"}} if v is None else
                {"fieldFilter": {"field": {"fieldPath": k}, "op": "EQUAL", "value": encode(v)}}
                for k, v in fields.items()]
            return filters[0] if len(filters) == 1 else {"compositeFilter": {"op": "AND", "filters": filters}}

        query: dict[str, Any] = {"from": [{"collectionId": collection}]}
        if any_of:
            query["where"] = (alike(any_of[0]) if len(any_of) == 1 else
                              {"compositeFilter": {"op": "OR", "filters": [alike(f) for f in any_of]}})
        elif equals:
            query["where"] = alike(equals)
        rows = self._call("POST", ":runAggregationQuery", {"structuredAggregationQuery": {
            "structuredQuery": query, "aggregations": [{"alias": "n", "count": {}}]}}) or []
        for row in rows:
            fields = ((row.get("result") or {}).get("aggregateFields") or {}) if isinstance(row, dict) else {}
            if "n" in fields:
                return int(decode(fields["n"]))
        raise FirestoreError("the count came back without a number")

    def _stamped(self, stamps: list[tuple[str, str, dict[str, Any], str]]) -> list[dict[str, Any]]:
        """Writes that set one field to the moment Firestore applies them: a
        time no clock of ours can get wrong."""
        return [{"update": {"name": f"{self.root}/{collection}/{doc}",
                            "fields": {k: encode(v, field=k) for k, v in fields.items()}},
                 "updateTransforms": [{"fieldPath": at, "setToServerValue": "REQUEST_TIME"}]}
                for collection, doc, fields, at in stamps]

    def commit(self, writes: list[tuple[str, str, dict[str, Any] | None]],
               stamps: list[tuple[str, str, dict[str, Any], str]] | None = None) -> None:
        """Apply ``[(collection, doc, fields-or-None-to-delete), …]`` atomically,
        with ``stamps``: ``(collection, doc, fields, field for the server's time)``."""
        if not writes:
            return
        from config import readonly

        readonly.refuse(f"{len(writes)} Firestore document(s)")
        body = {"writes": [
            {"delete": f"{self.root}/{collection}/{doc}"} if fields is None else
            {"update": {"name": f"{self.root}/{collection}/{doc}",
                        "fields": {k: encode(v, field=k) for k, v in fields.items()}}}
            for collection, doc, fields in writes
        ] + self._stamped(stamps or [])}
        # Firestore accepts up to 500 writes per commit; ours are a handful.
        self._call("POST", ":commit", body)

    def get_versioned(self, collection: str, doc: str) -> tuple[dict[str, Any] | None, str]:
        """``(fields, updateTime)`` for one document, or ``(None, "")`` when it
        is not there. ``updateTime`` is the version a conditional write in
        :meth:`update_fields` is based on."""
        payload = self._call("GET", f"/{collection}/{doc}")
        if not payload:
            return None, ""
        return fields_of(payload), str(payload.get("updateTime") or "")

    def update_fields(self, collection: str, doc: str, fields: dict[str, Any], *,
                      mask: list[str], update_time: str,
                      stamps: list[tuple[str, str, dict[str, Any], str]] | None = None) -> None:
        """Write only the field paths in ``mask``, and only if the document is
        still exactly the version read (``update_time``).

        The update mask means every field outside ``mask`` is left as the
        store holds it — whatever the caller's copy says. The precondition
        means the write is refused (``FAILED_PRECONDITION``; see
        :attr:`FirestoreError.conflict`) if anyone changed or deleted the
        document since it was read, and a refused conditional write never
        creates a document. Unlike :meth:`commit`, a repeat of this call is
        not blindly idempotent: if an earlier attempt landed and its answer
        was lost, the repeat is refused as a conflict, and the caller must
        re-read to see that its change is already there.
        """
        if not mask or not update_time:
            raise ValueError("a conditional update needs a field mask and the version it was read at")
        from config import readonly

        readonly.refuse(f"fields {', '.join(mask)} of 1 Firestore document")
        body = {"writes": [{
            "update": {"name": f"{self.root}/{collection}/{doc}",
                       "fields": {k: encode(v, field=k) for k, v in fields.items()}},
            "updateMask": {"fieldPaths": list(mask)},
            "currentDocument": {"updateTime": update_time},
        }] + self._stamped(stamps or [])}
        self._call("POST", ":commit", body)

    # -- a read-write transaction (the worker's guarded state save) ---------
    def begin_transaction(self) -> str:
        """Start a read-write transaction; Firestore holds what it reads until
        the commit, and refuses the commit (ABORTED) rather than let a
        document it read change underneath it."""
        return str(self._call_once("POST", ":beginTransaction", {"options": {"readWrite": {}}})["transaction"])

    def get_many_in(self, transaction: str, collection: str, docs: list[str]) -> dict[str, dict[str, Any] | None]:
        """``{doc: fields-or-None}`` for several documents, read inside ``transaction``."""
        names = [f"{self.root}/{collection}/{doc}" for doc in docs]
        rows = self._call_once("POST", ":batchGet", {"documents": names, "transaction": transaction}) or []
        out: dict[str, dict[str, Any] | None] = {doc: None for doc in docs}
        for row in rows if isinstance(rows, list) else []:
            found = row.get("found") if isinstance(row, dict) else None
            if found:
                out[doc_id(found)] = fields_of(found)
        return out

    def commit_in(self, transaction: str, writes: list[tuple[str, str, dict[str, Any] | None]]) -> None:
        """Commit ``writes`` as ``transaction``. Not retried here: a refused
        transaction must be started again from its reads."""
        from config import readonly

        readonly.refuse(f"{len(writes)} Firestore document(s)")
        body = {"transaction": transaction, "writes": [
            {"delete": f"{self.root}/{collection}/{doc}"} if fields is None else
            {"update": {"name": f"{self.root}/{collection}/{doc}",
                        "fields": {k: encode(v, field=k) for k, v in fields.items()}}}
            for collection, doc, fields in writes
        ]}
        self._call_once("POST", ":commit", body)

    def rollback(self, transaction: str) -> None:
        try:
            self._call_once("POST", ":rollback", {"transaction": transaction})
        except FirestoreError:
            pass

    def set(self, collection: str, doc: str, fields: dict[str, Any]) -> None:
        self.commit([(collection, doc, fields)])

    def delete(self, collection: str, doc: str) -> None:
        self.commit([(collection, doc, None)])


__all__ = [
    "CONFLICT_REASONS",
    "MAX_ATTEMPTS",
    "OWNER",
    "PAIR_FIELDS",
    "RETRY_STATUSES",
    "FirestoreClient",
    "FirestoreError",
    "backoff_delay",
    "decode",
    "encode",
    "redact",
    "project_from_env",
    "service_account_from_env",
    "service_account_status",
    "service_account_token_getter",
]
