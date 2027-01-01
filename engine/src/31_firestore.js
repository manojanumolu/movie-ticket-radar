/** Firestore over REST, with the engine's own service account. */

const FS_BASE = 'https://firestore.googleapis.com/v1/';
const SCOPES = 'https://www.googleapis.com/auth/datastore https://www.googleapis.com/auth/identitytoolkit';
/** Lists of pairs are stored as lists of maps (config/firestore.py). */
const PAIRS = { variants: ['code', 'label'], time_links: ['label', 'url'] };

function FsError(message, status, reason) {
  this.name = 'FsError'; this.message = message; this.status = status || 0; this.reason = reason || '';
  this.conflict = reason === 'ABORTED' || reason === 'FAILED_PRECONDITION' || reason === 'ALREADY_EXISTS';
}
FsError.prototype = Object.create(Error.prototype);

function encodeValue(v, field) {
  if (v === null || v === undefined) return { nullValue: null };
  if (typeof v === 'boolean') return { booleanValue: v };
  if (typeof v === 'number') return Number.isInteger(v) ? { integerValue: String(v) } : { doubleValue: v };
  if (typeof v === 'string') return { stringValue: v };
  if (Array.isArray(v)) {
    const p = PAIRS[field];
    if (p && v.length && v.every(x => Array.isArray(x) && x.length === 2)) return { arrayValue: { values: v.map(x => encodeValue({ [p[0]]: x[0], [p[1]]: x[1] })) } };
    return { arrayValue: { values: v.map(x => encodeValue(x)) } };
  }
  return { mapValue: { fields: encodeFields(v) } };
}
function encodeFields(o) {
  const out = {};
  Object.keys(o).forEach(k => { if (o[k] !== undefined) out[k] = encodeValue(o[k], k); });
  return out;
}
function decodeValue(v, field) {
  if (!v || 'nullValue' in v) return null;
  if ('booleanValue' in v) return v.booleanValue;
  if ('integerValue' in v) return Number(v.integerValue);
  if ('doubleValue' in v) return Number(v.doubleValue);
  if ('stringValue' in v) return v.stringValue;
  if ('timestampValue' in v) return v.timestampValue;
  if ('arrayValue' in v) {
    const p = PAIRS[field];
    return (v.arrayValue.values || []).map(x => { const d = decodeValue(x); return p && d && typeof d === 'object' && !Array.isArray(d) ? [d[p[0]], d[p[1]]] : d; });
  }
  if ('mapValue' in v) return decodeFields(v.mapValue.fields);
  return null;
}
function decodeFields(f) { const o = {}; Object.keys(f || {}).forEach(k => { o[k] = decodeValue(f[k], k); }); return o; }

/** The key as Google gives it (JSON), in the script property FIREBASE_KEY. */
function firebaseKey(all) {
  let k;
  try { k = JSON.parse(all.FIREBASE_KEY || ''); } catch (e) { throw new FsError('FIREBASE_KEY is not the key file\'s text', 0, 'CONFIG'); }
  if (!k || !k.client_email || !k.private_key || !k.project_id) throw new FsError('FIREBASE_KEY is not a service account key', 0, 'CONFIG');
  return k;
}
function b64(s) { return Utilities.base64EncodeWebSafe(s).replace(/=+$/, ''); }

function accessToken(key, fresh) {
  const cache = CacheService.getScriptCache(), name = 'token:' + tinyHash(key.client_email + key.private_key_id);
  const kept = fresh ? null : cache.get(name);
  if (kept) return kept;
  const now = Math.floor(Date.now() / 1000);
  const claim = b64(JSON.stringify({ alg: 'RS256', typ: 'JWT' })) + '.' + b64(JSON.stringify({ iss: key.client_email, scope: SCOPES, aud: 'https://oauth2.googleapis.com/token', iat: now, exp: now + 3600 }));
  const r = request('https://oauth2.googleapis.com/token', {
    method: 'post', payload: { grant_type: 'urn:ietf:params:oauth:grant-type:jwt-bearer', assertion: claim + '.' + b64(Utilities.computeRsaSha256Signature(claim, key.private_key)) },
  });
  let token = '';
  try { token = JSON.parse(r.body || '{}').access_token || ''; } catch (e) { token = ''; }
  if (!token) throw new FsError('Google gave no access (' + (r.error || 'HTTP ' + r.code) + ')', r.code || 0, r.code === 400 || r.code === 401 ? 'UNAUTHENTICATED' : 'UNAVAILABLE');
  cache.put(name, token, 3000);
  return token;
}

/** A small client: `db.txn` reads documents and commits writes as one.
 *  @param readOnly nothing but plain reads: anything else is refused here,
 *         before a request is sent (checkSetup) */
function openStore(all, readOnly) {
  const key = firebaseKey(all);
  const root = 'projects/' + key.project_id + '/databases/(default)/documents';
  const local = /^http:\/\/(?:127\.0\.0\.1|localhost):\d+\/v1\/$/.test(text(all.FIRESTORE_EMULATOR));
  const base = (local ? all.FIRESTORE_EMULATOR : FS_BASE) + root;
  let token = '';
  const call = (method, suffix, body) => {
    if (readOnly && !(suffix === ':runQuery' || (suffix === ':batchGet' && !body.newTransaction))) throw new FsError('opened for reading only', 0, 'READ_ONLY');
    for (let attempt = 1; ; attempt++) {
      token = token || (local ? 'owner' : accessToken(key));
      const r = request(base + suffix, { method: method, contentType: 'application/json', headers: { Authorization: 'Bearer ' + token }, payload: body === undefined ? undefined : JSON.stringify(body) });
      let data = null;
      try { data = r.body ? JSON.parse(r.body) : null; } catch (e) { data = null; }
      if (!r.error && r.code < 300) return data;
      const err = (Array.isArray(data) ? data[0] && data[0].error : data && data.error) || {};
      if (r.code === 404 && method === 'get') return null;
      if (r.code === 401 && attempt === 1 && !local) { token = accessToken(key, true); continue; }
      throw new FsError('Firestore: ' + (r.error || 'HTTP ' + r.code + ' ' + (err.status || '')), r.code || 0, err.status || (r.error ? 'UNAVAILABLE' : ''));
    }
  };
  const name = (c, id) => root + '/' + c + '/' + id;
  const encodeWrite = w => {
    if (w.del) return { delete: name(w.c, w.id) };
    const out = { update: { name: name(w.c, w.id), fields: encodeFields(w.fields) } };
    if (w.mask) out.updateMask = { fieldPaths: w.mask };
    if (w.create) out.currentDocument = { exists: false };
    if (w.exists) out.currentDocument = { exists: true };
    return out;
  };
  const read = (refs, options) => {
    const rows = call('post', ':batchGet', Object.assign({ documents: refs.map(r => name(r[0], r[1])) }, options || {})) || [];
    const got = { transaction: '' };
    rows.forEach(r => { if (r.transaction) got.transaction = r.transaction; if (r.found) got[r.found.name.slice(root.length + 1)] = decodeFields(r.found.fields); });
    return got;
  };
  const db = {
    project: key.project_id,
    getMany: refs => read(refs),
    /** filters: [[field, op, value]]; a value {ts: '…'} is a timestamp. */
    query: (collection, filters, limit) => {
      const fs = (filters || []).map(f => ({ fieldFilter: { field: { fieldPath: f[0] }, op: f[1], value: f[2] && f[2].ts ? { timestampValue: f[2].ts } : encodeValue(f[2]) } }));
      const q = { from: [{ collectionId: collection }] };
      if (fs.length) q.where = fs.length === 1 ? fs[0] : { compositeFilter: { op: 'AND', filters: fs } };
      if (limit) q.limit = limit;
      const out = {};
      (call('post', ':runQuery', { structuredQuery: q }) || []).forEach(r => { if (r.document) out[r.document.name.split('/').pop()] = decodeFields(r.document.fields); });
      return out;
    },
    commit: writes => { if (writes.length) call('post', ':commit', { writes: writes.map(encodeWrite) }); },
    /** decide(docs) returns the writes, or null to write nothing. A change
     *  made meanwhile by anyone makes the commit fail, and it is decided again. */
    txn: (refs, decide) => {
      for (let attempt = 1; ; attempt++) {
        const docs = read(refs, { newTransaction: { readWrite: {} } }), t = docs.transaction;
        const writes = decide(docs);
        if (!writes || !writes.length) { try { call('post', ':rollback', { transaction: t }); } catch (e) { /* it ends by itself */ } return false; }
        try { call('post', ':commit', { transaction: t, writes: writes.map(encodeWrite) }); return true; }
        catch (e) { if (!e.conflict || attempt >= 3) throw e; Utilities.sleep(150 * attempt); }
      }
    },
    /** Who owns these monitors, as Firebase Authentication says. */
    identities: uids => {
      const r = request('https://identitytoolkit.googleapis.com/v1/projects/' + key.project_id + '/accounts:lookup', {
        method: 'post', contentType: 'application/json', headers: { Authorization: 'Bearer ' + accessToken(key) }, payload: JSON.stringify({ localId: uids }),
      });
      if (r.error || r.code !== 200) throw new FsError('accounts: ' + (r.error || 'HTTP ' + r.code), r.code || 0, 'IDENTITY');
      const out = {};
      (JSON.parse(r.body).users || []).forEach(u => {
        let claims = {};
        try { claims = JSON.parse(u.customAttributes || '{}'); } catch (e) { claims = {}; }
        out[u.localId] = { e: text(u.email), v: u.emailVerified === true, d: u.disabled === true, a: claims.admin === true };
      });
      return out;
    },
  };
  return db;
}
