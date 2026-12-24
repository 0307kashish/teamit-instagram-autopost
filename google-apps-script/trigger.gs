/**
 * Reliable timer for the Instagram auto-poster.
 *
 * GitHub's own schedule ("cron") can be hours late or skipped. This Apps Script runs inside
 * the Google Sheet every 5 minutes (Google's timers are reliable) and, when a row is due,
 * starts the GitHub workflow. The workflow does the posting exactly as before.
 *
 * Setup (once):
 *  1. At script.new (or Extensions > Apps Script in the sheet) paste this file, save.
 *  2. Project Settings (gear) > Script properties > Add: GITHUB_TOKEN = your fine-grained token
 *     (repository: teamit-instagram-autopost only, permission: Actions = Read and write).
 *  3. Select the function "setup" and press Run, then approve the permissions.
 */
const REPO = '0307kashish/teamit-instagram-autopost';
const WORKFLOW = 'instagram-autopost.yml';
// One entry per brand. ready: the Status that means "post this" ('' = an empty Status).
const SHEETS = [
  { brand: 'Teamit', id: '1BlYt8CctgG3nRaDQN5L09t67Iy1hj2TkBxmwPL3eM_c', tab: 'Schedule', ready: '' },
  { brand: 'Propzilla', id: '1NxTwm-_h6ZsstA1l1KA6Ir3WeukBoDrU7uX5nQLNyvk', tab: '', ready: 'scheduled' },
  { brand: 'Luxury Residences', id: '1QyQ6jj7BW64Su56iv3n93fmmhW2P8f2fY2ZO1MOy5uQ', tab: '', ready: 'scheduled' },
  { brand: 'Propzilla Dubai', id: '1aEt_W6QiYtF3mioIWucGq3ERrjErqOj6bWqMRJCAuAQ', tab: 'Dubai queue', ready: 'scheduled' },
];
const TZ = 'Asia/Kolkata';
const MAX_LATE_HOURS = 24;   // same rule as poster.py
const DATE_FORMATS = ['dd-MMM-yyyy hh:mm a', 'yyyy-MM-dd HH:mm', 'dd/MM/yyyy HH:mm', 'dd-MMM-yyyy HH:mm'];

function setup() {
  ScriptApp.getProjectTriggers()
    .filter(t => t.getHandlerFunction() === 'checkAndPost')
    .forEach(t => ScriptApp.deleteTrigger(t));
  ScriptApp.newTrigger('checkAndPost').timeBased().everyMinutes(5).create();
  checkAndPost();
}

function checkAndPost() {
  const now = new Date();
  const due = [];
  for (const cfg of SHEETS) {
    try {
      dueRows(cfg, now).forEach(n => due.push(`${cfg.brand} ${n}`));
    } catch (e) {
      console.log(`${cfg.brand}: can't read the sheet: ${e}`);  // keep checking the other brands
    }
  }
  if (!due.length) return;

  const token = PropertiesService.getScriptProperties().getProperty('GITHUB_TOKEN');
  if (!token) throw new Error('Add GITHUB_TOKEN in Project Settings > Script properties');
  // Skip if a run is already queued or running: it will pick these rows up.
  const busy = ['queued', 'in_progress'].some(s => {
    const res = UrlFetchApp.fetch(
      `https://api.github.com/repos/${REPO}/actions/workflows/${WORKFLOW}/runs?status=${s}&per_page=1`,
      { headers: gh(token), muteHttpExceptions: true });
    return res.getResponseCode() === 200 && JSON.parse(res.getContentText()).total_count > 0;
  });
  if (busy) return;
  const res = UrlFetchApp.fetch(
    `https://api.github.com/repos/${REPO}/actions/workflows/${WORKFLOW}/dispatches`,
    { method: 'post', headers: gh(token), contentType: 'application/json',
      payload: JSON.stringify({ ref: 'main' }), muteHttpExceptions: true });
  if (res.getResponseCode() !== 204) {
    throw new Error(`GitHub said ${res.getResponseCode()}: ${res.getContentText().slice(0, 300)}`);
  }
  console.log(`Started the poster for row(s) ${due.join(', ')}`);
}

function dueRows(cfg, now) {
  const book = SpreadsheetApp.openById(cfg.id);
  const sheet = cfg.tab ? book.getSheetByName(cfg.tab) : book.getSheets()[0];
  const rows = sheet.getDataRange().getDisplayValues();
  const head = rows[0].map(h => h.trim().toLowerCase());
  const col = name => head.findIndex(h => h.startsWith(name));
  const [cDate, cTime, cStatus] = [col('date'), col('time'), col('status')];
  const due = [];
  for (let i = 1; i < rows.length; i++) {
    const r = rows[i];
    if (!r[cDate] || r[cStatus].trim().toLowerCase() !== cfg.ready) continue;
    const when = parseWhen(r[cDate].trim(), r[cTime].trim());
    if (!when) continue;                                    // poster.py reports bad dates itself
    const lateHours = (now - when) / 36e5;
    if (lateHours >= 0 && lateHours <= MAX_LATE_HOURS) due.push(i + 1);
  }
  return due;
}

function parseWhen(date, time) {
  for (const f of DATE_FORMATS) {
    const t = time || (f.includes('a') ? '12:00 am' : '00:00');
    try {
      const d = Utilities.parseDate(`${date} ${t}`, TZ, f);
      if (d && !isNaN(d)) return d;
    } catch (e) { /* try the next format */ }
  }
  return null;
}

function gh(token) {
  return { Authorization: `Bearer ${token}`, Accept: 'application/vnd.github+json',
           'X-GitHub-Api-Version': '2022-11-28' };
}
