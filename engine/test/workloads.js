// The same simulated days on two versions of the engine: a SIMULATION with
// assumed times, not a measurement of Google or of BookMyShow.
//   node engine/test/workloads.js [theatre-dates] [seed] [minutes] [speed]
// One administrator's monitors, begun at 1:02 AM after hours of idling, shows
// from morning to night, tickets on sale for some of them at once. Openings
// come at random and are known here, so what was missed can be counted.
const { World, V31, CURRENT, cat, show, answer, iso } = require('./world');

/** Assumed times in milliseconds: the middle value, and a tail. Apps Script
 *  does not publish any; `speed` scales them, and the results are shown for
 *  several. */
const SPEEDS = { fast: { fs: 250, src: 600, props: 15 }, usual: { fs: 500, src: 900, props: 40 }, slow: { fs: 800, src: 1400, props: 70 } };

function workload({ groups = 2, seed = 1, minutes = 2, speed = 'usual', hours = 24, code = CURRENT, faults = true, preshow = true, start = '2027-01-01T22:30:00+05:30', idle = 152, oneDate = groups <= 3, each }) {
  let r = seed * 7919 + 17; const rnd = () => { r = (Math.imul(r, 1103515245) + 12345) >>> 0; return (r >>> 8) / 16777216; };
  const t = SPEEDS[speed], spread = ms => Math.round(ms * (0.6 + 0.8 * rnd()) + (rnd() < 0.03 ? ms * 3 : 0) + (rnd() < 0.003 ? 8000 : 0));
  const w = new World(start, { code, seed: seed + 3, latency: () => spread(t.fs), propMs: t.props });
  const venues = ['AMBH', 'PRHN', 'ALUC'], times = ['0930', '1340', '1645', '2010', '2305'], keys = [], truth = {}, began = Date.parse(start) + idle * 6e4, end = began + hours * 36e5;
  const day = n => new Date(began + 5.5 * 36e5 + n * 864e5).toISOString().slice(0, 10).replace(/-/g, '');
  for (let i = 0; i < groups; i++) keys.push([venues[i % 3], day(oneDate ? 0 : Math.floor(i / 3))]);
  keys.forEach(k => times.forEach((s, j) => { const spans = [], at = Date.parse(k[1].replace(/(\d{4})(\d\d)(\d\d)/, '$1-$2-$3') + 'T' + s.slice(0, 2) + ':' + s.slice(2) + ':00+05:30'); let on = j % 2 ? began + rnd() * 10 * 36e5 : 0; while (on < Math.min(end, at)) { const off = Math.min(at, Math.max(on, began) + (20 + rnd() * 300) * 6e4); spans.push([on, off]); on = off + (20 + rnd() * 500) * 6e4; } truth[k.join() + s] = { spans, at }; }));
  const open = (k, q) => truth[k].spans.some(s => q >= s[0] && q < s[1]), down = [];
  if (faults) for (let x = began + 2 * 36e5; x < end; x += (5 + rnd() * 12) * 36e5) down.push([x, x + (1 + rnd() * 9) * 6e4]);
  w.source = q => { const ms = spread(t.src), k = [q.venue, q.date].join(); if (down.some(d => q.at >= d[0] && q.at < d[1])) return { throws: 'Timeout: x', ms: 10000 };
    return { ms, c: 200, b: answer(q.date, [{ title: 'Test Film', shows: times.map(s => show(s, [cat(3, 'GOLD', truth[k + s] && open(k + s, q.at) ? 3 : 0)])) }]) }; };
  w.start(); const runs = [], real = w.call.bind(w); w.call = (n, ...a) => { const x = w.now, v = real(n, ...a); if (n === 'tick') runs.push([x, w.now - x]); return v; };
  let fetches = 0; const serve = w.serve.bind(w); w.serve = (u, o) => { fetches++; return serve(u, o); };
  w.run(idle); const asked0 = w.asked.length, f0 = fetches; w.now += 11000;
  const ids = keys.map((k, i) => (oneDate ? 0 : i)).filter((x, i, a) => a.indexOf(x) === i).map(i => { const id = (i + 1).toString(16).padStart(12, '0'); const mine = oneDate ? keys : [keys[i]]; w.save(id, { interval_minutes: minutes, date_codes: [mine[0][1]], monitor_until: iso(end + 5 * 864e5), watch: preshow ? {} : { high_priority: false }, targets: mine.map(k => ({ venue_code: k[0], venue_name: k[0], area: '', fmt: 'Any format' })) }); return id; });
  const t0 = w.now; w.wake(ids[0]); const first = w.asked.slice(asked0).map(q => q.at), paces = {}; let changes = 0, was = null; w.now = (Math.floor(w.now / 6e4) + 1) * 6e4;
  w.run(hours * 60 - 2, i => { const s = w.status(); if (!s || !s.quota) return; const k = s.quota.step; if (was !== null && k !== was) changes++; was = k; if (i % 10 === 0) Object.values(s.groups).forEach(g => { paces[g.effective_minutes] = (paces[g.effective_minutes] || 0) + 1; }); if (each) each(i, w); });
  const gaps = []; keys.forEach(k => { const at = w.asked.slice(asked0).filter(q => q.venue === k[0] && q.date === k[1] && q.at < truth[k.join() + times.at(-1)].at).map(q => q.at); for (let i = 1; i < at.length; i++) if (at[i] - at[i - 1] > 2e4) gaps.push((at[i] - at[i - 1]) / 6e4); });
  gaps.sort((a, b) => a - b); const pct = p => +(gaps[Math.floor(p * (gaps.length - 1))] || 0).toFixed(1);
  let a = 0, sum = 0, worst = 0; runs.forEach(([x, ms]) => { sum += ms + 400; while (runs[a][0] <= x - 864e5) sum -= runs[a++][1] + 400; worst = Math.max(worst, sum); });
  // An opening is told when some event names that show while it is open.
  const events = w.db.list('engine_events'); let expected = 0; const missed = [], late = []; let wrong = 0, twice = 0; const bad = [];
  keys.forEach(k => times.forEach(s => truth[k.join() + s].spans.forEach(([on, off]) => { const from = Math.max(on, began); if (from > end - 36e5 && off > end) return; expected++; const hit = events.filter(e => e.alert.venue_code === k[0] && Date.parse(e.detected_at) >= from - 1000 && Date.parse(e.detected_at) < off + 15000 && e.alert.shows.some(x => x.time === s && x.date === k[1])); if (!hit.length) missed.push([k.join(), s, iso(from), Math.round((off - from) / 6e4)]); else late.push((Date.parse(hit[0].detected_at) - Math.max(from, t0)) / 6e4); if (hit.length > 1) twice++; })));
  events.forEach(e => e.alert.shows.forEach(x => { const k = e.alert.venue_code + ',' + x.date + x.time, at = Date.parse(e.detected_at); if (!open(k, at) && !open(k, at + 1000) && !open(k, at - 15000)) { wrong++; bad.push([k, e.detected_at, truth[k].spans.map(s => s.map(iso))]); } }));
  late.sort((x, y) => x - y);
  return { theatre_dates: groups, asked_for: minutes, speed, seed, interval_p50: pct(0.5), interval_p90: pct(0.9), longest_gap: pct(1), paces, pace_changes: changes, first_answer_s: first.length ? Math.round((first[0] - t0) / 1000) : null,
    runtime_min_24h: +(worst / 6e4).toFixed(1), requests: fetches - f0, openings: expected, missed: missed.length, false_alerts: wrong, told_twice: twice, latency_p50: +(late[Math.floor(late.length / 2)] || 0).toFixed(1), latency_p95: +(late[Math.floor(late.length * 0.95)] || 0).toFixed(1), mails: w.mails.length, unsent: w.db.list('engine_outbox').filter(o => o.status !== 'accepted').length, catalogue: w.status().catalogue.state, missedList: missed.slice(0, 5), wrongList: bad.slice(0, 5), world: w };
}
module.exports = { workload, SPEEDS };
if (require.main === module) {
  const [g, s, m, sp] = process.argv.slice(2);
  for (const [name, code] of [['3.1.0', V31], ['now', CURRENT]]) { const { world, ...o } = workload({ groups: +g || 2, seed: +s || 1, minutes: +m || 2, speed: sp || 'usual', code }); console.log(JSON.stringify({ engine: name, ...o })); }
}
