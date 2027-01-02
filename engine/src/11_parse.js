/** Reading one venue-day answer into plain shows. Nothing is guessed: what
 *  cannot be read is reported as a problem, never as "no tickets". */

function text(v) { return v === null || v === undefined ? '' : String(v).trim(); }
function squash(v) { return text(v).toLowerCase().replace(/[^a-z0-9]/g, ''); }
function words(v) { return text(v).toLowerCase().split(/\s+/).filter(Boolean).join(' '); }

/** BookMyShow's availability codes: 0 unavailable; 1 almost full, 2 filling
 *  fast and 3 available can all be bought. Anything else is not an answer. */
function statusOf(v) {
  const s = text(v);
  return s === '0' ? 0 : s === '1' || s === '2' || s === '3' ? Number(s) : null;
}

/** Infinity Vision is written in many ways for one format. */
const INFINITY = /^\s*ms\s*-?\s*inf(?:inity)?\s*-?\s*(?:vision|vsn)\.?\s*(4dx)?\s*(2\s*d|3\s*d)?\s*$/i;
function canonicalFormat(raw) {
  const m = INFINITY.exec(text(raw));
  if (!m) return text(raw);
  return 'Infinity Vision ' + (m[1] ? '4DX ' : '') + (m[2] || '2D').replace(/\s/g, '').toUpperCase();
}

function priceOf(c) {
  // An empty UpdatedPrice means "not updated", not a price of nothing.
  for (const v of [c.UpdatedPrice, c.CurPrice]) {
    if (text(v) === '') continue;
    const n = Number(v);
    if (isFinite(n) && n > 0) return n;
  }
  return null;
}

/** 'GOLD' and '3D GOLD' are one seating section priced for 2D and 3D; 'GOLD.'
 *  is another section, so the full stop is kept. */
function categoryName(v) { return words(v).replace(/^3d /, ''); }

/** @returns {{kind: 'data'|'no_date'|'malformed', why: string, shows: Array, problems: string[]}} */
function parseVenueDay(body, date) {
  const out = { kind: 'malformed', why: '', shows: [], problems: [] };
  let data = body;
  if (typeof body === 'string') {
    try { data = JSON.parse(body); } catch (e) { out.why = 'the answer is not JSON'; return out; }
  }
  if (!data || typeof data !== 'object' || !Array.isArray(data.ShowDetails)) {
    out.why = 'the answer has no list of shows';
    return out;
  }
  const days = data.ShowDetails.filter(d => d && typeof d === 'object' && text(d.Date) === date);
  if (!days.length) {
    if (data.ShowDetails.some(d => !d || typeof d !== 'object' || !RE.date.test(text(d.Date)))) {
      out.why = 'the days in the answer cannot be read';
      return out;
    }
    out.kind = 'no_date';
    return out;
  }
  let lists = 0;
  const seen = {};
  const walk = (node, ctx, depth) => {
    if (!node || typeof node !== 'object' || depth > 12) return;
    if (Array.isArray(node)) { node.forEach(x => walk(x, ctx, depth + 1)); return; }
    const next = {
      title: text(node.EventTitle) || ctx.title,
      name: text(node.EventName) || ctx.name,
      code: text(node.EventCode).toUpperCase() || ctx.code,
      dimension: text(node.EventDimension) || ctx.dimension,
      language: text(node.EventLanguage || node.Language || node.Lang) || ctx.language,
      image: text(node.EventImageCode) || ctx.image,
    };
    if (Array.isArray(node.ShowTimes)) {
      lists++;
      node.ShowTimes.forEach(s => {
        try {
          const show = readShow(s, next, date);
          if (!show) return;
          const at = seen[show.key];
          if (at === undefined) { seen[show.key] = out.shows.push(show) - 1; return; }
          mergeShow(out.shows[at], show);
        } catch (e) { out.problems.push(e.message); }
      });
      return;
    }
    Object.keys(node).forEach(k => walk(node[k], next, depth + 1));
  };
  for (const d of days) {
    if (!Array.isArray(d.Event)) { out.why = 'the day has no list of films'; return out; }
    walk(d.Event, { title: '', name: '', code: '', dimension: '', language: '', image: '' }, 0);
  }
  const films = days.reduce((n, d) => n + d.Event.length, 0);
  if (films && !lists) { out.why = 'films are listed without show times: the layout has changed'; return out; }
  if (!out.shows.length && out.problems.length) { out.why = 'no show could be read: ' + out.problems[0]; return out; }
  out.kind = 'data';
  return out;
}

function readShow(s, ctx, date) {
  if (!s || typeof s !== 'object') throw new Error('a show is not an object');
  const day = text(s.ShowDateCode) || text(s.ShowDateTime).slice(0, 8);
  if (day !== date) {
    if (RE.date.test(day)) return null;                       // another day's show
    throw new Error('a show has no date');
  }
  const time = text(s.ShowTimeCode) ? text(s.ShowTimeCode).padStart(4, '0') : '';
  if (!RE.time.test(time)) throw new Error('a show has no time');
  const screen = text(s.ScreenName);
  const attributes = (Array.isArray(s.Attributes) ? s.Attributes.map(text) : text(s.Attributes).split(/[|,;]/).map(text)).filter(Boolean);
  const labels = [];
  [ctx.dimension].concat(attributes).forEach(l => {
    [text(l), canonicalFormat(l)].forEach(x => { if (x && labels.indexOf(x) < 0) labels.push(x); });
  });
  const status = statusOf(s.AvailStatus);
  const cats = [], problems = [];
  (Array.isArray(s.Categories) ? s.Categories : []).forEach(c => {
    if (!c || typeof c !== 'object' || (!text(c.PriceDesc) && !text(c.AreaCatCode))) { problems.push('a category cannot be read'); return; }
    let open = statusOf(c.AvailStatus);
    // The show's own "unavailable" outranks a category that says otherwise.
    if (open !== null && status === 0) open = 0;
    const cat = { area: text(c.AreaCatCode) ? text(c.AreaCatCode).padStart(10, '0') : '', name: text(c.PriceDesc), price: priceOf(c), status: open };
    const twin = cats.find(x => x.area === cat.area && categoryName(x.name) === categoryName(cat.name));
    if (!twin) { cats.push(cat); return; }
    if (twin.status !== cat.status) twin.status = null;       // listed twice, and they disagree
  });
  return {
    title: ctx.title, name: ctx.name, code: RE.event.test(ctx.code) ? ctx.code : '', language: ctx.language,
    // BookMyShow's other listings name a film's poster this way; only if this one does, too.
    image: /^[a-z0-9][a-z0-9-]{2,140}$/i.test(ctx.image || '') ? ctx.image : '',
    dimension: ctx.dimension, labels: labels, screen: screen, date: date, time: time,
    session: text(s.SessionId), status: status, cats: cats, problems: problems,
    // Who a show is does not depend on its session number, which BookMyShow
    // may change: film, version, screen, date and time say it.
    key: [squash(ctx.title) || ctx.code, squash(canonicalFormat(ctx.dimension)), langKey(ctx), date, time, squash(screen)].join('~'),
  };
}

function langKey(ctx) { return squash(ctx.language) || squash(ctx.name).replace(squash(ctx.title), ''); }

/** The same show listed under two sessions: what can be bought in either. */
function mergeShow(into, more) {
  more.cats.forEach(c => {
    const twin = into.cats.find(x => x.area === c.area && categoryName(x.name) === categoryName(c.name));
    if (!twin) into.cats.push(c);
    else if (c.status !== null && (twin.status === null || c.status > twin.status)) { twin.status = c.status; twin.price = c.price || twin.price; }
  });
  if (more.status !== null && (into.status === null || more.status > into.status)) into.status = more.status;
}
