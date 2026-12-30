"""Tests for FTS5 search, TOC extraction, stat-cached library sync, and concurrent HTTP."""
import io
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zipfile import ZipFile

import app as app_mod
import books as books_mod
from chatgpt import ChatGPTProvider
import db as db_mod
import shelf
from fixtures import epub, pdf


def _epub3_with_nav():
    buf = io.BytesIO()
    with ZipFile(buf, 'w') as zf:
        zf.writestr(
            'META-INF/container.xml',
            '<container><rootfiles><rootfile full-path="OEBPS/content.opf"/></rootfiles></container>',
        )
        zf.writestr(
            'OEBPS/content.opf',
            '''<package xmlns="http://www.idpf.org/2007/opf" version="3.0">
              <metadata><title>EPUB3 Nav</title></metadata>
              <manifest>
                <item id="nav" href="nav.xhtml" properties="nav" media-type="application/xhtml+xml"/>
                <item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/>
                <item id="c2" href="ch2.xhtml" media-type="application/xhtml+xml"/>
              </manifest>
              <spine><itemref idref="c1"/><itemref idref="c2"/></spine>
            </package>''',
        )
        zf.writestr(
            'OEBPS/nav.xhtml',
            '''<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">
              <body><nav epub:type="toc"><ol>
                <li><a href="ch1.xhtml">Capítulo 1</a></li>
                <li><a href="ch2.xhtml">Capítulo 2</a>
                  <ol><li><a href="ch2.xhtml#sec">Sección 2.1</a></li></ol>
                </li>
              </ol></nav></body></html>''',
        )
        zf.writestr('OEBPS/ch1.xhtml', '<html><p>Inicio.</p></html>')
        zf.writestr('OEBPS/ch2.xhtml', '<html><p>Desarrollo.</p></html>')
    return buf.getvalue()


def _epub2_with_ncx():
    buf = io.BytesIO()
    with ZipFile(buf, 'w') as zf:
        zf.writestr(
            'META-INF/container.xml',
            '<container><rootfiles><rootfile full-path="OEBPS/content.opf"/></rootfiles></container>',
        )
        zf.writestr(
            'OEBPS/content.opf',
            '''<package xmlns="http://www.idpf.org/2007/opf" version="2.0">
              <metadata><title>EPUB2 NCX</title></metadata>
              <manifest>
                <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>
                <item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/>
                <item id="c2" href="ch2.xhtml" media-type="application/xhtml+xml"/>
              </manifest>
              <spine toc="ncx"><itemref idref="c1"/><itemref idref="c2"/></spine>
            </package>''',
        )
        zf.writestr(
            'OEBPS/toc.ncx',
            '''<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/">
              <navMap>
                <navPoint id="n1"><navLabel><text>Prólogo</text></navLabel><content src="ch1.xhtml"/></navPoint>
                <navPoint id="n2"><navLabel><text>Epílogo</text></navLabel><content src="ch2.xhtml"/></navPoint>
              </navMap>
            </ncx>''',
        )
        zf.writestr('OEBPS/ch1.xhtml', '<html><p>Prólogo texto.</p></html>')
        zf.writestr('OEBPS/ch2.xhtml', '<html><p>Epílogo texto.</p></html>')
    return buf.getvalue()


def _pdf_with_outline():
    """Minimal 2-page PDF with an /Outlines hierarchy."""
    draw1 = b'BT /F1 18 Tf 50 720 Td (Pagina uno contenido.) Tj ET'
    draw2 = b'BT /F1 18 Tf 50 720 Td (Pagina dos sesgo cognitivo.) Tj ET'
    objects = [
        b'<< /Type /Catalog /Pages 2 0 R /Outlines 7 0 R >>',
        b'<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>',
        b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 5 0 R >> >> /Contents 6 0 R >>',
        b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 5 0 R >> >> /Contents 10 0 R >>',
        b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
        b'<< /Length %d >>\nstream\n%s\nendstream' % (len(draw1), draw1),
        b'<< /Type /Outlines /First 8 0 R /Last 9 0 R /Count 2 >>',
        b'<< /Title (Uno) /Parent 7 0 R /Next 9 0 R /Dest [3 0 R /Fit] >>',
        b'<< /Title (Dos) /Parent 7 0 R /Prev 8 0 R /Dest [4 0 R /Fit] >>',
        b'<< /Length %d >>\nstream\n%s\nendstream' % (len(draw2), draw2),
    ]
    out = b'%PDF-1.4\n'
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += b'%d 0 obj\n%s\nendobj\n' % (i, obj)
    xref = len(out)
    out += b'xref\n0 %d\n0000000000 65535 f \n' % (len(objects) + 1)
    out += b''.join(b'%010d 00000 n \n' % offset for offset in offsets)
    return out + b'trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n' % (len(objects) + 1, xref)


class FtsAndTocTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / 'fts.sqlite3'
        self.conn = db_mod.initialize(self.db_path)

    def tearDown(self):
        db_mod.close_all(self.db_path)
        self.tmpdir.cleanup()

    def test_fts5_diacritics_ranking_and_sanitization(self):
        book_a = 'a' * 64
        book_b = 'b' * 64
        frags_a = [
            {'page': 1, 'text': 'En esta página aparece el concepto una vez.'},
            {'page': 2, 'text': 'Página tras página, la página muestra el sesgo de confirmación.'},
            {'page': 3, 'text': 'Texto sin coincidencias relevantes.'},
        ]
        frags_b = [
            {'page': 1, 'text': 'Otro libro habla sobre el sesgo estadístico en encuestas.'},
        ]
        db_mod.index_book_fragments(self.conn, book_a, frags_a)
        db_mod.index_book_fragments(self.conn, book_b, frags_b)
        self.conn.commit()

        # Diacritic-insensitive Spanish match: pagina <-> página
        hits = db_mod.search_fts(self.conn, 'pagina', book_id=book_a)
        self.assertEqual(len(hits), 2)
        # BM25 ranks fragment with 3 occurrences ahead of fragment with 1 occurrence.
        self.assertEqual(hits[0]['fragment_idx'], 1)
        self.assertEqual(hits[0]['page'], 2)
        self.assertIn('<mark>', hits[0]['snippet'])
        self.assertIn('</mark>', hits[0]['snippet'])

        # Cross-book vs book-scoped search for 'sesgo'
        all_hits = db_mod.search_fts(self.conn, 'sesgo')
        self.assertEqual({h['book_id'] for h in all_hits}, {book_a, book_b})
        scoped_hits = db_mod.search_fts(self.conn, 'sesgo', book_id=book_b)
        self.assertEqual(len(scoped_hits), 1)
        self.assertEqual(scoped_hits[0]['book_id'], book_b)

        # Safe handling of empty / punctuation-only queries
        self.assertEqual(db_mod.search_fts(self.conn, ''), [])
        self.assertEqual(db_mod.search_fts(self.conn, '¿¡... " () * :!?'), [])

        # WAL mode enabled on file-backed DB
        mode = self.conn.execute('PRAGMA journal_mode').fetchone()[0]
        self.assertEqual(mode.lower(), 'wal')

    def test_toc_extraction_epub3_epub2_and_pdf(self):
        toc3 = books_mod.extract_toc('libro3.epub', _epub3_with_nav())
        self.assertEqual(toc3, [
            {'title': 'Capítulo 1', 'page': 1, 'level': 0},
            {'title': 'Capítulo 2', 'page': 2, 'level': 0},
            {'title': 'Sección 2.1', 'page': 2, 'level': 1},
        ])

        toc2 = books_mod.extract_toc('libro2.epub', _epub2_with_ncx())
        self.assertEqual(toc2, [
            {'title': 'Prólogo', 'page': 1, 'level': 0},
            {'title': 'Epílogo', 'page': 2, 'level': 0},
        ])

        # EPUB without nav/ncx returns [] gracefully
        self.assertEqual(books_mod.extract_toc('plain.epub', epub()), [])

        if shutil.which('pdftohtml'):
            pdf_toc = books_mod.extract_toc('outline.pdf', _pdf_with_outline())
            self.assertEqual(pdf_toc, [
                {'title': 'Uno', 'page': 1, 'level': 0},
                {'title': 'Dos', 'page': 2, 'level': 0},
            ])
            # PDF without outline returns []
            self.assertEqual(books_mod.extract_toc('simple.pdf', pdf()), [])

    def test_path_and_bytes_extraction_and_toc_parity(self):
        tmp = Path(self.tmpdir.name)

        # EPUB3 nav: extract & extract_toc parity for bytes, Path, str
        epub3_bytes = _epub3_with_nav()
        epub3_path = tmp / 'libro3.epub'
        epub3_path.write_bytes(epub3_bytes)
        self.assertEqual(
            books_mod.extract('libro3.epub', epub3_bytes),
            books_mod.extract('libro3.epub', epub3_path),
        )
        self.assertEqual(
            books_mod.extract('libro3.epub', epub3_bytes),
            books_mod.extract('libro3.epub', str(epub3_path)),
        )
        self.assertEqual(
            books_mod.extract_toc('libro3.epub', epub3_bytes),
            books_mod.extract_toc('libro3.epub', epub3_path),
        )
        self.assertEqual(
            books_mod.extract_toc('libro3.epub', epub3_bytes),
            books_mod.extract_toc('libro3.epub', str(epub3_path)),
        )
        # Passing book_id skips redundant SHA-256 hashing on Path
        with patch.object(books_mod, '_sha256_source', side_effect=AssertionError('should skip sha256')):
            book_with_id = books_mod.extract('libro3.epub', epub3_path, book_id='preset-id')
        self.assertEqual(book_with_id['id'], 'preset-id')

        # EPUB2 NCX: extract_toc parity
        epub2_bytes = _epub2_with_ncx()
        epub2_path = tmp / 'libro2.epub'
        epub2_path.write_bytes(epub2_bytes)
        self.assertEqual(
            books_mod.extract_toc('libro2.epub', epub2_bytes),
            books_mod.extract_toc('libro2.epub', epub2_path),
        )

        # PDF: extract & extract_toc parity for bytes, Path, str (zero temp file for Path)
        if shutil.which('pdftotext'):
            pdf_bytes = _pdf_with_outline()
            pdf_path = tmp / 'outline.pdf'
            pdf_path.write_bytes(pdf_bytes)
            self.assertEqual(
                books_mod.extract('outline.pdf', pdf_bytes),
                books_mod.extract('outline.pdf', pdf_path),
            )
            self.assertEqual(
                books_mod.extract('outline.pdf', pdf_bytes),
                books_mod.extract('outline.pdf', str(pdf_path)),
            )
            with patch.object(books_mod, '_sha256_source', side_effect=AssertionError('should skip sha256')):
                pdf_with_id = books_mod.extract('outline.pdf', pdf_path, book_id='pdf-preset-id')
            self.assertEqual(pdf_with_id['id'], 'pdf-preset-id')

        if shutil.which('pdftohtml'):
            pdf_bytes = _pdf_with_outline()
            pdf_path = tmp / 'outline.pdf'
            pdf_path.write_bytes(pdf_bytes)
            expected_toc = books_mod.extract_toc('outline.pdf', pdf_bytes)
            with patch.object(books_mod.tempfile, 'NamedTemporaryFile', side_effect=AssertionError('no temp file for Path')):
                path_toc = books_mod.extract_toc('outline.pdf', pdf_path)
                str_toc = books_mod.extract_toc('outline.pdf', str(pdf_path))
            self.assertEqual(path_toc, expected_toc)
            self.assertEqual(str_toc, expected_toc)

    def test_index_book_fragments_chunked_and_skips_delete_for_new_book(self):
        book_id = 'f' * 64
        gen = (
            {'page': (i // 3) + 1, 'text': '' if i == 5 else f'Fragmento número {i} sobre lectura.'}
            for i in range(12)
        )
        # First index should succeed with small batch_size and return non-empty count.
        count = db_mod.index_book_fragments(self.conn, book_id, gen, batch_size=4)
        self.assertEqual(count, 11)
        self.assertTrue(db_mod.is_book_indexed(self.conn, book_id))
        self.assertEqual(
            self.conn.execute('SELECT COUNT(*) FROM fragments_fts WHERE book_id = ?', (book_id,)).fetchone()[0],
            11,
        )

        # Re-indexing replaces previous rows (including shrinking to 2 rows).
        new_count = db_mod.index_book_fragments(
            self.conn,
            book_id,
            [{'page': 1, 'text': 'Único fragmento actualizado.'}, {'page': 2, 'text': 'Segundo fragmento.'}],
            batch_size=1,
        )
        self.assertEqual(new_count, 2)
        self.assertEqual(
            self.conn.execute('SELECT COUNT(*) FROM fragments_fts WHERE book_id = ?', (book_id,)).fetchone()[0],
            2,
        )
        self.assertEqual(len(db_mod.search_fts(self.conn, 'actualizado', book_id=book_id)), 1)
        self.assertEqual(db_mod.search_fts(self.conn, 'lectura', book_id=book_id), [])

        # Confirm DELETE is skipped for brand-new book IDs.
        class SpyConn:
            def __init__(self, real):
                self._real = real
                self.sql = []

            def execute(self, sql, params=()):
                self.sql.append(sql)
                return self._real.execute(sql, params)

            def executemany(self, sql, params):
                self.sql.append(sql)
                return self._real.executemany(sql, params)

        spy = SpyConn(self.conn)
        db_mod.index_book_fragments(spy, 'e' * 64, [{'page': 1, 'text': 'Nuevo libro.'}], batch_size=2)
        self.assertFalse(any(s.lstrip().upper().startswith('DELETE') for s in spy.sql), spy.sql)

    def test_stat_cached_library_sync(self):
        shelf.clear_stat_cache()
        lib_dir = Path(self.tmpdir.name) / 'library'
        lib_dir.mkdir()
        target = lib_dir / 'ensayo.epub'
        target.write_bytes(epub())
        old = time.time() - 10
        os.utime(target, (old, old))

        # First call hashes the file; second call hits stat cache without opening/reading bytes.
        first_digest = shelf.digest_of(target)
        with patch.object(Path, 'open', side_effect=AssertionError('should use stat cache')):
            second_digest = shelf.digest_of(target)
        self.assertEqual(first_digest, second_digest)

        # Updating file size/mtime invalidates the cache.
        target.write_bytes(target.read_bytes() + b' ')
        future = old + 5
        os.utime(target, (future, future))
        third_digest = shelf.digest_of(target)
        self.assertNotEqual(first_digest, third_digest)

        # sync ingests once and skips unchanged files on subsequent calls.
        target.write_bytes(epub())
        os.utime(target, (old, old))
        known = set()
        inserted = []

        def insert(book, source):
            known.add(book['id'])
            inserted.append((book['id'], source))

        added1 = shelf.sync(lib_dir, known.__contains__, insert)
        added2 = shelf.sync(lib_dir, known.__contains__, insert)
        self.assertEqual(added1, 1)
        self.assertEqual(added2, 0)
        self.assertEqual(len(inserted), 1)

    def test_dead_thread_connections_are_reaped(self):
        leak_db = Path(self.tmpdir.name) / 'leak.sqlite3'
        key = db_mod._db_key(leak_db)
        captured = []
        cap_lock = threading.Lock()

        def worker():
            c = db_mod.get_connection(leak_db)
            c.execute('SELECT 1')
            with cap_lock:
                captured.append(c)

        try:
            threads = [threading.Thread(target=worker) for _ in range(25)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)

            # Registering a connection on this live thread prunes dead-thread entries.
            db_mod.get_connection(leak_db)
            with db_mod._registry_lock:
                entries = list(db_mod._open_connections.get(key, []))
                live_tids = {t.ident for t in threading.enumerate()}
            self.assertTrue(entries)
            self.assertTrue(all(tid in live_tids for tid, _ in entries))
            self.assertEqual(len(entries), 1)
            for dead_conn in captured:
                with self.assertRaises(sqlite3.ProgrammingError):
                    dead_conn.execute('SELECT 1')

            # Explicit reap_dead_connections(path) reaps subsequent short-lived threads.
            release = threading.Event()
            opened = []
            opened_lock = threading.Lock()

            def held_worker():
                c = db_mod.get_connection(leak_db)
                c.execute('SELECT 1')
                with opened_lock:
                    opened.append(c)
                release.wait(timeout=5)

            more_threads = [threading.Thread(target=held_worker) for _ in range(10)]
            for t in more_threads:
                t.start()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                with opened_lock:
                    if len(opened) == 10:
                        break
                time.sleep(0.01)
            release.set()
            for t in more_threads:
                t.join(timeout=5)
            reaped = db_mod.reap_dead_connections(leak_db)
            self.assertEqual(reaped, 10)
            with db_mod._registry_lock:
                self.assertEqual(len(db_mod._open_connections.get(key, [])), 1)
            for dead_conn in opened:
                with self.assertRaises(sqlite3.ProgrammingError):
                    dead_conn.execute('SELECT 1')
        finally:
            db_mod.close_all(leak_db)

    def test_hot_path_indexes_used_by_query_planner(self):
        expected_indexes = {
            'idx_reading_page_events_device',
            'idx_reading_page_events_start_time',
            'idx_reading_stats_books_last_device',
            'idx_memory_entries_updated_at',
        }
        rows = self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index'"
        ).fetchall()
        existing = {row[0] for row in rows}
        self.assertTrue(expected_indexes.issubset(existing), existing)

        plan_events = ' '.join(
            str(row[3])
            for row in self.conn.execute(
                'EXPLAIN QUERY PLAN SELECT * FROM reading_page_events WHERE device = ?',
                ('dev-1',),
            ).fetchall()
        )
        self.assertIn('idx_reading_page_events_device', plan_events)

        plan_stats = ' '.join(
            str(row[3])
            for row in self.conn.execute(
                'EXPLAIN QUERY PLAN SELECT * FROM reading_stats_books WHERE last_device = ?',
                ('dev-1',),
            ).fetchall()
        )
        self.assertIn('idx_reading_stats_books_last_device', plan_stats)


class ConcurrentServerTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmpdir.name) / 'data'
        self.lib_dir = self.data_dir / 'library'
        self.lib_dir.mkdir(parents=True)
        self.db_path = self.data_dir / 'library.sqlite3'

        # Seed a real PDF in the library with an aged mtime so sync ingests it immediately.
        self.pdf_bytes = _pdf_with_outline()
        pdf_path = self.lib_dir / 'sesgos.pdf'
        pdf_path.write_bytes(self.pdf_bytes)
        old = time.time() - 10
        os.utime(pdf_path, (old, old))

        self._saved = (
            app_mod.DATA,
            app_mod.DB_PATH,
            app_mod.LIBRARY,
            app_mod.NARRATION,
        )
        app_mod.DATA = self.data_dir
        app_mod.DB_PATH = self.db_path
        app_mod.LIBRARY = self.lib_dir
        app_mod.NARRATION = app_mod.NarrationCache(self.data_dir / 'narration')
        app_mod.initialize()
        app_mod.refresh_library()
        app_mod.read_book.cache_clear()

        self.server = app_mod.ReusableThreadingHTTPServer(('127.0.0.1', 0), app_mod.Handler)
        self.server.auth = ChatGPTProvider(self.data_dir)
        self.port = self.server.server_address[1]
        self.base = f'http://127.0.0.1:{self.port}'
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        db_mod.close_all(self.db_path)
        app_mod.read_book.cache_clear()
        (
            app_mod.DATA,
            app_mod.DB_PATH,
            app_mod.LIBRARY,
            app_mod.NARRATION,
        ) = self._saved
        self.tmpdir.cleanup()

    def _get(self, path, headers=None):
        req = Request(self.base + path, headers=headers or {})
        with urlopen(req, timeout=10) as resp:
            return resp.status, dict(resp.headers), resp.read()

    def _post_json(self, path, body):
        data = json.dumps(body).encode('utf-8')
        req = Request(
            self.base + path,
            data=data,
            method='POST',
            headers={'Content-Type': 'application/json', 'Origin': self.base},
        )
        with urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode('utf-8'))

    def _delete(self, path):
        req = Request(self.base + path, method='DELETE', headers={'Origin': self.base})
        with urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode('utf-8'))

    def test_concurrent_endpoints_etag_annotations_and_ask(self):
        status, _, raw = self._get('/books')
        self.assertEqual(status, 200)
        catalog = json.loads(raw)
        pdf_entry = next(b for b in catalog if b['kind'] == 'pdf')
        book_id = pdf_entry['id']

        # Concurrent GET requests across ThreadingHTTPServer
        paths = [
            '/books',
            '/config',
            f'/books/{book_id}/toc',
            f'/books/{book_id}/annotations',
            '/search?q=pagina',
            f'/search?q=sesgo&book_id={book_id}',
        ] * 4

        def fetch(p):
            st, _, body = self._get(p)
            return p, st, json.loads(body)

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(fetch, paths))

        for path, st, payload in results:
            self.assertEqual(st, 200, msg=path)
            if path.startswith('/search?q=sesgo'):
                self.assertGreaterEqual(len(payload['results']), 1)

        # /config playback_speed persistence + clamping
        st, cfg = self._post_json('/config', {'playback_speed': 1.5})
        self.assertEqual(st, 200)
        self.assertEqual(cfg['playback_speed'], 1.5)
        st, cfg_clamp = self._post_json('/config', {'playback_speed': 9.9})
        self.assertEqual(st, 200)
        self.assertEqual(cfg_clamp['playback_speed'], 2.5)

        # Annotations POST -> GET -> export.md -> DELETE
        st, created = self._post_json(f'/books/{book_id}/annotations', {
            'fragment_idx': 0,
            'page': 1,
            'quote': 'Pagina uno contenido.',
            'note': 'Prueba concurrente',
            'color': 'cyan',
        })
        self.assertEqual(st, 201)
        aid = created['id']

        st, _, md_bytes = self._get(f'/books/{book_id}/annotations/export.md')
        self.assertEqual(st, 200)
        self.assertIn('Prueba concurrente', md_bytes.decode('utf-8'))

        st, deleted = self._delete(f'/books/{book_id}/annotations/{aid}')
        self.assertEqual(st, 200)
        self.assertTrue(deleted['ok'])

        # /ask local action persists highlight into created_annotations
        st, ask_resp = self._post_json('/ask', {
            'id': book_id,
            'position': 0,
            'question': 'Subrayá este párrafo en rosa: importante',
        })
        self.assertEqual(st, 200)
        self.assertEqual(ask_resp['actions'][0]['type'], 'highlight')
        self.assertEqual(len(ask_resp['created_annotations']), 1)
        self.assertEqual(ask_resp['created_annotations'][0]['color'], 'pink')

        # ETag / 304 on PDF page render
        if shutil.which('pdftoppm'):
            st, headers, png = self._get(f'/books/{book_id}/page/1')
            self.assertEqual(st, 200)
            self.assertTrue(png.startswith(b'\x89PNG'))
            etag = headers.get('ETag')
            self.assertTrue(etag)
            self.assertIn('max-age=', headers.get('Cache-Control', ''))
            with self.assertRaises(HTTPError) as ctx:
                self._get(f'/books/{book_id}/page/1', headers={'If-None-Match': etag})
            try:
                self.assertEqual(ctx.exception.code, 304)
            finally:
                ctx.exception.close()

    def test_tcp_nodelay_global_search_rich_catalog_and_cover(self):
        # TCP_NODELAY enabled on Handler
        self.assertTrue(app_mod.Handler.disable_nagle_algorithm)

        # Rich catalog metadata on GET /books
        st, _, raw = self._get('/books')
        self.assertEqual(st, 200)
        catalog = json.loads(raw)
        demo_entry = next(b for b in catalog if b['id'] == 'demo')
        pdf_entry = next(b for b in catalog if b['kind'] == 'pdf')
        book_id = pdf_entry['id']

        for entry in (demo_entry, pdf_entry):
            for key in ('id', 'title', 'kind', 'pages', 'position', 'parts_count', 'percent', 'cover_url'):
                self.assertIn(key, entry)
        self.assertIsNone(demo_entry['cover_url'])
        self.assertEqual(pdf_entry['cover_url'], f'/books/{book_id}/cover')
        self.assertEqual(pdf_entry['pages'], 2)
        self.assertGreaterEqual(pdf_entry['parts_count'], 2)
        self.assertEqual(pdf_entry['position'], 0)
        self.assertEqual(pdf_entry['percent'], 0)

        # POST /progress updates cached catalog position & percent without invalidating cache
        last_idx = demo_entry['parts_count'] - 1
        st, resp = self._post_json('/progress', {'id': 'demo', 'position': last_idx})
        self.assertEqual(st, 200)
        self.assertTrue(resp['ok'])

        st, _, raw_after = self._get('/books')
        self.assertEqual(st, 200)
        demo_after = next(b for b in json.loads(raw_after) if b['id'] == 'demo')
        self.assertEqual(demo_after['position'], last_idx)
        self.assertEqual(demo_after['percent'], 100)

        # Insert an unindexed book directly into SQLite to verify lazy indexing on global /search
        extra_id = 'c' * 64
        extra_book = {
            'id': extra_id,
            'title': 'Ensayo de Prueba',
            'kind': 'epub',
            'pages': 1,
            'parts': [{'page': 1, 'text': 'El término exclusivo cuanticos aparece aquí.'}],
        }
        with app_mod.database() as conn:
            conn.execute(
                'INSERT OR REPLACE INTO books (id, book, pdf, source, position) VALUES (?, ?, NULL, NULL, 0)',
                (extra_id, json.dumps(extra_book)),
            )

        # Cross-book global search (no book_id) lazily indexes and enriches results
        st, _, search_raw = self._get('/search?q=cuanticos')
        self.assertEqual(st, 200)
        hits = json.loads(search_raw)['results']
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]['book_id'], extra_id)
        self.assertEqual(hits[0]['book_title'], 'Ensayo de Prueba')
        self.assertEqual(hits[0]['title'], 'Ensayo de Prueba')
        self.assertEqual(hits[0]['book_kind'], 'epub')

        # Scoped/global search for PDF also carries book_title, title, book_kind
        st, _, pdf_search_raw = self._get('/search?q=sesgo')
        self.assertEqual(st, 200)
        pdf_hits = json.loads(pdf_search_raw)['results']
        self.assertGreaterEqual(len(pdf_hits), 1)
        pdf_hit = next(h for h in pdf_hits if h['book_id'] == book_id)
        self.assertEqual(pdf_hit['book_title'], pdf_entry['title'])
        self.assertEqual(pdf_hit['title'], pdf_entry['title'])
        self.assertEqual(pdf_hit['book_kind'], 'pdf')

        # /books/<id>/cover: 404 for demo and missing book
        with self.assertRaises(HTTPError) as ctx_demo:
            self._get('/books/demo/cover')
        try:
            self.assertEqual(ctx_demo.exception.code, 404)
        finally:
            ctx_demo.exception.close()

        with self.assertRaises(HTTPError) as ctx_missing:
            self._get(f'/books/{"d" * 64}/cover')
        try:
            self.assertEqual(ctx_missing.exception.code, 404)
        finally:
            ctx_missing.exception.close()

        # /books/<id>/cover: 200 + ETag + 304 for source PDF and BLOB PDF fallback
        if shutil.which('pdftoppm'):
            st, headers, cover_png = self._get(f'/books/{book_id}/cover')
            self.assertEqual(st, 200)
            self.assertTrue(cover_png.startswith(b'\x89PNG'))
            etag = headers.get('ETag')
            self.assertTrue(etag)
            self.assertEqual(headers.get('Cache-Control'), 'private, max-age=3600')
            with self.assertRaises(HTTPError) as ctx_304:
                self._get(f'/books/{book_id}/cover', headers={'If-None-Match': etag})
            try:
                self.assertEqual(ctx_304.exception.code, 304)
            finally:
                ctx_304.exception.close()

            # BLOB-only PDF cover fallback
            blob_id = 'e' * 64
            blob_book = {
                'id': blob_id,
                'title': 'PDF Blob',
                'kind': 'pdf',
                'pages': 1,
                'parts': [{'page': 1, 'text': 'Contenido blob.'}],
            }
            with app_mod.database() as conn:
                conn.execute(
                    'INSERT OR REPLACE INTO books (id, book, pdf, source, position) VALUES (?, ?, ?, NULL, 0)',
                    (blob_id, json.dumps(blob_book), self.pdf_bytes),
                )
            st_blob, blob_headers, blob_png = self._get(f'/books/{blob_id}/cover')
            self.assertEqual(st_blob, 200)
            self.assertTrue(blob_png.startswith(b'\x89PNG'))
            self.assertTrue(blob_headers.get('ETag'))
            with self.assertRaises(HTTPError) as ctx_blob_304:
                self._get(f'/books/{blob_id}/cover', headers={'If-None-Match': blob_headers['ETag']})
            try:
                self.assertEqual(ctx_blob_304.exception.code, 304)
            finally:
                ctx_blob_304.exception.close()


if __name__ == '__main__':
    unittest.main()
