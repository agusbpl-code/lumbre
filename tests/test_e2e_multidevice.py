"""End-to-end multi-device tests: Hub HTTP server, Kindle C99 CLI, and MCP 0.3.0."""
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.request import Request, urlopen

import app
import db as db_mod
import mcp_server
from fixtures import pdf as sample_pdf

REPO_ROOT = Path(__file__).resolve().parent.parent
KINDLE_SRC = REPO_ROOT / 'kindle' / 'lumbre_kindle.c'
PNG_MAGIC = b'\x89PNG\r\n\x1a\n'


class _DummyAuth:
    def status(self):
        return {'connected': False}

    def models(self):
        return []


class MultiDeviceE2ETests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._cc = shutil.which('cc') or shutil.which('gcc')
        cls._bin_tmp = None
        cls.kindle_bin = None
        if cls._cc:
            cls._bin_tmp = tempfile.TemporaryDirectory()
            bin_path = Path(cls._bin_tmp.name) / 'lumbre_kindle'
            res = subprocess.run(
                [cls._cc, '-std=c99', '-O2', '-Wall', '-Wextra', '-Werror', str(KINDLE_SRC), '-o', str(bin_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode != 0:
                cls._bin_tmp.cleanup()
                cls._bin_tmp = None
                raise RuntimeError(f'Failed to compile lumbre_kindle.c:\n{res.stderr}')
            cls.kindle_bin = str(bin_path)

    @classmethod
    def tearDownClass(cls):
        if cls._bin_tmp is not None:
            cls._bin_tmp.cleanup()
            cls._bin_tmp = None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data_dir = self.root / 'data'
        self.library_dir = self.root / 'libros'
        self.memory_dir = self.root / 'memoria'
        self.notebooks_dir = self.root / 'notebooks'
        for d in (self.data_dir, self.library_dir, self.memory_dir, self.notebooks_dir):
            d.mkdir(parents=True, exist_ok=True)

        self._orig_app = (app.DATA, app.DB_PATH, app.LIBRARY, app.MEMORY_DIR, app.NOTEBOOKS_DIR)
        self._env_keys = ('LECTOR_DATA', 'LECTOR_LIBRARY', 'LECTOR_MEMORY', 'LECTOR_NOTEBOOKS')
        self._orig_env = {k: os.environ.get(k) for k in self._env_keys}

        os.environ['LECTOR_DATA'] = str(self.data_dir)
        os.environ['LECTOR_LIBRARY'] = str(self.library_dir)
        os.environ['LECTOR_MEMORY'] = str(self.memory_dir)
        os.environ['LECTOR_NOTEBOOKS'] = str(self.notebooks_dir)

        app.DATA = self.data_dir
        app.DB_PATH = self.data_dir / 'library.sqlite3'
        app.LIBRARY = self.library_dir
        app.MEMORY_DIR = self.memory_dir
        app.NOTEBOOKS_DIR = self.notebooks_dir
        self.server = None
        self.thread = None
        app.initialize()

        # Import a real PDF into the isolated library (backdate mtime past SETTLE_SECONDS).
        pdf_path = self.library_dir / 'ensayo_prueba.pdf'
        pdf_path.write_bytes(sample_pdf())
        settled_ts = time.time() - 60
        os.utime(pdf_path, (settled_ts, settled_ts))
        imported = app.refresh_library()
        self.assertGreaterEqual(imported, 1)

        with app.database() as conn:
            row = conn.execute("SELECT id, book FROM books WHERE id != 'demo' ORDER BY rowid DESC LIMIT 1").fetchone()
        self.assertIsNotNone(row)
        self.book_id = row[0]
        self.book_meta = json.loads(row[1])
        self.assertEqual(self.book_meta['kind'], 'pdf')

        self.server = app.ReusableThreadingHTTPServer(('127.0.0.1', 0), app.Handler)
        self.server.hub_mode = True
        self.server.run_mode = 'headless'
        self.server.hub_url = ''
        self.server.device_id = 'e2e-hub'
        self.server.auth = _DummyAuth()
        self.base = f'http://127.0.0.1:{self.server.server_port}'
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

        self.mcp_kwargs = dict(
            data_dir=self.data_dir,
            library_dir=self.library_dir,
            memory_dir=self.memory_dir,
            notebooks_dir=self.notebooks_dir,
        )

    def tearDown(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=3)
        db_mod.close_all(app.DB_PATH)
        app.DATA, app.DB_PATH, app.LIBRARY, app.MEMORY_DIR, app.NOTEBOOKS_DIR = self._orig_app
        for k, v in self._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        app._invalidate_catalog_cache()
        self.tmp.cleanup()

    def _http_get(self, path):
        with urlopen(self.base + path, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode('utf-8'))

    def _http_post(self, path, payload):
        req = Request(
            self.base + path,
            json.dumps(payload).encode('utf-8'),
            {'Content-Type': 'application/json'},
            method='POST',
        )
        with urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode('utf-8'))

    def _run_kindle(self, *args, token=None):
        self.assertIsNotNone(self.kindle_bin, 'Compilador C requerido para pruebas de cliente Kindle')
        env = os.environ.copy()
        if token is None:
            env.pop('LUMBRE_HUB_TOKEN', None)
        else:
            env['LUMBRE_HUB_TOKEN'] = token
        return subprocess.run(
            [self.kindle_bin, self.base, *args],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            env=env,
        )

    def _mcp(self, method, params=None, msg_id=1):
        msg = {'jsonrpc': '2.0', 'id': msg_id, 'method': method}
        if params is not None:
            msg['params'] = params
        return mcp_server.handle_message(msg, **self.mcp_kwargs)

    @unittest.skipUnless(shutil.which('cc') or shutil.which('gcc'), 'Compilador C requerido')
    def test_kindle_cli_missing_args_print_usage(self):
        cases = [
            ('pull',),
            ('ack',),
            ('ack', 'item123'),
            ('sync',),
            ('sync', self.book_id),
            ('page',),
            ('page', self.book_id),
        ]
        for args in cases:
            with self.subTest(args=args):
                res = self._run_kindle(*args)
                self.assertNotEqual(res.returncode, 0, msg=f'expected non-zero for {args}')
                self.assertIn('Uso:', res.stderr, msg=f'missing usage for {args}: {res.stderr!r}')
                self.assertNotIn('Comando desconocido', res.stderr, msg=f'bad error for {args}: {res.stderr!r}')

    @unittest.skipUnless(shutil.which('cc') or shutil.which('gcc'), 'Compilador C requerido')
    def test_kindle_cli_hub_end_to_end(self):
        # 1. status
        st = self._run_kindle('status')
        self.assertEqual(st.returncode, 0, msg=st.stderr)
        status_payload = json.loads(st.stdout)
        self.assertEqual(status_payload['service'], 'lumbre')
        self.assertEqual(status_payload['mode'], 'headless')

        # 2. sync + pull round-trip
        sy = self._run_kindle('sync', self.book_id, '2', '1')
        self.assertEqual(sy.returncode, 0, msg=sy.stderr)
        synced = json.loads(sy.stdout)
        self.assertTrue(synced.get('updated_at'))

        pl = self._run_kindle('pull', self.book_id)
        self.assertEqual(pl.returncode, 0, msg=pl.stderr)
        states = json.loads(pl.stdout)['states']
        kindle_states = [s for s in states if s['device_id'] == 'kindle' and s['book_id'] == self.book_id]
        self.assertEqual(len(kindle_states), 1)
        self.assertEqual(kindle_states[0]['page'], 2)
        self.assertEqual(kindle_states[0]['position'], 1)
        self.assertEqual(kindle_states[0]['updated_at'], synced['updated_at'])

        # 3. queue + ack round-trip
        code_q, queued = self._http_post(
            '/api/devices/kindle/queue',
            {'book_id': self.book_id, 'title': self.book_meta['title']},
        )
        self.assertEqual(code_q, 201)
        expected_item_id = queued['id']

        q_proc = self._run_kindle('queue')
        self.assertEqual(q_proc.returncode, 0, msg=q_proc.stderr)
        queue_items = json.loads(q_proc.stdout)['queue']
        matched = [item for item in queue_items if item['id'] == expected_item_id]
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0]['status'], 'pending')

        ack_proc = self._run_kindle('ack', expected_item_id, 'downloaded')
        self.assertEqual(ack_proc.returncode, 0, msg=ack_proc.stderr)
        self.assertTrue(json.loads(ack_proc.stdout)['ok'])

        _, pending_after = self._http_get('/api/devices/kindle/queue?status=pending')
        self.assertFalse(any(i['id'] == expected_item_id for i in pending_after['queue']))
        _, downloaded_after = self._http_get('/api/devices/kindle/queue?status=downloaded')
        self.assertTrue(any(i['id'] == expected_item_id for i in downloaded_after['queue']))

        # 4. e-ink page PNG fetch
        if shutil.which('pdftoppm'):
            out_png = self.root / 'page1.png'
            pg = self._run_kindle('page', self.book_id, '1', '600', str(out_png))
            self.assertEqual(pg.returncode, 0, msg=pg.stderr)
            png_bytes = out_png.read_bytes()
            self.assertTrue(png_bytes.startswith(PNG_MAGIC))
            self.assertGreater(len(png_bytes), 500)

    @unittest.skipUnless(shutil.which('cc') or shutil.which('gcc'), 'Compilador C requerido')
    def test_kindle_cli_hub_bearer_auth(self):
        token = 'lumbre-test-secret-0123456789'
        self.server.hub_mode = True
        self.server.hub_token = token

        # Without token -> HTTP 401 and non-zero exit mentioning LUMBRE_HUB_TOKEN.
        no_auth = self._run_kindle('status')
        self.assertNotEqual(no_auth.returncode, 0)
        self.assertIn('401', no_auth.stderr)
        self.assertIn('LUMBRE_HUB_TOKEN', no_auth.stderr)

        # Wrong token -> HTTP 401.
        bad_auth = self._run_kindle('status', token='wrong-token')
        self.assertNotEqual(bad_auth.returncode, 0)
        self.assertIn('401', bad_auth.stderr)

        # CRLF token -> rejected locally with exit code 2 before connecting.
        crlf_auth = self._run_kindle('status', token='abc\r\nX-Injected: 1')
        self.assertEqual(crlf_auth.returncode, 2)
        self.assertIn('LUMBRE_HUB_TOKEN', crlf_auth.stderr)

        # Valid token -> status, sync, pull, and page succeed.
        st = self._run_kindle('status', token=token)
        self.assertEqual(st.returncode, 0, msg=st.stderr)
        self.assertEqual(json.loads(st.stdout)['service'], 'lumbre')

        sy = self._run_kindle('sync', self.book_id, '2', '3', token=token)
        self.assertEqual(sy.returncode, 0, msg=sy.stderr)
        synced = json.loads(sy.stdout)
        self.assertTrue(synced.get('updated_at'))

        pl = self._run_kindle('pull', self.book_id, token=token)
        self.assertEqual(pl.returncode, 0, msg=pl.stderr)
        states = json.loads(pl.stdout)['states']
        kindle_states = [s for s in states if s['device_id'] == 'kindle' and s['book_id'] == self.book_id]
        self.assertEqual(len(kindle_states), 1)
        self.assertEqual(kindle_states[0]['page'], 2)
        self.assertEqual(kindle_states[0]['position'], 3)
        self.assertEqual(kindle_states[0]['updated_at'], synced['updated_at'])

        if shutil.which('pdftoppm'):
            out_png = self.root / 'page1_auth.png'
            pg = self._run_kindle('page', self.book_id, '1', '600', str(out_png), token=token)
            self.assertEqual(pg.returncode, 0, msg=pg.stderr)
            png_bytes = out_png.read_bytes()
            self.assertTrue(png_bytes.startswith(PNG_MAGIC))
            self.assertGreater(len(png_bytes), 500)

    @unittest.skipUnless(shutil.which('cc') or shutil.which('gcc'), 'Compilador C requerido')
    def test_cross_mode_kindle_hub_mcp_coherence(self):
        # Seed reading state from Kindle CLI against the live hub.
        sy = self._run_kindle('sync', self.book_id, '2', '1')
        self.assertEqual(sy.returncode, 0, msg=sy.stderr)
        synced = json.loads(sy.stdout)

        # Initialize MCP 0.3.0 against the exact same data directory.
        init = self._mcp('initialize', {})
        self.assertEqual(init['result']['serverInfo']['name'], 'lumbre')
        self.assertEqual(init['result']['serverInfo']['version'], '0.3.0')

        # Read lumbre://catalog and confirm imported PDF appears.
        cat_resp = self._mcp('resources/read', {'uri': 'lumbre://catalog'}, msg_id=2)
        cat_payload = json.loads(cat_resp['result']['contents'][0]['text'])
        ids = {item['id'] for item in cat_payload['catalog']}
        self.assertIn(self.book_id, ids)

        # Confirm MCP sees Kindle reading state written through the HTTP hub.
        state_resp = self._mcp(
            'tools/call',
            {'name': 'get_reading_state', 'arguments': {'book_id': self.book_id, 'device_id': 'kindle'}},
            msg_id=3,
        )
        state_res = state_resp['result']
        self.assertFalse(state_res['isError'])
        mcp_states = json.loads(state_res['content'][0]['text'])['states']
        self.assertEqual(len(mcp_states), 1)
        self.assertEqual(mcp_states[0]['page'], 2)
        self.assertEqual(mcp_states[0]['position'], 1)
        self.assertEqual(mcp_states[0]['updated_at'], synced['updated_at'])

        # Add an annotation via MCP and confirm the HTTP hub sees it.
        quote = 'La primera frase.'
        note = 'Idea clave compartida entre Kindle, Hub y MCP.'
        ann_resp = self._mcp(
            'tools/call',
            {
                'name': 'add_annotation',
                'arguments': {
                    'book_id': self.book_id,
                    'fragment_idx': 0,
                    'page': 1,
                    'quote': quote,
                    'note': note,
                    'color': 'cyan',
                    'source': 'agent',
                },
            },
            msg_id=4,
        )
        self.assertFalse(ann_resp['result']['isError'])
        created_ann = json.loads(ann_resp['result']['content'][0]['text'])

        code_ann, hub_anns = self._http_get(f'/books/{self.book_id}/annotations')
        self.assertEqual(code_ann, 200)
        matched_anns = [a for a in hub_anns['annotations'] if a['id'] == created_ann['id']]
        self.assertEqual(len(matched_anns), 1)
        self.assertEqual(matched_anns[0]['quote'], quote)
        self.assertEqual(matched_anns[0]['note'], note)

        # Export study pack via MCP with notebook write and verify hub sees the notebook.
        pack_resp = self._mcp(
            'tools/call',
            {
                'name': 'export_study_pack',
                'arguments': {'book_id': self.book_id, 'write_to_notebook': True},
            },
            msg_id=5,
        )
        self.assertFalse(pack_resp['result']['isError'])
        pack = json.loads(pack_resp['result']['content'][0]['text'])
        self.assertGreaterEqual(pack['annotations_count'], 1)
        self.assertGreaterEqual(pack['reading_states_count'], 1)
        self.assertIn(quote, pack['markdown'])
        self.assertIn(note, pack['markdown'])
        self.assertIn('kindle', pack['markdown'])
        self.assertIn('notebook', pack)
        self.assertTrue(Path(pack['notebook']['path']).is_file())

        code_nb, hub_nbs = self._http_get('/api/sync/notebooks')
        self.assertEqual(code_nb, 200)
        nb_names = {n['name'] for n in hub_nbs['notebooks']}
        self.assertIn(pack['notebook']['name'], nb_names)


if __name__ == '__main__':
    unittest.main()
