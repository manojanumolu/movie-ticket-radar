/** The auditorium a show is in, for the eye only. Its number comes from
 *  BookMyShow's answer, its name and equipment from config/screen_registry.json.
 *  Matching, what was told and every event id know nothing of this file: a
 *  better name for a screen is not news about tickets. config/screens.py
 *  answers the same cases alike (tests/fixtures/engine/rooms.json). */

/** 'SCREEN 6', 'Audi 06', 'Screen 6 PCX' or '6' -> '6'. */
function screenNumber(label) {
  const m = /(?:^|[^a-z])(?:screen|audi|auditorium)\s*[-#:.]?\s*0*(\d{1,2})(?!\d)/i.exec(text(label)) || /^\s*0*(\d{1,2})\s*$/.exec(text(label));
  return m ? m[1] : '';
}
/** As words: 'P[XL]-Screen' -> ' p xl screen '. */
function asWords(v) { return ' ' + text(v).toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim() + ' '; }
function roomNames(r) { return r.name ? [r.name].concat(r.aliases || []) : []; }

/** '2D' or '3D', with whatever else the dimension says beside the room's own
 *  name: 'DOLBY CINEMA 3D' -> '3D', '4DX 3D' -> '4DX 3D', '' -> ''. */
function presentationOf(dimension, names) {
  let s = ' ' + text(canonicalFormat(dimension)).replace(/\s+/g, ' ') + ' ';
  (names || []).slice().sort((a, b) => b.length - a.length).forEach(n => {
    const at = s.toLowerCase().indexOf(' ' + n.toLowerCase() + ' ');
    if (at >= 0) s = s.slice(0, at) + ' ' + s.slice(at + n.length + 1);
  });
  return s.replace(/\s+/g, ' ').trim().replace(/\b([23])\s*d\b/gi, (m, d) => d + 'D');
}

/** @returns {{no: string, name: string, large: boolean, gear: string[], listed: string, shown: string}}
 *   `listed`: what BookMyShow itself writes about the room, where nothing was
 *   checked or where the two disagree: then only its own words are shown. */
function roomOf(venue, screen, labels, dimension) {
  const rooms = SCREEN_ROOMS[venue] || {}, no = screenNumber(screen), own = rooms[no] || null;
  const said = [screen].concat(labels || [], [dimension]).map(text).filter(Boolean), all = said.map(asWords);
  const says = r => roomNames(r).some(n => all.some(s => s.indexOf(asWords(n)) >= 0));
  const named = Object.keys(rooms).filter(k => says(rooms[k])).map(k => rooms[k]);
  const differs = own && named.length && named.indexOf(own) < 0;
  const room = differs ? null : own || (named.length === 1 ? named[0] : null);
  // A name from the answer on another number than the one checked: the name is
  // BookMyShow's own word, the equipment is not known.
  const gear = room && (own || !no) ? (room.equipment || []).slice() : [];
  const shown = presentationOf(dimension, room ? roomNames(room) : []);
  (room && room.supports || []).forEach(x => { if (shown && asWords(x).indexOf(asWords(shown)) >= 0) gear.push(x); });
  const rest = Array.from(new Set((labels || []).map(text))).filter(l => l && l.toLowerCase() !== text(dimension).toLowerCase() &&
    squash(l) !== squash(canonicalFormat(dimension)) && !/^[23]\s*d$/i.test(l) && asWords(l) !== asWords(screen) && !(room && roomNames(room).some(n => asWords(n) === asWords(l))));
  return { no: no, name: room ? text(room.name) : '', large: !!(room && room.large_format && room.name), gear: gear, listed: gear.length ? '' : rest.slice(0, 3).join(' · ').slice(0, 120), shown: shown };
}
/** 'SCREEN 6'; or what the answer calls it; or ''. */
function screenLabel(screen, room) { return room.no ? 'SCREEN ' + room.no : text(screen).toUpperCase().slice(0, 40); }
/** 'Screen 6 PCX', for one line of text. */
function roomLine(screen, room) { const s = screenLabel(screen, room).replace(/^SCREEN /, 'Screen '); return [s, asWords(s).indexOf(asWords(room.name)) >= 0 ? '' : room.name].filter(Boolean).join(' '); }
