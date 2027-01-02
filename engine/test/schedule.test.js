// How often the cinemas are really asked: the interval somebody chose, the
// hours before a show, and the day's quota. On a virtual clock with assumed
// times; engine/test/workloads.js compares versions over whole days.
const test = require('node:test'), assert = require('node:assert/strict');
const { World, V31, CURRENT, cat, show, answer } = require('./world');
const { workload } = require('./workloads');
const A = 'aaaaaaaaaaaa', B = 'bbbbbbbbbbbb', QUIET = { CONFIG: '{"catalogueDays":0}' };
const at = (...v) => v.map(c => ({ venue_code: c, venue_name: c, area: '', fmt: 'Any format' }));
const ALL_DAY = ['0930', '1015', '1340', '1420', '1645', '1740', '2010', '2145', '2305'];

// ── 2 January 2027, 1:01 AM: two minutes chosen, twelve shown ─────────────
/** One administrator, AMB and Prasads, one date, every two minutes, tickets on
 *  sale at once, two mails; the engine had idled since the evening. */
function thatNight(code, fs, open = true) {
  const w = new World('2027-01-01T22:30:00+05:30', { code, latency: fs, sourceLatency: 900 });
  w.source = q => ({ c: 200, b: answer(q.date, [{ shows: ALL_DAY.map(t => show(t, [cat(3, 'GOLD', open ? 3 : 0)])) }]) });
  w.start().run(151); w.now += 49000;
  w.save(A, { interval_minutes: 2, monitor_until: '2027-01-03T23:59:00+05:30', targets: at('AMBH', 'PRHN') }).wake(A);
  w.now = (Math.floor(w.now / 6e4) + 1) * 6e4; const seen = [w.state(A).engine.effective_minutes]; w.run(3); seen.push(w.state(A).engine.effective_minutes);
  return { w, seen };
}
test('3.1.0: two minutes became twelve within three minutes of the first check, as the owner saw it', () => {
  for (const fs of [500, 600, 700]) { const { w, seen } = thatNight(V31, fs); assert.deepEqual(seen, [2, 12], fs + ' ms'); assert.equal(w.state(A).check_count, 2); assert.equal(w.mails.length, 2); assert.equal(w.state(A).engine.reason, 'daily runtime budget'); }
});
test('now: two minutes stay two, from fast to slow answers, and are really kept', () => {
  for (const fs of [250, 500, 700, 900, 1100]) { const { w, seen } = thatNight(CURRENT, fs); assert.deepEqual(seen, [2, 2], fs + ' ms'); const n = w.asked.length; w.run(60); assert.equal(w.asked.length - n, 60, 'thirty times two cinemas'); assert.equal(w.mails.length, 2); }
});
test('finding tickets does not change the pace', () => {
  for (const fs of [500, 900]) { const pace = open => { const { w } = thatNight(CURRENT, fs, open); const n = w.asked.length; w.run(120); return w.asked.length - n; }; assert.equal(pace(true), pace(false)); }
});
test('a day of it, with slow spells and failures: near two minutes, inside the budget, nothing missed', () => {
  const now = workload({ groups: 2, seed: 2, speed: 'usual' }), old = workload({ groups: 2, seed: 2, speed: 'usual', code: V31 });
  assert.ok(now.interval_p90 <= 2.1, String(now.interval_p90)); assert.deepEqual(Object.keys(now.paces), ['1', '2']); assert.ok(now.pace_changes <= 8, String(now.pace_changes));
  assert.ok(Object.keys(old.paces).includes('12')); assert.ok(old.pace_changes > now.pace_changes);
  assert.ok(now.runtime_min_24h < 72, String(now.runtime_min_24h)); assert.deepEqual([now.missed, now.false_alerts, now.told_twice, now.unsent], [0, 0, 0, 0]); assert.equal(now.catalogue, 'complete');
});

// ── What is chosen is kept ────────────────────────────────────────────────
for (const every of [1, 2, 5, 10, 15]) for (const cinemas of [['ALUC'], ['AMBH', 'PRHN'], ['ALUC', 'AMBH', 'PRHN']]) test('every ' + every + ' minutes at ' + cinemas.length + ' cinemas', () => {
  const w = new World('2026-12-31T10:00:00+05:30', { props: { ...QUIET } }); w.source = q => ({ c: 200, b: answer(q.date, []) });
  w.save(A, { interval_minutes: every, targets: at(...cinemas), watch: { high_priority: false } }).start().run(121); assert.equal(w.asked.length, cinemas.length * (Math.floor(120 / every) + 1));
});
test('an ordinary account stays at ten minutes at least, before a show too', () => {
  const w = new World('2027-01-02T15:00:00+05:30', { props: { ...QUIET } }); w.owners['uid-owner'].customAttributes = '{}'; w.source = q => ({ c: 200, b: answer(q.date, [{ shows: [show('1920', [cat(3, 'GOLD', 0)])] }]) });
  w.save(A, { interval_minutes: 1 }).start().run(120); assert.equal(w.asked.length, 12); assert.equal(w.state(A).engine.chosen_minutes, 10);
});
test('before a 10 PM show: every five minutes until 6 PM, then every minute, then not at all', () => {
  const w = new World('2027-01-02T12:00:00+05:30', { props: { ...QUIET } }); w.source = q => ({ c: 200, b: answer(q.date, [{ shows: [show('1000', [cat(3, 'GOLD', 0)]), show('2200', [cat(3, 'GOLD', 0)])] }]) });
  w.save(A, { interval_minutes: 5, show_time: '10:00 PM' }).start().run(60 * 12); const between = (a, b) => w.asked.filter(q => q.at >= Date.parse('2027-01-02T' + a + ':00+05:30') && q.at < Date.parse('2027-01-02T' + b + ':00+05:30')).length;
  assert.equal(between('13:00', '17:00'), 48); assert.ok(between('18:05', '21:55') >= 228, String(between('18:05', '21:55'))); assert.equal(between('22:01', '23:59'), 0);
});
test('a show just after midnight has its hours before it on the evening before', () => {
  const w = new World('2027-01-01T19:00:00+05:30', { props: { ...QUIET } }); w.source = q => ({ c: 200, b: answer(q.date, [{ shows: [show('0030', [cat(3, 'GOLD', 0)])] }]) });
  w.save(A, { interval_minutes: 15, show_time: '12:30 AM' }).start().run(80); assert.equal(w.state(A).engine.high_priority, false); w.run(30); assert.equal(w.state(A).engine.high_priority, true); const n = w.asked.length; w.run(60); assert.ok(w.asked.length - n >= 58); w.run(200); const late = w.asked.length; w.run(60); assert.equal(w.asked.length, late);
});
test('a show that is not wanted brings no faster checks', () => {
  const w = new World('2027-01-02T12:00:00+05:30', { props: { ...QUIET } }); w.source = q => ({ c: 200, b: answer(q.date, [{ dimension: '2D', shows: [show('1400', [cat(3, 'GOLD', 0)])] }, { title: 'Another', code: 'ET00000009', dimension: 'DOLBY CINEMA 3D', shows: [show('1500', [cat(3, 'GOLD', 0)])] }]) });
  w.save(A, { interval_minutes: 10, show_time: '10:30 PM' }).start().run(60); assert.equal(w.asked.length, 6); assert.equal(w.state(A).engine.high_priority, false);
});
test('two watches of one interval begun at different minutes are asked in one run, and each keeps its interval', () => {
  const w = new World(undefined, { props: { ...QUIET } }); w.source = q => ({ c: 200, b: answer(q.date, []) }); w.save(A, { interval_minutes: 10, targets: at('ALUC') }).start().run(4); w.save(B, { interval_minutes: 10, targets: at('AMBH') }).run(20);
  const from = w.now; w.run(60); const mins = v => w.asked.filter(q => q.venue === v && q.at >= from).map(q => Math.floor(q.at / 6e4)); assert.deepEqual(mins('ALUC'), mins('AMBH')); assert.equal(mins('ALUC').length, 6);
});
test('one cinema and date asked once for three watches of two films, at the shortest interval', () => {
  const w = new World(undefined, { props: { ...QUIET } }); w.source = q => ({ c: 200, b: answer(q.date, []) }); const other = { ...w.fn('({})'), platform: 'bookmyshow', event_code: 'ET00000002', title: 'Other', language: 'Hindi', city: 'Hyderabad' };
  w.save(A, { interval_minutes: 10 }).save(B, { interval_minutes: 2, movie: other }).save('cccccccccccc', { interval_minutes: 5 }).start().run(61); assert.equal(w.asked.length, 31); assert.equal(Object.values(w.status().groups)[0].monitors, 3);
});

// ── The cost of a check ───────────────────────────────────────────────────
const learn = (runs, start = {}) => { const w = new World(), c = { ...start }; runs.forEach(r => w.fn('learnCost')(c, { kind: 'ask', checked: 2, fetches: 2, ...r })); return w.fn('costNow')(c); };
const price = c => c.ask + 2 * c.per;
test('one run that hangs changes the price of a check little; a lasting change is followed', () => {
  const usual = Array(60).fill({ sec: 2 }), base = price(learn(usual)); assert.ok(Math.abs(base - 2) < 0.1, String(base)); assert.ok(price(learn([...usual, { sec: 300 }])) < base * 1.04);
  const slow = price(learn([...usual, ...Array(200).fill({ sec: 6 })])); assert.ok(slow > 5, String(slow)); assert.ok(price(learn([...usual, ...Array(200).fill({ sec: 6 }), ...Array(300).fill({ sec: 2 })])) < 2.3);
});
test('the first run of all may be as slow as it likes', () => { assert.ok(price(learn([{ sec: 40 }])) < 2.1 * 1.3); });
test('mails, the catalogue and the first check after a call are used, not taken for the price of a check', () => {
  const price2 = mail => { const w = new World('2026-12-31T10:00:00+05:30', { latency: 400 }); w.source = q => ({ c: 200, b: answer(q.date, [{ shows: [show('1920', [cat(3, 'GOLD', mail ? 3 : 0)])] }]) }); w.save(A, { interval_minutes: 2 }).start(); w.wake(A); w.run(30); const c = w.prop('meta').pace.cost; assert.ok(w.status().quota.runtime_s > 30); return c.ask + c.per; };
  assert.ok(Math.abs(price2(true) - price2(false)) < 0.15, price2(true) + ' ' + price2(false));
});

// ── When it does not fit ──────────────────────────────────────────────────
const plan = (kinds, cost, extra = {}) => { const w = new World('2027-01-02T00:00:00+05:30'), g = {}; kinds.forEach(([base, high, n = 1], i) => { for (let k = 0; k < n; k++) g[i + '-' + k] = { id: i + '-' + k, date: '20270105', base, high: high === true, hours: high }; }); const p = w.fn('planQuota')(g, extra.usage || [], w.now, cost, (x, t) => (Array.isArray(x.hours) ? (h => h >= x.hours[0] && h < x.hours[1])((t - w.now) / 36e5) : !!x.hours), { ...w.fn('DEFAULTS'), ...extra.cfg }, extra.before); return { ...p, every: (b, h) => w.fn('effectiveInterval')({ base: b, high: h }, p.floor, w.fn('DEFAULTS')) }; };
const DEAR = { rest: 0.3, idle: 2, ask: 3.6, per: 0.3, start: 0.4 };
test('the chosen interval comes before the faster checks of a film with shows all day', () => {
  const p = plan([[2, [6, 23], 2]], DEAR); assert.equal(p.slowed, 'preshow'); assert.equal(p.every(2, false), 2); assert.equal(p.every(2, true), 2);
});
test('a real pre-show window of four hours keeps its minute', () => { const p = plan([[5, [18, 22], 2]], DEAR); assert.equal(p.slowed, ''); assert.equal(p.every(5, true), 1); });
test('far too much: everything waits longer, before a show less, and never more often than it was chosen', () => {
  const p = plan([[5, [18, 22], 12], [1, false, 10], [15, false, 5]], DEAR); assert.equal(p.slowed, 'chosen'); assert.ok(p.every(1, false) > 1); assert.ok(p.every(5, true) <= p.every(5, false)); assert.ok(p.every(15, false) >= 15); assert.ok(p.load <= 1.1, String(p.load));
});
test('the pace does not go to and fro around the target', () => {
  const at96 = ask => plan([[2, false, 2]], { ...DEAR, ask }, { before: [3, 3] }), at = ask => plan([[2, false, 2]], { ...DEAR, ask }, { before: [1, 1] });
  let up = 0, down = 0; for (let a = 2; a < 8; a += 0.02) { if (at(a).slowed) { up = a; break; } } for (let a = 8; a > 2; a -= 0.02) { if (!at96(a).slowed) { down = a; break; } } assert.ok(up - down > 0.1, up + ' ' + down);
});
test('nearly everything used: what is left is not starved for the sake of the target, and Google\'s limit holds', () => {
  const w = new World('2027-01-02T00:00:00+05:30'), hour = Math.floor(w.now / 36e5), used = min => Array.from({ length: 23 }, (_, i) => [hour - 23 + i, min * 60 / 23, 100, 0, 60, 0]);
  assert.ok(plan([[2, false, 2]], DEAR, { usage: used(70) }).every(2, false) <= 5); const p = plan([[2, false, 2]], DEAR, { usage: used(86) }); assert.ok(p.every(2, false) >= 15, String(p.floor)); assert.equal(p.reason, 'runtime');
});
test('requests are counted too', () => { const p = plan([[1, false, 20]], { rest: 0.01, idle: 0.01, ask: 0.01, per: 0.001 }); assert.equal(p.slowed, 'chosen'); assert.equal(p.reason, 'requests'); assert.ok(p.fetches <= 16000); });
test('slow for an hour, then well again: slowed openly, and back to the chosen interval by itself', () => {
  const t = { ms: 400 }, w = new World('2026-12-31T00:00:00+05:30', { latency: () => t.ms, props: { ...QUIET } }); w.source = q => ({ c: 200, ms: t.ms * 2, b: answer(q.date, []) }); w.save(A, { interval_minutes: 2, targets: at('AMBH', 'PRHN'), watch: { high_priority: false } }).start().run(120); assert.equal(w.state(A).engine.effective_minutes, 2);
  t.ms = 2500; w.run(240); const s = w.state(A).engine; assert.ok(s.effective_minutes > 2); assert.equal(s.chosen_minutes, 2); assert.match(s.reason, /runtime/); assert.equal(w.status().quota.slowed, 'chosen');
  t.ms = 400; w.run(60 * 14); assert.equal(w.state(A).engine.effective_minutes, 2); assert.equal(w.state(A).engine.reason, '');
});

// ── A minute with nothing to do ───────────────────────────────────────────
test('a minute in which nothing is due calls nobody; the settings are read before every request and the heartbeat stays young', () => {
  const w = new World(undefined, { props: { ...QUIET } }); w.source = q => ({ c: 200, b: answer(q.date, []) }); w.save(A, { interval_minutes: 5 }).start().run(10); const calls = [], serve = w.serve.bind(w); w.serve = (u, o) => { calls.push([Math.floor(w.now / 6e4), /runQuery/.test(u) ? 'look' : /cinemas/.test(u) ? 'ask' : 'write']); return serve(u, o); };
  let oldest = 0; const from = Math.floor(w.now / 6e4); w.run(60, () => { oldest = Math.max(oldest, w.now - Date.parse(w.status().heartbeat_at)); });
  assert.ok(new Set(calls.map(c => c[0])).size <= 26, 'minutes with a call: ' + new Set(calls.map(c => c[0])).size); calls.forEach((c, i) => { if (c[1] === 'ask') assert.ok(calls.slice(0, i).some(x => x[0] === c[0] && x[1] === 'look')); }); assert.ok(oldest <= 4 * 6e4, String(oldest / 6e4)); assert.ok(from);
});
test('a pause saved on the website is seen before the next request', () => {
  const w = new World(undefined, { props: { ...QUIET } }); w.source = q => ({ c: 200, b: answer(q.date, []) }); w.save(A, { interval_minutes: 5 }).start().run(6); const n = w.asked.length; w.save(A, { status: 'STOPPED' }).run(30); assert.equal(w.asked.length, n); assert.equal(w.status().active_monitors, 0);
});
test('a monitor whose call did not get through is found within two minutes, and within three beside another', () => {
  const w = new World(undefined, { props: { ...QUIET } }); w.source = q => ({ c: 200, b: answer(q.date, []) }); w.start().run(31); w.save(A, { interval_minutes: 15 }).run(2); assert.equal(w.asked.length, 1); w.run(2); w.save(B, { interval_minutes: 15, targets: at('AMBH') }).run(3); assert.equal(w.asked.filter(q => q.venue === 'AMBH').length, 1);
});
test('the status says what was chosen, when the next check is due and what a check costs, and nothing private', () => {
  const w = new World(undefined, { props: { ...QUIET } }); w.source = q => ({ c: 200, b: answer(q.date, []) }); w.save(A, { interval_minutes: 5 }).start().run(7); const s = w.status(), g = Object.values(s.groups)[0]; assert.equal(g.chosen_minutes, 5); assert.equal(Date.parse(g.next_at) - Date.parse(g.last_try), 300000);
  assert.ok(s.pace.ask_s > 0 && s.pace.runs.ask >= 1); assert.ok(!/owner@example|uid-owner|PRIVATE KEY|a-test-secret|aaaaaaaaaaaa/.test(JSON.stringify(s)));
});
