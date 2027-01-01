/** What changed for one monitor at one theatre on one date.
 *
 *  A monitor's memory (`ms`) holds, per show, each watched category's last
 *  real answer and how many times it has opened (`g`). Three rules:
 *   - only an answer changes it: an unknown code or a missing show does not;
 *   - an alert is owed for each opening, once: its number is in the event id;
 *   - a category that closes and opens again within the cooldown is reported
 *     when the cooldown ends, if it is still open then. Nothing is dropped. */

function freshMemory(watch, resets) {
  return { v: 3, watch: watch, resets: resets || 0, shows: {}, first: {}, views: {}, checks: 0, oks: 0, lastTry: 0, lastOk: 0, saved: 0, alertAt: 0 };
}

/** @returns {{items: Array, attention: boolean}} and updates `ms` in place. */
function applyAnswer(mon, ms, group, parsed, now, cfg) {
  const items = [], gid = group.id;
  const firstLook = !ms.first[gid];
  const present = {};
  let attention = false;
  const views = {};
  const hadOpen = Object.keys(ms.shows).some(k => ms.shows[k].venue === group.venue && Object.keys(ms.shows[k].cats).some(c => ms.shows[k].cats[c].o));

  mon.targets.filter(t => t.venue === group.venue).forEach(target => {
    const shows = parsed.shows.filter(s => matchesShow(mon, target, s));
    const view = { a: '', times: [], keys: [], at: now, unknown: 0 };
    let open = 0, closed = 0, unknown = 0;
    shows.forEach(show => {
      const past = showAt(show.date, show.time) <= now;
      const key = group.venue + '~' + show.key;
      const again = present[key];
      present[key] = true;
      let rec = ms.shows[key];
      const newShow = !rec || (rec.gone && now - rec.gone >= cfg.missingReopenHours * HOUR);
      if (newShow) rec = ms.shows[key] = { venue: group.venue, gid: gid, cats: rec ? rec.cats : {}, t: show.time };
      if (newShow) Object.keys(rec.cats).forEach(c => { rec.cats[c].o = 0; });
      delete rec.gone;
      const cats = watchedCategories(mon, show, group.venue);
      let showOpen = false, showUnknown = !cats.length;
      cats.forEach(c => {
        if (c.open === null) { showUnknown = true; return; }
        const known = rec.cats[c.id];
        const m = known || (rec.cats[c.id] = { o: 0, g: 0 });
        if (!c.open) { m.o = 0; delete m.w; return; }
        showOpen = true;
        if (mon.repeat && !past) attention = true;
        if (past || again) { m.o = 1; if (!m.g) m.g = 1; return; }
        const item = type => ({
          type: type, target: target.key, show: key, cat: c.id, name: c.name, area: c.area, price: c.price, tag: c.tag || '', gen: m.g,
          date: show.date, time: show.time, screen: show.screen, dimension: canonicalFormat(show.dimension), labels: show.labels, language: show.language,
        });
        if (!m.o) {
          m.o = 1;
          if (m.s && now - m.s < cfg.reopenCooldownMin * MIN) { m.w = 1; attention = true; return; }
          m.g++;
          m.s = now;
          items.push(item(firstLook ? 'initial' : newShow ? 'new_show' : m.g > 1 ? 'reopened' : 'opened'));
        } else if (m.w) {
          if (now - m.s < cfg.reopenCooldownMin * MIN) { attention = true; return; }
          delete m.w;
          m.g++;
          m.s = now;
          items.push(item('reopened'));
        } else if (mon.repeat) {
          if (now - (m.s || 0) >= mon.repeat * MIN - 30000) { m.s = now; items.push(Object.assign(item('still'), { slot: Math.floor(now / (mon.repeat * MIN)) })); }
        }
      });
      if (showOpen) open++; else if (showUnknown) unknown++; else closed++;
      if (!past) {
        view.keys.push(key);
        if (showOpen) view.times.push([show.date, show.time]);
      }
    });
    view.unknown = unknown;
    const incomplete = parsed.problems.length > 0;
    view.a = open ? 'AVAILABLE' : unknown || (!shows.length && incomplete) ? 'UNKNOWN' : closed ? 'SOLD_OUT' : 'SHOW_NOT_AVAILABLE';
    views[target.key] = view;
  });

  // A show that is not in the answer keeps what is known of it.
  Object.keys(ms.shows).forEach(key => {
    const rec = ms.shows[key];
    if (rec.gid !== gid || present[key]) return;
    if (!rec.gone) rec.gone = now;
  });
  ms.first[gid] = ms.first[gid] || now;
  ms.views[gid] = views;
  // The first thing on sale at this theatre is the release itself.
  if (!hadOpen) items.forEach(i => { if (i.type === 'opened' || i.type === 'new_show') i.type = 'live'; });
  return { items: items, attention: attention };
}

/** Forget dates that are over, so the memory stays small. */
function pruneMemory(ms, today) {
  Object.keys(ms.shows).forEach(k => { if (ms.shows[k].gid.split('-')[2] < today) delete ms.shows[k]; });
  ['first', 'views'].forEach(f => Object.keys(ms[f]).forEach(gid => { if (gid.split('-')[2] < today) delete ms[f][gid]; }));
}

/** The text an event's id is made of: the same opening always gives the same. */
function eventSeed(mon, ms, items) {
  return [mon.id, ms.watch, ms.resets].concat(items.map(i => [i.show, i.cat, i.gen, i.type === 'still' ? 's' + i.slot : ''].join('^')).sort()).join('\n');
}

/** One theatre+format of a monitor over all its dates. */
function targetSummary(ms, target) {
  const views = Object.keys(ms.views).sort().map(g => ms.views[g][target.key]).filter(Boolean);
  const order = ['AVAILABLE', 'SOLD_OUT', 'UNKNOWN', 'SHOW_NOT_AVAILABLE'];
  let a = 'UNKNOWN';
  for (const o of order) if (views.some(v => v.a === o)) { a = o; break; }
  return {
    availability: a,
    times: [].concat.apply([], views.filter(v => v.a === 'AVAILABLE').map(v => v.times)),
    keys: [].concat.apply([], views.map(v => v.keys)),
    at: views.reduce((m, v) => Math.max(m, v.at), 0),
  };
}
