/**
 * Van OBD → Google Drive (version 3).
 * - Saves each trip CSV the add-on sends into a "Van trips" folder in your Drive.
 * - Adds a row to the "Van trip log" spreadsheet in that folder (one row per trip; a trip sent again
 *   updates its row rather than adding another).
 * - Emails you the weekly van health report: any file whose name starts "Van report" that appears in your
 *   Drive (the weekly Claude check writes it) is emailed to you, then moved into "Van trips/Reports".
 *
 * Set up: see the add-on's Documentation tab, "Send trips to Google Drive" and "Weekly report by email".
 * Change KEY below to the same password as the add-on's drive_key option.
 * After pasting, run the "setup" function once (Run button) so the email check starts.
 */
const KEY = 'change-me-to-a-long-random-password';
const FOLDER = 'Van trips';
const SHEET = 'Van trip log';
const REPORTS = 'Reports';

function doPost(e) {
  try {
    const d = JSON.parse(e.postData.contents);
    if (d.key !== KEY) return reply({ ok: false, error: 'wrong drive_key' });
    const folder = getFolder_(FOLDER);
    const zipped = Utilities.newBlob(Utilities.base64Decode(d.gz), 'application/x-gzip', d.name + '.gz');
    const csv = Utilities.ungzip(zipped).setName(d.name).setContentType('text/csv');
    const old = folder.getFilesByName(d.name);           // sent again? replace it
    while (old.hasNext()) old.next().setTrashed(true);
    const file = folder.createFile(csv);
    logTrip_(folder, d.summary || {}, file.getUrl());
    return reply({ ok: true, url: file.getUrl() });
  } catch (err) {
    return reply({ ok: false, error: String(err) });
  }
}

function doGet() {
  return reply({ ok: true, message: 'Van OBD upload script is running.' });
}

function getFolder_(name, parent) {
  const it = parent ? parent.getFoldersByName(name) : DriveApp.getFoldersByName(name);
  if (it.hasNext()) return it.next();
  return parent ? parent.createFolder(name) : DriveApp.createFolder(name);
}

// Column headings for the summary fields the add-on sends. Anything new the add-on adds later gets its own
// column automatically (headed with its field name), so the sheet never needs setting up again.
const LABELS = {
  start: 'Start', vin6: 'Van (VIN end)', adapter: 'Adapter', readings_per_s: 'Readings per second', dropouts: 'Data dropouts (>2 s)', miles: 'Miles', minutes: 'Minutes', avg_mph: 'Avg mph', max_mph: 'Max mph',
  mpg: 'MPG', fuel_litres: 'Fuel (L)', max_rpm: 'Max rpm', max_boost_bar: 'Max boost (bar)',
  max_coolant: 'Max coolant °C', max_oil: 'Max oil °C', max_power_hp: 'Max hp',
  h_boost_short_bar: 'Full-load boost shortfall (bar)', h_boost_short_pct: 'Full-load boost short (% of time)',
  h_fullload_s: 'Full-load time (s)', h_fullload_boost_bar: 'Full-load boost avg (bar)',
  h_fullload_boost_max: 'Full-load boost max (bar)', h_max_coolant_drive: 'Max coolant driving °C', h_cruise_coolant: 'Cruise coolant °C', h_cruise_oil: 'Cruise oil °C',
  h_cruise_iat: 'Cruise intake air °C', h_cruise_dpf_mbar: 'Cruise DPF pressure (mbar)', h_warmup_min: 'Warm-up (min)',
  h_start_volts: 'Start volts (lowest)', h_run_volts: 'Running volts', h_idle_pct: 'Idling %',
  h_regens: 'DPF regens', h_regen_min: 'DPF regen (min)',
  egr_verdict: 'EGR', egr_flow_pct: 'EGR flow %', egr_asked_pct: 'EGR asked %', egr_valve_gap: 'EGR valve gap',
  egr_response_s: 'EGR response (s)', egr_slow_moves: 'EGR slow moves',
  codes_stored: 'Stored codes', codes_pending: 'Pending codes', file: 'File',
};
const SKIP = { headline: 1, uploaded: 1 };

function logTrip_(folder, s, url) {
  const files = folder.getFilesByName(SHEET);
  let ss;
  if (files.hasNext()) {
    ss = SpreadsheetApp.open(files.next());
  } else {
    ss = SpreadsheetApp.create(SHEET);
    DriveApp.getFileById(ss.getId()).moveTo(folder);
  }
  const sh = ss.getSheets()[0];
  let head = sh.getLastColumn() ? sh.getRange(1, 1, 1, sh.getLastColumn()).getValues()[0] : [];
  const want = Object.keys(LABELS).filter(k => k in s).concat(Object.keys(s).filter(k => !(k in LABELS) && !SKIP[k]));
  want.map(k => LABELS[k] || k).concat(['CSV']).forEach(h => {
    if (head.indexOf(h) < 0) { head.push(h); sh.getRange(1, head.length).setValue(h); }
  });
  sh.setFrozenRows(1);
  const byLabel = {};
  Object.keys(s).forEach(k => {
    const v = s[k];
    byLabel[LABELS[k] || k] = Array.isArray(v) ? v.join(' ') : (v === null || v === undefined ? '' : v);
  });
  byLabel['CSV'] = url;
  const row = head.map(h => (h in byLabel ? byLabel[h] : ''));
  const fileCol = head.indexOf(LABELS.file) + 1;   // same trip sent again (a retry)? update its row
  const last = sh.getLastRow();
  if (s.file && fileCol > 0 && last > 1) {
    const names = sh.getRange(2, fileCol, last - 1, 1).getValues();
    for (let i = names.length - 1; i >= 0; i--) {
      if (names[i][0] === s.file) { sh.getRange(i + 2, 1, 1, row.length).setValues([row]); return; }
    }
  }
  sh.appendRow(row);
}

// Run once from the editor if the sheet already has repeated rows for the same trip: keeps the newest of each.
function removeDuplicateTrips() {
  const files = getFolder_(FOLDER).getFilesByName(SHEET);
  if (!files.hasNext()) return;
  const sh = SpreadsheetApp.open(files.next()).getSheets()[0];
  const head = sh.getRange(1, 1, 1, sh.getLastColumn()).getValues()[0];
  const col = head.indexOf(LABELS.file);
  if (col < 0 || sh.getLastRow() < 3) return;
  const names = sh.getRange(2, col + 1, sh.getLastRow() - 1, 1).getValues().map(r => r[0]);
  const seen = {};
  for (let i = names.length - 1; i >= 0; i--) {
    if (!names[i]) continue;
    if (seen[names[i]]) sh.deleteRow(i + 2); else seen[names[i]] = 1;
  }
}

// ----- Weekly report email -----
function emailReports() {
  const reports = getFolder_(REPORTS, getFolder_(FOLDER));
  const it = DriveApp.searchFiles("title contains 'Van report' and trashed = false");
  const me = Session.getEffectiveUser().getEmail();
  while (it.hasNext()) {
    const f = it.next();
    if (f.getDescription() === 'emailed') continue;
    const type = f.getMimeType();
    let html;
    if (type === MimeType.GOOGLE_DOCS) {
      html = UrlFetchApp.fetch('https://docs.google.com/feeds/download/documents/export/Export?exportFormat=html&id=' + f.getId(),
        { headers: { Authorization: 'Bearer ' + ScriptApp.getOAuthToken() } }).getContentText();
    } else {
      const text = f.getBlob().getDataAsString();
      html = type === 'text/html' || /<\w+[^>]*>/.test(text) ? text : '<pre style="font:14px sans-serif;white-space:pre-wrap">' + text + '</pre>';
    }
    MailApp.sendEmail({ to: me, subject: f.getName().replace(/\.(html|md|txt)$/, ''), htmlBody: html + '<p><a href="' + f.getUrl() + '">Open in Google Drive</a></p>' });
    f.setDescription('emailed');
    try { f.moveTo(reports); } catch (err) { /* leave it where it is */ }
  }
}

// Run once from the editor (choose "setup" next to Debug, then Run). Checks for new reports every 15 minutes.
function setup() {
  ScriptApp.getProjectTriggers().forEach(t => { if (t.getHandlerFunction() === 'emailReports') ScriptApp.deleteTrigger(t); });
  ScriptApp.newTrigger('emailReports').timeBased().everyMinutes(15).create();
  getFolder_(REPORTS, getFolder_(FOLDER));
  emailReports();
}

function reply(o) {
  return ContentService.createTextOutput(JSON.stringify(o)).setMimeType(ContentService.MimeType.JSON);
}
