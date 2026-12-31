// Seven simulated days, in a file of its own so that it runs beside the others.
const test = require('node:test'), assert = require('node:assert/strict');
const { longrun } = require('./longrun');
test('168 simulated hours with faults and killed runs: nothing missed, nothing false', () => {
  const o = longrun({ hours: 168, groups: 5, seed: 7 });
  assert.deepEqual([o.missedList, o.wrongList, o.told_twice], [[], [], 0]); assert.ok(o.openings_expected > 100); assert.ok(o.kills > 0);
  assert.ok(o.worst_24h_runtime_min < 72); assert.ok(o.worst_24h_fetches < 16000); assert.ok(o.property_bytes < 100000);
});
