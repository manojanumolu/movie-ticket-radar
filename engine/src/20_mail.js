/** The alert email: the website's own ticket-stub design
 *  (notifications/email.py), rendered here because this is where it is sent. */

const INK = { ink: '#08080A', surface: '#101014', sunken: '#0A0A0D', text: '#F2F2F4', text2: '#B0B0BA', text3: '#8E8E98', accent: '#FF3355', success: '#3ED598', line: '#22222A' };
const FONT = "'Manrope','Segoe UI',Helvetica,Arial,sans-serif", MONO = "'DM Mono',Consolas,'Courier New',monospace";
const SENDER_NAME = 'Movie Ticket Radar';

function esc(v) {
  return text(v).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}
function safeLink(url) { return /^https:\/\/(?:[a-z0-9-]+\.)?bookmyshow\.com\/[^\s"'<>]*$/i.test(text(url)) ? url : ''; }
function safePoster(url) { return /^https:\/\/[a-z0-9.-]+\.bmscdn\.com\/[^\s"'<>]*$/i.test(text(url)) ? url : ''; }
function rupees(p) { return p === null || p === undefined ? '' : '₹' + Number(p); }

/** "3D GOLD (upper seating)": two sections of one name are two things. */
function seatName(c) { return c.tag ? c.name.replace(/\.+$/, '') + ' (' + c.tag + ')' : c.name; }

/** The room of a show in an alert. One that was kept by an older engine has
 *  no more than its screen and dimension. */
function alertRoom(a, s) { return s.room || roomOf(a.venue_code, s.screen, [], s.dimension); }

/** What an alert says, from what was seen. Kept with the event, so a later
 *  attempt sends the same words. */
function buildAlert(mon, venue, items, now) {
  const first = mon.targets.find(t => t.venue === venue);
  const types = items.map(i => i.type);
  const has = t => types.indexOf(t) >= 0;
  const kind = has('live') ? 'live' : has('initial') ? 'initial' : has('new_show') ? 'new_show' : has('opened') ? 'opened' : has('reopened') ? 'reopened' : 'still';
  const shows = {};
  items.forEach(i => {
    const s = shows[i.show] || (shows[i.show] = { date: i.date, time: i.time, screen: i.screen, dimension: i.dimension, room: roomOf(venue, i.screen, i.labels, i.dimension), url: bookingUrl(first, i.date), cats: [] });
    if (i.name && !s.cats.some(c => c.name === i.name && c.area === i.area)) s.cats.push({ name: i.name, area: i.area, price: i.price, tag: i.tag || '' });
  });
  const list = Object.keys(shows).map(k => shows[k]).sort((a, b) => (a.date + a.time < b.date + b.time ? -1 : 1));
  const cats = [];
  list.forEach(s => s.cats.forEach(c => { if (cats.indexOf(seatName(c)) < 0) cats.push(seatName(c)); }));
  return {
    kind: kind, title: mon.title, language: mon.lang || (items[0] && items[0].language) || '', city: mon.city, poster: mon.poster,
    venue: first.name, venue_code: venue, formats: Array.from(new Set(mon.targets.filter(t => items.some(i => i.target === t.key)).map(t => t.fmt))),
    watched: mon.cats.length > 0, categories: cats, shows: list, dates: Array.from(new Set(list.map(s => s.date))),
    booking_url: bookingUrl(first, list[0].date), detected_at: istIso(now), until: istIso(mon.until), watched_dates: mon.dates,
  };
}

const WORDING = {
  live: ['TICKETS ARE LIVE', a => 'TICKETS ARE LIVE — ' + a.title + ' at ' + a.venue, 'Booking just opened for the theatre and format you\'re watching.'],
  initial: ['ALREADY AVAILABLE', a => (a.watched ? 'ALREADY AVAILABLE — ' + a.categories.join(', ') + ' — ' : 'TICKETS ARE LIVE — ') + a.title + ' at ' + a.venue,
    'These tickets were already available at the first check. This is where things stand now, not a new release.'],
  new_show: ['NEW SHOWTIME', a => 'New showtime — ' + a.title + ' at ' + a.venue, 'A showtime that wasn\'t there before has appeared, and it can be booked.'],
  opened: ['SEATS JUST OPENED', a => (a.categories.join(', ') || 'Seats') + ' AVAILABLE — ' + a.title + ' at ' + a.venue, 'Seats that could not be booked at the last check are available now.'],
  reopened: ['BACK ON SALE', a => 'BACK ON SALE — ' + (a.categories.length ? a.categories.join(', ') + ' — ' : '') + a.title + ' at ' + a.venue, 'Tickets that were gone are available again.'],
  still: ['STILL AVAILABLE', a => 'Still available — ' + a.title + ' at ' + a.venue, 'You asked to be reminded while tickets stay available.'],
};

/** @param how {repeat: boolean, late: boolean} @returns {{subject, html, text}} */
function renderAlert(a, how) {
  const w = WORDING[a.kind] || WORDING.live, live = a.kind === 'live' || a.kind === 'initial';
  const detected = parseTime(a.detected_at);
  let lede = w[2];
  if (how.late) lede += ' This alert is late: the tickets were seen at the time below, and may have gone since.';
  if (how.repeat) lede = 'You may have had this email already. Its first delivery could not be confirmed, so it is sent once more rather than risk that you miss it. ' + lede;
  const eyebrow = (how.repeat ? 'POSSIBLE REPEAT · ' : '') + w[0];
  const accent = live ? INK.success : INK.accent, onAccent = live ? '#04120C' : '#FFFFFF';
  const place = [a.language, a.city].filter(Boolean).join(' · ');
  const dateText = a.dates.map(dateLabel).join(' · '), many = a.dates.length > 1;
  const book = safeLink(a.booking_url), poster = safePoster(a.poster);
  const label = s => (many ? dateLabel(s.date).replace(/ \d{4}$/, '') + ' · ' : '') + timeLabel(s.time);
  const seats = s => s.cats.map(c => seatName(c) + (c.price ? ' ' + rupees(c.price) : '')).join(', ');
  const shown = a.shows.slice(0, 12), more = a.shows.length - shown.length;
  // One block for each auditorium and way of showing the film, its times under it.
  const blocks = [];
  shown.forEach(s => {
    const room = alertRoom(a, s), key = JSON.stringify([screenLabel(s.screen, room), room.name, room.shown]);
    const old = blocks.find(x => x.key === key);
    if (old) { old.shows.push(s); return; }
    const named = room.name && asWords(screenLabel(s.screen, room)).indexOf(asWords(room.name)) < 0 ? room.name : '';
    blocks.push({ key: key, shows: [s], screen: screenLabel(s.screen, room), name: named, large: room.large, shown: room.shown, gear: (room.gear || []).join(' · '), listed: room.listed });
  });
  const small = 'font-family:' + MONO + ';font-size:10px;letter-spacing:.16em;text-transform:uppercase;color:' + INK.text3 + ';';
  const pill = (words, strong) => '<span style="display:inline-block;margin:0 6px 6px 0;padding:5px 11px;border-radius:8px;font-family:' + FONT + ';font-size:12.5px;font-weight:800;letter-spacing:.03em;' +
    (strong ? 'background:#2A2210;border:1px solid #6B5520;color:#FFD479;' : 'background:#17171C;border:1px solid ' + INK.line + ';color:' + INK.text + ';') + '">' + esc(words) + '</span>';
  const rows = blocks.map((x, i) => '<div style="' + (i ? 'margin-top:14px;padding-top:18px;border-top:1px solid ' + INK.line + ';' : '') + '">' +
    (x.screen ? pill(x.screen) : '') + (x.name ? pill(x.name.toUpperCase() + (x.large ? ' · PREMIUM LARGE FORMAT' : ''), true) : '') + (x.shown ? pill(x.shown) : '') +
    (x.gear || x.listed ? '<div style="margin:2px 0 10px;font-family:' + FONT + ';font-size:12px;line-height:1.5;color:' + INK.text3 + ';">' + esc(x.gear ? 'Auditorium equipment: ' + x.gear : 'Listed on BookMyShow as: ' + x.listed) + '</div>' : '<div style="height:6px;line-height:6px;">&nbsp;</div>') +
    '<table role="presentation" cellpadding="0" cellspacing="0">' + x.shows.map(s => {
      const link = safeLink(s.url), chip = 'display:inline-block;padding:9px 14px;border-radius:9px;background:#17171C;border:1px solid ' + INK.line + ';font-family:' + FONT + ';font-size:14px;font-weight:700;color:' + INK.text + ';white-space:nowrap;text-decoration:none;';
      return '<tr><td valign="top" style="padding:0 12px 10px 0;">' + (link ? '<a href="' + esc(link) + '" style="' + chip + '">' + esc(label(s)) + ' &#8599;</a>' : '<span style="' + chip + '">' + esc(label(s)) + '</span>') +
        '</td><td valign="top" style="padding:9px 0 10px;font-family:' + FONT + ';font-size:13px;line-height:1.5;color:' + INK.success + ';font-weight:700;">' + esc(seats(s)) + '</td></tr>';
    }).join('') + '</table></div>').join('');
  const watched = a.watched_dates && a.watched_dates.length ? 'Watching shows on ' + a.watched_dates.map(d => dateLabel(d).replace(/^\w+, /, '')).join(', ') + ' only.' : '';
  const note = 'BookMyShow says which seat categories can be booked, not which rows or seats, nor how many. Open the seat map to choose.' +
    (a.shows.some(s => s.cats.some(c => /^section /.test(c.tag || ''))) ? ' Sections A, B and so on share one name there; the letters follow its own area numbers, and where they are is not known.' : '') +
    (blocks.some(x => x.gear) ? ' The equipment is the auditorium\'s; how this film is shown is what stands beside the screen.' : '');
  const html = '<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="color-scheme" content="dark"></head>' +
    '<body style="margin:0;padding:24px 12px;background:' + INK.ink + ';"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:600px;margin:0 auto;background:' + INK.surface + ';border:1px solid ' + INK.line + ';border-radius:20px;overflow:hidden;font-family:' + FONT + ';">' +
    '<tr><td style="padding:22px 30px 0;"><table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr><td style="font-size:15px;font-weight:800;color:' + INK.text + ';">Ticket<span style="color:' + INK.accent + ';">Radar</span></td><td align="right" style="' + small + '">Ticket alert</td></tr></table></td></tr>' +
    '<tr><td style="padding:22px 30px 0;"><div style="display:inline-block;padding:7px 14px;border-radius:999px;background:' + (live ? '#0F2A1F' : '#2A0D14') + ';border:1px solid ' + accent + ';font-family:' + MONO + ';font-size:11px;letter-spacing:.2em;color:' + accent + ';">' + esc(eyebrow) + '</div></td></tr>' +
    '<tr><td style="padding:20px 30px 0;"><table role="presentation" cellpadding="0" cellspacing="0"><tr>' +
    (poster ? '<td width="112" valign="top" style="padding:0 18px 0 0;"><img src="' + esc(poster) + '" width="112" height="160" alt="" style="display:block;width:112px;height:160px;border-radius:12px;border:1px solid ' + INK.line + ';object-fit:cover;background:#16161C;"></td>' : '') +
    '<td valign="top"><div style="font-size:30px;font-weight:800;letter-spacing:-.03em;color:' + INK.text + ';line-height:1.12;">' + esc(a.title) + '</div>' +
    '<div style="font-size:15px;font-weight:600;color:' + INK.text2 + ';margin-top:12px;line-height:1.5;">' + esc(a.venue) + '<br><span style="color:' + INK.text3 + ';font-weight:500;">' + esc(place) + '</span></div>' +
    '<div style="font-size:13.5px;color:' + INK.text3 + ';margin-top:12px;line-height:1.55;">' + esc(lede) + '</div></td></tr></table></td></tr>' +
    '<tr><td style="padding:22px 30px 0;"><div style="height:1px;background:' + INK.line + ';"></div></td></tr>' +
    '<tr><td style="padding:20px 30px 4px;"><div style="' + small + '">' + (a.dates.length > 1 ? 'Dates' : 'Date') + '</div><div style="font-size:19px;font-weight:800;color:' + INK.text + ';margin:6px 0 18px;line-height:1.3;">' + esc(dateText) + '</div>' +
    '<div style="' + small + 'margin-bottom:10px;">Showtimes</div>' + rows + (more > 0 ? '<div style="font-size:13px;color:' + INK.text3 + ';">+' + more + ' more</div>' : '') + '</td></tr>' +
    (book ? '<tr><td style="padding:24px 30px 4px;"><a href="' + esc(book) + '" style="display:block;padding:18px;border-radius:14px;background:' + accent + ';color:' + onAccent + ';font-size:16px;font-weight:800;letter-spacing:.06em;text-align:center;text-decoration:none;">BOOK ON BOOKMYSHOW &#8599;</a></td></tr>' : '') +
    '<tr><td style="padding:16px 30px 24px;"><div style="font-size:12.5px;color:' + INK.text3 + ';line-height:1.7;">Seen at ' + esc(momentLabel(detected)) + ' IST.<br>' + esc(note) + '<br>' + (watched ? esc(watched) + '<br>' : '') + 'Monitoring continues until ' + esc(momentLabel(parseTime(a.until))) + ' IST.</div></td></tr>' +
    '<tr><td style="padding:14px 30px;background:' + INK.sunken + ';border-top:1px solid ' + INK.line + ';font-family:' + MONO + ';font-size:10.5px;color:#5A5A64;letter-spacing:.14em;">TICKETRADAR &middot; ' + esc(text(a.city).toUpperCase()) + '</td></tr></table></body></html>';
  const lines = [eyebrow, '', a.title, [a.venue].concat(place ? [place] : []).join(' · '), '', lede, '', (a.dates.length > 1 ? 'Dates: ' : 'Date: ') + dateText, 'Showtimes:']
    .concat([].concat.apply([], blocks.map(x => [
      [x.screen, x.name + (x.large ? ' (Premium Large Format)' : ''), x.shown].filter(Boolean).join(' · ')].filter(Boolean)
      .concat(x.gear ? ['  Auditorium equipment: ' + x.gear] : x.listed ? ['  Listed on BookMyShow as: ' + x.listed] : [], x.shows.map(s => '  ' + label(s) + (s.cats.length ? ' · ' + seats(s) : ''))))), more > 0 ? ['  +' + more + ' more'] : [], ['']);
  if (book) lines.push('Book: ' + book, '');
  lines.push('Seen at ' + momentLabel(detected) + ' IST.', note);
  if (watched) lines.push(watched);
  lines.push('Monitoring continues until ' + momentLabel(parseTime(a.until)) + ' IST.', '', '— ' + SENDER_NAME);
  const subject = (how.repeat ? '[Possible repeat] ' : how.late ? '[Late] ' : '') + w[1](a);
  return { subject: subject.replace(/[\r\n]+/g, ' ').slice(0, 240), html: html, text: lines.join('\n') };
}

/** One line for the website's history. */
function alertLine(a) {
  const w = WORDING[a.kind] || WORDING.live;
  const rooms = Array.from(new Set(a.shows.map(s => { const r = alertRoom(a, s); return [roomLine(s.screen, r), r.shown].filter(Boolean).join(', '); })));
  const what = a.shows.slice(0, 4).map(s => dateLabel(s.date).replace(/^\w+, (.*) \d{4}$/, '$1') + ' ' + timeLabel(s.time)).join(', ') + (a.shows.length > 4 ? ' and more' : '');
  return (a.venue + ' — ' + w[0].toLowerCase().replace(/^./, c => c.toUpperCase()) + ': ' + what + (rooms.length === 1 && rooms[0] ? ' · ' + rooms[0] : '') + (a.categories.length ? ' · ' + a.categories.join(', ') : '')).slice(0, 480);
}
