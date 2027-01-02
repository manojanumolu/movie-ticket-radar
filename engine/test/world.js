// A pretend Google for the engine's tests: clock, properties, cache, lock,
// triggers, mail, Firestore and the cinema source, all in memory. No request
// leaves the machine. Failures can be put in anywhere.
const vm = require('node:vm'), fs = require('node:fs'), path = require('node:path'), crypto = require('node:crypto');

const CODE = new vm.Script(fs.readFileSync(process.env.ENGINE_CODE || path.join(__dirname, '..', 'deploy', 'Code.js'), 'utf8'), { filename: 'Code.js' });
const { privateKey } = crypto.generateKeyPairSync('rsa', { modulusLength: 2048, privateKeyEncoding: { type: 'pkcs8', format: 'pem' }, publicKeyEncoding: { type: 'spki', format: 'pem' } });
const KEY = JSON.stringify({ project_id: 'demo-radar', client_email: 'engine@demo-radar.iam.gserviceaccount.com', private_key_id: 'k1', private_key: privateKey });
const SECRET = 'a-test-secret-of-more-than-32-characters';
class Killed extends Error {}

const clone = v => (v === undefined ? undefined : JSON.parse(JSON.stringify(v)));

/** Firestore's REST surface, as far as the engine uses it, with real
 *  transaction conflicts: a document read in a transaction and changed since
 *  makes the commit fail. */
class FakeFirestore {
  constructor(world) { this.w = world; this.docs = {}; this.ver = {}; this.n = 0; this.tx = {}; this.reads = 0; this.writes = 0; this.beforeCommit = null; }
  touch(p) { this.ver[p] = ++this.n; }
  set(p, plain) { this.docs[p] = this.enc(plain); this.touch(p); }
  patch(p, plain) { this.docs[p] = { ...(this.docs[p] || {}), ...this.enc(plain) }; this.touch(p); }
  get(p) { return this.docs[p] ? this.dec(this.docs[p]) : null; }
  del(p) { delete this.docs[p]; this.touch(p); }
  list(c) { return Object.keys(this.docs).filter(p => p.startsWith(c + '/')).map(p => ({ id: p.split('/')[1], ...this.get(p) })); }
  enc(o) { return clone(this.w.fn('encodeFields')(o)); }
  dec(f) { return clone(this.w.fn('decodeFields')(f)); }
  static at(fields, dotted) { return dotted.split('.').reduce((v, k, i) => (v === undefined ? undefined : i ? (v.mapValue && v.mapValue.fields ? v.mapValue.fields[k] : undefined) : v[k]), fields); }
  static put(fields, dotted, v) {
    const keys = dotted.split('.'); let f = fields;
    keys.slice(0, -1).forEach(k => { f[k] = f[k] && f[k].mapValue ? f[k] : { mapValue: { fields: {} } }; f[k].mapValue.fields = f[k].mapValue.fields || {}; f = f[k].mapValue.fields; });
    if (v === undefined) delete f[keys.at(-1)]; else f[keys.at(-1)] = v;
  }
  handle(url, o) {
    const root = /\/v1\/(projects\/[^/]+\/databases\/\(default\)\/documents)(.*)$/.exec(url), base = root[1] + '/', rest = root[2];
    const body = o.payload ? JSON.parse(o.payload) : {};
    const ok = b => ({ c: 200, b: JSON.stringify(b) }), err = (c, status) => ({ c, b: JSON.stringify({ error: { code: c, status, message: status } }) });
    if (rest === ':batchGet') {
      const out = []; let t;
      if (body.newTransaction) { t = 't' + ++this.n; this.tx[t] = {}; out.push({ transaction: t }); }
      body.documents.forEach(d => { const p = d.slice(base.length); this.reads++; if (t) this.tx[t][p] = this.ver[p] || 0; out.push(this.docs[p] ? { found: { name: d, fields: clone(this.docs[p]) } } : { missing: d }); });
      return ok(out);
    }
    if (rest === ':runQuery') {
      const q = body.structuredQuery, w = q.where, fs_ = !w ? [] : w.compositeFilter ? w.compositeFilter.filters : [w];
      const val = v => (v === undefined ? undefined : 'integerValue' in v ? Number(v.integerValue) : Object.values(v)[0]);
      const hit = Object.keys(this.docs).filter(p => p.startsWith(q.from[0].collectionId + '/')).filter(p => fs_.every(({ fieldFilter: f }) => {
        const raw = FakeFirestore.at(this.docs[p], f.field.fieldPath);
        if (raw === undefined || Object.keys(raw)[0] !== Object.keys(f.value)[0]) return false;      // Firestore compares within one type
        const a = val(raw), b = val(f.value);
        return f.op === 'EQUAL' ? a === b : f.op === 'GREATER_THAN' ? a > b : f.op === 'LESS_THAN' ? a < b : (() => { throw new Error('op ' + f.op); })();
      })).sort().slice(0, q.limit || 1e9);
      this.reads += Math.max(1, hit.length);
      return ok(hit.length ? hit.map(p => ({ document: { name: base + p, fields: clone(this.docs[p]) } })) : [{ readTime: 'x' }]);
    }
    if (rest === ':rollback') { delete this.tx[body.transaction]; return ok({}); }
    if (rest === ':commit') {
      if (this.beforeCommit) this.beforeCommit(body, base);
      if (body.transaction) {
        const seen = this.tx[body.transaction]; delete this.tx[body.transaction];
        if (!seen) return err(400, 'INVALID_ARGUMENT');
        if (Object.keys(seen).some(p => (this.ver[p] || 0) !== seen[p])) return err(409, 'ABORTED');
      }
      for (const x of body.writes) {
        const p = (x.delete || x.update.name).slice(base.length), c = x.currentDocument;
        if (c && 'exists' in c && c.exists !== !!this.docs[p]) return err(c.exists ? 404 : 409, c.exists ? 'NOT_FOUND' : 'ALREADY_EXISTS');
      }
      body.writes.forEach(x => {
        this.writes++;
        const p = (x.delete || x.update.name).slice(base.length);
        if (x.delete) { this.del(p); return; }
        JSON.stringify(x.update.fields, (k, v) => { if (v && v.arrayValue && (v.arrayValue.values || []).some(y => y.arrayValue)) throw new Error('an array in an array: ' + k); return v; });
        if (JSON.stringify(x.update.fields).length > 1e6) throw new Error('document over 1 MiB');
        if (x.updateMask) { const d = this.docs[p] || {}; x.updateMask.fieldPaths.forEach(f => FakeFirestore.put(d, f, FakeFirestore.at(x.update.fields, f))); this.docs[p] = d; }
        else this.docs[p] = clone(x.update.fields);
        this.touch(p);
      });
      return ok({});
    }
    throw new Error('Firestore: ' + rest);
  }
}

class World {
  constructor(start = '2026-12-31T06:00:00+05:30', o = {}) {
    this.now = Date.parse(start); this.props = { FIREBASE_KEY: KEY, WAKE_SECRET: SECRET, ALERT_EMAIL: 'owner@example.com', ...(o.props || {}) };
    this.code = o.code; this.seed = o.seed; this.dead = ''; this.cache = {}; this.triggers = []; this.mails = []; this.asked = []; this.logs = []; this.locked = false; this.quota = 100; this.mailDay = 0;
    this.propMs = o.propMs ?? 0; this.latency = o.latency ?? 150; this.sourceLatency = o.sourceLatency ?? 400; this.ops = 0; this.killAt = null; this.step = 0; this.owners = { 'uid-owner': { email: 'owner@example.com', emailVerified: true, customAttributes: '{"admin":true}' } };
    this.source = () => ({ c: 200, b: JSON.stringify({ ShowDetails: [] }) });
    this.mailFails = null; this.fsDown = false; this.idDown = false; this.failFetchAll = false;
    this.db = new FakeFirestore(this);
    this.boot();
  }
  fn(name) { return vm.runInContext(name, this.ctx); }
  /** A point where a run can be killed, by number or by name. */
  // Once killed, a run can do nothing more: every service it calls, also from
  // its own catch and finally blocks, fails until the next run begins.
  point(name) { if (this.dead) throw new Killed(this.dead); this.step++; if (this.killAt === this.step || this.killAt === name) { this.killAt = null; this.dead = name; throw new Killed(name); } }
  boot() {
    const w = this, RD = Date;
    class D extends RD { constructor(...a) { if (a.length) super(...a); else super(w.now); } static now() { return w.now; } }
    const bytes = b => Array.from(b, x => (x > 127 ? x - 256 : x)), prop = {
      getProperties: () => { w.ops++; w.now += w.propMs; return { ...w.props }; }, getProperty: k => { w.ops++; w.now += w.propMs; return w.props[k] ?? null; },
      setProperty: (k, v) => prop.setProperties({ [k]: v }), deleteProperty: k => { w.ops++; delete w.props[k]; },
      setProperties: o => { w.now += w.propMs; for (const [k, v] of Object.entries(o)) { if (Buffer.byteLength(String(v)) > 9216) throw new Error('Argument too large: ' + k); w.ops++; } w.point('props'); for (const [k, v] of Object.entries(o)) w.props[k] = String(v); if (Buffer.byteLength(JSON.stringify(w.props)) > 500000) throw new Error('property storage quota'); },
    };
    const cache = {
      get: k => { const e = w.cache[k]; return e && e.until > w.now ? e.v : null; }, getAll: ks => Object.fromEntries(ks.map(k => [k, cache.get(k)]).filter(x => x[1] !== null)),
      put: (k, v, s) => { if (Buffer.byteLength(v) > 100 * 1024) throw new Error('Argument too large: value'); w.cache[k] = { v, until: w.now + Math.min(s, 21600) * 1000 }; }, putAll: (o, s) => Object.entries(o).forEach(([k, v]) => cache.put(k, v, s)),
      remove: k => { delete w.cache[k]; }, removeAll: ks => ks.forEach(k => delete w.cache[k]),
    };
    const lock = name => ({ tryLock: () => { if (w[name]) return false; w[name] = true; return true; }, releaseLock: () => { w[name] = false; } });
    const wrap = r => ({ getResponseCode: () => r.c, getContentText: () => r.b ?? '', getAllHeaders: () => r.h || {} });
    const trigger = h => { const b = { timeBased: () => b, everyMinutes: n => { b.n = n; return b; }, everyHours: n => { b.n = n * 60; return b; }, create: () => { const t = { getHandlerFunction: () => h, every: b.n }; w.triggers.push(t); return t; } }; return b; };
    const alive = o => Object.fromEntries(Object.entries(o).map(([k, f]) => [k, (...a) => { if (w.dead) throw new Killed(w.dead); return f(...a); }]));
    this.ctx = vm.createContext({
      Date: D, console: { log: s => w.logs.push(String(s)) },
      PropertiesService: { getScriptProperties: () => alive(prop) }, CacheService: { getScriptCache: () => alive(cache) },
      LockService: { getScriptLock: () => lock('locked'), getUserLock: () => lock('userLocked') },
      Session: { getEffectiveUser: () => ({ getEmail: () => 'owner@example.com' }) },
      ContentService: { MimeType: { JSON: 'json' }, createTextOutput: t => { const o = { t, setMimeType: () => o }; return o; } },
      ScriptApp: { getScriptId: () => w.scriptId || 'script-a', getProjectTriggers: () => [...w.triggers], newTrigger: trigger, deleteTrigger: t => { w.triggers = w.triggers.filter(x => x !== t); } },
      Utilities: {
        DigestAlgorithm: { SHA_256: 1 }, Charset: { UTF_8: 1 }, sleep: ms => { w.now += ms; },
        computeDigest: (_, s) => bytes(crypto.createHash('sha256').update(s).digest()), computeHmacSha256Signature: (s, k) => bytes(crypto.createHmac('sha256', k).update(s).digest()),
        computeRsaSha256Signature: (s, k) => bytes(crypto.createSign('RSA-SHA256').update(s).sign(k)),
        base64EncodeWebSafe: s => (typeof s === 'string' ? Buffer.from(s) : Buffer.from(s.map(x => x & 255))).toString('base64').replace(/\+/g, '-').replace(/\//g, '_'),
      },
      MailApp: {
        getRemainingDailyQuota: () => { const d = Math.floor(w.now / 864e5); if (d !== w.mailDay) { w.mailDay = d; w.quota = 100; } return w.quota; },
        sendEmail: m => {
          w.point('before mail');
          if (w.mailFails && w.mailFails(m)) throw new Error('Service unavailable: Mail');
          if (w.quota <= 0) throw new Error('Service invoked too many times for one day: email.');
          w.quota--; w.mails.push({ ...m, at: w.now }); w.now += 700;
          w.point('after mail');
        },
      },
      UrlFetchApp: {
        fetch: (u, o) => { w.point('before fetch'); const s = w.serve(u, o || {}); w.now += s.ms; if (s.throws) throw new Error(s.throws); w.point('fetch'); return wrap(s); },
        fetchAll: rs => { w.point('before fetch'); const all = rs.map(r => w.serve(r.url, r)); w.now += Math.max(...all.map(s => s.ms)); if (w.failFetchAll || all.some(s => s.throws)) throw new Error('Address unavailable'); w.point('fetch'); return all.map(wrap); },
      },
    });
    (this.code || CODE).runInContext(this.ctx);
    let r = this.seed || 7; vm.runInContext('Math', this.ctx).random = () => { r = (Math.imul(r, 1664525) + 1013904223) >>> 0; return r / 4294967296; };      // the same every time
  }
  serve(url, o) {
    const fast = r => ({ ms: typeof this.latency === 'function' ? this.latency() : this.latency, ...r });
    if (url.startsWith('https://firestore.googleapis.com/') ) return this.fsDown ? fast(this.fsDown === 'throw' ? { throws: 'Address unavailable' } : { c: 503, b: '{"error":{"status":"UNAVAILABLE"}}' }) : fast(this.db.handle(url, o));
    if (url === 'https://oauth2.googleapis.com/token') return fast(this.keyRefused ? { c: 400, b: '{"error":"invalid_grant"}' } : { c: 200, b: '{"access_token":"t"}' });
    if (url.startsWith('https://identitytoolkit.googleapis.com/')) return this.idDown ? fast({ c: 503, b: '' }) : fast({ c: 200, b: JSON.stringify({ users: JSON.parse(o.payload).localId.filter(u => this.owners[u]).map(u => ({ localId: u, ...this.owners[u] })) }) });
    const m = /^https:\/\/cinemas\.bookmyshow\.com\/api\/getShowtimesByVenue\?venueCode=(\w+)&companyCode=(\w+)&dateCode=(\d{8})$/.exec(url);
    if (!m) throw new Error('an address nobody expected: ' + url);
    const q = { venue: m[1], company: m[2], date: m[3], at: this.now };
    this.asked.push(q);
    const r = this.source(q, this.asked.length);
    return { ms: r.ms ?? this.sourceLatency, ...r };
  }
  call(name, ...a) { try { return this.fn(name)(...a); } catch (e) { if (!this.dead) throw e; return { killed: this.dead }; } finally { if (this.dead) { this.dead = ''; this.locked = this.userLocked = false; } } }
  /** Runs the one-minute trigger for `minutes`, as Google would. */
  run(minutes, each) {
    for (let i = 0; i < minutes; i++) {
      const next = (Math.floor(this.now / 60000) + 1) * 60000;
      if (this.triggers.some(t => t.getHandlerFunction() === 'tick')) this.call('tick');
      if (each) each(i, this);
      this.now = Math.max(next, this.now);
    }
    return this;
  }
  start() { this.props.ACCESS_ALLOWED_AT ??= new Date(this.now - 1000).toISOString(); this.props.VERIFIED_AT ??= this.props.ACCESS_ALLOWED_AT; this.props.CATALOGUE ??= 'ON'; this.call('startEngine'); return this; }
  /** Another Code.js is pasted into the same project: properties, triggers,
   *  cache and Firestore stay as they are. */
  paste(code) { this.code = code; this.boot(); return this; }
  /** What the owner does before the first real request, and after a refusal. */
  allow() { for (const f of ['stopEngine', 'authoriseCinemaAccess', 'verifyOneTheatre', 'startEngine']) this.call(f); return this; }
  /** What the website does when a monitor is saved. */
  save(id, changes = {}) {
    const old = this.db.get('monitors/' + id) || monitor(id, this.now);
    this.db.set('monitors/' + id, { ...old, ...changes });
    const uid = (changes.owner_uid || old.owner_uid);
    this.db.docs['config_rev/' + uid] = { owner_uid: { stringValue: uid }, at: { timestampValue: new Date(this.now).toISOString().replace('Z', String(++this.db.n % 1000).padStart(3, '0') + 'Z') } };
    this.db.touch('config_rev/' + uid);
    return this;
  }
  wake(monitorId, over = {}) {
    const m = { v: '1', action: 'check', monitor_id: monitorId || '', ts: String(Math.floor(this.now / 1000)), nonce: crypto.randomBytes(16).toString('hex'), ...over };
    const sig = over.sig || crypto.createHmac('sha256', over.secret || SECRET).update([m.v, m.action, m.monitor_id, m.ts, m.nonce].join('\n')).digest('hex');
    const r = this.call('doPost', { postData: { contents: JSON.stringify({ ...m, sig }) } });
    return r.t ? JSON.parse(r.t) : r;
  }
  state(id) { return this.db.get('monitor_state/' + id); }
  status() { return this.db.get('engine_status/main'); }
  prop(k) { return this.fn('unpack')(this.props, k); }
}

const iso = ms => new Date(ms + 5.5 * 36e5).toISOString().slice(0, 19) + '+05:30';
function monitor(id, now, over = {}) {
  return {
    id, engine: 'v3', owner_uid: 'uid-owner', status: 'ACTIVE', interval_minutes: 5, monitor_until: iso(now + 5 * 864e5), notify_email: 'owner@example.com', created_at: iso(now),
    movie: { platform: 'bookmyshow', event_code: 'ET00000001', title: 'Test Film', region_code: 'HYD', region_slug: 'hyderabad', city: 'Hyderabad', language: 'English', poster_url: '', source_url: '', variants: [] },
    targets: [{ venue_code: 'ALUC', venue_name: 'ALLU Cinemas', area: 'Kokapet', fmt: 'Any format' }], date_codes: ['20270102'], categories: [], show_time: '', watch: {}, first_check_requested_at: null, ...over,
  };
}
const cat = (area, name, status, price = 395, x = {}) => ({ AreaCatCode: String(area).padStart(10, '0'), PriceDesc: name, PriceCode: '000' + area, CurPrice: price.toFixed(2), AvailStatus: String(status), BestAvailableSeats: '1', CategoryRange: '1', ...x });
const show = (time, cats, x = {}) => ({ SessionId: '1' + time, ShowTimeCode: time, ShowTime: time, ScreenName: 'SCREEN 1', AvailStatus: cats.some(c => c && c.AvailStatus !== '0') ? '3' : '0', Attributes: 'Dolby Atmos', Categories: cats, ...x });
/** An answer in the shape the owner's scripts read. */
function answer(date, films) {
  return JSON.stringify({ ShowDetails: [{ Date: date, Event: films.map(f => ({ EventTitle: f.title || 'Test Film', ChildEvents: [{ EventName: (f.title || 'Test Film') + ' (' + (f.language || 'English') + ')', EventDimension: f.dimension || '2D', EventCode: f.code || 'ET00000001', ShowTimes: f.shows.map(s => ({ ShowDateCode: date, ShowDateTime: date + s.ShowTimeCode, ...s })) }] })) }] });
}
/** Scripts that were installed: 3.0.0 on 1 January 2027 (commit 71a0327), and
 *  3.1.0 the day after (commit d29b498). */
const older = v => new vm.Script(require('node:zlib').gunzipSync(fs.readFileSync(path.join(__dirname, 'fixtures', 'Code-' + v + '.js.gz'))).toString(), { filename: 'Code-' + v + '.js' });
const INSTALLED = older('3.0.0'), V31 = older('3.1.0');
module.exports = { INSTALLED, V31, CURRENT: CODE, World, monitor, cat, show, answer, iso, SECRET, Killed };
