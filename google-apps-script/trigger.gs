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
const SHEET_ID = '1BlYt8CctgG3nRaDQN5L09t67Iy1hj2TkBxmwPL3eM_c';
const TAB = 'Schedule';
const TZ = 'Asia/Kolkata';
const MAX_LATE_HOURS = 24;   // same rule as poster.py

function setup() {
  ScriptApp.getProjectTriggers()
    .filter(t => t.getHandlerFunction() === 'checkAndPost')
    .forEach(t => ScriptApp.deleteTrigger(t));
  ScriptApp.newTrigger('checkAndPost').timeBased().everyMinutes(5).create();
  checkAndPost();
}

function checkAndPost() {
  const sheet = SpreadsheetApp.openById(SHEET_ID).getSheetByName(TAB);
  const rows = sheet.getDataRange().getDisplayValues();
  const head = rows[0].map(h => h.trim().toLowerCase());
  const col = name => head.findIndex(h => h.startsWith(name));
  const [cDate, cTime, cStatus] = [col('date'), col('time'), col('status')];
  const now = new Date();
  const due = [];
  for (let i = 1; i < rows.length; i++) {
    const r = rows[i];
    if (!r[cDate] || r[cStatus].trim()) continue;          // empty status = live
    let when;
    try {
      when = Utilities.parseDate(`${r[cDate].trim()} ${r[cTime].trim() || '12:00 am'}`, TZ, 'dd-MMM-yyyy hh:mm a');
    } catch (e) {
      continue;                                             // poster.py reports bad dates itself
    }
    const lateHours = (now - when) / 36e5;
    if (lateHours >= 0 && lateHours <= MAX_LATE_HOURS) due.push(i + 1);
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

function gh(token) {
  return { Authorization: `Bearer ${token}`, Accept: 'application/vnd.github+json',
           'X-GitHub-Api-Version': '2022-11-28' };
}
