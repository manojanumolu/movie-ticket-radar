/** From answers to records, events and mail. */

function loadMemories(E, ids) {
  const cache = CacheService.getScriptCache();
  const kept = cache.getAll(ids.map(id => 'ms:' + id)) || {}, missing = [];
  ids.forEach(id => {
    if (E.memory[id]) return;
    const s = kept['ms:' + id];
    if (s) { try { E.memory[id] = JSON.parse(s); return; } catch (e) { /* read it from the store */ } }
    missing.push(id);
  });
  if (missing.length && !E.offline) {
    const docs = E.db.getMany(missing.map(id => [C.states, id]));
    missing.forEach(id => {
      const d = docs[C.states + '/' + id];
      let m = null;
      try { m = d && d.engine_memory ? JSON.parse(d.engine_memory) : null; } catch (e) { m = null; }
      E.memory[id] = m && m.v === 3 ? m : freshMemory('', d ? 1 : 0);
    });
  }
  ids.forEach(id => {
    const mon = E.byId[id], m = E.memory[id];
    if (!m) return;                                           // offline and not at hand: no memory, no alert
    if (m.watch !== mon.watch) E.memory[id] = Object.assign(freshMemory(mon.watch, m.watch ? m.resets + 1 : m.resets), { checks: m.checks, oks: m.oks });
    pruneMemory(E.memory[id], istDate(E.now));
  });
}

function saveResults(E) {
  const now = E.now, touched = {}, items = {};
  E.answers.forEach(x => { if (E.active[x.g.id] && !x.catalogue) E.active[x.g.id].mons.forEach(id => { touched[id] = true; }); });
  // A hold or a slower pace is news for every monitor, checked or not.
  const holdKey = E.held ? E.held.state + E.held.until : '';
  if (holdKey !== (E.meta.holdKey || '')) { E.meta.holdKey = holdKey; E.plan.mons.forEach(m => { touched[m.id] = true; }); }
  const paceKey = Object.keys(E.active).map(k => E.active[k].every).join();
  if (paceKey !== E.meta.paceKey) { E.meta.paceKey = paceKey; E.plan.mons.forEach(m => { touched[m.id] = true; }); }
  const ids = Object.keys(touched).filter(id => E.byId[id]);
  if (!ids.length) return;
  const cache = CacheService.getScriptCache();
  E.answers.forEach(x => {
    if (x.catalogue || !E.active[x.g.id]) return;
    const g = E.active[x.g.id], rec = E.groups[g.id], good = !!x.parsed && x.parsed.kind !== 'malformed';
    g.mons.forEach(id => {
      const t = E.tally[id] || (E.tally[id] = [0, 0, 0]);
      if (!x.shared) t[0]++;
      if (good) { if (!x.shared) t[1]++; t[2] = Math.max(t[2], x.at); }
    });
    if (!good) return;
    if (!x.shared) {
      x.same = rec.h === x.hash && !rec.a && !g.forced;
      delete rec.h;                                           // known again once what it said is stored
      const s = JSON.stringify(x.parsed);
      if (s.length < 95000) { try { cache.put('snap:' + g.id, s, 1800); } catch (e) { /* only a convenience */ } }
    }
  });
  loadMemories(E, ids);
  E.answers.forEach(x => {
    if (x.catalogue || !x.parsed || x.parsed.kind === 'malformed' || x.same || !E.active[x.g.id]) return;
    const g = E.active[x.g.id], rec = E.groups[g.id];
    let attention = false;
    rec.k = {};
    g.mons.forEach(id => {
      const mon = E.byId[id], ms = E.memory[id];
      if (!ms) { attention = true; return; }
      let out;
      try { out = applyAnswer(mon, ms, { id: g.id, venue: g.venue }, x.parsed, now, E.cfg); }
      catch (e) { giveUpOn(E, id, e); attention = true; return; }
      attention = attention || out.attention;
      rec.k[id] = Array.from(new Set(Object.keys(ms.shows).filter(k => ms.shows[k].gid === g.id && !ms.shows[k].gone).map(k => ms.shows[k].t))).sort();
      if (out.items.length) { const by = items[id] || (items[id] = {}); by[g.venue] = (by[g.venue] || []).concat(out.items); }
    });
    rec.a = attention ? 1 : 0;
    const bad = x.parsed.problems.length + x.parsed.shows.reduce((n, s) => n + s.problems.length, 0);
    rec.p = bad;
  });

  // Seen when the answer came, not when the run began.
  const seen = E.answers.reduce((m, x) => Math.max(m, x.at || 0), now);
  const events = {};
  Object.keys(items).forEach(id => {
    const mon = E.byId[id], ms = E.memory[id];
    try { Object.keys(items[id]).forEach(venue => {
      const eid = sha256(eventSeed(mon, ms, items[id][venue])).slice(0, 40);
      events[eid] = { mon: mon, alert: buildAlert(mon, venue, items[id][venue], seen), still: items[id][venue].every(i => i.type === 'still') };
      ms.alertAt = now;
    }); } catch (e) { giveUpOn(E, id, e); }
  });
  const writes = {};
  ids.forEach(id => {
    const ms = E.memory[id], t = E.tally[id];
    if (!ms || ms.drop) return;
    const doc = stateDoc(E, E.byId[id], ms, t);
    const said = Object.keys(doc.targets).map(k => [k, doc.targets[k].availability, doc.targets[k].time_labels]);
    const sig = tinyHash(JSON.stringify([said, doc.last_error, doc.held, doc.held_until, doc.engine.effective_minutes, doc.engine.reason, doc.engine.high_priority, doc.engine.state]));
    const every = Math.max(E.cfg.stateEveryMin, Math.ceil(E.plan.mons.length / 6)) * MIN;
    if (items[id] || ms.sig !== sig || now - ms.saved >= every) { ms.sig = sig; writes[id] = true; }
  });
  // As often as something changes, or every ten minutes: not once a check.
  aside(E, () => commitResults(E, writes, events), 0);
  E.answers.forEach(x => {
    if (x.catalogue || x.shared || !x.hash || !E.active[x.g.id] || !x.parsed || x.parsed.kind === 'malformed') return;
    if (E.active[x.g.id].mons.every(id => E.memory[id] && !E.memory[id].drop)) E.groups[x.g.id].h = x.hash;
  });
  const put = {};
  ids.forEach(id => { if (E.memory[id] && !E.memory[id].drop) put['ms:' + id] = JSON.stringify(E.memory[id]); });
  try { cache.putAll(put, 21600); } catch (e) { cache.removeAll(Object.keys(put)); log('the working copies could not be kept; they are read again'); }
}

/** One monitor failed in this run; the others go on. Its working copy is thrown
 *  away: the next check starts from what is stored and finds the same change,
 *  with the same event id. */
function giveUpOn(E, id, e) {
  const why = text(e && e.message);
  log('a monitor could not be brought up to date (' + why + ')');
  E.failed = why || 'unknown';
  E.memory[id].drop = true;
  CacheService.getScriptCache().remove('ms:' + id);
  Object.keys(E.active || {}).forEach(g => { if (E.active[g].mons.indexOf(id) >= 0 && E.groups[g]) delete E.groups[g].h; });
}

/** The record the website already knows (monitor/state.py, MonitorState),
 *  with the engine's own part beside it. */
function stateDoc(E, mon, ms, tally) {
  const t = tally || [0, 0, 0], now = E.now;
  const lastOk = Math.max(ms.lastOk, t[2]);
  const mine = Object.keys(E.active).map(k => E.active[k]).filter(g => g.mons.indexOf(mon.id) >= 0);
  const every = mine.reduce((m, g) => Math.min(m, g.every), 60), want = mine.reduce((m, g) => Math.min(m, g.want), 60);
  const targets = {};
  mon.targets.forEach(target => {
    const s = targetSummary(ms, target), old = (ms.tv = ms.tv || {})[target.key] || {};
    // "Cannot tell" keeps the last real answer, with the time it was seen.
    const a = s.availability === 'UNKNOWN' && old.a ? old.a : s.availability;
    if (old.a !== a) { old.a = a; old.since = now; }
    if (s.availability !== 'UNKNOWN') old.seen = Math.max(old.seen || 0, lastOk);
    ms.tv[target.key] = old;
    const label = p => (new Set(s.times.map(x => x[0])).size > 1 ? dateLabel(p[0]).replace(/^\w+, (.*) \d{4}$/, '$1') + ' · ' : '') + timeLabel(p[1]);
    const dates = Array.from(new Set(s.times.map(p => p[0])));
    const alerted = a === 'AVAILABLE' && ms.alertAt;
    targets[target.key] = {
      availability: a, since: istIso(old.since), seen_at: istIso(old.seen || 0), showtime_keys: s.keys.slice(0, 60),
      time_labels: s.times.map(label).slice(0, 60), time_links: s.times.slice(0, 60).map(p => [label(p), bookingUrl(target, p[0])]),
      date_code: dates[0] || '', date_codes: dates, booking_url: bookingUrl(target, dates[0] || mine.map(g => g.date).sort()[0] || istDate(now)),
      notified_availability: alerted ? 'AVAILABLE' : 'UNKNOWN', notified_at: alerted ? istIso(ms.alertAt) : null,
      notified_showtime_keys: [], new_showtime_notice_at: null,
    };
  });
  // What is wrong now, at any of its theatres: one that answers does not
  // hide another that does not.
  const wrong = mine.filter(g => (E.groups[g.id] || {}).f > 0).sort((a, b) => E.groups[b.id].f - E.groups[a.id].f)[0];
  const errors = wrong ? E.groups[wrong.id].f : 0;
  const doc = {
    owner_uid: mon.owner, last_check_at: istIso(Math.max(ms.lastTry, t[0] ? now : 0)), last_success_at: istIso(lastOk),
    check_count: ms.checks + t[0], success_count: ms.oks + t[1], consecutive_errors: errors,
    last_error: wrong ? wrong.venue + ', ' + dateLabel(wrong.date) + ': ' + E.groups[wrong.id].w + '. This is not a "no tickets" answer.' : '', last_error_kind: wrong ? 'ERROR' : '',
    last_email_error: ms.mailError || '', targets: targets,
    engine: {
      version: ENGINE_VERSION, state: mine.length ? 'watching' : 'waiting', wanted_minutes: want, effective_minutes: every, chosen_minutes: mon.base,
      high_priority: mine.some(g => g.high), reason: every > want ? (E.quota.reason === 'requests' ? 'daily request budget' : 'daily runtime budget') : '',
      groups: mine.map(g => g.id), unsupported: mon.missing, mail: ms.mail || null,
    },
  };
  if (E.held) {
    doc.held = E.held.state === 'refused' ? 'refused' : E.held.until ? 'paused' : 'stopped';
    doc.held_since = istIso(E.gate.refusedAt || E.gate.legacyAt || now);
    if (E.held.until) doc.held_until = istIso(E.held.until);
    doc.engine.hold = E.held.why;
  }
  return doc;
}

function commitResults(E, writes, events) {
  const ids = Object.keys(writes);
  E.fresh = [];
  if (!ids.length) return;
  const eids = Object.keys(events);
  const docs = {};
  ids.forEach(id => {
    const ms = E.memory[id], t = E.tally[id] || [0, 0, 0];
    docs[id] = stateDoc(E, E.byId[id], ms, t);
    ms.checks += t[0]; ms.oks += t[1]; ms.lastTry = t[0] ? E.now : ms.lastTry; ms.lastOk = Math.max(ms.lastOk, t[2]);
    ms.saved = E.now;
    delete E.tally[id];
    docs[id].engine_memory = JSON.stringify(ms);
  });
  if (E.offline) { journalEvents(E, events); return; }
  const attempt = some => E.db.txn(
    [[C.runtime, 'lease']].concat(some.map(id => [C.monitors, id]), eids.filter(e => some.indexOf(events[e].mon.id) >= 0).map(e => [C.outbox, e])),
    found => {
      if (!leaseIsMine(E, found)) throw new FsError('another copy of the engine is at work', 0, 'LEASE');
      const out = [leaseWrite(E)];
      E.fresh = E.fresh.filter(e => some.indexOf(events[e].mon.id) < 0);
      some.forEach(id => {
        const d = found[C.monitors + '/' + id], mon = E.byId[id];
        // Paused, deleted or turned into another watch while it was checked:
        // what was seen for it is not recorded and not mailed.
        const same = d && d.status === 'ACTIVE' && d.owner_uid === mon.owner && d.engine === 'v3' &&
          (compileMonitor(id, d, E.plan.reg, E.plan.ids[mon.owner], E.now).mon || {}).watch === mon.watch;
        if (!same) { E.memory[id].drop = true; E.plan.at = 0; return; }
        out.push({ c: C.states, id: id, fields: docs[id] });
      });
      eids.forEach(e => {
        const ev = events[e], mon = ev.mon;
        if (some.indexOf(mon.id) < 0 || E.memory[mon.id].drop || found[C.outbox + '/' + e]) return;
        out.push({ c: C.events, id: e, fields: { owner_uid: mon.owner, monitor_id: mon.id, kind: ev.alert.kind, detected_at: ev.alert.detected_at, line: alertLine(ev.alert), alert: ev.alert } });
        out.push({ c: C.outbox, id: e, fields: { owner_uid: mon.owner, monitor_id: mon.id, movie: mon.title, line: alertLine(ev.alert), status: 'pending', open: true, attempts: 0, repeat: false, still: ev.still, created_at: istIso(E.now), next_at: istIso(E.now), error: '' } });
        if (!ev.still) out.push(historyWrite(mon, ev.alert.kind === 'new_show' ? 'NEW_SHOWTIME' : 'TICKETS_LIVE', alertLine(ev.alert), E.now, 'seen' + e, ev.alert.booking_url, alertLine(ev.alert)));
        E.fresh.push(e);
      });
      return out;
    });
  E.events = events;
  try { attempt(ids); }
  catch (e) {
    if (!(e instanceof FsError)) throw e;
    if (e.reason === 'LEASE') { E.mode = 'standby'; E.error = e.message; E.fresh = []; ids.forEach(id => { E.memory[id].drop = true; }); return; }
    // One monitor's record must not hold back the others'.
    ids.forEach(id => {
      try { attempt([id]); }
      catch (e2) {
        giveUpOn(E, id, e2);
      }
    });
  }
  ids.forEach(id => { if (E.memory[id] && E.memory[id].drop) CacheService.getScriptCache().remove('ms:' + id); });
}

// ── Firestore away for a few minutes ──────────────────────────────────────
/** Within the grace time an alert still goes out, once: it is written down in
 *  the script first, and moved to Firestore when that answers again. */
function journalEvents(E, events) {
  Object.keys(events).forEach(e => {
    if (E.journal[e]) return;
    const ev = events[e];
    if (ev.still) return;
    E.journal[e] = { st: 'sending', at: E.now, mon: { id: ev.mon.id, owner: ev.mon.owner, title: ev.mon.title, lang: ev.mon.lang, poster: ev.mon.poster, targets: ev.mon.targets.map(t => ({ name: t.name, fmt: t.fmt })) }, alert: ev.alert };
    const out = {};
    pack(out, 'journal', E.journal, E.all);
    props().setProperties(out);
    if (E.mode !== 'stopped') calledOff(E);
    if (E.mode === 'stopped' || mailLeft() <= E.cfg.reserveMails) { E.journal[e].st = 'pending'; return; }
    try { sendMail(ev.mon.email, renderAlert(ev.alert, {})); E.journal[e].st = 'accepted'; }
    catch (err) { E.journal[e].st = 'pending'; E.journal[e].error = text(err.message).slice(0, 200); }
  });
}

function flushJournal(E) {
  Object.keys(E.journal).forEach(e => {
    const j = E.journal[e], done = j.st === 'accepted', at = istIso(j.at);
    try {
      E.db.txn([[C.outbox, e], [C.monitors, j.mon.id]], found => {
        if (found[C.outbox + '/' + e] || !found[C.monitors + '/' + j.mon.id]) return null;
        const out = [
          { c: C.events, id: e, fields: { owner_uid: j.mon.owner, monitor_id: j.mon.id, kind: j.alert.kind, detected_at: at, line: alertLine(j.alert), alert: j.alert } },
          { c: C.outbox, id: e, fields: { owner_uid: j.mon.owner, monitor_id: j.mon.id, movie: j.mon.title, line: alertLine(j.alert), status: done ? 'accepted' : j.st, open: !done, attempts: done || j.st === 'sending' ? 1 : 0, repeat: false, still: false, created_at: at, next_at: at, claimed_at: at, accepted_at: done ? at : null, error: j.error || '' } },
        ];
        if (done) out.push(historyWrite(j.mon, 'MAILED', 'Email accepted for delivery — ' + alertLine(j.alert), j.at, e, j.alert.booking_url));
        return out;
      });
      delete E.journal[e];
      E.meta.sweepAt = 0;
    } catch (err) { log('a kept alert could not be moved to Firestore (' + err.message + ')'); }
  });
}

// ── Sending ───────────────────────────────────────────────────────────────
function sendOwed(E) {
  if (E.offline || E.mode === 'standby') return;
  const queue = (E.fresh || []).slice();
  if (E.now - E.meta.sweepAt >= E.cfg.outboxSweepMin * MIN || (E.meta.mailAt && E.meta.mailAt <= E.now)) {
    try {
      const open = E.db.query(C.outbox, [['open', 'EQUAL', true]], 50);
      E.meta.sweepAt = E.now;
      E.meta.mailAt = 0;
      const spent = Object.keys(open).some(e => open[e].error === MAIL_QUOTA_OUT) && mailLeft() <= E.cfg.reserveMails;
      Object.keys(open).sort((a, b) => (open[a].created_at < open[b].created_at ? -1 : 1)).forEach(e => {
        if (queue.indexOf(e) >= 0) return;
        // Put off until a time that has not come, or for a quota that is still
        // used up: looked at again then, without three requests for each now.
        const o = open[e], later = parseTime(o.next_at), old = E.now - parseTime(o.created_at) > E.cfg.mailMaxAgeMin * MIN;
        const again = o.status === 'sending' || old ? 0 : later > E.now + 1000 ? later : spent && o.error === MAIL_QUOTA_OUT ? E.now + 30 * MIN : 0;
        if (again) E.meta.mailAt = Math.min(E.meta.mailAt || Infinity, again); else queue.push(e);
      });
    } catch (e) { log('owed emails could not be looked up (' + e.message + ')'); }
  }
  queue.forEach(e => {
    if (elapsed(E) > E.cfg.tickBudgetSec + 15) { E.meta.mailAt = E.now; return; }
    if (E.mode !== 'stopped') calledOff(E);
    if (E.mode === 'stopped') return;                        // still owed, if the engine is started again in time
    try { sendOne(E, e); } catch (err) { log('an email is still owed (' + err.message + ')'); E.meta.mailAt = E.now + MIN; }
  });
}

const MAIL_QUOTA_OUT = 'today\'s email quota is used up';

/** What to do with one outbox record now, as stored. Pure. */
function mailStep(o, monitor, now, cfg) {
  if (!o || !o.open) return { act: 'none' };
  if (!monitor || monitor.status === 'STOPPED' || monitor.owner_uid !== o.owner_uid) return { act: 'close', status: 'cancelled', error: 'the monitor was paused, stopped or deleted before the email went out' };
  if (o.status === 'sending') {
    if (now - parseTime(o.claimed_at) < cfg.sendingStaleMin * MIN) return { act: 'none' };
    // The run that was sending it ended: it may or may not have gone out. One
    // clearly marked repeat costs less than a missed show; a second does not.
    if (o.repeat) return { act: 'close', status: 'uncertain', error: 'sent twice without a confirmation; not sent again' };
    return { act: 'send', repeat: true };
  }
  if (parseTime(o.next_at) > now + 1000) return { act: 'later', at: parseTime(o.next_at) };
  if (now - parseTime(o.created_at) > cfg.mailMaxAgeMin * MIN) return { act: 'close', status: 'failed', error: 'it could not be sent for ' + Math.round(cfg.mailMaxAgeMin / 60) + ' hours; the last reason: ' + (o.error || 'unknown') };
  return { act: 'send', repeat: !!o.repeat };
}

function sendOne(E, e) {
  const left = mailLeft();
  let step = null, o = null, mon = null;
  let rec, ev = (E.events || {})[e];
  if (ev && (E.fresh || []).indexOf(e) >= 0) rec = { monitor_id: ev.mon.id, owner_uid: ev.mon.owner, movie: ev.mon.title, line: alertLine(ev.alert), created_at: istIso(E.now) };
  else {
    const row = E.db.getMany([[C.outbox, e], [C.events, e]]);
    rec = row[C.outbox + '/' + e];
    ev = row[C.events + '/' + e];
  }
  if (!rec || !ev) return;
  const refs = [[C.outbox, e], [C.monitors, rec.monitor_id], [C.runtime, 'lease']];
  E.db.txn(refs, found => {
    o = found[C.outbox + '/' + e];
    mon = found[C.monitors + '/' + rec.monitor_id];
    if (!leaseIsMine(E, found)) { step = { act: 'none' }; return null; }
    step = mailStep(o, mon, E.now, E.cfg);
    if (step.act === 'close') return [outboxPatch(e, { status: step.status, open: false, error: step.error, settled_at: istIso(E.now) })];
    if (step.act !== 'send') return null;
    const floor = o.still ? E.cfg.repeatMailFloor : E.cfg.reserveMails;
    if (left <= floor) {
      step = { act: 'later', at: E.now + 30 * MIN };
      if (o.still) { step = { act: 'close', status: 'cancelled' }; return [outboxPatch(e, { status: 'cancelled', open: false, error: 'a reminder left out to keep emails for new tickets' })]; }
      return [outboxPatch(e, { status: 'retry', next_at: istIso(step.at), error: MAIL_QUOTA_OUT })];
    }
    const now = { status: 'sending', attempts: (o.attempts || 0) + 1, claimed_at: istIso(E.now), repeat: step.repeat };
    if (step.repeat && !o.repeat) now.uncertain_at = istIso(E.now);
    return [outboxPatch(e, now)];
  });
  if (step.act === 'later') { E.meta.mailAt = Math.min(E.meta.mailAt || Infinity, step.at); return; }
  const known = E.byId[rec.monitor_id] || { id: rec.monitor_id, owner: rec.owner_uid, title: rec.movie, lang: '', poster: '', targets: [] };
  const trouble = why => { try { E.db.commit([historyWrite(known, 'EMAIL', (rec.line + ' — ' + why).slice(0, 480), E.now, 'trouble' + e)]); } catch (err) { log('the trouble with an email is not in the history (' + err.message + ')'); } };
  if (step.act === 'close' && step.status !== 'cancelled') { trouble(step.error); noteMail(E, rec, step.status, step.error); warn(E, 'mail', 'An alert email could not be confirmed', rec.line + '\n\n' + step.error); return; }
  if (step.act !== 'send') return;
  const who = (E.plan.ids[rec.owner_uid] || {});
  const attempts = (o.attempts || 0) + 1;
  let error = '';
  try {
    if (!who.v || who.d) throw new Error('the owner\'s address is not verified');
    sendMail(who.e, renderAlert(ev.alert, { repeat: step.repeat, late: E.now - parseTime(rec.created_at) > 20 * MIN }));
  } catch (err) { error = text(err && err.message).slice(0, 200) || 'the email was refused'; }
  // From here the email may be out: a crash before the next line leaves the
  // record at "sending", and mailStep above decides what that means.
  if (!error) {
    const line = 'Email accepted for delivery — ' + rec.line;
    E.db.commit([outboxPatch(e, { status: 'accepted', open: false, accepted_at: istIso(Date.now()), error: '' }),
      historyWrite(known, 'MAILED', line.slice(0, 490), E.now, e, ev.alert.booking_url)]);
    noteMail(E, rec, 'accepted', '');
    E.sent = (E.sent || 0) + 1;
    return;
  }
  const wait = E.cfg.mailRetryMin[attempts - 1];
  const patch = wait === undefined ? { status: 'failed', open: false, error: error, settled_at: istIso(E.now) } : { status: 'retry', next_at: istIso(E.now + wait * MIN), error: error };
  E.db.commit([outboxPatch(e, patch)]);
  noteMail(E, rec, patch.status, error);
  if (wait === undefined) trouble('the email failed: ' + error);
  if (wait === undefined) warn(E, 'mail', 'An alert email failed', rec.line + '\n\nThe last error: ' + error);
  else E.meta.mailAt = Math.min(E.meta.mailAt || Infinity, E.now + wait * MIN);
}

function outboxPatch(e, fields) { return { c: C.outbox, id: e, exists: true, mask: Object.keys(fields), fields: fields }; }

/** The monitor's own record says how its last email went. */
function noteMail(E, rec, status, error) {
  const mail = { status: status, at: istIso(E.now), line: rec.line };
  const wrong = status === 'accepted' ? '' : error || status;
  try {
    E.db.commit([{ c: C.states, id: rec.monitor_id, exists: true, mask: ['last_email_error', 'engine.mail'], fields: { last_email_error: wrong, engine: { mail: mail } } }]);
  } catch (e) { log('the monitor\'s record does not name its email (' + e.message + ')'); }
  const ms = E.memory[rec.monitor_id], cache = CacheService.getScriptCache();
  const kept = ms || JSON.parse(cache.get('ms:' + rec.monitor_id) || 'null');
  if (kept && !kept.drop) { kept.mail = mail; kept.mailError = wrong; cache.put('ms:' + rec.monitor_id, JSON.stringify(kept), 21600); }
}

/** To the owner, about the engine itself: each kind once a day at most. */
function warn(E, kind, subject, body) {
  if (E.now - (E.meta.warn[kind] || 0) < DAY) return;
  const to = ownerAddress(E.all);
  if (!to || mailLeft() < 1) return;
  const html = '<div style="font-family:' + FONT + ';background:' + INK.ink + ';padding:24px;"><div style="max-width:560px;margin:0 auto;background:' + INK.surface + ';border:1px solid ' + INK.line + ';border-radius:16px;padding:26px;color:' + INK.text + ';"><b>Ticket<span style="color:' + INK.accent + ';">Radar</span></b><h2 style="font-size:20px;">' + esc(subject) + '</h2><p style="font-size:14px;line-height:1.6;color:' + INK.text2 + ';">' + esc(body).replace(/\n/g, '<br>') + '</p></div></div>';
  try { sendMail(to, { subject: 'TicketRadar: ' + subject, html: html, text: body }); E.meta.warn[kind] = Date.now(); } catch (e) { log('a warning could not be sent (' + e.message + ')'); }
}
