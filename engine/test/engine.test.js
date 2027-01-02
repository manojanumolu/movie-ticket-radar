const test = require('node:test'), assert = require('node:assert/strict');
const { World, cat, show, answer, HC } = require('./world');
const A = 'aaaaaaaaaaaa', B = 'bbbbbbbbbbbb', D = '20270102';
const from = shows => q => ({ c: 200, b: answer(q.date, [{ shows: typeof shows === 'function' ? shows(q) : shows }]) });
const quiet = { props: { CONFIG: '{"catalogueDays":0}' } };         // monitors only
const made = (o = quiet, start) => new World(start, o);
const subjects = w => w.mails.map(m => m.subject);
const alerts = w => w.mails.filter(m => !m.subject.startsWith('TicketRadar: '));

test('tickets on sale at the first check are mailed at once, and once', () => {
  const w = made(); w.source = from([show('1920', [cat(3, 'GOLD', 3)])]); w.save(A).start().run(60);
  assert.deepEqual(subjects(w), ['TICKETS ARE LIVE — Test Film at ALLU Cinemas']);
  assert.match(w.mails[0].body, /already available at the first check/); assert.equal(w.mails[0].name, 'Movie Ticket Radar'); assert.equal(w.mails[0].to, 'owner@example.com');
  assert.match(w.mails[0].body, /not which rows or seats/);
  const o = w.db.list('engine_outbox'); assert.equal(o.length, 1); assert.equal(o[0].status, 'accepted'); assert.equal(o[0].open, false);
  assert.equal(w.db.list('history').filter(h => h.kind === 'MAILED').length, 1);
});
for (const code of [1, 2, 3]) test('availability code ' + code + ' is mailed', () => {
  const w = made(); let c = 0; w.source = from(() => [show('1920', [cat(3, 'GOLD', c)])]); w.save(A).start().run(6); assert.equal(w.mails.length, 0); c = code; w.run(6); assert.equal(w.mails.length, 1);
});
test('a new session number neither hides tickets nor repeats a mail', () => {
  const w = made(); let s = 1, c = 0; w.source = from(() => [show('1920', [cat(3, 'GOLD', c)], { SessionId: String(++s) })]);
  w.save(A, { interval_minutes: 1 }).start().run(5); c = 3; w.run(60); assert.equal(w.mails.length, 1);
});
test('a price change neither hides tickets nor repeats a mail', () => {
  const w = made(); let p = 295; w.source = from(() => [show('1920', [cat(3, 'GOLD', 3, ++p)])]); w.save(A, { interval_minutes: 1 }).start().run(60); assert.equal(w.mails.length, 1); assert.match(w.mails[0].body, /₹296/);
});
test('best-seat numbers changing every minute are not news', () => {
  const w = made(); let n = 0; w.source = from(() => [show('1920', [cat(3, 'GOLD', 3, 395, { BestAvailableSeats: String(++n), CategoryRange: String(n) })])]); w.save(A, { interval_minutes: 1 }).start().run(120); assert.equal(w.mails.length, 1);
});
test('a show missing from every second answer is not a new release each time, and never sold out', () => {
  const w = made(); let n = 0; w.source = from(() => (++n % 2 ? [show('1920', [cat(3, 'GOLD', 3)])] : [])); w.save(A, { interval_minutes: 1 }).start();
  w.run(61, () => assert.notEqual((w.state(A) || { targets: { 'ALUC::Any format': {} } }).targets['ALUC::Any format'].availability, 'SOLD_OUT'));
  assert.equal(w.mails.length, 1);
});
test('a screen with an unknown code does not blind another screen', () => {
  const w = made(); w.source = from([show('1200', [cat(2, 'GOLD', 9)], { ScreenName: 'SCREEN 4', AvailStatus: '9' }), show('1100', [cat(2, 'GOLD', 3)], { ScreenName: 'SCREEN 6' })]);
  w.save(A).start().run(3); assert.equal(w.mails.length, 1); assert.match(w.mails[0].body, /SCREEN 6/); assert.doesNotMatch(w.mails[0].body, /SCREEN 4/);
});
test('unknown never becomes sold out, and keeps the last real answer', () => {
  const w = made(); let c = 9; w.source = from(() => [show('1920', [cat(3, 'GOLD', c)], { AvailStatus: String(c) })]); w.save(A, { interval_minutes: 1 }).start().run(5);
  assert.equal(w.state(A).targets['ALUC::Any format'].availability, 'UNKNOWN'); assert.equal(w.mails.length, 0);
  c = 3; w.run(3); assert.equal(w.mails.length, 1); c = 9; w.run(15); assert.equal(w.state(A).targets['ALUC::Any format'].availability, 'AVAILABLE'); c = 3; w.run(3); assert.equal(w.mails.length, 1);
});
test('a category that comes back is mailed again; flapping is held for the cooldown, not lost', () => {
  const w = made(); let c = 3; w.source = from(() => [show('1920', [cat(3, 'GOLD', c)])]); w.save(A, { interval_minutes: 1 }).start().run(3);
  c = 0; w.run(30); c = 2; w.run(3); assert.equal(w.mails.length, 2); assert.match(w.mails[1].subject, /^BACK ON SALE — GOLD/);
  c = 0; w.run(1); c = 2; w.run(1); assert.equal(w.mails.length, 2, 'within the cooldown'); w.run(12); assert.equal(w.mails.length, 3, 'told when the cooldown ends');
  let n = 0; w.source = from(() => [show('1920', [cat(3, 'GOLD', ++n % 2 ? 3 : 0)])]); w.run(120); assert.ok(w.mails.length <= 3 + 13, 'at most one a cooldown: ' + w.mails.length);
});
test('a new showtime and a newly opened category are told apart', () => {
  const w = made(); let shows = [show('1920', [cat(3, 'GOLD', 3), cat(2, 'PLATINUM', 0)])]; w.source = from(() => shows); w.save(A).start().run(6);
  shows = [show('1920', [cat(3, 'GOLD', 3), cat(2, 'PLATINUM', 1, 450)])]; w.run(6); assert.equal(subjects(w)[1], 'PLATINUM AVAILABLE — Test Film at ALLU Cinemas');
  shows = shows.concat(show('2230', [cat(3, 'GOLD', 3)])); w.run(6); assert.equal(subjects(w)[2], 'New showtime — Test Film at ALLU Cinemas'); assert.match(w.mails[2].body, /10:30 PM/); assert.doesNotMatch(w.mails[2].body, /07:20 PM/);
});
test('booking that opens after nothing was listed is a release', () => {
  const w = made(); let r = '{"ShowDetails":[]}'; w.source = () => ({ c: 200, b: r }); w.save(A).start().run(11);
  assert.equal(w.state(A).targets['ALUC::Any format'].availability, 'SHOW_NOT_AVAILABLE'); assert.equal(w.state(A).success_count > 0, true);
  r = answer(D, [{ shows: [show('1920', [cat(3, 'GOLD', 3)])] }]); w.run(6); assert.match(w.mails[0].body, /Booking just opened/);
});
test('film, version, language, format, screen, time and category are all respected', () => {
  const w = made(); const S = (t, x) => show(t, [cat(3, 'GOLD', 3), cat(2, 'PLATINUM', 3, 450)], x);
  w.source = q => ({ c: 200, b: answer(q.date, [
    { title: 'Another Film', code: 'ET00000009', shows: [S('1000')] }, { language: 'Telugu', code: 'ET00000002', shows: [S('1100')] },
    { dimension: 'DOLBY CINEMA 3D', code: 'ET00000003', shows: [S('1200'), S('1300', { ScreenName: 'SCREEN 2' }), S('2200')] }, { shows: [S('1400')] }]) });
  w.save(A, { targets: [{ venue_code: 'ALUC', venue_name: 'ALLU Cinemas', area: '', fmt: 'Dolby Cinema', screen: 'Screen 1' }], categories: ['0000000003|3D GOLD'], watch: { time_from: '1100', time_to: '1800' } }).start().run(2);
  assert.equal(w.mails.length, 1); const b = w.mails[0].body; assert.match(b, /SCREEN 1 · Dolby Cinema · 3D\n.*\n  12:00 PM · GOLD/); for (const no of ['10:00', '11:00', '01:00', '10:00 PM', '02:00', 'PLATINUM']) assert.ok(!b.includes(no), no);
});
test('20 monitors at one theatre and date cost one request a turn', () => {
  const w = made(); w.source = from([show('1920', [cat(3, 'GOLD', 0)])]); for (let i = 0; i < 20; i++) w.save('0000000000' + String(10 + i)); w.start().run(30);
  assert.equal(w.asked.length, 6); assert.equal(w.prop('plan').mons.length, 20);
});
for (const [every, n] of [[1, 60], [2, 30], [5, 12], [10, 6], [15, 4]]) test('an interval of ' + every + ' minutes is kept', () => {
  const w = made(); w.source = from([]); w.save(A, { interval_minutes: every }).start().run(60);
  assert.equal(w.asked.length, n); const gaps = w.asked.slice(1).map((q, i) => (q.at - w.asked[i].at) / 60000); gaps.forEach(g => assert.ok(Math.abs(g - every) < 0.2, 'gap ' + g));
  assert.equal(w.status().groups['ALUC-ALCC-' + D].effective_minutes, every);
});
test('an interval nobody offers becomes five minutes; so does none', () => {
  for (const bad of [3, 0, null, 'x']) { const w = made(); w.source = from([]); w.save(A, { interval_minutes: bad }).start().run(20); assert.equal(w.asked.length, 4, String(bad)); }
});
test('four hours before a show it is asked every minute, not before, and not after the show', () => {
  const w = made(quiet, '2027-01-02T14:00:00+05:30'); w.source = from([show('1920', [cat(3, 'GOLD', 0)])]); w.save(A, { interval_minutes: 10, show_time: '07:20 PM' }).start();
  w.run(80); const before = w.asked.length; assert.ok(before <= 9, 'before 15:20: ' + before); w.run(60); assert.ok(w.asked.length - before >= 58, 'in the window: ' + (w.asked.length - before));
  assert.equal(w.state(A).engine.high_priority, true); w.run(185); const late = w.asked.length; w.run(30); assert.equal(w.asked.length, late, 'nothing after the show');
});
test('the window needs no listed show: the chosen times are enough; and it can be switched off', () => {
  const count = watch => { const w = made(quiet, '2027-01-02T09:00:00+05:30'); w.source = () => ({ c: 200, b: '{"ShowDetails":[]}' }); w.save(A, { interval_minutes: 15, watch }).start().run(120); return w.asked.length; };
  assert.ok(count({ time_from: '1200', time_to: '1500' }) >= 118); assert.equal(count({ time_from: '1800', time_to: '2100' }), 8); assert.equal(count({ time_from: '1200', time_to: '1500', high_priority: false }), 8);
  assert.ok(count({ times: ['1200'], high_window_min: 60 }) < 80);
});
test('no monitor, no ticket request; and a run that checks nothing is not shown as a check', () => {
  const w = made(); w.start().run(120); assert.equal(w.asked.length, 0); assert.equal(w.status().last_ok_check_at, null); assert.equal(w.status().why, 'nothing to watch'); assert.equal(w.status().healthy, true); assert.equal(w.status().unhealthy_since, null);
});
test('a wake checks a new monitor at once; without it the next minute does', () => {
  const w = made(); w.source = from([show('1920', [cat(3, 'GOLD', 3)])]); w.start().run(1); w.now += 5000; w.save(A); const t = w.now; const r = w.wake(A);
  assert.equal(r.ok, true); assert.equal(r.valid, 1); assert.equal(w.mails.length, 1); assert.ok(w.mails[0].at - t < 30000, 'within 30 s: ' + (w.mails[0].at - t));
  const v = made(); v.source = from([show('1920', [cat(3, 'GOLD', 3)])]); v.start().run(1); v.now += 5000; v.save(A); const s = v.now; v.now = (Math.floor(v.now / 60000) + 1) * 60000; v.run(1); assert.ok(v.mails[0].at - s < 65000);
});
test('several wakes within seconds share one answer', () => {
  const w = made(); w.source = from([show('1920', [cat(3, 'GOLD', 0)])]); w.save(A).save(B).start(); w.wake(A); w.now += 3000; w.wake(B); w.now += 3000; w.wake(A); assert.equal(w.asked.length, 1);
});
test('a wake during a run does not run beside it', () => {
  const w = made(); w.save(A).start(); w.locked = true; assert.equal(w.wake(A).status, 'busy'); assert.equal(w.call('tick').status, 'busy'); assert.equal(w.asked.length, 0);
});
test('only a signed, fresh, unseen call for a saved monitor wakes the engine', () => {
  const w = made(); w.save(A).start(); const nonce = 'a'.repeat(32);
  assert.equal(w.wake(A, { sig: '0'.repeat(64) }).ok, false); assert.equal(w.wake(A, { secret: 'another-secret-of-more-than-32-chars' }).ok, false);
  assert.equal(w.wake(A, { ts: String(Math.floor(w.now / 1000) - 600) }).why, 'expired'); assert.equal(w.wake('../../x').why, 'unknown'); assert.equal(w.wake(A, { action: 'https://evil.example' }).why, 'unknown');
  assert.equal(w.asked.length, 0); assert.equal(w.wake(A, { nonce }).ok, true); assert.equal(w.wake(A, { nonce }).why, 'seen');
  for (let i = 0; i < 8; i++) w.wake(A); assert.equal(w.wake(A).why, 'busy');
  delete w.props.WAKE_SECRET; assert.equal(w.wake(A).ok, false); for (const raw of [undefined, {}, { postData: { contents: 'x' } }, { postData: { contents: '[]' } }]) assert.equal(JSON.parse(w.call('doPost', raw).t).ok, false);
});

// ── Refusals ──────────────────────────────────────────────────────────────
test('without the owner\'s decision not one request is sent', () => {
  const w = made(); w.save(A); w.call('startEngine'); w.run(30); w.wake(A); assert.equal(w.asked.length, 0); assert.equal(w.status().source.state, 'not_authorised'); assert.equal(w.state(A).held, 'stopped'); assert.equal(w.state(A).check_count, 0);
});
test('a refusal stops everything, for good, and says so', () => {
  const w = made(); let c = 200; const ok = from([show('1920', [cat(3, 'GOLD', 3)])]); w.source = q => (c === 200 ? ok(q) : { c, b: '' }); w.save(A, { interval_minutes: 1 }).start().run(5); c = 403; w.run(2); const n = w.asked.length; c = 200;
  w.run(26 * 60); w.wake(A); w.call('startEngine'); w.cache = {}; delete w.props.gate; delete w.props['gate#']; w.call('stopEngine'); w.call('startEngine'); delete w.props.plan; w.run(60);
  assert.equal(w.asked.length, n, 'not one more request'); assert.equal(w.status().source.state, 'refused'); assert.equal(w.state(A).held, 'refused'); assert.equal(w.state(A).targets['ALUC::Any format'].availability, 'AVAILABLE');
  assert.ok(subjects(w).includes('TicketRadar: BookMyShow refused: monitoring has stopped')); assert.equal(w.status().healthy, false); assert.equal(w.status().source.told, true);
  w.now += 1000; w.call('authoriseCinemaAccess'); w.run(5); assert.equal(w.asked.length, n, 'a decision alone is not enough'); w.allow(); assert.equal(w.asked.length, n + 1); w.run(2); assert.equal(w.asked.length > n + 1, true, 'after the owner\'s decision and an answer'); assert.equal(w.status().source.state, 'ok');
  c = 403; w.run(3); const m = w.asked.length; w.run(60); assert.equal(w.asked.length, m, 'a later refusal is not covered');
});
test('a refusal the older worker recorded holds the engine too, also when it cannot be understood', () => {
  for (const doc of [{ open: true, refused_at: '2026-12-31T02:42:24+05:30', reason: 'HTTP 403, refused by BookMyShow' }, { open: true, last_429_at: '2026-12-31T02:42:24+05:30', reason: 'HTTP 403, refused' }, { open: true, refused_at: 'nonsense', reason: 'HTTP 403' }]) {
    const w = made(); w.db.set('worker_runtime/bookmyshow_cooldown', doc); w.props.ACCESS_ALLOWED_AT = '2026-12-31T01:00:00+05:30'; w.save(A).start().run(30); assert.equal(w.asked.length, 0); assert.equal(w.status().source.state, 'refused');
  }
  const w = made(); w.db.set('worker_runtime/bookmyshow_cooldown', { open: true, refused_at: '2026-12-31T02:42:24+05:30', reason: 'HTTP 403, refused by BookMyShow' }); w.save(A).start().run(2); assert.ok(w.asked.length, 'a decision made after it covers it');
});
test('after a refusal in a parallel batch nothing more is asked; before proof only one thing is', () => {
  const w = made(); const t = ['ALUC', 'AMBH', 'PRHN'].map(v => ({ venue_code: v, venue_name: v, area: '', fmt: 'Any format' })); w.save(A, { targets: t, date_codes: [D, '20270103', '20270104'] }); w.source = () => ({ c: 403, b: '' }); w.start().run(30); assert.equal(w.asked.length, 1);
  const v = made(); let bad = false; v.source = q => (bad ? { c: 403, b: '' } : from([])(q)); v.save(A, { targets: t, date_codes: [D, '20270103', '20270104'] }).start().run(6); const n = v.asked.length; assert.ok(n >= 9); bad = true; v.run(30); assert.ok(v.asked.length - n <= 4, 'one batch at most');
});
test('HTTP 429 waits as long as asked, then asks one thing', () => {
  const w = made(); let wait = false; const t = ['ALUC', 'AMBH', 'PRHN'].map(v => ({ venue_code: v, venue_name: v, area: '', fmt: 'Any format' })); w.source = q => (wait ? { c: 429, b: '', h: { 'Retry-After': '3600' } } : from([])(q)); w.save(A, { interval_minutes: 1, targets: t }).start().run(5);
  wait = true; w.run(1); const at = w.now, n = w.asked.length; w.run(5); assert.equal(w.asked.length, n); assert.equal(w.state(A).held, 'paused'); assert.equal(w.status().source.state, 'rate_limited'); wait = false; w.run(80);
  const next = w.asked.slice(n); assert.ok(next[0].at - at >= 58 * 60000, 'waited ' + (next[0].at - at) / 60000); assert.ok(next[1].at > next[0].at, 'one probe first'); assert.equal(w.status().source.state, 'ok'); assert.equal(w.prop('gate').strikes, 0);
});
test('web pages instead of data, three in a row, count as a refusal', () => {
  const w = made(); w.source = () => ({ c: 200, b: '<html><title>BookMyShow</title></html>' }); w.save(A, { interval_minutes: 1 }).start().run(300); assert.equal(w.asked.length, 3); assert.equal(w.status().source.state, 'refused');
});

// ── Failures that pass ────────────────────────────────────────────────────
test('server errors back off, and one good answer resets the count', () => {
  const w = made(); let c = 0; const ok = from([show('1920', [cat(3, 'GOLD', 0)])]); w.source = q => (c ? { c, b: '' } : ok(q)); w.save(A, { interval_minutes: 1 }).start().run(3); const gaps = [];
  for (let k = 0; k < 5; k++) { c = 500; w.run(1); const t = w.asked.at(-1).at, n = w.asked.length; c = 0; w.run(5); gaps.push(Math.round((w.asked[n].at - t) / 60000)); }
  assert.deepEqual(gaps, [1, 1, 1, 1, 1]); c = 500; const n = w.asked.length; w.run(180); assert.ok(w.asked.length - n < 14, 'asked ' + (w.asked.length - n) + ' times in 3 h'); assert.equal(w.state(A).consecutive_errors > 0, true); assert.match(w.state(A).last_error, /HTTP 500/);
  assert.notEqual(w.state(A).targets['ALUC::Any format'].availability, 'AVAILABLE'); c = 0; w.run(80); assert.equal(w.state(A).consecutive_errors, 0); assert.equal(w.state(A).last_error, ''); assert.equal(w.prop('gate').streak, 0);
});
test('one theatre that fails does not hold back another', () => {
  const w = made(); w.source = q => (q.venue === 'AMBH' ? { c: 500, b: '' } : from([show('1920', [cat(3, 'GOLD', 3)])])(q)); w.save(A, { interval_minutes: 1 }).save(B, { interval_minutes: 1, targets: [{ venue_code: 'AMBH', venue_name: 'AMB Cinemas', area: '', fmt: 'Any format' }] }).start().run(60);
  assert.ok(w.asked.filter(q => q.venue === 'ALUC').length >= 55, String(w.asked.filter(q => q.venue === 'ALUC').length)); assert.ok(w.asked.filter(q => q.venue === 'AMBH').length <= 9); assert.equal(w.mails.length, 1);
});
test('an address that times out inside a batch costs the others one turn at most', () => {
  const w = made(); const t = ['ALUC', 'AMBH', 'PRHN'].map(v => ({ venue_code: v, venue_name: v, area: '', fmt: 'Any format' })); let bad = false; w.source = q => (bad && q.venue === 'AMBH' ? { throws: 'Timeout: x', ms: 10000 } : from([])(q)); w.save(A, { interval_minutes: 5, targets: t }).start().run(11); bad = true; w.run(12);
  const g = w.status().groups; assert.equal(g['ALUC-ALCC-' + D].state, 'ok'); assert.equal(g['PRHN-PRSD-' + D].state, 'ok'); assert.equal(g['AMBH-ASMB-' + D].state, 'unavailable'); assert.equal(w.status().source.state, 'ok');
});
test('unreadable answers keep what was known, back off, and warn the owner once', () => {
  const w = made(); let bad = false; w.source = q => (bad ? { c: 200, b: '{"Shows":[]}' } : from([show('1920', [cat(3, 'GOLD', 3)])])(q)); w.save(A, { interval_minutes: 1 }).start().run(3); bad = true; const n = w.asked.length; w.run(300); assert.ok(w.asked.length - n < 16);
  assert.equal(w.state(A).targets['ALUC::Any format'].availability, 'AVAILABLE'); assert.equal(w.status().groups['ALUC-ALCC-' + D].state, 'unreadable'); assert.equal(subjects(w).filter(s => /can no longer be read/.test(s)).length, 1); assert.equal(w.status().healthy, false); assert.match(w.status().why, /no valid answer since/);
});

// ── Firestore ─────────────────────────────────────────────────────────────
test('Firestore away: alerts go out for a few minutes only, once, and are recorded later', () => {
  const w = made(); let c = 0; w.source = from(() => [show('1920', [cat(3, 'GOLD', c)])]); w.save(A, { interval_minutes: 1 }).start().run(5); w.fsDown = true; c = 3; w.run(4); assert.equal(w.mails.length, 1);
  w.run(10); const n = w.asked.length; w.run(120); assert.equal(w.asked.length, n, 'nothing asked on old settings'); assert.equal(w.mails.length, 1); assert.ok(w.now - Date.parse(w.status().heartbeat_at) > 100 * 6e4, 'no heartbeat reaches Firestore: the watchdog hears silence');
  w.fsDown = false; w.run(15); assert.equal(w.mails.length, 1, 'not sent twice'); const o = w.db.list('engine_outbox'); assert.equal(o.length, 1); assert.equal(o[0].status, 'accepted'); assert.equal(w.db.list('engine_events').length, 1); assert.equal(w.state(A).targets['ALUC::Any format'].availability, 'AVAILABLE');
});
test('Firestore away without the working copies: no memory, no alert', () => {
  const w = made(); let c = 0; w.source = from(() => [show('1920', [cat(3, 'GOLD', c)])]); w.save(A, { interval_minutes: 1 }).start().run(5); w.fsDown = 'throw'; w.cache = {}; c = 3; w.run(5); assert.equal(w.mails.length, 0); w.fsDown = false; w.run(3); assert.equal(w.mails.length, 1);
});
test('a key Google refuses is told to the owner; nothing is asked', () => {
  const w = made(); w.keyRefused = true; w.save(A).start().run(30); assert.equal(w.asked.length, 0); assert.ok(subjects(w).some(s => /cannot read its settings/.test(s))); assert.equal(w.status(), null, 'nothing says it is well');
});
test('one failed minute is no alarm; a catalogue that cannot be saved holds up nothing', () => {
  const w = made(); w.source = from([show('1920', [cat(3, 'GOLD', 0)])]); w.save(A, { interval_minutes: 1 }).start().run(20); w.fsDown = true; w.run(3); w.fsDown = false; w.run(20); assert.equal(w.status().healthy, true);
  const v = new World(); v.source = from([show('1920', [cat(3, 'GOLD', 3)])]); const h = v.db.handle.bind(v.db); v.db.handle = (u, o) => (u.endsWith(':commit') && o.payload.includes('/engine_catalogue/') ? { c: 500, b: '{}' } : h(u, o)); v.save(A).start().run(30); assert.equal(v.mails.length, 1); assert.equal(v.status().mode, 'ok'); assert.equal(v.status().healthy, true);
});
test('a bug that hits one monitor holds back no other, and is told as a failure', () => {
  const w = made(); w.source = from([show('1920', [cat(3, 'GOLD', 0)])]); w.save(A).save(B).start().run(5);
  const digest = w.ctx.Utilities.computeDigest; w.ctx.Utilities.computeDigest = (x, s, c) => { if (s.includes(A)) throw new Error('x'); return digest(x, s, c); };
  w.source = from([show('1920', [cat(3, 'GOLD', 3)])]); w.run(40);
  assert.equal(alerts(w).length, 1, 'the other one is mailed'); assert.equal(w.status().healthy, false); assert.equal(w.status().failing, 'x'); assert.ok(w.now - Date.parse(w.status().unhealthy_since) > 30 * 6e4, 'since the first failure, across the idle minutes between');
  w.ctx.Utilities.computeDigest = digest; w.run(20); assert.equal(alerts(w).length, 2, 'found again once the bug is gone'); assert.deepEqual([w.status().healthy, w.status().failing, w.status().unhealthy_since], [true, '', null]);
});
test('working copies that vanish are read again, without a second mail', () => {
  const w = made(); w.source = from([show('1920', [cat(3, 'GOLD', 3)])]); w.save(A, { interval_minutes: 1 }).start().run(60, () => { w.cache = {}; }); assert.equal(w.mails.length, 1);
});
test('one record that cannot be saved does not hold back another monitor', () => {
  const w = made(); w.source = from([show('1920', [cat(3, 'GOLD', 3)])]); w.save(A).save(B); const h = w.db.handle.bind(w.db); w.db.handle = (u, o) => (u.endsWith(':commit') && o.payload.includes('monitor_state/' + A) ? { c: 400, b: '{"error":{"status":"INVALID_ARGUMENT"}}' } : h(u, o));
  w.start().run(3); assert.equal(w.mails.length, 1); assert.equal(w.db.list('engine_outbox')[0].monitor_id, B); w.db.handle = h; w.run(6); assert.equal(w.mails.length, 2);
});

// ── The person changes something meanwhile ────────────────────────────────
for (const [what, change] of [['paused', w => w.save(A, { status: 'STOPPED', paused_at: 'x' })], ['deleted', w => w.db.del('monitors/' + A)], ['turned into another watch', w => w.save(A, { date_codes: ['20270105'] })]]) test('a monitor ' + what + ' while it is being checked gets no mail', () => {
  const w = made(); w.save(A).start(); w.source = q => { if (q.date === D) change(w); return from(q.date === D ? [show('1920', [cat(3, 'GOLD', 3)])] : [])(q); }; w.run(5); assert.equal(w.mails.length, 0); assert.equal(w.db.list('engine_outbox').length, 0); if (what === 'deleted') assert.equal(w.state(A), null);
});
test('a monitor paused after the finding and before the mail gets none', () => {
  const w = made(); w.source = from([show('1920', [cat(3, 'GOLD', 3)])]); w.save(A).start(); w.db.beforeCommit = b => { if (b.writes.some(x => x.update && /engine_outbox/.test(x.update.name) && x.updateMask)) { w.db.beforeCommit = null; w.save(A, { status: 'STOPPED' }); } }; w.run(5); assert.equal(w.mails.length, 0); assert.equal(w.db.list('engine_outbox')[0].status, 'cancelled');
});
test('pause and resume: no old mail again, and what opened meanwhile is told', () => {
  const w = made(); let p = 0; w.source = from(() => [show('1920', [cat(3, 'GOLD', 3), cat(2, 'PLATINUM', p)])]); w.save(A).start().run(6); w.save(A, { status: 'STOPPED' }); w.run(10); const n = w.asked.length; w.run(20); assert.equal(w.asked.length, n); p = 3; w.save(A, { status: 'ACTIVE' }); w.run(6); assert.deepEqual(subjects(w).slice(1), ['PLATINUM AVAILABLE — Test Film at ALLU Cinemas']);
});
test('another interval or a later end does not repeat a mail; another date starts anew', () => {
  const w = made(); w.source = from([show('1920', [cat(3, 'GOLD', 3)])]); w.save(A).start().run(6); w.save(A, { interval_minutes: 1 }); w.run(6); w.save(A, { monitor_until: '2027-01-20T10:00:00+05:30' }); w.run(6); assert.equal(w.mails.length, 1); w.save(A, { date_codes: ['20270103'] }); w.run(6); assert.equal(w.mails.length, 2); w.save(A, { date_codes: [D] }); w.run(6); assert.equal(w.mails.length, 3);
});
test('an end time that is reached ends the monitor, and nothing starts it again', () => {
  const w = made(); w.source = from([]); w.save(A, { monitor_until: '2026-12-31T06:20:00+05:30' }).start().run(60); assert.equal(w.db.get('monitors/' + A).status, 'EXPIRED'); const n = w.asked.length; assert.ok(n <= 5); w.run(120); w.wake(A); assert.equal(w.asked.length, n); assert.equal(w.db.list('history').filter(h => h.kind === 'EXPIRED').length, 1);
});

// ── Whose monitor it is ───────────────────────────────────────────────────
test('mail goes to the owner\'s verified account address, whatever the document says', () => {
  const w = made(); w.source = from([show('1920', [cat(3, 'GOLD', 3)])]); w.save(A, { notify_email: 'stranger@example.net' }).start().run(3); assert.deepEqual(w.mails.map(m => m.to), ['owner@example.com']);
});
test('no account, an unverified or disabled one: not monitored, and the card says why', () => {
  for (const [who, why] of [[undefined, /no account/], [{ email: 'x@example.com', emailVerified: false }, /not verified/], [{ email: 'x@example.com', emailVerified: true, disabled: true }, /disabled/]]) {
    const w = made(); if (who) w.owners['uid-x'] = who; w.save(A, { owner_uid: 'uid-x' }).start().run(10); assert.equal(w.asked.length, 0); assert.match(w.state(A).last_error, why);
  }
});
test('an ordinary account keeps ten minutes or more, and no category watch', () => {
  const w = made(); w.owners['uid-x'] = { email: 'x@example.com', emailVerified: true }; w.source = from([show('1920', [cat(3, 'GOLD', 3)])]); w.save(A, { owner_uid: 'uid-x', interval_minutes: 1, categories: ['PLATINUM'], watch: { high_priority: false } }).start().run(30); assert.equal(w.asked.length, 3); assert.equal(w.mails.length, 1);
});
test('a document out of bounds is left out by itself', () => {
  const bad = [{ date_codes: ['x'] }, { targets: [] }, { targets: 'x' }, { movie: null }, { monitor_until: 'never' }, { monitor_until: '2030-01-01T00:00:00+05:30' }, { targets: [{ venue_code: 'https://evil.example', venue_name: 'x' }] }, { engine: 'v2' }];
  for (const b of bad) { const w = made(); w.save(A, b).save(B).start().run(3); assert.ok(w.asked.every(q => q.venue === 'ALUC' && q.date === D)); assert.equal(w.prop('plan').mons.length, 1, JSON.stringify(b)); }
});
test('a theatre without a known company code is said to be unsupported; one the owner adds is asked for', () => {
  const w = made(); const t = [{ venue_code: 'ACAS', venue_name: 'AAA Cinemas', area: '', fmt: 'Any format' }]; w.save(A, { targets: t }).start().run(3); assert.match(w.state(A).last_error, /none of its theatres is supported yet: AAA Cinemas/); assert.equal(w.asked.length, 0);
  w.db.set('engine_venues/ACAS', { company_code: 'EVIL&x=1', name: 'AAA' }); w.save(A); w.run(3); assert.equal(w.asked.length, 0); w.db.set('engine_venues/ACAS', { company_code: 'TEST', name: 'AAA Cinemas' }); w.save(A); w.run(3); assert.equal(w.asked[0].company, 'TEST'); assert.equal(w.status().venues.ACAS.state, 'unverified');
});

// ── Mail ──────────────────────────────────────────────────────────────────
test('mail that fails is tried again after 1, 5 and 15 minutes, then given up openly', () => {
  const w = made(); let down = true; const tries = []; w.mailFails = m => { if (m.subject.startsWith('TicketRadar: ')) return false; tries.push(w.now); return down; }; w.source = from([show('1920', [cat(3, 'GOLD', 3)])]); w.save(A).start().run(4); assert.equal(w.db.list('engine_outbox')[0].status, 'retry'); assert.match(w.state(A).last_email_error, /Mail/); down = false; w.run(10); assert.equal(alerts(w).length, 1); assert.equal(w.state(A).last_email_error, '');
  const v = made(); v.mailFails = m => !m.subject.startsWith('TicketRadar: '); v.source = w.source; v.save(A).start().run(90); assert.equal(v.db.list('engine_outbox')[0].status, 'failed'); assert.equal(v.db.list('engine_outbox')[0].attempts, 4); assert.equal(v.mails.filter(m => /alert email failed/.test(m.subject)).length, 1);
});
test('mails that wait for the next day\'s quota are not looked up one by one, and still go out then', () => {
  const w = made(); w.mailDay = Math.floor(w.now / 864e5); w.quota = 10; w.source = from([show('1920', [cat(3, 'GOLD', 3)])]); for (let i = 0; i < 8; i++) w.save('aaaaaaaaaaa' + i, { interval_minutes: 15 }); w.start().run(5); assert.equal(w.mails.length, 0); w.run(30);
  const n = w.db.reads; w.run(30); assert.ok(w.db.reads - n < 8 * 12, 'reads ' + (w.db.reads - n)); assert.equal(w.db.list('engine_outbox').length, 8); w.quota = 60; w.run(40); assert.equal(w.mails.length, 8); w.run(60); assert.equal(w.mails.length, 8);
});
test('the last ten mails of the day are kept for warnings; the alert waits for the next day\'s quota', () => {
  const w = made(); w.mailDay = Math.floor(w.now / 864e5); w.quota = 10; w.source = from([show('1920', [cat(3, 'GOLD', 3)])]); w.save(A).start().run(10); assert.equal(w.mails.length, 0); assert.match(w.db.list('engine_outbox')[0].error, /quota/); w.quota = 50; w.run(40); assert.equal(w.mails.length, 1);
});
test('reminders while tickets stay: only when asked for, spaced, and never from the reserve', () => {
  const w = made(); w.source = from([show('1920', [cat(3, 'GOLD', 3)])]); w.save(A, { interval_minutes: 5, watch: { repeat_minutes: 30 } }).start().run(125); assert.ok(w.mails.length >= 4 && w.mails.length <= 5, String(w.mails.length)); assert.match(w.mails[1].subject, /^Still available/); w.quota = 40; w.run(60); assert.ok(w.db.list('engine_outbox').some(o => o.status === 'cancelled')); assert.equal(w.quota, 40);
});
test('a mail cannot carry markup or a foreign link from the source', () => {
  const w = made(); w.source = q => ({ c: 200, b: answer(q.date, [{ shows: [show('1920', [cat(3, '<script>x</script>', 3)], { ScreenName: '"><img src=x>' })] }]) }); w.save(A).start().run(2); const h = w.mails[0].htmlBody; assert.ok(!h.includes('<script') && !h.includes('<img')); for (const m of h.matchAll(/href="([^"]+)"/g)) assert.ok(m[1].startsWith('https://in.bookmyshow.com/'));
});

// ── Crashes ───────────────────────────────────────────────────────────────
test('killed at any step, the alert still goes out: once, or twice with the second marked', () => {
  const scene = kill => { const w = made(); let c = 0; w.source = from(() => [show('1920', [cat(3, 'GOLD', c)])]); w.save(A, { interval_minutes: 1 }).start().run(3); c = 3; w.step = 0; w.killAt = kill; const died = w.call('tick').killed; w.killAt = null; w.now += 60000; w.run(40); return { w, died }; };
  let twice = 0, once = 0;
  for (let k = 1; k < 40; k++) { const { w, died } = scene(k); if (!died) break; const s = alerts(w).map(m => m.subject); assert.ok(s.length === 1 || (s.length === 2 && s[1].startsWith('[Possible repeat] ')), 'step ' + k + ' (' + died + '): ' + s.join(' | ')); if (s.length === 2) twice++; else once++; const o = w.db.list('engine_outbox'); assert.equal(o.length, 1); assert.equal(o[0].status, 'accepted', 'step ' + k); }
  assert.ok(once >= 12, 'steps tried ' + once); assert.ok(twice >= 1 && twice <= 3, 'only around the send itself: ' + twice);
  const after = scene('after mail'); assert.equal(after.died, 'after mail'); assert.equal(alerts(after.w).length, 2); assert.match(alerts(after.w)[1].body, /You may have had this email already/);
});
test('killed twice around the send, it is left as uncertain and told, not sent for ever', () => {
  const w = made(); w.source = from([show('1920', [cat(3, 'GOLD', 3)])]); w.save(A).start(); w.killAt = 'after mail'; w.run(5); w.killAt = 'after mail'; w.run(20); w.run(60); assert.equal(alerts(w).length, 2); assert.equal(w.db.list('engine_outbox')[0].status, 'uncertain'); assert.ok(w.mails.some(m => /could not be confirmed/.test(m.subject)));
});
test('a crashed run is counted, and the next one goes on by itself', () => {
  const w = made(); w.source = from([]); w.save(A).start(); w.killAt = 'before fetch'; w.run(3); assert.equal(w.status().crashed_runs, 1); assert.ok(w.asked.length >= 1);
});

// ── Two copies, triggers, alarm ───────────────────────────────────────────
test('a second copy of the engine stands by, and takes over when the first is gone', () => {
  const w = made(); w.source = from([show('1920', [cat(3, 'GOLD', 3)])]); w.save(A).start().run(6); const mine = { props: w.props, cache: w.cache }; w.props = { ...mine.props, plan: '', 'plan#': '0', meta: '', groups: '', gate: '', tally: '' }; w.cache = {}; w.scriptId = 'script-b'; const n = w.asked.length; w.run(5); assert.equal(w.asked.length, n); assert.equal(w.mails.length, 1);
  w.run(20); assert.ok(w.asked.length > n, 'the first one\'s lease ran out'); assert.equal(w.mails.length, 1, 'no second mail for the same tickets');
});
test('a lost trigger is put back; a deliberate stop is left alone', () => {
  const w = made(); w.source = from([]); w.save(A).start().run(5); w.triggers = w.triggers.filter(t => t.getHandlerFunction() !== 'tick'); w.call('guard'); assert.equal(w.triggers.length, 2); w.triggers = w.triggers.filter(t => t.getHandlerFunction() !== 'guard'); w.run(65); assert.equal(w.triggers.length, 2);
  w.triggers = []; const beat = w.status().heartbeat_at; w.run(60); assert.equal(w.status().heartbeat_at, beat, 'with both gone nothing runs: the watchdog hears silence'); w.wake(A); assert.equal(w.triggers.length, 2, 'the website\'s call puts them back');
  w.call('stopEngine'); w.call('guard'); assert.equal(w.wake(A).why, 'stopped'); assert.equal(w.triggers.length, 0); w.call('tick'); assert.equal(w.asked.length > 0, true);
});
test('starting twice makes no second pair of triggers', () => { const w = made(); w.start(); w.start(); assert.deepEqual(w.triggers.map(t => [t.getHandlerFunction(), t.every]), [['tick', 1], ['guard', 360]]); });
test('the set-up check asks no cinema and never prints a secret', () => {
  const w = made(); const out = [...w.call('checkSetup')].join('\n'); assert.equal(w.asked.length, 0); assert.doesNotMatch(out, /FIX/); assert.doesNotMatch(out + w.logs.join('\n'), /PRIVATE KEY|a-test-secret/); assert.equal(w.mails.length, 1);
});
test('one theatre by hand: held without the owner\'s decision, one request with it, no mail', () => {
  const w = made(); w.source = from([show('1920', [cat(3, 'GOLD', 3)])]); w.call('verifyOneTheatre'); assert.equal(w.asked.length, 0); assert.match(w.logs.at(-1), /Not asked/); w.now += 1000; w.call('authoriseCinemaAccess'); w.now += 1000; w.call('verifyOneTheatre'); assert.equal(w.asked.length, 1); assert.match(w.logs.at(-1), /VERDICT: ANSWERED/); assert.equal(w.mails.length, 0);
  w.source = () => ({ c: 403, b: '' }); w.now += 1000; w.call('verifyOneTheatre'); w.now += 1000; w.call('verifyOneTheatre'); assert.equal(w.asked.length, 2);
});
test('logs name no address and no whole monitor id', () => {
  const w = made(); w.source = from([show('1920', [cat(3, 'GOLD', 3)])]); w.save(A).start().run(5); w.fsDown = true; w.run(15); const l = w.logs.join('\n'); assert.doesNotMatch(l, /@example\.com/); assert.ok(!l.includes(A));
});

// ── Setting it up, stopping it, starting it ───────────────────────────────
const others = w => JSON.stringify(Object.keys(w.db.docs).filter(p => !p.startsWith('engine_')).sort().map(p => [p, w.db.docs[p]]));
test('step by step: nothing is asked before the owner\'s decision, one answered request and a start', () => {
  const w = new World(); w.source = from([show('1920', [cat(3, 'GOLD', 3)])]); w.save(A); const last = () => w.logs.at(-1);
  w.call('startEngine'); w.run(400); assert.equal(w.asked.length, 0, 'started, not allowed');
  w.call('authoriseCinemaAccess'); w.run(400); assert.equal(w.asked.length, 0, 'started and allowed, not proven: neither monitors nor catalogue'); assert.equal(w.status().source.state, 'not_authorised');
  w.call('verifyOneTheatre'); assert.equal(w.asked.length, 0); assert.match(last(), /stopEngine first/);
  w.call('stopEngine'); assert.equal(w.status().mode, 'stopped'); w.call('verifyOneTheatre'); assert.equal(w.asked.length, 1); assert.match(last(), /VERDICT: ANSWERED\n/); w.run(400); assert.equal(w.asked.length, 1, 'an answer starts nothing'); assert.equal(w.mails.length, 0);
  w.call('startEngine'); assert.match(last(), /the test request was answered[\s\S]*catalogue is off/); w.run(400); assert.ok(w.asked.length > 60); assert.ok(w.asked.slice(1).every(q => q.venue === 'ALUC' && q.date === D), 'the monitor only'); assert.equal(w.status().catalogue.state, 'off'); assert.equal(w.db.get('engine_catalogue/index'), null);
  w.call('startCatalogue'); w.run(30); assert.ok(w.asked.some(q => q.venue === 'PRHN')); const n = w.asked.length; w.call('stopCatalogue'); w.call('stopEngine'); w.run(400); assert.equal(w.asked.length, n);
});
test('a test request that is refused, fails or shows nothing opens nothing; the next decision needs a new one', () => {
  for (const r of [{ c: 403, b: '' }, { c: 500, b: '' }, { c: 200, b: '<html>' }, { c: 200, b: '{"ShowDetails":[]}' }]) { const w = new World(); w.source = () => r; w.save(A).allow(); assert.equal(w.asked.length, 1); w.run(60); assert.equal(w.asked.length, 1, JSON.stringify(r)); }
  const w = new World(); w.source = from([show('1920', [cat(3, 'GOLD', 3)])]); w.save(A).allow().run(10); w.now += 5000; w.call('authoriseCinemaAccess'); const n = w.asked.length; w.run(60); assert.equal(w.asked.length, n);
});
test('in the evening the test request asks for tomorrow', () => {
  const w = new World('2026-12-31T21:00:00+05:30'); w.allow(); assert.equal(w.asked[0].date, '20270101'); const v = new World('2026-12-31T12:00:00+05:30'); v.allow(); assert.equal(v.asked[0].date, '20261231');
});
test('a stop during a run ends it before the next request and the next mail, and the run cannot undo it', () => {
  const w = made(); w.save(A, { interval_minutes: 1, date_codes: Array.from({ length: 9 }, (_, i) => '2027010' + (i + 1)), monitor_until: '2027-01-10T00:00:00+05:30' }).start().run(3); const n = w.asked.length;
  // The hourly look after the triggers is due in the very run that is stopped.
  const meta = w.prop('meta'); meta.guardAt = 0; w.props.meta = JSON.stringify(meta); Object.keys(w.props).filter(k => k.startsWith('meta#')).forEach(k => delete w.props[k]);
  let stopped = false; w.source = q => { if (!stopped) { stopped = true; w.call('stopEngine'); } return from([show('1920', [cat(3, 'GOLD', 3)])])(q); }; w.run(2);
  assert.ok(w.logs.some(l => /its last run is still ending/.test(l))); assert.ok(w.asked.length - n <= 4, 'the batch already sent, no other'); assert.equal(w.triggers.length, 0); assert.equal(w.mails.length, 0); w.run(30); assert.equal(w.mails.length, 0);
  w.call('startEngine'); w.run(15); assert.ok(alerts(w).length >= 1, 'what was found is told after a start');
});
test('permission taken back during a run ends the asking at once', () => {
  const w = made(); w.save(A, { interval_minutes: 1, date_codes: Array.from({ length: 9 }, (_, i) => '2027010' + (i + 1)), monitor_until: '2027-01-10T00:00:00+05:30' }).start().run(3); const n = w.asked.length; let done = false;
  w.source = q => { if (!done) { done = true; w.call('withdrawCinemaAccess'); } return { c: 200, b: '{"ShowDetails":[]}' }; }; w.run(30); assert.ok(w.asked.length - n <= 4); assert.equal(w.triggers.length, 2);
});
const watched = w => { const calls = [], h = w.db.handle.bind(w.db); w.db.handle = (u, o) => { calls.push({ what: u.slice(u.lastIndexOf(':')), body: JSON.parse(o.payload || '{}') }); return h(u, o); }; return calls; };
const stored = w => JSON.stringify([w.db.docs, w.db.ver, w.db.writes]);
test('the set-up check never creates, changes or deletes a document, whatever is there and whatever state the engine is in', () => {
  const full = w => { w.source = from([show('1920', [cat(3, 'GOLD', 3)])]); w.save(A); for (const [p, v] of [['engine_runtime/setup-check', { keep: 'me' }], ['engine_runtime/lease', { holder: 'somebody', until: '2030-01-01T00:00:00+05:30' }], ['engine_runtime/gate', { why: 'x' }], ['history/x', { kind: 'EMAIL' }], ['worker_runtime/bookmyshow_cooldown', { open: true, reason: 'HTTP 403' }]]) w.db.set(p, v); };
  const states = {
    'an empty project': () => {}, 'documents everywhere, one of them under the name an earlier check removed': full,
    'after a stop': w => { w.source = from([]); w.save(A).start().run(5); w.call('stopEngine'); full(w); },
    'started, allowed and proven': w => { w.source = from([]); w.save(A).start().run(30); w.db.set('engine_runtime/setup-check', { keep: 'me' }); },
    'a wrong setting': w => { full(w); w.props.CONFIG = '{'; w.props.WAKE_SECRET = 'short'; },
    'accounts that cannot be looked up': w => { full(w); w.idDown = true; }, 'no mail': w => { full(w); w.mailFails = () => true; },
  };
  for (const [name, prepare] of Object.entries(states)) {
    const w = new World(); prepare(w); const calls = watched(w), before = stored(w), asked = w.asked.length, triggers = w.triggers.length, desired = w.props.desired;
    w.call('checkSetup'); w.now += 60000; w.cache = {}; w.call('checkSetup');
    assert.equal(stored(w), before, name); assert.ok(calls.length >= 2, name); assert.ok(calls.every(c => c.what === ':batchGet' && !c.body.newTransaction && !c.body.writes), name + ': ' + calls.map(c => c.what));
    assert.deepEqual([w.asked.length, w.triggers.length, w.props.desired], [asked, triggers, desired], name);
  }
});
test('the set-up check says what is ready, what is not, and what it does not check', () => {
  const w = new World(); const out = [...w.call('checkSetup')]; assert.ok(!out.some(l => l.startsWith('FIX'))); for (const said of [/^OK .*Firestore can be read/, /^NOTE .*right to save records is not checked here/, /^NOTE .*stopped/, /^NOTE .*not allowed yet/, /^NOTE .*catalogue is off/]) assert.ok(out.some(l => said.test(l)), String(said));
  w.run(60); assert.equal(w.asked.length, 0);
  w.db.handle = () => ({ c: 403, b: '{"error":{"status":"PERMISSION_DENIED"}}' }); assert.ok([...w.call('checkSetup')].some(l => /^FIX .*Cloud Datastore User/.test(l)));
});
test('a store opened for reading sends no write of any kind', () => {
  const w = new World(); w.db.set('engine_runtime/x', { a: 1 }); const db = w.fn('openStore')({ ...w.props }, true), calls = watched(w), before = stored(w);
  for (const write of [{ c: 'engine_runtime', id: 'x', del: true }, { c: 'engine_runtime', id: 'x', fields: { a: 2 } }, { c: 'engine_runtime', id: 'y', create: true, fields: {} }, { c: 'engine_runtime', id: 'x', exists: true, mask: ['a'], fields: { a: 2 } }]) {
    assert.throws(() => db.commit([write]), /reading only/); assert.throws(() => db.txn([['engine_runtime', 'x']], () => [write]), /reading only/);
  }
  assert.equal(calls.length, 0, 'refused before anything is sent'); assert.equal(db.getMany([['engine_runtime', 'x']])['engine_runtime/x'].a, 1); assert.equal(Object.keys(db.query('engine_runtime', [], 5)).length, 1); assert.equal(stored(w), before);
});
test('the right to save is checked by the test request, before it asks: without it nothing is asked, then or later', () => {
  const w = new World(); w.source = from([show('1920', [cat(3, 'GOLD', 3)])]); w.save(A); const h = w.db.handle.bind(w.db); let denied = true; w.db.handle = (u, o) => (denied && u.endsWith(':commit') ? { c: 403, b: '{"error":{"status":"PERMISSION_DENIED"}}' } : h(u, o));
  w.call('authoriseCinemaAccess'); w.call('verifyOneTheatre'); assert.match(w.logs.at(-1), /^.*Not asked: the engine cannot save its records .*Cloud Datastore User/); assert.equal(w.asked.length, 0); assert.equal(w.props.VERIFIED_AT, undefined); w.call('startEngine'); w.run(30); assert.equal(w.asked.length, 0); w.call('stopEngine');
  denied = false; const before = others(w), names = Object.keys(w.db.docs); w.call('verifyOneTheatre'); assert.equal(w.asked.length, 1); assert.equal(others(w), before); assert.deepEqual(Object.keys(w.db.docs).filter(p => !names.includes(p)), ['engine_runtime/lease'], 'its own record and no other');
  denied = true; w.call('verifyOneTheatre'); assert.equal(w.asked.length, 1, 'a lease saved a moment ago does not stand in for the right to save');
});
test('beside the older website and worker it touches none of their records, whatever it does', () => {
  const w = new World(); w.source = from([show('1920', [cat(3, 'GOLD', 3)])]);
  const old = (id, x) => { const m = require('./world.js').monitor(id, w.now, x); delete m.engine; delete m.watch; w.db.set('monitors/' + id, m); w.db.set('monitor_state/' + id, { check_count: 7, owner_uid: 'uid-owner' }); };
  old(A, {}); old(B, { monitor_until: '2026-12-30T00:00:00+05:30' }); w.db.set('history/x', { kind: 'EMAIL', at: '2026-01-01T00:00:00+05:30' }); w.db.set('settings/uid-owner', { notify_email: 'a@example.com' }); w.db.set('worker_runtime/bookmyshow_cooldown', { open: false, reason: 'HTTP 429', until: '2026-12-01T00:00:00+05:30' });
  const before = others(w); w.call('checkSetup'); w.allow(); w.call('startCatalogue'); w.run(24 * 60 + 5); w.call('guard'); w.call('stopEngine');
  assert.equal(others(w), before); assert.equal(alerts(w).length, 1, 'the test email only'); assert.equal(w.mails[0].subject, 'TicketRadar engine — test email'); assert.ok(w.asked.length >= 61 && w.asked.length <= 80, 'the test request and the catalogue: ' + w.asked.length);
});
test('an ordinary account is not asked for every minute before a show either', () => {
  const count = admin => { const w = made(quiet, '2027-01-02T15:30:00+05:30'); w.owners['uid-owner'] = { email: 'owner@example.com', emailVerified: true, customAttributes: admin ? '{"admin":true}' : '{}' }; w.source = from([show('1920', [cat(3, 'GOLD', 0)])]); w.save(A, { interval_minutes: 10 }).start().run(60); return w.asked.length; };
  assert.equal(count(false), 6); assert.equal(count(true), 60);
});

// ── What the watchdog on GitHub reads ─────────────────────────────────────
test('two properties are enough, and the engine talks to Google and BookMyShow only', () => {
  const w = new World(); delete w.props.ALERT_EMAIL; assert.deepEqual(Object.keys(w.props).sort(), ['FIREBASE_KEY', 'WAKE_SECRET']); const hosts = new Set(), serve = w.serve.bind(w); w.serve = (u, o) => { hosts.add(new URL(u).hostname); return serve(u, o); };
  assert.ok(![...w.call('checkSetup')].some(l => l.startsWith('FIX'))); w.source = from([show('1920', [cat(3, 'GOLD', 3)])]); w.save(A).allow(); w.call('startCatalogue'); w.run(120);
  assert.deepEqual([...hosts].sort(), ['cinemas.bookmyshow.com', 'firestore.googleapis.com', 'identitytoolkit.googleapis.com', 'oauth2.googleapis.com']); assert.equal(alerts(w).length, 2, 'the test email and the alert');
});
test('the set-up check finds out whether a time limit of our own is known, without Firestore or a sign-in', () => {
  const w = new World(); const fetch = w.ctx.UrlFetchApp.fetch; w.ctx.UrlFetchApp.fetch = (u, o) => { if (o && 'timeoutSeconds' in o) throw new Error('Attribute provided with invalid value: timeoutSeconds'); return fetch(u, o); };
  assert.ok(![...w.call('checkSetup')].some(l => l.startsWith('FIX'))); assert.equal(w.props.NO_TIMEOUT_OPTION, '1'); w.ctx.UrlFetchApp.fetch = fetch; w.call('checkSetup'); assert.equal(w.props.NO_TIMEOUT_OPTION, undefined);
});
test('a heartbeat at least every three minutes, with the last valid check; a run that fails reports too', () => {
  const w = made(); w.source = from([show('1920', [cat(3, 'GOLD', 0)])]); w.save(A).start(); let worst = 0; w.run(180, () => { worst = Math.max(worst, w.now - Date.parse(w.status().heartbeat_at)); }); assert.ok(worst <= 3 * 6e4, worst / 6e4 + ' min'); assert.ok(w.now - Date.parse(w.status().last_ok_check_at) < 7 * 6e4);
  const good = w.status().last_ok_check_at; w.ctx.LockService.getUserLock = null; const plan = w.fn('planChecks'); w.ctx.planChecks = () => { throw new Error('broken'); }; w.run(30);
  const s = w.status(); assert.deepEqual([s.mode, s.healthy, s.failing, s.last_ok_check_at], ['error', false, 'broken', good]); assert.ok(w.now - Date.parse(s.heartbeat_at) < 3 * 6e4); w.ctx.planChecks = plan; w.run(10); assert.equal(w.status().healthy, true);
});
test('the silence of a stop is not counted after a start; a stop Firestore did not hear of is said', () => {
  const w = made(); w.source = from([]); w.save(A).start().run(20); w.call('stopEngine'); assert.equal(w.status().mode, 'stopped'); w.now += 2 * 864e5; w.source = () => ({ c: 500, b: '' }); w.call('startEngine'); w.run(3); assert.ok(w.now - Date.parse(w.status().watching_since) < 5 * 6e4);
  w.fsDown = true; w.call('stopEngine'); assert.ok(w.logs.some(l => /^FIX .*not told of the stop/.test(l))); const v = new World(); v.call('stopEngine'); assert.ok(!v.logs.some(l => /FIX/.test(l)), 'nothing to tell where it never ran');
});
