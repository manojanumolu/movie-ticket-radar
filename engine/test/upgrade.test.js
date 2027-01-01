// V3.1: the update itself, seat sections of one name, the catalogue on
// request, the memory of films, and the three cinemas' own ways.
const test = require('node:test'), assert = require('node:assert/strict');
const { World, INSTALLED, V31, CURRENT, cat, show, answer } = require('./world');
const A = 'aaaaaaaaaaaa', D = '20270102', QUIET = { props: { CONFIG: '{"catalogueDays":0}' } };
const alerts = w => w.mails.filter(m => !m.subject.startsWith('TicketRadar'));
const one = films => q => ({ c: 200, b: answer(q.date, films) });
const gold = (a, b) => [cat(2, '3D PLATINUM', 3, 450), cat(3, '3D GOLD', a), cat(4, '3D DIRECTOR CHOICE', 3, 450), cat(5, '3D GOLD', b)];

// ── The update ────────────────────────────────────────────────────────────
for (const [version, old] of [['3.0.0', INSTALLED], ['3.1.0', V31]]) test('the new code pasted over ' + version + ': no mail again, nothing forgotten, the same triggers', () => {
  const w = new World(undefined, { code: old }); let b = 0; w.source = q => ({ c: 200, b: answer(q.date, [{ dimension: 'DOLBY CINEMA 3D', shows: [show('1920', gold(3, b))] }]) });
  w.save(A, { interval_minutes: 2 }).start().run(40); assert.equal(alerts(w).length, 1); assert.equal(w.status().version, version);
  const keep = ['FIREBASE_KEY', 'WAKE_SECRET', 'ACCESS_ALLOWED_AT', 'VERIFIED_AT', 'CATALOGUE', 'desired', 'STARTED_AT'], before = keep.map(k => w.props[k]), triggers = w.triggers.length, rounds = w.db.get('engine_catalogue/index').ended_at, ids = w.db.list('engine_outbox').map(o => o.id);
  w.paste(CURRENT).run(40);
  assert.equal(w.status().version, '3.2.0'); assert.equal(alerts(w).length, 1, 'not told again'); assert.deepEqual(keep.map(k => w.props[k]), before); assert.equal(w.triggers.length, triggers); assert.deepEqual(w.db.list('engine_outbox').map(o => o.id), ids);
  assert.equal(w.db.get('engine_catalogue/index').ended_at, rounds, 'no extra round of the catalogue'); assert.equal(w.status().healthy, true);
  b = 3; w.run(10); assert.equal(alerts(w).length, 2, 'real news is still told'); assert.match(w.mails.at(-1).body, /3D GOLD \(lower seating\)/);
});
test('pasted while stopped, refused or not yet allowed, it stays so', () => {
  for (const old of [INSTALLED, V31]) for (const state of ['stopped', 'refused', 'not allowed']) {
    const w = new World(undefined, { code: old, ...QUIET }); w.source = one([{ shows: [show('1920', [cat(3, 'GOLD', 0)])] }]); w.save(A);
    if (state === 'not allowed') w.call('startEngine'); else w.start(); w.run(5); if (state === 'stopped') w.call('stopEngine'); if (state === 'refused') { w.source = () => ({ c: 403, b: '' }); w.run(10); }
    const n = w.asked.length; w.source = one([]); w.paste(CURRENT).run(60); assert.equal(w.asked.length, n, state); assert.equal(w.triggers.length, state === 'stopped' ? 0 : 2);
  }
});
for (const old of [INSTALLED, V31]) test('and back again: the older code goes on from what the new one left', () => {
  const w = new World(); let b = 0; w.source = q => ({ c: 200, b: answer(q.date, [{ dimension: 'DOLBY CINEMA 3D', shows: [show('1920', gold(3, b))] }]) }); w.save(A).start().run(30); assert.equal(alerts(w).length, 1);
  w.paste(old).run(30); assert.equal(alerts(w).length, 1); assert.equal(w.status().healthy, true); b = 2; w.run(15); assert.equal(alerts(w).length, 2);
});
for (const old of [INSTALLED, V31]) test('an alert owed by the older code is sent by the new one, once', () => {
  const w = new World(undefined, { code: old, ...QUIET }); w.source = one([{ shows: [show('1920', [cat(3, 'GOLD', 3)])] }]); w.mailFails = () => true; w.save(A).start().run(3); assert.equal(alerts(w).length, 0); w.mailFails = null; w.paste(CURRENT).run(20); assert.equal(alerts(w).length, 1);
});
test('the same opening has the same event id in both', () => {
  const id = code => { const w = new World(undefined, { code, ...QUIET }); w.source = one([{ dimension: 'DOLBY CINEMA 3D', shows: [show('1920', gold(3, 3))] }]); w.save(A).start().run(3); return w.db.list('engine_events').map(e => e.id); };
  assert.deepEqual(id(INSTALLED), id(CURRENT)); assert.deepEqual(id(V31), id(CURRENT));
});

// ── Two sections of one name ──────────────────────────────────────────────
const mailOf = (films, save = {}) => { const w = new World(undefined, QUIET); w.source = one(films); w.save(A, save).start().run(3); return w.mails[0]; };
test('ALLU Dolby Cinema: the two Golds are named as verified, in the mail and the history', () => {
  const w = new World(undefined, QUIET); w.source = one([{ dimension: 'DOLBY CINEMA 3D', shows: [show('1920', gold(3, 1))] }]); w.save(A).start().run(3); const m = w.mails[0];
  assert.match(m.body, /3D PLATINUM ₹450, 3D GOLD \(upper seating\) ₹395, 3D DIRECTOR CHOICE ₹450, 3D GOLD \(lower seating\) ₹395/); assert.ok(!/section A/i.test(m.body)); assert.match(m.htmlBody, /3D GOLD \(upper seating\)/);
  assert.match(w.db.list('engine_events')[0].line, /3D GOLD \(upper seating\).*3D GOLD \(lower seating\)/);
});
test('the full stop that tells them apart on BookMyShow does not leave them looking alike', () => {
  const m = mailOf([{ dimension: 'DOLBY CINEMA 3D', shows: [show('1920', [cat(3, '3D GOLD', 3), cat(5, '3D GOLD.', 3)])] }]); assert.match(m.body, /3D GOLD \(upper seating\) ₹395, 3D GOLD \(lower seating\) ₹395/);
});
test('where nobody verified the room, the sections are lettered and no place is claimed', () => {
  for (const [dimension, x] of [['LASER 4K ATMOS', { ScreenName: 'SCREEN 2' }], ['2D', { ScreenName: 'SCREEN 3' }]]) {
    const m = mailOf([{ dimension, shows: [show('1920', [cat(7, 'GOLD', 3), cat(3, 'GOLD', 3)], { ...x, Attributes: '' })] }]); assert.match(m.body, /GOLD \(section A\).*GOLD \(section B\)|GOLD \(section B\).*GOLD \(section A\)/); assert.ok(!/upper|lower/.test(m.body)); assert.match(m.body, /where they are is not known/);
  }
});
test('a section keeps its name when only it opens', () => {
  const w = new World(undefined, QUIET); let c = 0; w.source = q => ({ c: 200, b: answer(q.date, [{ dimension: '2D', shows: [show('1920', [cat(3, 'GOLD', 0), cat(7, 'GOLD', c)])] }]) }); w.save(A).start().run(6); c = 3; w.run(6);
  assert.equal(alerts(w).length, 1); assert.match(w.mails[0].body, /GOLD \(section B\)/); assert.ok(!/section A\)/.test(w.mails[0].body));
});
test('a name that stands alone stays as it is; one section listed twice is one', () => {
  const m = mailOf([{ dimension: 'DOLBY CINEMA 3D', shows: [show('1920', [cat(2, '3D PLATINUM', 3, 450), cat(3, '3D GOLD', 3), cat(3, '3D GOLD', 3)])] }]); assert.match(m.body, /3D PLATINUM ₹450, 3D GOLD ₹395\n/); assert.ok(!/\(/.test(m.body.split('Showtimes:')[1].split('Book:')[0]));
});

// ── The three cinemas ─────────────────────────────────────────────────────
const AT = (code, name, fmt, screen = '') => [{ venue_code: code, venue_name: name, area: '', fmt, screen }];
test('ALLU: Dolby in 2D and 3D, screen 1 only, language and seats', () => {
  const films = [{ title: 'Test Film', language: 'English', dimension: 'DOLBY CINEMA 3D', shows: [show('0930', gold(3, 0))] }, { title: 'Test Film', language: 'English', code: 'ET00000002', dimension: 'DOLBY CINEMA 2D', shows: [show('1300', [cat(5, 'GOLD', 3, 350), cat(3, 'GOLD', 3, 350)])] },
    { title: 'Test Film', language: 'Telugu', code: 'ET00000003', dimension: 'DOLBY CINEMA 3D', shows: [show('1700', gold(3, 3))] }, { title: 'Test Film', language: 'English', code: 'ET00000004', dimension: 'LASER 4K ATMOS', shows: [show('2100', [cat(3, 'GOLD', 3)], { ScreenName: 'SCREEN 2' })] }];
  const times = b => b.match(/^  \d\d:\d\d [AP]M(?= · )/gm).map(x => x.trim()), m = s => times(mailOf(films, s).body);
  assert.deepEqual(m({ targets: AT('ALUC', 'ALLU', 'Dolby Cinema') }), ['09:30 AM', '01:00 PM']); assert.deepEqual(m({ targets: AT('ALUC', 'ALLU', 'Dolby Cinema 3D') }), ['09:30 AM']); assert.deepEqual(m({ targets: AT('ALUC', 'ALLU', 'Any format', 'SCREEN 2') }), ['09:00 PM']);
  const lower = mailOf(films, { targets: AT('ALUC', 'ALLU', 'Dolby Cinema'), categories: ['@ALUC|Dolby Cinema|0000000005'] }); assert.deepEqual(times(lower.body), ['01:00 PM']); assert.match(lower.body, /GOLD \(lower seating\)/); assert.match(lower.subject, /lower seating/);
});
test('AMB: one screen, its GOLD, whatever happens to price and session', () => {
  const w = new World(undefined, QUIET); let price = 295, session = 'S1', open = 0; w.source = q => ({ c: 200, b: answer(q.date, [{ shows: [show('1100', [cat(1, 'GOLD', 3, 295)], { ScreenName: 'SCREEN 4' }), show('1830', [cat(1, 'GOLD', open, price), cat(2, 'SILVER', 3, 200)], { ScreenName: 'SCREEN 1', SessionId: session })] }]) });
  w.save(A, { targets: AT('AMBH', 'AMB Cinemas', 'Any format', 'SCREEN 1'), categories: ['GOLD'] }).start().run(12); assert.equal(alerts(w).length, 0, 'another screen and another seat are not it');
  price = 350; session = 'S2'; w.run(6); assert.equal(alerts(w).length, 0); open = 2; w.run(6); assert.equal(alerts(w).length, 1); assert.match(w.mails[0].body, /SCREEN 1 · HDR by Barco · 2D\n(?:  (?:Aud|Listed).*\n)?  06:30 PM · GOLD ₹350/); price = 400; session = 'S3'; w.run(12); assert.equal(alerts(w).length, 1);
});
test('Prasads: PCX by either of its names, each screen by itself', () => {
  const films = pcx => [{ dimension: 'PCX SCREEN 3D', shows: [show('1900', [cat(1, 'RECLINER', pcx, 500)], { ScreenName: 'SCREEN 6', Attributes: 'Pcx Screen' })] }, { dimension: '2D', code: 'ET00000002', shows: [show('1900', [cat(1, 'RECLINER', 3, 200)], { ScreenName: 'SCREEN 3', Attributes: '' })] }];
  const w = new World(undefined, QUIET); let pcx = 0; w.source = q => ({ c: 200, b: answer(q.date, films(pcx)) }); w.save(A, { targets: AT('PRHN', 'Prasads Multiplex', 'PCX') }).start().run(12); assert.equal(alerts(w).length, 0, 'screen 3 is not the big one'); pcx = 1; w.run(6); assert.equal(alerts(w).length, 1); assert.match(w.mails[0].body, /SCREEN 6/); assert.ok(!/SCREEN 3/.test(w.mails[0].body));
  const v = new World(undefined, QUIET); v.source = q => ({ c: 200, b: answer(q.date, films('9')) }); v.save(A, { targets: AT('PRHN', 'Prasads Multiplex', 'Any format') }).start().run(6); assert.equal(alerts(v).length, 1, 'an unknown code on one screen hides nothing of another');
});

// ── The catalogue on request ──────────────────────────────────────────────
const ask = w => w.wake('', { action: 'sync' });
test('a round can be asked for: by a signed call, once in half an hour, and it waits behind the monitors', () => {
  const w = new World('2026-12-31T08:00:00+05:30'); w.source = one([{ shows: [show('1920', [cat(3, 'GOLD', 0)])] }]); w.start().run(20); const n = w.asked.length; w.run(60); assert.equal(w.asked.length, n);
  assert.deepEqual(ask(w), { ok: true, status: 'asked' }); w.run(1); assert.equal(w.status().catalogue.state, 'running'); assert.equal(ask(w).status, 'running'); w.run(15); assert.equal(w.status().catalogue.state, 'complete'); assert.equal(w.asked.length, 2 * n); assert.equal(ask(w).why, 'recent'); w.run(40); assert.equal(w.asked.length, 2 * n, 'one round, not two');
  assert.equal(w.wake('', { action: 'sync', secret: 'not the secret, but just as long as it' }).ok, false); assert.equal(w.wake('', { action: 'start' }).why, 'unknown');
});
test('a round asked for starts no stopped engine, ends no refusal and switches nothing on', () => {
  const w = new World('2026-12-31T08:00:00+05:30'); w.source = one([{ shows: [show('1920', [cat(3, 'GOLD', 0)])] }]); w.start().run(20); w.now += 36e5; w.call('stopCatalogue'); assert.equal(ask(w).why, 'catalogue_off'); w.call('startCatalogue'); w.call('stopEngine'); assert.equal(ask(w).why, 'stopped'); assert.equal(w.triggers.length, 0);
  const v = new World('2026-12-31T08:00:00+05:30'); v.source = () => ({ c: 403, b: '' }); v.start().run(20); v.now += 36e5; const n = v.asked.length; assert.equal(ask(v).why, 'refused'); v.run(20); assert.equal(v.asked.length, n); assert.equal(v.props.SYNC_ASKED_AT, undefined);
  const u = new World(); u.call('startEngine'); u.props.CATALOGUE = 'ON'; u.run(2); assert.equal(ask(u).why, 'not_authorised');
});
test('with no monitor at all the catalogue still runs, and nothing else is asked', () => {
  const w = new World('2026-12-31T05:50:00+05:30'); w.source = one([{ shows: [show('1920', [cat(3, 'GOLD', 3)])] }]); w.start().run(24 * 60); assert.equal(w.asked.length, 5 * 15); assert.equal(w.mails.length, 0);
});
test('films are remembered after their days are gone, with when they were first seen', () => {
  const w = new World('2026-12-31T06:00:00+05:30'); let films = [{ title: 'Old One', code: 'ET00000008', shows: [show('1920', [cat(3, 'GOLD', 3)])] }]; w.source = q => ({ c: 200, b: answer(q.date, films) }); w.start().run(24 * 60); const first = w.db.get('engine_catalogue/films'); assert.deepEqual(first.films.map(f => [f.title, f.first_seen, f.venues.length]), [['Old One', '2026-12-31', 3]].map(x => [x[0], '20261231', x[2]]));
  films = [{ title: 'New One', code: 'ET00000009', shows: [show('1920', [cat(3, 'GOLD', 3)])] }]; w.run(4 * 24 * 60); const r = w.db.get('engine_catalogue/films').films; assert.deepEqual(r.map(f => f.title), ['New One', 'Old One']); assert.ok(r[0].first_seen > r[1].first_seen); assert.equal(r[1].last_date, '20270105'); assert.equal(w.db.get('engine_catalogue/films').began, '20261231');
});
