// The alert mail: the auditorium by number and name, how the film is shown,
// seats and prices; and that none of it makes news where there is none.
const test = require('node:test'), assert = require('node:assert/strict');
const { World, V31, CURRENT, cat, show, answer } = require('./world');
const A = 'aaaaaaaaaaaa', QUIET = { props: { CONFIG: '{"catalogueDays":0}' } };
const alerts = w => w.mails.filter(m => !m.subject.startsWith('TicketRadar'));
const at = (v, name, fmt = 'Any format') => [{ venue_code: v, venue_name: name, area: '', fmt }];
const world = (films, save = {}, o = {}) => { const w = new World(undefined, { ...QUIET, ...o }); w.source = q => ({ c: 200, b: answer(q.date, typeof films === 'function' ? films() : films) }); w.save(A, save).start().run(3); return w; };
const mail = (films, save) => world(films, save).mails[0];
const room = (screen, labels, dimension, time = '1420', cats = [cat(1, 'RECLINER', 3, 500)]) => ({ dimension, shows: [show(time, cats, { ScreenName: screen, Attributes: labels })] });
const visible = h => h.replace(/<style.*?<\/style>/g, '').replace(/<[^>]+>/g, ' ').replace(/&middot;/g, '·').replace(/&#39;/g, "'").replace(/&amp;/g, '&').replace(/&nbsp;/g, ' ').replace(/\s+/g, ' ');

for (const [what, venue, name, screen, labels, dimension, line, badge] of [
  ['Prasads 6, PCX, 2D', 'PRHN', 'Prasads Multiplex', 'SCREEN 6', 'PCX SCREEN', '2D', 'SCREEN 6 · PCX (Premium Large Format) · 2D', 'PCX · PREMIUM LARGE FORMAT'],
  ['Prasads 6, PCX, 3D', 'PRHN', 'Prasads Multiplex', 'SCREEN 6', '', 'PCX SCREEN 3D', 'SCREEN 6 · PCX (Premium Large Format) · 3D', 'PCX · PREMIUM LARGE FORMAT'],
  ['Prasads 4, HDR by Barco', 'PRHN', 'Prasads Multiplex', 'SCREEN 4', 'HDR By Barco', '2D', 'SCREEN 4 · HDR by Barco · 2D', 'HDR BY BARCO'],
  ['ALLU 1, Dolby Cinema 2D', 'ALUC', 'ALLU Cinemas', 'SCREEN 1', 'DOLBY CINEMA', 'DOLBY CINEMA 2D', 'SCREEN 1 · Dolby Cinema · 2D', 'DOLBY CINEMA'],
  ['ALLU 1, Dolby Cinema 3D', 'ALUC', 'ALLU Cinemas', 'SCREEN 1', 'Dolby Atmos', 'DOLBY CINEMA 3D', 'SCREEN 1 · Dolby Cinema · 3D', 'DOLBY CINEMA'],
  ['AMB 1, HDR by Barco', 'AMBH', 'AMB Cinemas', 'SCREEN 1', '', '2D', 'SCREEN 1 · HDR by Barco · 2D', 'HDR BY BARCO'],
  ['AMB 5, VIP', 'AMBH', 'AMB Cinemas', 'SCREEN 5', 'VIP', '2D', 'SCREEN 5 · VIP · 2D', 'VIP'],
]) test(what + ': number, name once, and how it is shown', () => {
  const m = mail([room(screen, labels, dimension)], { targets: at(venue, name) }), v = visible(m.htmlBody); assert.ok(m.body.includes('\n' + line + '\n'), m.body);
  assert.ok(v.includes(screen), v); assert.equal(v.split(badge).length, 2, 'once: ' + v); assert.ok(m.body.includes('  02:20 PM · RECLINER ₹500')); assert.ok(v.includes('02:20 PM') && v.includes('RECLINER ₹500') && v.includes(name));
});
test('an ordinary, an unknown and an unnamed screen stay as they are: nothing is made up', () => {
  let m = mail([room('SCREEN 9', '', '2D')], { targets: at('ALUC', 'ALLU Cinemas') }); assert.ok(m.body.includes('\nSCREEN 9 · 2D\n'), m.body); assert.ok(!/PCX|Dolby|Barco|equipment/i.test(m.body), m.body);
  m = mail([room('', '', '2D')]); assert.ok(m.body.includes('\n2D\n'), m.body); assert.ok(!/SCREEN/.test(m.body), m.body); m = mail([room('SCREEN 9', '', ' ')]); assert.ok(m.body.includes('\nSCREEN 9\n'), m.body); assert.ok(!/\b[23]D\b/.test(m.body), 'no dimension is claimed');
});
test('the same number at another cinema is another room', () => { const m = mail([room('SCREEN 6', '', '2D')], { targets: at('AMBH', 'AMB Cinemas') }); assert.ok(!/PCX/.test(m.body)); });
test('where the answer names another room than the one checked, only BookMyShow\'s own words are shown', () => {
  const m = mail([room('SCREEN 6', 'HDR BY BARCO', '2D')], { targets: at('PRHN', 'Prasads') }); assert.ok(m.body.includes('\nSCREEN 6 · 2D\n  Listed on BookMyShow as: HDR BY BARCO\n'), m.body); assert.ok(!/PCX|equipment/.test(m.body));
});
test('a capable room does not make a film 3D, HDR or Atmos', () => {
  const m = mail([room('SCREEN 1', '', '2D')], { targets: at('ALUC', 'ALLU Cinemas') }); assert.ok(m.body.includes('SCREEN 1 · Dolby Cinema · 2D')); assert.ok(!/\b3D\b/.test(m.body)); assert.match(m.body, /Auditorium equipment: Dolby Vision · Dolby Atmos/); assert.match(m.body, /The equipment is the auditorium's/);
});
test('several times, rooms and dates: one block a room, every time with its own link and seats', () => {
  const films = [{ dimension: '2D', shows: [show('1000', [cat(1, 'GOLD', 3, 295)], { ScreenName: 'SCREEN 6', Attributes: 'PCX SCREEN' }), show('1400', [cat(1, 'GOLD', 3, 295), cat(2, 'RECLINER', 3, 500)], { ScreenName: 'SCREEN 6', Attributes: 'PCX SCREEN' }), show('1100', [cat(1, 'GOLD', 3, 200)], { ScreenName: 'SCREEN 2', Attributes: '' })] }];
  const m = mail(films, { targets: at('PRHN', 'Prasads Multiplex'), date_codes: ['20270102'] }); assert.equal(m.body.split('SCREEN 6 · PCX').length, 2); assert.match(m.body, /SCREEN 6.*\n(?:  Aud.*\n)?  10:00 AM · GOLD ₹295\n  02:00 PM · GOLD ₹295, RECLINER ₹500\nSCREEN 2 · 2D\n  Aud.*\n  11:00 AM · GOLD ₹200/);
  assert.equal((m.htmlBody.match(/buytickets\/PRHN\/20270102/g) || []).length, 4, 'three times and the button');
});
test('the message is small, loads nothing, and holds no markup from outside', () => {
  const many = [{ dimension: '2D', shows: Array.from({ length: 24 }, (_, i) => show(String(900 + i * 50).padStart(4, '0').replace(/[6-9]\d$/, '30'), [cat(1, 'GOLD', 3)], { ScreenName: 'SCREEN ' + (i % 6 + 1) })) }];
  const m = mail(many, { targets: at('PRHN', 'Prasads') }); assert.ok(m.htmlBody.length < 30000, String(m.htmlBody.length)); assert.ok(!/<img|<script|url\(|<link/.test(m.htmlBody)); assert.match(m.body, /\+\d+ more/);
  const evil = '"><img src=x onerror=1>'; const e = mail([room(evil, evil, evil, '1420', [cat(1, evil, 3)])], { targets: at('ZZZ', 'x') }) || mail([room(evil, evil, evil, '1420', [cat(1, evil, 3)])]); assert.ok(!/<img/i.test(e.htmlBody));
});

// ── A better name is not news ─────────────────────────────────────────────
test('what an alert is called does not change which alert it is: the same ids as 3.1.0, at every cinema', () => {
  for (const [v, s, l] of [['PRHN', 'SCREEN 6', 'PCX SCREEN'], ['AMBH', 'SCREEN 1', ''], ['ALUC', 'SCREEN 1', 'DOLBY CINEMA']]) { const id = code => world([room(s, l, '2D')], { targets: at(v, v) }, { code }).db.list('engine_events').map(e => e.id); assert.deepEqual(id(V31), id(CURRENT)); assert.equal(id(CURRENT).length, 1); }
});
test('another spelling of the format label, a changed registry or the update itself mails nothing', () => {
  let l = 'PCX SCREEN'; const w = world(() => [room('SCREEN 6', l, '2D')], { targets: at('PRHN', 'Prasads') }, { code: V31 }); assert.equal(alerts(w).length, 1); w.paste(CURRENT).run(12);
  for (const x of ['Pcx Screen', 'PCX  SCREEN', 'PCX', '', 'PCX SCREEN|Dolby Atmos|4K LASER']) { l = x; w.run(12); } w.fn('SCREEN_ROOMS').PRHN['6'].name = 'PCX Infinity'; w.run(12); w.fn('SCREEN_ROOMS').PRHN['6'] = { equipment: ['New Laser'] }; w.run(12);
  assert.equal(alerts(w).length, 1); assert.equal(w.db.list('engine_events').length, 1); assert.equal(w.state(A).targets['PRHN::Any format'].availability, 'AVAILABLE');
});
test('a monitor for PCX finds the same shows as before, and a monitor for another format still does not', () => {
  assert.equal(alerts(world([room('SCREEN 6', 'PCX SCREEN', '2D')], { targets: at('PRHN', 'Prasads', 'PCX') })).length, 1); assert.equal(alerts(world([room('SCREEN 6', '', '2D')], { targets: at('PRHN', 'Prasads', 'PCX') })).length, 0, 'the registry names a room; it does not decide what matches');
});
test('a mail still owed by 3.1.0 is sent by the new code, with the room named and nothing repeated', () => {
  const w = new World(undefined, { code: V31, ...QUIET }); w.source = q => ({ c: 200, b: answer(q.date, [room('SCREEN 6', 'PCX SCREEN', '2D')]) }); w.mailFails = () => true; w.save(A, { targets: at('PRHN', 'Prasads Multiplex') }).start().run(3); assert.equal(alerts(w).length, 0); assert.equal(w.db.list('engine_events')[0].alert.shows[0].room, undefined);
  w.mailFails = null; w.paste(CURRENT).run(25); assert.equal(alerts(w).length, 1); assert.match(alerts(w)[0].body, /SCREEN 6 · PCX \(Premium Large Format\) · 2D\n/); assert.match(alerts(w)[0].body, /RECLINER ₹500/);
});
test('the history says the room too', () => { const w = world([room('SCREEN 6', 'PCX SCREEN', '2D')], { targets: at('PRHN', 'Prasads Multiplex') }); assert.match(w.db.list('engine_events')[0].line, /02:20 PM · Screen 6 PCX, 2D · RECLINER/); });
