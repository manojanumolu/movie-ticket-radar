// Built by tools/build_engine.py from engine/src. Change it there, not here.

/** From config/venue_registry.json. */
const BUILTIN_VENUES = {
  "ALUC": {
    "name": "ALLU Cinemas",
    "company_code": "ALCC",
    "slug": "allu-cinemas-kokapet",
    "aliases": {}
  },
  "AMBH": {
    "name": "AMB Cinemas",
    "company_code": "ASMB",
    "slug": "amb-cinemas-gachibowli",
    "aliases": {
      "mb luxe": [
        "M B LUXE"
      ],
      "vip": [
        "Vip Screen"
      ]
    }
  },
  "PRHN": {
    "name": "Prasads Multiplex",
    "company_code": "PRSD",
    "slug": "prasads-multiplex-hyderabad",
    "aliases": {
      "pcx": [
        "Pcx Screen"
      ]
    }
  }
};
/** From config/seat_sections.py, where the evidence is. */
const SEAT_SECTIONS = {
  "ALUC": [
    {
      "screen": "dolbycinema",
      "areas": {
        "0000000002": "recliners",
        "0000000003": "upper seating",
        "0000000004": "between the two gold areas",
        "0000000005": "lower seating"
      }
    }
  ]
};
/** From config/screen_registry.json, where the sources are. */
const SCREEN_ROOMS = {
  "ALUC": {
    "1": {
      "name": "Dolby Cinema",
      "equipment": [
        "Dolby Vision",
        "Dolby Atmos"
      ],
      "supports": [
        "Dolby 3D"
      ]
    },
    "2": {
      "equipment": [
        "Barco 4K Laser",
        "Dolby Atmos"
      ]
    },
    "3": {
      "equipment": [
        "Barco 4K Laser",
        "Dolby Atmos"
      ]
    },
    "4": {
      "equipment": [
        "Barco 4K Laser",
        "Dolby Atmos"
      ]
    }
  },
  "AMBH": {
    "1": {
      "name": "HDR by Barco",
      "equipment": [
        "Barco 4K HDR Laser",
        "Dolby Atmos"
      ]
    },
    "2": {
      "equipment": [
        "Barco 4K RGB Laser",
        "Dolby Atmos"
      ]
    },
    "3": {
      "equipment": [
        "Barco 4K RGB Laser",
        "Dolby Atmos"
      ]
    },
    "4": {
      "equipment": [
        "Barco 4K RGB Laser",
        "Dolby Atmos"
      ]
    },
    "5": {
      "name": "VIP",
      "aliases": [
        "VIP Screen"
      ],
      "equipment": [
        "Barco 4K RGB Laser",
        "Dolby Atmos"
      ]
    },
    "6": {
      "equipment": [
        "Barco 4K RGB Laser",
        "Dolby Atmos"
      ]
    },
    "7": {
      "equipment": [
        "Barco 4K RGB Laser",
        "Dolby Atmos"
      ]
    },
    "8": {
      "name": "MB LUXE",
      "aliases": [
        "M B LUXE"
      ],
      "equipment": [
        "Barco 4K Laser",
        "Dolby 5.1"
      ]
    }
  },
  "PRHN": {
    "1": {
      "equipment": [
        "4K Xenon",
        "Dolby Atmos"
      ]
    },
    "2": {
      "equipment": [
        "4K Xenon",
        "Dolby Atmos"
      ]
    },
    "3": {
      "equipment": [
        "Barco 4K Laser",
        "Dolby Atmos"
      ],
      "supports": [
        "Triple Beam 3D"
      ]
    },
    "4": {
      "name": "HDR by Barco",
      "aliases": [
        "PCX HDR by Barco",
        "PCX HDR"
      ],
      "equipment": [
        "Barco 4K HDR Laser",
        "Dolby Atmos"
      ]
    },
    "5": {
      "equipment": [
        "4K Xenon",
        "Dolby 7.1"
      ]
    },
    "6": {
      "name": "PCX",
      "aliases": [
        "PCX Screen"
      ],
      "large_format": true,
      "equipment": [
        "Dual 4K Laser",
        "Dolby Atmos"
      ],
      "supports": [
        "Dolby 3D"
      ]
    }
  }
};

// ═══ 05_owner.js ═══
/** The only functions to run by hand, in the Apps Script editor. They stand
 *  first so that they are first in its list; what they need comes below.
 *
 *  Nothing asks BookMyShow anything until three things were done on purpose:
 *  authoriseCinemaAccess, verifyOneTheatre with an answer, startEngine. The
 *  catalogue needs a fourth: startCatalogue. */

/** Checks the settings. Sends one test email. Starts nothing, asks no cinema
 *  anything, and only reads Firestore: it cannot create, change or delete a
 *  document. It needs neither the website's new version nor the new Firestore
 *  rules, which do not apply to a service account. */
function checkSetup() {
  const all = props().getProperties(), out = ['TicketRadar engine ' + ENGINE_VERSION];
  const line = (ok, what) => { out.push((ok ? 'OK    ' : 'FIX   ') + what); return ok; };
  CONTEXT.cfg = mergeConfig(all.CONFIG);
  // Does this account's Apps Script know a time limit of our own for a
  // request? Any answer at all says so; nothing is signed in or sent.
  const reach = o => UrlFetchApp.fetch('https://oauth2.googleapis.com/token', Object.assign({ muteHttpExceptions: true }, o)).getResponseCode();
  try { reach({ timeoutSeconds: CONTEXT.cfg.fetchTimeoutSec }); CONTEXT.noTimeout = false; props().deleteProperty('NO_TIMEOUT_OPTION'); line(true, 'Google can be reached'); }
  catch (e) {
    try { reach({}); CONTEXT.noTimeout = true; props().setProperty('NO_TIMEOUT_OPTION', '1'); line(true, 'Google can be reached (without a time limit of our own)'); }
    catch (e2) { line(false, 'Google cannot be reached: ' + e2.message); }
  }
  try {
    const db = openStore(all, true);
    db.getMany([[C.runtime, 'lease']]);
    line(true, 'Firestore can be read (project ' + db.project + ')');
    try { db.identities(['nobody']); line(true, 'Firebase accounts can be looked up'); }
    catch (e) { line(false, 'Firebase accounts cannot be looked up: give the service account the role "Firebase Authentication Viewer" (' + e.message + ')'); }
  } catch (e) { line(false, 'Firestore: ' + e.message + (e.status === 403 ? '; give the service account the role "Cloud Datastore User"' : '')); }
  line(text(all.WAKE_SECRET).length >= 32, 'WAKE_SECRET has at least 32 characters');
  const to = ownerAddress(all);
  if (line(!!to, 'an address for warnings')) {
    try { sendMail(to, { subject: 'TicketRadar engine — test email', text: 'The engine can send email. This is a test, not a ticket alert.', html: '<p>The engine can send email. This is a test, not a ticket alert.</p>' }); line(true, 'a test email was accepted for delivery: look in the inbox'); }
    catch (e) { line(false, 'email: ' + e.message); }
  }
  line(true, 'emails left today: ' + mailLeft());
  out.push('NOTE  the right to save records is not checked here, because this check only reads: verifyOneTheatre does that before it asks anything');
  describe(all).forEach(x => out.push('NOTE  ' + x));
  log(out.join('\n'));
  return out;
}

/** What the engine would do now, in words. */
function describe(all) {
  return ['the engine is ' + (all.desired === 'RUNNING' ? 'started' : 'stopped'),
    'requests to BookMyShow: ' + (!parseTime(all.ACCESS_ALLOWED_AT) ? 'not allowed yet, so none is sent' : 'allowed by the owner at ' + all.ACCESS_ALLOWED_AT +
      (isProven(all) ? '; the test request was answered' : '; the test request (verifyOneTheatre) has not been answered since, so nothing else is asked')),
    'the catalogue is ' + (all.CATALOGUE === 'ON' ? 'on' : 'off')];
}

/** Starts the engine: two triggers for everything, once. */
function startEngine() {
  const now = istIso(Date.now()), again = props().getProperty('desired') === 'RUNNING';
  props().setProperties(again ? { desired: 'RUNNING' } : { desired: 'RUNNING', STARTED_AT: now });
  repairTriggers();
  log(['Triggers: ' + triggerNames().join(', ')].concat(describe(props().getProperties())).join('\n'));
}

/** Stops the engine. Nothing starts it again but startEngine. */
function stopEngine() {
  props().setProperties({ desired: 'STOPPED' });
  const drop = () => ScriptApp.getProjectTriggers().forEach(t => { if (['tick', 'guard'].indexOf(t.getHandlerFunction()) >= 0) ScriptApp.deleteTrigger(t); });
  drop();
  // A run that is under way sees the stop before its next request or email.
  const lock = LockService.getScriptLock(), over = lock.tryLock(30000);
  if (over) lock.releaseLock();
  drop();
  // For the website and the watchdog, if they have heard from the engine
  // before: a stop on purpose is no outage.
  let told = true;
  try { openStore(props().getProperties()).commit([{ c: C.status, id: 'main', exists: true, mask: ['mode'], fields: { mode: 'stopped' } }]); }
  catch (e) { told = e instanceof FsError && e.reason === 'NOT_FOUND'; }
  if (!told) log('FIX   Firestore was not told of the stop. Run stopEngine once more, or the watchdog will report an outage.');
  log(over ? 'The engine is stopped.' : 'The engine is stopped; its last run is still ending. Wait a minute before you go on.');
}

/** The catalogue of the supported theatres, four times a day (15 requests
 *  each time with three theatres). Off until it is started here. */
function startCatalogue() { props().setProperty('CATALOGUE', 'ON'); log('The catalogue is on. It is read while the engine runs.'); }
function stopCatalogue() { props().deleteProperty('CATALOGUE'); log('The catalogue is off. What it has read is kept.'); }

/** The owner's decision that BookMyShow's cinema address may be asked. It
 *  covers every refusal recorded up to now and none after: a later refusal
 *  stops everything again. By itself it allows only the one test request.
 *  Read docs/v3/OPERATIONS.md before running it. */
function authoriseCinemaAccess() {
  const at = istIso(Date.now());
  props().deleteProperty('VERIFIED_AT');
  props().setProperty('ACCESS_ALLOWED_AT', at);
  log('Requests to ' + SOURCE_URL + ' are allowed from ' + at + '. A refusal after this moment stops them again.\nNext: stopEngine, then verifyOneTheatre. Nothing else is asked before that is answered.');
}
/** Takes that decision back. */
function withdrawCinemaAccess() {
  props().deleteProperty('ACCESS_ALLOWED_AT');
  props().deleteProperty('VERIFIED_AT');
  log('No request is sent to BookMyShow any more.');
}

/** One request for one theatre, by hand, through the same gate as everything
 *  else, and only while the engine is stopped: nothing can be asked beside it.
 *  Before that it saves the engine's own record of who is at work
 *  (engine_runtime/lease): a key that may not write is found out here.
 *  For today's shows, or tomorrow's after 6 PM. Says what came back. An answer
 *  with shows opens the way for startEngine; it starts nothing itself. */
function verifyOneTheatre() {
  const all = props().getProperties(), code = text(all.VERIFY_VENUE) || 'ALUC';
  if (all.desired === 'RUNNING') { log('Not asked: the engine is started. Run stopEngine first.'); return; }
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(20000)) { log('Not asked: a run is still ending. Try again in a minute.'); return; }
  try {
    const E = loadEngine({}, Date.now());
    E.db = openStore(all);
    refreshPlan(E);
    if (E.offline) { log('Not asked: ' + E.error); return; }
    const view = gateView(E.gate, E.allowedUntil, E.now), reg = E.plan.reg[code];
    if (!reg) { log('Not asked: ' + code + ' is not in the list of theatres.'); return; }
    if (!view.open) { log('Not asked: ' + view.why + '.'); return; }
    E.meta.leaseUntil = 0;                                   // save it now, whatever was saved before
    try { if (!holdLease(E)) { log('Not asked: ' + E.error); return; } }
    catch (e) {
      if (!(e instanceof FsError)) throw e;
      log('Not asked: the engine cannot save its records (' + e.message + ').' + (e.status === 403 ? ' Give the service account the role "Cloud Datastore User".' : ''));
      return;
    }
    E.active = {}; E.answers = [];
    const g = { venue: code, company: reg.company, date: text(all.VERIFY_DATE) || istDate(E.now + (istHm(E.now) >= '1800' ? DAY : 0)) };
    g.id = groupId(g.venue, g.company, g.date);
    askSource(E, [{ g: g, url: sourceUrl(g) }]);
    const x = E.answers[0];
    addUsage(E.usage, E.now, { fetch: METER.fetches });
    const out = {};
    ['gate', 'meta', 'usage'].forEach(k => pack(out, k, E[k], E.all));
    props().setProperties(out);
    if (x.r.kind !== 'ok') { log('VERDICT: ' + x.r.kind.toUpperCase() + ' — ' + x.r.why); return; }
    if (x.parsed.shows.length) props().setProperty('VERIFIED_AT', istIso(Date.now()));
    const s = x.parsed.shows, uniq = f => Array.from(new Set(s.map(f))).filter(Boolean);
    log('VERDICT: ' + (s.length ? 'ANSWERED' : 'ANSWERED, WITHOUT SHOWS (this proves little: try another date)') + '\nshows: ' + s.length + '\nfilms: ' + uniq(y => y.title).length + '\nscreens: ' + uniq(y => y.screen).join(', ') +
      '\nformats: ' + uniq(y => y.dimension).join(', ') + '\ncategory codes seen: ' + Array.from(new Set([].concat.apply([], s.map(y => y.cats.map(c => c.status === null ? '?' : c.status))))).sort().join(', ') + '\nproblems: ' + (x.parsed.problems.join('; ') || 'none'));
  } finally { lock.releaseLock(); }
}

// ═══ 10_config.js ═══
/**
 * TicketRadar monitoring engine (Google Apps Script).
 *
 * One engine for every film, theatre, date and category. What it watches comes
 * from Firestore, where the website saves it; nothing here names a film, a
 * date, a price, a category or a session.
 *
 * Files 10 to 29 are pure: no Google service, no clock, no network. They are
 * tested in Node on their own. Files from 30 on talk to Google.
 */

const ENGINE_VERSION = '3.2.0';

/** Every threshold that may be tuned. The script property CONFIG (a JSON
 *  object) overrides any of these numbers; an unknown name or a value of
 *  another type is ignored. */
const DEFAULTS = {
  // Google's limits for a personal account, and how much of them may be used.
  limitFetches: 20000, targetFetches: 16000,
  limitRuntimeSec: 5400, targetRuntimeSec: 4320,
  limitMails: 100, reserveMails: 10,
  // Scheduling.
  highWindowMin: 240, highIntervalMin: 1, anyDateSpan: 3,
  dayStart: '0900', dayEnd: '2359',
  maxGroupsPerTick: 12, batchSize: 4, tickBudgetSec: 25,
  freshSec: 45, startupSec: 0.4,
  // Requests.
  fetchTimeoutSec: 10,
  backoffBaseMin: 5, backoffCapMin: 60, rateLimitMin: 15,
  circuitFailures: 3, schemaWarnAfter: 3,
  // Alerts.
  reopenCooldownMin: 10, missingReopenHours: 6,
  repeatMinMinutes: 10, repeatMailFloor: 40,
  mailRetryMin: [1, 5, 15], mailMaxAgeMin: 180, sendingStaleMin: 7,
  // Storage.
  planMaxAgeMin: 15, unverifiedGraceMin: 10, identityHours: 6, identityGraceHours: 24,
  statusEverySec: 120, stateEveryMin: 10, leaseMin: 12, outboxSweepMin: 10, keepDays: 45,
  // Catalogue.
  catalogueSlots: [0, 6, 12, 18], catalogueDays: 5, cataloguePerTick: 2, catalogueGiveUpMin: 180,
};

const INTERVALS = [1, 2, 5, 10, 15];
const DEFAULT_INTERVAL = 5;
/** The only address the engine ever asks for showtimes. The two codes and the
 *  date are validated before they are put into it. */
const SOURCE_URL = 'https://cinemas.bookmyshow.com/api/getShowtimesByVenue';
const BOOKING_SITE = 'https://in.bookmyshow.com';
const PROVIDER = 'bms-cinemas';

const RE = {
  monitorId: /^[0-9a-f]{12}$/,
  venue: /^[A-Z0-9]{3,6}$/,
  company: /^[A-Z0-9]{3,6}$/,
  slug: /^[a-z0-9-]{1,80}$/,
  date: /^20\d{6}$/,
  time: /^(?:[01]\d|2[0-3])[0-5]\d$/,
  event: /^ET\d{1,12}$/,
  email: /^[A-Za-z0-9.!#$%&*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$/,
};

function mergeConfig(raw) {
  const out = Object.assign({}, DEFAULTS);
  let given = {};
  try { given = raw ? JSON.parse(raw) : {}; } catch (e) { given = {}; }
  if (!given || typeof given !== 'object') return out;
  Object.keys(DEFAULTS).forEach(k => {
    const v = given[k], d = DEFAULTS[k];
    if (v === undefined || typeof v !== typeof d || Array.isArray(v) !== Array.isArray(d)) return;
    if (typeof d === 'number' && !(isFinite(v) && v >= 0)) return;
    if (Array.isArray(d) && !(v.length && v.every(x => typeof x === 'number' && isFinite(x) && x >= 0))) return;
    out[k] = v;
  });
  // Never above what Google grants, whatever the property says.
  out.targetFetches = Math.min(out.targetFetches, out.limitFetches);
  out.targetRuntimeSec = Math.min(out.targetRuntimeSec, out.limitRuntimeSec);
  return out;
}

// ── Time: India has one zone and no daylight saving ───────────────────────
const MIN = 60000, HOUR = 3600000, DAY = 86400000, IST = 5.5 * HOUR;

function istIso(ms) {
  return ms ? new Date(ms + IST).toISOString().slice(0, 19) + '+05:30' : null;
}
function istDate(ms) { return new Date(ms + IST).toISOString().slice(0, 10).replace(/-/g, ''); }
function istHm(ms) { return new Date(ms + IST).toISOString().slice(11, 16).replace(':', ''); }
/** The moment of a show: ('20261231', '1925') -> milliseconds. */
function showAt(date, hm) {
  return Date.UTC(+date.slice(0, 4), +date.slice(4, 6) - 1, +date.slice(6, 8), +hm.slice(0, 2), +hm.slice(2, 4)) - IST;
}
function addDays(date, n) { return istDate(showAt(date, '1200') + n * DAY); }
function parseTime(v) {
  const ms = typeof v === 'string' ? Date.parse(v) : NaN;
  return isNaN(ms) ? 0 : ms;
}
const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const WEEKDAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
function dateLabel(date) {
  const d = new Date(showAt(date, '1200') + IST);
  return WEEKDAYS[d.getUTCDay()] + ', ' + d.getUTCDate() + ' ' + MONTHS[d.getUTCMonth()] + ' ' + d.getUTCFullYear();
}
function timeLabel(hm) {
  const h = +hm.slice(0, 2);
  return String(h % 12 || 12).padStart(2, '0') + ':' + hm.slice(2) + (h < 12 ? ' AM' : ' PM');
}
function momentLabel(ms) {
  const d = new Date(ms + IST);
  return d.getUTCDate() + ' ' + MONTHS[d.getUTCMonth()] + ' ' + d.getUTCFullYear() + ', ' + timeLabel(istHm(ms)).replace(/^0/, '');
}

// ═══ 11_parse.js ═══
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

// ═══ 12_match.js ═══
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

// ═══ 13_diff.js ═══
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

// ═══ 14_schedule.js ═══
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

// ═══ 15_gate.js ═══
/** May the source be asked, and what does its answer mean for the next one?
 *
 *  A refusal (HTTP 401, 403, 451, or a block page under any status) stops
 *  every request and has no end of its own: no time that passes, no restart
 *  and no new version starts them again. Only the owner's recorded decision
 *  does (authoriseCinemaAccess), and it covers refusals up to that moment and
 *  none after. The same holds for a refusal the website's older worker
 *  recorded for BookMyShow (worker_runtime/bookmyshow_cooldown). */

function freshGate() {
  return { refusedAt: 0, why: '', until: 0, strikes: 0, streak: 0, circuit: 0, okAt: 0, legacyAt: 0, legacyWhy: '', legacyUntil: 0, legacyRead: 0, html: 0, probe: true };
}

/** Has the test request been answered since the owner's decision? */
function isProven(all) {
  const allowed = parseTime(all.ACCESS_ALLOWED_AT);
  return allowed > 0 && parseTime(all.VERIFIED_AT) >= allowed;
}

/** @param unproven only the test request may be sent, and it is not this one
 *  @returns {{open: boolean, probe: boolean, state: string, why: string, until: number}} */
function gateView(gate, allowedUntil, now, unproven) {
  const stop = (state, why, until) => ({ open: false, probe: false, state: state, why: why, until: until || 0 });
  if (gate.refusedAt && gate.refusedAt > allowedUntil) return stop('refused', gate.why);
  if (!gate.legacyRead) return stop('unverified', 'the record of earlier refusals has not been read yet');
  if (gate.legacyAt && gate.legacyAt > allowedUntil) return stop('refused', gate.legacyWhy);
  if (!allowedUntil) return stop('not_authorised', 'the owner has not allowed requests to this source yet');
  if (unproven) return stop('not_authorised', 'the owner\'s test request (verifyOneTheatre) has not been answered yet');
  if (now < gate.legacyUntil) return stop('rate_limited', gate.legacyWhy, gate.legacyUntil);
  if (now < gate.until) return stop(gate.circuit ? 'unavailable' : 'rate_limited', gate.why, gate.until);
  return { open: true, probe: !!(gate.probe || gate.streak), state: 'ok', why: '', until: 0 };
}

const BLOCK_TITLES = ['access denied', 'access to this page has been denied', 'attention required! | cloudflare', 'just a moment',
  'pardon our interruption', 'robot or human', 'are you a robot', 'security check', 'human verification', 'verify you are human',
  'verifying you are human', 'captcha', '403 forbidden', 'forbidden', 'request unsuccessful', 'you have been blocked'];
const BLOCK_MARKS = ['_cf_chl_opt', 'px-captcha', 'captcha-delivery.com', 'incapsula incident id', 'errors.edgesuite.net', 'sec-cp-challenge', 'sec-if-cpt-container'];

function blockPage(body) {
  const page = text(body).slice(0, 100000).toLowerCase();
  if (page.charAt(0) === '<') {
    const m = /<title[^>]*>([\s\S]*?)<\/title>/.exec(page), title = m ? words(m[1]) : '';
    return BLOCK_TITLES.find(t => title.indexOf(t) === 0) || BLOCK_MARKS.find(x => page.indexOf(x) >= 0) || '';
  }
  if (page.length > 20000 || page.charAt(0) !== '{') return '';
  let d;
  try { d = JSON.parse(body); } catch (e) { return ''; }
  if (Array.isArray(d.ShowDetails)) return '';
  if (Object.keys(d).some(k => ['captcha', 'challenge', 'blockscript', 'sec-cp-challenge'].indexOf(k.toLowerCase()) >= 0)) return 'a bot check';
  const said = Object.keys(d).filter(k => ['message', 'error', 'title'].indexOf(k.toLowerCase()) >= 0).map(k => text(d[k]).toLowerCase());
  return said.some(s => /^(access denied|forbidden|captcha|you have been blocked|bot detected)/.test(s)) ? 'a block message' : '';
}

/** Milliseconds a Retry-After asks for: seconds or an HTTP date; 0 if none. */
function retryAfterMs(headers, now) {
  const key = Object.keys(headers || {}).find(k => k.toLowerCase() === 'retry-after');
  const v = key ? text(Array.isArray(headers[key]) ? headers[key][0] : headers[key]) : '';
  if (/^\d{1,10}$/.test(v)) return Math.min(+v * 1000, 365 * DAY);
  const at = v ? Date.parse(v) : NaN;
  return isNaN(at) ? 0 : Math.min(Math.max(0, at - now), 365 * DAY);
}

/** @param r {code, body, headers} or {error}
 *  @returns {{kind: 'ok'|'refused'|'wait'|'page'|'failed', why: string, retry: number}} */
function classify(r, now) {
  if (r.error) return { kind: 'failed', why: 'no answer (' + r.error + ')', retry: 0 };
  const retry = retryAfterMs(r.headers, now);
  if (r.code === 401 || r.code === 403 || r.code === 451) return { kind: 'refused', why: 'HTTP ' + r.code + ', refused by BookMyShow', retry: retry };
  const block = blockPage(r.body);
  if (block) return { kind: 'refused', why: 'HTTP ' + r.code + ', a block page (' + block + ')', retry: retry };
  if (r.code === 429) return { kind: 'wait', why: 'HTTP 429, too many requests', retry: retry };
  if (r.code === 503 && retry) return { kind: 'wait', why: 'HTTP 503 with a time to wait', retry: retry };
  if (r.code === 200 && text(r.body).charAt(0) === '<') return { kind: 'page', why: 'a web page instead of data', retry: 0 };
  if (r.code === 200) return { kind: 'ok', why: '', retry: 0 };
  return { kind: 'failed', why: 'HTTP ' + r.code, retry: retry };
}

/** 5, 10, 20, 40, 60 minutes, never less than asked, plus up to a fifth. */
function backoffMs(failures, retry, random, cfg, baseMin) {
  const base = Math.min(cfg.backoffCapMin, (baseMin || cfg.backoffBaseMin) * Math.pow(2, Math.max(0, failures - 1))) * MIN;
  return Math.max(base, retry || 0) + Math.floor(random * 0.2 * base);
}

/** Fold one answer into the gate. `r.kind` 'ok' here means valid data. */
function afterAnswer(gate, r, now, random, cfg) {
  if (r.kind === 'refused') {
    gate.refusedAt = now;
    gate.why = r.why;
    gate.probe = true;
    return;
  }
  if (r.kind === 'wait') {
    gate.strikes++;
    gate.circuit = 0;
    gate.until = Math.max(gate.until, now + backoffMs(gate.strikes, r.retry, random, cfg, cfg.rateLimitMin));
    gate.why = r.why;
    gate.probe = true;
    return;
  }
  if (r.kind === 'page' && ++gate.html >= 3) {
    // Asking on would be asking for the same page: taken as a refusal.
    gate.refusedAt = now;
    gate.why = 'web pages instead of data, again and again';
    gate.probe = true;
    return;
  }
  if (r.kind === 'failed' || r.kind === 'page') {
    gate.streak++;
    if (gate.streak >= cfg.circuitFailures) {
      gate.circuit = 1;
      gate.why = r.why + ', ' + gate.streak + ' times in a row';
      gate.until = now + backoffMs(gate.streak - cfg.circuitFailures + 1, r.retry, random, cfg);
      gate.probe = true;
    }
    return;
  }
  // A good answer ends every temporary count. A refusal is not temporary.
  Object.assign(gate, { strikes: 0, streak: 0, circuit: 0, until: 0, html: 0, okAt: now, probe: false });
  if (!gate.refusedAt) gate.why = '';
}

/** The older worker's shared record, read strictly: what cannot be understood
 *  is a stop, never a go. */
function readLegacyHold(doc, now) {
  if (!doc) return { at: 0, why: '', until: 0 };
  const bad = { at: now, why: 'the shared record of refusals cannot be read', until: 0 };
  if (typeof doc !== 'object') return bad;
  const reason = text(doc.reason);
  const refusal = /^HTTP /.test(reason) && !/^HTTP 429/.test(reason);
  if (doc.refused_at) { const at = parseTime(doc.refused_at); return at ? { at: at, why: reason || 'refused', until: 0 } : bad; }
  if (doc.open && refusal) { const at = parseTime(doc.last_429_at); return at ? { at: at, why: reason, until: 0 } : bad; }
  return { at: 0, why: reason, until: doc.open ? parseTime(doc.until) : 0 };
}

// ═══ 16_plan.js ═══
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

// ═══ 17_rooms.js ═══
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

// ═══ 20_mail.js ═══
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

// ═══ 30_google.js ═══
/** Everything that touches Google's services, in one place. */

function props() { return PropertiesService.getScriptProperties(); }

/** A value may hold 9 KB: longer ones are kept in numbered parts. */
const PART = 8000;
function unpack(all, key) {
  const n = Number(all[key + '#']) || 0;
  let s = n ? '' : all[key];
  for (let i = 0; i < n; i++) { if (all[key + '#' + i] === undefined) return null; s += all[key + '#' + i]; }
  if (s === undefined || s === null || s === '') return null;
  try { return JSON.parse(s); } catch (e) { return null; }
}
function pack(out, key, value, all) {
  // Characters outside ASCII take more than one byte: escaped, a part is
  // never longer in bytes than in characters.
  const s = JSON.stringify(value).replace(/[\u007f-\uffff]/g, c => '\\u' + ('000' + c.charCodeAt(0).toString(16)).slice(-4));
  const had = Number((all || {})[key + '#']) || 0;
  const n = s.length > PART ? Math.ceil(s.length / PART) : 0;
  if (n) { out[key] = ''; out[key + '#'] = String(n); for (let i = 0; i < n; i++) out[key + '#' + i] = s.slice(i * PART, (i + 1) * PART); }
  else { out[key] = s; if (had) out[key + '#'] = '0'; }
}

function sha256(s) {
  return Utilities.computeDigest(Utilities.DigestAlgorithm.SHA_256, s, Utilities.Charset.UTF_8).map(b => ('0' + (b & 255).toString(16)).slice(-2)).join('');
}
function hmacHex(s, key) {
  return Utilities.computeHmacSha256Signature(s, key, Utilities.Charset.UTF_8).map(b => ('0' + (b & 255).toString(16)).slice(-2)).join('');
}

/** Counts every request the engine makes, whatever it is for. */
const METER = { fetches: 0, mails: 0, startedAt: 0, waited: 0 };

function request(url, options) {
  return requestAll([Object.assign({ url: url }, options || {})])[0];
}
/** @returns {Array<{code, body, headers}|{error}>} in the order asked. */
function requestAll(list) {
  const cfg = CONTEXT.cfg || DEFAULTS;
  const wanted = list.map(r => Object.assign({ muteHttpExceptions: true, followRedirects: false }, CONTEXT.noTimeout ? {} : { timeoutSeconds: cfg.fetchTimeoutSec }, r));
  METER.fetches += list.length;
  const read = r => ({ code: r.getResponseCode(), body: r.getContentText(), headers: r.getAllHeaders() });
  try {
    if (wanted.length === 1) { const o = Object.assign({}, wanted[0]); delete o.url; return [read(UrlFetchApp.fetch(wanted[0].url, o))]; }
    return UrlFetchApp.fetchAll(wanted).map(read);
  } catch (e) {
    // One address without an answer makes fetchAll fail as a whole; which one
    // it was is not said. Each is asked by itself the next time.
    const why = /time|deadline/i.test(String(e && e.message)) ? 'timed out' : 'not reachable';
    return list.map(() => ({ error: why }));
  }
}

const CONTEXT = { cfg: null, noTimeout: false };

function log(message) { console.log(message); }

/** The owner's own address, for warnings about the engine itself. */
function ownerAddress(all) {
  const set = text(all.ALERT_EMAIL);
  if (RE.email.test(set)) return set;
  try { return Session.getEffectiveUser().getEmail(); } catch (e) { return ''; }
}
function mailLeft() { try { return MailApp.getRemainingDailyQuota(); } catch (e) { return 0; } }
function sendMail(to, mail) {
  if (!RE.email.test(text(to))) throw new Error('not one address');
  MailApp.sendEmail({ to: to, subject: mail.subject, body: mail.text, htmlBody: mail.html, name: SENDER_NAME });
  METER.mails++;
}

// ═══ 31_firestore.js ═══
/** Firestore over REST, with the engine's own service account. */

const FS_BASE = 'https://firestore.googleapis.com/v1/';
const SCOPES = 'https://www.googleapis.com/auth/datastore https://www.googleapis.com/auth/identitytoolkit';
/** Lists of pairs are stored as lists of maps (config/firestore.py). */
const PAIRS = { variants: ['code', 'label'], time_links: ['label', 'url'] };

function FsError(message, status, reason) {
  this.name = 'FsError'; this.message = message; this.status = status || 0; this.reason = reason || '';
  this.conflict = reason === 'ABORTED' || reason === 'FAILED_PRECONDITION' || reason === 'ALREADY_EXISTS';
}
FsError.prototype = Object.create(Error.prototype);

function encodeValue(v, field) {
  if (v === null || v === undefined) return { nullValue: null };
  if (typeof v === 'boolean') return { booleanValue: v };
  if (typeof v === 'number') return Number.isInteger(v) ? { integerValue: String(v) } : { doubleValue: v };
  if (typeof v === 'string') return { stringValue: v };
  if (Array.isArray(v)) {
    const p = PAIRS[field];
    if (p && v.length && v.every(x => Array.isArray(x) && x.length === 2)) return { arrayValue: { values: v.map(x => encodeValue({ [p[0]]: x[0], [p[1]]: x[1] })) } };
    return { arrayValue: { values: v.map(x => encodeValue(x)) } };
  }
  return { mapValue: { fields: encodeFields(v) } };
}
function encodeFields(o) {
  const out = {};
  Object.keys(o).forEach(k => { if (o[k] !== undefined) out[k] = encodeValue(o[k], k); });
  return out;
}
function decodeValue(v, field) {
  if (!v || 'nullValue' in v) return null;
  if ('booleanValue' in v) return v.booleanValue;
  if ('integerValue' in v) return Number(v.integerValue);
  if ('doubleValue' in v) return Number(v.doubleValue);
  if ('stringValue' in v) return v.stringValue;
  if ('timestampValue' in v) return v.timestampValue;
  if ('arrayValue' in v) {
    const p = PAIRS[field];
    return (v.arrayValue.values || []).map(x => { const d = decodeValue(x); return p && d && typeof d === 'object' && !Array.isArray(d) ? [d[p[0]], d[p[1]]] : d; });
  }
  if ('mapValue' in v) return decodeFields(v.mapValue.fields);
  return null;
}
function decodeFields(f) { const o = {}; Object.keys(f || {}).forEach(k => { o[k] = decodeValue(f[k], k); }); return o; }

/** The key as Google gives it (JSON), in the script property FIREBASE_KEY. */
function firebaseKey(all) {
  let k;
  try { k = JSON.parse(all.FIREBASE_KEY || ''); } catch (e) { throw new FsError('FIREBASE_KEY is not the key file\'s text', 0, 'CONFIG'); }
  if (!k || !k.client_email || !k.private_key || !k.project_id) throw new FsError('FIREBASE_KEY is not a service account key', 0, 'CONFIG');
  return k;
}
function b64(s) { return Utilities.base64EncodeWebSafe(s).replace(/=+$/, ''); }

function accessToken(key, fresh) {
  const cache = CacheService.getScriptCache(), name = 'token:' + tinyHash(key.client_email + key.private_key_id);
  const kept = fresh ? null : cache.get(name);
  if (kept) return kept;
  const now = Math.floor(Date.now() / 1000);
  const claim = b64(JSON.stringify({ alg: 'RS256', typ: 'JWT' })) + '.' + b64(JSON.stringify({ iss: key.client_email, scope: SCOPES, aud: 'https://oauth2.googleapis.com/token', iat: now, exp: now + 3600 }));
  const r = request('https://oauth2.googleapis.com/token', {
    method: 'post', payload: { grant_type: 'urn:ietf:params:oauth:grant-type:jwt-bearer', assertion: claim + '.' + b64(Utilities.computeRsaSha256Signature(claim, key.private_key)) },
  });
  let token = '';
  try { token = JSON.parse(r.body || '{}').access_token || ''; } catch (e) { token = ''; }
  if (!token) throw new FsError('Google gave no access (' + (r.error || 'HTTP ' + r.code) + ')', r.code || 0, r.code === 400 || r.code === 401 ? 'UNAUTHENTICATED' : 'UNAVAILABLE');
  cache.put(name, token, 3000);
  return token;
}

/** A small client: `db.txn` reads documents and commits writes as one.
 *  @param readOnly nothing but plain reads: anything else is refused here,
 *         before a request is sent (checkSetup) */
function openStore(all, readOnly) {
  const key = firebaseKey(all);
  const root = 'projects/' + key.project_id + '/databases/(default)/documents';
  const local = /^http:\/\/(?:127\.0\.0\.1|localhost):\d+\/v1\/$/.test(text(all.FIRESTORE_EMULATOR));
  const base = (local ? all.FIRESTORE_EMULATOR : FS_BASE) + root;
  let token = '';
  const call = (method, suffix, body) => {
    if (readOnly && !(suffix === ':runQuery' || (suffix === ':batchGet' && !body.newTransaction))) throw new FsError('opened for reading only', 0, 'READ_ONLY');
    for (let attempt = 1; ; attempt++) {
      token = token || (local ? 'owner' : accessToken(key));
      const r = request(base + suffix, { method: method, contentType: 'application/json', headers: { Authorization: 'Bearer ' + token }, payload: body === undefined ? undefined : JSON.stringify(body) });
      let data = null;
      try { data = r.body ? JSON.parse(r.body) : null; } catch (e) { data = null; }
      if (!r.error && r.code < 300) return data;
      const err = (Array.isArray(data) ? data[0] && data[0].error : data && data.error) || {};
      if (r.code === 404 && method === 'get') return null;
      if (r.code === 401 && attempt === 1 && !local) { token = accessToken(key, true); continue; }
      throw new FsError('Firestore: ' + (r.error || 'HTTP ' + r.code + ' ' + (err.status || '')), r.code || 0, err.status || (r.error ? 'UNAVAILABLE' : ''));
    }
  };
  const name = (c, id) => root + '/' + c + '/' + id;
  const encodeWrite = w => {
    if (w.del) return { delete: name(w.c, w.id) };
    const out = { update: { name: name(w.c, w.id), fields: encodeFields(w.fields) } };
    if (w.mask) out.updateMask = { fieldPaths: w.mask };
    if (w.create) out.currentDocument = { exists: false };
    if (w.exists) out.currentDocument = { exists: true };
    return out;
  };
  const read = (refs, options) => {
    const rows = call('post', ':batchGet', Object.assign({ documents: refs.map(r => name(r[0], r[1])) }, options || {})) || [];
    const got = { transaction: '' };
    rows.forEach(r => { if (r.transaction) got.transaction = r.transaction; if (r.found) got[r.found.name.slice(root.length + 1)] = decodeFields(r.found.fields); });
    return got;
  };
  const db = {
    project: key.project_id,
    getMany: refs => read(refs),
    /** filters: [[field, op, value]]; a value {ts: '…'} is a timestamp. */
    query: (collection, filters, limit) => {
      const fs = (filters || []).map(f => ({ fieldFilter: { field: { fieldPath: f[0] }, op: f[1], value: f[2] && f[2].ts ? { timestampValue: f[2].ts } : encodeValue(f[2]) } }));
      const q = { from: [{ collectionId: collection }] };
      if (fs.length) q.where = fs.length === 1 ? fs[0] : { compositeFilter: { op: 'AND', filters: fs } };
      if (limit) q.limit = limit;
      const out = {};
      (call('post', ':runQuery', { structuredQuery: q }) || []).forEach(r => { if (r.document) out[r.document.name.split('/').pop()] = decodeFields(r.document.fields); });
      return out;
    },
    commit: writes => { if (writes.length) call('post', ':commit', { writes: writes.map(encodeWrite) }); },
    /** decide(docs) returns the writes, or null to write nothing. A change
     *  made meanwhile by anyone makes the commit fail, and it is decided again. */
    txn: (refs, decide) => {
      for (let attempt = 1; ; attempt++) {
        const docs = read(refs, { newTransaction: { readWrite: {} } }), t = docs.transaction;
        const writes = decide(docs);
        if (!writes || !writes.length) { try { call('post', ':rollback', { transaction: t }); } catch (e) { /* it ends by itself */ } return false; }
        try { call('post', ':commit', { transaction: t, writes: writes.map(encodeWrite) }); return true; }
        catch (e) { if (!e.conflict || attempt >= 3) throw e; Utilities.sleep(150 * attempt); }
      }
    },
    /** Who owns these monitors, as Firebase Authentication says. */
    identities: uids => {
      const r = request('https://identitytoolkit.googleapis.com/v1/projects/' + key.project_id + '/accounts:lookup', {
        method: 'post', contentType: 'application/json', headers: { Authorization: 'Bearer ' + accessToken(key) }, payload: JSON.stringify({ localId: uids }),
      });
      if (r.error || r.code !== 200) throw new FsError('accounts: ' + (r.error || 'HTTP ' + r.code), r.code || 0, 'IDENTITY');
      const out = {};
      (JSON.parse(r.body).users || []).forEach(u => {
        let claims = {};
        try { claims = JSON.parse(u.customAttributes || '{}'); } catch (e) { claims = {}; }
        out[u.localId] = { e: text(u.email), v: u.emailVerified === true, d: u.disabled === true, a: claims.admin === true };
      });
      return out;
    },
  };
  return db;
}

// ═══ 40_engine.js ═══
/** One run of the engine: read what is wanted, ask what is due, record what
 *  changed, send what is owed. Everything that must survive a crash is in
 *  Firestore before the next step relies on it. */

const C = { monitors: 'monitors', states: 'monitor_state', history: 'history', rev: 'config_rev', venues: 'engine_venues', events: 'engine_events',
  outbox: 'engine_outbox', status: 'engine_status', catalogue: 'engine_catalogue', runtime: 'engine_runtime' };

/** @param opts {wake?: boolean, monitorId?: string} */
function runEngine(opts) {
  opts = opts || {};
  const lock = LockService.getScriptLock();
  // A run that is under way does this one's work: nothing is asked twice.
  if (!lock.tryLock(opts.wake ? 20000 : 300)) return { status: 'busy' };
  const started = Date.now();
  Object.assign(METER, { fetches: 0, mails: 0, startedAt: started });
  let E = null;
  try {
    E = loadEngine(opts, started);
    if (mayRest(E)) E.rest = true;
    else {
      props().setProperty('run', String(started));
      work(E);
    }
  } catch (e) {
    log('run failed: ' + (e && e.message));
    if (!E) throw e;
    // Nothing below a failed run may read as a healthy one.
    if (E.mode === 'ok') E.mode = 'error';
    E.error = E.error || text(e && e.message);
  } finally {
    try { if (E) finishRun(E); } finally { lock.releaseLock(); }
  }
  return { status: E.mode, checked: E.checked, valid: E.valid, active: E.plan ? E.plan.mons.length : 0 };
}

function loadEngine(opts, now) {
  const all = props().getProperties();
  const cfg = mergeConfig(all.CONFIG);
  CONTEXT.cfg = cfg;
  CONTEXT.noTimeout = all.NO_TIMEOUT_OPTION === '1';
  const E = {
    opts: opts, now: now, all: all, cfg: cfg, db: null, mode: 'ok', error: '', checked: 0, valid: 0, sourceFetches: 0,
    gate: Object.assign(freshGate(), unpack(all, 'gate')), usage: unpack(all, 'usage') || [], plan: unpack(all, 'plan'),
    once: 0, groups: unpack(all, 'groups') || {}, tally: unpack(all, 'tally') || {}, journal: unpack(all, 'journal') || {},
    meta: Object.assign({ leaseUntil: 0, statusAt: 0, sweepAt: 0, guardAt: 0, crashed: 0, cost: {}, warn: {}, cat: {}, venues: {}, mailAt: 0, offlineSince: 0, lastOk: 0, lastCheck: 0 }, unpack(all, 'meta')),
    allowedUntil: Math.min(parseTime(all.ACCESS_ALLOWED_AT), now), unproven: !isProven(all), memory: {}, live: {}, quota: null, changed: false,
  };
  const before = Number(all.run) || 0;
  if (before) {
    // The last run never reached its end: whatever it was sending is looked
    // at again, and the source is first asked one thing.
    E.meta.crashed++;
    E.meta.sweepAt = 0;
    E.gate.probe = true;
  }
  return E;
}

/** Is there nothing at all to do in this minute? The trigger comes every
 *  minute, and that is most of a day's runtime: a run that would only look
 *  around ends here, without calling Firestore. The settings are still read
 *  before every request; between requests, and for the heartbeat, every three
 *  minutes, or every two while nothing is watched and a new monitor may come. */
function mayRest(E) {
  const m = E.meta, p = E.plan, fresh = (p && p.mons.length ? LOOK_EVERY : 2) * MIN - 15000;
  if (E.opts.wake || E.all.desired !== 'RUNNING' || !p || E.gate.probe || m.offlineSince || m.failing || !(m.restUntil > E.now)) return false;
  if (E.now - p.verifiedAt >= fresh || E.now - m.statusAt >= fresh) return false;
  if (Object.keys(E.journal).length || p.mons.some(x => E.now >= x.until) || (m.mailAt && m.mailAt <= E.now)) return false;
  return !catalogueWaits(E);
}

/** Until when nothing is due: for the next runs. */
function restUntil(E) {
  if (E.mode !== 'ok' || E.held || !E.active) return 0;
  return Object.keys(E.active).reduce((t, id) => { const r = E.groups[id] || {}; return Math.min(t, r.t ? Math.max(r.u || 0, dueAt(r.t, E.active[id].every)) : 0); }, E.now + HOUR);
}

function work(E) {
  if (E.all.desired !== 'RUNNING') { E.mode = 'stopped'; return; }
  const brake = hardStop(E.usage, E.now, E.cfg);
  if (brake) {
    E.mode = 'quota';
    E.error = 'the day\'s ' + brake + ' quota is used up';
    // What is left is for saying so, now and then.
    if (E.now - E.meta.statusAt < 10 * MIN) { E.quiet = true; return; }
  }
  E.db = openStore(E.all);
  if (brake) return;
  refreshPlan(E);
  const sinceVerified = E.plan ? E.now - E.plan.verifiedAt : Infinity;
  if (E.offline && sinceVerified > E.cfg.unverifiedGraceMin * MIN) {
    // Who is paused, whose monitor it is and what was refused cannot be
    // looked up: nothing is asked and nothing is sent until it can.
    E.mode = 'offline';
    return;
  }
  if (!E.offline) { flushJournal(E); expireMonitors(E); }
  planChecks(E);
  runChecks(E);
  saveResults(E);
  aside(E, () => sendOwed(E), 1);
  if (!E.offline) {
    // The catalogue never stands in the way of a check, a mail or the status.
    try { aside(E, () => catalogueStep(E), 0); } catch (e) { log('the catalogue goes on later (' + (e && e.message) + ')'); }
  }
}

/** Work that is not part of every check: its time and its requests are used,
 *  but are not taken for what a check costs. `usual`: the requests it makes in
 *  an ordinary run (the look for owed emails). */
function aside(E, go, usual) {
  const at = Date.now(), fetched = METER.fetches, source = E.sourceFetches;
  try { go(); } finally {
    if (METER.fetches - fetched > usual) { E.once += (Date.now() - at) / 1000; E.onceFetches = (E.onceFetches || 0) + METER.fetches - fetched - (E.sourceFetches - source); }
  }
}

function elapsed(E) { return (Date.now() - E.now) / 1000; }

// ── What is wanted ────────────────────────────────────────────────────────
function refreshPlan(E) {
  const p = E.plan;
  try {
    let changed = !p || E.opts.wake || E.now - p.at >= E.cfg.planMaxAgeMin * MIN;
    // The revision is read before the monitors: a change saved in between
    // then has a later revision and is seen at the next look.
    const mark = p ? p.mark : '2000-01-01T00:00:00Z';
    const revs = E.db.query(C.rev, [['at', 'GREATER_THAN', { ts: mark }]], 50);
    const times = Object.keys(revs).map(k => text(revs[k].at)).concat([mark]).sort();
    if (Object.keys(revs).length) changed = true;
    if (changed) aside(E, () => loadPlan(E, times[times.length - 1]), 0);
    E.plan.verifiedAt = E.now;
    E.offline = false;
    E.meta.offlineSince = 0;
  } catch (e) {
    if (!(e instanceof FsError)) throw e;
    E.offline = true;
    E.error = e.message;
    E.meta.offlineSince = E.meta.offlineSince || E.now;
    log('Firestore could not be read (' + e.message + ')');
    if (e.reason === 'CONFIG' || e.reason === 'UNAUTHENTICATED') warn(E, 'config', 'The engine cannot read its settings', 'Firestore refused the engine\'s key (' + e.message + '). No ticket is checked until this is put right. See docs/v3/SETUP.md, "Service account".');
    if (!E.plan) throw e;
  }
}

function loadPlan(E, mark) {
  const old = E.plan || { mons: [], ids: {}, reg: {} };
  const docs = E.db.query(C.monitors, [['engine', 'EQUAL', 'v3'], ['status', 'EQUAL', 'ACTIVE']], 300);
  const shared = E.db.getMany([['worker_runtime', 'bookmyshow_cooldown'], [C.runtime, 'gate']]);
  const hold = readLegacyHold(shared['worker_runtime/bookmyshow_cooldown'], E.now);
  Object.assign(E.gate, { legacyAt: hold.at, legacyWhy: hold.why, legacyUntil: hold.until, legacyRead: E.now });
  const kept = shared[C.runtime + '/gate'];
  if (kept && parseTime(kept.refused_at) > E.gate.refusedAt) { E.gate.refusedAt = parseTime(kept.refused_at); E.gate.why = text(kept.why); }
  const reg = mergeRegistry(BUILTIN_VENUES, E.db.query(C.venues, [], 100));
  const ids = old.ids, uids = Array.from(new Set(Object.keys(docs).map(k => text(docs[k].owner_uid)).filter(Boolean)));
  const stale = uids.filter(u => !ids[u] || E.now - ids[u].at > E.cfg.identityHours * HOUR);
  if (stale.length) {
    try {
      const got = E.db.identities(stale);
      stale.forEach(u => { ids[u] = Object.assign(got[u] || { gone: true }, { at: E.now, ok: E.now }); });
    } catch (e) {
      // Kept for a day at most; an owner never seen before waits.
      log('owners could not be looked up (' + e.message + ')');
      stale.forEach(u => { if (ids[u] && E.now - ids[u].ok > E.cfg.identityGraceHours * HOUR) delete ids[u]; });
    }
  }
  Object.keys(ids).forEach(u => { if (uids.indexOf(u) < 0) delete ids[u]; });
  const mons = [], rejected = {};
  Object.keys(docs).sort().forEach(id => {
    const who = ids[text(docs[id].owner_uid)];
    const r = compileMonitor(id, docs[id], reg, who && !who.gone ? who : null, E.now);
    if (r.mon) mons.push(r.mon);
    else { rejected[id] = who || !text(docs[id].owner_uid) ? r.reject : 'its owner could not be looked up yet'; E.live[id] = { owner: text(docs[id].owner_uid) }; }
  });
  const was = JSON.stringify(old.mons.map(m => [m.id, m.watch]));
  if (was !== JSON.stringify(mons.map(m => [m.id, m.watch]))) Object.keys(E.groups).forEach(g => { delete E.groups[g].h; });
  const askedBefore = {};
  old.mons.forEach(m => { askedBefore[m.id] = m.asked; });
  E.plan = { at: E.now, verifiedAt: E.now, mark: mark, mons: mons, ids: ids, reg: reg, rejected: rejected, told: old.told || {} };
  // "Check now", asked on the website, reaches the engine this way when the
  // direct call does not.
  mons.forEach(m => { if (m.asked && m.asked !== askedBefore[m.id] && E.now - m.asked < 30 * MIN) E.force = (E.force || []).concat(m.id); });
  tellRejected(E);
}

/** A monitor the engine leaves out says why, on its own card. */
function tellRejected(E) {
  const p = E.plan, writes = [];
  Object.keys(p.rejected).forEach(id => {
    if (p.told[id] === p.rejected[id] || !(E.live[id] || {}).owner) return;
    writes.push({ c: C.states, id: id, mask: ['owner_uid', 'last_error', 'last_error_kind', 'consecutive_errors', 'engine'], fields: {
      owner_uid: E.live[id].owner, last_error: 'Not monitored: ' + p.rejected[id] + '.', last_error_kind: 'ERROR', consecutive_errors: 1, engine: { state: 'rejected', reason: p.rejected[id] } } });
    p.told[id] = p.rejected[id];
  });
  Object.keys(p.told).forEach(id => { if (!p.rejected[id]) delete p.told[id]; });
  if (writes.length) E.db.commit(writes);
}

function expireMonitors(E) {
  E.plan.mons.filter(m => E.now >= m.until).forEach(m => {
    try {
      E.db.txn([[C.monitors, m.id]], docs => {
        const d = docs[C.monitors + '/' + m.id];
        if (!d || d.status !== 'ACTIVE' || parseTime(d.monitor_until) > E.now) return null;
        return [
          { c: C.monitors, id: m.id, exists: true, mask: ['status', 'stopped_at', 'stopped_reason'], fields: { status: 'EXPIRED', stopped_at: istIso(E.now), stopped_reason: 'Reached the end time you set.' } },
          historyWrite(m, 'EXPIRED', 'Monitoring expired — reached the end time you set.', E.now, 'expired-' + m.id + '-' + m.until),
        ];
      });
    } catch (e) { log('a monitor could not be marked expired (' + e.message + ')'); }
  });
  E.plan.mons = E.plan.mons.filter(m => E.now < m.until);
}

function historyWrite(mon, kind, message, at, seed, url, what) {
  const stamp = istIso(at).replace(/[-:]/g, '').slice(0, 15);
  return { c: C.history, id: stamp + '-' + mon.id.slice(0, 8) + '-' + tinyHash(seed).slice(0, 6), fields: {
    owner_uid: mon.owner, monitor_id: mon.id, kind: kind, message: message, movie: mon.title, language: mon.lang, poster_url: mon.poster,
    targets: what ? [what] : mon.targets.map(t => t.name + ' · ' + t.fmt), at: istIso(at), booking_url: url || '' } };
}

// ── What is due ───────────────────────────────────────────────────────────
function planChecks(E) {
  const mons = E.plan.mons, byId = {};
  mons.forEach(m => { byId[m.id] = m; });
  E.byId = byId;
  const known = (id, gid) => ((E.groups[gid] || {}).k || {})[id];
  const groups = E.active = buildGroups(mons, E.now, known, E.cfg);
  Object.keys(E.groups).forEach(id => { if (!groups[id] && E.now - (E.groups[id].t || 0) > 2 * HOUR) delete E.groups[id]; });
  const pace = E.meta.pace = E.meta.pace || { cost: {}, floor: null }, cost = costNow(pace.cost, E.meta.cost);
  const rounds = E.all.CATALOGUE === 'ON' ? E.cfg.catalogueSlots.length * Object.keys(E.plan.reg).length * E.cfg.catalogueDays / 24 : 0;      // venue-days an hour
  Object.assign(cost, { start: E.cfg.startupSec, more: 60 * (pace.extra || 0), moreFetches: rounds * 1.2 });
  E.quota = planQuota(groups, E.usage, E.now, cost, (g, at) => g.mons.some(id => isHigh(byId[id], g.date, known(id, g.id), at, E.cfg)), E.cfg, pace.floor);
  pace.floor = Object.keys(groups).length ? E.quota.floor : null;
  const wanted = {};
  if (E.opts.monitorId) wanted[E.opts.monitorId] = true;
  (E.force || []).forEach(id => { wanted[id] = true; });
  const due = [];
  Object.keys(groups).forEach(id => {
    const g = groups[id], rec = E.groups[id] || (E.groups[id] = { t: 0, ok: 0, f: 0, u: 0 });
    rec.b = rec.b || E.now;
    g.every = effectiveInterval(g, E.quota.floor, E.cfg);
    g.want = wantedInterval(g, E.cfg);
    g.forced = g.mons.some(m => wanted[m]);
    if (rec.u > E.now && !g.forced) return;
    if (g.forced || isDue(rec.t, g.every, E.now)) due.push(g);
  });
  // One of the same interval that is at least halfway there goes along, once:
  // from then on both are due in the same minute, and one run does for two.
  if (due.length && E.quota.reason !== 'requests') {
    const paces = due.map(g => g.every);
    Object.keys(groups).forEach(id => {
      const g = groups[id], rec = E.groups[id];
      if (due.indexOf(g) < 0 && g.every > 1 && paces.indexOf(g.every) >= 0 && !(rec.u > E.now) && E.now - rec.t >= g.every * MIN / 2) due.push(g);
    });
  }
  const late = g => (E.now - E.groups[g.id].t) / (g.every * MIN);
  due.sort((a, b) => (b.forced - a.forced) || (b.high - a.high) || (late(b) - late(a)));
  E.due = due;
}

/** Only the holder of the lease asks and sends. A second copy of the engine
 *  (another script, a test) stands by. */
function holdLease(E) {
  if (E.offline || E.meta.leaseUntil > E.now + 2 * MIN) return true;
  let mine = false;
  E.db.txn([[C.runtime, 'lease']], docs => { mine = leaseIsMine(E, docs); return mine ? [leaseWrite(E)] : null; });
  if (!mine) { E.mode = 'standby'; E.error = 'another copy of the engine is at work'; }
  return mine;
}
function leaseIsMine(E, docs) {
  const l = docs[C.runtime + '/lease'];
  return !l || l.holder === holderId(E) || parseTime(l.until) <= E.now;
}
function leaseWrite(E) {
  const until = E.now + E.cfg.leaseMin * MIN;
  E.meta.leaseUntil = until;
  return { c: C.runtime, id: 'lease', fields: { holder: holderId(E), until: istIso(until) } };
}
function holderId(E) { return 'script-' + tinyHash(ScriptApp.getScriptId()); }

/** Did the owner stop the engine, or take back the permission, while this run
 *  was under way? Looked at before every request and every email. */
function calledOff(E) {
  const all = props().getProperties();
  if (all.desired === 'RUNNING' && text(all.ACCESS_ALLOWED_AT) === text(E.all.ACCESS_ALLOWED_AT)) return false;
  if (all.desired !== 'RUNNING') E.mode = 'stopped';
  return true;
}

// ── Asking ────────────────────────────────────────────────────────────────
function runChecks(E) {
  E.answers = [];
  const cache = CacheService.getScriptCache();
  let view = gateView(E.gate, E.allowedUntil, E.now, E.unproven);
  if (!view.open && Object.keys(E.active).length) E.held = view;
  let queue = E.due.slice(0, E.cfg.maxGroupsPerTick);
  if (!queue.length) return;
  // Somebody asked within the last seconds: that answer serves this one too.
  queue = queue.filter(g => {
    const rec = E.groups[g.id];
    if (!g.forced || E.now - rec.ok >= E.cfg.freshSec * 1000) return true;
    const kept = cache.get('snap:' + g.id);
    if (!kept) return true;
    E.answers.push({ g: g, parsed: JSON.parse(kept), at: rec.ok, shared: true });
    return false;
  });
  if (!queue.length) return;
  if (!view.open) return;
  if (!holdLease(E)) return;
  while (queue.length && elapsed(E) < E.cfg.tickBudgetSec) {
    if (calledOff(E)) return;
    const solo = view.probe || E.groups[queue[0].id].n;
    const batch = solo ? [queue.shift()] : queue.splice(0, E.cfg.batchSize).filter(g => !E.groups[g.id].n || (queue.unshift(g), false));
    askSource(E, batch.map(g => ({ g: g, url: sourceUrl(g) })));
    view = gateView(E.gate, E.allowedUntil, Date.now(), E.unproven);
    if (!view.open) { E.held = view; break; }
  }
}

/** Ask for some venue-days at once and take in every answer. */
function askSource(E, batch) {
  if (!batch.length) return;
  const at = Date.now();
  E.sourceFetches += batch.length;
  const answers = requestAll(batch.map(b => ({ url: b.url, method: 'get' })));
  const read = batch.map((b, i) => {
    const r = classify(answers[i], at);
    let parsed = null, hash = '';
    if (r.kind === 'ok') {
      hash = tinyHash(answers[i].body);
      parsed = parseVenueDay(answers[i].body, b.g.date);
      if (parsed.kind === 'malformed') Object.assign(r, { kind: 'malformed', why: parsed.why });
    }
    return { g: b.g, r: r, parsed: parsed, hash: hash, at: at, catalogue: b.catalogue };
  });
  // The gravest answer has the last word on whether to ask again.
  const weight = { ok: 0, malformed: 1, failed: 2, page: 3, wait: 4, refused: 5 };
  read.sort((a, b) => weight[a.r.kind] - weight[b.r.kind]);
  let lost = false;
  read.forEach(x => {
    const rec = E.groups[x.g.id] || (E.groups[x.g.id] = { t: 0, ok: 0, f: 0, u: 0 });
    rec.t = E.now;
    if (x.r.kind !== 'malformed' && !(x.r.kind === 'failed' && answers.length > 1 && lost)) afterAnswer(E.gate, x.r, at, Math.random(), E.cfg);
    if (x.r.kind === 'failed' && answers.length > 1) { lost = true; rec.n = 1; }
    noteVenue(E, x);
    if (x.r.kind === 'ok') {
      Object.assign(rec, { ok: at, f: 0, u: 0, w: '', s: 'ok' });
      delete rec.n;
      E.valid++;
    } else if (x.r.kind !== 'refused' && x.r.kind !== 'wait') {
      rec.f++;
      rec.w = x.r.why;
      rec.s = x.r.kind === 'malformed' ? 'unreadable' : 'unavailable';
      E.meta.lastFail = { at: at, venue: x.g.venue, date: x.g.date, why: text(x.r.why).slice(0, 160) };
      // The first slip is tried again at the next minute, then less often.
      rec.u = E.now + (rec.f === 1 ? 50000 : backoffMs(rec.f - 1, x.r.retry, Math.random(), E.cfg));
      if (x.r.kind === 'malformed' && rec.f >= E.cfg.schemaWarnAfter) {
        warn(E, 'schema', 'BookMyShow\'s answer can no longer be read', 'The answer for ' + x.g.venue + ' on ' + dateLabel(x.g.date) + ' could not be read ' + rec.f + ' times in a row: ' + x.r.why + '. Nothing is reported as sold out because of it, but new tickets there would not be seen.');
      }
    }
    E.checked++;
    if (x.r.kind === 'refused') onRefused(E);
    E.answers.push(x);
  });
}

function onRefused(E) {
  E.changed = true;
  const fields = { refused_at: istIso(E.gate.refusedAt), why: E.gate.why, source: PROVIDER };
  try { if (!E.offline) E.db.commit([{ c: C.runtime, id: 'gate', fields: fields }]); } catch (e) { log('the refusal is kept in the script only (' + e.message + ')'); }
  props().setProperty('gate', JSON.stringify(E.gate));       // at once: a crash must not forget it
  warn(E, 'refused', 'BookMyShow refused: monitoring has stopped', 'BookMyShow refused the engine\'s request (' + E.gate.why + ') at ' + momentLabel(E.gate.refusedAt) + ' IST. Every request has stopped. It is not tried again by itself, and not from anywhere else. Your monitors are kept, and nothing is shown as sold out because of this.\n\nIf you decide that asking again is all right, see docs/v3/OPERATIONS.md, "After a refusal".');
}

/** What is known of each theatre, for the website's list. */
function noteVenue(E, x) {
  const v = E.meta.venues[x.g.venue] || (E.meta.venues[x.g.venue] = { ok: 0, t: 0, s: '' });
  v.t = x.at;
  if (x.r.kind === 'ok') { v.s = 'ok'; if (x.parsed.shows.length) v.ok = x.at; }      // an empty day proves nothing about the codes
  else v.s = x.r.kind === 'refused' ? 'refused' : 'unavailable';
}

// ═══ 41_results.js ═══
/** From answers to records, events and mail. */

function loadMemories(E, ids) {
  const cache = CacheService.getScriptCache();
  const kept = cache.getAll(ids.map(id => 'ms:' + id)) || {}, missing = [];
  ids.forEach(id => {
    if (E.memory[id]) return;
    const s = kept['ms:' + id];
    if (s) { try { E.memory[id] = JSON.parse(s); return; } catch (e) { /* read it from the store */ } }
    missing.push(id);
  });
  if (missing.length && !E.offline) {
    const docs = E.db.getMany(missing.map(id => [C.states, id]));
    missing.forEach(id => {
      const d = docs[C.states + '/' + id];
      let m = null;
      try { m = d && d.engine_memory ? JSON.parse(d.engine_memory) : null; } catch (e) { m = null; }
      E.memory[id] = m && m.v === 3 ? m : freshMemory('', d ? 1 : 0);
    });
  }
  ids.forEach(id => {
    const mon = E.byId[id], m = E.memory[id];
    if (!m) return;                                           // offline and not at hand: no memory, no alert
    if (m.watch !== mon.watch) E.memory[id] = Object.assign(freshMemory(mon.watch, m.watch ? m.resets + 1 : m.resets), { checks: m.checks, oks: m.oks });
    pruneMemory(E.memory[id], istDate(E.now));
  });
}

function saveResults(E) {
  const now = E.now, touched = {}, items = {};
  E.answers.forEach(x => { if (E.active[x.g.id] && !x.catalogue) E.active[x.g.id].mons.forEach(id => { touched[id] = true; }); });
  // A hold or a slower pace is news for every monitor, checked or not.
  const holdKey = E.held ? E.held.state + E.held.until : '';
  if (holdKey !== (E.meta.holdKey || '')) { E.meta.holdKey = holdKey; E.plan.mons.forEach(m => { touched[m.id] = true; }); }
  const paceKey = Object.keys(E.active).map(k => E.active[k].every).join();
  if (paceKey !== E.meta.paceKey) { E.meta.paceKey = paceKey; E.plan.mons.forEach(m => { touched[m.id] = true; }); }
  const ids = Object.keys(touched).filter(id => E.byId[id]);
  if (!ids.length) return;
  const cache = CacheService.getScriptCache();
  E.answers.forEach(x => {
    if (x.catalogue || !E.active[x.g.id]) return;
    const g = E.active[x.g.id], rec = E.groups[g.id], good = !!x.parsed && x.parsed.kind !== 'malformed';
    g.mons.forEach(id => {
      const t = E.tally[id] || (E.tally[id] = [0, 0, 0]);
      if (!x.shared) t[0]++;
      if (good) { if (!x.shared) t[1]++; t[2] = Math.max(t[2], x.at); }
    });
    if (!good) return;
    if (!x.shared) {
      x.same = rec.h === x.hash && !rec.a && !g.forced;
      delete rec.h;                                           // known again once what it said is stored
      const s = JSON.stringify(x.parsed);
      if (s.length < 95000) { try { cache.put('snap:' + g.id, s, 1800); } catch (e) { /* only a convenience */ } }
    }
  });
  loadMemories(E, ids);
  E.answers.forEach(x => {
    if (x.catalogue || !x.parsed || x.parsed.kind === 'malformed' || x.same || !E.active[x.g.id]) return;
    const g = E.active[x.g.id], rec = E.groups[g.id];
    let attention = false;
    rec.k = {};
    g.mons.forEach(id => {
      const mon = E.byId[id], ms = E.memory[id];
      if (!ms) { attention = true; return; }
      let out;
      try { out = applyAnswer(mon, ms, { id: g.id, venue: g.venue }, x.parsed, now, E.cfg); }
      catch (e) { giveUpOn(E, id, e); attention = true; return; }
      attention = attention || out.attention;
      rec.k[id] = Array.from(new Set(Object.keys(ms.shows).filter(k => ms.shows[k].gid === g.id && !ms.shows[k].gone).map(k => ms.shows[k].t))).sort();
      if (out.items.length) { const by = items[id] || (items[id] = {}); by[g.venue] = (by[g.venue] || []).concat(out.items); }
    });
    rec.a = attention ? 1 : 0;
    const bad = x.parsed.problems.length + x.parsed.shows.reduce((n, s) => n + s.problems.length, 0);
    rec.p = bad;
  });

  // Seen when the answer came, not when the run began.
  const seen = E.answers.reduce((m, x) => Math.max(m, x.at || 0), now);
  const events = {};
  Object.keys(items).forEach(id => {
    const mon = E.byId[id], ms = E.memory[id];
    try { Object.keys(items[id]).forEach(venue => {
      const eid = sha256(eventSeed(mon, ms, items[id][venue])).slice(0, 40);
      events[eid] = { mon: mon, alert: buildAlert(mon, venue, items[id][venue], seen), still: items[id][venue].every(i => i.type === 'still') };
      ms.alertAt = now;
    }); } catch (e) { giveUpOn(E, id, e); }
  });
  const writes = {};
  ids.forEach(id => {
    const ms = E.memory[id], t = E.tally[id];
    if (!ms || ms.drop) return;
    const doc = stateDoc(E, E.byId[id], ms, t);
    const said = Object.keys(doc.targets).map(k => [k, doc.targets[k].availability, doc.targets[k].time_labels]);
    const sig = tinyHash(JSON.stringify([said, doc.last_error, doc.held, doc.held_until, doc.engine.effective_minutes, doc.engine.reason, doc.engine.high_priority, doc.engine.state]));
    const every = Math.max(E.cfg.stateEveryMin, Math.ceil(E.plan.mons.length / 6)) * MIN;
    if (items[id] || ms.sig !== sig || now - ms.saved >= every) { ms.sig = sig; writes[id] = true; }
  });
  // As often as something changes, or every ten minutes: not once a check.
  aside(E, () => commitResults(E, writes, events), 0);
  E.answers.forEach(x => {
    if (x.catalogue || x.shared || !x.hash || !E.active[x.g.id] || !x.parsed || x.parsed.kind === 'malformed') return;
    if (E.active[x.g.id].mons.every(id => E.memory[id] && !E.memory[id].drop)) E.groups[x.g.id].h = x.hash;
  });
  const put = {};
  ids.forEach(id => { if (E.memory[id] && !E.memory[id].drop) put['ms:' + id] = JSON.stringify(E.memory[id]); });
  try { cache.putAll(put, 21600); } catch (e) { cache.removeAll(Object.keys(put)); log('the working copies could not be kept; they are read again'); }
}

/** One monitor failed in this run; the others go on. Its working copy is thrown
 *  away: the next check starts from what is stored and finds the same change,
 *  with the same event id. */
function giveUpOn(E, id, e) {
  const why = text(e && e.message);
  log('a monitor could not be brought up to date (' + why + ')');
  E.failed = why || 'unknown';
  E.memory[id].drop = true;
  CacheService.getScriptCache().remove('ms:' + id);
  Object.keys(E.active || {}).forEach(g => { if (E.active[g].mons.indexOf(id) >= 0 && E.groups[g]) delete E.groups[g].h; });
}

/** The record the website already knows (monitor/state.py, MonitorState),
 *  with the engine's own part beside it. */
function stateDoc(E, mon, ms, tally) {
  const t = tally || [0, 0, 0], now = E.now;
  const lastOk = Math.max(ms.lastOk, t[2]);
  const mine = Object.keys(E.active).map(k => E.active[k]).filter(g => g.mons.indexOf(mon.id) >= 0);
  const every = mine.reduce((m, g) => Math.min(m, g.every), 60), want = mine.reduce((m, g) => Math.min(m, g.want), 60);
  const targets = {};
  mon.targets.forEach(target => {
    const s = targetSummary(ms, target), old = (ms.tv = ms.tv || {})[target.key] || {};
    // "Cannot tell" keeps the last real answer, with the time it was seen.
    const a = s.availability === 'UNKNOWN' && old.a ? old.a : s.availability;
    if (old.a !== a) { old.a = a; old.since = now; }
    if (s.availability !== 'UNKNOWN') old.seen = Math.max(old.seen || 0, lastOk);
    ms.tv[target.key] = old;
    const label = p => (new Set(s.times.map(x => x[0])).size > 1 ? dateLabel(p[0]).replace(/^\w+, (.*) \d{4}$/, '$1') + ' · ' : '') + timeLabel(p[1]);
    const dates = Array.from(new Set(s.times.map(p => p[0])));
    const alerted = a === 'AVAILABLE' && ms.alertAt;
    targets[target.key] = {
      availability: a, since: istIso(old.since), seen_at: istIso(old.seen || 0), showtime_keys: s.keys.slice(0, 60),
      time_labels: s.times.map(label).slice(0, 60), time_links: s.times.slice(0, 60).map(p => [label(p), bookingUrl(target, p[0])]),
      date_code: dates[0] || '', date_codes: dates, booking_url: bookingUrl(target, dates[0] || mine.map(g => g.date).sort()[0] || istDate(now)),
      notified_availability: alerted ? 'AVAILABLE' : 'UNKNOWN', notified_at: alerted ? istIso(ms.alertAt) : null,
      notified_showtime_keys: [], new_showtime_notice_at: null,
    };
  });
  // What is wrong now, at any of its theatres: one that answers does not
  // hide another that does not.
  const wrong = mine.filter(g => (E.groups[g.id] || {}).f > 0).sort((a, b) => E.groups[b.id].f - E.groups[a.id].f)[0];
  const errors = wrong ? E.groups[wrong.id].f : 0;
  const doc = {
    owner_uid: mon.owner, last_check_at: istIso(Math.max(ms.lastTry, t[0] ? now : 0)), last_success_at: istIso(lastOk),
    check_count: ms.checks + t[0], success_count: ms.oks + t[1], consecutive_errors: errors,
    last_error: wrong ? wrong.venue + ', ' + dateLabel(wrong.date) + ': ' + E.groups[wrong.id].w + '. This is not a "no tickets" answer.' : '', last_error_kind: wrong ? 'ERROR' : '',
    last_email_error: ms.mailError || '', targets: targets,
    engine: {
      version: ENGINE_VERSION, state: mine.length ? 'watching' : 'waiting', wanted_minutes: want, effective_minutes: every, chosen_minutes: mon.base,
      high_priority: mine.some(g => g.high), reason: every > want ? (E.quota.reason === 'requests' ? 'daily request budget' : 'daily runtime budget') : '',
      groups: mine.map(g => g.id), unsupported: mon.missing, mail: ms.mail || null,
    },
  };
  if (E.held) {
    doc.held = E.held.state === 'refused' ? 'refused' : E.held.until ? 'paused' : 'stopped';
    doc.held_since = istIso(E.gate.refusedAt || E.gate.legacyAt || now);
    if (E.held.until) doc.held_until = istIso(E.held.until);
    doc.engine.hold = E.held.why;
  }
  return doc;
}

function commitResults(E, writes, events) {
  const ids = Object.keys(writes);
  E.fresh = [];
  if (!ids.length) return;
  const eids = Object.keys(events);
  const docs = {};
  ids.forEach(id => {
    const ms = E.memory[id], t = E.tally[id] || [0, 0, 0];
    docs[id] = stateDoc(E, E.byId[id], ms, t);
    ms.checks += t[0]; ms.oks += t[1]; ms.lastTry = t[0] ? E.now : ms.lastTry; ms.lastOk = Math.max(ms.lastOk, t[2]);
    ms.saved = E.now;
    delete E.tally[id];
    docs[id].engine_memory = JSON.stringify(ms);
  });
  if (E.offline) { journalEvents(E, events); return; }
  const attempt = some => E.db.txn(
    [[C.runtime, 'lease']].concat(some.map(id => [C.monitors, id]), eids.filter(e => some.indexOf(events[e].mon.id) >= 0).map(e => [C.outbox, e])),
    found => {
      if (!leaseIsMine(E, found)) throw new FsError('another copy of the engine is at work', 0, 'LEASE');
      const out = [leaseWrite(E)];
      E.fresh = E.fresh.filter(e => some.indexOf(events[e].mon.id) < 0);
      some.forEach(id => {
        const d = found[C.monitors + '/' + id], mon = E.byId[id];
        // Paused, deleted or turned into another watch while it was checked:
        // what was seen for it is not recorded and not mailed.
        const same = d && d.status === 'ACTIVE' && d.owner_uid === mon.owner && d.engine === 'v3' &&
          (compileMonitor(id, d, E.plan.reg, E.plan.ids[mon.owner], E.now).mon || {}).watch === mon.watch;
        if (!same) { E.memory[id].drop = true; E.plan.at = 0; return; }
        out.push({ c: C.states, id: id, fields: docs[id] });
      });
      eids.forEach(e => {
        const ev = events[e], mon = ev.mon;
        if (some.indexOf(mon.id) < 0 || E.memory[mon.id].drop || found[C.outbox + '/' + e]) return;
        out.push({ c: C.events, id: e, fields: { owner_uid: mon.owner, monitor_id: mon.id, kind: ev.alert.kind, detected_at: ev.alert.detected_at, line: alertLine(ev.alert), alert: ev.alert } });
        out.push({ c: C.outbox, id: e, fields: { owner_uid: mon.owner, monitor_id: mon.id, movie: mon.title, line: alertLine(ev.alert), status: 'pending', open: true, attempts: 0, repeat: false, still: ev.still, created_at: istIso(E.now), next_at: istIso(E.now), error: '' } });
        if (!ev.still) out.push(historyWrite(mon, ev.alert.kind === 'new_show' ? 'NEW_SHOWTIME' : 'TICKETS_LIVE', alertLine(ev.alert), E.now, 'seen' + e, ev.alert.booking_url, alertLine(ev.alert)));
        E.fresh.push(e);
      });
      return out;
    });
  E.events = events;
  try { attempt(ids); }
  catch (e) {
    if (!(e instanceof FsError)) throw e;
    if (e.reason === 'LEASE') { E.mode = 'standby'; E.error = e.message; E.fresh = []; ids.forEach(id => { E.memory[id].drop = true; }); return; }
    // One monitor's record must not hold back the others'.
    ids.forEach(id => {
      try { attempt([id]); }
      catch (e2) {
        giveUpOn(E, id, e2);
      }
    });
  }
  ids.forEach(id => { if (E.memory[id] && E.memory[id].drop) CacheService.getScriptCache().remove('ms:' + id); });
}

// ── Firestore away for a few minutes ──────────────────────────────────────
/** Within the grace time an alert still goes out, once: it is written down in
 *  the script first, and moved to Firestore when that answers again. */
function journalEvents(E, events) {
  Object.keys(events).forEach(e => {
    if (E.journal[e]) return;
    const ev = events[e];
    if (ev.still) return;
    E.journal[e] = { st: 'sending', at: E.now, mon: { id: ev.mon.id, owner: ev.mon.owner, title: ev.mon.title, lang: ev.mon.lang, poster: ev.mon.poster, targets: ev.mon.targets.map(t => ({ name: t.name, fmt: t.fmt })) }, alert: ev.alert };
    const out = {};
    pack(out, 'journal', E.journal, E.all);
    props().setProperties(out);
    if (E.mode !== 'stopped') calledOff(E);
    if (E.mode === 'stopped' || mailLeft() <= E.cfg.reserveMails) { E.journal[e].st = 'pending'; return; }
    try { sendMail(ev.mon.email, renderAlert(ev.alert, {})); E.journal[e].st = 'accepted'; }
    catch (err) { E.journal[e].st = 'pending'; E.journal[e].error = text(err.message).slice(0, 200); }
  });
}

function flushJournal(E) {
  Object.keys(E.journal).forEach(e => {
    const j = E.journal[e], done = j.st === 'accepted', at = istIso(j.at);
    try {
      E.db.txn([[C.outbox, e], [C.monitors, j.mon.id]], found => {
        if (found[C.outbox + '/' + e] || !found[C.monitors + '/' + j.mon.id]) return null;
        const out = [
          { c: C.events, id: e, fields: { owner_uid: j.mon.owner, monitor_id: j.mon.id, kind: j.alert.kind, detected_at: at, line: alertLine(j.alert), alert: j.alert } },
          { c: C.outbox, id: e, fields: { owner_uid: j.mon.owner, monitor_id: j.mon.id, movie: j.mon.title, line: alertLine(j.alert), status: done ? 'accepted' : j.st, open: !done, attempts: done || j.st === 'sending' ? 1 : 0, repeat: false, still: false, created_at: at, next_at: at, claimed_at: at, accepted_at: done ? at : null, error: j.error || '' } },
        ];
        if (done) out.push(historyWrite(j.mon, 'MAILED', 'Email accepted for delivery — ' + alertLine(j.alert), j.at, e, j.alert.booking_url));
        return out;
      });
      delete E.journal[e];
      E.meta.sweepAt = 0;
    } catch (err) { log('a kept alert could not be moved to Firestore (' + err.message + ')'); }
  });
}

// ── Sending ───────────────────────────────────────────────────────────────
function sendOwed(E) {
  if (E.offline || E.mode === 'standby') return;
  const queue = (E.fresh || []).slice();
  if (E.now - E.meta.sweepAt >= E.cfg.outboxSweepMin * MIN || (E.meta.mailAt && E.meta.mailAt <= E.now)) {
    try {
      const open = E.db.query(C.outbox, [['open', 'EQUAL', true]], 50);
      E.meta.sweepAt = E.now;
      E.meta.mailAt = 0;
      const spent = Object.keys(open).some(e => open[e].error === MAIL_QUOTA_OUT) && mailLeft() <= E.cfg.reserveMails;
      Object.keys(open).sort((a, b) => (open[a].created_at < open[b].created_at ? -1 : 1)).forEach(e => {
        if (queue.indexOf(e) >= 0) return;
        // Put off until a time that has not come, or for a quota that is still
        // used up: looked at again then, without three requests for each now.
        const o = open[e], later = parseTime(o.next_at), old = E.now - parseTime(o.created_at) > E.cfg.mailMaxAgeMin * MIN;
        const again = o.status === 'sending' || old ? 0 : later > E.now + 1000 ? later : spent && o.error === MAIL_QUOTA_OUT ? E.now + 30 * MIN : 0;
        if (again) E.meta.mailAt = Math.min(E.meta.mailAt || Infinity, again); else queue.push(e);
      });
    } catch (e) { log('owed emails could not be looked up (' + e.message + ')'); }
  }
  queue.forEach(e => {
    if (elapsed(E) > E.cfg.tickBudgetSec + 15) { E.meta.mailAt = E.now; return; }
    if (E.mode !== 'stopped') calledOff(E);
    if (E.mode === 'stopped') return;                        // still owed, if the engine is started again in time
    try { sendOne(E, e); } catch (err) { log('an email is still owed (' + err.message + ')'); E.meta.mailAt = E.now + MIN; }
  });
}

const MAIL_QUOTA_OUT = 'today\'s email quota is used up';

/** What to do with one outbox record now, as stored. Pure. */
function mailStep(o, monitor, now, cfg) {
  if (!o || !o.open) return { act: 'none' };
  if (!monitor || monitor.status === 'STOPPED' || monitor.owner_uid !== o.owner_uid) return { act: 'close', status: 'cancelled', error: 'the monitor was paused, stopped or deleted before the email went out' };
  if (o.status === 'sending') {
    if (now - parseTime(o.claimed_at) < cfg.sendingStaleMin * MIN) return { act: 'none' };
    // The run that was sending it ended: it may or may not have gone out. One
    // clearly marked repeat costs less than a missed show; a second does not.
    if (o.repeat) return { act: 'close', status: 'uncertain', error: 'sent twice without a confirmation; not sent again' };
    return { act: 'send', repeat: true };
  }
  if (parseTime(o.next_at) > now + 1000) return { act: 'later', at: parseTime(o.next_at) };
  if (now - parseTime(o.created_at) > cfg.mailMaxAgeMin * MIN) return { act: 'close', status: 'failed', error: 'it could not be sent for ' + Math.round(cfg.mailMaxAgeMin / 60) + ' hours; the last reason: ' + (o.error || 'unknown') };
  return { act: 'send', repeat: !!o.repeat };
}

function sendOne(E, e) {
  const left = mailLeft();
  let step = null, o = null, mon = null;
  let rec, ev = (E.events || {})[e];
  if (ev && (E.fresh || []).indexOf(e) >= 0) rec = { monitor_id: ev.mon.id, owner_uid: ev.mon.owner, movie: ev.mon.title, line: alertLine(ev.alert), created_at: istIso(E.now) };
  else {
    const row = E.db.getMany([[C.outbox, e], [C.events, e]]);
    rec = row[C.outbox + '/' + e];
    ev = row[C.events + '/' + e];
  }
  if (!rec || !ev) return;
  const refs = [[C.outbox, e], [C.monitors, rec.monitor_id], [C.runtime, 'lease']];
  E.db.txn(refs, found => {
    o = found[C.outbox + '/' + e];
    mon = found[C.monitors + '/' + rec.monitor_id];
    if (!leaseIsMine(E, found)) { step = { act: 'none' }; return null; }
    step = mailStep(o, mon, E.now, E.cfg);
    if (step.act === 'close') return [outboxPatch(e, { status: step.status, open: false, error: step.error, settled_at: istIso(E.now) })];
    if (step.act !== 'send') return null;
    const floor = o.still ? E.cfg.repeatMailFloor : E.cfg.reserveMails;
    if (left <= floor) {
      step = { act: 'later', at: E.now + 30 * MIN };
      if (o.still) { step = { act: 'close', status: 'cancelled' }; return [outboxPatch(e, { status: 'cancelled', open: false, error: 'a reminder left out to keep emails for new tickets' })]; }
      return [outboxPatch(e, { status: 'retry', next_at: istIso(step.at), error: MAIL_QUOTA_OUT })];
    }
    const now = { status: 'sending', attempts: (o.attempts || 0) + 1, claimed_at: istIso(E.now), repeat: step.repeat };
    if (step.repeat && !o.repeat) now.uncertain_at = istIso(E.now);
    return [outboxPatch(e, now)];
  });
  if (step.act === 'later') { E.meta.mailAt = Math.min(E.meta.mailAt || Infinity, step.at); return; }
  const known = E.byId[rec.monitor_id] || { id: rec.monitor_id, owner: rec.owner_uid, title: rec.movie, lang: '', poster: '', targets: [] };
  const trouble = why => { try { E.db.commit([historyWrite(known, 'EMAIL', (rec.line + ' — ' + why).slice(0, 480), E.now, 'trouble' + e)]); } catch (err) { log('the trouble with an email is not in the history (' + err.message + ')'); } };
  if (step.act === 'close' && step.status !== 'cancelled') { trouble(step.error); noteMail(E, rec, step.status, step.error); warn(E, 'mail', 'An alert email could not be confirmed', rec.line + '\n\n' + step.error); return; }
  if (step.act !== 'send') return;
  const who = (E.plan.ids[rec.owner_uid] || {});
  const attempts = (o.attempts || 0) + 1;
  let error = '';
  try {
    if (!who.v || who.d) throw new Error('the owner\'s address is not verified');
    sendMail(who.e, renderAlert(ev.alert, { repeat: step.repeat, late: E.now - parseTime(rec.created_at) > 20 * MIN }));
  } catch (err) { error = text(err && err.message).slice(0, 200) || 'the email was refused'; }
  // From here the email may be out: a crash before the next line leaves the
  // record at "sending", and mailStep above decides what that means.
  if (!error) {
    const line = 'Email accepted for delivery — ' + rec.line;
    E.db.commit([outboxPatch(e, { status: 'accepted', open: false, accepted_at: istIso(Date.now()), error: '' }),
      historyWrite(known, 'MAILED', line.slice(0, 490), E.now, e, ev.alert.booking_url)]);
    noteMail(E, rec, 'accepted', '');
    E.sent = (E.sent || 0) + 1;
    return;
  }
  const wait = E.cfg.mailRetryMin[attempts - 1];
  const patch = wait === undefined ? { status: 'failed', open: false, error: error, settled_at: istIso(E.now) } : { status: 'retry', next_at: istIso(E.now + wait * MIN), error: error };
  E.db.commit([outboxPatch(e, patch)]);
  noteMail(E, rec, patch.status, error);
  if (wait === undefined) trouble('the email failed: ' + error);
  if (wait === undefined) warn(E, 'mail', 'An alert email failed', rec.line + '\n\nThe last error: ' + error);
  else E.meta.mailAt = Math.min(E.meta.mailAt || Infinity, E.now + wait * MIN);
}

function outboxPatch(e, fields) { return { c: C.outbox, id: e, exists: true, mask: Object.keys(fields), fields: fields }; }

/** The monitor's own record says how its last email went. */
function noteMail(E, rec, status, error) {
  const mail = { status: status, at: istIso(E.now), line: rec.line };
  const wrong = status === 'accepted' ? '' : error || status;
  try {
    E.db.commit([{ c: C.states, id: rec.monitor_id, exists: true, mask: ['last_email_error', 'engine.mail'], fields: { last_email_error: wrong, engine: { mail: mail } } }]);
  } catch (e) { log('the monitor\'s record does not name its email (' + e.message + ')'); }
  const ms = E.memory[rec.monitor_id], cache = CacheService.getScriptCache();
  const kept = ms || JSON.parse(cache.get('ms:' + rec.monitor_id) || 'null');
  if (kept && !kept.drop) { kept.mail = mail; kept.mailError = wrong; cache.put('ms:' + rec.monitor_id, JSON.stringify(kept), 21600); }
}

/** To the owner, about the engine itself: each kind once a day at most. */
function warn(E, kind, subject, body) {
  if (E.now - (E.meta.warn[kind] || 0) < DAY) return;
  const to = ownerAddress(E.all);
  if (!to || mailLeft() < 1) return;
  const html = '<div style="font-family:' + FONT + ';background:' + INK.ink + ';padding:24px;"><div style="max-width:560px;margin:0 auto;background:' + INK.surface + ';border:1px solid ' + INK.line + ';border-radius:16px;padding:26px;color:' + INK.text + ';"><b>Ticket<span style="color:' + INK.accent + ';">Radar</span></b><h2 style="font-size:20px;">' + esc(subject) + '</h2><p style="font-size:14px;line-height:1.6;color:' + INK.text2 + ';">' + esc(body).replace(/\n/g, '<br>') + '</p></div></div>';
  try { sendMail(to, { subject: 'TicketRadar: ' + subject, html: html, text: body }); E.meta.warn[kind] = Date.now(); } catch (e) { log('a warning could not be sent (' + e.message + ')'); }
}

// ═══ 42_catalogue.js ═══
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

// ═══ 43_status.js ═══
/** How the engine is, told truthfully: a run that checked nothing is never
 *  shown as a check, and "alive" is kept apart from "answers are coming".
 *  The website shows it, and the watchdog on GitHub (monitor/engine_watch.py)
 *  judges by it from outside. @returns {{ok: boolean, why: string}} */

function engineHealth(E) {
  const active = E.plan ? E.plan.mons.length : 0;
  if (E.mode === 'offline') return { ok: false, why: 'Firestore cannot be read since ' + istIso(E.meta.offlineSince) };
  if (E.mode === 'quota') return { ok: false, why: E.error };
  if (E.mode === 'standby') return { ok: true, why: 'standing by: another copy is at work' };
  // Until a run that checked something went well: the idle minutes between
  // two failing checks prove nothing.
  if (E.meta.failing) return { ok: false, why: 'runs fail: ' + E.meta.failing };
  if (!active) return { ok: true, why: 'nothing to watch' };
  if (E.held) return { ok: false, why: 'requests are held: ' + E.held.why };
  const pace = Object.keys(E.active || {}).reduce((m, k) => Math.min(m, E.active[k].every), 60);
  const waiting = !Object.keys(E.active || {}).length;
  if (waiting) return { ok: true, why: 'nothing due: every watched date is over or not begun' };
  if (E.now - E.meta.lastOk > Math.max(20, 3 * pace) * MIN && E.now - (E.meta.watchingSince || E.now) > 20 * MIN) return { ok: false, why: 'no valid answer since ' + (istIso(E.meta.lastOk) || 'the start') };
  return { ok: true, why: 'checking' };
}

/** What the forecast is made of: measured averages, and how many runs each is
 *  from. Seconds, requests; nothing of what was asked or for whom. */
function paceReport(E) {
  const p = E.meta.pace || { cost: {} }, c = costNow(p.cost, E.meta.cost), n = p.cost.n || {}, r = v => Math.round((v || 0) * 100) / 100;
  return { rest_s: r(c.rest), idle_s: r(c.idle), ask_s: r(c.ask), per_date_s: r(c.per), extra_s: r(p.extra), startup_s: E.cfg.startupSec,
    runs: { rest: n.rest || 0, idle: n.idle || 0, ask: n.ask || 0 }, recent_s: (p.recent || []).slice() };
}

function quotaReport(E, extra) {
  const c = E.cfg, u = (k) => Math.round(used(E.usage, k, E.now));
  return {
    fetches: u('fetch') + (extra ? METER.fetches : 0), fetch_target: c.targetFetches, fetch_limit: c.limitFetches,
    runtime_s: u('run') + (extra ? Math.round(elapsed(E)) : 0), runtime_target_s: c.targetRuntimeSec, runtime_limit_s: c.limitRuntimeSec,
    mails: u('mail'), mail_left: mailLeft(), mail_reserve: c.reserveMails, mail_limit: c.limitMails,
    checks: u('check'), step: E.quota ? E.quota.step : 0, reason: E.quota ? E.quota.reason : '', slowed: E.quota ? E.quota.slowed : '', floor: E.quota ? E.quota.floor : [1, 1], forecast_fetches: E.quota ? E.quota.fetches : 0, forecast_runtime_s: E.quota ? E.quota.runtime : 0,
  };
}

function reportStatus(E) {
  // A stop that came during this run has the last word.
  if (E.mode !== 'stopped') calledOff(E);
  const key = [E.mode, !!E.meta.failing, E.held ? E.held.state : '', E.plan ? E.plan.mons.length : 0, E.quota ? E.quota.step : 0, E.meta.cat.end].join();
  if (key === E.meta.statusKey && !E.changed && E.now - E.meta.statusAt < E.cfg.statusEverySec * 1000 - 15000) return;
  const view = gateView(E.gate, E.allowedUntil, E.now, E.unproven), health = engineHealth(E), cat = E.meta.cat;
  const groups = {};
  Object.keys(E.active || {}).forEach(id => {
    const g = E.active[id], r = E.groups[id] || {};
    groups[id] = { venue: g.venue, date: g.date, watched_since: istIso(r.b), last_try: istIso(r.t), last_ok: istIso(r.ok), state: view.open ? (r.f ? r.s : r.ok ? 'ok' : 'waiting') : view.state, why: r.f ? text(r.w) : '',
      wanted_minutes: g.want, effective_minutes: g.every, chosen_minutes: g.base, high_priority: g.high,
      // Not before: the trigger comes once a minute, so up to a minute later.
      next_at: view.open && r.t ? istIso(Math.max(r.u || 0, r.t + g.every * MIN)) : null, monitors: g.mons.length };
  });
  const venues = {}, reg = E.plan ? E.plan.reg : {};
  Object.keys(reg).forEach(v => {
    const n = E.meta.venues[v] || { ok: 0, t: 0, s: '' };
    venues[v] = { name: reg[v].name, company: reg[v].company, verified_at: istIso(n.ok), state: !view.open && view.state === 'refused' ? 'refused' : n.s === 'unavailable' ? 'unavailable' : n.ok ? 'verified' : 'unverified' };
  });
  try {
    E.db.commit([{ c: C.status, id: 'main', fields: {
      version: ENGINE_VERSION, can: ['check', 'sync'], heartbeat_at: istIso(E.now), mode: E.mode, healthy: health.ok, why: health.why, error: E.error,
      unhealthy_since: istIso(E.meta.badSince), failing: E.meta.failing || '', watching_since: istIso(E.meta.watchingSince),
      active_monitors: E.plan ? E.plan.mons.length : 0, last_check_at: istIso(E.checked ? E.now : E.meta.lastCheck), last_ok_check_at: istIso(E.meta.lastOk),
      source: { name: PROVIDER, state: view.state, why: view.why, until: istIso(view.until), refused_at: istIso(Math.max(E.gate.refusedAt, E.gate.legacyAt)), allowed_until: istIso(E.allowedUntil),
        // Has the owner had an email about the refusal that holds? If not, the watchdog sends one.
        told: !(E.gate.refusedAt > E.allowedUntil) || (E.meta.warn.refused || 0) >= E.gate.refusedAt },
      groups: groups, venues: venues, quota: quotaReport(E, true), pace: paceReport(E),
      last_failure: E.meta.lastFail ? Object.assign({}, E.meta.lastFail, { at: istIso(E.meta.lastFail.at) }) : null, crashed_runs: E.meta.crashed,
      catalogue: { slot: cat.slot || '', state: E.all.CATALOGUE !== 'ON' ? 'off' : cat.end || (cat.slot ? 'running' : 'never'), complete_at: istIso(cat.okAt || 0), read: cat.read || 0, wanted: cat.all || 0, began_at: istIso(cat.began || 0) },
    } }]);
    E.meta.statusAt = E.now;
    E.meta.statusKey = key;
  } catch (e) { log('the status could not be saved (' + e.message + ')'); }
}

function finishRun(E) {
  const now = E.now;
  if (E.rest) { closeRun(E); return; }
  if (E.valid) E.meta.lastOk = now;
  if (E.checked) E.meta.lastCheck = now;
  const failure = E.mode === 'error' ? E.error : E.failed;
  if (failure) E.meta.failing = failure.slice(0, 200);
  else if (E.mode === 'ok' && (E.valid || !E.plan || !E.plan.mons.length)) E.meta.failing = '';
  // Since when there has been something to check without a break. A start
  // begins it anew: the silence of a stop is not an outage.
  const watching = E.plan && E.plan.mons.length > 0 && (!E.active || Object.keys(E.active).length > 0);
  E.meta.watchingSince = watching ? Math.max(E.meta.watchingSince || now, parseTime(E.all.STARTED_AT)) : 0;
  E.meta.badSince = engineHealth(E).ok ? 0 : Math.max(E.meta.badSince || now, parseTime(E.all.STARTED_AT));
  // Also after a run that failed: that is when it matters most.
  if (E.db && !E.offline && !E.quiet) { try { reportStatus(E); } catch (e) { log('the status could not be put together (' + e.message + ')'); } }
  E.meta.restUntil = restUntil(E);
  if (E.mode !== 'stopped') {
    try { keepTriggers(E); } catch (e) { log('the triggers could not be looked at (' + e.message + ')'); }
  }
  closeRun(E);
}

/** What every run ends with, also one that had nothing to do. */
function closeRun(E) {
  const now = E.now, sec = elapsed(E);
  const pace = E.meta.pace = E.meta.pace || { cost: {}, floor: null }, kind = E.rest ? 'rest' : E.checked ? 'ask' : 'idle';
  // The first check after a call from the website is made by another run than
  // the minute's: it says nothing of what those take.
  if (E.mode === 'ok' && !E.opts.wake) learnCost(pace.cost, { sec: Math.max(0, sec - E.once), kind: kind, checked: E.checked, fetches: METER.fetches - E.sourceFetches - (E.onceFetches || 0) }, E.meta.cost);
  if (E.mode === 'ok') learnExtra(pace, sec, kind, E.checked, E.meta.cost);
  if (E.checked) pace.recent = (pace.recent || []).concat(Math.round(sec * 10) / 10).slice(-10);
  addUsage(E.usage, now, { run: sec + E.cfg.startupSec, fetch: METER.fetches, mail: METER.mails, tick: 1, check: E.checked });
  const out = E.all.run || !E.rest ? { run: '' } : {};
  ['gate', 'usage', 'plan', 'groups', 'tally', 'meta', 'journal'].forEach(k => {
    if (E[k] === null || E[k] === undefined) return;
    const part = {};
    pack(part, k, E[k], E.all);
    Object.keys(part).forEach(x => { if (E.all[x] !== part[x]) out[x] = part[x]; });
  });
  props().setProperties(out);
}

// ═══ 50_entry.js ═══
/** What Google and the website call. */

/** The one-minute trigger. */
function tick() { return runEngine({}); }

/** The second trigger, every six hours: puts the first one back if it is gone
 *  and nobody stopped the engine on purpose, and clears old records. */
function guard() {
  const all = props().getProperties();
  if (all.desired !== 'RUNNING') return;
  repairTriggers();
  try { clearOld(all); } catch (e) { log('old records were not cleared (' + e.message + ')'); }
}

function triggerNames() { return ScriptApp.getProjectTriggers().map(t => t.getHandlerFunction()); }
function repairTriggers() {
  // Asked anew: a stop during a run must not be undone by what the run read
  // before it.
  if (props().getProperty('desired') !== 'RUNNING') return [];
  const have = triggerNames(), made = [];
  if (have.indexOf('tick') < 0) { ScriptApp.newTrigger('tick').timeBased().everyMinutes(1).create(); made.push('tick'); }
  if (have.indexOf('guard') < 0) { ScriptApp.newTrigger('guard').timeBased().everyHours(6).create(); made.push('guard'); }
  if (made.length) log('put back: ' + made.join(', '));
  return made;
}
/** Every hour the running engine looks after both triggers, too. */
function keepTriggers(E) {
  if (E.all.desired !== 'RUNNING' || E.now - E.meta.guardAt < HOUR) return;
  E.meta.guardAt = E.now;
  repairTriggers();
}

function clearOld(all) {
  const db = openStore(all), cfg = mergeConfig(all.CONFIG), before = istIso(Date.now() - cfg.keepDays * DAY);
  const writes = [];
  [[C.outbox, 'created_at'], [C.events, 'detected_at']].forEach(x => { Object.keys(db.query(x[0], [[x[1], 'LESS_THAN', before]], 100)).forEach(id => writes.push({ c: x[0], id: id, del: true })); });
  Object.keys(db.query(C.catalogue, [['date', 'LESS_THAN', addDays(istDate(Date.now()), -2)]], 100)).forEach(id => writes.push({ c: C.catalogue, id: id, del: true }));
  for (let i = 0; i < writes.length; i += 200) db.commit(writes.slice(i, i + 200));
}

// ── The website's call ────────────────────────────────────────────────────
/** A signed message, good for two minutes and once. It can ask for a look at a
 *  monitor that is already saved, or for a round of the catalogue. Nothing it
 *  says starts a stopped engine, gives permission or ends a refusal. */
function doPost(e) {
  const say = o => ContentService.createTextOutput(JSON.stringify(o)).setMimeType(ContentService.MimeType.JSON);
  try {
    const all = props().getProperties(), secret = text(all.WAKE_SECRET);
    const raw = e && e.postData ? text(e.postData.contents) : '';
    if (secret.length < 32 || !raw || raw.length > 2000) return say({ ok: false });
    const m = JSON.parse(raw), now = Date.now();
    const fields = [text(m.v), text(m.action), text(m.monitor_id), text(m.ts), text(m.nonce)];
    if (!sameText(hmacHex(fields.join('\n'), secret), text(m.sig))) return say({ ok: false });
    if (fields[0] !== '1' || Math.abs(now - Number(m.ts) * 1000) > 120000 || !/^[0-9a-f]{32}$/.test(fields[4])) return say({ ok: false, why: 'expired' });
    if (!once(fields[4], now)) return say({ ok: false, why: 'seen' });
    if (['check', 'sync'].indexOf(fields[1]) < 0 || (fields[2] && !RE.monitorId.test(fields[2]))) return say({ ok: false, why: 'unknown' });
    if (all.desired !== 'RUNNING') return say({ ok: false, why: 'stopped' });
    if (tooMany(now)) return say({ ok: false, why: 'busy' });
    if (fields[1] === 'sync') return say(askForCatalogue(all, now));
    repairTriggers();
    const r = runEngine({ wake: true, monitorId: fields[2] });
    return say({ ok: true, status: r.status, checked: r.checked || 0, valid: r.valid || 0 });
  } catch (err) {
    log('a call could not be answered (' + (err && err.message) + ')');
    return say({ ok: false });
  }
}
/** One more round of the catalogue, by the same gate, in the same small steps
 *  and behind the same monitors as the four of the day. Once in half an hour:
 *  a theatre's answer is not asked for again sooner than that anyway. */
function askForCatalogue(all, now) {
  const meta = unpack(all, 'meta') || {}, cat = meta.cat || {}, gate = Object.assign(freshGate(), unpack(all, 'gate'));
  if (all.CATALOGUE !== 'ON') return { ok: false, why: 'catalogue_off' };
  const view = gateView(gate, Math.min(parseTime(all.ACCESS_ALLOWED_AT), now), now, !isProven(all));
  if (!view.open) return { ok: false, why: view.state };
  if (cat.slot && !cat.end) return { ok: true, status: 'running' };
  const last = Math.max(parseTime(all.SYNC_ASKED_AT), cat.began || 0);
  if (now - last < 30 * MIN) return { ok: false, why: 'recent', minutes: Math.ceil((30 * MIN - (now - last)) / MIN) };
  props().setProperty('SYNC_ASKED_AT', istIso(now));
  return { ok: true, status: 'asked' };
}
function doGet() { return ContentService.createTextOutput('TicketRadar engine'); }

function sameText(a, b) {
  if (a.length !== b.length) return false;
  let d = 0;
  for (let i = 0; i < a.length; i++) d |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return d === 0;
}
/** Each message counts once. Kept in the properties, which do not forget early. */
function once(nonce, now) {
  const lock = LockService.getUserLock();
  if (!lock.tryLock(5000)) return false;
  try {
    let seen = {};
    try { seen = JSON.parse(props().getProperty('nonces') || '{}'); } catch (e) { return false; }
    Object.keys(seen).forEach(k => { if (now - seen[k] > 5 * MIN) delete seen[k]; });
    if (seen[nonce] || Object.keys(seen).length >= 150) return false;
    seen[nonce] = now;
    props().setProperty('nonces', JSON.stringify(seen));
    return true;
  } finally { lock.releaseLock(); }
}
function tooMany(now) {
  const cache = CacheService.getScriptCache(), key = 'wakes:' + Math.floor(now / MIN), n = Number(cache.get(key)) || 0;
  cache.put(key, String(n + 1), 120);
  return n >= 6;
}
