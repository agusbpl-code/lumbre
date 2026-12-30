import json
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from unittest import mock

import books
from books import fragment_location, extract  # noqa: E402


# PDF de dos páginas con la misma frase repetida en ambas páginas y un
# fragmento distinto por página. Sirve para probar páginas repetidas y
# fragmentos distintos que comparten página.
TWO_PAGES = b"""%PDF-1.4
1 0 obj<< /Type /Catalog /Pages 2 0 R >>endobj
2 0 obj<< /Type /Pages /Kids [3 0 R 5 0 R] /Count 2 >>endobj
3 0 obj<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 6 0 R >> >> /Contents 4 0 R >>endobj
4 0 obj<< /Length %d >>stream
BT /F1 19 Tf 50 720 Td (La primera frase. La segunda frase.) Tj ET
endstream endobj
5 0 obj<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 6 0 R >> >> /Contents 7 0 R >>endobj
6 0 obj<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>endobj
7 0 obj<< /Length %d >>stream
BT /F1 19 Tf 50 720 Td (La primera frase. Una frase distinta.) Tj ET
endstream endobj
xref
0 8
0000000000 65535 f
%s
trailer<< /Size 8 /Root 1 0 R >>
startxref
%s
%%%%EOF
"""  # lugar de los offsets se rellena abajo


def build_two_pages_pdf():
    objects = [
        b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Kids [3 0 R 5 0 R] /Count 2 >>',
        b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 6 0 R >> >> /Contents 4 0 R >>',
        b'<< /Length 73 >>stream\nBT /F1 19 Tf 50 720 Td (La primera frase. La segunda frase.) Tj ET\nendstream',
        b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 6 0 R >> >> /Contents 7 0 R >>',
        b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
        b'<< /Length 77 >>stream\nBT /F1 19 Tf 50 720 Td (La primera frase. Una frase distinta.) Tj ET\nendstream',
    ]
    out = b'%PDF-1.4\n'
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += b'%d 0 obj\n%s\nendobj\n' % (i, obj)
    xref = len(out)
    out += b'xref\n0 8\n0000000000 65535 f \n' + b''.join(
        b'%010d 00000 n \n' % o for o in offsets)
    out += b'trailer<< /Size 8 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n' % xref
    return out


def build_multiline_pdf():
    stream = (
        b'BT /F1 14 Tf '
        b'50 720 Td (This is the first line of a) Tj '
        b'0 -22 Td (multi-line academic passage about) Tj '
        b'0 -22 Td (probability and inference.) Tj '
        b'ET'
    )
    objects = [
        b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
        b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>',
        b'<< /Length %d >>stream\n%s\nendstream' % (len(stream), stream),
        b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
    ]
    out = b'%PDF-1.4\n'
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += b'%d 0 obj\n%s\nendobj\n' % (i, obj)
    xref = len(out)
    out += b'xref\n0 6\n0000000000 65535 f \n' + b''.join(
        b'%010d 00000 n \n' % o for o in offsets)
    out += b'trailer<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n' % xref
    return out


class LocateTests(unittest.TestCase):
    def setUp(self):
        self.pdf = build_two_pages_pdf()
        # Both poppler-cpp (when falling back/rounded) and pdftoppm yield 1160x1500 for 612x792 @ scale 1500.
        self.expected_width = 1160

    def test_locate_each_fragment_on_two_pages(self):
        expected = {
            0: (1, 'La primera frase.', 94.8, 110.5, 272.2),
            1: (1, 'La segunda frase.', 377.0, 110.5, 288.3),
            2: (2, 'La primera frase.', 94.8, 110.5, 272.2),
            3: (2, 'Una frase distinta.', 377.0, 110.5, 290.2),
        }
        for position, (page, text, ex, ey, ew) in expected.items():
            loc = fragment_location(self.pdf, page, text)
            self.assertIsNotNone(loc, 'fragmento %d no localizado' % position)
            self.assertAlmostEqual(loc['x'], ex, places=0, msg=text)
            self.assertAlmostEqual(loc['y'], ey, places=0, msg=text)
            self.assertAlmostEqual(loc['width'], ew, places=0, msg=text)
            self.assertEqual(loc['imageWidth'], self.expected_width)
            self.assertEqual(loc['imageHeight'], 1500)

    def test_repeated_page_same_fragment_same_rect(self):
        loc_a = fragment_location(self.pdf, 1, 'La primera frase.')
        loc_b = fragment_location(self.pdf, 2, 'La primera frase.')
        self.assertIsNotNone(loc_a)
        self.assertIsNotNone(loc_b)
        self.assertAlmostEqual(loc_a['x'], loc_b['x'])
        self.assertAlmostEqual(loc_a['width'], loc_b['width'])

    def test_different_fragments_same_page_differ(self):
        loc_a = fragment_location(self.pdf, 1, 'La primera frase.')
        loc_b = fragment_location(self.pdf, 1, 'La segunda frase.')
        self.assertIsNotNone(loc_a)
        self.assertIsNotNone(loc_b)
        self.assertNotAlmostEqual(loc_a['x'], loc_b['x'])

    def test_honest_degradation_when_text_not_located(self):
        self.assertIsNone(fragment_location(self.pdf, 1, 'Frase que no existe en esta pagina.'))

    def test_fragment_location_calls_page_words_once(self):
        with mock.patch.object(books, 'page_words', wraps=books.page_words) as spy:
            loc = fragment_location(self.pdf, 1, 'La primera frase.')
        self.assertEqual(spy.call_count, 1)
        self.assertIsNotNone(loc)
        self.assertAlmostEqual(loc['x'], 94.8, places=0)
        self.assertAlmostEqual(loc['y'], 110.5, places=0)
        self.assertAlmostEqual(loc['width'], 272.2, places=0)
        self.assertEqual(loc['imageWidth'], self.expected_width)
        self.assertEqual(loc['imageHeight'], 1500)

    def test_render_size_delegates_to_render_pdf_page_on_cache_miss(self):
        books.DEFAULT_PAGE_CACHE.clear()
        book_id = 'test-render-size-delegate'
        # Minimal valid 1159x1500 PNG header bytes for png_size()
        fake_png = b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR' + (1159).to_bytes(4, 'big') + (1500).to_bytes(4, 'big')
        try:
            with mock.patch.object(books, 'render_pdf_page', return_value=fake_png) as render_spy:
                sz = books.render_size(self.pdf, 1, book_id=book_id)
            render_spy.assert_called_once_with(self.pdf, 1, scale_to=1500, fmt='rgb', crop=False)
            self.assertEqual(sz, (1159, 1500))
            # Subsequent call hits cache without calling render_pdf_page again
            with mock.patch.object(books, 'render_pdf_page', side_effect=AssertionError('should hit cache')):
                sz2 = books.render_size(self.pdf, 1, book_id=book_id)
            self.assertEqual(sz2, (1159, 1500))
        finally:
            books.DEFAULT_PAGE_CACHE.clear()

    def test_locate_caches_words_and_layout_and_supports_path_source(self):
        books.DEFAULT_PAGE_CACHE.clear()
        with tempfile.NamedTemporaryFile(suffix='.pdf', delete=False) as tf:
            tf.write(self.pdf)
            pdf_path = Path(tf.name)
        try:
            book_id = 'test-locate-cache-book'
            # Cold call with Path source: populates words, layout (with imageSize), and PNG
            with mock.patch.object(books, 'command', wraps=books.command) as cmd_spy:
                loc1 = fragment_location(pdf_path, 1, 'La primera frase.', book_id=book_id)
            self.assertIsNotNone(loc1)
            self.assertEqual(loc1['imageWidth'], self.expected_width)
            self.assertEqual(loc1['imageHeight'], 1500)
            # Zero-copy: pdftotext receives the disk Path instead of '-' with stdin bytes
            bbox_calls = [c for c in cmd_spy.call_args_list if c.args and c.args[0][0] == 'pdftotext']
            self.assertEqual(len(bbox_calls), 1)
            self.assertIn(str(pdf_path), bbox_calls[0].args[0])
            self.assertIsNone(bbox_calls[0].kwargs.get('data'))

            self.assertIsNotNone(books.DEFAULT_PAGE_CACHE.get_words(book_id, 1, dpi=1500))
            cached_layout = books.DEFAULT_PAGE_CACHE.get_layout(book_id, 1, dpi=1500)
            self.assertIsNotNone(cached_layout)
            self.assertEqual(cached_layout['imageSize'], {'width': self.expected_width, 'height': 1500})

            # Warm call: zero subprocesses and zero PDF worker calls
            with mock.patch.object(books, 'command', side_effect=AssertionError('should not invoke command')), \
                 mock.patch.object(books.PDF_WORKER, 'render', side_effect=AssertionError('should not invoke worker')):
                loc2 = fragment_location(pdf_path, 1, 'La segunda frase.', book_id=book_id)
                sz = books.render_size(pdf_path, 1, book_id=book_id)
                words = books.page_words(pdf_path, 1, book_id=book_id)
            self.assertIsNotNone(loc2)
            self.assertNotAlmostEqual(loc1['x'], loc2['x'])
            self.assertEqual(sz, (self.expected_width, 1500))
            self.assertTrue(words['words'])
        finally:
            pdf_path.unlink(missing_ok=True)
            books.DEFAULT_PAGE_CACHE.clear()

    def test_large_bytes_cache_id_avoids_rehashing(self):
        books.DEFAULT_PAGE_CACHE.clear()
        # Pad PDF above _FAST_HASH_LIMIT (256 KiB) with a valid PDF comment
        large_pdf = self.pdf + b'\n% ' + b'x' * (300 * 1024) + b'\n'
        with mock.patch.object(books.hashlib, 'sha256', wraps=books.hashlib.sha256) as sha_spy:
            id1 = books._source_cache_id(large_pdf)
            id2 = books._source_cache_id(large_pdf)
        self.assertEqual(id1, id2)
        self.assertEqual(sha_spy.call_count, 1)
        # Ensure cache holds no strong reference to the buffer itself
        with books._BYTES_ID_CACHE_LOCK:
            for k, v in books._BYTES_ID_CACHE.items():
                self.assertIsInstance(k[0], int)
                self.assertIsInstance(k[1], bytes)
                self.assertEqual(len(k[1]), 16)
                self.assertIsInstance(v, str)

    def test_endpoint_locate_returns_coords_and_degrades(self):
        directory = tempfile.mkdtemp(prefix='lector-locate-')
        try:
            env = dict(__import__('os').environ, LECTOR_DATA=directory)
            proc = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve().parent.parent / 'app.py'), '--desktop'],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            url = None
            for _ in range(200):
                line = proc.stdout.readline()
                if line:
                    url = line.strip()
                    break
                time.sleep(0.05)
            self.assertIsNotNone(url, 'servidor no arranco')
            origin = url

            def get(path):
                with urllib.request.urlopen(url + path, timeout=15) as resp:
                    return resp.read()

            def post(path, body=b'', headers={}):
                h = dict(headers)
                h['Origin'] = origin
                req = urllib.request.Request(url + path, data=body, headers=h, method='POST')
                with urllib.request.urlopen(req, timeout=30) as resp:
                    return resp.read()

            with tempfile.NamedTemporaryFile(suffix='.pdf', delete=False) as tf:
                tf.write(self.pdf)
                pdf_path = tf.name
            try:
                with open(pdf_path, 'rb') as f:
                    resp = json.loads(post('/import', f.read(),
                                            {'X-Book-Name': 'two_pages.pdf'}))
                book_id = resp['id']
            finally:
                import os
                os.unlink(pdf_path)

            time.sleep(0.3)
            book = json.loads(get('/books/' + book_id))
            self.assertEqual(book['pages'], 2)

            locs = []
            for position, part in enumerate(book['parts']):
                loc = json.loads(
                    get('/books/%s/page/%d/locate?position=%d' % (book_id, part['page'], position)))
                self.assertTrue(loc['locatable'])
                self.assertIn('imageWidth', loc)
                self.assertIn('imageHeight', loc)
                self.assertIn('imageSize', loc)
                self.assertIn('rect', loc)
                self.assertIn('rects', loc)
                self.assertIn('normRects', loc)
                self.assertGreaterEqual(len(loc['rects']), 1)
                self.assertEqual(len(loc['rects']), len(loc['normRects']))
                self.assertGreaterEqual(loc['x'], 0)
                self.assertGreaterEqual(loc['y'], 0)
                self.assertLessEqual(loc['x'] + loc['width'], loc['imageWidth'])
                self.assertLessEqual(loc['y'] + loc['height'], loc['imageHeight'])
                locs.append(loc)

            # misma frase en pagina 1 y 2 -> mismo rect
            self.assertAlmostEqual(locs[0]['x'], locs[2]['x'])
            self.assertAlmostEqual(locs[0]['width'], locs[2]['width'])
            # fragmentos distintos de la misma pagina difieren
            self.assertNotAlmostEqual(locs[0]['x'], locs[1]['x'])

            # posicion invalida -> 400
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                get('/books/%s/page/1/locate?position=99' % book_id)
            try:
                self.assertEqual(ctx.exception.code, 400)
            finally:
                ctx.exception.close()
        finally:
            proc.terminate()
            try:
                proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
            import shutil
            shutil.rmtree(directory, ignore_errors=True)

    def test_multiline_fragment_returns_tight_per_line_and_norm_rects(self):
        ml_pdf = build_multiline_pdf()
        phrase = 'first line of a multi-line academic passage about probability and inference.'
        loc = fragment_location(ml_pdf, 1, phrase)
        self.assertIsNotNone(loc)
        self.assertIn('rect', loc)
        self.assertIn('rects', loc)
        self.assertIn('normRects', loc)
        self.assertIn('imageSize', loc)

        # Three visual lines -> 3 tight per-line rects, not 1 giant union box
        self.assertGreaterEqual(len(loc['rects']), 3)
        self.assertEqual(len(loc['rects']), len(loc['normRects']))

        # Union rect matches top-level backwards-compatible fields
        self.assertAlmostEqual(loc['rect']['x'], loc['x'])
        self.assertAlmostEqual(loc['rect']['y'], loc['y'])
        self.assertAlmostEqual(loc['rect']['width'], loc['width'])
        self.assertAlmostEqual(loc['rect']['height'], loc['height'])

        # Each line rect is tighter vertically than the full union box
        for r in loc['rects']:
            self.assertGreater(r['width'], 0)
            self.assertGreater(r['height'], 0)
            self.assertLess(r['height'], loc['rect']['height'])
            self.assertGreaterEqual(r['x'], loc['rect']['x'] - 0.5)
            self.assertGreaterEqual(r['y'], loc['rect']['y'] - 0.5)
            self.assertLessEqual(r['x'] + r['width'], loc['rect']['x'] + loc['rect']['width'] + 0.5)
            self.assertLessEqual(r['y'] + r['height'], loc['rect']['y'] + loc['rect']['height'] + 0.5)

        # Normalized rects are strictly inside [0.0, 1.0]
        for nr in loc['normRects']:
            self.assertGreaterEqual(nr['x'], 0.0)
            self.assertGreaterEqual(nr['y'], 0.0)
            self.assertGreater(nr['w'], 0.0)
            self.assertGreater(nr['h'], 0.0)
            self.assertLessEqual(nr['x'] + nr['w'], 1.0)
            self.assertLessEqual(nr['y'] + nr['h'], 1.0)

        # Backwards-compatible locate_fragment() returns union dict, while
        # locate_fragment_lines() returns (union_rect, line_rects).
        union_only = books.locate_fragment(ml_pdf, 1, phrase)
        union_rect, line_rects = books.locate_fragment_lines(ml_pdf, 1, phrase)
        self.assertEqual(union_only, union_rect)
        self.assertEqual(len(line_rects), 3)

    def test_hyphenated_linebreak_and_stray_page_number_resilience(self):
        fake_layout = {
            'width': 612.0,
            'height': 792.0,
            'words': [
                {'text': 'Conditional', 'xMin': 50.0, 'yMin': 100.0, 'xMax': 120.0, 'yMax': 114.0},
                {'text': 'prob-', 'xMin': 125.0, 'yMin': 100.0, 'xMax': 160.0, 'yMax': 114.0},
                {'text': 'ability', 'xMin': 50.0, 'yMin': 122.0, 'xMax': 95.0, 'yMax': 136.0},
                {'text': '42', 'xMin': 540.0, 'yMin': 740.0, 'xMax': 555.0, 'yMax': 752.0},
                {'text': 'measures', 'xMin': 100.0, 'yMin': 122.0, 'xMax': 160.0, 'yMax': 136.0},
                {'text': 'uncertainty.', 'xMin': 165.0, 'yMin': 122.0, 'xMax': 230.0, 'yMax': 136.0},
            ],
        }
        union_rect, line_rects = books.locate_fragment_lines(
            b'', 1, 'Conditional probability measures uncertainty', layout=fake_layout
        )
        self.assertIsNotNone(union_rect)
        self.assertEqual(len(line_rects), 2)
        # Stray page number at y=740..752 must NOT be included in union or line rects
        self.assertLess(union_rect['yMax'], 200.0)
        self.assertAlmostEqual(line_rects[0]['yMin'], 100.0)
        self.assertAlmostEqual(line_rects[1]['yMin'], 122.0)

    def test_zero_ram_path_source_locate_annotations_and_toc(self):
        import os
        import threading
        import app as app_mod
        import db as db_mod
        import shelf as shelf_mod

        tmp = tempfile.TemporaryDirectory(prefix='lector-zeroram-')
        root = Path(tmp.name)
        orig = (app_mod.DATA, app_mod.DB_PATH, app_mod.LIBRARY, app_mod.MEMORY_DIR, app_mod.NOTEBOOKS_DIR)
        app_mod.DATA = root / 'data'
        app_mod.DB_PATH = app_mod.DATA / 'library.sqlite3'
        app_mod.LIBRARY = root / 'library'
        app_mod.MEMORY_DIR = root / 'memory'
        app_mod.NOTEBOOKS_DIR = root / 'notebooks'
        app_mod.LIBRARY.mkdir(parents=True, exist_ok=True)
        app_mod.initialize()

        pdf_file = app_mod.LIBRARY / 'zeroram.pdf'
        pdf_file.write_bytes(self.pdf)
        old_ts = time.time() - 10
        os.utime(pdf_file, (old_ts, old_ts))

        server = app_mod.ReusableThreadingHTTPServer(('127.0.0.1', 0), app_mod.Handler)
        server.hub_mode = False
        server.run_mode = 'hub-gui'
        server.hub_url = ''
        server.device_id = 'test-zeroram'
        base = f'http://127.0.0.1:{server.server_port}'
        thr = threading.Thread(target=server.serve_forever, daemon=True)
        thr.start()
        try:
            # 1. refresh_library passes disk Path to extract_toc without shelf.read_source
            toc_calls = []

            def fake_extract_toc(name, source):
                toc_calls.append((name, source))
                return [{'title': 'Cap 1', 'page': 1, 'level': 0}]

            with mock.patch.object(shelf_mod, 'read_source', side_effect=AssertionError('must not call read_source')), \
                 mock.patch.object(books, 'extract_toc', side_effect=fake_extract_toc):
                added = app_mod.refresh_library()
            self.assertEqual(added, 1)
            self.assertEqual(len(toc_calls), 1)
            self.assertIsInstance(toc_calls[0][1], Path)
            self.assertEqual(toc_calls[0][1].resolve(), pdf_file.resolve())

            with urllib.request.urlopen(base + '/books', timeout=5) as http_resp:
                catalog = json.loads(http_resp.read())
            book_id = next(b['id'] for b in catalog if b['id'] != 'demo')

            # 2. _get_book_toc passes disk Path when cached TOC is absent
            with app_mod.database() as conn:
                conn.execute('UPDATE books SET book_toc = NULL WHERE id = ?', (book_id,))
            toc_calls.clear()
            with mock.patch.object(shelf_mod, 'read_source', side_effect=AssertionError('must not call read_source')), \
                 mock.patch.object(books, 'extract_toc', side_effect=fake_extract_toc):
                toc = app_mod._get_book_toc(book_id, app_mod.read_book(book_id))
            self.assertEqual(toc, [{'title': 'Cap 1', 'page': 1, 'level': 0}])
            self.assertEqual(len(toc_calls), 1)
            self.assertIsInstance(toc_calls[0][1], Path)

            # 3. GET /books/<id>/page/1/locate uses book_pdf_source (Path) and book_id
            with mock.patch.object(shelf_mod, 'read_source', side_effect=AssertionError('must not call read_source')), \
                 mock.patch.object(app_mod, 'book_fragment_location', wraps=app_mod.book_fragment_location) as loc_spy:
                with urllib.request.urlopen(
                    f'{base}/books/{book_id}/page/1/locate?position=0', timeout=15
                ) as http_resp:
                    resp = json.loads(http_resp.read())
            self.assertTrue(resp['locatable'])
            loc_spy.assert_called_once()
            self.assertIsInstance(loc_spy.call_args.args[0], Path)
            self.assertEqual(loc_spy.call_args.kwargs.get('book_id'), book_id)

            # 4. POST /books/<id>/annotations uses _book_pdf_source_or_none (Path) and passes book_id
            import annotations as ann_mod
            req = urllib.request.Request(
                f'{base}/books/{book_id}/annotations',
                data=json.dumps({'fragment_idx': 0, 'page': 1, 'quote': 'La primera frase.'}).encode('utf-8'),
                headers={'Content-Type': 'application/json', 'Origin': base},
                method='POST',
            )
            with mock.patch.object(shelf_mod, 'read_source', side_effect=AssertionError('must not call read_source')), \
                 mock.patch.object(ann_mod, 'book_fragment_location', wraps=ann_mod.book_fragment_location) as ann_loc_spy:
                with urllib.request.urlopen(req, timeout=15) as http_resp:
                    created = json.loads(http_resp.read())
            self.assertIsNotNone(created.get('rect'))
            ann_loc_spy.assert_called_once()
            self.assertIsInstance(ann_loc_spy.call_args.args[0], Path)
            self.assertEqual(ann_loc_spy.call_args.kwargs.get('book_id'), book_id)

            # 5. POST /ask highlight uses _book_pdf_source_or_none (Path)
            ask_req = urllib.request.Request(
                f'{base}/ask',
                data=json.dumps({'id': book_id, 'position': 0, 'question': 'subraya esto en amarillo'}).encode('utf-8'),
                headers={'Content-Type': 'application/json', 'Origin': base},
                method='POST',
            )
            with mock.patch.object(shelf_mod, 'read_source', side_effect=AssertionError('must not call read_source')), \
                 mock.patch.object(ann_mod, 'book_fragment_location', wraps=ann_mod.book_fragment_location) as ask_loc_spy:
                with urllib.request.urlopen(ask_req, timeout=15) as http_resp:
                    ask_resp = json.loads(http_resp.read())
            self.assertTrue(ask_resp.get('created_annotations'))
            ask_loc_spy.assert_called_once()
            self.assertIsInstance(ask_loc_spy.call_args.args[0], Path)
            self.assertEqual(ask_loc_spy.call_args.kwargs.get('book_id'), book_id)
        finally:
            server.shutdown()
            server.server_close()
            thr.join(timeout=2)
            db_mod.close_all(app_mod.DB_PATH)
            app_mod.read_book.cache_clear()
            app_mod.book_pdf.cache_clear()
            app_mod.DATA, app_mod.DB_PATH, app_mod.LIBRARY, app_mod.MEMORY_DIR, app_mod.NOTEBOOKS_DIR = orig
            tmp.cleanup()

    def test_page_words_unescapes_html_entities(self):
        books.DEFAULT_PAGE_CACHE.clear()
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<doc><page width="612.0" height="792.0"><flow>'
            '<block xMin="50" yMin="100" xMax="300" yMax="114">'
            '<line xMin="50" yMin="100" xMax="300" yMax="114">'
            '<word xMin="50" yMin="100" xMax="80" yMax="114">R&amp;D</word>'
            '<word xMin="85" yMin="100" xMax="120" yMax="114">&lt;tag&gt;</word>'
            '<word xMin="125" yMin="100" xMax="180" yMax="114">&quot;it&#39;s&quot;</word>'
            '</line></block></flow></page></doc>'
        ).encode('utf-8')
        try:
            with mock.patch.object(books, 'command', return_value=xml):
                res = books.page_words(b'%PDF-fake-entities', 1, book_id='test-entities')
            self.assertEqual([w['text'] for w in res['words']], ['R&D', '<tag>', '"it\'s"'])
            self.assertEqual([w['block'] for w in res['words']], [0, 0, 0])
            self.assertEqual([w['line'] for w in res['words']], [0, 0, 0])
        finally:
            books.DEFAULT_PAGE_CACHE.clear()

    def test_page_words_layout_preserves_block_line_reading_order(self):
        books.DEFAULT_PAGE_CACHE.clear()
        # Margin label "In [9]:" sits slightly lower vertically than body line "import numpy",
        # and block 2 is a second column positioned higher than end of block 1.
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<doc><page width="600.0" height="800.0"><flow>'
            '<block xMin="20" yMin="102" xMax="60" yMax="114">'
            '<line xMin="20" yMin="102" xMax="60" yMax="114">'
            '<word xMin="20" yMin="102" xMax="35" yMax="114">In</word>'
            '<word xMin="38" yMin="102" xMax="60" yMax="114">[9]:</word>'
            '</line></block>'
            '<block xMin="80" yMin="100" xMax="220" yMax="140">'
            '<line xMin="80" yMin="100" xMax="180" yMax="112">'
            '<word xMin="80" yMin="100" xMax="120" yMax="112">import</word>'
            '<word xMin="125" yMin="100" xMax="180" yMax="112">numpy</word>'
            '</line>'
            '<line xMin="80" yMin="128" xMax="200" yMax="140">'
            '<word xMin="80" yMin="128" xMax="120" yMax="140">col1</word>'
            '<word xMin="125" yMin="128" xMax="170" yMax="140">end</word>'
            '</line></block>'
            '<block xMin="320" yMin="100" xMax="460" yMax="112">'
            '<line xMin="320" yMin="100" xMax="460" yMax="112">'
            '<word xMin="320" yMin="100" xMax="360" yMax="112">col2</word>'
            '<word xMin="365" yMin="100" xMax="410" yMax="112">start</word>'
            '</line></block>'
            '</flow></page></doc>'
        ).encode('utf-8')
        try:
            with mock.patch.object(books, 'command', return_value=xml):
                norm = books.page_words_normalized(b'%PDF-fake-layout', 1, book_id='test-layout-order')
            words = norm['words']
            self.assertEqual(
                [w['text'] for w in words],
                ['In', '[9]:', 'import', 'numpy', 'col1', 'end', 'col2', 'start'],
            )
            self.assertEqual([w['block'] for w in words], [0, 0, 1, 1, 1, 1, 2, 2])
            self.assertEqual([w['line'] for w in words], [0, 0, 1, 1, 2, 2, 3, 3])
        finally:
            books.DEFAULT_PAGE_CACHE.clear()

    def test_page_words_normalized_falls_back_to_bbox_with_overlap_clustering(self):
        books.DEFAULT_PAGE_CACHE.clear()
        empty_layout = b'<doc><page width="600.0" height="800.0"><flow></flow></page></doc>'
        flat_bbox = (
            '<doc><page width="600.0" height="800.0">'
            '<word xMin="50" yMin="100" xMax="90" yMax="112">Hola</word>'
            '<word xMin="95" yMin="101" xMax="140" yMax="113">mundo</word>'
            '<word xMin="50" yMin="124" xMax="95" yMax="136">Linea</word>'
            '<word xMin="100" yMin="124" xMax="130" yMax="136">dos</word>'
            '</page></doc>'
        ).encode('utf-8')
        try:
            with mock.patch.object(books, 'command', side_effect=[empty_layout, flat_bbox]) as cmd_spy:
                norm = books.page_words_normalized(b'%PDF-fake-fallback', 1, book_id='test-bbox-fallback')
            self.assertEqual(cmd_spy.call_count, 2)
            self.assertIn('-bbox-layout', cmd_spy.call_args_list[0].args[0])
            self.assertIn('-bbox', cmd_spy.call_args_list[1].args[0])
            words = norm['words']
            self.assertEqual([w['text'] for w in words], ['Hola', 'mundo', 'Linea', 'dos'])
            self.assertEqual([w['line'] for w in words], [0, 0, 1, 1])
            self.assertEqual([w['block'] for w in words], [0, 0, 0, 0])
        finally:
            books.DEFAULT_PAGE_CACHE.clear()

    def test_png_crop_box_reads_pillow_cropped_and_returns_none_for_uncropped(self):
        import io
        from PIL import Image, ImageDraw

        img = Image.new('RGB', (200, 300), (255, 255, 255))
        draw = ImageDraw.Draw(img)
        draw.rectangle((50, 80, 149, 219), fill=(0, 0, 0))
        buf = io.BytesIO()
        img.save(buf, format='PNG')
        raw_png = buf.getvalue()

        # Uncropped PNG has no lumbre:crop chunk
        self.assertIsNone(books.png_crop_box(raw_png))
        self.assertIsNone(books.png_crop_box(b''))
        self.assertIsNone(books.png_crop_box(b'not a png'))

        cropped_png = books.postprocess_png(raw_png, fmt='rgb', crop=True)
        cb = books.png_crop_box(cropped_png)
        self.assertIsNotNone(cb)
        # Ink bbox is (50, 80, 150, 220); +/- 12px padding -> (38, 68, 162, 232)
        self.assertAlmostEqual(cb['x'], 38 / 200, places=5)
        self.assertAlmostEqual(cb['y'], 68 / 300, places=5)
        self.assertAlmostEqual(cb['w'], 124 / 200, places=5)
        self.assertAlmostEqual(cb['h'], 164 / 300, places=5)
        self.assertEqual(books.png_size(cropped_png), (124, 164))

        # Full-bleed image -> not strictly smaller -> no lumbre:crop chunk
        full_img = Image.new('RGB', (200, 300), (0, 0, 0))
        full_buf = io.BytesIO()
        full_img.save(full_buf, format='PNG')
        full_processed = books.postprocess_png(full_buf.getvalue(), fmt='rgb', crop=True)
        self.assertIsNone(books.png_crop_box(full_processed))

    def test_remap_norm_rect_and_words_crop_endpoint(self):
        import io
        import os
        import threading
        from PIL import Image, PngImagePlugin
        import app as app_mod
        import db as db_mod

        cb = {'x': 0.1, 'y': 0.2, 'w': 0.5, 'h': 0.5}
        # Interior rect
        r_in = app_mod._remap_norm_rect_to_crop({'x': 0.2, 'y': 0.3, 'w': 0.1, 'h': 0.1}, cb)
        self.assertEqual(r_in, {'x': 0.2, 'y': 0.2, 'w': 0.2, 'h': 0.2})
        # Partially clipped at left/top
        r_lt = app_mod._remap_norm_rect_to_crop({'x': 0.05, 'y': 0.1, 'w': 0.1, 'h': 0.2}, cb)
        self.assertEqual(r_lt, {'x': 0.0, 'y': 0.0, 'w': 0.1, 'h': 0.2})
        # Partially clipped at right/bottom
        r_rb = app_mod._remap_norm_rect_to_crop({'x': 0.55, 'y': 0.65, 'w': 0.2, 'h': 0.2}, cb)
        self.assertEqual(r_rb, {'x': 0.9, 'y': 0.9, 'w': 0.1, 'h': 0.1})
        # Completely outside
        r_out = app_mod._remap_norm_rect_to_crop({'x': 0.8, 'y': 0.8, 'w': 0.05, 'h': 0.05}, cb)
        self.assertEqual(r_out, {'x': 1.0, 'y': 1.0, 'w': 0.0, 'h': 0.0})

        # Build a synthetic cropped PNG with lumbre:crop metadata
        img = Image.new('RGB', (500, 600), (255, 255, 255))
        info = PngImagePlugin.PngInfo()
        info.add_text('lumbre:crop', '0.050000,0.050000,0.800000,0.800000')
        buf = io.BytesIO()
        img.save(buf, format='PNG', pnginfo=info)
        cropped_png = buf.getvalue()
        expected_cb = {'x': 0.05, 'y': 0.05, 'w': 0.8, 'h': 0.8}

        tmp = tempfile.TemporaryDirectory(prefix='lector-crop-words-')
        root = Path(tmp.name)
        orig = (app_mod.DATA, app_mod.DB_PATH, app_mod.LIBRARY, app_mod.MEMORY_DIR, app_mod.NOTEBOOKS_DIR)
        app_mod.DATA = root / 'data'
        app_mod.DB_PATH = app_mod.DATA / 'library.sqlite3'
        app_mod.LIBRARY = root / 'library'
        app_mod.MEMORY_DIR = root / 'memory'
        app_mod.NOTEBOOKS_DIR = root / 'notebooks'
        app_mod.LIBRARY.mkdir(parents=True, exist_ok=True)
        app_mod.initialize()
        books.DEFAULT_PAGE_CACHE.clear()

        pdf_file = app_mod.LIBRARY / 'crop_words.pdf'
        pdf_file.write_bytes(self.pdf)
        old_ts = time.time() - 10
        os.utime(pdf_file, (old_ts, old_ts))
        app_mod.refresh_library()

        server = app_mod.ReusableThreadingHTTPServer(('127.0.0.1', 0), app_mod.Handler)
        server.hub_mode = False
        server.run_mode = 'hub-gui'
        server.hub_url = ''
        server.device_id = 'test-crop-words'
        base = f'http://127.0.0.1:{server.server_port}'
        thr = threading.Thread(target=server.serve_forever, daemon=True)
        thr.start()
        try:
            with urllib.request.urlopen(base + '/books', timeout=5) as http_resp:
                catalog = json.loads(http_resp.read())
            book_id = next(b['id'] for b in catalog if b['id'] != 'demo')

            with urllib.request.urlopen(f'{base}/books/{book_id}/page/1/words', timeout=15) as resp_full:
                etag_full = resp_full.headers.get('ETag')
                words_full = json.loads(resp_full.read())
            self.assertNotIn('cropBox', words_full)
            self.assertTrue(words_full['words'])

            with mock.patch.object(books.DEFAULT_PAGE_CACHE, 'render_page', return_value=cropped_png):
                with urllib.request.urlopen(f'{base}/books/{book_id}/page/1/words?crop=1', timeout=15) as resp_crop:
                    etag_crop = resp_crop.headers.get('ETag')
                    words_crop = json.loads(resp_crop.read())
                with urllib.request.urlopen(f'{base}/books/{book_id}/page/1/locate?position=0&crop=1', timeout=15) as resp_loc:
                    loc_crop = json.loads(resp_loc.read())

            self.assertEqual(words_crop['cropBox'], expected_cb)
            self.assertNotEqual(etag_full, etag_crop)
            self.assertEqual(len(words_crop['words']), len(words_full['words']))
            first_expected = app_mod._remap_norm_rect_to_crop(words_full['words'][0], expected_cb)
            self.assertEqual(words_crop['words'][0]['x'], first_expected['x'])
            self.assertEqual(words_crop['words'][0]['y'], first_expected['y'])
            self.assertEqual(words_crop['words'][0]['w'], first_expected['w'])
            self.assertEqual(words_crop['words'][0]['h'], first_expected['h'])

            self.assertTrue(loc_crop['locatable'])
            self.assertEqual(loc_crop['cropBox'], expected_cb)
            self.assertEqual(loc_crop['imageSize'], {'width': 500, 'height': 600})
            self.assertEqual(loc_crop['imageWidth'], 500)
            self.assertEqual(loc_crop['imageHeight'], 600)
        finally:
            server.shutdown()
            server.server_close()
            thr.join(timeout=2)
            db_mod.close_all(app_mod.DB_PATH)
            app_mod.read_book.cache_clear()
            app_mod.book_pdf.cache_clear()
            books.DEFAULT_PAGE_CACHE.clear()
            app_mod.DATA, app_mod.DB_PATH, app_mod.LIBRARY, app_mod.MEMORY_DIR, app_mod.NOTEBOOKS_DIR = orig
            tmp.cleanup()


if __name__ == '__main__':
    unittest.main()
