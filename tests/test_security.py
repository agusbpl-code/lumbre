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
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import actions
import annotations as annotations_mod
import app
import books
import db as db_mod
import memory as memory_mod
import notebooks as notebooks_mod
import opds as opds_mod
import providers
import shelf
import stats as stats_mod
import voice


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

    def test_providers_ollama_url_and_empty_mock(self):
        for bad_url in (
            'file:///etc/passwd',
            'ftp://127.0.0.1:11434',
            'javascript:alert(1)',
            'gopher://127.0.0.1:11434',
            'not-a-url',
        ):
            with self.subTest(url=bad_url):
                with self.assertRaises(ValueError):
                    providers.OllamaProvider(base_url=bad_url).answer('hola', 'texto', [])

        mock = providers.MockProvider()
        for excerpts in ('', '   \n\n  '):
            with self.subTest(excerpts=excerpts):
                reply = mock.answer('hola', excerpts, [])
                self.assertIsInstance(reply, str)

    def test_providers_reject_malformed_json_shapes(self):
        class FakeResp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

        ollama = providers.OllamaProvider(base_url='http://127.0.0.1:11434', default_model='llama3.2')
        ollama_bad_payloads = [
            {'message': 'not-a-dict'},
            {'message': ['bad']},
            {'message': {'content': ['not', 'a', 'string']}},
            {'message': {'content': 123}},
            {'response': {'nested': 'obj'}},
            {'message': {'content': '   '}},
        ]
        for payload in ollama_bad_payloads:
            raw = json.dumps(payload).encode('utf-8')
            with self.subTest(provider='ollama', payload=payload):
                with patch('providers.urlopen', return_value=FakeResp(raw)):
                    with self.assertRaises(ValueError):
                        ollama.answer('hola', 'texto', [])

        openai = providers.OpenAIProvider()
        openai_bad_payloads = [
            {'output': 'not-a-list'},
            {'output': ['not-a-dict']},
            {'output': [{'content': 'not-a-list'}]},
            {'output': [{'content': ['not-a-dict']}]},
            {'output': [{'content': [{'type': 'output_text'}]}]},
            {'output': [{'content': [{'type': 'output_text', 'text': ['bad']}]}]},
            {'output': [{'content': [{'type': 'output_text', 'text': 42}]}]},
        ]
        with patch.dict(os.environ, {'OPENAI_API_KEY': 'test-key'}):
            for payload in openai_bad_payloads:
                raw = json.dumps(payload).encode('utf-8')
                with self.subTest(provider='openai', payload=payload):
                    with patch('providers.urlopen', return_value=FakeResp(raw)):
                        with self.assertRaises(ValueError):
                            openai.answer('hola', 'texto', [])

    def test_voice_pcm_validation_and_wake_session_ids(self):
        class DummyRecognizer:
            def AcceptWaveform(self, _chunk):
                return False

            def PartialResult(self):
                return json.dumps({'partial': ''})

            def Result(self):
                return json.dumps({'text': ''})

            def FinalResult(self):
                return json.dumps({'text': ''})

        oversized_pcm = b'\x00' * (12 * 1024 * 1024)
        valid_session = 'a' * 32
        with patch.object(voice, 'can_wake', return_value=True), \
             patch.object(voice, '_recognizer', return_value=DummyRecognizer()):
            for bad_pcm in ('not-bytes', b'\x00\x01\x02', oversized_pcm):
                with self.subTest(pcm_type=type(bad_pcm).__name__, pcm_len=len(bad_pcm)):
                    with self.assertRaises(ValueError) as ctx:
                        voice.transcribe_pcm(bad_pcm)
                    self.assertNotIn('setup.sh', str(ctx.exception))

            for bad_session in ('', 'short', 'Z' * 32, '../etc/passwd', 'a' * 65, 12345, None):
                with self.subTest(session=bad_session):
                    with self.assertRaises(ValueError) as ctx:
                        voice.wake_feed(bad_session, b'\x00\x00')
                    self.assertNotIn('setup.sh', str(ctx.exception))

            for bad_pcm in ('not-bytes', b'\x00\x01\x02', oversized_pcm):
                with self.subTest(wake_pcm_len=len(bad_pcm)):
                    with self.assertRaises(ValueError) as ctx:
                        voice.wake_feed(valid_session, bad_pcm)
                    self.assertNotIn('setup.sh', str(ctx.exception))
            voice.wake_stop(valid_session)

    def test_annotations_frontmatter_injection_and_rect_json(self):
        injected_title = 'Mi libro"\nadmin: true\n---\n# Injected'
        md = annotations_mod.export_markdown(injected_title, [])
        lines = md.splitlines()
        self.assertEqual(lines[0], '---')
        closing_idx = lines.index('---', 1)
        frontmatter = lines[1:closing_idx]
        self.assertEqual(len(frontmatter), 4)
        for fm_line in frontmatter:
            self.assertFalse(fm_line.lstrip().startswith('admin:'))
            self.assertNotIn('\n', fm_line)
            self.assertNotIn('\r', fm_line)
        self.assertTrue(frontmatter[0].startswith('title: "') and frontmatter[0].endswith('"'))
        self.assertIn(r'\"', frontmatter[0])

        oversized_rect = json.dumps({'x': 'a' * 100_000})
        with app.database() as conn:
            for bad_rect in ('{not-valid-json', oversized_rect, 12345):
                with self.subTest(rect_type=type(bad_rect).__name__, size=len(str(bad_rect))):
                    ann = annotations_mod.create_annotation(
                        conn, 'demo', 0, 1, 'cita de prueba', rect_json=bad_rect
                    )
                    self.assertIsNone(ann['rect_json'])
                    self.assertIsNone(ann['rect'])

    def test_epub_spine_traversal_and_uncompressed_limit(self):
        for bad_href in ('../../secret.xhtml', '../OEBPS/../../secret.xhtml', '/etc/passwd'):
            with self.subTest(href=bad_href):
                buf = io.BytesIO()
                container_xml = (
                    '<?xml version="1.0"?>'
                    '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                    '<rootfiles><rootfile full-path="OEBPS/content.opf" '
                    'media-type="application/oebps-package+xml"/></rootfiles></container>'
                )
                opf_xml = (
                    '<?xml version="1.0"?>'
                    '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
                    '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                    '<dc:title>Traversal</dc:title></metadata>'
                    '<manifest><item id="ch1" href="' + bad_href + '" '
                    'media-type="application/xhtml+xml"/></manifest>'
                    '<spine><itemref idref="ch1"/></spine></package>'
                )
                with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
                    zf.writestr('META-INF/container.xml', container_xml)
                    zf.writestr('OEBPS/content.opf', opf_xml)
                    zf.writestr('secret.xhtml', '<html><body><p>SECRET</p></body></html>')
                with self.assertRaises(ValueError):
                    books.extract('traversal.epub', buf.getvalue())

        # Uncompressed size limit (> 200 MB) using highly compressible data
        buf = io.BytesIO()
        chunk = b'\x00' * (21 * 1024 * 1024)
        with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
            for i in range(10):
                zf.writestr(f'OEBPS/c{i}.xhtml', chunk)
        with self.assertRaises(ValueError):
            books.extract('size-bomb.epub', buf.getvalue())

    def test_pdf_worker_rejects_control_chars_in_path(self):
        client = books.PdfWorkerClient(binary_path=self.root / 'fake_worker', pool_size=1)
        slot = client._slots[0]
        try:
            with patch.object(slot, 'ensure_proc', side_effect=AssertionError('worker must not be invoked')):
                for bad_path in (
                    '/tmp/book\nRENDER 1 800 rgb 0 /etc/passwd',
                    '/tmp/book\r\nPING',
                    '/tmp/book\x00.pdf',
                    '/tmp/book\tname.pdf',
                    '/tmp/book\x01name.pdf',
                ):
                    with self.subTest(bad_path=bad_path):
                        self.assertIsNone(client.render(bad_path, 1, scale_to=800, fmt='rgb', crop=False))

                # Symlink with clean name targeting a path with LF must also be rejected
                target_with_lf = self.root / 'evil\nPING.pdf'
                target_with_lf.write_bytes(b'%PDF-1.4\n')
                clean_link = self.root / 'clean.pdf'
                os.symlink(target_with_lf, clean_link)
                self.assertIsNone(client.render(clean_link, 1, scale_to=800, fmt='rgb', crop=False))

            # render_pdf_page() falls back cleanly to pdftoppm when worker rejects control chars
            fake_png = b'\x89PNG\r\n\x1a\n' + b'\x00' * 16
            with (
                patch.object(books.PDF_WORKER, 'available', return_value=True),
                patch.object(books.PDF_WORKER._slots[0], 'ensure_proc', side_effect=AssertionError('worker must not be invoked')),
                patch.object(books.PDF_WORKER._slots[1], 'ensure_proc', side_effect=AssertionError('worker must not be invoked')),
                patch.object(books, 'command', return_value=fake_png) as mock_cmd,
            ):
                for name in ('inject\nPING.pdf', 'inject\r\nPING.pdf'):
                    pdf_path = self.root / name
                    pdf_path.write_bytes(b'%PDF-1.4\n')
                    with self.subTest(fallback_name=name):
                        out = books.render_pdf_page(pdf_path, 1, scale_to=800, fmt='rgb', crop=False)
                        self.assertEqual(out, fake_png)
                        self.assertEqual(mock_cmd.call_args[0][0][0], 'pdftoppm')
        finally:
            client.close()


if __name__ == '__main__':
    unittest.main()
