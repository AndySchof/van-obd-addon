/**
 * Van OBD → Google Drive.
 * Saves each trip CSV the add-on sends into a "Van trips" folder in your Drive, and adds a row to the
 * "Van trip log" sheet in that folder (date, miles, minutes, mpg, maximum boost/temperatures, EGR, fault codes).
 *
 * Set up once (about 3 minutes) – see the add-on's Documentation tab, "Send trips to Google Drive".
 * Change KEY below to any long password and put the same text in the add-on's drive_key option.
 */
const KEY = 'change-me-to-a-long-random-password';
const FOLDER = 'Van trips';
const SHEET = 'Van trip log';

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

function getFolder_(name) {
  const it = DriveApp.getFoldersByName(name);
  return it.hasNext() ? it.next() : DriveApp.createFolder(name);
}

const COLS = [
  ['Start', 'start'], ['Miles', 'miles'], ['Minutes', 'minutes'], ['Avg mph', 'avg_mph'], ['Max mph', 'max_mph'],
  ['MPG', 'mpg'], ['Fuel (L)', 'fuel_litres'], ['Max rpm', 'max_rpm'], ['Max boost (bar)', 'max_boost_bar'],
  ['Max coolant °C', 'max_coolant'], ['Max oil °C', 'max_oil'], ['Max hp', 'max_power_hp'],
  ['EGR', 'egr_verdict'], ['Stored codes', 'codes_stored'], ['Pending codes', 'codes_pending'],
];

function logTrip_(folder, s, url) {
  const files = folder.getFilesByName(SHEET);
  let ss;
  if (files.hasNext()) {
    ss = SpreadsheetApp.open(files.next());
  } else {
    ss = SpreadsheetApp.create(SHEET);
    DriveApp.getFileById(ss.getId()).moveTo(folder);
    ss.getSheets()[0].appendRow(COLS.map(c => c[0]).concat(['CSV']));
    ss.getSheets()[0].setFrozenRows(1);
  }
  const row = COLS.map(c => {
    const v = s[c[1]];
    return Array.isArray(v) ? v.join(' ') : (v === null || v === undefined ? '' : v);
  });
  ss.getSheets()[0].appendRow(row.concat([url]));
}

function reply(o) {
  return ContentService.createTextOutput(JSON.stringify(o)).setMimeType(ContentService.MimeType.JSON);
}
