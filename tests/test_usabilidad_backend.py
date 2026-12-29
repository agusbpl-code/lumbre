"""Tests for page-full EPUB blocks, normalized PDF word boxes, table summary, and multi-provider config."""
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import app
import books as books_mod
import db as db_mod
import providers as providers_mod
from fixtures import epub, pdf


class _DummyAuth:
    def status(self):
        return {'connected': False}

    def models(self):
        return ['gpt-5-mini']

    def answer(self, question, excerpts, history, model=''):
        return f'chatgpt-ok:{model}'


class UsabilidadBackendTests(unittest.TestCase):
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
        self.server.device_id = 'usab-test'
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
        app._clear_page_etag_cache()
        app._clear_agy_models_cache()
        app._invalidate_catalog_cache()
        app.DATA, app.DB_PATH, app.LIBRARY, app.MEMORY_DIR, app.NOTEBOOKS_DIR = self._orig
        self.tmp.cleanup()

    def _get(self, path, headers=None):
        req = Request(self.base + path, headers=dict(headers or {}))
        with urlopen(req, timeout=10) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()

    def _post_json(self, path, payload):
        data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        req = Request(
            self.base + path,
            data=data,
            headers={'Content-Type': 'application/json', 'Origin': self.base},
            method='POST',
        )
        with urlopen(req, timeout=10) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()

    def _import_book(self, filename, raw_bytes):
        req = Request(
            self.base + '/import',
            data=raw_bytes,
            headers={
                'Content-Type': 'application/octet-stream',
                'X-Book-Name': filename,
                'Origin': self.base,
            },
            method='POST',
        )
        with urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode('utf-8'))['id']

    def test_page_blocks_returns_all_fragments_for_page_and_404_on_invalid(self):
        book_id = self._import_book('prueba.epub', epub())

        status, _, body = self._get(f'/books/{book_id}/page/1/blocks')
        self.assertEqual(status, 200)
        payload = json.loads(body.decode('utf-8'))
        self.assertEqual(payload['book_id'], book_id)
        self.assertEqual(payload['page'], 1)
        self.assertEqual(payload['pages'], 2)
        blocks = payload['blocks']
        self.assertEqual(len(blocks), 2)
        self.assertEqual([b['idx'] for b in blocks], [0, 1])
        self.assertEqual([b['text'] for b in blocks], ['Primer capítulo.', 'Otra frase.'])
        for blk in blocks:
            self.assertEqual(blk['page'], 1)
            self.assertIn('block_type', blk)
            self.assertIn('heading', blk)

        # Page 2 returns only chapter 2 with global fragment idx=2
        status2, _, body2 = self._get(f'/books/{book_id}/page/2/blocks')
        self.assertEqual(status2, 200)
        payload2 = json.loads(body2.decode('utf-8'))
        self.assertEqual(len(payload2['blocks']), 1)
        self.assertEqual(payload2['blocks'][0]['idx'], 2)
        self.assertEqual(payload2['blocks'][0]['text'], 'Segundo capítulo.')

        # Preserve heading/block_type metadata if stored by WP1
        rich_id = 'a' * 64
        rich_book = {
            'id': rich_id,
            'title': 'Con encabezados',
            'kind': 'epub',
            'pages': 1,
            'parts': [
                {'page': 1, 'text': 'Capítulo 1', 'block_type': 'heading', 'heading': 'Capítulo 1'},
                {'page': 1, 'text': 'Párrafo uno.', 'block_type': 'paragraph', 'heading': 'Capítulo 1'},
                {'page': 1, 'text': 'Col A | Col B', 'block_type': 'table', 'heading': 'Capítulo 1'},
            ],
        }
        with app.database() as conn:
            conn.execute('INSERT INTO books (id, book) VALUES (?, ?)', (rich_id, json.dumps(rich_book)))
        app.read_book.cache_clear()
        _, _, rich_body = self._get(f'/books/{rich_id}/page/1/blocks')
        rich_blocks = json.loads(rich_body.decode('utf-8'))['blocks']
        self.assertEqual([b['block_type'] for b in rich_blocks], ['heading', 'paragraph', 'table'])
        self.assertEqual(rich_blocks[0]['heading'], 'Capítulo 1')

        # 404 on out-of-range page and missing book
        for bad_path in (
            f'/books/{book_id}/page/0/blocks',
            f'/books/{book_id}/page/3/blocks',
            f'/books/{"f" * 64}/page/1/blocks',
        ):
            with self.assertRaises(HTTPError) as ctx:
                self._get(bad_path)
            self.assertEqual(ctx.exception.code, 404)
            ctx.exception.close()

    @unittest.skipUnless(shutil.which('pdftotext'), 'Poppler requerido')
    def test_page_words_normalized_pdf_and_etag_and_404_non_pdf(self):
        pdf_id = self._import_book('prueba.pdf', pdf())
        epub_id = self._import_book('prueba.epub', epub())

        status, headers, body = self._get(f'/books/{pdf_id}/page/1/words')
        self.assertEqual(status, 200)
        etag = headers.get('ETag')
        self.assertTrue(etag)
        payload = json.loads(body.decode('utf-8'))
        self.assertEqual(payload['book_id'], pdf_id)
        self.assertEqual(payload['page'], 1)
        self.assertGreater(payload['width'], 0)
        self.assertGreater(payload['height'], 0)
        words = payload['words']
        self.assertGreaterEqual(len(words), 6)
        texts = [w['text'] for w in words]
        self.assertIn('primera', texts)
        self.assertIn('segunda', texts)
        for w in words:
            for key in ('text', 'x', 'y', 'w', 'h', 'line'):
                self.assertIn(key, w)
            self.assertGreaterEqual(w['x'], 0.0)
            self.assertLessEqual(w['x'], 1.0)
            self.assertGreaterEqual(w['y'], 0.0)
            self.assertLessEqual(w['y'], 1.0)
            self.assertGreaterEqual(w['w'], 0.0)
            self.assertLessEqual(w['x'] + w['w'], 1.000001)
            self.assertGreaterEqual(w['h'], 0.0)
            self.assertLessEqual(w['y'] + w['h'], 1.000001)
            self.assertIsInstance(w['line'], int)

        # Conditional GET returns 304 Not Modified
        with self.assertRaises(HTTPError) as ctx304:
            self._get(f'/books/{pdf_id}/page/1/words', headers={'If-None-Match': etag})
        self.assertEqual(ctx304.exception.code, 304)
        ctx304.exception.close()

        # Guarded path uses books.page_words_normalized when present
        fake_norm = {
            'width': 612.0,
            'height': 792.0,
            'words': [{'text': 'Hola', 'x': 0.1, 'y': 0.2, 'w': 0.15, 'h': 0.03, 'line': 0, 'block': 0}],
        }
        with patch.object(books_mod, 'page_words_normalized', return_value=fake_norm, create=True) as mock_norm:
            status_n, _, body_n = self._get(f'/books/{pdf_id}/page/1/words')
            self.assertEqual(status_n, 200)
            mock_norm.assert_called_once()
            parsed_n = json.loads(body_n.decode('utf-8'))
            self.assertEqual(parsed_n['words'], fake_norm['words'])

        # 404 on non-PDF (EPUB, demo), out-of-range page, and missing book
        for bad_path in (
            f'/books/{epub_id}/page/1/words',
            '/books/demo/page/1/words',
            f'/books/{pdf_id}/page/0/words',
            f'/books/{pdf_id}/page/99/words',
            f'/books/{"e" * 64}/page/1/words',
        ):
            with self.assertRaises(HTTPError) as ctx:
                self._get(bad_path)
            self.assertEqual(ctx.exception.code, 404)
            ctx.exception.close()

    def test_table_summary_mock_deterministic_and_validation(self):
        table_md = (
            '| Año | Ingresos | Margen |\n'
            '| --- | --- | --- |\n'
            '| 2023 | 100 | 10% |\n'
            '| 2024 | 150 | 15% |\n'
        )
        status, _, body1 = self._post_json('/books/demo/table-summary', {
            'page': 1,
            'fragment_idx': 0,
            'text': table_md,
            'context': 'Resultados anuales de ejemplo.',
        })
        self.assertEqual(status, 200)
        res1 = json.loads(body1.decode('utf-8'))
        _, _, body2 = self._post_json('/books/demo/table-summary', {
            'page': 1,
            'fragment_idx': 0,
            'text': table_md,
            'context': 'Resultados anuales de ejemplo.',
        })
        res2 = json.loads(body2.decode('utf-8'))
        self.assertEqual(res1, res2)
        self.assertEqual(res1['provider'], 'mock')
        self.assertEqual(res1['book_id'], 'demo')
        self.assertEqual(res1['page'], 1)
        self.assertIn('2 filas de datos', res1['summary'])
        self.assertIn('Año', res1['summary'])
        self.assertIn('Ingresos', res1['summary'])
        self.assertNotIn('|', res1['summary'])

        # Large valid Spanish UTF-8 table (under 16000 chars, over 24KB bytes)
        utf8_table = ('á' * 15900)
        status_ok, _, body_ok = self._post_json('/books/demo/table-summary', {'text': utf8_table})
        self.assertEqual(status_ok, 200)
        self.assertTrue(json.loads(body_ok.decode('utf-8'))['summary'])

        # Empty / whitespace / non-string / oversized rejected with 400
        for bad_payload in (
            {'text': ''},
            {'text': '   \n\t  '},
            {'text': 123},
            {'text': 'x' * 16001},
        ):
            with self.assertRaises(HTTPError) as ctx:
                self._post_json('/books/demo/table-summary', bad_payload)
            self.assertEqual(ctx.exception.code, 400)
            ctx.exception.close()

        # Missing book returns 404
        with self.assertRaises(HTTPError) as ctx404:
            self._post_json(f'/books/{"d" * 64}/table-summary', {'text': table_md})
        self.assertEqual(ctx404.exception.code, 404)
        ctx404.exception.close()

        # Non-mock provider calls summarize_table_prompt when present
        class FakeGemini:
            models = ('gemini-2.5-flash',)

            def answer(self, question, excerpts, history, model=''):
                return json.dumps({'answer': 'Los ingresos crecieron 50% entre 2023 y 2024.', 'actions': []})

        with (
            patch.object(providers_mod, 'GeminiApiProvider', FakeGemini, create=True),
            patch.object(providers_mod, 'summarize_table_prompt', return_value='Prompt tabla custom', create=True) as mock_prompt,
        ):
            st, _, b = self._post_json('/books/demo/table-summary', {
                'provider': 'gemini',
                'text': table_md,
                'context': 'Resumen financiero.',
            })
            self.assertEqual(st, 200)
            mock_prompt.assert_called_once()
            res = json.loads(b.decode('utf-8'))
            self.assertEqual(res['provider'], 'gemini')
            self.assertEqual(res['summary'], 'Los ingresos crecieron 50% entre 2023 y 2024.')

    def test_config_multi_provider_catalog_and_no_secret_leak(self):
        fake_secrets = {
            'OPENAI_API_KEY': 'sk-super-secret-openai-value',
            'GEMINI_API_KEY': 'AIza-super-secret-gemini-value',
            'OPENAI_COMPAT_KEY': 'compat-super-secret-value',
            'OPENAI_COMPAT_URL': 'http://127.0.0.1:1234/v1',
            'LECTOR_OLLAMA_URL': 'http://127.0.0.1:11434',
        }
        with patch.dict(os.environ, fake_secrets, clear=False):
            status, _, body = self._get('/config')
            self.assertEqual(status, 200)
            raw_text = body.decode('utf-8')
            for secret in ('sk-super-secret-openai-value', 'AIza-super-secret-gemini-value', 'compat-super-secret-value'):
                self.assertNotIn(secret, raw_text)
            cfg = json.loads(raw_text)
            self.assertTrue(cfg['openai'])
            self.assertTrue(cfg['ollama'])
            self.assertTrue(cfg['gemini'])
            self.assertTrue(cfg['openai_compat'])
            self.assertIn('providers', cfg)
            ids = {entry['id'] for entry in cfg['providers']}
            for expected in ('mock', 'ollama', 'gemini', 'openai_compat', 'local_cli', 'openai', 'chatgpt'):
                self.assertIn(expected, ids)

            # Even if get_provider_catalog includes a secret field, /config strips it
            def leaky_catalog():
                return [
                    {
                        'id': 'gemini',
                        'label': 'Gemini',
                        'configured': True,
                        'api_key': 'MUST_NOT_LEAK',
                        'api_key_env': 'GEMINI_API_KEY',
                    }
                ]

            with patch.object(providers_mod, 'get_provider_catalog', leaky_catalog, create=True):
                _, _, leaky_body = self._get('/config')
                leaky_text = leaky_body.decode('utf-8')
                self.assertNotIn('MUST_NOT_LEAK', leaky_text)
                leaky_cfg = json.loads(leaky_text)
                self.assertEqual(leaky_cfg['providers'][0]['api_key_env'], 'GEMINI_API_KEY')
                self.assertNotIn('api_key', leaky_cfg['providers'][0])

        # POST /config persists provider/model and rejects unknown provider
        st_cfg, _, b_cfg = self._post_json('/config', {'provider': 'gemini', 'model': 'gemini-2.5-flash'})
        self.assertEqual(st_cfg, 200)
        updated = json.loads(b_cfg.decode('utf-8'))
        self.assertEqual(updated['provider'], 'gemini')
        self.assertEqual(updated['model'], 'gemini-2.5-flash')

        with self.assertRaises(HTTPError) as ctx_bad:
            self._post_json('/config', {'provider': 'no_existe'})
        self.assertEqual(ctx_bad.exception.code, 400)
        ctx_bad.exception.close()

        # /models/* endpoints return JSON lists
        for model_path in ('/models/api', '/models/openai', '/models/ollama', '/models/gemini', '/models/openai_compat', '/models/local_cli', '/models/chatgpt'):
            st_m, _, b_m = self._get(model_path)
            self.assertEqual(st_m, 200)
            parsed_models = json.loads(b_m.decode('utf-8'))
            self.assertIsInstance(parsed_models, list)
            if model_path in ('/models/openai_compat', '/models/local_cli'):
                self.assertGreater(len(parsed_models), 0)

        app._clear_agy_models_cache()
        fake_proc = subprocess.CompletedProcess(
            args=['/usr/bin/agy', 'models'],
            returncode=0,
            stdout='Fetching available models...\ngemini-4-neon-high\tGemini Neon (High)\n',
            stderr='',
        )
        with (
            patch('app.shutil.which', side_effect=lambda name: f'/usr/bin/{name}' if name == 'agy' else None),
            patch('app.subprocess.run', return_value=fake_proc),
        ):
            st_cli, _, b_cli = self._get('/models/local_cli')
            self.assertEqual(st_cli, 200)
            cli_models = json.loads(b_cli.decode('utf-8'))
            self.assertIn('agy', cli_models)
            self.assertIn('agy:gemini-4-neon-high', cli_models)

        # provider() factory instantiates optional WP1 providers
        class StubGemini:
            pass

        class StubCompat:
            pass

        class StubCli:
            pass

        with (
            patch.object(providers_mod, 'GeminiApiProvider', StubGemini, create=True),
            patch.object(providers_mod, 'OpenAICompatProvider', StubCompat, create=True),
            patch.object(providers_mod, 'LocalCliProvider', StubCli, create=True),
        ):
            self.assertIsInstance(app.provider('gemini'), StubGemini)
            self.assertIsInstance(app.provider('openai_compat'), StubCompat)
            self.assertIsInstance(app.provider('local_cli'), StubCli)
            self.assertIsInstance(app.provider('mock'), providers_mod.MockProvider)
            self.assertIsInstance(app.provider('ollama'), providers_mod.OllamaProvider)
            self.assertIsInstance(app.provider('openai'), providers_mod.OpenAIProvider)
            self.assertIsInstance(app.provider('api'), providers_mod.OpenAIProvider)
            self.assertIs(app.provider('chatgpt', auth=self.server.auth), self.server.auth)

    def test_dehyphenate_text_preserves_compounds_and_joins_syllables(self):
        self.assertEqual(
            books_mod._dehyphenate_text('quantitatively-\noriented'),
            'quantitatively-oriented',
        )
        self.assertEqual(
            books_mod._dehyphenate_text('algo-\nrithm'),
            'algorithm',
        )
        self.assertEqual(
            books_mod._dehyphenate_text('self-\nattention'),
            'self-attention',
        )
        self.assertEqual(
            books_mod._dehyphenate_text('non-\nEuclidean'),
            'non-Euclidean',
        )
        self.assertEqual(
            books_mod._dehyphenate_text('post-\nprocessing'),
            'post-processing',
        )
        self.assertEqual(
            books_mod._dehyphenate_text('foo-\nBar'),
            'foo-Bar',
        )

    def test_fragments_visual_pages_strips_headers_and_page_numbers(self):
        sections = [
            '1. Introduction    7\n\nThis is the main body paragraph.\n\n7',
            '7    1. Introduction\nFirst sentence of page two. Second sentence.',
            '42',
            '1. Introduction\n\nBody paragraph keeps short heading.',
        ]
        parts = books_mod.fragments(sections, visual_pages=True)
        by_page = {}
        for p in parts:
            by_page.setdefault(p['page'], []).append(p['text'])

        self.assertEqual(by_page[1], ['This is the main body paragraph.'])
        self.assertEqual(by_page[2], ['First sentence of page two.', 'Second sentence.'])
        self.assertEqual(by_page[3], ['42'])
        self.assertEqual(' '.join(by_page[4]), '1. Introduction Body paragraph keeps short heading.')

    def test_local_cli_models_parses_agy_output_and_falls_back(self):
        stdout = (
            'Loading...\rFetching available models...\n'
            '\x1b[32mgemini-4-neon-high\x1b[0m\tGemini Neon (High)\n'
            'spinner frame\rgemini-helium-high\tGemini Helium (High)\n'
            'claude-opus-5-5-high\tClaude Opus 5.5 (High)\n'
            'gemini-helium-high\tGemini Helium (High)\n'
            'Fetching more...\n'
        )
        ok_proc = subprocess.CompletedProcess(
            args=['/usr/bin/agy', 'models'],
            returncode=0,
            stdout=stdout,
            stderr='',
        )
        app._clear_agy_models_cache()
        with (
            patch('app.shutil.which', side_effect=lambda name: f'/usr/bin/{name}' if name == 'agy' else None),
            patch('app.subprocess.run', return_value=ok_proc) as mock_run,
        ):
            st1, _, b1 = self._get('/models/local_cli')
            self.assertEqual(st1, 200)
            models1 = json.loads(b1.decode('utf-8'))
            self.assertEqual(
                models1,
                [
                    'agy',
                    'agy:gemini-4-neon-high',
                    'agy:gemini-helium-high',
                    'agy:claude-opus-5-5-high',
                ],
            )
            # Second call within TTL hits cache without invoking subprocess again
            st2, _, b2 = self._get('/models/local_cli')
            self.assertEqual(st2, 200)
            self.assertEqual(json.loads(b2.decode('utf-8')), models1)
            mock_run.assert_called_once()

        # Timeout falls back gracefully to ['agy']
        app._clear_agy_models_cache()
        with (
            patch('app.shutil.which', side_effect=lambda name: f'/usr/bin/{name}' if name == 'agy' else None),
            patch('app.subprocess.run', side_effect=subprocess.TimeoutExpired(cmd=['agy', 'models'], timeout=8)),
        ):
            st_to, _, b_to = self._get('/models/local_cli')
            self.assertEqual(st_to, 200)
            self.assertEqual(json.loads(b_to.decode('utf-8')), ['agy'])

        # Non-zero exit code falls back gracefully to ['agy']
        app._clear_agy_models_cache()
        err_proc = subprocess.CompletedProcess(
            args=['/usr/bin/agy', 'models'],
            returncode=1,
            stdout='',
            stderr='boom',
        )
        with (
            patch('app.shutil.which', side_effect=lambda name: f'/usr/bin/{name}' if name == 'agy' else None),
            patch('app.subprocess.run', return_value=err_proc),
        ):
            st_err, _, b_err = self._get('/models/local_cli')
            self.assertEqual(st_err, 200)
            self.assertEqual(json.loads(b_err.decode('utf-8')), ['agy'])

    def test_epub_heading_and_paragraph_separate_blocks_with_heading_type(self):
        import io
        import zipfile

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as zf:
            zf.writestr('mimetype', 'application/epub+zip')
            zf.writestr(
                'META-INF/container.xml',
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>'
                '</container>',
            )
            zf.writestr(
                'OEBPS/content.opf',
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="uid">'
                '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                '<dc:title>Foreword Test</dc:title><dc:identifier id="uid">t1</dc:identifier>'
                '</metadata>'
                '<manifest><item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/></manifest>'
                '<spine><itemref idref="c1"/></spine>'
                '</package>',
            )
            zf.writestr(
                'OEBPS/ch1.xhtml',
                '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
                '<h2>Foreword By Jeffrey Tucker</h2>'
                '<p>The story you will read here is remarkable.</p>'
                '</body></html>',
            )
        book_id = self._import_book('foreword.epub', buf.getvalue())
        st, _, body = self._get(f'/books/{book_id}/page/1/blocks')
        self.assertEqual(st, 200)
        blocks = json.loads(body.decode('utf-8'))['blocks']
        self.assertEqual(len(blocks), 2)
        self.assertEqual(blocks[0]['text'], 'Foreword By Jeffrey Tucker')
        self.assertEqual(blocks[0]['type'], 'heading')
        self.assertEqual(blocks[0]['block_type'], 'heading')
        self.assertTrue(blocks[0]['heading'])
        self.assertEqual(blocks[1]['text'], 'The story you will read here is remarkable.')
        self.assertEqual(blocks[1]['type'], 'paragraph')
        self.assertEqual(blocks[1]['block_type'], 'paragraph')
        self.assertIsNone(blocks[1]['heading'])


if __name__ == '__main__':
    unittest.main()
