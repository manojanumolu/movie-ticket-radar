/** From the documents the website saved to what the engine watches. A document
 *  is never trusted: what is out of bounds is left out, with its reason. */

/** @returns {{mon: Object}|{reject: string}} */
function compileMonitor(id, doc, registry, identity, now) {
  const no = why => ({ reject: why });
  if (!RE.monitorId.test(id)) return no('its id is not one the website makes');
  if (doc.engine !== 'v3') return no('it belongs to the older worker');
  if (doc.status !== 'ACTIVE') return no('it is not running');
  const until = parseTime(doc.monitor_until);
  if (!until) return no('its end time cannot be read');
  if (until > now + 32 * DAY) return no('it would run longer than 30 days');
  const movie = doc.movie;
  if (!movie || typeof movie !== 'object' || !text(movie.title) || !RE.event.test(text(movie.event_code))) return no('its film cannot be read');
  if (movie.platform !== 'bookmyshow') return no('its platform is not BookMyShow');
  if (!Array.isArray(doc.targets) || !doc.targets.length || doc.targets.length > 40) return no('its theatres cannot be read');
  const dates = Array.isArray(doc.date_codes) ? doc.date_codes : [];
  if (dates.length > 31 || !dates.every(d => RE.date.test(d))) return no('its dates cannot be read');
  if (!identity) return no('its owner has no account');
  if (identity.d) return no('its owner\'s account is disabled');
  if (!identity.v || !RE.email.test(identity.e || '')) return no('its owner\'s email address is not verified');
  const watch = doc.watch && typeof doc.watch === 'object' ? doc.watch : {};
  const targets = [], missing = [];
  doc.targets.forEach(t => {
    const venue = text(t && t.venue_code), reg = registry[venue];
    if (!reg) { missing.push(text(t && t.venue_name) || venue || '?'); return; }
    const fmt = text(t.fmt) || 'Any format', screen = text(t.screen);
    targets.push({
      key: venue + '::' + fmt + (screen ? '::' + screen : ''), venue: venue, company: reg.company, name: text(t.venue_name) || reg.name,
      fmt: fmt, screen: screen, slug: reg.slug, alias: ((reg.aliases || {})[words(fmt)]) || [],
    });
  });
  if (!targets.length) return no('none of its theatres is supported yet: ' + missing.join(', '));
  let base = Number(doc.interval_minutes);
  if (INTERVALS.indexOf(base) < 0) base = DEFAULT_INTERVAL;
  const list = v => (Array.isArray(v) ? v.map(text).filter(Boolean) : []);
  let cats = list(doc.categories).slice(0, 20);
  let times = list(watch.times).filter(t => RE.time.test(t)).slice(0, 20);
  const single = timeCode(doc.show_time);
  if (single && times.indexOf(single) < 0) times.push(single);
  let from = RE.time.test(text(watch.time_from)) ? watch.time_from : '', to = RE.time.test(text(watch.time_to)) ? watch.time_to : '';
  if (!identity.a) {
    // An ordinary account keeps what the website allows it.
    base = Math.max(10, base);
    cats = []; times = []; from = ''; to = '';
  }
  const codes = [movie.event_code].concat((Array.isArray(movie.variants) ? movie.variants : []).map(v => text(Array.isArray(v) ? v[0] : v && v.code)))
    .map(c => text(c).toUpperCase()).filter((c, i, a) => RE.event.test(c) && a.indexOf(c) === i);
  const repeat = Number(watch.repeat_minutes) || 0;
  const mon = {
    id: id, owner: text(doc.owner_uid), email: identity.e, title: text(movie.title), lang: text(movie.language), city: text(movie.city) || 'Hyderabad',
    poster: text(movie.poster_url), codes: codes, targets: targets, dates: Array.from(new Set(dates)).sort(), base: base, until: until,
    cats: cats, times: times.sort(), from: from, to: to,
    high: !!identity.a && watch.high_priority !== false, highMin: watch.high_window_min >= 30 && watch.high_window_min <= 1440 ? Number(watch.high_window_min) : 0,
    repeat: repeat >= 10 && repeat <= 1440 ? repeat : 0, asked: parseTime(doc.first_check_requested_at), missing: missing,
  };
  mon.watch = watchKey(mon);
  return { mon: mon };
}

/** What makes a monitor this watch. When it changes, its memory starts anew;
 *  an interval, an end time or a priority does not change it. */
function watchKey(mon) {
  return tinyHash(JSON.stringify([mon.codes[0], mon.title, mon.lang, mon.targets.map(t => t.key).sort(), mon.dates, mon.cats.slice().sort(), mon.times, mon.from, mon.to]));
}
function tinyHash(s) {
  let a = 0xdeadbeef, b = 0x41c6ce57;
  for (let i = 0; i < s.length; i++) { const c = s.charCodeAt(i); a = Math.imul(a ^ c, 2654435761); b = Math.imul(b ^ c, 1597334677); }
  a = Math.imul(a ^ (a >>> 16), 2246822507) ^ Math.imul(b ^ (b >>> 13), 3266489909);
  b = Math.imul(b ^ (b >>> 16), 2246822507) ^ Math.imul(a ^ (a >>> 13), 3266489909);
  return (b >>> 0).toString(16).padStart(8, '0') + (a >>> 0).toString(16).padStart(8, '0');
}
/** '07:15 PM', '7:15 pm' or '1915' -> '1915'. */
function timeCode(v) {
  const s = squash(v);
  if (RE.time.test(s)) return s;
  const m = /^(\d{1,2})(\d{2})(am|pm)$/.exec(s);
  if (!m || +m[1] < 1 || +m[1] > 12 || +m[2] > 59) return '';
  return String(+m[1] % 12 + (m[3] === 'pm' ? 12 : 0)).padStart(2, '0') + m[2];
}

/** Built-in theatres and those the owner added, each entry checked. */
function mergeRegistry(builtin, added) {
  const out = {};
  const put = (code, v) => {
    if (!RE.venue.test(code) || !v || !RE.company.test(text(v.company_code)) || v.enabled === false) return;
    const old = out[code] || {};
    out[code] = {
      company: v.company_code, name: text(v.name).slice(0, 80) || old.name || code,
      slug: RE.slug.test(text(v.slug)) ? v.slug : old.slug || '', aliases: v.aliases || old.aliases || {},
    };
  };
  Object.keys(builtin).forEach(c => put(c, builtin[c]));
  Object.keys(added || {}).forEach(c => put(c, Object.assign({}, added[c], { aliases: undefined })));
  return out;
}

function sourceUrl(g) {
  if (!RE.venue.test(g.venue) || !RE.company.test(g.company) || !RE.date.test(g.date)) throw new Error('not a venue-day');
  return SOURCE_URL + '?venueCode=' + g.venue + '&companyCode=' + g.company + '&dateCode=' + g.date;
}
function bookingUrl(target, date) {
  if (!target.slug) return BOOKING_SITE + '/explore/movies-hyderabad';
  return BOOKING_SITE + '/cinemas/hyderabad/' + target.slug + '/buytickets/' + target.venue + '/' + date;
}
