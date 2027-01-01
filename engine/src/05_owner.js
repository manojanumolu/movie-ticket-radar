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
