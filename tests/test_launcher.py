import json
import os
import shutil
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ('lux-server', 'app.py', 'mcp_server.py'):
            shutil.copy2(ROOT / name, self.root / name)
        for name in (
            'actions.py', 'annotations.py', 'backup.py', 'books.py', 'chatgpt.py',
            'db.py', 'lookup.py', 'memory.py', 'narration.py', 'notebooks.py',
            'opds.py', 'providers.py', 'shelf.py', 'stats.py', 'voice.py',
        ):
            shutil.copy2(ROOT / name, self.root / name)
        (self.root / 'lux-server').chmod(0o755)
        self.env = {
            **os.environ,
            'LECTOR_DATA': str(self.root / 'data'),
            'LECTOR_PORT': '',
            'PYTHONDONTWRITEBYTECODE': '1',
        }

    def test_help_shows_usage(self):
        result = subprocess.run(
            ['./lux-server', '--help'],
            cwd=self.root,
            env=self.env,
            text=True,
            capture_output=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn('--mcp', result.stdout)
        self.assertIn('lux-server', result.stdout)

    def test_mcp_mode_responds_to_initialize_and_ping(self):
        requests = '\n'.join([
            json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {}}),
            json.dumps({'jsonrpc': '2.0', 'id': 2, 'method': 'ping', 'params': {}}),
        ]) + '\n'
        result = subprocess.run(
            ['./lux-server', '--mcp'],
            cwd=self.root,
            env=self.env,
            input=requests,
            text=True,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = [json.loads(line) for line in result.stdout.strip().splitlines() if line.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]['id'], 1)
        self.assertIn('serverInfo', lines[0]['result'])
        self.assertEqual(lines[1]['id'], 2)
        self.assertEqual(lines[1]['result'], {})

    def test_explicit_port_collision_fails_cleanly(self):
        sock = self.enterContext(socket.socket())
        sock.bind(('127.0.0.1', 0))
        sock.listen()
        port = sock.getsockname()[1]
        result = subprocess.run(
            ['./lux-server', '--host', '127.0.0.1', '--port', str(port)],
            cwd=self.root,
            env=self.env,
            text=True,
            capture_output=True,
            timeout=5,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f'El puerto {port} está ocupado.', result.stderr)
