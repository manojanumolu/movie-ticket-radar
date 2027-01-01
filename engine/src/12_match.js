/** Does a show belong to a monitor? The same rules as the website's own
 *  models (monitor/models.py); tests/fixtures/engine holds cases both run. */

/** Is `language` the language of this show, as far as the answer says?
 *  @returns {boolean|null} null: the answer names no language. */
function languageMatches(language, show) {
  const want = words(language);
  if (!want) return true;
  if (show.language) return words(show.language) === want;
  const said = (' ' + show.name.toLowerCase().replace(/[^a-z]+/g, ' ') + ' ');
  const title = (' ' + show.title.toLowerCase().replace(/[^a-z]+/g, ' ') + ' ');
  if (said.indexOf(' ' + want + ' ') >= 0 && title.indexOf(' ' + want + ' ') < 0) return true;
  return LANGUAGES.some(l => said.indexOf(' ' + l + ' ') >= 0 && title.indexOf(' ' + l + ' ') < 0) ? false : null;
}
const LANGUAGES = ['telugu', 'hindi', 'english', 'tamil', 'malayalam', 'kannada', 'bengali', 'marathi', 'punjabi',
  'gujarati', 'odia', 'bhojpuri', 'assamese', 'urdu', 'japanese', 'korean', 'chinese', 'french', 'spanish'];

/** By BookMyShow's own event codes first; by title and language where a new
 *  version has a code the monitor cannot know yet. */
function movieMatches(mon, show) {
  if (show.code && mon.codes.indexOf(show.code) >= 0) return true;
  if (!squash(mon.title) || squash(mon.title) !== squash(show.title)) return false;
  return languageMatches(mon.lang, show) === true;
}

function formatMatches(target, show) {
  const want = squash(target.fmt);
  if (!want || want === 'anyformat') return true;
  const names = [target.fmt].concat(target.alias || []).map(squash).filter(Boolean);
  const labels = show.labels.length ? show.labels : [''];
  return labels.some(l => names.some(n => squash(l).indexOf(n) >= 0));
}

function screenMatches(target, show) {
  return !target.screen || squash(target.screen) === squash(show.screen);
}

/** Times chosen one by one, a range, or both; none means every show. */
function timeMatches(mon, time) {
  if (!mon.times.length && !mon.from && !mon.to) return true;
  if (mon.times.indexOf(time) >= 0) return true;
  return !!(mon.from || mon.to) && time >= (mon.from || '0000') && time <= (mon.to || '2359');
}

/** An auditorium's key without its dimension, as models.screen_key. */
function screenKey(label) { return squash(label).replace(/(2d|3d)$/, '').replace(/^(2d|3d)/, ''); }

/** A stored entry: '@VENUE|screen|area', 'area|name' or a plain name. */
function categoryMatches(entry, cat, show, venue) {
  if (entry.charAt(0) === '@') {
    const p = entry.slice(1).split('|');
    return p.length === 3 && p[0] === venue && p[2] === cat.area &&
      show.labels.concat([show.screen]).some(l => screenKey(l) && screenKey(l) === screenKey(p[1]));
  }
  const bar = entry.indexOf('|');
  if (bar >= 0) {
    const area = entry.slice(0, bar), name = entry.slice(bar + 1);
    return categoryName(name) === categoryName(cat.name) && (!area || !cat.area || area === cat.area);
  }
  return categoryName(entry) === categoryName(cat.name);
}

function matchesShow(mon, target, show) {
  return movieMatches(mon, show) && formatMatches(target, show) && screenMatches(target, show) && timeMatches(mon, show.time);
}

/** What tells sections of one name apart: BookMyShow may list "3D GOLD" twice
 *  for one show, as two areas. Where an auditorium was verified it is said
 *  ("upper seating"); elsewhere they are A, B, … in the order of BookMyShow's own
 *  area numbers, and nothing is claimed about where they are. For the eye only:
 *  what a category is, and whether it was told, does not depend on it.
 *  @returns {string} '' for a name that stands alone */
function sectionTag(cat, show, venue) {
  const plain = c => squash(categoryName(c.name));
  const areas = Array.from(new Set(show.cats.filter(c => plain(c) === plain(cat) && c.area).map(c => c.area))).sort();
  if (!cat.area || areas.length < 2) return '';
  const room = (SEAT_SECTIONS[venue] || []).find(r => show.labels.concat([show.screen]).some(l => squash(l).indexOf(r.screen) >= 0));
  if (room && areas.every(a => room.areas[a])) return room.areas[cat.area];
  return 'section ' + String.fromCharCode(65 + areas.indexOf(cat.area));
}

/** Can the engine tell anything about this show for this monitor?
 *  @returns {Array<{id, name, area, price, tag, open: boolean|null}>} */
function watchedCategories(mon, show, venue) {
  let cats = show.cats;
  if (mon.cats.length) cats = cats.filter(c => mon.cats.some(e => categoryMatches(e, c, show, venue)));
  else if (!cats.length) {
    // Listed without categories: only "unavailable" is an answer. "Available"
    // without anything to buy is not evidence of a ticket.
    return [{ id: '*', name: '', area: '', price: null, open: show.status === 0 ? false : null }];
  }
  return cats.map(c => ({
    id: (c.area || '-') + '|' + categoryName(c.name), name: c.name, area: c.area, price: c.price, tag: sectionTag(c, show, venue),
    open: c.status === null ? null : c.status > 0,
  }));
}
