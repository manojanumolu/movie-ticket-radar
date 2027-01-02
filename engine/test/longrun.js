// Days of operation on a virtual clock: a SIMULATION, not elapsed time.
//   node engine/test/longrun.js [hours] [theatre-days] [seed]
// Shows open and close at random; the source, Firestore and mail fail at
// random; runs are killed. The truth is known, so every alert that should
// have come, and every one that should not, is counted.
const { World, cat, show, answer, iso } = require('./world');

function longrun({ hours, groups, seed = 1, faults = true, latency = 250, sourceLatency = 700, interval = i => [1, 2, 5, 10, 15][i % 5], perGroup = 2, trace }) {
  let r = seed; const rnd = () => { r = (Math.imul(r, 1103515245) + 12345) >>> 0; return (r >>> 8) / 16777216; };
  const T0 = '2026-12-31T06:00:00+05:30', w = new World(T0, { latency, sourceLatency, seed: seed + 1 }), start = w.now, end = start + hours * 36e5;
  const venues = ['ALUC', 'AMBH', 'PRHN'], keys = [], truth = {};
  for (let i = 0; i < groups; i++) keys.push([venues[i % 3], new Date(start + 5.5 * 36e5 + (3 + Math.floor(i / 3) + Math.ceil(hours / 24)) * 864e5).toISOString().slice(0, 10).replace(/-/g, '')]);
  // The truth: for each theatre and date, when GOLD is open.
  keys.forEach(k => { const spans = []; let t = start + rnd() * 6 * 36e5; while (t < end) { const shut = t + (30 + rnd() * 400) * 6e4; spans.push([t, shut]); t = shut + (30 + rnd() * 900) * 6e4; } truth[k.join()] = spans; });
  const openAt = (k, t) => truth[k].some(s => t >= s[0] && t < s[1]);
  const down = { source: [], store: [], mail: [] };
  if (faults) Object.keys(down).forEach(k => { for (let t = start + 2 * 36e5; t < end; t += (4 + rnd() * 20) * 36e5) down[k].push([t, t + (1 + rnd() * (k === 'store' ? 25 : 12)) * 6e4]); });
  const isDown = (k, t) => down[k].some(s => t >= s[0] && t < s[1]);
  w.source = q => {
    const ms = sourceLatency * (0.6 + rnd()) + (rnd() < 0.01 ? 4000 : 0);
    if (isDown('source', q.at)) return rnd() < 0.5 ? { c: 502, b: '', ms } : { throws: 'Timeout: ' + q.venue, ms: 10000 };
    if (faults && rnd() < 0.003) return { c: 200, b: '{"ShowDetails":', ms };
    if (faults && rnd() < 0.003) return { c: 200, b: '{"ShowDetails":[]}', ms };                 // the show is missing once
    const k = [q.venue, q.date].join(); if (!truth[k]) return { c: 200, b: answer(q.date, [{ shows: [show('1000', [cat(3, 'GOLD', 0)])] }]), ms };
    return { c: 200, b: answer(q.date, [{ shows: [show('1920', [cat(3, 'GOLD', openAt(k, q.at) ? 1 + Math.floor(rnd() * 3) : 0, 395, { BestAvailableSeats: String(Math.floor(rnd() * 9)) })], { SessionId: String(Math.floor(rnd() * 1e6)) })] }]), ms };
  };
  w.mailFails = () => isDown('mail', w.now);
  const mons = [];
  keys.forEach((k, i) => { for (let j = 0; j < perGroup; j++) { const id = (i * 100 + j).toString(16).padStart(12, '0'); mons.push({ id, k: k.join() }); w.save(id, { interval_minutes: interval(i), date_codes: [k[1]], monitor_until: iso(Math.min(end + 864e5, start + 29 * 864e5)), targets: [{ venue_code: k[0], venue_name: k[0], area: '', fmt: 'Any format' }] }); } });
  let kills = 0, maxRun = 0, maxFetch = 0; const runs = [], real = w.call.bind(w), hourly = [];
  w.call = (n, ...a) => { const t = w.now, x = real(n, ...a); if (n === 'tick') runs.push([t, w.now - t]); return x; };
  w.start();
  let fetches = 0; const bump = w.serve.bind(w); w.serve = (u, o) => { fetches++; return bump(u, o); };
  w.run(hours * 60, i => {
    w.fsDown = isDown('store', w.now); if (faults && rnd() < 0.0008) { w.killAt = w.step + 1 + Math.floor(rnd() * 14); kills++; } if (faults && rnd() < 0.002) w.cache = {};
    hourly.push([w.now, fetches]); if (trace) trace(i, w);
  });
  // Google's day: any 24 hours in a row.
  let a = 0, sum = 0; const DAY = 864e5; runs.forEach(([t, ms], i) => { sum += ms; while (runs[a][0] <= t - DAY) sum -= runs[a++][1]; maxRun = Math.max(maxRun, sum); });
  a = 0; hourly.forEach(([t, n]) => { while (hourly[a][0] < t - DAY) a++; maxFetch = Math.max(maxFetch, n - (a ? hourly[a][1] : 0)); });
  // Alerts against the truth.
  const box = w.db.list('engine_outbox'), events = w.db.list('engine_events'); let missed = [], wrong = [], double = 0; const delays = []; let expected = 0;
  mons.forEach(m => {
    const mine = events.filter(e => e.monitor_id === m.id).map(e => Date.parse(e.detected_at)).sort((x, y) => x - y);
    truth[m.k].forEach(([on, off]) => { const hit = mine.filter(t => t >= on - 1000 && t < off + 1000); if (off > end - 36e5 && on > end - 72e5) return; expected++; if (!hit.length) missed.push([m.id, iso(on), Math.round((off - on) / 6e4)]); else delays.push((hit[0] - on) / 6e4); if (hit.length > 1) double++; });
    mine.forEach(t => { if (!openAt(m.k, t) && !openAt(m.k, t - 1000) && !openAt(m.k, t + 12000)) wrong.push([m.id, iso(t)]); });
  });
  const ms = runs.map(x => x[1]).sort((x, y) => x - y), pct = p => ms[Math.floor(p * (ms.length - 1))] / 1000; delays.sort((x, y) => x - y);
  const alerts = w.mails.filter(m => !m.subject.startsWith('TicketRadar: ')), repeats = alerts.filter(m => m.subject.startsWith('[Possible repeat]')).length;
  return {
    simulated_hours: hours, theatre_days: groups, monitors: mons.length, faults, seed,
    runs: runs.length, run_avg_s: +(ms.reduce((x, y) => x + y, 0) / ms.length / 1000).toFixed(2), run_p95_s: pct(0.95), run_p99_s: pct(0.99), run_max_s: pct(1),
    worst_24h_runtime_min: +(maxRun / 6e4).toFixed(1), worst_24h_fetches: maxFetch, source_requests: w.asked.length, slowdown_step: w.status().quota.step, slowdown_reason: w.status().quota.reason,
    openings_expected: expected, missed: missed.length, wrong: wrong.length, told_twice: double, delay_p50_min: +(delays[Math.floor(delays.length / 2)] || 0).toFixed(1), delay_p95_min: +(delays[Math.floor(delays.length * 0.95)] || 0).toFixed(1), delay_max_min: +(delays.at(-1) || 0).toFixed(1),
    mails: alerts.length, possible_repeats: repeats, mail_states: box.reduce((o, b) => ({ ...o, [b.status]: (o[b.status] || 0) + 1 }), {}), kills, firestore_reads: w.db.reads, firestore_writes: w.db.writes,
    property_bytes: JSON.stringify(w.props).length, property_ops_per_day: Math.round(w.ops / hours * 24), crashed_seen: w.status().crashed_runs, missedList: missed.slice(0, 6), wrongList: wrong.slice(0, 6), world: w,
  };
}
module.exports = { longrun };
if (require.main === module) { const [h, g, s] = process.argv.slice(2).map(Number); const t = Date.now(), { world, ...o } = longrun({ hours: h || 24, groups: g || 5, seed: s || 1 }); console.log(JSON.stringify(o, null, 1)); console.log('real seconds:', (Date.now() - t) / 1000); }
