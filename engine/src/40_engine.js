/** One run of the engine: read what is wanted, ask what is due, record what
 *  changed, send what is owed. Everything that must survive a crash is in
 *  Firestore before the next step relies on it. */

const C = { monitors: 'monitors', states: 'monitor_state', history: 'history', rev: 'config_rev', venues: 'engine_venues', events: 'engine_events',
  outbox: 'engine_outbox', status: 'engine_status', catalogue: 'engine_catalogue', runtime: 'engine_runtime' };

/** @param opts {wake?: boolean, monitorId?: string} */
function runEngine(opts) {
  opts = opts || {};
  const lock = LockService.getScriptLock();
  // A run that is under way does this one's work: nothing is asked twice.
  if (!lock.tryLock(opts.wake ? 20000 : 300)) return { status: 'busy' };
  const started = Date.now();
  Object.assign(METER, { fetches: 0, mails: 0, startedAt: started });
  let E = null;
  try {
    E = loadEngine(opts, started);
    if (mayRest(E)) E.rest = true;
    else {
      props().setProperty('run', String(started));
      work(E);
    }
  } catch (e) {
    log('run failed: ' + (e && e.message));
    if (!E) throw e;
    // Nothing below a failed run may read as a healthy one.
    if (E.mode === 'ok') E.mode = 'error';
    E.error = E.error || text(e && e.message);
  } finally {
    try { if (E) finishRun(E); } finally { lock.releaseLock(); }
  }
  return { status: E.mode, checked: E.checked, valid: E.valid, active: E.plan ? E.plan.mons.length : 0 };
}

function loadEngine(opts, now) {
  const all = props().getProperties();
  const cfg = mergeConfig(all.CONFIG);
  CONTEXT.cfg = cfg;
  CONTEXT.noTimeout = all.NO_TIMEOUT_OPTION === '1';
  const E = {
    opts: opts, now: now, all: all, cfg: cfg, db: null, mode: 'ok', error: '', checked: 0, valid: 0, sourceFetches: 0,
    gate: Object.assign(freshGate(), unpack(all, 'gate')), usage: unpack(all, 'usage') || [], plan: unpack(all, 'plan'),
    once: 0, groups: unpack(all, 'groups') || {}, tally: unpack(all, 'tally') || {}, journal: unpack(all, 'journal') || {},
    meta: Object.assign({ leaseUntil: 0, statusAt: 0, sweepAt: 0, guardAt: 0, crashed: 0, cost: {}, warn: {}, cat: {}, venues: {}, mailAt: 0, offlineSince: 0, lastOk: 0, lastCheck: 0 }, unpack(all, 'meta')),
    allowedUntil: Math.min(parseTime(all.ACCESS_ALLOWED_AT), now), unproven: !isProven(all), memory: {}, live: {}, quota: null, changed: false,
  };
  const before = Number(all.run) || 0;
  if (before) {
    // The last run never reached its end: whatever it was sending is looked
    // at again, and the source is first asked one thing.
    E.meta.crashed++;
    E.meta.sweepAt = 0;
    E.gate.probe = true;
  }
  return E;
}

/** Is there nothing at all to do in this minute? The trigger comes every
 *  minute, and that is most of a day's runtime: a run that would only look
 *  around ends here, without calling Firestore. The settings are still read
 *  before every request; between requests, and for the heartbeat, every three
 *  minutes, or every two while nothing is watched and a new monitor may come. */
function mayRest(E) {
  const m = E.meta, p = E.plan, fresh = (p && p.mons.length ? LOOK_EVERY : 2) * MIN - 15000;
  if (E.opts.wake || E.all.desired !== 'RUNNING' || !p || E.gate.probe || m.offlineSince || m.failing || !(m.restUntil > E.now)) return false;
  if (E.now - p.verifiedAt >= fresh || E.now - m.statusAt >= fresh) return false;
  if (Object.keys(E.journal).length || p.mons.some(x => E.now >= x.until) || (m.mailAt && m.mailAt <= E.now)) return false;
  return !catalogueWaits(E);
}

/** Until when nothing is due: for the next runs. */
function restUntil(E) {
  if (E.mode !== 'ok' || E.held || !E.active) return 0;
  return Object.keys(E.active).reduce((t, id) => { const r = E.groups[id] || {}; return Math.min(t, r.t ? Math.max(r.u || 0, dueAt(r.t, E.active[id].every)) : 0); }, E.now + HOUR);
}

function work(E) {
  if (E.all.desired !== 'RUNNING') { E.mode = 'stopped'; return; }
  const brake = hardStop(E.usage, E.now, E.cfg);
  if (brake) {
    E.mode = 'quota';
    E.error = 'the day\'s ' + brake + ' quota is used up';
    // What is left is for saying so, now and then.
    if (E.now - E.meta.statusAt < 10 * MIN) { E.quiet = true; return; }
  }
  E.db = openStore(E.all);
  if (brake) return;
  refreshPlan(E);
  const sinceVerified = E.plan ? E.now - E.plan.verifiedAt : Infinity;
  if (E.offline && sinceVerified > E.cfg.unverifiedGraceMin * MIN) {
    // Who is paused, whose monitor it is and what was refused cannot be
    // looked up: nothing is asked and nothing is sent until it can.
    E.mode = 'offline';
    return;
  }
  if (!E.offline) { flushJournal(E); expireMonitors(E); }
  planChecks(E);
  runChecks(E);
  saveResults(E);
  aside(E, () => sendOwed(E), 1);
  if (!E.offline) {
    // The catalogue never stands in the way of a check, a mail or the status.
    try { aside(E, () => catalogueStep(E), 0); } catch (e) { log('the catalogue goes on later (' + (e && e.message) + ')'); }
  }
}

/** Work that is not part of every check: its time and its requests are used,
 *  but are not taken for what a check costs. `usual`: the requests it makes in
 *  an ordinary run (the look for owed emails). */
function aside(E, go, usual) {
  const at = Date.now(), fetched = METER.fetches, source = E.sourceFetches;
  try { go(); } finally {
    if (METER.fetches - fetched > usual) { E.once += (Date.now() - at) / 1000; E.onceFetches = (E.onceFetches || 0) + METER.fetches - fetched - (E.sourceFetches - source); }
  }
}

function elapsed(E) { return (Date.now() - E.now) / 1000; }

// ── What is wanted ────────────────────────────────────────────────────────
function refreshPlan(E) {
  const p = E.plan;
  try {
    let changed = !p || E.opts.wake || E.now - p.at >= E.cfg.planMaxAgeMin * MIN;
    // The revision is read before the monitors: a change saved in between
    // then has a later revision and is seen at the next look.
    const mark = p ? p.mark : '2000-01-01T00:00:00Z';
    const revs = E.db.query(C.rev, [['at', 'GREATER_THAN', { ts: mark }]], 50);
    const times = Object.keys(revs).map(k => text(revs[k].at)).concat([mark]).sort();
    if (Object.keys(revs).length) changed = true;
    if (changed) aside(E, () => loadPlan(E, times[times.length - 1]), 0);
    E.plan.verifiedAt = E.now;
    E.offline = false;
    E.meta.offlineSince = 0;
  } catch (e) {
    if (!(e instanceof FsError)) throw e;
    E.offline = true;
    E.error = e.message;
    E.meta.offlineSince = E.meta.offlineSince || E.now;
    log('Firestore could not be read (' + e.message + ')');
    if (e.reason === 'CONFIG' || e.reason === 'UNAUTHENTICATED') warn(E, 'config', 'The engine cannot read its settings', 'Firestore refused the engine\'s key (' + e.message + '). No ticket is checked until this is put right. See docs/v3/SETUP.md, "Service account".');
    if (!E.plan) throw e;
  }
}

function loadPlan(E, mark) {
  const old = E.plan || { mons: [], ids: {}, reg: {} };
  const docs = E.db.query(C.monitors, [['engine', 'EQUAL', 'v3'], ['status', 'EQUAL', 'ACTIVE']], 300);
  const shared = E.db.getMany([['worker_runtime', 'bookmyshow_cooldown'], [C.runtime, 'gate']]);
  const hold = readLegacyHold(shared['worker_runtime/bookmyshow_cooldown'], E.now);
  Object.assign(E.gate, { legacyAt: hold.at, legacyWhy: hold.why, legacyUntil: hold.until, legacyRead: E.now });
  const kept = shared[C.runtime + '/gate'];
  if (kept && parseTime(kept.refused_at) > E.gate.refusedAt) { E.gate.refusedAt = parseTime(kept.refused_at); E.gate.why = text(kept.why); }
  const reg = mergeRegistry(BUILTIN_VENUES, E.db.query(C.venues, [], 100));
  const ids = old.ids, uids = Array.from(new Set(Object.keys(docs).map(k => text(docs[k].owner_uid)).filter(Boolean)));
  const stale = uids.filter(u => !ids[u] || E.now - ids[u].at > E.cfg.identityHours * HOUR);
  if (stale.length) {
    try {
      const got = E.db.identities(stale);
      stale.forEach(u => { ids[u] = Object.assign(got[u] || { gone: true }, { at: E.now, ok: E.now }); });
    } catch (e) {
      // Kept for a day at most; an owner never seen before waits.
      log('owners could not be looked up (' + e.message + ')');
      stale.forEach(u => { if (ids[u] && E.now - ids[u].ok > E.cfg.identityGraceHours * HOUR) delete ids[u]; });
    }
  }
  Object.keys(ids).forEach(u => { if (uids.indexOf(u) < 0) delete ids[u]; });
  const mons = [], rejected = {};
  Object.keys(docs).sort().forEach(id => {
    const who = ids[text(docs[id].owner_uid)];
    const r = compileMonitor(id, docs[id], reg, who && !who.gone ? who : null, E.now);
    if (r.mon) mons.push(r.mon);
    else { rejected[id] = who || !text(docs[id].owner_uid) ? r.reject : 'its owner could not be looked up yet'; E.live[id] = { owner: text(docs[id].owner_uid) }; }
  });
  const was = JSON.stringify(old.mons.map(m => [m.id, m.watch]));
  if (was !== JSON.stringify(mons.map(m => [m.id, m.watch]))) Object.keys(E.groups).forEach(g => { delete E.groups[g].h; });
  const askedBefore = {};
  old.mons.forEach(m => { askedBefore[m.id] = m.asked; });
  E.plan = { at: E.now, verifiedAt: E.now, mark: mark, mons: mons, ids: ids, reg: reg, rejected: rejected, told: old.told || {} };
  // "Check now", asked on the website, reaches the engine this way when the
  // direct call does not.
  mons.forEach(m => { if (m.asked && m.asked !== askedBefore[m.id] && E.now - m.asked < 30 * MIN) E.force = (E.force || []).concat(m.id); });
  tellRejected(E);
}

/** A monitor the engine leaves out says why, on its own card. */
function tellRejected(E) {
  const p = E.plan, writes = [];
  Object.keys(p.rejected).forEach(id => {
    if (p.told[id] === p.rejected[id] || !(E.live[id] || {}).owner) return;
    writes.push({ c: C.states, id: id, mask: ['owner_uid', 'last_error', 'last_error_kind', 'consecutive_errors', 'engine'], fields: {
      owner_uid: E.live[id].owner, last_error: 'Not monitored: ' + p.rejected[id] + '.', last_error_kind: 'ERROR', consecutive_errors: 1, engine: { state: 'rejected', reason: p.rejected[id] } } });
    p.told[id] = p.rejected[id];
  });
  Object.keys(p.told).forEach(id => { if (!p.rejected[id]) delete p.told[id]; });
  if (writes.length) E.db.commit(writes);
}

function expireMonitors(E) {
  E.plan.mons.filter(m => E.now >= m.until).forEach(m => {
    try {
      E.db.txn([[C.monitors, m.id]], docs => {
        const d = docs[C.monitors + '/' + m.id];
        if (!d || d.status !== 'ACTIVE' || parseTime(d.monitor_until) > E.now) return null;
        return [
          { c: C.monitors, id: m.id, exists: true, mask: ['status', 'stopped_at', 'stopped_reason'], fields: { status: 'EXPIRED', stopped_at: istIso(E.now), stopped_reason: 'Reached the end time you set.' } },
          historyWrite(m, 'EXPIRED', 'Monitoring expired — reached the end time you set.', E.now, 'expired-' + m.id + '-' + m.until),
        ];
      });
    } catch (e) { log('a monitor could not be marked expired (' + e.message + ')'); }
  });
  E.plan.mons = E.plan.mons.filter(m => E.now < m.until);
}

function historyWrite(mon, kind, message, at, seed, url, what) {
  const stamp = istIso(at).replace(/[-:]/g, '').slice(0, 15);
  return { c: C.history, id: stamp + '-' + mon.id.slice(0, 8) + '-' + tinyHash(seed).slice(0, 6), fields: {
    owner_uid: mon.owner, monitor_id: mon.id, kind: kind, message: message, movie: mon.title, language: mon.lang, poster_url: mon.poster,
    targets: what ? [what] : mon.targets.map(t => t.name + ' · ' + t.fmt), at: istIso(at), booking_url: url || '' } };
}

// ── What is due ───────────────────────────────────────────────────────────
function planChecks(E) {
  const mons = E.plan.mons, byId = {};
  mons.forEach(m => { byId[m.id] = m; });
  E.byId = byId;
  const known = (id, gid) => ((E.groups[gid] || {}).k || {})[id];
  const groups = E.active = buildGroups(mons, E.now, known, E.cfg);
  Object.keys(E.groups).forEach(id => { if (!groups[id] && E.now - (E.groups[id].t || 0) > 2 * HOUR) delete E.groups[id]; });
  const pace = E.meta.pace = E.meta.pace || { cost: {}, floor: null }, cost = costNow(pace.cost, E.meta.cost);
  const rounds = E.all.CATALOGUE === 'ON' ? E.cfg.catalogueSlots.length * Object.keys(E.plan.reg).length * E.cfg.catalogueDays / 24 : 0;      // venue-days an hour
  Object.assign(cost, { start: E.cfg.startupSec, more: 60 * (pace.extra || 0), moreFetches: rounds * 1.2 });
  E.quota = planQuota(groups, E.usage, E.now, cost, (g, at) => g.mons.some(id => isHigh(byId[id], g.date, known(id, g.id), at, E.cfg)), E.cfg, pace.floor);
  pace.floor = Object.keys(groups).length ? E.quota.floor : null;
  const wanted = {};
  if (E.opts.monitorId) wanted[E.opts.monitorId] = true;
  (E.force || []).forEach(id => { wanted[id] = true; });
  const due = [];
  Object.keys(groups).forEach(id => {
    const g = groups[id], rec = E.groups[id] || (E.groups[id] = { t: 0, ok: 0, f: 0, u: 0 });
    rec.b = rec.b || E.now;
    g.every = effectiveInterval(g, E.quota.floor, E.cfg);
    g.want = wantedInterval(g, E.cfg);
    g.forced = g.mons.some(m => wanted[m]);
    if (rec.u > E.now && !g.forced) return;
    if (g.forced || isDue(rec.t, g.every, E.now)) due.push(g);
  });
  // One of the same interval that is at least halfway there goes along, once:
  // from then on both are due in the same minute, and one run does for two.
  if (due.length && E.quota.reason !== 'requests') {
    const paces = due.map(g => g.every);
    Object.keys(groups).forEach(id => {
      const g = groups[id], rec = E.groups[id];
      if (due.indexOf(g) < 0 && g.every > 1 && paces.indexOf(g.every) >= 0 && !(rec.u > E.now) && E.now - rec.t >= g.every * MIN / 2) due.push(g);
    });
  }
  const late = g => (E.now - E.groups[g.id].t) / (g.every * MIN);
  due.sort((a, b) => (b.forced - a.forced) || (b.high - a.high) || (late(b) - late(a)));
  E.due = due;
}

/** Only the holder of the lease asks and sends. A second copy of the engine
 *  (another script, a test) stands by. */
function holdLease(E) {
  if (E.offline || E.meta.leaseUntil > E.now + 2 * MIN) return true;
  let mine = false;
  E.db.txn([[C.runtime, 'lease']], docs => { mine = leaseIsMine(E, docs); return mine ? [leaseWrite(E)] : null; });
  if (!mine) { E.mode = 'standby'; E.error = 'another copy of the engine is at work'; }
  return mine;
}
function leaseIsMine(E, docs) {
  const l = docs[C.runtime + '/lease'];
  return !l || l.holder === holderId(E) || parseTime(l.until) <= E.now;
}
function leaseWrite(E) {
  const until = E.now + E.cfg.leaseMin * MIN;
  E.meta.leaseUntil = until;
  return { c: C.runtime, id: 'lease', fields: { holder: holderId(E), until: istIso(until) } };
}
function holderId(E) { return 'script-' + tinyHash(ScriptApp.getScriptId()); }

/** Did the owner stop the engine, or take back the permission, while this run
 *  was under way? Looked at before every request and every email. */
function calledOff(E) {
  const all = props().getProperties();
  if (all.desired === 'RUNNING' && text(all.ACCESS_ALLOWED_AT) === text(E.all.ACCESS_ALLOWED_AT)) return false;
  if (all.desired !== 'RUNNING') E.mode = 'stopped';
  return true;
}

// ── Asking ────────────────────────────────────────────────────────────────
function runChecks(E) {
  E.answers = [];
  const cache = CacheService.getScriptCache();
  let view = gateView(E.gate, E.allowedUntil, E.now, E.unproven);
  if (!view.open && Object.keys(E.active).length) E.held = view;
  let queue = E.due.slice(0, E.cfg.maxGroupsPerTick);
  if (!queue.length) return;
  // Somebody asked within the last seconds: that answer serves this one too.
  queue = queue.filter(g => {
    const rec = E.groups[g.id];
    if (!g.forced || E.now - rec.ok >= E.cfg.freshSec * 1000) return true;
    const kept = cache.get('snap:' + g.id);
    if (!kept) return true;
    E.answers.push({ g: g, parsed: JSON.parse(kept), at: rec.ok, shared: true });
    return false;
  });
  if (!queue.length) return;
  if (!view.open) return;
  if (!holdLease(E)) return;
  while (queue.length && elapsed(E) < E.cfg.tickBudgetSec) {
    if (calledOff(E)) return;
    const solo = view.probe || E.groups[queue[0].id].n;
    const batch = solo ? [queue.shift()] : queue.splice(0, E.cfg.batchSize).filter(g => !E.groups[g.id].n || (queue.unshift(g), false));
    askSource(E, batch.map(g => ({ g: g, url: sourceUrl(g) })));
    view = gateView(E.gate, E.allowedUntil, Date.now(), E.unproven);
    if (!view.open) { E.held = view; break; }
  }
}

/** Ask for some venue-days at once and take in every answer. */
function askSource(E, batch) {
  if (!batch.length) return;
  const at = Date.now();
  E.sourceFetches += batch.length;
  const answers = requestAll(batch.map(b => ({ url: b.url, method: 'get' })));
  const read = batch.map((b, i) => {
    const r = classify(answers[i], at);
    let parsed = null, hash = '';
    if (r.kind === 'ok') {
      hash = tinyHash(answers[i].body);
      parsed = parseVenueDay(answers[i].body, b.g.date);
      if (parsed.kind === 'malformed') Object.assign(r, { kind: 'malformed', why: parsed.why });
    }
    return { g: b.g, r: r, parsed: parsed, hash: hash, at: at, catalogue: b.catalogue };
  });
  // The gravest answer has the last word on whether to ask again.
  const weight = { ok: 0, malformed: 1, failed: 2, page: 3, wait: 4, refused: 5 };
  read.sort((a, b) => weight[a.r.kind] - weight[b.r.kind]);
  let lost = false;
  read.forEach(x => {
    const rec = E.groups[x.g.id] || (E.groups[x.g.id] = { t: 0, ok: 0, f: 0, u: 0 });
    rec.t = E.now;
    if (x.r.kind !== 'malformed' && !(x.r.kind === 'failed' && answers.length > 1 && lost)) afterAnswer(E.gate, x.r, at, Math.random(), E.cfg);
    if (x.r.kind === 'failed' && answers.length > 1) { lost = true; rec.n = 1; }
    noteVenue(E, x);
    if (x.r.kind === 'ok') {
      Object.assign(rec, { ok: at, f: 0, u: 0, w: '', s: 'ok' });
      delete rec.n;
      E.valid++;
    } else if (x.r.kind !== 'refused' && x.r.kind !== 'wait') {
      rec.f++;
      rec.w = x.r.why;
      rec.s = x.r.kind === 'malformed' ? 'unreadable' : 'unavailable';
      E.meta.lastFail = { at: at, venue: x.g.venue, date: x.g.date, why: text(x.r.why).slice(0, 160) };
      // The first slip is tried again at the next minute, then less often.
      rec.u = E.now + (rec.f === 1 ? 50000 : backoffMs(rec.f - 1, x.r.retry, Math.random(), E.cfg));
      if (x.r.kind === 'malformed' && rec.f >= E.cfg.schemaWarnAfter) {
        warn(E, 'schema', 'BookMyShow\'s answer can no longer be read', 'The answer for ' + x.g.venue + ' on ' + dateLabel(x.g.date) + ' could not be read ' + rec.f + ' times in a row: ' + x.r.why + '. Nothing is reported as sold out because of it, but new tickets there would not be seen.');
      }
    }
    E.checked++;
    if (x.r.kind === 'refused') onRefused(E);
    E.answers.push(x);
  });
}

function onRefused(E) {
  E.changed = true;
  const fields = { refused_at: istIso(E.gate.refusedAt), why: E.gate.why, source: PROVIDER };
  try { if (!E.offline) E.db.commit([{ c: C.runtime, id: 'gate', fields: fields }]); } catch (e) { log('the refusal is kept in the script only (' + e.message + ')'); }
  props().setProperty('gate', JSON.stringify(E.gate));       // at once: a crash must not forget it
  warn(E, 'refused', 'BookMyShow refused: monitoring has stopped', 'BookMyShow refused the engine\'s request (' + E.gate.why + ') at ' + momentLabel(E.gate.refusedAt) + ' IST. Every request has stopped. It is not tried again by itself, and not from anywhere else. Your monitors are kept, and nothing is shown as sold out because of this.\n\nIf you decide that asking again is all right, see docs/v3/OPERATIONS.md, "After a refusal".');
}

/** What is known of each theatre, for the website's list. */
function noteVenue(E, x) {
  const v = E.meta.venues[x.g.venue] || (E.meta.venues[x.g.venue] = { ok: 0, t: 0, s: '' });
  v.t = x.at;
  if (x.r.kind === 'ok') { v.s = 'ok'; if (x.parsed.shows.length) v.ok = x.at; }      // an empty day proves nothing about the codes
  else v.s = x.r.kind === 'refused' ? 'refused' : 'unavailable';
}
