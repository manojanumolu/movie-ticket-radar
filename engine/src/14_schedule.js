/** When each venue-day is asked for, and how the day's quota is shared. */

/** One request serves every monitor that watches this theatre on this date. */
function groupId(venue, company, date) { return venue + '-' + company + '-' + date; }

function monitorDates(mon, today, cfg) {
  const dates = mon.dates.length ? mon.dates : Array.from({ length: cfg.anyDateSpan }, (_, i) => addDays(today, i));
  return dates.filter(d => d >= today).sort();
}

/** The last moment a show this monitor wants can start on `date`. */
function lastWanted(mon, date, cfg) {
  const ends = mon.times.concat(mon.to ? [mon.to] : mon.from ? [cfg.dayEnd] : []).sort();
  return showAt(date, ends.length ? ends[ends.length - 1] : cfg.dayEnd);
}

/** Start times that matter for the high-priority window: the shows the monitor
 *  is known to match, and the times it asks for. A show need not be listed
 *  yet: without one, the chosen times (or the whole day) stand in. */
function wantedStarts(mon, date, known, cfg) {
  const starts = mon.times.concat(known || []);
  if (mon.from || mon.to) starts.push(mon.from || cfg.dayStart, mon.to || cfg.dayEnd);
  if (!starts.length) starts.push(cfg.dayStart, cfg.dayEnd);
  return Array.from(new Set(starts)).sort();
}

/** Inside the hours before a wanted show? With a range of times, or none, the
 *  window runs from the first start's lead to the last start. */
function isHigh(mon, date, known, now, cfg) {
  if (!mon.high) return false;
  const lead = (mon.highMin || cfg.highWindowMin) * MIN;
  const at = wantedStarts(mon, date, known, cfg).map(t => showAt(date, t));
  const ranged = mon.from || mon.to || (!mon.times.length && !(known || []).length);
  if (ranged) return now >= at[0] - lead && now < at[at.length - 1];
  return at.some(t => now >= t - lead && now < t);
}

/** The venue-days to watch now. @returns {Object<string, {id, venue, company, date, mons, base, high}>} */
function buildGroups(mons, now, knownTimes, cfg) {
  const today = istDate(now), groups = {};
  mons.forEach(mon => {
    if (now >= mon.until) return;
    monitorDates(mon, today, cfg).forEach(date => {
      if (lastWanted(mon, date, cfg) <= now) return;
      const seen = {};
      mon.targets.forEach(t => {
        const id = groupId(t.venue, t.company, date);
        if (seen[id]) return;
        seen[id] = true;
        const g = groups[id] || (groups[id] = { id: id, venue: t.venue, company: t.company, date: date, mons: [], base: 60, high: false });
        g.mons.push(mon.id);
        g.base = Math.min(g.base, mon.base);
        if (isHigh(mon, date, knownTimes(mon.id, id), now, cfg)) g.high = true;
      });
    });
  });
  return groups;
}

/** What a group asks for, before any quota: minutes. */
function wantedInterval(g, cfg) { return g.high ? Math.min(cfg.highIntervalMin, g.base) : g.base; }

/** Due with a small tolerance, so a tick that comes a few seconds early is not
 *  skipped and a five-minute watch stays at five minutes. */
function isDue(lastTry, minutes, now) {
  if (!lastTry) return true;
  const slack = Math.min(30, minutes === 1 ? 20 : minutes * 6) * 1000;
  return now - lastTry >= minutes * MIN - slack;
}

// ── Usage: hourly buckets over the last 24 hours ──────────────────────────
// Google resets a quota 24 hours after its first use, at a time it does not
// tell. A rolling 24 hours is never less strict than any such day.
const USE = { run: 1, fetch: 2, mail: 3, tick: 4, check: 5 };

function addUsage(usage, now, add) {
  const hour = Math.floor(now / HOUR);
  let row = usage.length ? usage[usage.length - 1] : null;
  if (!row || row[0] !== hour) { row = [hour, 0, 0, 0, 0, 0]; usage.push(row); }
  Object.keys(add).forEach(k => { row[USE[k]] = Math.round((row[USE[k]] + add[k]) * 100) / 100; });
  while (usage.length && usage[0][0] <= hour - 24) usage.shift();
  return usage;
}
function used(usage, what, now) {
  const from = Math.floor(now / HOUR) - 24;
  return usage.reduce((n, r) => n + (r[0] > from ? r[USE[what]] : 0), 0);
}

/** What a run costs, before anything is measured: seconds of a run that asks
 *  nothing, what a run that asks adds, what each venue-day adds to that, and
 *  the engine's own requests an hour (settings, records, alarm). */
const COST = { idleSec: 0.9, checkSec: 1.1, perCheckSec: 0.05, idleFetches: 110, fetchesPerCheck: 1 };

/** Slowly from what is measured, so that one slow run changes little and a
 *  lasting change is followed within hours. A run that asks for many things
 *  takes longer than one that asks for one: the line through the measured
 *  runs says how much is the asking itself and how much each venue-day adds. */
function learnCost(cost, run) {
  const round = v => Math.round(v * 10000) / 10000;
  const toward = (k, v, start) => { const c = cost[k] === undefined ? start : cost[k]; cost[k] = round(c + (v - c) / 50); };
  toward('idleFetches', run.fetches * 60, COST.idleFetches);
  if (!run.checked) { toward('idleSec', run.sec, COST.idleSec); return; }
  const y = Math.max(0, run.sec - (cost.idleSec === undefined ? COST.idleSec : cost.idleSec)), x = Math.min(run.checked, 20);
  const guess = COST.checkSec + COST.perCheckSec;
  toward('mx', x, 1); toward('my', y, guess); toward('mxx', x * x, 1.3); toward('mxy', x * y, guess * 1.02);
  const spread = cost.mxx - cost.mx * cost.mx;
  const slope = spread > 0.2 ? Math.min(3, Math.max(0.02, (cost.mxy - cost.mx * cost.my) / spread)) : COST.perCheckSec;
  cost.perCheckSec = round(slope);
  cost.checkSec = round(Math.max(0.05, cost.my - slope * cost.mx));
}

/** Steps of slowing down, least harm first: [ordinary, high priority], the
 *  shortest interval still allowed. A floor, not a factor: a watch that asks
 *  for ten minutes costs little and keeps them, while the one-minute watches
 *  outside their window wait a little longer. High priority waits last. */
const LADDER = [[1, 1], [2, 1], [3, 1], [4, 1], [5, 1], [6, 1], [8, 1], [10, 1], [12, 2], [15, 2], [15, 3], [20, 5], [30, 5], [30, 10], [60, 15]];

function effectiveInterval(g, step, cfg) { return Math.max(wantedInterval(g, cfg), LADDER[step][g.high ? 1 : 0]); }

/** The first step at which no 24 hours, now or within the next 24, goes over
 *  a target. `highAt(g, hourStart)` says whether a group is in its window then.
 *  @returns {{step: number, reason: ''|'runtime'|'requests', fetches: number, runtime: number}} */
function planQuota(groups, usage, now, cost, highAt, cfg) {
  const hour = Math.floor(now / HOUR), list = Object.keys(groups).map(k => groups[k]);
  const past = {};
  usage.forEach(r => { past[r[0]] = r; });
  const highs = list.map(g => Array.from({ length: 24 }, (_, i) => i ? highAt(g, (hour + i) * HOUR) : g.high));
  const ends = list.map(g => showAt(g.date, cfg.dayEnd));
  let last = null, why = '';
  for (let step = 0; step < LADDER.length; step++) {
    let worstF = 0, worstR = 0;
    const plan = [];
    for (let i = 0; i < 24; i++) {
      let fetches = cost.idleFetches, checks = 0, quiet = 1;
      list.forEach((g, j) => {
        if ((hour + i) * HOUR > ends[j]) return;
        const every = effectiveInterval({ base: g.base, high: highs[j][i] }, step, cfg);
        const n = 60 / every;
        fetches += n * cost.fetchesPerCheck;
        checks += n;
        quiet *= 1 - Math.min(1, 1 / every);
      });
      const busy = 60 * (1 - quiet);                         // ticks that check something
      const share = i ? 1 : 1 - (now % HOUR) / HOUR;
      plan.push([fetches * share, (60 * cost.idleSec + busy * cost.checkSec + checks * cost.perCheckSec) * share]);
      let f = 0, r = 0;
      for (let h = i - 23; h <= i; h++) {
        if (h <= 0 && past[hour + h]) { f += past[hour + h][USE.fetch]; r += past[hour + h][USE.run]; }
        if (h >= 0) { f += plan[h][0]; r += plan[h][1]; }
      }
      worstF = Math.max(worstF, f);
      worstR = Math.max(worstR, r);
    }
    last = { step: step, reason: worstR > cfg.targetRuntimeSec ? 'runtime' : worstF > cfg.targetFetches ? 'requests' : '', fetches: Math.round(worstF), runtime: Math.round(worstR) };
    if (!last.reason) return Object.assign(last, { reason: why });     // why the step before was too much
    why = last.reason;
  }
  return last;
}

/** The brake behind the plan: with this much really used, only what is left. */
function hardStop(usage, now, cfg) {
  if (used(usage, 'run', now) >= cfg.limitRuntimeSec * 0.97) return 'runtime';
  if (used(usage, 'fetch', now) >= cfg.limitFetches * 0.97) return 'requests';
  return '';
}
