// Simulated days, on a virtual clock with assumed latencies. They prove the
// logic over time; they are not a measurement of Google or of BookMyShow.
const test = require('node:test'), assert = require('node:assert/strict');
const { longrun } = require('./longrun');
const { World, cat, show, answer } = require('./world');

for (const [hours, groups, seed] of [[24, 9, 3], [48, 5, 5]]) test(hours + ' simulated hours with faults and killed runs: nothing missed, nothing false', () => {
  const o = longrun({ hours, groups, seed });
  assert.deepEqual([o.missedList, o.wrongList, o.told_twice], [[], [], 0]); assert.ok(o.openings_expected >= 20);
  assert.ok(o.worst_24h_runtime_min < 72, 'runtime ' + o.worst_24h_runtime_min); assert.ok(o.worst_24h_fetches < 16000, 'requests ' + o.worst_24h_fetches);
  assert.ok(o.run_avg_s <= 2.5); assert.ok(o.firestore_reads / hours * 24 < 25000); assert.ok(o.firestore_writes / hours * 24 < 10000); assert.ok(o.property_ops_per_day < 25000);
  assert.ok(o.mails >= o.openings_expected); assert.deepEqual(Object.keys(o.mail_states), ['accepted']);
});
test('far more than the quota allows: slowed down openly, never over the day\'s limits', () => {
  const o = longrun({ hours: 24, groups: 40, seed: 9 });
  // With so much the slowest step is reached and the target (72 min, 16,000)
  // is missed by some: 61 to 76 min over six seeds. Google's limits are not.
  assert.ok(o.worst_24h_runtime_min < 90 * 0.97, 'runtime ' + o.worst_24h_runtime_min); assert.ok(o.worst_24h_fetches < 20000 * 0.97, 'requests ' + o.worst_24h_fetches); assert.ok(o.slowdown_step >= 12); assert.ok(o.slowdown_reason);
  const g = Object.values(o.world.status().groups); assert.ok(g.some(x => x.effective_minutes > x.wanted_minutes)); const id = o.world.db.list('monitor_state')[0]; assert.match(id.engine.reason, /daily (runtime|request) budget/); assert.ok(o.wrong === 0);
});
test('slow answers from the source are paid for with longer intervals, high priority last', () => {
  const o = longrun({ hours: 24, groups: 6, seed: 2, faults: false, sourceLatency: 3000, interval: () => 1 }); assert.ok(o.worst_24h_runtime_min < 75, 'runtime ' + o.worst_24h_runtime_min); assert.ok(o.slowdown_step > 0); assert.equal(o.missed, 0);
  const w = o.world, plan = w.fn('planQuota'), cfg = w.fn('DEFAULTS'), G = (id, high, base) => ({ id, date: '20270110', base, high });
  const groups = {}; for (let i = 0; i < 12; i++) groups[i] = G(i, i < 2, i < 2 ? 5 : i < 7 ? 1 : 10); const p = plan(groups, [], w.now, { idleSec: 1.3, checkSec: 0.8, perCheckSec: 0.2, idleFetches: 110, fetchesPerCheck: 1 }, g => g.high, cfg), e = i => w.fn('effectiveInterval')(groups[i], p.step, cfg);
  assert.ok(p.step > 0); assert.equal(e(0), 1); assert.ok(e(3) > 1); assert.equal(e(9), 10);
});
test('a day\'s quota nearly gone: nothing more is asked, the record says so, and it goes on by itself', () => {
  const w = new World(undefined, { props: { CONFIG: '{"catalogueDays":0}' } }); w.source = q => ({ c: 200, b: answer(q.date, [{ shows: [show('1920', [cat(3, 'GOLD', 0)])] }]) }); w.save('aaaaaaaaaaaa').start().run(10); const n = w.asked.length, h = Math.floor(w.now / 36e5);
  const u = w.prop('usage'); u[0][1] += 5300; w.props.usage = JSON.stringify(u); w.run(120); assert.equal(w.asked.length, n); assert.equal(w.status().mode, 'quota'); assert.equal(w.status().healthy, false); assert.ok(w.now - Date.parse(w.status().heartbeat_at) < 11 * 6e4, 'it still reports, now and then'); w.now = (h + 25) * 36e5; w.run(10); assert.ok(w.asked.length > n); assert.equal(w.status().mode, 'ok');
});
