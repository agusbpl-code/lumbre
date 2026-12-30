import fcntl
import http.client
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


ROOT = Path(__file__).resolve().parents[1]


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            self.port = sock.getsockname()[1]
        for name in ('actions.py', 'annotations.py', 'backup.py', 'books.py', 'chatgpt.py', 'db.py', 'lookup.py', 'memory.py', 'narration.py', 'notebooks.py', 'opds.py', 'providers.py', 'shelf.py', 'stats.py', 'voice.py'):
            shutil.copy2(ROOT / name, self.root)
        for name in ('app.py', 'lector'):
            (self.root / name).write_text((ROOT / name).read_text().replace('8765', str(self.port)))
        (self.root / 'lector').chmod(0o700)
        python = self.root / '.venv/bin/python'
        python.parent.mkdir(parents=True)
        python.symlink_to(sys.executable)
        self.browser_log = self.root / 'browser-url'
        browser = self.root / 'chromium'
        browser.write_text('#!/bin/sh\nprintf "%s\\n%s\\n" "$1" "$$" > "$BROWSER_LOG"\n')
        browser.chmod(0o700)
        self.env = dict(os.environ, PATH=f'{self.root}:{os.environ["PATH"]}',
                        LECTOR_DATA=str(self.root / 'data'), BROWSER_LOG=str(self.browser_log))
        self.env.pop('LECTOR_PORT', None)

    def occupy_default(self):
        requests = []

        class Decoy(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                requests.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{}')

        server = self.enterContext(ThreadingHTTPServer(('0.0.0.0', self.port), Decoy))
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.02})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return requests

    def launch_desktop(self):
        server = self.enterContext(subprocess.Popen(
            ['./lector'], cwd=self.root, env=self.env, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE))
        self.addCleanup(self.stop, server)
        for _ in range(120):
            if self.browser_log.exists() and len(lines := self.browser_log.read_text().splitlines()) == 2:
                arg, browser_pid = lines
                match = re.fullmatch(r'--app=http://127\.0\.0\.1:(\d+)', arg)
                self.assertIsNotNone(match, arg)
                if not Path(f'/proc/{browser_pid}').exists():
                    return server, int(match[1])
            try:
                server.wait(timeout=0.05)
            except subprocess.TimeoutExpired:
                continue
            self.fail(f'Launcher exited before opening Chromium: {server.communicate()}')
        self.fail('Launcher did not open Chromium')

    @staticmethod
    def stop(server):
        if server.poll() is None:
            server.terminate()
            server.wait(timeout=5)

    def expect_library(self, port):
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
        try:
            conn.request('GET', '/books/demo')
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            self.assertIn(b'Una pregunta cambia la lectura', response.read())
        finally:
            conn.close()

    def test_free_default_survives_chromium_command_exit(self):
        server, port = self.launch_desktop()
        self.assertEqual(port, self.port)
        self.expect_library(port)
        self.stop(server)
        with self.assertRaises(ConnectionRefusedError):
            socket.create_connection(('127.0.0.1', port), timeout=1)

    def test_busy_default_does_not_use_decoy_readiness(self):
        requests = self.occupy_default()
        _, port = self.launch_desktop()
        self.assertNotEqual(port, self.port)
        self.expect_library(port)
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
        try:
            conn.request('GET', '/books/demo', headers={'Host': f'127.0.0.1:{self.port}'})
            self.assertEqual(conn.getresponse().status, 403)
            conn.close()
            conn.request('POST', '/progress', body='{}',
                         headers={'Origin': f'http://127.0.0.1:{self.port}'})
            self.assertEqual(conn.getresponse().status, 403)
        finally:
            conn.close()
        self.assertEqual(requests, [])

    def test_explicit_collision_does_not_fall_back(self):
        requests = self.occupy_default()
        for args, env in [
            ([], dict(self.env, LECTOR_PORT=str(self.port))),
            (['--servidor', '--port', str(self.port)], self.env),
        ]:
            with self.subTest(args=args):
                result = subprocess.run(['./lector', *args], cwd=self.root, env=env,
                                        capture_output=True, text=True, timeout=7)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f'El puerto {self.port} está ocupado.', result.stderr)
                self.assertNotIn('Traceback', result.stderr)
                self.assertFalse(self.browser_log.exists())
        self.assertEqual(requests, [])

    def test_busy_library_does_not_open_chromium(self):
        data = Path(self.env['LECTOR_DATA'])
        data.mkdir()
        with (data / 'instance.lock').open('w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            result = subprocess.run(['./lector'], cwd=self.root, env=self.env,
                                    capture_output=True, text=True, timeout=7)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Ya hay un lector usando esta biblioteca.', result.stderr)
        self.assertFalse(self.browser_log.exists())
