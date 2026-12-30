"""Tests for C++ poppler-cpp worker, E-Ink 4/8-bit + autocrop, MB LRU cache, and HTTP/1.1 Keep-Alive."""
import gzip
import http.client
import json
import os
import tempfile
import threading
import time
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import app
import books
import db as db_mod
import opds as opds_mod
import shelf
import stats as stats_mod


def _make_pdf(pages=3):
    objects = []
    kids = [f'{3 + p * 2} 0 R'.encode() for p in range(pages)]
    font_num = 3 + pages * 2
    objects.append(b'<< /Type /Catalog /Pages 2 0 R >>')
    objects.append(b'<< /Type /Pages /Kids [' + b' '.join(kids) + b'] /Count ' + str(pages).encode() + b' >>')
    for p in range(1, pages + 1):
        cnum = 3 + (p - 1) * 2 + 1
        stream = (
            f'BT /F1 18 Tf 120 420 Td (Pagina {p}: prueba E-Ink con margenes amplios.) Tj ET'
        ).encode()
        objects.append(
            b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] '
            + f'/Resources << /Font << /F1 {font_num} 0 R >> >> /Contents {cnum} 0 R >>'.encode()
        )
        objects.append(f'<< /Length {len(stream)} >>stream\n'.encode() + stream + b'\nendstream')
    objects.append(b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>')

    out = b'%PDF-1.4\n'
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f'{i} 0 obj\n'.encode() + obj + b'\nendobj\n'
    xref = len(out)
    out += f'xref\n0 {len(objects) + 1}\n0000000000 65535 f \n'.encode()
    out += b''.join(f'{o:010d} 00000 n \n'.encode() for o in offsets)
    out += f'trailer<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n'.encode()
    return out


class RenderAndCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.pdf_path = self.root / 'sample.pdf'
        self.pdf_path.write_bytes(_make_pdf(3))

    def tearDown(self):
        self.tmp.cleanup()

    def test_worker_or_fallback_eink_and_autocrop(self):
        rgb = books.render_pdf_page(self.pdf_path, 1, scale_to=1200, fmt='rgb', crop=False)
        eink8 = books.render_pdf_page(self.pdf_path, 1, scale_to=1200, fmt='eink8', crop=True)
        eink4 = books.render_pdf_page(self.pdf_path, 1, scale_to=1200, fmt='eink4', crop=True)

        rw, rh = books.png_size(rgb)
        cw, ch = books.png_size(eink4)
        self.assertTrue(rgb.startswith(b'\x89PNG\r\n\x1a\n'))
        self.assertTrue(eink8.startswith(b'\x89PNG\r\n\x1a\n'))
        self.assertTrue(eink4.startswith(b'\x89PNG\r\n\x1a\n'))
        # Autocrop trims white margins so cropped dims <= original dims
        self.assertLessEqual(cw, rw)
        self.assertLessEqual(ch, rh)
        # 4-bit E-Ink + crop is smaller than RGB full page
        self.assertLess(len(eink4), len(rgb))

        with self.assertRaises(ValueError):
            books.normalize_render_format('invalid')

    def test_parallel_cpp_worker_pool_renders_concurrently(self):
        pages = [1, 2, 3, 1]
        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = [
                executor.submit(books.render_pdf_page, self.pdf_path, page, scale_to=1200, fmt='rgb', crop=False)
                for page in pages
            ]
            results = [future.result() for future in futures]
        self.assertEqual(len(results), 4)
        for png in results:
            self.assertIsInstance(png, bytes)
            self.assertTrue(png.startswith(b'\x89PNG\r\n\x1a\n'))
            w, h = books.png_size(png)
            self.assertGreater(w, 0)
            self.assertGreater(h, 0)

    def test_lru_byte_budget_eviction_ram_and_disk(self):
        cache_dir = self.root / 'cache'
        cache = books.PageRenderCache(
            cache_dir=cache_dir,
            max_memory_pages=64,
            max_memory_bytes=2000,
            max_disk_bytes=2500,
        )
        blob = b'\x89PNG' + b'x' * 796  # 800 bytes each
        cache.put_png('b1', 1, blob)
        cache.put_png('b1', 2, blob)
        cache.put_png('b1', 3, blob)
        # RAM budget is 2000 bytes -> only 2 items fit in RAM
        self.assertLessEqual(cache.memory_bytes(), 2000)

        # Oversized single item (> max_memory_bytes // 2 = 1000) refused from RAM
        huge = b'\x89PNG' + b'y' * 1200
        cache.put_png('b1', 9, huge)
        self.assertLessEqual(cache.memory_bytes(), 2000)

        # Trigger disk eviction
        for p in range(4, 12):
            cache.put_png('b1', p, blob)
        total_disk = sum(f.stat().st_size for f in cache_dir.rglob('*.png'))
        self.assertLessEqual(total_disk, 2500)

    def test_page_cache_generation_drops_stale_inflight_render(self):
        cache_dir = self.root / 'gen_cache'
        cache = books.PageRenderCache(cache_dir=cache_dir)
        started = threading.Event()
        release = threading.Event()
        stale_png = b'\x89PNG\r\n\x1a\nstale'

        def slow_render(_source, _page, scale_to=1500, fmt='rgb', crop=False):
            started.set()
            release.wait(timeout=5)
            return stale_png

        result = {}
        try:
            with patch.object(books, 'render_pdf_page', side_effect=slow_render):
                t = threading.Thread(
                    target=lambda: result.setdefault(
                        'png', cache.render_page('b1', self.pdf_path, 1)
                    )
                )
                t.start()
                self.assertTrue(started.wait(timeout=5))
                cache.clear()
                release.set()
                t.join(timeout=5)
                self.assertFalse(t.is_alive())
            self.assertEqual(result['png'], stale_png)
            self.assertIsNone(cache.get_png('b1', 1))
            self.assertEqual(cache.memory_bytes(), 0)
            self.assertEqual(list(cache_dir.rglob('*.png')), [])
        finally:
            release.set()
            cache.shutdown(wait=True)

    def test_page_cache_render_page_deduplicates_concurrent_misses(self):
        cache = books.PageRenderCache(cache_dir=self.root / 'dedupe_cache')
        started = threading.Event()
        release = threading.Event()
        calls = 0
        calls_lock = threading.Lock()
        fake_png = b'\x89PNG\r\n\x1a\ndedupe'

        def counting_render(_source, _page, scale_to=1500, fmt='rgb', crop=False):
            nonlocal calls
            with calls_lock:
                calls += 1
            started.set()
            release.wait(timeout=5)
            return fake_png

        try:
            with patch.object(books, 'render_pdf_page', side_effect=counting_render):
                with ThreadPoolExecutor(max_workers=6) as pool:
                    futures = [
                        pool.submit(cache.render_page, 'b1', self.pdf_path, 1)
                        for _ in range(6)
                    ]
                    self.assertTrue(started.wait(timeout=5))
                    time.sleep(0.05)
                    release.set()
                    results = [f.result(timeout=5) for f in futures]
            self.assertEqual(calls, 1)
            self.assertEqual(results, [fake_png] * 6)
            self.assertEqual(cache._render_inflight, {})

            # Exception cleans up _render_inflight so subsequent calls don't hang
            with patch.object(books, 'render_pdf_page', side_effect=RuntimeError('boom')):
                with self.assertRaises(RuntimeError):
                    cache.render_page('b1', self.pdf_path, 2)
            self.assertEqual(cache._render_inflight, {})
        finally:
            release.set()
            cache.shutdown(wait=True)


class HttpKeepAliveAndEinkTests(unittest.TestCase):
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

        pdf_bytes = _make_pdf(2)
        book = books.extract('eink-test.pdf', pdf_bytes)
        self.book_id = book['id']
        pdf_file = app.LIBRARY / 'eink-test.pdf'
        pdf_file.write_bytes(pdf_bytes)
        with app.database() as conn:
            conn.execute(
                'INSERT OR REPLACE INTO books (id, book, pdf, source) VALUES (?, ?, NULL, ?)',
                (self.book_id, json.dumps(book), str(pdf_file)),
            )

        self.server = app.ReusableThreadingHTTPServer(('127.0.0.1', 0), app.Handler)
        self.server.hub_mode = False
        self.server.run_mode = 'hub-gui'
        self.server.hub_url = ''
        self.server.device_id = 'test-pc'

        class DummyAuth:
            def status(self):
                return {'connected': False}

            def models(self):
                return []

        self.server.auth = DummyAuth()
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        db_mod.close_all(app.DB_PATH)
        app.DATA, app.DB_PATH, app.LIBRARY, app.MEMORY_DIR, app.NOTEBOOKS_DIR = self._orig
        self.tmp.cleanup()

    def test_keepalive_eink_crop_and_304(self):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        try:
            conn.request('GET', f'/books/{self.book_id}/page/1?format=eink&crop=1&scale=1000')
            r1 = conn.getresponse()
            body1 = r1.read()
            self.assertEqual(r1.status, 200)
            self.assertTrue(body1.startswith(b'\x89PNG'))
            etag = r1.getheader('ETag')
            self.assertTrue(etag)

            # Reuse same TCP socket (HTTP/1.1 Keep-Alive) for 304 Not Modified
            conn.request(
                'GET',
                f'/books/{self.book_id}/page/1?format=eink&crop=1&scale=1000',
                headers={'If-None-Match': etag},
            )
            r2 = conn.getresponse()
            body2 = r2.read()
            self.assertEqual(r2.status, 304)
            self.assertEqual(body2, b'')

            # Invalid format returns 400
            conn.request('GET', f'/books/{self.book_id}/page/1?format=bogus')
            r3 = conn.getresponse()
            r3.read()
            self.assertEqual(r3.status, 400)
        finally:
            conn.close()

    def test_static_gzip_and_etag_304(self):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        try:
            # GET /app.mjs with Accept-Encoding: gzip
            conn.request('GET', '/app.mjs', headers={'Accept-Encoding': 'gzip'})
            r1 = conn.getresponse()
            gz_body = r1.read()
            self.assertEqual(r1.status, 200)
            self.assertEqual(r1.getheader('Content-Encoding'), 'gzip')
            self.assertEqual(r1.getheader('Vary'), 'Accept-Encoding')
            self.assertEqual(gzip.decompress(gz_body), (app.WEB / 'app.mjs').read_bytes())

            # GET /style.css returns ETag and second GET with If-None-Match returns 304
            conn.request('GET', '/style.css')
            r2 = conn.getresponse()
            css_body = r2.read()
            self.assertEqual(r2.status, 200)
            self.assertIsNone(r2.getheader('Content-Encoding'))
            etag = r2.getheader('ETag')
            self.assertTrue(etag)
            self.assertEqual(css_body, (app.WEB / 'style.css').read_bytes())

            conn.request('GET', '/style.css', headers={'If-None-Match': etag})
            r3 = conn.getresponse()
            body3 = r3.read()
            self.assertEqual(r3.status, 304)
            self.assertEqual(body3, b'')
        finally:
            conn.close()

    def test_download_streams_multichunk_file(self):
        rel_name = 'stream-test.pdf'
        payload = (b'%PDF-1.4\n' + bytes(range(256)) * 600)  # ~153.6 KB (> 65536 chunk size)
        target = app.LIBRARY / rel_name
        target.write_bytes(payload)

        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        try:
            conn.request('GET', f'/download/{rel_name}')
            resp = conn.getresponse()
            body = resp.read()
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.getheader('Content-Length'), str(len(payload)))
            self.assertEqual(resp.getheader('Content-Disposition'), f'attachment; filename="{rel_name}"')
            self.assertEqual(resp.getheader('Content-Type'), 'application/pdf')
            self.assertEqual(body, payload)

            # Path traversal remains rejected
            conn.request('GET', '/download/../data/library.sqlite3')
            resp2 = conn.getresponse()
            resp2.read()
            self.assertEqual(resp2.status, 400)
        finally:
            conn.close()

    def test_cover_pdf_etag_304_and_disk_cache(self):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        try:
            conn.request('GET', '/cover/eink-test.pdf')
            r1 = conn.getresponse()
            body1 = r1.read()
            self.assertEqual(r1.status, 200)
            self.assertEqual(r1.getheader('Content-Type'), 'image/png')
            self.assertTrue(body1.startswith(b'\x89PNG'))
            etag = r1.getheader('ETag')
            self.assertTrue(etag)

            cached_files = list((app.DATA / 'covers').glob('*.cover'))
            self.assertEqual(len(cached_files), 1)

            conn.request('GET', '/cover/eink-test.pdf', headers={'If-None-Match': etag})
            r2 = conn.getresponse()
            body2 = r2.read()
            self.assertEqual(r2.status, 304)
            self.assertEqual(body2, b'')
        finally:
            conn.close()

    def test_epub_oversized_cover_skipped_before_read(self):
        epub_path = self.root / 'huge-cover.epub'
        with zipfile.ZipFile(epub_path, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(
                'META-INF/container.xml',
                '<container><rootfiles>'
                '<rootfile full-path="OEBPS/content.opf"/>'
                '</rootfiles></container>',
            )
            zf.writestr(
                'OEBPS/content.opf',
                '<package><metadata/><manifest>'
                '<item id="cov" href="cover.png" media-type="image/png" properties="cover-image"/>'
                '</manifest><spine/></package>',
            )
            zf.writestr('OEBPS/cover.png', b'\x00' * (opds_mod.MAX_COVER_BYTES + 1))

        read_entries = []
        orig_read = zipfile.ZipFile.read

        def tracking_read(self_zf, name, pwd=None):
            read_entries.append(name if isinstance(name, str) else name.filename)
            return orig_read(self_zf, name, pwd=pwd)

        with patch.object(zipfile.ZipFile, 'read', new=tracking_read):
            result = opds_mod.extract_epub_cover(epub_path)

        self.assertIsNone(result)
        self.assertNotIn('OEBPS/cover.png', read_entries)

    def test_api_devices_pending_counts(self):
        with app.database() as conn:
            stats_mod.register_device(conn, 'dev-a', name='A')
            stats_mod.register_device(conn, 'dev-b', name='B')
            stats_mod.register_device(conn, 'dev-c', name='C')
            stats_mod.enqueue_book_for_device(conn, 'dev-a', 'b1', 'Libro 1')
            stats_mod.enqueue_book_for_device(conn, 'dev-a', 'b2', 'Libro 2')
            done_item = stats_mod.enqueue_book_for_device(conn, 'dev-a', 'b3', 'Libro 3')
            stats_mod.update_queue_item(conn, 'dev-a', done_item['id'], 'delivered')
            stats_mod.enqueue_book_for_device(conn, 'dev-b', 'b1', 'Libro 1')
            cancelled = stats_mod.enqueue_book_for_device(conn, 'dev-c', 'b4', 'Libro 4')
            stats_mod.update_queue_item(conn, 'dev-c', cancelled['id'], 'cancelled')

        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        try:
            conn.request('GET', '/api/devices')
            resp = conn.getresponse()
            payload = json.loads(resp.read())
            self.assertEqual(resp.status, 200)
            counts = {d['device_id']: d['pending_queue'] for d in payload['devices']}
            self.assertEqual(counts, {'dev-a': 2, 'dev-b': 1, 'dev-c': 0})
        finally:
            conn.close()


class OpdsParityAndCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.lib_dir = self.root / 'library'
        self.lib_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir = self.root / 'covers'
        opds_mod.clear_caches()

    def tearDown(self):
        opds_mod.clear_caches()
        self.tmp.cleanup()

    def test_opds_extension_parity_while_shelf_sync_stays_pdf_epub(self):
        pdf_path = self.lib_dir / 'libro.pdf'
        pdf_path.write_bytes(_make_pdf(1))
        other_names = ['kindle.azw3', 'viejo.mobi', 'ruso.fb2', 'comic.cbz']
        for name in other_names:
            (self.lib_dir / name).write_bytes(b'dummy-book-content')
        (self.lib_dir / 'notas.txt').write_bytes(b'not-a-book')

        old_ts = time.time() - (shelf.SETTLE_SECONDS + 10)
        for p in self.lib_dir.iterdir():
            os.utime(p, (old_ts, old_ts))

        listed = {item['rel'] for item in opds_mod.list_library_books(self.lib_dir)}
        self.assertEqual(listed, {'libro.pdf', *other_names})

        shelf_only = {p.name for p in shelf.candidates(self.lib_dir)}
        self.assertEqual(shelf_only, {'libro.pdf'})

        inserted = []
        added = shelf.sync(
            self.lib_dir,
            lookup=lambda _digest: False,
            insert=lambda book, source: inserted.append((book['title'], Path(source).name)),
        )
        self.assertEqual(added, 1)
        self.assertEqual([name for _, name in inserted], ['libro.pdf'])

    def test_cached_cover_ram_lru_skips_disk_and_bounds(self):
        epub_path = self.lib_dir / 'jpeg-cover.epub'
        jpeg_bytes = b'\xff\xd8\xff\xe0' + b'j' * 120
        with zipfile.ZipFile(epub_path, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(
                'META-INF/container.xml',
                '<container><rootfiles>'
                '<rootfile full-path="OEBPS/content.opf"/>'
                '</rootfiles></container>',
            )
            zf.writestr(
                'OEBPS/content.opf',
                '<package><metadata/><manifest>'
                '<item id="cov" href="cover.jpg" media-type="image/jpeg" properties="cover-image"/>'
                '</manifest><spine/></package>',
            )
            zf.writestr('OEBPS/cover.jpg', jpeg_bytes)

        first = opds_mod.cached_cover(self.cache_dir, epub_path)
        self.assertEqual(first, (jpeg_bytes, 'image/jpeg'))

        # Repeated hit must come from RAM LRU without touching disk read_bytes()
        with patch.object(Path, 'read_bytes', side_effect=AssertionError('disk read should not happen')):
            second = opds_mod.cached_cover(self.cache_dir, epub_path)
        self.assertEqual(second, (jpeg_bytes, 'image/jpeg'))

        # OPDS feed reflects actual cover MIME type from RAM cache
        feed = opds_mod.build_opds_feed(self.lib_dir, base_url='http://127.0.0.1:8788')
        self.assertIn(b'type="image/jpeg"', feed)

        # After clearing caches, disk cache is read again
        opds_mod.clear_caches()
        read_calls = []
        orig_read_bytes = Path.read_bytes

        def counting_read_bytes(path_obj):
            read_calls.append(path_obj)
            return orig_read_bytes(path_obj)

        with patch.object(Path, 'read_bytes', new=counting_read_bytes):
            third = opds_mod.cached_cover(self.cache_dir, epub_path)
        self.assertEqual(third, (jpeg_bytes, 'image/jpeg'))
        self.assertEqual(len(read_calls), 1)

        # Count and byte bounds eviction
        opds_mod.clear_caches()
        blob = b'\x89PNG' + b'x' * 796  # 800 bytes
        with (
            patch.object(opds_mod, 'MAX_COVER_CACHE_ENTRIES', 2),
            patch.object(opds_mod, 'MAX_COVER_CACHE_BYTES', 2000),
        ):
            opds_mod._cover_ram_put(('a', 1, 800), blob, 'image/png')
            opds_mod._cover_ram_put(('b', 1, 800), blob, 'image/png')
            opds_mod._cover_ram_put(('c', 1, 800), blob, 'image/png')
            self.assertEqual(len(opds_mod._COVER_CACHE), 2)
            self.assertEqual(opds_mod._COVER_CACHE_BYTES, 1600)
            self.assertNotIn(('a', 1, 800), opds_mod._COVER_CACHE)
            self.assertIn(('b', 1, 800), opds_mod._COVER_CACHE)
            self.assertIn(('c', 1, 800), opds_mod._COVER_CACHE)

            # Oversized entry (> MAX_COVER_CACHE_BYTES) is skipped without evicting existing entries
            opds_mod._cover_ram_put(('huge', 1, 2500), b'z' * 2500, 'image/png')
            self.assertEqual(len(opds_mod._COVER_CACHE), 2)
            self.assertEqual(opds_mod._COVER_CACHE_BYTES, 1600)

        # Byte limit tighter than entry count limit
        opds_mod.clear_caches()
        with (
            patch.object(opds_mod, 'MAX_COVER_CACHE_ENTRIES', 10),
            patch.object(opds_mod, 'MAX_COVER_CACHE_BYTES', 1700),
        ):
            opds_mod._cover_ram_put(('x1', 1, 800), blob, 'image/png')
            opds_mod._cover_ram_put(('x2', 1, 800), blob, 'image/png')
            opds_mod._cover_ram_put(('x3', 1, 800), blob, 'image/png')
            self.assertEqual(len(opds_mod._COVER_CACHE), 2)
            self.assertLessEqual(opds_mod._COVER_CACHE_BYTES, 1700)

    def test_opds_catalog_and_feed_ttl_cache_and_mtime_invalidation(self):
        (self.lib_dir / 'alpha.epub').write_bytes(b'epub-data')
        (self.lib_dir / 'beta.pdf').write_bytes(b'%PDF-1.4\n')

        orig_candidates = shelf.candidates
        scan_calls = []

        def counting_candidates(directory, extensions=None):
            scan_calls.append((Path(directory), extensions))
            return orig_candidates(directory, extensions=extensions)

        clock = [100.0]
        with (
            patch.object(shelf, 'candidates', side_effect=counting_candidates),
            patch.object(opds_mod.time, 'monotonic', side_effect=lambda: clock[0]),
        ):
            books_all = opds_mod.list_library_books(self.lib_dir)
            books_again = opds_mod.list_library_books(self.lib_dir)
            books_filtered = opds_mod.list_library_books(self.lib_dir, query='alpha')
            self.assertEqual(len(scan_calls), 1)
            self.assertEqual(scan_calls[0][1], opds_mod.BOOK_EXTENSIONS)
            self.assertEqual(len(books_all), 2)
            self.assertEqual(len(books_again), 2)
            self.assertEqual([b['rel'] for b in books_filtered], ['alpha.epub'])

            # Feed builds reuse cached catalog and cache rendered XML bytes per key
            feed1 = opds_mod.build_opds_feed(self.lib_dir, base_url='http://127.0.0.1:8788')
            feed2 = opds_mod.build_opds_feed(self.lib_dir, base_url='http://127.0.0.1:8788')
            self.assertIs(feed1, feed2)
            self.assertEqual(len(scan_calls), 1)
            self.assertIn(b'alpha.epub', feed1)

            # Mutating returned dict must not corrupt the cached catalog
            books_all[0]['title'] = 'MUTATED'
            self.assertNotEqual(opds_mod.list_library_books(self.lib_dir)[0]['title'], 'MUTATED')

            # Adding a new file changes directory mtime_ns -> immediate invalidation within TTL
            before_mtime = self.lib_dir.stat().st_mtime_ns
            (self.lib_dir / 'gamma.azw3').write_bytes(b'azw3-data')
            if self.lib_dir.stat().st_mtime_ns == before_mtime:
                os.utime(self.lib_dir, ns=(before_mtime + 1_000_000, before_mtime + 1_000_000))

            books_new = opds_mod.list_library_books(self.lib_dir)
            self.assertEqual(len(scan_calls), 2)
            self.assertEqual({b['rel'] for b in books_new}, {'alpha.epub', 'beta.pdf', 'gamma.azw3'})

            feed3 = opds_mod.build_opds_feed(self.lib_dir, base_url='http://127.0.0.1:8788')
            self.assertIn(b'gamma.azw3', feed3)
            self.assertEqual(len(scan_calls), 2)

            # Advancing past CATALOG_CACHE_TTL triggers a fresh rescan
            clock[0] += opds_mod.CATALOG_CACHE_TTL + 0.1
            opds_mod.list_library_books(self.lib_dir)
            self.assertEqual(len(scan_calls), 3)

    def test_opds_search_self_link_encodes_query(self):
        (self.lib_dir / 'sci fi & co.epub').write_bytes(b'epub-data')
        root_feed = opds_mod.build_opds_feed(self.lib_dir, base_url='http://127.0.0.1:8788')
        self.assertIn(b'<link rel="self" href="http://127.0.0.1:8788/opds"', root_feed)

        search_feed = opds_mod.build_opds_feed(
            self.lib_dir,
            base_url='http://127.0.0.1:8788',
            query='sci fi & co',
        )
        self.assertIn(
            b'<link rel="self" href="http://127.0.0.1:8788/opds/search?q=sci%20fi%20%26%20co"',
            search_feed,
        )

    def test_opds_negative_cover_cache_ttl_and_clear(self):
        bad_pdf = self.lib_dir / 'corrupt.pdf'
        bad_pdf.write_bytes(b'not-a-valid-pdf')
        calls = 0

        def failing_render(_path):
            nonlocal calls
            calls += 1
            raise RuntimeError('corrupt pdf')

        clock = [100.0]
        with patch.object(opds_mod.time, 'monotonic', side_effect=lambda: clock[0]):
            # Calling without a PDF renderer must not poison the negative cache
            self.assertIsNone(opds_mod.cached_cover(self.cache_dir, bad_pdf, render_pdf_page1=None))
            self.assertIsNone(opds_mod.cached_cover(self.cache_dir, bad_pdf, render_pdf_page1=failing_render))
            self.assertEqual(calls, 1)

            # Repeat within TTL skips re-rendering
            clock[0] += opds_mod.NEGATIVE_COVER_TTL - 1.0
            self.assertIsNone(opds_mod.cached_cover(self.cache_dir, bad_pdf, render_pdf_page1=failing_render))
            self.assertEqual(calls, 1)

            # Advancing past TTL retries rendering
            clock[0] += 2.0
            self.assertIsNone(opds_mod.cached_cover(self.cache_dir, bad_pdf, render_pdf_page1=failing_render))
            self.assertEqual(calls, 2)

            # clear_caches() drops negative cache immediately
            opds_mod.clear_caches()
            self.assertIsNone(opds_mod.cached_cover(self.cache_dir, bad_pdf, render_pdf_page1=failing_render))
            self.assertEqual(calls, 3)


if __name__ == '__main__':
    unittest.main()
