const test = require('node:test'), assert = require('node:assert/strict'), fs = require('node:fs'), path = require('node:path');
const { World } = require('./world');
const cases = JSON.parse(fs.readFileSync(path.join(__dirname, '..', '..', 'tests', 'fixtures', 'engine', 'matching.json'), 'utf8')), w = new World();
test('the engine answers the shared cases as the website does', () => {
  const venues = w.fn('BUILTIN_VENUES');
  cases.format.forEach(([v, fmt, labels, want]) => assert.equal(w.fn('formatMatches')({ fmt, alias: venues[v].aliases[fmt.toLowerCase()] }, { labels }), want, v + ' ' + fmt + ' ' + labels));
  cases.screen_key.forEach(([l, want]) => assert.equal(w.fn('screenKey')(l), want));
  cases.show_time.forEach(([chosen, code, want]) => { const t = w.fn('timeCode')(chosen); assert.equal(w.fn('timeMatches')({ times: t ? [t] : [], from: '', to: '' }, code), want, chosen); });
  cases.category.forEach(([entry, area, name, want]) => assert.equal(w.fn('categoryMatches')(entry, { area, name }, { labels: ['DOLBY CINEMA 3D'], screen: 'SCREEN 1' }, 'ALUC'), want, entry + ' ' + area + ' ' + name));
});
test('Firestore values survive the way there and back, as the website writes them', () => {
  const v = { a: null, b: true, c: 3, d: 1.5, e: 'x', f: [1, 'y'], g: { h: [] }, variants: [['ET1', '3D']], time_links: [['07:20 PM', 'https://x']] };
  const e = w.fn('encodeFields')(v); assert.deepEqual(JSON.parse(JSON.stringify(w.fn('decodeFields')(e))), v); assert.deepEqual(JSON.parse(JSON.stringify(e.variants)), { arrayValue: { values: [{ mapValue: { fields: { code: { stringValue: 'ET1' }, label: { stringValue: '3D' } } } }] } });
});
test('every top-level name in the built script is used once: Apps Script has one namespace, and a second function silently replaces the first', () => {
  const code = require('node:fs').readFileSync(require('node:path').join(__dirname, '..', 'deploy', 'Code.js'), 'utf8'), seen = {};
  for (const m of code.matchAll(/^(?:function|const|let|var|class) +([A-Za-z_$][\w$]*)/gm)) seen[m[1]] = (seen[m[1]] || 0) + 1;
  assert.ok(Object.keys(seen).length > 100); assert.deepEqual(Object.keys(seen).filter(k => seen[k] > 1), []);
});
test('the engine and the website name the same auditoriums', () => {
  const rooms = JSON.parse(fs.readFileSync(path.join(__dirname, '..', '..', 'tests', 'fixtures', 'engine', 'rooms.json'), 'utf8')).rooms;
  rooms.forEach(([v, screen, labels, dimension, want]) => { const r = w.fn('roomOf')(v, screen, labels, dimension), got = { number: r.no, name: r.name, large: r.large, listed: r.listed, shown: r.shown }; Object.keys(want).forEach(k => assert.equal(got[k], want[k], [v, screen, labels, k].join(' '))); });
});
