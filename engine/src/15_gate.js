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
