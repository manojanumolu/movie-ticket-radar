/** The catalogue: what the supported theatres show over the next days, four
 *  times a day. It uses what the monitors leave over, asks one or two things
 *  a minute, and never takes away what a failed or empty answer cannot show. */

/** The latest slot that has begun: '2026123106'. */
function catalogueSlot(now, slots) {
  const hour = Number(istHm(now).slice(0, 2)), begun = slots.slice().sort((a, b) => a - b).filter(h => h <= hour);
  return begun.length ? istDate(now) + String(begun[begun.length - 1]).padStart(2, '0') : addDays(istDate(now), -1) + String(Math.max.apply(null, slots)).padStart(2, '0');
}

/** Has a round of the catalogue something left to do? */
function catalogueWaits(E) {
  if (E.all.CATALOGUE !== 'ON') return false;
  const cat = E.meta.cat;
  return cat.slot !== catalogueSlot(E.now, E.cfg.catalogueSlots) || !cat.end || parseTime(E.all.SYNC_ASKED_AT) > cat.began;
}

function catalogueStep(E) {
  if (E.all.CATALOGUE !== 'ON') return;
  const slot = catalogueSlot(E.now, E.cfg.catalogueSlots), today = istDate(E.now);
  let cat = E.meta.cat;
  // A new slot, or the owner asked for a round and none is under way.
  if (cat.slot !== slot || (cat.end && parseTime(E.all.SYNC_ASKED_AT) > cat.began)) {
    const todo = [];
    Object.keys(E.plan.reg).sort().forEach(v => { for (let i = 0; i < E.cfg.catalogueDays; i++) todo.push(groupId(v, E.plan.reg[v].company, addDays(today, i))); });
    cat = E.meta.cat = { slot: slot, began: E.now, todo: todo, again: [], read: 0, kept: 0, all: todo.length, okAt: cat.okAt || 0, end: '', hashes: cat.hashes || {} };
  }
  if (cat.end) return;
  const waited = E.now - cat.began;
  if (waited > E.cfg.catalogueGiveUpMin * MIN) { endCatalogue(E, cat); return; }
  // Monitors first: nothing of theirs may be due, held or slowed down.
  const urgent = Object.keys(E.active).some(k => E.active[k].high);
  if (E.mode !== 'ok' || E.held || E.due.length > E.cfg.maxGroupsPerTick || elapsed(E) > 10 || (E.quota.slowed === 'chosen' && waited < HOUR) || E.quota.floor[0] > 10) return;
  if (urgent && E.checked > 4) return;
  const view = gateView(E.gate, E.allowedUntil, Date.now(), E.unproven);
  if (!view.open || (view.probe && Object.keys(E.active).length)) return;
  if (!holdLease(E) || calledOff(E)) return;
  const n = view.probe ? 1 : E.cfg.cataloguePerTick;
  const ids = cat.todo.splice(0, n);
  if (!ids.length) ids.push.apply(ids, cat.again.splice(0, n).map(id => id + '!'));
  const cache = CacheService.getScriptCache(), ask = [], got = [];
  ids.forEach(raw => {
    const last = raw.slice(-1) === '!', id = raw.replace('!', ''), p = id.split('-');
    if (p[2] < today) return;
    const g = { id: id, venue: p[0], company: p[1], date: p[2], last: last };
    const rec = E.groups[id], kept = rec && E.now - rec.ok < 30 * MIN ? cache.get('snap:' + id) : null;
    if (kept) got.push({ g: g, parsed: JSON.parse(kept) });     // a monitor asked for it just now
    else ask.push({ g: g, url: sourceUrl(g), catalogue: true });
  });
  if (ask.length) {
    const before = E.answers.length, had = {};
    ask.forEach(a => { had[a.g.id] = E.groups[a.g.id] ? JSON.stringify(E.groups[a.g.id]) : ''; });
    askSource(E, ask);
    E.answers.slice(before).forEach(x => {
      // A catalogue read is not a check: it neither counts for nor delays one.
      E.checked--;
      if (x.r.kind === 'ok') E.valid--;
      if (had[x.g.id]) E.groups[x.g.id] = JSON.parse(had[x.g.id]); else delete E.groups[x.g.id];
      if (x.r.kind === 'ok') got.push(x);
      else if (!x.g.last) cat.again.push(x.g.id);
    });
  }
  if (got.length) storeCatalogue(E, cat, got);
  if (!cat.todo.length && !cat.again.length) endCatalogue(E, cat);
}

/** Films of one venue-day, as the website shows them. */
function catalogueFilms(parsed) {
  const films = {};
  parsed.shows.forEach(s => {
    const key = [squash(s.title), s.code, squash(s.language || s.name)].join('~');
    const f = films[key] || (films[key] = { title: s.title, name: s.name, code: s.code, language: s.language, formats: [], screens: [], times: [], categories: [], shows: [] });
    if (s.image && !f.image) f.image = s.image;
    const add = (list, v) => { if (v && list.indexOf(v) < 0) list.push(v); };
    s.labels.forEach(l => add(f.formats, l));
    add(f.screens, s.screen);
    add(f.times, s.time);
    // Which time is on which screen, and how the film is shown there.
    if (f.shows.length < 40 && !f.shows.some(x => x.time === s.time && x.screen === s.screen)) f.shows.push({ time: s.time, screen: s.screen, dimension: s.dimension, labels: s.labels.filter(l => l !== s.dimension) });
    s.cats.forEach(c => { if (!f.categories.some(x => x.area === c.area && x.name === c.name && x.screen === s.screen)) f.categories.push({ area: c.area, name: c.name, price: c.price, screen: s.screen }); });
  });
  return Object.keys(films).sort().map(k => { films[k].times.sort(); films[k].shows.sort((a, b) => (a.time + a.screen < b.time + b.screen ? -1 : 1)); return films[k]; });
}

function storeCatalogue(E, cat, got) {
  const id = g => g.venue + '-' + g.date;
  const films = got.map(x => catalogueFilms(x.parsed));
  const hash = films.map(f => tinyHash(JSON.stringify(f)));
  const news = got.map((x, i) => i).filter(i => cat.hashes[id(got[i].g)] !== hash[i]);
  cat.read += got.length;
  if (!news.length) return;
  const old = E.db.getMany(news.map(i => [C.catalogue, id(got[i].g)]).concat([[C.catalogue, 'films']])), writes = [];
  news.forEach(i => {
    const g = got[i].g, before = old[C.catalogue + '/' + id(g)];
    if (!films[i].length && before && (before.films || []).length && !(before.empties >= 1)) {
      // One empty answer does not empty a day that had films: it takes two.
      writes.push({ c: C.catalogue, id: id(g), exists: true, mask: ['empties'], fields: { empties: 1 } });
      cat.kept++;
      return;
    }
    cat.hashes[id(g)] = hash[i];
    writes.push({ c: C.catalogue, id: id(g), fields: { kind: 'day', venue: g.venue, date: g.date, films: films[i], read_at: istIso(E.now), empties: films[i].length ? 0 : 2 } });
  });
  const seen = rememberFilms(old[C.catalogue + '/films'], news.map(i => ({ venue: got[i].g.venue, date: got[i].g.date, films: films[i] })), istDate(E.now));
  if (seen) writes.push({ c: C.catalogue, id: 'films', fields: seen });
  E.db.commit(writes);
}

/** Every film the theatres have shown, with when it was first seen and the
 *  latest date it was listed for: a day that is over is deleted, the film is
 *  not forgotten. @returns {Object|null} the record, or null if nothing changed */
function rememberFilms(before, days, today) {
  const began = text(before && before.began) || today, list = (before && Array.isArray(before.films) ? before.films : []).map(f => Object.assign({}, f));
  const was = JSON.stringify(list), key = f => [squash(f.title), f.code, squash(f.language || f.name)].join('~');
  const by = {};
  list.forEach(f => { by[key(f)] = f; });
  days.forEach(d => d.films.forEach(f => {
    let k = by[key(f)];
    if (!k) { k = by[key(f)] = { title: f.title, name: f.name, code: f.code, language: f.language, first_seen: today, last_date: d.date, venues: [] }; list.push(k); }
    if (d.date > k.last_date) k.last_date = d.date;
    if (k.venues.indexOf(d.venue) < 0) k.venues.push(d.venue);
  }));
  if (JSON.stringify(list) === was) return null;
  list.sort((a, b) => (a.last_date > b.last_date ? -1 : a.last_date < b.last_date ? 1 : 0));
  return { kind: 'films', began: began, films: list.slice(0, 400) };
}

function endCatalogue(E, cat) {
  const missing = cat.todo.length + cat.again.length + (cat.all - cat.read - cat.todo.length - cat.again.length);
  cat.end = !cat.read ? 'failed' : missing > 0 ? 'partial' : 'complete';
  if (cat.end === 'complete') cat.okAt = E.now;
  const today = istDate(E.now);
  Object.keys(cat.hashes).forEach(k => { if (k.split('-')[1] < today) delete cat.hashes[k]; });
  E.db.commit([{ c: C.catalogue, id: 'index', fields: { kind: 'index', slot: cat.slot, state: cat.end, wanted: cat.all, read: cat.read, missing: missing, ended_at: istIso(E.now), complete_at: istIso(cat.okAt),
    theatres: Object.keys(E.plan.reg).sort(), days: E.cfg.catalogueDays, scope: 'supported theatres only; not a list of every film in the city' } }]);
  cat.todo = []; cat.again = [];
  E.changed = true;
}
