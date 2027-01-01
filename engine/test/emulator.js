// The engine against Google's own Firestore emulator: its transactions, its
// preconditions, its typed queries. Everything else stays pretend.
//   run by `npm test` in tests/firestore_rules (emulator on 127.0.0.1:8080)
const assert = require('node:assert/strict'), { execFileSync } = require('node:child_process');
const { World, cat, show, answer } = require('./world');
if (process.env.FIRESTORE_EMULATOR_HOST !== '127.0.0.1:8080') throw new Error('only the fixed loopback emulator');
const PROJECT = 'demo-radar', BASE = 'http://127.0.0.1:8080/v1/';
function http(method, url, body) {
  const out = execFileSync('curl', ['-sS', '--noproxy', '*', '-X', method.toUpperCase(), '-H', 'Authorization: Bearer owner', '-H', 'Content-Type: application/json', '-w', '\n%{http_code}', ...(body ? ['--data-binary', '@-'] : []), url], { input: body || '', encoding: 'utf8' });
  const cut = out.lastIndexOf('\n'); return { c: Number(out.slice(cut + 1)), b: out.slice(0, cut) };
}
const root = BASE + 'projects/' + PROJECT + '/databases/(default)/documents';
const clear = () => assert.equal(http('delete', 'http://127.0.0.1:8080/emulator/v1/projects/' + PROJECT + '/databases/(default)/documents').c, 200);

function world() {
  clear();
  const w = new World(undefined, { props: { FIRESTORE_EMULATOR: BASE, CONFIG: '{"catalogueDays":2}' } });
  const serve = w.serve.bind(w); w.hook = null;
  w.serve = (u, o) => { if (!u.startsWith(BASE)) return serve(u, o); if (w.hook) w.hook(u, o); return { ms: 20, ...http(o.method, u, o.payload) }; };
  w.put = (p, v) => { const r = http('patch', root + '/' + p, JSON.stringify({ fields: w.fn('encodeFields')(v) })); assert.equal(r.c, 200, r.b); };
  w.read = p => { const r = http('get', root + '/' + p); return r.c === 404 ? null : JSON.parse(JSON.stringify(w.fn('decodeFields')(JSON.parse(r.b).fields))); };
  w.all = c => (JSON.parse(http('get', root + '/' + c + '?pageSize=300').b).documents || []).map(d => JSON.parse(JSON.stringify(w.fn('decodeFields')(d.fields))));
  w.keep = (id, change = {}) => {
    const now = { ...(w.read('monitors/' + id) || require('./world').monitor(id, w.now)), ...change };
    const body = { writes: [{ update: { name: root.slice(BASE.length) + '/monitors/' + id, fields: w.fn('encodeFields')(now) } }, { update: { name: root.slice(BASE.length) + '/config_rev/uid-owner', fields: { owner_uid: { stringValue: 'uid-owner' } } }, updateTransforms: [{ fieldPath: 'at', setToServerValue: 'REQUEST_TIME' }] }] };
    const r = http('post', root + ':commit', JSON.stringify(body)); assert.equal(r.c, 200, r.b);
  };
  return w;
}
const A = 'aaaaaaaaaaaa'; let gold = 0; const source = q => ({ c: 200, b: answer(q.date, [{ shows: [show('1920', [cat(3, 'GOLD', gold)])] }]) });
const cases = {
  'a monitor is found, checked, recorded and mailed once'() {
    const w = world(); w.source = source; gold = 0; w.keep(A); w.start(); w.run(6); assert.equal(w.read('monitor_state/' + A).success_count >= 1, true); gold = 3; w.run(12);
    assert.equal(w.mails.length, 1); assert.deepEqual(w.all('engine_outbox').map(o => o.status), ['accepted']); assert.equal(w.all('engine_events').length, 1); assert.equal(w.all('history').filter(h => h.kind === 'MAILED').length, 1); assert.equal(w.read('engine_status/main').healthy, true); assert.equal(w.read('engine_catalogue/index').state, 'complete'); assert.equal(w.read('monitor_state/' + A).engine.mail.status, 'accepted');
  },
  'a change saved on the website is seen at the next minute, by its server time'() {
    const w = world(); w.source = source; gold = 0; w.keep(A); w.start(); w.run(2); const n = w.asked.filter(q => q.date === '20270103').length; w.keep(A, { date_codes: ['20270103'] }); w.run(1); assert.equal(w.asked.filter(q => q.date === '20270103').length, n + 1);
  },
  'a pause that lands between reading and writing wins: Firestore refuses the commit'() {
    const w = world(); w.source = source; gold = 3; w.keep(A); w.start(); let hit = false; w.hook = (u, o) => { if (!hit && u.endsWith(':commit') && o.payload.includes('/engine_outbox/')) { hit = true; w.hook = null; assert.match(http('patch', root + '/monitors/' + A + '?updateMask.fieldPaths=status', JSON.stringify({ fields: { status: { stringValue: 'STOPPED' } } })).b, /STOPPED|ABORTED|contention|lock/i); } }; w.run(4);
    assert.ok(hit); const status = w.read('monitors/' + A).status; if (status === 'STOPPED') assert.equal(w.mails.length, 0); else assert.equal(w.mails.length, 1);
  },
  'killed around the send: at most one marked repeat'() {
    const w = world(); w.source = source; gold = 3; w.keep(A); w.start(); w.killAt = 'after mail'; w.run(25); assert.equal(w.mails.length, 2); assert.match(w.mails[1].subject, /^\[Possible repeat\]/); assert.equal(w.all('engine_outbox')[0].status, 'accepted');
  },
  'the set-up check leaves every document as it is, down to its last change'() {
    const w = world(); w.source = source; gold = 0; w.keep(A); w.put('engine_runtime/setup-check', { keep: 'me' }); w.put('history/x', { kind: 'EMAIL' }); w.start(); w.run(3); w.call('stopEngine');
    const all = () => { const ids = JSON.parse(http('post', root + ':listCollectionIds', '{}').b).collectionIds.sort(); return ids.map(c => JSON.parse(http('get', root + '/' + c + '?pageSize=300').b).documents); };
    const before = all(), sent = []; assert.ok(before.length >= 5 && before.flat().every(d => d.updateTime)); w.hook = u => sent.push(u.slice(u.lastIndexOf(':'))); const out = [...w.call('checkSetup')]; w.hook = null;
    assert.deepEqual(all(), before); assert.deepEqual(sent, [':batchGet']); assert.ok(out.some(l => /^OK .*can be read/.test(l))); assert.equal(w.read('engine_runtime/setup-check').keep, 'me');
  },
  'two copies: one works, one stands by'() {
    const w = world(); w.source = source; gold = 3; w.keep(A); w.start(); w.run(2); const n = w.asked.length; Object.assign(w.props, { plan: '', 'plan#': '0', meta: '', groups: '', gate: '', tally: '' }); w.cache = {}; w.scriptId = 'script-b'; w.run(3); assert.equal(w.asked.length, n); assert.equal(w.mails.length, 1);
  },
};
let failed = 0;
for (const [name, run] of Object.entries(cases)) { try { run(); console.log('  ok   ' + name); } catch (e) { failed++; console.log('  FAIL ' + name + '\n' + e.stack); } }
clear(); console.log(failed ? failed + ' failed' : 'engine on the Firestore emulator: ' + Object.keys(cases).length + ' passed'); process.exitCode = failed ? 1 : 0;
