/** How the engine is, told truthfully: a run that checked nothing is never
 *  shown as a check, and "alive" is kept apart from "answers are coming".
 *  The website shows it, and the watchdog on GitHub (monitor/engine_watch.py)
 *  judges by it from outside. @returns {{ok: boolean, why: string}} */

function engineHealth(E) {
  const active = E.plan ? E.plan.mons.length : 0;
  if (E.mode === 'offline') return { ok: false, why: 'Firestore cannot be read since ' + istIso(E.meta.offlineSince) };
  if (E.mode === 'quota') return { ok: false, why: E.error };
  if (E.mode === 'standby') return { ok: true, why: 'standing by: another copy is at work' };
  // Until a run that checked something went well: the idle minutes between
  // two failing checks prove nothing.
  if (E.meta.failing) return { ok: false, why: 'runs fail: ' + E.meta.failing };
  if (!active) return { ok: true, why: 'nothing to watch' };
  if (E.held) return { ok: false, why: 'requests are held: ' + E.held.why };
  const pace = Object.keys(E.active || {}).reduce((m, k) => Math.min(m, E.active[k].every), 60);
  const waiting = !Object.keys(E.active || {}).length;
  if (waiting) return { ok: true, why: 'nothing due: every watched date is over or not begun' };
  if (E.now - E.meta.lastOk > Math.max(20, 3 * pace) * MIN && E.now - (E.meta.watchingSince || E.now) > 20 * MIN) return { ok: false, why: 'no valid answer since ' + (istIso(E.meta.lastOk) || 'the start') };
  return { ok: true, why: 'checking' };
}

function quotaReport(E, extra) {
  const c = E.cfg, u = (k) => Math.round(used(E.usage, k, E.now));
  return {
    fetches: u('fetch') + (extra ? METER.fetches : 0), fetch_target: c.targetFetches, fetch_limit: c.limitFetches,
    runtime_s: u('run') + (extra ? Math.round(elapsed(E)) : 0), runtime_target_s: c.targetRuntimeSec, runtime_limit_s: c.limitRuntimeSec,
    mails: u('mail'), mail_left: mailLeft(), mail_reserve: c.reserveMails, mail_limit: c.limitMails,
    checks: u('check'), step: E.quota ? E.quota.step : 0, reason: E.quota ? E.quota.reason : '', forecast_fetches: E.quota ? E.quota.fetches : 0, forecast_runtime_s: E.quota ? E.quota.runtime : 0,
  };
}

function reportStatus(E) {
  // A stop that came during this run has the last word.
  if (E.mode !== 'stopped') calledOff(E);
  const key = [E.mode, !!E.meta.failing, E.held ? E.held.state : '', E.plan ? E.plan.mons.length : 0, E.quota ? E.quota.step : 0, E.meta.cat.end].join();
  if (key === E.meta.statusKey && !E.changed && E.now - E.meta.statusAt < E.cfg.statusEverySec * 1000 - 15000) return;
  const view = gateView(E.gate, E.allowedUntil, E.now, E.unproven), health = engineHealth(E), cat = E.meta.cat;
  const groups = {};
  Object.keys(E.active || {}).forEach(id => {
    const g = E.active[id], r = E.groups[id] || {};
    groups[id] = { venue: g.venue, date: g.date, watched_since: istIso(r.b), last_try: istIso(r.t), last_ok: istIso(r.ok), state: view.open ? (r.f ? r.s : r.ok ? 'ok' : 'waiting') : view.state, why: r.f ? text(r.w) : '',
      wanted_minutes: g.want, effective_minutes: g.every, high_priority: g.high, monitors: g.mons.length };
  });
  const venues = {}, reg = E.plan ? E.plan.reg : {};
  Object.keys(reg).forEach(v => {
    const n = E.meta.venues[v] || { ok: 0, t: 0, s: '' };
    venues[v] = { name: reg[v].name, company: reg[v].company, verified_at: istIso(n.ok), state: !view.open && view.state === 'refused' ? 'refused' : n.s === 'unavailable' ? 'unavailable' : n.ok ? 'verified' : 'unverified' };
  });
  try {
    E.db.commit([{ c: C.status, id: 'main', fields: {
      version: ENGINE_VERSION, can: ['check', 'sync'], heartbeat_at: istIso(E.now), mode: E.mode, healthy: health.ok, why: health.why, error: E.error,
      unhealthy_since: istIso(E.meta.badSince), failing: E.meta.failing || '', watching_since: istIso(E.meta.watchingSince),
      active_monitors: E.plan ? E.plan.mons.length : 0, last_check_at: istIso(E.checked ? E.now : E.meta.lastCheck), last_ok_check_at: istIso(E.meta.lastOk),
      source: { name: PROVIDER, state: view.state, why: view.why, until: istIso(view.until), refused_at: istIso(Math.max(E.gate.refusedAt, E.gate.legacyAt)), allowed_until: istIso(E.allowedUntil),
        // Has the owner had an email about the refusal that holds? If not, the watchdog sends one.
        told: !(E.gate.refusedAt > E.allowedUntil) || (E.meta.warn.refused || 0) >= E.gate.refusedAt },
      groups: groups, venues: venues, quota: quotaReport(E, true), crashed_runs: E.meta.crashed,
      catalogue: { slot: cat.slot || '', state: E.all.CATALOGUE !== 'ON' ? 'off' : cat.end || (cat.slot ? 'running' : 'never'), complete_at: istIso(cat.okAt || 0), read: cat.read || 0, wanted: cat.all || 0, began_at: istIso(cat.began || 0) },
    } }]);
    E.meta.statusAt = E.now;
    E.meta.statusKey = key;
  } catch (e) { log('the status could not be saved (' + e.message + ')'); }
}

function finishRun(E) {
  const now = E.now;
  if (E.valid) E.meta.lastOk = now;
  if (E.checked) E.meta.lastCheck = now;
  const failure = E.mode === 'error' ? E.error : E.failed;
  if (failure) E.meta.failing = failure.slice(0, 200);
  else if (E.mode === 'ok' && (E.valid || !E.plan || !E.plan.mons.length)) E.meta.failing = '';
  // Since when there has been something to check without a break. A start
  // begins it anew: the silence of a stop is not an outage.
  const watching = E.plan && E.plan.mons.length > 0 && (!E.active || Object.keys(E.active).length > 0);
  E.meta.watchingSince = watching ? Math.max(E.meta.watchingSince || now, parseTime(E.all.STARTED_AT)) : 0;
  E.meta.badSince = engineHealth(E).ok ? 0 : Math.max(E.meta.badSince || now, parseTime(E.all.STARTED_AT));
  // Also after a run that failed: that is when it matters most.
  if (E.db && !E.offline && !E.quiet) { try { reportStatus(E); } catch (e) { log('the status could not be put together (' + e.message + ')'); } }
  if (E.mode !== 'stopped') {
    try { keepTriggers(E); } catch (e) { log('the triggers could not be looked at (' + e.message + ')'); }
  }
  const sec = elapsed(E);
  if (E.mode === 'ok') learnCost(E.meta.cost, { sec: sec, checked: E.checked, fetches: METER.fetches - E.sourceFetches });
  addUsage(E.usage, now, { run: sec + E.cfg.startupSec, fetch: METER.fetches, mail: METER.mails, tick: 1, check: E.checked });
  const out = { run: '' };
  ['gate', 'usage', 'plan', 'groups', 'tally', 'meta', 'journal'].forEach(k => {
    if (E[k] === null || E[k] === undefined) return;
    const part = {};
    pack(part, k, E[k], E.all);
    Object.keys(part).forEach(x => { if (E.all[x] !== part[x]) out[x] = part[x]; });
  });
  props().setProperties(out);
}
