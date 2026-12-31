/** What Google and the owner call. Nothing else in these files needs running. */

/** The one-minute trigger. */
function tick() { return runEngine({}); }

/** The second trigger, every six hours: puts the first one back if it is gone
 *  and nobody stopped the engine on purpose, and clears old records. */
function guard() {
  const all = props().getProperties();
  if (all.desired !== 'RUNNING') return;
  repairTriggers();
  try { clearOld(all); } catch (e) { log('old records were not cleared (' + e.message + ')'); }
}

function triggerNames() { return ScriptApp.getProjectTriggers().map(t => t.getHandlerFunction()); }
function repairTriggers() {
  const have = triggerNames(), made = [];
  if (have.indexOf('tick') < 0) { ScriptApp.newTrigger('tick').timeBased().everyMinutes(1).create(); made.push('tick'); }
  if (have.indexOf('guard') < 0) { ScriptApp.newTrigger('guard').timeBased().everyHours(6).create(); made.push('guard'); }
  if (made.length) log('put back: ' + made.join(', '));
  return made;
}
/** Every hour the running engine looks after both triggers, too. */
function keepTriggers(E) {
  if (E.all.desired !== 'RUNNING' || E.now - E.meta.guardAt < HOUR) return;
  E.meta.guardAt = E.now;
  repairTriggers();
}

function clearOld(all) {
  const db = openStore(all), cfg = mergeConfig(all.CONFIG), before = istIso(Date.now() - cfg.keepDays * DAY);
  const writes = [];
  [[C.outbox, 'created_at'], [C.events, 'detected_at']].forEach(x => { Object.keys(db.query(x[0], [[x[1], 'LESS_THAN', before]], 100)).forEach(id => writes.push({ c: x[0], id: id, del: true })); });
  Object.keys(db.query(C.catalogue, [['date', 'LESS_THAN', addDays(istDate(Date.now()), -2)]], 100)).forEach(id => writes.push({ c: C.catalogue, id: id, del: true }));
  for (let i = 0; i < writes.length; i += 200) db.commit(writes.slice(i, i + 200));
}

// ── The website's call ────────────────────────────────────────────────────
/** "Check now": a signed message, good for two minutes and once. The only
 *  thing it can ask for is a look at a monitor that is already saved. */
function doPost(e) {
  const say = o => ContentService.createTextOutput(JSON.stringify(o)).setMimeType(ContentService.MimeType.JSON);
  try {
    const all = props().getProperties(), secret = text(all.WAKE_SECRET);
    const raw = e && e.postData ? text(e.postData.contents) : '';
    if (secret.length < 32 || !raw || raw.length > 2000) return say({ ok: false });
    const m = JSON.parse(raw), now = Date.now();
    const fields = [text(m.v), text(m.action), text(m.monitor_id), text(m.ts), text(m.nonce)];
    if (!sameText(hmacHex(fields.join('\n'), secret), text(m.sig))) return say({ ok: false });
    if (fields[0] !== '1' || Math.abs(now - Number(m.ts) * 1000) > 120000 || !/^[0-9a-f]{32}$/.test(fields[4])) return say({ ok: false, why: 'expired' });
    if (!once(fields[4], now)) return say({ ok: false, why: 'seen' });
    if (fields[1] !== 'check' || (fields[2] && !RE.monitorId.test(fields[2]))) return say({ ok: false, why: 'unknown' });
    if (all.desired !== 'RUNNING') return say({ ok: false, why: 'stopped' });
    if (tooMany(now)) return say({ ok: false, why: 'busy' });
    repairTriggers();
    const r = runEngine({ wake: true, monitorId: fields[2] });
    return say({ ok: true, status: r.status, checked: r.checked || 0, valid: r.valid || 0 });
  } catch (err) {
    log('a call could not be answered (' + (err && err.message) + ')');
    return say({ ok: false });
  }
}
function doGet() { return ContentService.createTextOutput('TicketRadar engine'); }

function sameText(a, b) {
  if (a.length !== b.length) return false;
  let d = 0;
  for (let i = 0; i < a.length; i++) d |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return d === 0;
}
/** Each message counts once. Kept in the properties, which do not forget early. */
function once(nonce, now) {
  const lock = LockService.getUserLock();
  if (!lock.tryLock(5000)) return false;
  try {
    let seen = {};
    try { seen = JSON.parse(props().getProperty('nonces') || '{}'); } catch (e) { return false; }
    Object.keys(seen).forEach(k => { if (now - seen[k] > 5 * MIN) delete seen[k]; });
    if (seen[nonce] || Object.keys(seen).length >= 150) return false;
    seen[nonce] = now;
    props().setProperty('nonces', JSON.stringify(seen));
    return true;
  } finally { lock.releaseLock(); }
}
function tooMany(now) {
  const cache = CacheService.getScriptCache(), key = 'wakes:' + Math.floor(now / MIN), n = Number(cache.get(key)) || 0;
  cache.put(key, String(n + 1), 120);
  return n >= 6;
}

// ── For the owner, in the Apps Script editor ──────────────────────────────
/** 1. Checks the settings. Sends one test email. Asks no cinema anything. */
function checkSetup() {
  const all = props().getProperties(), out = [];
  const line = (ok, what) => { out.push((ok ? 'OK    ' : 'FIX   ') + what); return ok; };
  CONTEXT.cfg = mergeConfig(all.CONFIG);
  try {
    const db = openStore(all);
    db.getMany([[C.runtime, 'lease']]);
    line(true, 'Firestore answers (project ' + db.project + ')');
    try { db.identities(['nobody']); line(true, 'Firebase accounts can be looked up'); }
    catch (e) { line(false, 'Firebase accounts cannot be looked up: give the service account the role "Firebase Authentication Viewer" (' + e.message + ')'); }
  } catch (e) { line(false, 'Firestore: ' + e.message); }
  line(text(all.WAKE_SECRET).length >= 32, 'WAKE_SECRET has at least 32 characters');
  const hc = /^https:\/\/hc-ping\.com\/[0-9a-f-]{36}$/.test(text(all.HEALTHCHECK_URL));
  line(hc, 'HEALTHCHECK_URL is a healthchecks.io ping address');
  if (hc) {
    const probe = o => UrlFetchApp.fetch(all.HEALTHCHECK_URL + '/log', Object.assign({ method: 'post', payload: 'set-up check', muteHttpExceptions: true }, o)).getResponseCode();
    try { line(probe({ timeoutSeconds: CONTEXT.cfg.fetchTimeoutSec }) === 200, 'the alarm answers'); props().deleteProperty('NO_TIMEOUT_OPTION'); }
    catch (e) {
      try { line(probe({}) === 200, 'the alarm answers (without a time limit of our own)'); props().setProperty('NO_TIMEOUT_OPTION', '1'); }
      catch (e2) { line(false, 'the alarm does not answer: ' + e2.message); }
    }
  }
  const to = ownerAddress(all);
  if (line(!!to, 'an address for warnings')) {
    try { sendMail(to, { subject: 'TicketRadar engine — test email', text: 'The engine can send email. This is a test, not a ticket alert.', html: '<p>The engine can send email. This is a test, not a ticket alert.</p>' }); line(true, 'a test email was accepted for delivery: look in the inbox'); }
    catch (e) { line(false, 'email: ' + e.message); }
  }
  line(true, 'emails left today: ' + mailLeft());
  out.push('NOTE  requests to BookMyShow: ' + (parseTime(all.ACCESS_ALLOWED_AT) ? 'allowed by the owner at ' + all.ACCESS_ALLOWED_AT : 'not allowed yet, so none is sent'));
  log(out.join('\n'));
  return out;
}

/** 2. Starts the engine: two triggers for everything, once. */
function startEngine() {
  props().setProperties({ desired: 'RUNNING' });
  repairTriggers();
  log('The engine is running. Triggers: ' + triggerNames().join(', '));
}

/** Stops the engine. Nothing puts it back but startEngine. */
function stopEngine() {
  props().setProperties({ desired: 'STOPPED' });
  ScriptApp.getProjectTriggers().forEach(t => { if (['tick', 'guard'].indexOf(t.getHandlerFunction()) >= 0) ScriptApp.deleteTrigger(t); });
  log('The engine is stopped.');
}

/** The owner's decision that BookMyShow's cinema address may be asked. It
 *  covers every refusal recorded up to now and none after: a later refusal
 *  stops everything again. Read docs/v3/OPERATIONS.md before running it. */
function authoriseCinemaAccess() {
  const at = istIso(Date.now());
  props().setProperty('ACCESS_ALLOWED_AT', at);
  log('Requests to ' + SOURCE_URL + ' are allowed from ' + at + '. A refusal after this moment stops them again.');
}
/** Takes that decision back. */
function withdrawCinemaAccess() {
  props().deleteProperty('ACCESS_ALLOWED_AT');
  log('No request is sent to BookMyShow any more.');
}

/** One request for one theatre and today's date, by hand, through the same
 *  gate as everything else. Says what came back; saves and mails nothing. */
function verifyOneTheatre() {
  const all = props().getProperties(), code = text(all.VERIFY_VENUE) || 'ALUC';
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(20000)) { log('The engine is at work; try again in a minute.'); return; }
  try {
    const E = loadEngine({}, Date.now());
    E.db = openStore(all);
    refreshPlan(E);
    if (E.offline) { log('Not asked: ' + E.error); return; }
    const view = gateView(E.gate, E.allowedUntil, E.now), reg = E.plan.reg[code];
    if (!reg) { log('Not asked: ' + code + ' is not in the list of theatres.'); return; }
    if (!view.open) { log('Not asked: ' + view.why + '.'); return; }
    if (!holdLease(E)) { log('Not asked: ' + E.error); return; }
    E.active = {}; E.answers = [];
    const g = { venue: code, company: reg.company, date: text(all.VERIFY_DATE) || istDate(E.now) };
    g.id = groupId(g.venue, g.company, g.date);
    askSource(E, [{ g: g, url: sourceUrl(g) }]);
    const x = E.answers[0];
    addUsage(E.usage, E.now, { fetch: METER.fetches });
    const out = {};
    ['gate', 'meta', 'usage'].forEach(k => pack(out, k, E[k], E.all));
    props().setProperties(out);
    if (x.r.kind !== 'ok') { log('VERDICT: ' + x.r.kind.toUpperCase() + ' — ' + x.r.why); return; }
    const s = x.parsed.shows, uniq = f => Array.from(new Set(s.map(f))).filter(Boolean);
    log('VERDICT: ' + (s.length ? 'ANSWERED' : 'ANSWERED, WITHOUT SHOWS (this proves little: try another date)') + '\nshows: ' + s.length + '\nfilms: ' + uniq(y => y.title).length + '\nscreens: ' + uniq(y => y.screen).join(', ') +
      '\nformats: ' + uniq(y => y.dimension).join(', ') + '\ncategory codes seen: ' + Array.from(new Set([].concat.apply([], s.map(y => y.cats.map(c => c.status === null ? '?' : c.status))))).sort().join(', ') + '\nproblems: ' + (x.parsed.problems.join('; ') || 'none'));
  } finally { lock.releaseLock(); }
}
