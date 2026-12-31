const test = require('node:test'), assert = require('node:assert/strict');
const { World, cat, show, answer } = require('./world');
const w = new World(), D = '20270102';
const parse = b => JSON.parse(JSON.stringify(w.fn('parseVenueDay')(b, D)));
const one = shows => parse(answer(D, [{ shows }]));

test('codes 1, 2 and 3 can be bought, 0 cannot, anything else is no answer', () => {
  const s = one([show('1920', [0, 1, 2, 3, 9, '', null].map((c, i) => cat(i + 1, 'C' + i, 0, 100, { AvailStatus: c })), { AvailStatus: '3' })]).shows[0];
  assert.deepEqual(s.cats.map(c => c.status), [0, 1, 2, 3, null, null, null]);
});
test('a show that says "unavailable" outranks its categories; an unknown show code does not', () => {
  assert.equal(one([show('1920', [cat(3, 'GOLD', 3)], { AvailStatus: '0' })]).shows[0].cats[0].status, 0);
  assert.equal(one([show('1920', [cat(3, 'GOLD', 3)], { AvailStatus: '7' })]).shows[0].cats[0].status, 3);
});
test('an empty updated price is not a price of nothing', () => {
  const p = x => one([show('1920', [cat(3, 'GOLD', 3, 295, x)])]).shows[0].cats[0].price;
  assert.equal(p({ UpdatedPrice: '' }), 295); assert.equal(p({ UpdatedPrice: '320.00' }), 320); assert.equal(p({ CurPrice: 'x' }), null);
});
test('one unreadable category or show costs only itself', () => {
  const r = one([show('1920', [null, cat(3, 'GOLD', 3)]), { nothing: 1 }, show('2215', [cat(3, 'GOLD', 1)])]);
  assert.equal(r.kind, 'data'); assert.deepEqual(r.shows.map(s => s.time), ['1920', '2215']); assert.equal(r.problems.length, 1); assert.equal(r.shows[0].problems.length, 1);
});
test('GOLD and "GOLD." are two sections; a section listed twice with two answers is unknown', () => {
  const s = one([show('1920', [cat(3, '3D GOLD', 0), cat(5, '3D GOLD.', 3)])]).shows[0];
  assert.deepEqual(s.cats.map(c => [c.name, c.status]), [['3D GOLD', 0], ['3D GOLD.', 3]]);
  assert.equal(one([show('1920', [cat(3, 'GOLD', 0), cat(3, 'GOLD', 3)], { AvailStatus: '3' })]).shows[0].cats[0].status, null);
});
test('who a show is does not depend on its session number', () => {
  const a = one([show('1920', [cat(3, 'GOLD', 3)])]).shows[0], b = one([show('1920', [cat(3, 'GOLD', 3)], { SessionId: '99' })]).shows[0];
  assert.equal(a.key, b.key); assert.notEqual(a.session, b.session);
  const both = one([show('1920', [cat(3, 'GOLD', 0)]), show('1920', [cat(3, 'GOLD', 2)], { SessionId: '99' })]);
  assert.equal(both.shows.length, 1); assert.equal(both.shows[0].cats[0].status, 2);
});
test('what is not an answer is never an empty listing', () => {
  for (const b of ['', '{', '[]', 'null', '{}', '{"ShowDetails":{}}', '{"ShowDetails":[{"Day":"x"}]}', `{"ShowDetails":[{"Date":"${D}"}]}`, `{"ShowDetails":[{"Date":"${D}","Event":[{"EventTitle":"X","Shows":[1]}]}]}`, `{"ShowDetails":[{"Date":"${D}","Event":[{"EventTitle":"X","ShowTimes":[{"a":1}]}]}]}`]) {
    const r = parse(b); assert.equal(r.kind, 'malformed', b); assert.ok(r.why, b);
  }
  assert.equal(parse('{"ShowDetails":[]}').kind, 'no_date');
  assert.equal(parse('{"ShowDetails":[{"Date":"20270103","Event":[]}]}').kind, 'no_date');
  assert.equal(parse(`{"ShowDetails":[{"Date":"${D}","Event":[]}]}`).kind, 'data');
});
test('Infinity Vision has one name however it is written', () => {
  const f = w.fn('canonicalFormat');
  for (const [raw, want] of [['MS INFVSN 3D', 'Infinity Vision 3D'], ['MS - Infinity Vision', 'Infinity Vision 2D'], ['MS INFINITY VISION 3D', 'Infinity Vision 3D'], ['Ms - Inf Vsn 4DX 3D', 'Infinity Vision 4DX 3D'], ['HDR By Barco', 'HDR By Barco'], ['Infinity Vision Dolby Atmos', 'Infinity Vision Dolby Atmos']]) assert.equal(f(raw), want);
});
test('answers are told apart: refusal, wait, web page, failure', () => {
  const c = (code, body, headers) => { const r = w.fn('classify')({ code, body, headers: headers || {} }, w.now); return [r.kind, r.retry]; };
  assert.deepEqual([401, 403, 451].map(x => c(x, '')[0]), ['refused', 'refused', 'refused']);
  assert.equal(c(200, '<html><title>Access Denied</title>')[0], 'refused');
  assert.equal(c(200, '{"captcha":{"url":"x"}}')[0], 'refused');
  assert.equal(c(200, '<html><title>BookMyShow</title>')[0], 'page');
  assert.deepEqual(c(429, '', { 'retry-after': '120' }), ['wait', 120000]);
  assert.deepEqual(c(429, '', { 'Retry-After': new Date(w.now + 60000).toUTCString() })[0], 'wait');
  assert.equal(c(503, '', { 'Retry-After': '30' })[0], 'wait'); assert.equal(c(503, '')[0], 'failed'); assert.equal(c(404, '')[0], 'failed'); assert.equal(c(302, '')[0], 'failed');
  assert.equal(c(200, '{"ShowDetails":[]}')[0], 'ok');
});
test('settings: unknown names and wrong types are ignored, and never above Google\'s limit', () => {
  const m = j => w.fn('mergeConfig')(j);
  assert.equal(m('{"targetRuntimeSec": 99999}').targetRuntimeSec, 5400); assert.equal(m('{"batchSize":"9","nope":1}').batchSize, 4);
  assert.equal(m('not json').targetFetches, 16000); assert.deepEqual([...m('{"catalogueSlots":[3,15]}').catalogueSlots], [3, 15]); assert.equal(m('{"batchSize":-1}').batchSize, 4);
});
