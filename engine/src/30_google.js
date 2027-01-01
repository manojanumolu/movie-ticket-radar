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
