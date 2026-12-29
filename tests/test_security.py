"""Strict security & fuzzing test suite for Lumbre."""
import io
import json
import os
import random
import string
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import actions
import app
import books
import db as db_mod
import memory as memory_mod
import notebooks as notebooks_mod
import opds as opds_mod
import shelf
import stats as stats_mod


class SecurityAuditTests(unittest.TestCase):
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
        self.server.hub_mode = False
        self.server.run_mode = 'hub-gui'
        self.server.hub_url = ''
        self.server.device_id = 'sec-test'

        class DummyAuth:
            def status(self):
                return {'connected': False}

            def models(self):
                return []

        self.server.auth = DummyAuth()
        self.base = f'http://127.0.0.1:{self.server.server_port}'
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        db_mod.close_all(app.DB_PATH)
        app.DATA, app.DB_PATH, app.LIBRARY, app.MEMORY_DIR, app.NOTEBOOKS_DIR = self._orig
        self.tmp.cleanup()

    def test_path_traversal_and_symlink_escape_blocked(self):
        for bad_path in (
            '/download/../../etc/passwd',
            '/download/%2e%2e/secret.pdf',
            '/cover/../secret.epub',
            '/api/sync/notebooks/../../etc/passwd',
            '/api/sync/notebooks/.hidden.md',
        ):
            with self.assertRaises(HTTPError) as ctx:
                urlopen(self.base + bad_path, timeout=5)
            self.assertIn(ctx.exception.code, (400, 403, 404))
            ctx.exception.close()

        # Symlink inside library pointing outside must be rejected
        secret = self.root / 'outside-secret.pdf'
        secret.write_bytes(b'%PDF-1.4\n%secret\n')
        link = app.LIBRARY / 'escape.pdf'
        os.symlink(secret, link)
        with self.assertRaises(ValueError):
            opds_mod.resolve_library_file(app.LIBRARY, 'escape.pdf')
        self.assertNotIn(link, list(shelf.candidates(app.LIBRARY)))

    def test_host_and_origin_spoofing_rejected(self):
        req = Request(self.base + '/config', headers={'Host': 'evil.example'})
        with self.assertRaises(HTTPError) as ctx:
            urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 403)
        ctx.exception.close()

        req_csrf = Request(
            self.base + '/api/sync/state',
            json.dumps({'book_id': 'demo', 'position': 1}).encode('utf-8'),
            headers={'Content-Type': 'application/json', 'Origin': 'http://evil.example'},
            method='POST',
        )
        with self.assertRaises(HTTPError) as ctx:
            urlopen(req_csrf, timeout=5)
        self.assertEqual(ctx.exception.code, 403)
        ctx.exception.close()

    def test_fts5_and_sql_injection_resilience(self):
        payloads = [
            '" OR 1=1 --',
            "'; DROP TABLE books; --",
            '***',
            'NEAR(a b',
            '""""""',
            'hola\x00mundo',
            'a' * 5000,
        ]
        with app.database() as conn:
            for q in payloads:
                self.assertIsInstance(db_mod.search_fts(conn, q), list)
                self.assertIsInstance(memory_mod.search_memory(conn, q), list)
            # Table must remain intact
            count = conn.execute('SELECT COUNT(*) FROM books').fetchone()[0]
            self.assertGreaterEqual(count, 1)

    def test_corrupt_pdf_epub_and_zip_bomb_rejected(self):
        with self.assertRaises(ValueError):
            books.extract('bad.pdf', b'%PDF-1.4\ntruncated-garbage')
        with self.assertRaises(ValueError):
            books.extract('bad.epub', b'not-a-zip-archive')

        # Synthetic EPUB zip bomb: fake header claiming > 200 MB uncompressed (via entry count limit)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_STORED) as zf:
            for i in range(10005):
                zf.writestr(f'f{i}.txt', b'x')
        with self.assertRaises(ValueError):
            books.extract('bomb.epub', buf.getvalue())

    def test_deterministic_fuzzing_parsers(self):
        rng = random.Random(42)
        alphabet = string.printable + 'áéíóúñ¿¡«»—\x00\x07'
        for _ in range(100):
            sample = ''.join(rng.choice(alphabet) for _ in range(rng.randint(0, 300)))
            res = actions.parse_local_command(sample, book={'id': 'demo', 'title': 'Demo', 'kind': 'demo', 'pages': 3, 'parts': [{'page': 1, 'text': 'x'}]})
            self.assertIsInstance(res, tuple)
            self.assertEqual(len(memory_mod.normalize_hash(sample)), 64)
            merged = notebooks_mod.merge_notebook_markdown(sample, sample)
            self.assertIsInstance(merged, str)
            dev = stats_mod.sanitize_device_name(sample)
            self.assertLessEqual(len(dev), 48)


if __name__ == '__main__':
    unittest.main()
