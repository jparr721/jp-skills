#!/usr/bin/env python3
"""Serve the newest agent-written HTML screen and record page events.

Python standard library only. One session directory holds:
  screens/      HTML files the agent writes; the newest one is served
  events.jsonl  one JSON object per page event, appended
  server-info   the startup JSON line
"""
import argparse
import datetime
import hmac
import http.server
import json
import mimetypes
import os
import secrets
import signal
import threading
import time
import urllib.parse
from pathlib import Path

MAX_EVENT_BYTES = 64 * 1024

HELPER = """<script>
(function () {
  var key = new URLSearchParams(location.search).get('key') || '';
  var q = '?key=' + encodeURIComponent(key);
  window.jpui = {
    send: function (data) {
      return fetch('/event' + q, {method: 'POST',
        headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)});
    }
  };
  document.addEventListener('click', function (e) {
    var el = e.target.closest('[data-event]');
    if (!el) return;
    var data = {action: el.getAttribute('data-event')};
    if (el.hasAttribute('data-value')) data.value = el.getAttribute('data-value');
    jpui.send(data).then(function () { el.setAttribute('data-sent', ''); });
  });
  document.addEventListener('submit', function (e) {
    var form = e.target;
    if (!form.hasAttribute('data-event')) return;
    e.preventDefault();
    var data = {action: form.getAttribute('data-event'), fields: {}};
    new FormData(form).forEach(function (v, k) { data.fields[k] = String(v); });
    jpui.send(data).then(function () { form.setAttribute('data-sent', ''); });
  });
  var seen = null;
  setInterval(function () {
    fetch('/version' + q).then(function (r) { return r.text(); }).then(function (v) {
      if (seen === null) seen = v; else if (v !== seen) location.reload();
    }).catch(function () {});
  }, 1500);
})();
</script>"""

FRAME = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Agent page</title>
<style>
:root { color-scheme: light dark; }
body { font: 16px/1.5 system-ui, sans-serif; max-width: 960px; margin: 2rem auto; padding: 0 1rem; }
button, [data-event] { cursor: pointer; }
button { font: inherit; padding: .5rem 1rem; border-radius: 8px; border: 1px solid #8884; }
[data-sent] { outline: 2px solid #3a7; }
</style></head><body>
%s
</body></html>"""


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat().replace('+00:00', 'Z')


class Session:
    def __init__(self, root, key):
        self.root = root
        self.screens = root / 'screens'
        self.events = root / 'events.jsonl'
        self.key = key
        self.lock = threading.Lock()
        self.last_activity = time.monotonic()

    def newest(self):
        files = [p for p in self.screens.glob('*.html') if p.is_file()]
        return max(files, key=lambda p: (p.stat().st_mtime_ns, p.name)) if files else None

    def version(self):
        p = self.newest()
        return f'{p.name}:{p.stat().st_mtime_ns}' if p else 'empty'

    def render(self):
        p = self.newest()
        if p is None:
            return FRAME % '<p>Waiting for the agent to write a screen.</p>' + HELPER
        html = p.read_text(encoding='utf-8', errors='replace')
        head = html.lstrip()[:20].lower()
        if not (head.startswith('<!doctype') or head.startswith('<html')):
            html = FRAME % html
        idx = html.lower().rfind('</body>')
        return html[:idx] + HELPER + html[idx:] if idx >= 0 else html + HELPER

    def record(self, data):
        p = self.newest()
        line = json.dumps({'at': now(), 'screen': p.name if p else None, 'data': data})
        with self.lock, open(self.events, 'a', encoding='utf-8') as f:
            f.write(line + '\n')


def make_handler(session):
    class Handler(http.server.BaseHTTPRequestHandler):
        timeout = 10

        def log_message(self, *args):
            pass

        def authorized(self, query):
            given = urllib.parse.parse_qs(query).get('key', [''])[0]
            return hmac.compare_digest(given.encode(), session.key.encode())

        def reply(self, code, body=b'', ctype='text/plain; charset=utf-8'):
            self.send_response(code)
            self.send_header('Content-Type', ctype)
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            url = urllib.parse.urlsplit(self.path)
            if not self.authorized(url.query):
                return self.reply(403, b'missing or wrong key')
            if url.path == '/version':
                return self.reply(200, session.version().encode())
            session.last_activity = time.monotonic()
            if url.path == '/':
                return self.reply(200, session.render().encode(), 'text/html; charset=utf-8')
            if url.path.startswith('/files/'):
                name = urllib.parse.unquote(url.path[len('/files/'):])
                target = (session.screens / name).resolve()
                if target.is_file() and target.is_relative_to(session.screens.resolve()):
                    ctype = mimetypes.guess_type(target.name)[0] or 'application/octet-stream'
                    return self.reply(200, target.read_bytes(), ctype)
            return self.reply(404, b'not found')

        def do_POST(self):
            url = urllib.parse.urlsplit(self.path)
            if not self.authorized(url.query):
                return self.reply(403, b'missing or wrong key')
            if url.path != '/event':
                return self.reply(404, b'not found')
            try:
                length = int(self.headers.get('Content-Length', ''))
            except ValueError:
                return self.reply(411, b'length required')
            if length < 0 or length > MAX_EVENT_BYTES:
                return self.reply(413, b'event too large')
            try:
                data = json.loads(self.rfile.read(length) or b'null')
            except ValueError:
                return self.reply(400, b'body is not JSON')
            if not isinstance(data, dict):
                return self.reply(400, b'event must be a JSON object')
            session.last_activity = time.monotonic()
            session.record(data)
            return self.reply(204)

    return Handler


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--session-dir', required=True)
    ap.add_argument('--host', default='127.0.0.1')
    ap.add_argument('--url-host', default='localhost')
    ap.add_argument('--port', type=int, default=0)
    ap.add_argument('--idle-timeout-minutes', type=float, default=240)
    args = ap.parse_args()

    os.umask(0o077)
    root = Path(args.session_dir).resolve()
    (root / 'screens').mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    (root / 'server-stopped').unlink(missing_ok=True)
    key_file = root / 'key'
    if not key_file.exists():
        fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as f:
            f.write(secrets.token_urlsafe(24))
    session = Session(root, key_file.read_text().strip())

    server = http.server.ThreadingHTTPServer((args.host, args.port), make_handler(session))
    port = server.server_address[1]
    info = {'type': 'server-started', 'port': port, 'pid': os.getpid(),
            'key': session.key, 'url': f'http://{args.url_host}:{port}/?key={session.key}',
            'screen_dir': str(session.screens), 'events': str(session.events),
            'started_at': now()}
    info_file = root / 'server-info'
    fd = os.open(info_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(json.dumps(info) + '\n')
    print(json.dumps(info), flush=True)

    def idle_watch():
        while True:
            time.sleep(min(30, args.idle_timeout_minutes * 15))
            if time.monotonic() - session.last_activity > args.idle_timeout_minutes * 60:
                server.shutdown()
                return

    threading.Thread(target=idle_watch, daemon=True).start()
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(
        target=server.shutdown, daemon=True).start())
    try:
        server.serve_forever()
    finally:
        (root / 'server-stopped').write_text(now() + '\n')


if __name__ == '__main__':
    main()
