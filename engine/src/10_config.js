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

const ENGINE_VERSION = '3.0.0';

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
  // Independent alarm.
  pingEveryMin: 5,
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
