"""Tests for backup/restore ZIP, PATCH annotations + undo, and HTTP cache/ETag helpers."""
import hashlib
import io
import json
import shutil
import stat
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import annotations as annotations_mod
import app
import backup as backup_mod
import books as books_mod
import db as db_mod
import memory as memory_mod
import notebooks as notebooks_mod
import opds as opds_mod


class _DummyAuth:
    def status(self):
        return {'connected': False}

    def models(self):
        return []


class BackupAndCacheTests(unittest.TestCase):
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
        self.server.device_id = 'backup-test'
        self.server.auth = _DummyAuth()
        self.base = f'http://127.0.0.1:{self.server.server_port}'
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        db_mod.close_all(app.DB_PATH)
        app.DATA, app.DB_PATH, app.LIBRARY, app.MEMORY_DIR, app.NOTEBOOKS_DIR = self._orig
        app._STATIC_CACHE.clear()
        app._clear_page_etag_cache()
        opds_mod.clear_caches()
        books_mod.DEFAULT_PAGE_CACHE.clear()
        self.tmp.cleanup()

    def _req(self, path, method='GET', body=None, headers=None):
        hdrs = {'Origin': self.base} if method in ('POST', 'PATCH', 'DELETE') else {}
        if headers:
            hdrs.update(headers)
        data = body
        if isinstance(body, dict):
            data = json.dumps(body).encode('utf-8')
            hdrs.setdefault('Content-Type', 'application/json')
        req = Request(self.base + path, data=data, headers=hdrs, method=method)
        return urlopen(req, timeout=10)

    def test_backup_wipe_restore_roundtrip(self):
        with app.database() as conn:
            created = annotations_mod.create_annotation(
                conn, 'demo', 0, 1, 'Cita importante', note='nota backup', color='cyan', source='user',
            )
            memory_mod.apply_delta(conn, app.MEMORY_DIR, {
                'scope': 'perfil',
                'op': 'append',
                'content': 'Preferencia de prueba',
            })
        notebooks_mod.sync_notebook_content(app.NOTEBOOKS_DIR, 'demo.md', '# Demo\n\nApunte persistente\n')
        (app.LIBRARY / 'ejemplo.txt').write_text('libro de prueba', encoding='utf-8')

        # Include books=1 via HTTP GET /api/backup
        with self._req('/api/backup?include_books=1') as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn('application/zip', resp.headers.get('Content-Type', ''))
            self.assertIn('lumbre-backup.zip', resp.headers.get('Content-Disposition', ''))
            zip_bytes = resp.read()

        # Verify manifest integrity inside the produced ZIP
        with zipfile.ZipFile(io.BytesIO(zip_bytes), 'r') as zf:
            names = set(zf.namelist())
            self.assertIn('manifest.json', names)
            self.assertIn('library.sqlite3', names)
            self.assertIn('library/ejemplo.txt', names)
            manifest = json.loads(zf.read('manifest.json').decode('utf-8'))
            self.assertEqual(manifest['schema_version'], backup_mod.SCHEMA_VERSION)
            for name, meta in manifest['entries'].items():
                actual_hash = hashlib.sha256(zf.read(name)).hexdigest()
                self.assertEqual(actual_hash, meta['sha256'])

        # Wipe destination directories completely
        db_mod.close_all(app.DB_PATH)
        for target in (app.DB_PATH, app.MEMORY_DIR, app.NOTEBOOKS_DIR, app.LIBRARY):
            if target.is_dir():
                shutil.rmtree(target)
            elif target.exists():
                target.unlink()
        app.DATA.mkdir(parents=True, exist_ok=True)
        app.LIBRARY.mkdir(parents=True, exist_ok=True)

        # Restore via HTTP POST /api/restore
        with self._req('/api/restore', method='POST', body=zip_bytes,
                       headers={'Content-Type': 'application/zip'}) as resp:
            self.assertEqual(resp.status, 200)
            result = json.loads(resp.read().decode('utf-8'))
        self.assertTrue(result['ok'])
        self.assertTrue(result['restored_db'])
        self.assertGreaterEqual(result['restored_memory'], 1)
        self.assertGreaterEqual(result['restored_notebooks'], 1)
        self.assertEqual(result['restored_library'], 1)

        # Verify data restored losslessly
        with app.database() as conn:
            anns = annotations_mod.list_annotations(conn, 'demo')
            self.assertEqual(len(anns), 1)
            self.assertEqual(anns[0]['id'], created['id'])
            self.assertEqual(anns[0]['note'], 'nota backup')
            self.assertEqual(anns[0]['color'], 'cyan')
            mem_entries = memory_mod.list_entries(conn, scope='perfil')
            self.assertTrue(any('Preferencia de prueba' in e['content'] for e in mem_entries))
        self.assertIn('Apunte persistente', (app.NOTEBOOKS_DIR / 'demo.md').read_text(encoding='utf-8'))
        self.assertEqual((app.LIBRARY / 'ejemplo.txt').read_text(encoding='utf-8'), 'libro de prueba')

    def test_malicious_and_corrupt_zips_rejected(self):
        # 1. Path traversal ../evil
        buf_trav = io.BytesIO()
        with zipfile.ZipFile(buf_trav, 'w') as zf:
            payload = b'evil'
            zf.writestr('../evil.txt', payload)
            zf.writestr('manifest.json', json.dumps({
                'schema_version': 1,
                'entries': {'../evil.txt': {'sha256': hashlib.sha256(payload).hexdigest(), 'size': len(payload)}},
            }))
        with self.assertRaises(ValueError):
            backup_mod.restore_backup_zip(buf_trav.getvalue(), app.DB_PATH, app.MEMORY_DIR, app.NOTEBOOKS_DIR)
        self.assertFalse((self.root / 'evil.txt').exists())

        # 2. Symlink entry
        buf_sym = io.BytesIO()
        with zipfile.ZipFile(buf_sym, 'w') as zf:
            zi = zipfile.ZipInfo('memoria/link.md')
            zi.create_system = 3  # Unix
            zi.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(zi, '/etc/passwd')
            zf.writestr('manifest.json', json.dumps({
                'schema_version': 1,
                'entries': {'memoria/link.md': {'sha256': hashlib.sha256(b'/etc/passwd').hexdigest(), 'size': 11}},
            }))
        with self.assertRaises(ValueError):
            backup_mod.restore_backup_zip(buf_sym.getvalue(), app.DB_PATH, app.MEMORY_DIR, app.NOTEBOOKS_DIR)

        # 3. Bad manifest SHA-256 hash (also verify HTTP 400 and existing data intact)
        valid_zip = backup_mod.create_backup_zip(app.DB_PATH, app.MEMORY_DIR, app.NOTEBOOKS_DIR)
        try:
            raw_valid = valid_zip.read_bytes()
        finally:
            valid_zip.unlink(missing_ok=True)
        buf_tampered = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(raw_valid), 'r') as zin, zipfile.ZipFile(buf_tampered, 'w') as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename == 'manifest.json':
                    manifest = json.loads(data.decode('utf-8'))
                    manifest['entries']['library.sqlite3']['sha256'] = '0' * 64
                    data = json.dumps(manifest).encode('utf-8')
                zout.writestr(item.filename, data)
        with self.assertRaises(HTTPError) as ctx:
            self._req('/api/restore', method='POST', body=buf_tampered.getvalue(),
                      headers={'Content-Type': 'application/zip'})
        self.assertEqual(ctx.exception.code, 400)
        ctx.exception.close()

    def test_patch_annotation_and_undo_with_notebook_sync(self):
        # Create annotation via POST
        with self._req('/books/demo/annotations', method='POST', body={
            'fragment_idx': 0,
            'page': 1,
            'quote': 'Frase de prueba.',
            'note': 'original',
            'color': 'yellow',
        }) as resp:
            self.assertEqual(resp.status, 201)
            created = json.loads(resp.read().decode('utf-8'))
        aid = created['id']

        # PATCH updates note & color
        with self._req(f'/books/demo/annotations/{aid}', method='PATCH', body={
            'note': 'actualizada',
            'color': 'rosa',
        }) as resp:
            self.assertEqual(resp.status, 200)
            patched = json.loads(resp.read().decode('utf-8'))
        self.assertEqual(patched['note'], 'actualizada')
        self.assertEqual(patched['color'], 'pink')

        # Notebook synced with updated note
        nb_files = list(app.NOTEBOOKS_DIR.glob('*.md'))
        self.assertTrue(nb_files)
        self.assertIn('actualizada', nb_files[0].read_text(encoding='utf-8'))

        # PATCH rejects missing annotation with 404
        with self.assertRaises(HTTPError) as ctx:
            self._req(f'/books/demo/annotations/{"0" * 32}', method='PATCH', body={'note': 'nada'})
        self.assertEqual(ctx.exception.code, 404)
        ctx.exception.close()

        # PATCH rejects spoofed Origin with 403
        with self.assertRaises(HTTPError) as ctx:
            self._req(f'/books/demo/annotations/{aid}', method='PATCH', body={'note': 'csrf'},
                      headers={'Origin': 'http://evil.example'})
        self.assertEqual(ctx.exception.code, 403)
        ctx.exception.close()

        # Undo via /ask reverts update_annotation and resyncs notebook
        with unittest.mock.patch.object(
            app, '_sync_book_notebook_safe', wraps=app._sync_book_notebook_safe
        ) as sync_spy:
            with self._req('/ask', method='POST', body={
                'id': 'demo', 'position': 0, 'question': 'deshacer',
            }) as resp:
                self.assertEqual(resp.status, 200)
                undo_res = json.loads(resp.read().decode('utf-8'))
            self.assertIn('revertida', undo_res['answer'].lower())
            self.assertEqual(sync_spy.call_count, 1)

            with self._req('/books/demo/annotations') as resp:
                items = json.loads(resp.read().decode('utf-8'))['annotations']
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]['note'], 'original')
            self.assertEqual(items[0]['color'], 'yellow')
            self.assertIn('**Nota:** original', nb_files[0].read_text(encoding='utf-8'))

            # Second undo reverts create_annotation and resyncs notebook
            with self._req('/ask', method='POST', body={
                'id': 'demo', 'position': 0, 'question': 'deshacer',
            }) as resp:
                self.assertEqual(resp.status, 200)
            self.assertEqual(sync_spy.call_count, 2)
        with self._req('/books/demo/annotations') as resp:
            items = json.loads(resp.read().decode('utf-8'))['annotations']
        self.assertEqual(items, [])
        self.assertIn('_Sin anotaciones todavía._', nb_files[0].read_text(encoding='utf-8'))

    def test_etag_matches_and_static_pregzip_and_status(self):
        etag = '"abc123def456"'
        self.assertTrue(app._etag_matches('"abc123def456"', etag))
        self.assertTrue(app._etag_matches('W/"abc123def456"', etag))
        self.assertTrue(app._etag_matches('"other", W/"abc123def456", "another"', etag))
        self.assertTrue(app._etag_matches('*', etag))
        self.assertFalse(app._etag_matches('"other", "nope"', etag))
        self.assertFalse(app._etag_matches('', etag))
        self.assertFalse(app._etag_matches(None, etag))

        # Static pre-gzip cache serves gzip and handles weak/list If-None-Match
        with self._req('/app.mjs', headers={'Accept-Encoding': 'gzip'}) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get('Content-Encoding'), 'gzip')
            srv_etag = resp.headers.get('ETag')
            self.assertTrue(srv_etag)
            cached = app._STATIC_CACHE[str(app.WEB / 'app.mjs')]
            self.assertEqual(len(cached), 5)
            self.assertIsNotNone(cached[3])
            self.assertEqual(resp.read(), cached[3])

        with self.assertRaises(HTTPError) as ctx:
            self._req('/app.mjs', headers={'If-None-Match': f'"stale", W/{srv_etag}'})
        self.assertEqual(ctx.exception.code, 304)
        ctx.exception.close()

        # /api/status device count works directly from sync_devices
        with self._req('/api/status') as resp:
            self.assertEqual(resp.status, 200)
            st = json.loads(resp.read().decode('utf-8'))
        self.assertTrue(st['ok'])
        self.assertEqual(st['devices'], 0)

    def test_bad_zip_and_restore_failure_leave_db_initialized(self):
        with app.database() as conn:
            created = annotations_mod.create_annotation(
                conn, 'demo', 0, 1, 'Conservar siempre', note='ok', color='yellow', source='user',
            )

        # 1. Garbage non-ZIP payload is rejected before closing live DB connections
        with mock.patch.object(db_mod, 'close_all', wraps=db_mod.close_all) as close_spy:
            with self.assertRaises(HTTPError) as ctx:
                self._req('/api/restore', method='POST', body=b'not-a-zip',
                          headers={'Content-Type': 'application/zip'})
            self.assertEqual(ctx.exception.code, 400)
            ctx.exception.close()
            self.assertEqual(close_spy.call_count, 0)

        # 2. ZIP missing manifest.json is rejected before closing live DB connections
        no_manifest_buf = io.BytesIO()
        with zipfile.ZipFile(no_manifest_buf, 'w') as zf:
            zf.writestr('only.txt', b'hello')
        with mock.patch.object(db_mod, 'close_all', wraps=db_mod.close_all) as close_spy:
            with self.assertRaises(HTTPError) as ctx:
                self._req('/api/restore', method='POST', body=no_manifest_buf.getvalue(),
                          headers={'Content-Type': 'application/zip'})
            self.assertEqual(ctx.exception.code, 400)
            ctx.exception.close()
            self.assertEqual(close_spy.call_count, 0)

        # 3. Failure during restore_backup_zip still re-initializes DB via finally
        valid_zip = backup_mod.create_backup_zip(app.DB_PATH, app.MEMORY_DIR, app.NOTEBOOKS_DIR)
        try:
            raw_valid = valid_zip.read_bytes()
        finally:
            valid_zip.unlink(missing_ok=True)

        with (
            mock.patch.object(backup_mod, 'restore_backup_zip', side_effect=ValueError('fallo simulado')),
            mock.patch.object(db_mod, 'initialize', wraps=db_mod.initialize) as init_spy,
        ):
            with self.assertRaises(HTTPError) as ctx:
                self._req('/api/restore', method='POST', body=raw_valid,
                          headers={'Content-Type': 'application/zip'})
            self.assertEqual(ctx.exception.code, 400)
            ctx.exception.close()
            self.assertEqual(init_spy.call_count, 1)

        # DB remains initialized and serves normal requests with original data
        with self._req('/books/demo/annotations') as resp:
            self.assertEqual(resp.status, 200)
            anns = json.loads(resp.read().decode('utf-8'))['annotations']
        self.assertEqual([a['id'] for a in anns], [created['id']])
        with self._req('/api/status') as resp:
            self.assertEqual(resp.status, 200)
            self.assertTrue(json.loads(resp.read().decode('utf-8'))['ok'])

    def test_successful_restore_clears_opds_and_page_caches(self):
        with self._req('/api/backup') as resp:
            self.assertEqual(resp.status, 200)
            zip_bytes = resp.read()

        # Warm OPDS caches
        (app.LIBRARY / 'muestra.epub').write_bytes(b'epub-bytes')
        opds_mod._cover_ram_put(('fake', 1, 10), b'\x89PNGdata', 'image/png')
        opds_mod.build_opds_feed(app.LIBRARY, base_url=self.base)
        self.assertTrue(opds_mod._COVER_CACHE)
        self.assertTrue(opds_mod._FEED_CACHE)
        self.assertTrue(opds_mod._CATALOG_CACHE)

        # Warm PageRenderCache (RAM + disk)
        page_cache = books_mod.DEFAULT_PAGE_CACHE
        page_cache.put_png('demo', 1, b'\x89PNGpage', dpi=1500)
        page_cache.put_layout('demo', 1, {'words': []}, dpi=1500)
        self.assertGreater(page_cache.memory_bytes(), 0)
        self.assertTrue(list((app.DATA / 'pages').rglob('*')))

        with mock.patch.object(opds_mod, 'clear_caches', wraps=opds_mod.clear_caches) as opds_clear_spy:
            with self._req('/api/restore', method='POST', body=zip_bytes,
                           headers={'Content-Type': 'application/zip'}) as resp:
                self.assertEqual(resp.status, 200)
                self.assertTrue(json.loads(resp.read().decode('utf-8'))['ok'])
            self.assertEqual(opds_clear_spy.call_count, 1)

        self.assertFalse(opds_mod._COVER_CACHE)
        self.assertFalse(opds_mod._FEED_CACHE)
        self.assertFalse(opds_mod._CATALOG_CACHE)
        self.assertEqual(page_cache.memory_bytes(), 0)
        self.assertIsNone(page_cache.get_png('demo', 1, dpi=1500))
        self.assertIsNone(page_cache.get_layout('demo', 1, dpi=1500))
        self.assertEqual(list((app.DATA / 'pages').rglob('*.png')), [])
        self.assertEqual(list((app.DATA / 'pages').rglob('*.json')), [])

    def test_concurrent_reads_during_restore_do_not_fail(self):
        with self._req('/api/backup') as resp:
            self.assertEqual(resp.status, 200)
            zip_bytes = resp.read()

        entered_restore = threading.Event()
        release_restore = threading.Event()
        orig_restore = backup_mod.restore_backup_zip

        def paused_restore(*args, **kwargs):
            entered_restore.set()
            release_restore.wait(timeout=5.0)
            return orig_restore(*args, **kwargs)

        errors = []
        restore_result = {}

        def do_restore():
            try:
                with self._req('/api/restore', method='POST', body=zip_bytes,
                               headers={'Content-Type': 'application/zip'}) as resp:
                    restore_result['status'] = resp.status
                    restore_result['body'] = json.loads(resp.read().decode('utf-8'))
            except Exception as exc:
                errors.append(('restore', exc))

        def do_read(idx, path):
            try:
                with self._req(path) as resp:
                    if resp.status != 200:
                        errors.append((f'read-{idx}-{path}', f'status {resp.status}'))
                    else:
                        json.loads(resp.read().decode('utf-8'))
            except Exception as exc:
                errors.append((f'read-{idx}-{path}', exc))

        with mock.patch.object(backup_mod, 'restore_backup_zip', side_effect=paused_restore):
            t_restore = threading.Thread(target=do_restore)
            t_restore.start()
            self.assertTrue(entered_restore.wait(timeout=5.0))

            # Fire concurrent reads while restore is parked between close_all and initialize
            readers = [
                threading.Thread(target=do_read, args=(i, path))
                for i, path in enumerate(('/api/status', '/books', '/books/demo/annotations') * 3)
            ]
            for t in readers:
                t.start()

            release_restore.set()
            t_restore.join(timeout=5.0)
            for t in readers:
                t.join(timeout=5.0)

        self.assertEqual(errors, [])
        self.assertEqual(restore_result.get('status'), 200)
        self.assertTrue(restore_result['body']['ok'])

    def test_opds_cold_thumbnail_mime_inference(self):
        opds_mod.clear_caches()
        epub_path = app.LIBRARY / 'cold.epub'
        pdf_path = app.LIBRARY / 'cold.pdf'
        epub_path.write_bytes(b'fake-epub')
        pdf_path.write_bytes(b'fake-pdf')

        # Cold RAM and no disk cover cache: infer by extension
        feed_ext = opds_mod.build_opds_feed(
            app.LIBRARY, base_url=self.base, cover_cache_dir=app.DATA / 'covers',
        ).decode('utf-8')
        self.assertIn('href="' + self.base + '/cover/cold.epub" type="image/jpeg"', feed_ext)
        self.assertIn('href="' + self.base + '/cover/cold.pdf" type="image/png"', feed_ext)

        # Warm disk cover cache header with RAM cleared: infer from disk header
        opds_mod.clear_caches()
        cover_file = opds_mod.cover_cache_path(app.DATA / 'covers', epub_path)
        cover_file.parent.mkdir(parents=True, exist_ok=True)
        cover_file.write_bytes(b'image/webp\nRIFFfakewebp')
        feed_disk = opds_mod.build_opds_feed(
            app.LIBRARY, base_url=self.base, cover_cache_dir=app.DATA / 'covers',
        ).decode('utf-8')
        self.assertIn('href="' + self.base + '/cover/cold.epub" type="image/webp"', feed_disk)
        self.assertIn('href="' + self.base + '/cover/cold.pdf" type="image/png"', feed_disk)


if __name__ == '__main__':
    unittest.main()
