"""Sends each finished trip off the Pi: to Google Drive (through a small Apps Script web app you own) or to a
private GitHub repository. Trips wait in a queue and go when there's internet, so a trip that ends with no
signal is sent later (next time the van has a connection)."""
import base64
import gzip
import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger('van_obd')


class Uploader:
    def __init__(self, opts, folder, data_dir, say):
        self.mode = opts.get('upload') or 'none'
        self.opts = opts
        self.dir = folder
        self.say = say
        self.queue_file = os.path.join(data_dir, 'upload_queue.json')
        self.queue = self._load()
        self.next_try = 0
        self.wait = 60
        self.problem = ''
        if self.mode == 'google_drive' and not opts.get('drive_url'):
            self.say('Upload to Google Drive is on, but drive_url is empty – trips stay on the Pi.')
            self.mode = 'none'
        if self.mode == 'github' and not (opts.get('github_repo') and opts.get('github_token')):
            self.say('Upload to GitHub is on, but github_repo or github_token is empty – trips stay on the Pi.')
            self.mode = 'none'

    @property
    def on(self):
        return self.mode != 'none'

    def _load(self):
        try:
            with open(self.queue_file) as f:
                return json.load(f)
        except Exception:
            return []

    def _save(self):
        os.makedirs(os.path.dirname(self.queue_file), exist_ok=True)
        with open(self.queue_file, 'w') as f:
            json.dump(self.queue, f)

    def add(self, summary):
        if not self.on or not summary:
            return
        self.queue = [q for q in self.queue if q['file'] != summary['file']] + [summary]
        self._save()
        self.next_try = 0   # try straight away

    def pending(self):
        return [q['file'] for q in self.queue]

    def step(self):
        """Send what's waiting (blocking; run in an executor). Returns the list of files sent."""
        if not self.on or not self.queue or time.monotonic() < self.next_try:
            return []
        sent = []
        for item in list(self.queue):
            path = os.path.join(self.dir, item['file'])
            if not os.path.exists(path):   # deleted by hand: nothing to send
                self.queue.remove(item)
                continue
            try:
                link = self._drive(path, item) if self.mode == 'google_drive' else self._github(path, item)
            except Exception as e:
                msg = _why(e)
                if msg != self.problem:   # say each different problem once, not every minute
                    self.say(f"Trip upload waiting ({msg}); it will retry.")
                    self.problem = msg
                self.next_try = time.monotonic() + self.wait
                self.wait = min(self.wait * 2, 1800)
                break
            self.queue.remove(item)
            self._save()
            self.problem, self.wait = '', 60
            item['uploaded'] = link
            sent.append(item)
        self._save()
        return sent

    # ----- Google Drive: POST to the Apps Script web app, which saves the file and adds a row to a sheet -----
    def _drive(self, path, item):
        with open(path, 'rb') as f:
            raw = f.read()
        body = json.dumps({'key': self.opts.get('drive_key') or '', 'name': item['file'],
                           'gz': base64.b64encode(gzip.compress(raw)).decode(), 'summary': item}).encode()
        req = urllib.request.Request(self.opts['drive_url'], data=body, headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(req, timeout=120) as r:   # Apps Script answers via a redirect; urllib follows it
            text = r.read().decode('utf-8', 'replace')
        try:
            reply = json.loads(text)
        except ValueError:
            raise RuntimeError('Google Drive script gave an unexpected reply – check drive_url is the /exec web app link')
        if not reply.get('ok'):
            raise RuntimeError('Google Drive script said: ' + str(reply.get('error', 'no reason given')))
        return reply.get('url', 'Google Drive')

    # ----- GitHub: one commit per trip into a private repository -----
    def _github(self, path, item):
        repo = self.opts['github_repo'].strip().removeprefix('https://github.com/').strip('/')
        folder = (self.opts.get('github_folder') or 'trips').strip('/')
        when = item.get('start', '')[:7] or time.strftime('%Y-%m')   # trips/2026-12/van-trip-….csv
        dest = '/'.join(p for p in (folder, when, item['file']) if p)
        url = f"{os.environ.get('VAN_GITHUB_API', 'https://api.github.com')}/repos/{repo}/contents/{urllib.parse.quote(dest)}"
        with open(path, 'rb') as f:
            content = base64.b64encode(f.read()).decode()
        hdr = {'Authorization': f"Bearer {self.opts['github_token'].strip()}", 'Accept': 'application/vnd.github+json',
               'User-Agent': 'van-obd-addon', 'Content-Type': 'application/json'}
        body = {'message': f"Trip {item.get('headline', item['file'])}", 'content': content}
        sha = self._github_sha(url, hdr)   # sending the same trip again replaces it rather than failing
        if sha:
            body['sha'] = sha
        req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=hdr, method='PUT')
        with urllib.request.urlopen(req, timeout=120) as r:
            reply = json.load(r)
        return reply.get('content', {}).get('html_url', 'GitHub')

    def _github_sha(self, url, hdr):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=hdr), timeout=30) as r:
                return json.load(r).get('sha')
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise


def _why(e):
    if isinstance(e, urllib.error.HTTPError):
        hint = {401: 'token or key not accepted', 403: 'not allowed – check the token can write to the repo',
                404: 'repository or script not found'}.get(e.code, '')
        return f'HTTP {e.code}' + (f' – {hint}' if hint else '')
    if isinstance(e, urllib.error.URLError):
        return 'no internet'
    return str(e)
