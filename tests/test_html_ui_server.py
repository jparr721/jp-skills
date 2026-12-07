"""Behavior checks for the jp-html-ui local page server."""
from pathlib import Path
import http.client
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
SERVE = ROOT / 'skills/jp-html-ui/scripts/serve.py'


class HtmlUiServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.session = Path(self.tmp.name)
        self.proc = subprocess.Popen(
            [sys.executable, '-I', str(SERVE), '--session-dir', str(self.session),
             '--port', '0', '--idle-timeout-minutes', '1'],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.info = json.loads(self.proc.stdout.readline())
        self.base = f"http://127.0.0.1:{self.info['port']}"
        self.key = self.info['key']

    def tearDown(self):
        self.proc.terminate()
        self.proc.wait(5)
        self.proc.stdout.close()
        self.proc.stderr.close()
        self.tmp.cleanup()

    def get(self, path, key=True):
        sep = '&' if '?' in path else '?'
        url = self.base + path + (f'{sep}key={self.key}' if key else '')
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status, r.read().decode()

    def post_event(self, body, key=True):
        url = self.base + '/event' + (f'?key={self.key}' if key else '')
        req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                     headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status

    def test_startup_reports_url_with_key_and_writes_server_info(self):
        self.assertEqual(self.info['type'], 'server-started')
        self.assertIn(f"?key={self.key}", self.info['url'])
        self.assertTrue(self.info['url'].startswith('http://localhost:'))
        stored = json.loads((self.session / 'server-info').read_text())
        self.assertEqual(stored['port'], self.info['port'])
        self.assertTrue(Path(self.info['screen_dir']).is_dir())

    def test_requests_without_key_are_rejected(self):
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.get('/', key=False)
        self.assertEqual(cm.exception.code, 403)
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.post_event({'action': 'x'}, key=False)
        self.assertEqual(cm.exception.code, 403)
        self.assertFalse((self.session / 'events.jsonl').exists())

    def test_serves_newest_screen_and_wraps_fragments(self):
        screens = Path(self.info['screen_dir'])
        (screens / 'a.html').write_text('<h2>First</h2>')
        time.sleep(0.05)
        (screens / 'b.html').write_text('<h2>Second</h2>')
        _, body = self.get('/')
        self.assertIn('<h2>Second</h2>', body)
        self.assertIn('<!DOCTYPE html>', body)
        self.assertIn('jpui.send', body)

    def test_full_documents_are_served_with_helper_injected(self):
        screens = Path(self.info['screen_dir'])
        (screens / 'full.html').write_text(
            '<!DOCTYPE html><html><head><title>Mine</title></head><body>Own</body></html>')
        _, body = self.get('/')
        self.assertIn('<title>Mine</title>', body)
        self.assertIn('jpui.send', body)
        self.assertEqual(body.count('<!DOCTYPE html>'), 1)

    def test_events_append_as_jsonl_with_screen_and_timestamp(self):
        screens = Path(self.info['screen_dir'])
        (screens / 'pick.html').write_text('<button>A</button>')
        self.assertEqual(self.post_event({'action': 'choose', 'value': 'A'}), 204)
        self.assertEqual(self.post_event({'action': 'choose', 'value': 'B'}), 204)
        lines = (self.session / 'events.jsonl').read_text().splitlines()
        events = [json.loads(line) for line in lines]
        self.assertEqual([e['data']['value'] for e in events], ['A', 'B'])
        self.assertTrue(all(e['screen'] == 'pick.html' for e in events))
        self.assertTrue(all(e['at'].endswith('Z') for e in events))

    def test_non_object_and_oversized_events_are_rejected(self):
        for body in (['list'], 'x' * 70000):
            with self.assertRaises(urllib.error.HTTPError) as cm:
                self.post_event(body)
            self.assertIn(cm.exception.code, (400, 413))
        self.assertFalse((self.session / 'events.jsonl').exists())

    def test_version_endpoint_changes_when_a_screen_is_added(self):
        _, before = self.get('/version')
        (Path(self.info['screen_dir']) / 'next.html').write_text('<p>x</p>')
        _, after = self.get('/version')
        self.assertNotEqual(before, after)

    def test_path_traversal_is_blocked(self):
        (self.session / 'secret.txt').write_text('nope')
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.get('/files/../secret.txt')
        self.assertEqual(cm.exception.code, 404)

    def raw_post(self, length_header):
        conn = http.client.HTTPConnection('127.0.0.1', self.info['port'], timeout=3)
        conn.putrequest('POST', f'/event?key={self.key}')
        conn.putheader('Content-Length', length_header)
        conn.endheaders()
        status = conn.getresponse().status
        conn.close()
        return status

    def test_secret_files_are_private(self):
        for name in ('key', 'server-info'):
            mode = stat.S_IMODE((self.session / name).stat().st_mode)
            self.assertEqual(mode & 0o077, 0, name)

    def test_bad_content_length_is_rejected(self):
        self.assertEqual(self.raw_post('abc'), 411)
        self.assertEqual(self.raw_post('-1'), 413)
        self.assertFalse((self.session / 'events.jsonl').exists())

    def test_invalid_utf8_screen_still_renders(self):
        (Path(self.info['screen_dir']) / 'bad.html').write_bytes(b'\xff\xfe<p>bad</p>')
        status, body = self.get('/')
        self.assertEqual(status, 200)
        self.assertIn('bad', body)

    def test_sigterm_writes_server_stopped(self):
        os.kill(self.proc.pid, signal.SIGTERM)
        self.proc.wait(5)
        self.assertTrue((self.session / 'server-stopped').exists())


class IdleTimeoutTests(unittest.TestCase):
    def test_version_polling_does_not_keep_server_alive(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.Popen(
                [sys.executable, '-I', str(SERVE), '--session-dir', tmp,
                 '--idle-timeout-minutes', '0.02'],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                info = json.loads(proc.stdout.readline())
                url = f"http://127.0.0.1:{info['port']}/version?key={info['key']}"
                deadline = time.monotonic() + 6
                while proc.poll() is None and time.monotonic() < deadline:
                    try:
                        urllib.request.urlopen(url, timeout=1).read()
                    except OSError:
                        pass
                    time.sleep(0.2)
                self.assertIsNotNone(proc.poll(), 'server ignored idle timeout')
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(5)
                proc.stdout.close()
                proc.stderr.close()


if __name__ == '__main__':
    unittest.main()
