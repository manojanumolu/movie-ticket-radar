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
        const g = groups[id] || (groups[id] = { id: id, venue: t.venue, company: t.company, date: date, mons: [], base: 60, high: false, end: 0 });
        g.mons.push(mon.id);
        g.end = Math.max(g.end, Math.min(mon.until, lastWanted(mon, date, cfg)));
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
function dueAt(lastTry, minutes) { return lastTry + minutes * MIN - Math.min(30, minutes === 1 ? 20 : minutes * 6) * 1000; }
function isDue(lastTry, minutes, now) { return !lastTry || now >= dueAt(lastTry, minutes); }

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

/** What a run costs in seconds, before anything is measured. Four kinds of
 *  run, each measured by itself, so that no part is paid for twice:
 *   rest  the minute's trigger, and nothing is due: Firestore is not called;
 *   idle  nothing is due, but the settings are read or the status is written;
 *   ask   a run that asks the cinemas, whatever it asks for;
 *   per   what each theatre-date adds to that.
 *  And the engine's own requests in an idle and in an asking run. What happens
 *  once (an email, a catalogue step, the first check after a call from the
 *  website) is counted as used, never as the price of every later check. */
const COST = { rest: 0.6, idle: 1.2, ask: 1.8, per: 0.15, idleFetches: 1.6, askFetches: 2.2 };

/** The measured cost over the assumed one. An engine that ran before this
 *  was measured in parts knows what its idle minute takes. */
function costNow(cost, older) {
  const out = Object.assign({}, COST), idle = older && older.idleSec;
  if (isFinite(idle) && idle > 0) Object.assign(out, { rest: idle * 0.5, idle: idle, ask: idle + 1 });
  return Object.assign(out, cost);
}

/** One more measurement. Quickly at first, then slowly; a single run counts
 *  for at most twice what was expected, so one that hung changes little,
 *  while a lasting change is followed within some hours.
 *  @param run {sec, kind: 'rest'|'idle'|'ask', checked, fetches} */
function learnCost(cost, run, older) {
  const c = costNow(cost, older), round = v => Math.round(v * 10000) / 10000;
  const n = (cost.n || (cost.n = {}))[run.kind] || 0, rate = Math.max(1 / 90, 1 / (n + 8));
  const toward = (k, v) => { cost[k] = round(c[k] + (Math.min(v, c[k] * 2) - c[k]) * rate); };
  cost.n[run.kind] = Math.min(n + 1, 1000);
  if (run.kind !== 'ask') { toward(run.kind, run.sec); if (run.kind === 'idle') toward('idleFetches', run.fetches); return; }
  toward('askFetches', run.fetches);
  // What the run took beside what was expected is shared between the asking
  // and the theatre-dates, more of it to these the more there were.
  const x = Math.min(run.checked, 20), share = x / 4, want = c.ask + c.per * x;
  const off = (Math.min(run.sec, want * 2) - want) * rate / (1 + share * share);
  cost.ask = round(Math.max(0.2, c.ask + off));
  cost.per = round(Math.min(3, Math.max(0.01, c.per + off * share / 4)));
}

/** What runs took beyond the price of their kind (emails, the catalogue, one
 *  that hung), as seconds a minute over some hours. So these are paid for in
 *  the forecast without being taken for the price of a check. */
function learnExtra(pace, sec, kind, checked, older) {
  const c = costNow(pace.cost, older), said = kind === 'ask' ? c.ask + c.per * checked : c[kind];
  pace.extra = Math.round(Math.max(0, (pace.extra || 0) + (sec - said - (pace.extra || 0)) / 240) * 10000) / 10000;
}

/** The shortest intervals allowed, when everything asked for does not fit:
 *  [ordinary hours, hours before a show]. Floors, not factors: a watch that
 *  asks for ten minutes costs little and keeps them. */
const FLOORS = { ordinary: [1, 2, 3, 4, 5, 6, 8, 10, 12, 15, 20, 30, 60], high: [1, 2, 3, 4, 5, 6, 8, 10, 15, 30] };
const NO_FLOOR = [1, 1];

function effectiveInterval(g, floor, cfg) {
  const ordinary = Math.max(g.base, floor[0]);
  return g.high ? Math.min(ordinary, Math.max(wantedInterval(g, cfg), floor[1])) : ordinary;
}

/** What an hour at `every` minutes costs somebody who chose `base`. The
 *  interval they chose counts most, and much more the further it is missed;
 *  before a show it counts half as much again. The faster checks they get on
 *  top before a show are a gift: losing them is a small harm. (For a film with
 *  shows all day those hours are most of the day. Paying for them with the
 *  night's checks once turned two minutes into twelve, on 2 January 2027, and
 *  saved next to nothing.) A watch for every minute is the dearest there is,
 *  and two minutes are close to it. */
function harm(base, high, every) {
  const more = every / base - 1, chosen = more <= 0 ? 0 : base === 1 && every === 2 ? 1 : 10 * more * more;
  return { chosen: chosen * (high ? 1.5 : 1), gift: high ? Math.log(Math.min(every, base)) / Math.LN2 : 0 };
}

/** Minutes between two looks at the settings while something is watched and
 *  nothing is due. Before a request they are always read. */
const LOOK_EVERY = 3;

/** An hour of these intervals: {run: seconds, fetch}. Theatre-dates of one
 *  interval are asked in the same run, so the minutes are laid on one grid
 *  instead of being added up. */
function hourCost(everies, cost, kept) {
  const key = everies.slice().sort((a, b) => a - b).join();
  if (kept[key]) return kept[key];
  const kinds = Array.from(new Set(everies));
  let ask = 0, idle = 0, since = LOOK_EVERY;
  for (let m = 0; m < 60; m++) {
    if (kinds.some(e => m % e === 0)) { ask++; since = 1; }
    else if (since >= (kinds.length ? LOOK_EVERY : 2)) { idle++; since = 1; }
    else since++;
  }
  const checks = everies.reduce((n, e) => n + 60 / e, 0);
  return (kept[key] = { run: ask * cost.ask + checks * cost.per + idle * cost.idle + (60 - ask - idle) * cost.rest + 60 * cost.start + cost.more,
    fetch: ask * cost.askFetches + checks + idle * cost.idleFetches + cost.moreFetches });
}

const STRETCH = 1.1;

/** The least harmful floors at which no 24 hours, now or within the next 24,
 *  go over a target. `highAt(g, hourStart)` says whether a group is in its
 *  window then; `g.end` when its last show or its monitor ends. `before` are
 *  the floors in use: a faster pace is taken up only with some room to spare,
 *  and a slower one leaves some, so that it does not go to and fro.
 *  @returns {{floor: number[], step: number, reason: ''|'runtime'|'requests', slowed: ''|'preshow'|'chosen', fetches, runtime, load}} */
function planQuota(groups, usage, now, cost, highAt, cfg, before) {
  const hour = Math.floor(now / HOUR), list = Object.keys(groups).map(k => groups[k]), kept = {}, H = 24;
  const c = Object.assign({ start: 0, more: 0, moreFetches: 0 }, COST, cost);
  const past = Array.from({ length: H }, () => [0, 0]);                       // past[0] is this hour, past[1] the one before
  usage.forEach(r => { const ago = hour - r[0]; if (ago >= 0 && ago < H) past[ago] = [r[USE.fetch], r[USE.run]]; });
  // Who is watched in each of the next hours: groups of one interval alike.
  const hours = Array.from({ length: H }, (_, i) => list.filter(g => (hour + i) * HOUR <= (g.end || showAt(g.date, cfg.dayEnd)))
    .map(g => ({ base: g.base, high: i ? !!highAt(g, (hour + i) * HOUR) : !!g.high })));
  const kinds = {};
  hours.forEach(on => on.forEach(g => { const k = g.base + (g.high ? 'h' : ''); (kinds[k] = kinds[k] || { base: g.base, high: g.high, n: 0 }).n++; }));
  const weigh = floor => Object.keys(kinds).reduce((sum, k) => {
    const g = kinds[k], x = harm(g.base, g.high, effectiveInterval(g, floor, cfg));
    return { chosen: sum.chosen + g.n * x.chosen, gift: sum.gift + g.n * x.gift };
  }, { chosen: 0, gift: 0 });
  const load = floor => {
    let worst = null;
    const plan = hours.map((on, i) => {
      const h = hourCost(on.map(g => effectiveInterval(g, floor, cfg)), c, kept), share = i ? 1 : 1 - (now % HOUR) / HOUR;
      return [h.fetch * share, h.run * share];
    });
    let f = past.reduce((n, x) => n + x[0], 0), r = past.reduce((n, x) => n + x[1], 0);
    plan.forEach((x, i) => {
      // The day that ends with this hour: an hour of the past leaves it.
      f += x[0] - (i ? past[H - i][0] : 0);
      r += x[1] - (i ? past[H - i][1] : 0);
      const run = r / cfg.targetRuntimeSec, fetch = f / cfg.targetFetches, most = Math.max(run, fetch);
      if (!worst || most > worst.load) worst = { load: most, why: run >= fetch ? 'runtime' : 'requests', fetches: Math.round(f), runtime: Math.round(r) };
    });
    return worst;
  };
  const all = [];
  FLOORS.ordinary.forEach((o, i) => FLOORS.high.forEach((h, j) => { if (h <= o) all.push({ floor: [o, h], step: i + j }); }));
  all.forEach(x => { const w = weigh(x.floor); x.far = Object.keys(kinds).some(k => effectiveInterval(kinds[k], x.floor, cfg) > 2 * kinds[k].base + 1); x.slowed = w.chosen > 0 ? 'chosen' : w.gift > 0 ? 'preshow' : ''; x.harm = w.chosen + w.gift; });
  all.sort((a, b) => a.harm - b.harm || a.step - b.step);
  const at = x => x.at || (x.at = load(x.floor));
  const first = most => all.find(x => at(x).load <= most);
  const was = Array.isArray(before) ? all.find(x => x.floor.join() === before.join()) : null, easy = () => first(0.96);
  // The target leaves a fifth of Google's limit in reserve. Some of it is used
  // before a chosen interval is more than doubled: late in a full day, what was
  // used cannot be undone, and slowing down what is left saves next to nothing.
  let use = first(1), most = 1;
  if (!use || use.far) {
    const x = all.filter(y => !y.far).reduce((a, b) => (!a || at(b).load < at(a).load - 1e-9 ? b : a), null);
    if (x && at(x).load <= STRETCH) { use = x; most = STRETCH; }
  }
  if (was && use && use !== was) {
    const room = easy();
    if (at(was).load > most) use = room && !room.far ? room : use;
    else if (!(use.harm < was.harm && at(use).load <= 0.96 * most)) use = was;
  }
  const over = !use;
  if (over) use = all.reduce((a, b) => (at(b).load < at(a).load - 1e-9 ? b : a));
  // What it says is why everything asked for would be too much.
  const wish = at(all[0]), now1 = at(use);
  return { floor: use.floor, step: use.slowed ? use.step : 0, slowed: use.slowed, reason: use.slowed || over ? (wish.load > 1 ? wish : now1).why : '',
    fetches: now1.fetches, runtime: now1.runtime, load: Math.round(now1.load * 1000) / 1000 };
}

/** The brake behind the plan: with this much really used, only what is left. */
function hardStop(usage, now, cfg) {
  if (used(usage, 'run', now) >= cfg.limitRuntimeSec * 0.97) return 'runtime';
  if (used(usage, 'fetch', now) >= cfg.limitFetches * 0.97) return 'requests';
  return '';
}
