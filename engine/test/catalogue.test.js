const test = require('node:test'), assert = require('node:assert/strict');
const { World, cat, show, answer } = require('./world');
const from = shows => q => ({ c: 200, b: answer(q.date, [{ shows: typeof shows === 'function' ? shows(q) : shows }]) });
const A = 'aaaaaaaaaaaa', S = [show('1920', [cat(3, 'GOLD', 3)])];

test('four rounds a day at 00, 06, 12 and 18 IST, each theatre and date once', () => {
  const w = new World('2026-12-31T05:58:00+05:30'); w.source = from(S); w.start(); const ends = [];
  let last = ''; w.run(24 * 60, () => { const i = w.db.get('engine_catalogue/index'); if (i && i.slot !== last && i.state === 'complete') { last = i.slot; ends.push(i.slot); } });
  assert.deepEqual(ends, ['2026123106', '2026123112', '2026123118', '2027010100']); const day = w.asked.filter(q => q.at >= Date.parse('2026-12-31T06:00:00+05:30') && q.at < Date.parse('2027-01-01T00:00:00+05:30')); assert.equal(day.length, 3 * 15);
});
test('a day is replaced only by a valid answer; one empty answer does not empty it', () => {
  const w = new World('2026-12-31T06:00:00+05:30'); let mode = 'ok'; w.source = q => (mode === 'ok' ? from(S)(q) : mode === 'empty' ? { c: 200, b: '{"ShowDetails":[]}' } : mode === 'bad' ? { c: 200, b: '{"x":1}' } : { c: 500, b: '' }); w.start().run(40);
  const films = () => w.db.get('engine_catalogue/ALUC-20270101').films.length; assert.equal(films(), 1);
  mode = 'bad'; w.now = Date.parse('2026-12-31T12:00:00+05:30'); w.run(200); assert.equal(films(), 1); assert.equal(w.db.get('engine_catalogue/index').state, 'failed'); assert.ok(w.status().catalogue.complete_at.startsWith('2026-12-31T06'), 'the last complete one is still named');
  mode = 'empty'; w.now = Date.parse('2026-12-31T18:00:00+05:30'); w.run(40); assert.equal(films(), 1); w.now = Date.parse('2027-01-01T00:00:00+05:30'); w.run(40); assert.equal(films(), 0);
});
test('monitors go first: a refusal or a used-up budget stops the round, not the monitors', () => {
  const w = new World('2026-12-31T06:00:00+05:30'); w.source = q => (q.venue === 'PRHN' ? { c: 500, b: '' } : from(S)(q)); w.save(A, { interval_minutes: 1 }).start().run(240); assert.equal(w.db.get('engine_catalogue/index').state, 'partial');
  const own = w.asked.filter(q => q.venue === 'ALUC' && q.date === '20270102').length; assert.ok(own >= 225, 'checks kept their pace: ' + own); assert.equal(w.mails.length, 1);
  const v = new World('2026-12-31T06:00:00+05:30'); v.source = () => ({ c: 403, b: '' }); v.start().run(60); assert.equal(v.asked.length, 1);
});
test('a theatre and date a monitor just read is not asked for again', () => {
  const w = new World('2026-12-31T06:00:00+05:30', { props: { CONFIG: '{"catalogueDays":3}' } }); w.source = from(S); w.save(A, { interval_minutes: 15 }).start().run(12); assert.equal(w.asked.filter(q => q.venue === 'ALUC' && q.date === '20270102').length, 1); assert.equal(w.db.get('engine_catalogue/index').state, 'complete');
});
test('old days and old mail records are cleared', () => {
  const w = new World(); w.db.set('engine_catalogue/ALUC-20261220', { kind: 'day', date: '20261220', films: [] }); w.db.set('engine_outbox/old', { created_at: '2026-10-01T00:00:00+05:30', open: false }); w.db.set('engine_outbox/new', { created_at: '2026-12-30T00:00:00+05:30', open: false }); w.start(); w.call('guard'); assert.equal(w.db.get('engine_catalogue/ALUC-20261220'), null); assert.equal(w.db.get('engine_outbox/old'), null); assert.ok(w.db.get('engine_outbox/new'));
});
