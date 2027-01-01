/** What Google and the website call. */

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
  // Asked anew: a stop during a run must not be undone by what the run read
  // before it.
  if (props().getProperty('desired') !== 'RUNNING') return [];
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
/** A signed message, good for two minutes and once. It can ask for a look at a
 *  monitor that is already saved, or for a round of the catalogue. Nothing it
 *  says starts a stopped engine, gives permission or ends a refusal. */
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
    if (['check', 'sync'].indexOf(fields[1]) < 0 || (fields[2] && !RE.monitorId.test(fields[2]))) return say({ ok: false, why: 'unknown' });
    if (all.desired !== 'RUNNING') return say({ ok: false, why: 'stopped' });
    if (tooMany(now)) return say({ ok: false, why: 'busy' });
    if (fields[1] === 'sync') return say(askForCatalogue(all, now));
    repairTriggers();
    const r = runEngine({ wake: true, monitorId: fields[2] });
    return say({ ok: true, status: r.status, checked: r.checked || 0, valid: r.valid || 0 });
  } catch (err) {
    log('a call could not be answered (' + (err && err.message) + ')');
    return say({ ok: false });
  }
}
/** One more round of the catalogue, by the same gate, in the same small steps
 *  and behind the same monitors as the four of the day. Once in half an hour:
 *  a theatre's answer is not asked for again sooner than that anyway. */
function askForCatalogue(all, now) {
  const meta = unpack(all, 'meta') || {}, cat = meta.cat || {}, gate = Object.assign(freshGate(), unpack(all, 'gate'));
  if (all.CATALOGUE !== 'ON') return { ok: false, why: 'catalogue_off' };
  const view = gateView(gate, Math.min(parseTime(all.ACCESS_ALLOWED_AT), now), now, !isProven(all));
  if (!view.open) return { ok: false, why: view.state };
  if (cat.slot && !cat.end) return { ok: true, status: 'running' };
  const last = Math.max(parseTime(all.SYNC_ASKED_AT), cat.began || 0);
  if (now - last < 30 * MIN) return { ok: false, why: 'recent', minutes: Math.ceil((30 * MIN - (now - last)) / MIN) };
  props().setProperty('SYNC_ASKED_AT', istIso(now));
  return { ok: true, status: 'asked' };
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
