// firestore.rules, exercised in the Firebase emulator.
//
// Run with `npm test` from this directory (see README.md). Every case states
// what a person — or someone calling Firebase's API directly with their own
// ID token — can and cannot do.
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";
import assert from "node:assert/strict";
import {
  initializeTestEnvironment,
  assertFails,
  assertSucceeds,
} from "@firebase/rules-unit-testing";
import { doc, getDoc, setDoc, updateDoc, deleteDoc, collection, query, where, limit, getDocs, serverTimestamp } from "firebase/firestore";

const here = dirname(fileURLToPath(import.meta.url));
const rules = readFileSync(join(here, "..", "..", "firestore.rules"), "utf8");

const env = await initializeTestEnvironment({
  projectId: "demo-ticketradar-restored",
  firestore: { rules, host: "127.0.0.1", port: 8080 },
});

const DAY = 86400e3;
const iso = (ms) => new Date(Date.now() + ms).toISOString();
// A stored monitor keeps its creation time; the app never rewrites it.
const CREATED = iso(0);

const ALICE = { uid: "uid-alice", email: "alice@example.com" };
const BOB = { uid: "uid-bob", email: "bob@example.com" };

function db(user, { verified = true, admin = false } = {}) {
  return env
    .authenticatedContext(user.uid, { email: user.email, email_verified: verified, ...(admin ? { admin: true } : {}) })
    .firestore();
}

function monitor(owner, overrides = {}) {
  return {
    id: overrides.id ?? "m1",
    movie: { platform: "bookmyshow", event_code: "ET1", title: "Film", region_code: "HYD",
             region_slug: "hyderabad", city: "Hyderabad", language: "", poster_url: "",
             source_url: "", variants: [] },
    targets: [{ venue_code: "ALLU", venue_name: "ALLU Cinemas", area: "Kokapet", fmt: "Any format" }],
    interval_minutes: 10,
    monitor_until: iso(2 * DAY),
    start_immediately: true,
    notify_email: owner.email,
    date_codes: [],
    status: "ACTIVE",
    created_at: CREATED,
    stopped_at: null,
    stopped_reason: "",
    first_check_requested_at: null,
    problem: null,
    owner_uid: owner.uid,
    categories: [],
    show_time: "",
    ...overrides,
  };
}

async function seed(path, data) {
  await env.withSecurityRulesDisabled(async (ctx) => {
    await setDoc(doc(ctx.firestore(), path), data);
  });
}

const cases = [];
const test = (name, fn) => cases.push([name, fn]);

// ── Authentication ──────────────────────────────────────────────────────
test("an unauthenticated visitor can read and write nothing", async () => {
  await seed("monitors/m1", monitor(ALICE));
  const anon = env.unauthenticatedContext().firestore();
  await assertFails(getDoc(doc(anon, "monitors/m1")));
  await assertFails(setDoc(doc(anon, "monitors/m2"), monitor(ALICE, { id: "m2" })));
  await assertFails(setDoc(doc(anon, "users/uid-alice"), { owner_uid: ALICE.uid }));
  await assertFails(getDoc(doc(anon, "catalogue/x")));
});

test("an unverified account cannot write monitors, settings or history", async () => {
  const me = db(ALICE, { verified: false });
  await assertFails(setDoc(doc(me, "monitors/m1"), monitor(ALICE)));
  await assertFails(setDoc(doc(me, "users/uid-alice"), { owner_uid: ALICE.uid }));
  await assertFails(setDoc(doc(me, "history/h1"), { owner_uid: ALICE.uid, kind: "CREATED" }));
});

// ── The Apps Script engine ──────────────────────────────────────────────
const V3 = { engine: "v3", watch: { high_priority: true, high_window_min: 240, repeat_minutes: 0, times: ["1920"], time_from: "", time_to: "" }, paused_at: null, interval_minutes: 5 };

test("engine: the administrator may choose 1, 2, 5, 10 and 15 minutes, and nothing else", async () => {
  const me = db(ALICE, { admin: true });
  for (const n of [1, 2, 5, 10, 15]) await assertSucceeds(setDoc(doc(me, `monitors/e${n}`), monitor(ALICE, { ...V3, id: `e${n}`, interval_minutes: n })));
  for (const n of [0, 3, 4, 20]) await assertFails(setDoc(doc(me, `monitors/e${n}`), monitor(ALICE, { ...V3, id: `e${n}`, interval_minutes: n })));
  await assertFails(setDoc(doc(me, "monitors/w1"), monitor(ALICE, { id: "w1", interval_minutes: 1 })));
  await assertFails(setDoc(doc(db(BOB), "monitors/b1"), monitor(BOB, { ...V3, id: "b1", interval_minutes: 10 })));
});

test("engine: only its own fields, within their bounds, and only on its monitors", async () => {
  const me = db(ALICE, { admin: true });
  const bad = [{ watch: { url: "https://evil.example" } }, { watch: { times: "1920" } }, { watch: { high_window_min: 5 } }, { watch: { repeat_minutes: 1 } }, { watch: { time_from: "abc" } }, { watch: "x" }, { engine: "v4" }, { paused_at: 5 },
    { date_codes: Array.from({ length: 32 }, () => "20270101") }];
  for (const [i, b] of bad.entries()) await assertFails(setDoc(doc(me, `monitors/x${i}`), monitor(ALICE, { ...V3, id: `x${i}`, ...b })));
  await assertFails(setDoc(doc(me, "monitors/y1"), monitor(ALICE, { id: "y1", watch: {} })));
});

test("engine: an owner without the admin claim may pause and resume, not change the watch", async () => {
  await seed("monitors/p1", monitor(BOB, { ...V3, id: "p1", interval_minutes: 10 }));
  const me = db(BOB);
  await assertSucceeds(updateDoc(doc(me, "monitors/p1"), { status: "STOPPED", stopped_at: iso(0), stopped_reason: "Paused.", paused_at: iso(0) }));
  await assertSucceeds(updateDoc(doc(me, "monitors/p1"), { status: "ACTIVE", stopped_at: null, stopped_reason: "", paused_at: null }));
  await assertFails(updateDoc(doc(me, "monitors/p1"), { watch: { repeat_minutes: 10 } }));
  await assertFails(updateDoc(doc(me, "monitors/p1"), { engine: "" }));
  await assertFails(updateDoc(doc(db(ALICE), "monitors/p1"), { status: "STOPPED" }));
});

test("engine: a revision is one's own, holds nothing else, and carries the server's time", async () => {
  const me = db(ALICE);
  await assertSucceeds(setDoc(doc(me, "config_rev/uid-alice"), { owner_uid: ALICE.uid, at: serverTimestamp() }));
  await assertSucceeds(setDoc(doc(me, "config_rev/uid-alice"), { owner_uid: ALICE.uid, at: serverTimestamp() }));
  await assertFails(setDoc(doc(me, "config_rev/uid-alice"), { owner_uid: ALICE.uid, at: new Date(2030, 1, 1) }));
  await assertFails(setDoc(doc(me, "config_rev/uid-alice"), { owner_uid: ALICE.uid, at: serverTimestamp(), x: 1 }));
  await assertFails(setDoc(doc(me, "config_rev/uid-bob"), { owner_uid: BOB.uid, at: serverTimestamp() }));
  await assertFails(getDoc(doc(db(BOB), "config_rev/uid-alice")));
});

test("engine: its records are read, never written, and a person's only by that person", async () => {
  for (const p of ["engine_status/main", "engine_catalogue/index", "engine_runtime/gate"]) await seed(p, { a: 1 });
  for (const p of ["engine_events/e1", "engine_outbox/o1"]) await seed(p, { owner_uid: ALICE.uid, open: true });
  const me = db(ALICE, { admin: true });
  for (const p of ["engine_status/main", "engine_catalogue/index", "engine_events/e1", "engine_outbox/o1"]) { await assertSucceeds(getDoc(doc(me, p))); await assertFails(updateDoc(doc(me, p), { a: 2 })); }
  await assertFails(getDoc(doc(me, "engine_runtime/gate"))); await assertFails(setDoc(doc(me, "engine_runtime/gate"), {}));
  await assertFails(getDoc(doc(db(BOB), "engine_events/e1"))); await assertFails(getDoc(doc(db(BOB), "engine_outbox/o1")));
  await assertFails(getDoc(doc(db(BOB, { verified: false }), "engine_status/main")));
  await assertSucceeds(getDocs(query(collection(me, "engine_outbox"), where("owner_uid", "==", ALICE.uid), where("open", "==", true))));
  await assertFails(getDocs(collection(me, "engine_outbox")));
  await assertSucceeds(deleteDoc(doc(me, "engine_events/e1")));
});

test("engine: an ordinary account lists the catalogue as the website asks for it, and keeps films it added by link", async () => {
  for (const d of ["ALUC-20270102", "films", "index"]) await seed(`engine_catalogue/${d}`, { kind: "day" });
  const all = await assertSucceeds(getDocs(query(collection(db(BOB), "engine_catalogue"), limit(100))));
  assert.equal(all.size, 3);
  await assertFails(getDocs(query(collection(db(BOB, { verified: false }), "engine_catalogue"), limit(100))));
  await assertFails(setDoc(doc(db(ALICE, { admin: true }), "engine_catalogue/ALUC-20270102"), { kind: "day" }));
  await assertSucceeds(setDoc(doc(db(BOB), "users/uid-bob"), { owner_uid: BOB.uid, added_films: [{ code: "ET00900099", title: "A Film", language: "Telugu" }] }));
  await assertFails(getDoc(doc(db(ALICE), "users/uid-bob")));
});

test("engine: only the administrator adds a theatre, and never an address", async () => {
  const good = { owner_uid: ALICE.uid, company_code: "TEST", name: "Some Cinema", slug: "some-cinema", enabled: true, added_at: iso(0) };
  const me = db(ALICE, { admin: true });
  await assertSucceeds(setDoc(doc(me, "engine_venues/SOME"), good)); await assertSucceeds(getDoc(doc(db(BOB), "engine_venues/SOME")));
  await assertFails(setDoc(doc(db(BOB), "engine_venues/SOMB"), { ...good, owner_uid: BOB.uid }));
  for (const b of [{ company_code: "A&x=1" }, { slug: "../x" }, { url: "https://evil.example" }, { name: 5 }]) await assertFails(setDoc(doc(me, "engine_venues/SOMC"), { ...good, ...b }));
  await assertFails(setDoc(doc(me, "engine_venues/bad-code"), good));
});

// ── Ownership (unchanged) ───────────────────────────────────────────────
test("only the admin claim creates a monitor; an ordinary account's create is refused", async () => {
  await assertFails(setDoc(doc(db(ALICE), "monitors/m1"), monitor(ALICE)));
  await assertFails(setDoc(doc(db(ALICE), "monitors/m2"), monitor(ALICE, { id: "m2", status: "STOPPED" })));
  const admin = db(ALICE, { admin: true });
  await assertSucceeds(setDoc(doc(admin, "monitors/m1"), monitor(ALICE)));
  await assertSucceeds(getDoc(doc(admin, "monitors/m1")));
  await assertSucceeds(setDoc(doc(admin, "monitors/m1"), monitor(ALICE, { status: "STOPPED" })));
  await assertSucceeds(deleteDoc(doc(admin, "monitors/m1")));
});

test("an admin still cannot create a monitor under another UID", async () => {
  await assertFails(setDoc(doc(db(ALICE, { admin: true }), "monitors/x1"),
    monitor(ALICE, { id: "x1", owner_uid: BOB.uid, notify_email: BOB.email })));
});

test("an ordinary owner keeps reading, stopping, extending, re-checking and deleting their own monitor", async () => {
  await seed("monitors/m1", monitor(ALICE));
  const me = db(ALICE);
  await assertSucceeds(getDoc(doc(me, "monitors/m1")));
  await assertSucceeds(setDoc(doc(me, "monitors/m1"), monitor(ALICE, { status: "STOPPED" })));
  await assertSucceeds(updateDoc(doc(me, "monitors/m1"), { status: "EXPIRED", stopped_reason: "done" }));
  // Extend by 24 hours: ACTIVE again with a later end, same watch.
  await assertSucceeds(setDoc(doc(me, "monitors/m1"), monitor(ALICE, { monitor_until: iso(3 * DAY) })));
  // Retry / problem bookkeeping on the same watch.
  await assertSucceeds(setDoc(doc(me, "monitors/m1"),
    monitor(ALICE, { problem: { code: "RETRY_FAILED", detail: "x" }, first_check_requested_at: iso(0) })));
  await assertSucceeds(setDoc(doc(me, "monitors/m1"), monitor(ALICE, { interval_minutes: 15 })));
  await assertSucceeds(deleteDoc(doc(me, "monitors/m1")));
});

// The real shape of monitors stored by the first Firestore release (16–21 Sep
// 2026, model 79336ee): no `categories` and no `show_time` keys. Reconstructed
// from that commit's Monitor.to_dict; every later release writes them.
function earlyShape(owner, overrides = {}) {
  const d = monitor(owner, overrides);
  delete d.categories;
  delete d.show_time;
  return d;
}

test("a monitor stored before 21 Sep (no categories/show_time) can still be stopped and extended", async () => {
  await seed("monitors/old", earlyShape(ALICE, { id: "old" }));
  const me = db(ALICE);
  // What today's app writes: the whole document, with [] and "" added.
  await assertSucceeds(setDoc(doc(me, "monitors/old"), monitor(ALICE, { id: "old", status: "STOPPED" })));
  await seed("monitors/old2", earlyShape(ALICE, { id: "old2", status: "STOPPED" }));
  await assertSucceeds(setDoc(doc(me, "monitors/old2"), monitor(ALICE, { id: "old2", monitor_until: iso(3 * DAY) })));
  // …but a real category or show time is still a new watch.
  await assertFails(setDoc(doc(me, "monitors/old2"), monitor(ALICE, { id: "old2", categories: ["GOLD"] })));
  await assertFails(setDoc(doc(me, "monitors/old2"), monitor(ALICE, { id: "old2", show_time: "07:15 PM" })));
});

test("an ordinary owner cannot turn an existing monitor into a different watch", async () => {
  await seed("monitors/m1", monitor(ALICE, { status: "STOPPED" }));
  const me = db(ALICE);
  const other = { venue_code: "AMB", venue_name: "AMB Cinemas", area: "Gachibowli", fmt: "Any format" };
  await assertFails(setDoc(doc(me, "monitors/m1"), monitor(ALICE, { targets: [other] })));
  await assertFails(setDoc(doc(me, "monitors/m1"),
    monitor(ALICE, { movie: { ...monitor(ALICE).movie, event_code: "ET2", title: "Other" } })));
  await assertFails(setDoc(doc(me, "monitors/m1"), monitor(ALICE, { date_codes: ["20261217"] })));
  await assertFails(setDoc(doc(me, "monitors/m1"), monitor(ALICE, { created_at: iso(DAY) })));
  await assertFails(setDoc(doc(me, "monitors/m1"), monitor(ALICE, { status: "STOPPED", targets: [other] })));
  // The admin claim may edit a watch it owns.
  await assertSucceeds(setDoc(doc(db(ALICE, { admin: true }), "monitors/m1"), monitor(ALICE, { targets: [other] })));
});

test("nobody can create a monitor under another UID", async () => {
  await assertFails(setDoc(doc(db(ALICE), "monitors/m1"), monitor(ALICE, { owner_uid: BOB.uid })));
});

test("one account cannot read, change or delete another's monitor", async () => {
  await seed("monitors/m1", monitor(BOB));
  const me = db(ALICE);
  await assertFails(getDoc(doc(me, "monitors/m1")));
  await assertFails(setDoc(doc(me, "monitors/m1"), monitor(ALICE)));
  await assertFails(updateDoc(doc(me, "monitors/m1"), { status: "STOPPED" }));
  await assertFails(deleteDoc(doc(me, "monitors/m1")));
});

test("users/{uid} is the owner's alone", async () => {
  await assertSucceeds(setDoc(doc(db(ALICE), "users/uid-alice"), { owner_uid: ALICE.uid, avatar_key: "x" }));
  // What a person's page remembers (3.3): allowed by the rules as they are, and theirs alone.
  const remembered = { interval: 5, spacing: "compact", motion: "off" };
  await assertSucceeds(setDoc(doc(db(ALICE), "users/uid-alice"), { owner_uid: ALICE.uid, avatar_key: "x", ui_preferences: remembered }));
  await assertSucceeds(setDoc(doc(db(BOB), "users/uid-bob"), { owner_uid: BOB.uid, ui_preferences: remembered }));
  await assertFails(setDoc(doc(db(ALICE), "users/uid-bob"), { owner_uid: BOB.uid, ui_preferences: remembered }));
  await assertFails(setDoc(doc(db(ALICE), "users/uid-bob"), { owner_uid: ALICE.uid }));
  await assertFails(getDoc(doc(db(ALICE), "users/uid-bob")));
  await assertFails(setDoc(doc(db(ALICE), "users/uid-alice"), { owner_uid: BOB.uid }));
});

// ── Recipients ──────────────────────────────────────────────────────────
test("a running monitor must email the account's own verified address", async () => {
  const me = db(ALICE, { admin: true });
  await assertFails(setDoc(doc(me, "monitors/m1"), monitor(ALICE, { notify_email: "victim@example.org" })));
  await assertFails(setDoc(doc(me, "monitors/m1"),
    monitor(ALICE, { notify_email: "alice@example.com, victim@example.org" })));
  await assertFails(setDoc(doc(me, "monitors/m1"), monitor(ALICE, { notify_email: "Alice <alice@example.com>" })));
  await assertSucceeds(setDoc(doc(me, "monitors/m1"), monitor(ALICE, { notify_email: "ALICE@example.com" })));
});

test("an older monitor addressed elsewhere can still be stopped, but not restarted as it is", async () => {
  await seed("monitors/m1", monitor(ALICE, { notify_email: "old@example.org" }));
  const me = db(ALICE);
  await assertSucceeds(setDoc(doc(me, "monitors/m1"),
    monitor(ALICE, { notify_email: "old@example.org", status: "STOPPED" })));
  await assertFails(setDoc(doc(me, "monitors/m1"), monitor(ALICE, { notify_email: "old@example.org" })));
  await assertSucceeds(setDoc(doc(me, "monitors/m1"), monitor(ALICE)));
});

// ── Intervals and admin-only features ───────────────────────────────────
test("intervals: 10/15/30 for everyone, 2 and 5 for the admin claim only, nothing else", async () => {
  for (const minutes of [10, 15, 30]) {
    await assertSucceeds(setDoc(doc(db(ALICE, { admin: true }), `monitors/i${minutes}`),
      monitor(ALICE, { id: `i${minutes}`, interval_minutes: minutes })));
  }
  // An ordinary owner may move their own monitor between 10/15/30, never to 5.
  await seed("monitors/own", monitor(ALICE, { id: "own" }));
  await assertSucceeds(setDoc(doc(db(ALICE), "monitors/own"), monitor(ALICE, { id: "own", interval_minutes: 30 })));
  await assertFails(setDoc(doc(db(ALICE), "monitors/own"), monitor(ALICE, { id: "own", interval_minutes: 5 })));
  await assertFails(setDoc(doc(db(ALICE), "monitors/own"), monitor(ALICE, { id: "own", interval_minutes: 2 })));
  await assertFails(setDoc(doc(db(ALICE), "monitors/n2"), monitor(ALICE, { id: "n2", interval_minutes: 2 })));
  await assertSucceeds(setDoc(doc(db(ALICE, { admin: true }), "monitors/i5"),
    monitor(ALICE, { id: "i5", interval_minutes: 5 })));
  await assertSucceeds(setDoc(doc(db(ALICE, { admin: true }), "monitors/i2"),
    monitor(ALICE, { id: "i2", interval_minutes: 2 })));
  for (const minutes of [0, 1, 3, 4, 7, 60]) {
    await assertFails(setDoc(doc(db(ALICE, { admin: true }), `monitors/x${minutes}`),
      monitor(ALICE, { id: `x${minutes}`, interval_minutes: minutes })));
  }
  await assertFails(setDoc(doc(db(ALICE), "monitors/s"), monitor(ALICE, { id: "s", interval_minutes: "10" })));
});

test("a category watch is the admin claim's alone", async () => {
  await assertFails(setDoc(doc(db(ALICE), "monitors/c1"), monitor(ALICE, { id: "c1", categories: ["GOLD"] })));
  await assertFails(setDoc(doc(db(ALICE), "monitors/c2"), monitor(ALICE, { id: "c2", show_time: "07:15 PM" })));
  await assertSucceeds(setDoc(doc(db(ALICE, { admin: true }), "monitors/c3"),
    monitor(ALICE, { id: "c3", categories: ["GOLD"], show_time: "07:15 PM" })));
});

test("an owner whose admin claim was revoked can extend and re-check a category watch, unchanged", async () => {
  const watch = { id: "cw", categories: ["GOLD"], show_time: "07:15 PM" };
  await seed("monitors/cw", monitor(ALICE, { ...watch, status: "STOPPED" }));
  const me = db(ALICE);                                  // no admin claim any more
  // Extend (ACTIVE again, later end) and Retry keep the watch exactly as stored.
  await assertSucceeds(setDoc(doc(me, "monitors/cw"), monitor(ALICE, { ...watch, monitor_until: iso(3 * DAY) })));
  await assertSucceeds(setDoc(doc(me, "monitors/cw"), monitor(ALICE, { ...watch, monitor_until: iso(3 * DAY), problem: { code: "RETRY_FAILED", detail: "x" }, first_check_requested_at: iso(0) })));
  // Changing it, clearing it, or any other identity field is still refused.
  await assertFails(setDoc(doc(me, "monitors/cw"), monitor(ALICE, { ...watch, categories: ["PLATINUM"] })));
  await assertFails(setDoc(doc(me, "monitors/cw"), monitor(ALICE, { ...watch, show_time: "10:00 PM" })));
  await assertFails(setDoc(doc(me, "monitors/cw"), monitor(ALICE, { id: "cw" })));
  await assertFails(setDoc(doc(me, "monitors/cw"), monitor(ALICE, { ...watch, date_codes: ["20261217"] })));
  // Every other running-monitor limit still holds for them.
  await assertFails(setDoc(doc(me, "monitors/cw"), monitor(ALICE, { ...watch, interval_minutes: 5 })));
  await assertFails(setDoc(doc(me, "monitors/cw"), monitor(ALICE, { ...watch, interval_minutes: 2 })));
  await assertFails(setDoc(doc(me, "monitors/cw"), monitor(ALICE, { ...watch, monitor_until: iso(60 * DAY) })));
  // …and it is still no way to create one.
  await assertFails(setDoc(doc(me, "monitors/cw2"), monitor(ALICE, { ...watch, id: "cw2" })));
});

// ── End date ────────────────────────────────────────────────────────────
test("a running monitor ends within the 30-day limit", async () => {
  const admin = db(ALICE, { admin: true });
  await assertSucceeds(setDoc(doc(admin, "monitors/e1"), monitor(ALICE, { id: "e1", monitor_until: iso(29 * DAY) })));
  await assertFails(setDoc(doc(admin, "monitors/e2"), monitor(ALICE, { id: "e2", monitor_until: iso(60 * DAY) })));
  await assertFails(setDoc(doc(admin, "monitors/e3"), monitor(ALICE, { id: "e3", monitor_until: "2099-01-01T00:00:00+05:30" })));
  await assertFails(setDoc(doc(admin, "monitors/e4"), monitor(ALICE, { id: "e4", monitor_until: "soon" })));
  // …and an ordinary owner's extension is held to the same limit.
  await seed("monitors/e6", monitor(ALICE, { id: "e6" }));
  await assertFails(setDoc(doc(db(ALICE), "monitors/e6"), monitor(ALICE, { id: "e6", monitor_until: iso(60 * DAY) })));
  await assertFails(setDoc(doc(db(ALICE, { admin: true }), "monitors/e5"),
    monitor(ALICE, { id: "e5", monitor_until: iso(90 * DAY) })));
});

// ── Shape ───────────────────────────────────────────────────────────────
test("only the fields the application writes, with sane sizes", async () => {
  const me = db(ALICE);
  await assertFails(setDoc(doc(me, "monitors/f1"), monitor(ALICE, { id: "f1", cc: "victim@example.org" })));
  await assertFails(setDoc(doc(me, "monitors/f2"), monitor(ALICE, { id: "f2", targets: [] })));
  const many = Array.from({ length: 201 }, (_, i) => ({ venue_code: `V${i}`, venue_name: "V", area: "", fmt: "Any format" }));
  await assertFails(setDoc(doc(me, "monitors/f3"), monitor(ALICE, { id: "f3", targets: many })));
  await assertFails(setDoc(doc(me, "monitors/f4"), monitor(ALICE, { id: "not-f4" })));
  await assertFails(setDoc(doc(me, "monitors/f5"), monitor(ALICE, { id: "f5", status: "PAUSED" })));
  const { notify_email, ...noRecipient } = monitor(ALICE, { id: "f6" });
  await assertFails(setDoc(doc(me, "monitors/f6"), noRecipient));
});

// ── Worker-owned records (unchanged) ────────────────────────────────────
test("monitor_state is the worker's: the owner may read and delete it, never write it", async () => {
  await seed("monitor_state/m1", { owner_uid: ALICE.uid, check_count: 1 });
  const me = db(ALICE);
  await assertSucceeds(getDoc(doc(me, "monitor_state/m1")));
  await assertFails(setDoc(doc(me, "monitor_state/m1"), { owner_uid: ALICE.uid, check_count: 99 }));
  await assertFails(setDoc(doc(me, "monitor_state/m2"), { owner_uid: ALICE.uid }));
  await assertFails(getDoc(doc(db(BOB), "monitor_state/m1")));
  await assertSucceeds(deleteDoc(doc(me, "monitor_state/m1")));
});

test("history is append-only and the owner's", async () => {
  const me = db(ALICE);
  await assertSucceeds(setDoc(doc(me, "history/h1"), { owner_uid: ALICE.uid, kind: "CREATED" }));
  await assertFails(setDoc(doc(me, "history/h1"), { owner_uid: ALICE.uid, kind: "EDITED" }));
  await assertFails(setDoc(doc(me, "history/h2"), { owner_uid: BOB.uid, kind: "CREATED" }));
  await assertFails(getDoc(doc(db(BOB), "history/h1")));
  await assertSucceeds(deleteDoc(doc(me, "history/h1")));
});

// ── Phase 5: resource bounds and forged claims (audit SEC-01, SEC-03) ─────
const sibling = (i) => ({ code: `ET9${String(i).padStart(7, "0")}`, label: "4DX 3D" });
const film = (variants) => ({ ...monitor(ALICE).movie, variants });

test("a monitor carries at most 12 sibling events", async () => {
  const me = db(ALICE, { admin: true });
  await assertSucceeds(setDoc(doc(me, "monitors/v1"),
    monitor(ALICE, { id: "v1", movie: film(Array.from({ length: 12 }, (_, i) => sibling(i))) })));
  await assertFails(setDoc(doc(me, "monitors/v2"),
    monitor(ALICE, { id: "v2", movie: film(Array.from({ length: 13 }, (_, i) => sibling(i))) })));
  await assertFails(setDoc(doc(me, "monitors/v3"),
    monitor(ALICE, { id: "v3", movie: film(Array.from({ length: 5000 }, (_, i) => sibling(i))) })));
  // Not even a stopped one: the bound is on the document's shape.
  await assertFails(setDoc(doc(me, "monitors/v4"),
    monitor(ALICE, { id: "v4", status: "STOPPED", movie: film(Array.from({ length: 13 }, (_, i) => sibling(i))) })));
});

test("a running monitor costs at most 120 BookMyShow requests per check", async () => {
  const me = db(ALICE, { admin: true });
  const dates = (n) => Array.from({ length: n }, (_, i) => `202612${String(i % 28 + 1).padStart(2, "0")}`);
  // 40 dates x (1 + 2 siblings) = 120: allowed. 41 x 3 = 123: refused.
  await assertSucceeds(setDoc(doc(me, "monitors/r1"),
    monitor(ALICE, { id: "r1", date_codes: dates(40), movie: film([sibling(1), sibling(2)]) })));
  await assertFails(setDoc(doc(me, "monitors/r2"),
    monitor(ALICE, { id: "r2", date_codes: dates(41), movie: film([sibling(1), sibling(2)]) })));
  // 62 dates (the date cap) with 1 sibling = 124: refused while running…
  await assertFails(setDoc(doc(me, "monitors/r3"),
    monitor(ALICE, { id: "r3", date_codes: dates(62), movie: film([sibling(1)]) })));
  // …and a stopped one costs nothing, so it may still be saved.
  await assertSucceeds(setDoc(doc(me, "monitors/r4"),
    monitor(ALICE, { id: "r4", status: "STOPPED", date_codes: dates(62), movie: film([sibling(1)]) })));
});

test("the movie map holds only MovieRef's fields, at sane sizes", async () => {
  const me = db(ALICE);
  await assertFails(setDoc(doc(me, "monitors/g1"),
    monitor(ALICE, { id: "g1", movie: { ...monitor(ALICE).movie, payload: "x".repeat(10) } })));
  await assertFails(setDoc(doc(me, "monitors/g2"),
    monitor(ALICE, { id: "g2", movie: { ...monitor(ALICE).movie, title: "x".repeat(501) } })));
  await assertFails(setDoc(doc(me, "monitors/g3"),
    monitor(ALICE, { id: "g3", movie: { ...monitor(ALICE).movie, event_code: "ET1\r\nX-Injected: 1".padEnd(40, "x") } })));
  const { title, ...noTitle } = monitor(ALICE).movie;
  await assertFails(setDoc(doc(me, "monitors/g4"), monitor(ALICE, { id: "g4", movie: noTitle })));
});

test("a history line has only the fields the application writes", async () => {
  const me = db(ALICE);
  const line = { owner_uid: ALICE.uid, monitor_id: "m1", kind: "STOPPED", message: "Monitoring stopped.",
                 movie: "Film", language: "Telugu", poster_url: "", targets: ["ALLU · Any format"],
                 at: new Date().toISOString() };
  await assertSucceeds(setDoc(doc(me, "history/k1"), line));
  await assertFails(setDoc(doc(me, "history/k2"), { ...line, blob: "x" }));
  await assertFails(setDoc(doc(me, "history/k3"), { ...line, message: "x".repeat(501) }));
  await assertFails(setDoc(doc(me, "history/k4"), { ...line, targets: Array.from({ length: 201 }, () => "t") }));
  await assertFails(setDoc(doc(me, "history/k5"), { owner_uid: ALICE.uid }));         // no kind
});

test("an admin claim that is not exactly the boolean true is no admin claim", async () => {
  const forged = env.authenticatedContext(ALICE.uid,
    { email: ALICE.email, email_verified: true, admin: "true" }).firestore();
  await assertFails(setDoc(doc(forged, "monitors/a1"), monitor(ALICE, { id: "a1", interval_minutes: 5 })));
  await assertFails(setDoc(doc(forged, "monitors/a3"), monitor(ALICE, { id: "a3", interval_minutes: 2 })));
  await assertFails(setDoc(doc(forged, "monitors/a2"), monitor(ALICE, { id: "a2", categories: ["GOLD"] })));
  // …and no claim at all lets anyone read another account's records.
  await seed("monitors/b1", monitor(BOB, { id: "b1" }));
  await assertFails(getDoc(doc(db(ALICE, { admin: true }), "monitors/b1")));
});

// ── Phase 7: list queries (the app reads every collection this way) ─────
// Every read the app makes of monitors, monitor_state and history is a query
// filtered on owner_uid (monitor/state.py _mine). The cases above read one
// document by id; these pin that a query is only allowed when it can return
// nothing but the caller's own records — no filter, another account's UID, or
// the admin claim, and it is refused outright.
test("a query returns only the caller's records, or is refused", async () => {
  await seed("monitors/a1", monitor(ALICE, { id: "a1" }));
  await seed("monitors/b1", monitor(BOB, { id: "b1" }));
  await seed("history/hb", { owner_uid: BOB.uid, kind: "CREATED", at: iso(0) });
  await seed("monitor_state/b1", { owner_uid: BOB.uid });
  const alice = db(ALICE);
  const mine = await assertSucceeds(getDocs(query(collection(alice, "monitors"), where("owner_uid", "==", ALICE.uid))));
  assert.deepEqual(mine.docs.map((d) => d.id), ["a1"]);
  await assertSucceeds(getDocs(query(collection(alice, "monitor_state"), where("owner_uid", "==", ALICE.uid))));
  await assertSucceeds(getDocs(query(collection(alice, "history"), where("owner_uid", "==", ALICE.uid))));
  for (const name of ["monitors", "monitor_state", "history", "users"]) {
    await assertFails(getDocs(collection(alice, name)));
    await assertFails(getDocs(query(collection(alice, name), where("owner_uid", "==", BOB.uid))));
    await assertFails(getDocs(query(collection(db(ALICE, { admin: true }), name), where("owner_uid", "==", BOB.uid))));
  }
});

// ── Phase 7: an over-limit monitor can always be stopped or expired ──────
test("a monitor over a newer limit can be stopped or expired, nothing else", async () => {
  const thirteen = film(Array.from({ length: 13 }, (_, i) => sibling(i)));
  const legacy = monitor(ALICE, { id: "old", movie: thirteen });
  await seed("monitors/old", legacy);
  const me = db(ALICE);
  const stopped = { ...legacy, status: "STOPPED", stopped_at: iso(0), stopped_reason: "Stopped by you." };
  // The app writes the whole document: everything else unchanged.
  await assertSucceeds(setDoc(doc(me, "monitors/old"), stopped));
  const ended = { ...legacy, id: "old2", monitor_until: iso(-DAY) };      // one timestamp, stored and sent
  await seed("monitors/old2", ended);
  await assertSucceeds(setDoc(doc(me, "monitors/old2"),
    { ...ended, status: "EXPIRED", stopped_at: iso(0), stopped_reason: "Reached the end time you set." }));
  // Not a restart, an extension or a reshape.
  await assertFails(setDoc(doc(me, "monitors/old"), { ...stopped, status: "ACTIVE" }));
  await seed("monitors/old3", { ...legacy, id: "old3" });
  await assertFails(setDoc(doc(me, "monitors/old3"), { ...legacy, id: "old3", monitor_until: iso(5 * DAY) }));
  await assertFails(setDoc(doc(me, "monitors/old3"),
    { ...legacy, id: "old3", status: "STOPPED", movie: film(Array.from({ length: 14 }, (_, i) => sibling(i))) }));
  await assertFails(setDoc(doc(me, "monitors/old3"),
    { ...legacy, id: "old3", status: "STOPPED", notify_email: "someone@else.com" }));
  await assertFails(setDoc(doc(me, "monitors/old3"),
    { ...legacy, id: "old3", status: "STOPPED", stopped_reason: "x".repeat(501) }));
  // Not by anyone else, and not unverified.
  await assertFails(setDoc(doc(db(BOB), "monitors/old3"), { ...legacy, id: "old3", status: "STOPPED" }));
  await assertFails(setDoc(doc(db(ALICE, { verified: false }), "monitors/old3"), { ...legacy, id: "old3", status: "STOPPED" }));
  // Creation of an over-limit monitor is still refused, stopped or not.
  await assertFails(setDoc(doc(me, "monitors/new13"), monitor(ALICE, { id: "new13", movie: thirteen })));
  await assertFails(setDoc(doc(me, "monitors/new13s"), monitor(ALICE, { id: "new13s", status: "STOPPED", movie: thirteen })));
  // Deletion was never affected.
  await assertSucceeds(deleteDoc(doc(me, "monitors/old3")));
});

test("worker control, claims and outbox reject all Firebase client identities", async () => {
  for (const name of ["worker_runtime", "monitor_execution", "monitor_outbox"]) {
    const path = name + "/fixture";
    await seed(path, { owner_uid: ALICE.uid, status: "pending" });
    for (const dbRef of [env.unauthenticatedContext().firestore(), db(ALICE),
                         db(BOB), db(ALICE, { admin: true }), db(ALICE, { verified: false })]) {
      await assertFails(getDoc(doc(dbRef, path)));
      await assertFails(getDocs(query(collection(dbRef, name), where("owner_uid", "==", ALICE.uid))));
      await assertFails(setDoc(doc(dbRef, name, "new"), { owner_uid: ALICE.uid }));
      await assertFails(updateDoc(doc(dbRef, path), { status: "accepted" }));
      await assertFails(deleteDoc(doc(dbRef, path)));
    }
  }
});

let failed = 0;
for (const [name, fn] of cases) {
  await env.clearFirestore();
  try {
    await fn();
    console.log(`ok   - ${name}`);
  } catch (err) {
    failed += 1;
    console.log(`FAIL - ${name}\n       ${String(err && err.message || err).split("\n")[0]}`);
  }
}
await env.cleanup();
console.log(`\n${cases.length - failed} passed, ${failed} failed`);
assert.equal(failed, 0);
