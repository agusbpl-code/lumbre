"""Tests for opt-in LUMBRE_HUB_TOKEN auth, sync lock contention, cache refresh, backup gate, and lock-free subprocesses."""
import io
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.parse import parse_qs, unquote, urlsplit
from urllib.request import Request, urlopen

import annotations as annotations_mod
import app
import backup as backup_mod
import books as books_mod
import db as db_mod
import memory as memory_mod
import notebooks as notebooks_mod
import opds as opds_mod
import stats as stats_mod


class _DummyAuth:
    def status(self):
        return {'connected': False}

    def models(self):
        return []


class HubAuthAndLockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._orig = (app.DATA, app.DB_PATH, app.LIBRARY, app.MEMORY_DIR, app.NOTEBOOKS_DIR)
        app.DATA = self.root / 'data'
        app.DB_PATH = app.DATA / 'library.sqlite3'
        app.LIBRARY = self.root / 'libros'
        app.MEMORY_DIR = self.root / 'memoria'
        app.NOTEBOOKS_DIR = self.root / 'notebooks'
        app.LIBRARY.mkdir(parents=True, exist_ok=True)
        app.initialize()

        self.server = app.ReusableThreadingHTTPServer(('127.0.0.1', 0), app.Handler)
        self.server.hub_mode = True
        self.server.hub_token = ''
        self.server.run_mode = 'headless'
        self.server.hub_url = ''
        self.server.device_id = 'hub-auth-test'
        self.server.auth = _DummyAuth()
        self.base = f'http://127.0.0.1:{self.server.server_port}'
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        db_mod.close_all(app.DB_PATH)
        app.read_book.cache_clear()
        app.book_pdf.cache_clear()
        app._invalidate_catalog_cache()
        app._invalidate_status_disk_cache()
        app._clear_page_etag_cache()
        opds_mod.clear_caches()
        books_mod.DEFAULT_PAGE_CACHE.clear()
        app.DATA, app.DB_PATH, app.LIBRARY, app.MEMORY_DIR, app.NOTEBOOKS_DIR = self._orig
        self.tmp.cleanup()

    def _req(self, path, method='GET', body=None, headers=None):
        hdrs = dict(headers or {})
        data = body
        if isinstance(body, dict):
            data = json.dumps(body).encode('utf-8')
            hdrs.setdefault('Content-Type', 'application/json')
        req = Request(self.base + path, data=data, headers=hdrs, method=method)
        return urlopen(req, timeout=10)

    def test_token_validation_and_main_exit_code_2(self):
        self.assertEqual(app._validate_hub_token(''), '')
        self.assertEqual(app._validate_hub_token(None), '')
        valid_tok = 'A-Za-z0-9._~+/=-!@#$%^&*()'
        self.assertEqual(app._validate_hub_token(valid_tok), valid_tok)
        self.assertEqual(len(app._validate_hub_token('x' * 256)), 256)

        bad_tokens = [
            'has space',
            ' leading',
            'trailing\n',
            'tab\there',
            '   ',
            'non-ascii-é',
            'ctrl\x00char',
            'ctrl\x07char',
            'x' * 257,
        ]
        for bad in bad_tokens:
            with self.subTest(bad=repr(bad)):
                with self.assertRaises(ValueError):
                    app._validate_hub_token(bad)
                if '\x00' in bad:
                    continue
                with mock.patch.dict(os.environ, {'LUMBRE_HUB_TOKEN': bad}), \
                     mock.patch('sys.argv', ['app.py', '--hub', '--port', '0']), \
                     mock.patch('sys.stderr', new_callable=io.StringIO):
                    with self.assertRaises(SystemExit) as ctx:
                        app.main()
                    self.assertEqual(ctx.exception.code, 2)

    def test_open_hub_when_token_unset(self):
        self.server.hub_mode = True
        self.server.hub_token = ''
        with self._req('/api/status') as resp:
            self.assertEqual(resp.status, 200)
            self.assertTrue(json.loads(resp.read().decode('utf-8'))['ok'])

        host = f'127.0.0.1:{self.server.server_port}'
        with self._req(
            '/api/sync/state',
            method='POST',
            body={'book_id': 'demo', 'device_id': 'tablet', 'position': 1},
            headers={'Origin': f'https://{host}'},
        ) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(json.loads(resp.read().decode('utf-8'))['position'], 1)

    def test_hub_mode_enforces_bearer_token_and_https_origin(self):
        token = 'super-secret-hub-token-123'
        self.server.hub_mode = True
        self.server.hub_token = token
        host = f'127.0.0.1:{self.server.server_port}'

        invalid_headers = [
            {},
            {'Authorization': 'Bearer wrong-token'},
            {'Authorization': 'Bearer'},
            {'Authorization': 'Bearer '},
            {'Authorization': f'Bearer  {token}'},
            {'Authorization': f'Bearer {token} extra'},
            {'Authorization': f'Basic {token}'},
            {'Authorization': f'Token {token}'},
            {'Authorization': 'Bearer non-ascii-ñ'},
        ]
        for hdrs in invalid_headers:
            with self.subTest(headers=hdrs):
                with self.assertRaises(HTTPError) as ctx:
                    self._req('/api/status', headers=hdrs)
                exc = ctx.exception
                try:
                    self.assertEqual(exc.code, 401)
                    self.assertEqual(exc.headers.get('WWW-Authenticate'), 'Bearer realm="lumbre"')
                    payload = json.loads(exc.read().decode('utf-8'))
                    self.assertEqual(payload.get('error'), 'Token de hub requerido o inválido.')
                finally:
                    exc.close()

        # Valid Bearer token succeeds on GET and POST (including https://{host} Origin)
        with self._req('/api/status', headers={'Authorization': f'Bearer {token}'}) as resp:
            self.assertEqual(resp.status, 200)
            self.assertTrue(json.loads(resp.read().decode('utf-8'))['ok'])

        with self._req(
            '/api/sync/state',
            method='POST',
            body={'book_id': 'demo', 'device_id': 'phone', 'position': 2},
            headers={
                'Authorization': f'Bearer {token}',
                'Origin': f'https://{host}',
            },
        ) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(json.loads(resp.read().decode('utf-8'))['position'], 2)

        # Spoofed Origin is still rejected with 403
        with self.assertRaises(HTTPError) as ctx:
            self._req(
                '/api/sync/state',
                method='POST',
                body={'book_id': 'demo', 'position': 0},
                headers={
                    'Authorization': f'Bearer {token}',
                    'Origin': 'https://evil.example',
                },
            )
        self.assertEqual(ctx.exception.code, 403)
        ctx.exception.close()

    def test_device_mode_unaffected_by_hub_token_env(self):
        self.server.hub_mode = False
        self.server.hub_token = 'env-hub-token'
        with mock.patch.dict(os.environ, {'LUMBRE_HUB_TOKEN': 'env-hub-token'}):
            with self._req('/api/status') as resp:
                self.assertEqual(resp.status, 200)
                self.assertTrue(json.loads(resp.read().decode('utf-8'))['ok'])
            with self._req('/books') as resp:
                self.assertEqual(resp.status, 200)
                self.assertIsInstance(json.loads(resp.read().decode('utf-8')), list)

    def _start_auth_mock_hub(self, expected_token):
        auth_headers = []
        entered_sync = threading.Event()
        release_sync = threading.Event()

        class AuthHubHandler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def _send(self, code, payload, extra_headers=None):
                raw = json.dumps(payload, ensure_ascii=False).encode('utf-8')
                self.send_response(code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                for k, v in (extra_headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)

            def _check_auth(self):
                hdr = self.headers.get('Authorization')
                auth_headers.append((self.command, urlsplit(self.path).path, hdr))
                if expected_token and hdr != f'Bearer {expected_token}':
                    self._send(
                        401,
                        {'error': 'Token de hub requerido o inválido.'},
                        {'WWW-Authenticate': 'Bearer realm="lumbre"'},
                    )
                    return False
                return True

            def do_GET(self):
                if not self._check_auth():
                    return
                parsed = urlsplit(self.path)
                if parsed.path == '/api/sync/memory':
                    entered_sync.set()
                    release_sync.wait(timeout=5.0)
                    return self._send(200, {'deltas': [], 'latest_seq': 0})
                if parsed.path == '/api/sync/state':
                    return self._send(200, {'states': []})
                if parsed.path == '/api/sync/notebooks':
                    return self._send(200, {'notebooks': [{'name': 'remoto.md', 'size': 10, 'mtime': 1}]})
                if parsed.path.startswith('/api/sync/notebooks/'):
                    name = unquote(parsed.path.removeprefix('/api/sync/notebooks/'))
                    if name == 'remoto.md':
                        return self._send(200, {'name': name, 'content': '---\ntitle: "Remoto"\n---\n\nHola\n'})
                    return self._send(404, {'error': 'not found'})
                return self._send(404, {'error': 'not found'})

            def do_POST(self):
                if not self._check_auth():
                    return
                length = int(self.headers.get('Content-Length', '0'))
                body = json.loads(self.rfile.read(length).decode('utf-8')) if length else {}
                parsed = urlsplit(self.path)
                if parsed.path == '/api/sync/memory':
                    deltas = body.get('deltas', [])
                    return self._send(200, {'applied': len(deltas), 'unchanged': 0, 'latest_seq': len(deltas)})
                if parsed.path == '/api/sync/state':
                    states = body.get('states', [])
                    return self._send(200, {'applied': len(states), 'states': states})
                if parsed.path == '/api/sync/notebooks':
                    return self._send(200, {'name': body.get('name', ''), 'status': 'added'})
                if parsed.path == '/api/sync/stats':
                    return self._send(200, {
                        'device': body.get('device', 'dev'),
                        'books_upserted': len(body.get('books') or []),
                        'events_added': len(body.get('page_events') or []),
                    })
                return self._send(404, {'error': 'not found'})

        srv = ThreadingHTTPServer(('127.0.0.1', 0), AuthHubHandler)
        thr = threading.Thread(target=srv.serve_forever, daemon=True)
        thr.start()
        self.addCleanup(lambda: (release_sync.set(), srv.shutdown(), srv.server_close(), thr.join(timeout=2)))
        return f'http://127.0.0.1:{srv.server_port}', auth_headers, entered_sync, release_sync

    def test_sync_with_hub_forwards_bearer_token_and_handles_contention(self):
        token = 'sync-bearer-xyz'
        hub_url, auth_headers, entered_sync, release_sync = self._start_auth_mock_hub(token)

        with app.database() as conn:
            memory_mod.apply_delta(conn, app.MEMORY_DIR, {
                'id': 'loc-auth-1', 'scope': 'dudas', 'op': 'append', 'device_id': 'pc', 'content': 'Delta con token',
            })
            stats_mod.sync_reading_state(conn, 'demo', 'pc', position=1, page=1, percent=25.0)
            stats_mod.ingest_stats(conn, {
                'device': 'pc',
                'books': [{
                    'md5': 'stat-auth-1', 'title': 'Libro', 'authors': 'Autor',
                    'pages': 100, 'current_page': 10, 'percent_finished': 10.0,
                    'total_read_time': 60, 'total_read_pages': 10, 'last_open': 1700000000,
                }],
                'page_events': [{'md5': 'stat-auth-1', 'page': 1, 'start_time': 1700000001, 'duration': 30}],
            })
        notebooks_mod.sync_notebook_content(app.NOTEBOOKS_DIR, 'local.md', '---\ntitle: "Local"\n---\n\nNota\n')

        results = {}

        def run_first():
            results['first'] = app._sync_with_hub(hub_url)

        with mock.patch.dict(os.environ, {'LUMBRE_HUB_TOKEN': token}):
            t1 = threading.Thread(target=run_first)
            t1.start()
            self.assertTrue(entered_sync.wait(timeout=5.0))
            # Concurrent call must fail fast with sync_in_progress
            contention = app._sync_with_hub(hub_url)
            self.assertEqual(contention, {'ok': False, 'reason': 'sync_in_progress'})
            release_sync.set()
            t1.join(timeout=5.0)

        self.assertTrue(results['first']['ok'])
        self.assertGreaterEqual(len(auth_headers), 7)
        for method, path, hdr in auth_headers:
            with self.subTest(method=method, path=path):
                self.assertEqual(hdr, f'Bearer {token}')
        seen_paths = {(m, p) for m, p, _ in auth_headers}
        self.assertIn(('POST', '/api/sync/memory'), seen_paths)
        self.assertIn(('GET', '/api/sync/memory'), seen_paths)
        self.assertIn(('POST', '/api/sync/state'), seen_paths)
        self.assertIn(('GET', '/api/sync/state'), seen_paths)
        self.assertIn(('GET', '/api/sync/notebooks'), seen_paths)
        self.assertIn(('GET', '/api/sync/notebooks/remoto.md'), seen_paths)
        self.assertIn(('POST', '/api/sync/notebooks'), seen_paths)
        self.assertIn(('POST', '/api/sync/stats'), seen_paths)

    def test_post_sync_state_refreshes_catalog_cache_with_lww_winner(self):
        demo = app.read_book('demo')
        max_pos = len(demo['parts']) - 1
        self.assertGreaterEqual(max_pos, 1)

        # Warm /books cache
        with self._req('/books') as resp:
            initial = next(item for item in json.loads(resp.read().decode('utf-8')) if item['id'] == 'demo')
        self.assertEqual(initial['position'], 0)

        # Single POST advances cached position
        with self._req(
            '/api/sync/state',
            method='POST',
            body={
                'book_id': 'demo',
                'device_id': 'tablet',
                'position': max_pos,
                'page': demo['parts'][max_pos]['page'],
                'percent': 100.0,
                'updated_at': '2030-05-01T14:00:00+02:00',  # 12:00 UTC (winner)
            },
        ) as resp:
            self.assertEqual(resp.status, 200)
        cached_after_single = next(item for item in app._list_catalog() if item['id'] == 'demo')
        self.assertEqual(cached_after_single['position'], max_pos)

        # Single POST with older UTC instant must NOT regress cached position
        with self._req(
            '/api/sync/state',
            method='POST',
            body={
                'book_id': 'demo',
                'device_id': 'kindle',
                'position': 0,
                'page': 1,
                'percent': 0.0,
                'updated_at': '2030-05-01T15:30:00+04:00',  # 11:30 UTC (older)
            },
        ) as resp:
            self.assertEqual(resp.status, 200)
        cached_after_older = next(item for item in app._list_catalog() if item['id'] == 'demo')
        self.assertEqual(cached_after_older['position'], max_pos)

        # Batch POST with newer winner first and older state second keeps winning position in cache
        with self._req(
            '/api/sync/state',
            method='POST',
            body={
                'states': [
                    {
                        'book_id': 'demo',
                        'device_id': 'phone',
                        'position': 1,
                        'page': 1,
                        'percent': 50.0,
                        'updated_at': '2031-01-01T12:00:00Z',
                    },
                    {
                        'book_id': 'demo',
                        'device_id': 'ereader',
                        'position': 0,
                        'page': 1,
                        'percent': 0.0,
                        'updated_at': '2025-01-01T00:00:00Z',
                    },
                ]
            },
        ) as resp:
            self.assertEqual(resp.status, 200)
        with self._req('/books') as resp:
            cached_after_batch = next(item for item in json.loads(resp.read().decode('utf-8')) if item['id'] == 'demo')
        self.assertEqual(cached_after_batch['position'], 1)

    def test_concurrent_backup_and_restore_serialized_and_clears_narration(self):
        with self._req('/api/backup') as resp:
            self.assertEqual(resp.status, 200)
            seed_zip = resp.read()

        entered_backup = threading.Event()
        release_backup = threading.Event()
        orig_backup = backup_mod.create_backup_zip
        state_flags = {'backup_active': False, 'restore_overlapped': False}

        def paused_backup(*args, **kwargs):
            state_flags['backup_active'] = True
            entered_backup.set()
            release_backup.wait(timeout=5.0)
            try:
                return orig_backup(*args, **kwargs)
            finally:
                state_flags['backup_active'] = False

        orig_restore = backup_mod.restore_backup_zip

        def checked_restore(*args, **kwargs):
            if state_flags['backup_active']:
                state_flags['restore_overlapped'] = True
            return orig_restore(*args, **kwargs)

        errors = []
        outcomes = {}

        def do_backup():
            try:
                with self._req('/api/backup') as resp:
                    outcomes['backup_status'] = resp.status
                    outcomes['backup_len'] = len(resp.read())
            except Exception as exc:
                errors.append(('backup', exc))

        def do_restore():
            try:
                with self._req(
                    '/api/restore',
                    method='POST',
                    body=seed_zip,
                    headers={'Content-Type': 'application/zip'},
                ) as resp:
                    outcomes['restore_status'] = resp.status
                    outcomes['restore_ok'] = json.loads(resp.read().decode('utf-8'))['ok']
            except Exception as exc:
                errors.append(('restore', exc))

        clear_spy = mock.Mock()
        with mock.patch.object(backup_mod, 'create_backup_zip', side_effect=paused_backup), \
             mock.patch.object(backup_mod, 'restore_backup_zip', side_effect=checked_restore), \
             mock.patch.object(app.NARRATION, 'clear', clear_spy, create=True):
            t_backup = threading.Thread(target=do_backup)
            t_backup.start()
            self.assertTrue(entered_backup.wait(timeout=5.0))
            t_restore = threading.Thread(target=do_restore)
            t_restore.start()
            # Give restore a moment to hit _db_write_gate() and block behind backup's read gate
            threading.Event().wait(0.1)
            release_backup.set()
            t_backup.join(timeout=5.0)
            t_restore.join(timeout=5.0)

        self.assertEqual(errors, [])
        self.assertFalse(state_flags['restore_overlapped'])
        self.assertEqual(outcomes.get('backup_status'), 200)
        self.assertGreater(outcomes.get('backup_len', 0), 0)
        self.assertEqual(outcomes.get('restore_status'), 200)
        self.assertTrue(outcomes.get('restore_ok'))
        clear_spy.assert_called_once()

    def test_subprocesses_run_outside_db_read_gate(self):
        gate_depths = []

        def spy_extract_toc(_name, _source):
            gate_depths.append(('extract_toc', getattr(app._DB_GATE_LOCAL, 'depth', 0)))
            return [{'title': 'Cap 1', 'page': 1, 'level': 0}]

        def spy_fragment_location(_src, _page, _quote, book_id=None):
            gate_depths.append(('bbox', getattr(app._DB_GATE_LOCAL, 'depth', 0)))
            return {'x': 1, 'y': 2, 'w': 3, 'h': 4}

        pdf_file = app.LIBRARY / 'lockcheck.pdf'
        pdf_file.write_bytes(b'%PDF-1.4\n%fake\n')
        fake_book = {
            'id': 'a' * 64,
            'title': 'Lock Check',
            'kind': 'pdf',
            'pages': 1,
            'parts': [{'page': 1, 'text': 'Primera frase del libro.'}],
        }

        # 1. refresh_library()
        with mock.patch.object(app.shelf, 'sync', side_effect=lambda _lib, _known, insert: (insert(fake_book, str(pdf_file)), 1)[1]), \
             mock.patch.object(books_mod, 'extract_toc', side_effect=spy_extract_toc):
            self.assertEqual(app.refresh_library(), 1)

        # 2. _get_book_toc() cache miss
        with app.database() as conn:
            conn.execute('UPDATE books SET book_toc = NULL WHERE id = ?', (fake_book['id'],))
        with mock.patch.object(books_mod, 'extract_toc', side_effect=spy_extract_toc):
            toc = app._get_book_toc(fake_book['id'], fake_book)
        self.assertEqual(toc, [{'title': 'Cap 1', 'page': 1, 'level': 0}])

        # 3. POST /import
        with mock.patch.object(app, 'extract', return_value=fake_book), \
             mock.patch.object(books_mod, 'extract_toc', side_effect=spy_extract_toc):
            with self._req(
                '/import',
                method='POST',
                body=b'%PDF-1.4\n%fake\n',
                headers={'X-Book-Name': 'lockcheck.pdf'},
            ) as resp:
                self.assertEqual(resp.status, 200)

        # 4. POST /books/<id>/annotations
        with mock.patch.object(annotations_mod, 'book_fragment_location', side_effect=spy_fragment_location):
            with self._req(
                f'/books/{fake_book["id"]}/annotations',
                method='POST',
                body={'fragment_idx': 0, 'page': 1, 'quote': 'Primera frase del libro.'},
            ) as resp:
                self.assertEqual(resp.status, 201)
                self.assertEqual(json.loads(resp.read().decode('utf-8'))['rect'], {'x': 1, 'y': 2, 'w': 3, 'h': 4})

        # 5. POST /ask highlight
        with mock.patch.object(annotations_mod, 'book_fragment_location', side_effect=spy_fragment_location):
            with self._req(
                '/ask',
                method='POST',
                body={'id': fake_book['id'], 'position': 0, 'question': 'subraya esto en amarillo'},
            ) as resp:
                self.assertEqual(resp.status, 200)
                ask_res = json.loads(resp.read().decode('utf-8'))
                self.assertTrue(ask_res['created_annotations'])
                self.assertEqual(ask_res['created_annotations'][0]['rect'], {'x': 1, 'y': 2, 'w': 3, 'h': 4})

        self.assertEqual(len(gate_depths), 5)
        for label, depth in gate_depths:
            with self.subTest(label=label):
                self.assertEqual(depth, 0)


if __name__ == '__main__':
    unittest.main()
