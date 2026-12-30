"""Regresiones de la carpeta de biblioteca y del catálogo servido por la app.

Los tests de servicio arrancan ``app.py --port 0`` en un directorio temporal y
hablan HTTP por loopback. No leen ni escriben datos reales del usuario.
"""
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from io import BytesIO
from unittest import mock
from urllib.parse import quote
from xml.sax.saxutils import escape
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
TESTS = Path(__file__).resolve().parent
for candidate in (ROOT, TESTS):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

import shelf
from fixtures import epub, pdf

POPPLER = shutil.which('pdftotext') and shutil.which('pdftoppm')


def digest(data):
    return hashlib.sha256(data).hexdigest()


def aged(path, seconds=10):
    """Envejece un archivo para que no lo frene la espera de copia en curso."""
    when = time.time() - seconds
    os.utime(path, (when, when))


def make_epub(title, paragraphs):
    """EPUB válido propio para generar contenidos distintos entre sí."""
    body = ''.join(f'<p>{escape(text)}</p>' for text in paragraphs)
    stream = BytesIO()
    with ZipFile(stream, 'w') as archive:
        archive.writestr(
            'META-INF/container.xml',
            '<container><rootfiles>'
            '<rootfile full-path="OEBPS/content.opf"/>'
            '</rootfiles></container>')
        archive.writestr(
            'OEBPS/content.opf',
            '<package><metadata>'
            f'<title>{escape(title)}</title>'
            '</metadata><manifest>'
            '<item id="c" href="capitulo.xhtml"/>'
            '</manifest><spine><itemref idref="c"/></spine></package>')
        archive.writestr(
            'OEBPS/capitulo.xhtml',
            f'<html><body>{body}</body></html>')
    return stream.getvalue()


class Server:
    """Proceso real de la app escuchando en un puerto efímero."""

    def __init__(self, data, library=None):
        env = dict(os.environ)
        env['LECTOR_DATA'] = str(data)
        env.pop('LECTOR_LIBRARY', None)
        if library is not None:
            env['LECTOR_LIBRARY'] = str(library)
        self.process = subprocess.Popen(
            [sys.executable, 'app.py', '--port', '0'],
            cwd=ROOT, env=env, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        line = self.process.stdout.readline().strip()
        match = re.fullmatch(r'http://127\.0\.0\.1:(\d+)', line)
        if not match:
            self.process.terminate()
            _, error = self.process.communicate(timeout=10)
            raise RuntimeError(f'El servicio no inició: {line!r} / {error}')
        self.port = int(match.group(1))
        self.origin = f'http://127.0.0.1:{self.port}'
        self.stderr_text = ''

    def stop(self):
        if self.process.poll() is None:
            self.process.terminate()
        try:
            _, self.stderr_text = self.process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.kill()
            _, self.stderr_text = self.process.communicate()

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=30)
        fields = {'Host': f'127.0.0.1:{self.port}'}
        if method == 'POST':
            fields['Origin'] = self.origin
        if headers:
            fields.update(headers)
        try:
            connection.request(method, path, body=body, headers=fields)
            response = connection.getresponse()
            return response.status, response.getheader('Content-Type'), response.read()
        finally:
            connection.close()

    def json(self, path, headers=None):
        status, content_type, body = self.request('GET', path, headers=headers)
        return status, content_type, json.loads(body)

    def books(self):
        status, content_type, books = self.json('/books')
        assert status == 200, (status, books)
        return books

    def import_book(self, name, data, origin=None):
        headers = {'X-Book-Name': quote(name)}
        if origin is not None:
            headers['Origin'] = origin
        status, _, body = self.request('POST', '/import', body=data, headers=headers)
        try:
            payload = json.loads(body)
        except ValueError:
            payload = body
        return status, payload


class ServiceTestCase(unittest.TestCase):
    """Directorio temporal, arranque del servicio y limpieza ordenada."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        self.data = base / 'datos'
        self.library = self.data / 'library'
        self.base = base

    def start(self, data=None, library=None):
        server = Server(data or self.data, library)
        self.addCleanup(server.stop)
        return server


class LibraryFolderTests(ServiceTestCase):
    def test_startup_creates_default_library_and_config_reports_it(self):
        server = self.start()
        self.assertTrue(self.library.is_dir(), 'no se creó <LECTOR_DATA>/library')
        status, _, config = server.json('/config')
        self.assertEqual(status, 200)
        self.assertIsInstance(config['library'], str)
        self.assertEqual(config['library'], str(self.library))

    def test_library_override_replaces_default_location(self):
        override = self.base / 'biblioteca-personalizada'
        server = self.start(library=override)
        self.assertTrue(override.is_dir())
        self.assertFalse(self.library.exists())
        status, _, config = server.json('/config')
        self.assertEqual(status, 200)
        self.assertEqual(config['library'], str(override))

    def test_catalog_always_lists_demo(self):
        server = self.start()
        books = server.books()
        self.assertIsInstance(books, list)
        for book in books:
            self.assertIn('id', book)
            self.assertIn('title', book)
            self.assertIn('kind', book)
        demo = [book for book in books if book['id'] == 'demo']
        self.assertEqual(len(demo), 1)
        self.assertTrue(demo[0]['title'])

    def test_epub_copy_is_incorporated_with_metadata_title(self):
        data = epub()
        server = self.start()
        path = self.library / 'copia.epub'
        path.write_bytes(data)
        aged(path)
        books = server.books()
        entry = [book for book in books if book['id'] == digest(data)]
        self.assertEqual(len(entry), 1, books)
        self.assertEqual(entry[0]['kind'], 'epub')
        self.assertEqual(entry[0]['title'], 'Libro de prueba')

    @unittest.skipUnless(POPPLER, 'Poppler requerido')
    def test_pdf_copy_is_incorporated_with_filename_title(self):
        data = pdf()
        server = self.start()
        path = self.library / 'apunte.pdf'
        path.write_bytes(data)
        aged(path)
        books = server.books()
        entry = [book for book in books if book['id'] == digest(data)]
        self.assertEqual(len(entry), 1, books)
        self.assertEqual(entry[0]['kind'], 'pdf')
        self.assertEqual(entry[0]['title'], 'apunte')

    def test_fresh_copy_waits_for_settle_and_appears_when_aged(self):
        data = epub()
        server = self.start()
        path = self.library / 'reciente.epub'
        path.write_bytes(data)
        when = time.time() + 120  # futuro: garantiza "menos de 2 segundos"
        os.utime(path, (when, when))
        self.assertNotIn(digest(data), [book['id'] for book in server.books()])
        aged(path)
        self.assertIn(digest(data), [book['id'] for book in server.books()])

    def test_invalid_hidden_symlink_and_outside_files_are_ignored(self):
        server = self.start()
        outside = self.base / 'afuera'
        outside.mkdir()
        external_epub = make_epub('Externo', ['Contenido externo.'])
        external_file = outside / 'externo.epub'
        external_file.write_bytes(external_epub)
        aged(external_file)

        (self.library / 'roto.pdf').write_bytes(b'esto no es un pdf')
        aged(self.library / 'roto.pdf')
        hidden = self.library / '.oculto.epub'
        hidden.write_bytes(external_epub)
        aged(hidden)
        hidden_dir = self.library / '.oculta'
        hidden_dir.mkdir()
        inside_hidden = hidden_dir / 'dentro.epub'
        inside_hidden.write_bytes(external_epub)
        aged(inside_hidden)
        (self.library / 'enlace.epub').symlink_to(external_file)
        (self.library / 'carpeta-enlazada').symlink_to(outside, target_is_directory=True)
        # Un archivo EPUB válido fuera de la carpeta, incluso dentro de LECTOR_DATA.
        outside_of_library = self.data / 'fuera.epub'
        outside_of_library.write_bytes(make_epub('Fuera de biblioteca', ['No se debe incorporar.']))
        aged(outside_of_library)

        status, content_type, body = server.request('GET', '/books')
        self.assertEqual(status, 200)
        books = json.loads(body)
        self.assertEqual([book['id'] for book in books], ['demo'], books)

    def test_duplicate_names_do_not_overwrite_and_repeat_is_idempotent(self):
        first = make_epub('Primero', ['Texto del primer documento.'])
        second = make_epub('Segundo', ['Texto del segundo documento.'])
        server = self.start()
        name = 'libro de prueba.epub'

        status, payload = server.import_book(name, first)
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload['id'], digest(first))
        status, payload = server.import_book(name, second)
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload['id'], digest(second))

        names = sorted(path.name for path in self.library.iterdir())
        self.assertEqual(names, ['libro de prueba (1).epub', 'libro de prueba.epub'])
        for path in self.library.iterdir():
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, path)
        self.assertEqual((self.library / 'libro de prueba.epub').read_bytes(), first)
        self.assertEqual((self.library / 'libro de prueba (1).epub').read_bytes(), second)

        status, payload = server.import_book(name, first)
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload['id'], digest(first))
        self.assertEqual(sorted(path.name for path in self.library.iterdir()),
                         ['libro de prueba (1).epub', 'libro de prueba.epub'])
        identifiers = [book['id'] for book in server.books()]
        self.assertEqual(identifiers.count(digest(first)), 1)
        self.assertEqual(identifiers.count(digest(second)), 1)

    def test_import_requires_matching_origin(self):
        data = make_epub('Origen', ['Texto de origen.'])
        server = self.start()
        status, _ = server.import_book('origen.epub', data, origin='http://127.0.0.1:9')
        self.assertEqual(status, 403)
        status, payload = server.import_book('origen.epub', data)
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload['id'], digest(data))

    def test_concurrent_imports_all_succeed_without_partial_files(self):
        server = self.start()
        items = [(f'lote-{index}.epub',
                  make_epub(f'Lote {index}', [f'Contenido del lote {index}.']))
                 for index in range(8)]
        results = {}
        failures = []
        barrier = threading.Barrier(len(items))

        def worker(name, data):
            try:
                barrier.wait(timeout=30)
                results[name] = server.import_book(name, data)
            except Exception as exc:  # noqa: BLE001 - se reporta en el test
                failures.append((name, exc))

        threads = [threading.Thread(target=worker, args=item) for item in items]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertEqual(failures, [])
        for name, data in items:
            status, payload = results[name]
            self.assertEqual(status, 200, (name, payload))
            self.assertEqual(payload['id'], digest(data))

        identifiers = {book['id'] for book in server.books()}
        for name, data in items:
            self.assertIn(digest(data), identifiers, name)
        files = sorted(path.name for path in self.library.iterdir())
        self.assertEqual(files, sorted(name for name, _ in items))
        self.assertFalse(any('.part' in name or name.startswith('.') for name in files), files)

    def test_legacy_database_keeps_catalog_row_and_position(self):
        self.data.mkdir(parents=True)
        identifier = 'a' * 64
        legacy = dict(id=identifier, title='Libro heredado', kind='pdf', pages=1,
                      parts=[dict(page=1, text='Texto heredado.')])
        database = sqlite3.connect(self.data / 'library.sqlite3')
        try:
            database.execute('CREATE TABLE books (id TEXT PRIMARY KEY, book TEXT, pdf BLOB, position INTEGER DEFAULT 0)')
            database.execute('INSERT INTO books (id, book, position) VALUES (?, ?, ?)',
                             (identifier, json.dumps(legacy), 3))
            database.commit()
        finally:
            database.close()

        server = self.start()
        books = server.books()
        titles = {book['id']: book['title'] for book in books}
        self.assertIn('demo', titles)
        self.assertEqual(titles.get(identifier), 'Libro heredado')
        status, _, detail = server.json(f'/books/{identifier}')
        self.assertEqual(status, 200)
        self.assertEqual(detail['position'], 3)

    @unittest.skipUnless(POPPLER, 'Poppler requerido')
    def test_page_render_works_for_pdf_incorporated_from_folder(self):
        data = pdf()
        server = self.start()
        path = self.library / 'pagina.pdf'
        path.write_bytes(data)
        aged(path)
        identifiers = [book['id'] for book in server.books()]
        self.assertIn(digest(data), identifiers)
        status, content_type, image = server.request('GET', f'/books/{digest(data)}/page/1')
        self.assertEqual(status, 200)
        self.assertTrue((content_type or '').startswith('image/png'), content_type)
        self.assertTrue(image.startswith(b'\x89PNG'), image[:8])


class ShelfUnitTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.library = self.base / 'library'
        self.library.mkdir()

    def test_contained_rejects_outside_paths(self):
        outside = self.base / 'fuera.pdf'
        outside.write_bytes(b'x')
        self.assertFalse(shelf.contained(self.library, outside))
        self.assertTrue(shelf.contained(self.library, self.library / 'dentro.pdf'))

    def test_candidates_skips_symlinks_and_hidden_entries(self):
        inside_pdf = self.library / 'dentro.pdf'
        inside_pdf.write_bytes(b'%PDF-1.4')
        nested_dir = self.library / 'sub'
        nested_dir.mkdir()
        inside_epub = nested_dir / 'dentro.epub'
        inside_epub.write_bytes(b'epub')
        hidden = self.library / '.oculto.pdf'
        hidden.write_bytes(b'%PDF-1.4')

        outside = self.base / 'afuera'
        outside.mkdir()
        external = outside / 'externo.pdf'
        external.write_bytes(b'%PDF-1.4')
        (self.library / 'enlace.pdf').symlink_to(external)
        (self.library / 'carpeta-enlazada').symlink_to(outside, target_is_directory=True)

        found = {path for path in shelf.candidates(self.library)}
        self.assertEqual(found, {inside_pdf, inside_epub})

    def test_put_never_overwrites_and_creates_owner_only_files(self):
        first = shelf.put(self.library, 'nota.pdf', b'primero', 'pdf')
        second = shelf.put(self.library, 'nota.pdf', b'segundo', 'pdf')
        self.assertNotEqual(first, second)
        self.assertEqual(first.read_bytes(), b'primero')
        self.assertEqual(second.read_bytes(), b'segundo')
        for path in (first, second):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, path)
        self.assertEqual(sorted(path.name for path in self.library.iterdir()),
                         ['nota (1).pdf', 'nota.pdf'])

    def test_read_source_rejects_outside_and_symlinked_paths(self):
        inside = self.library / 'dentro.epub'
        inside.write_bytes(b'contenido')
        self.assertEqual(shelf.read_source(self.library, str(inside)), b'contenido')

        outside = self.base / 'fuera.epub'
        outside.write_bytes(b'ajeno')
        self.assertIsNone(shelf.read_source(self.library, str(outside)))

        link = self.library / 'enlace.epub'
        link.symlink_to(outside)
        self.assertIsNone(shelf.read_source(self.library, str(link)))

        self.assertIsNone(shelf.read_source(self.library, ''))
        self.assertIsNone(shelf.read_source(self.library, None))
        self.assertIsNone(shelf.read_source(self.library, 'dentro.epub'))

    def test_sync_abort_preserves_unvisited_caches_and_full_sync_prunes(self):
        orig_seen = dict(shelf._SEEN)
        orig_failed = dict(shelf._FAILED)
        with shelf._STAT_CACHE_LOCK:
            orig_stat = dict(shelf._STAT_CACHE)

        def restore():
            shelf._SEEN.clear()
            shelf._SEEN.update(orig_seen)
            shelf._FAILED.clear()
            shelf._FAILED.update(orig_failed)
            with shelf._STAT_CACHE_LOCK:
                shelf._STAT_CACHE.clear()
                shelf._STAT_CACHE.update(orig_stat)

        self.addCleanup(restore)

        shelf._SEEN.clear()
        shelf._FAILED.clear()
        shelf.clear_stat_cache()

        file_a = self.library / 'a.epub'
        file_b = self.library / 'b.epub'
        file_c = self.library / 'c.epub'
        file_a.write_bytes(make_epub('Libro A', ['Contenido A.']))
        file_b.write_bytes(make_epub('Libro B', ['Contenido B.']))
        file_c.write_bytes(make_epub('Libro C', ['Contenido C.']))
        for path in (file_a, file_b, file_c):
            aged(path)

        info_a = os.lstat(file_a)
        info_c = os.lstat(file_c)
        sig_a = (info_a.st_size, info_a.st_mtime_ns, info_a.st_mode)
        sig_c = (info_c.st_size, info_c.st_mtime_ns, info_c.st_mode)

        unvisited_failed = str(self.library / 'failed.epub')
        unvisited_stat = str(self.library / 'stat.epub')
        shelf._SEEN[str(file_c)] = sig_c
        shelf._FAILED[unvisited_failed] = (1, 2, 0o100600)
        with shelf._STAT_CACHE_LOCK:
            shelf._STAT_CACHE[unvisited_stat] = (1, 2, '0' * 64)

        inserted = []

        def flaky_insert(book, source):
            if source == str(file_b):
                raise RuntimeError('insert failed')
            inserted.append(source)

        with mock.patch.object(shelf, 'candidates', return_value=[file_a, file_b, file_c]):
            added = shelf.sync(self.library, lambda _digest: False, flaky_insert)

        self.assertEqual(added, 1)
        self.assertEqual(inserted, [str(file_a)])
        self.assertEqual(shelf._SEEN.get(str(file_a)), sig_a)
        self.assertEqual(shelf._SEEN.get(str(file_c)), sig_c)
        self.assertNotIn(str(file_b), shelf._SEEN)
        self.assertIn(unvisited_failed, shelf._FAILED)
        with shelf._STAT_CACHE_LOCK:
            self.assertIn(unvisited_stat, shelf._STAT_CACHE)

        # Delete file_a and run a full non-aborted sync: deleted and stale entries are pruned.
        file_a.unlink()
        inserted.clear()
        with mock.patch.object(shelf, 'candidates', return_value=[file_b, file_c]):
            added = shelf.sync(self.library, lambda _digest: False, lambda book, source: inserted.append(source))

        self.assertEqual(added, 1)
        self.assertEqual(inserted, [str(file_b)])
        self.assertNotIn(str(file_a), shelf._SEEN)
        self.assertIn(str(file_b), shelf._SEEN)
        self.assertEqual(shelf._SEEN.get(str(file_c)), sig_c)
        self.assertNotIn(unvisited_failed, shelf._FAILED)
        with shelf._STAT_CACHE_LOCK:
            self.assertNotIn(unvisited_stat, shelf._STAT_CACHE)

    def test_sync_abort_does_not_mark_trailing_uninserted_files_seen(self):
        orig_seen = dict(shelf._SEEN)
        orig_failed = dict(shelf._FAILED)
        with shelf._STAT_CACHE_LOCK:
            orig_stat = dict(shelf._STAT_CACHE)

        def restore():
            shelf._SEEN.clear()
            shelf._SEEN.update(orig_seen)
            shelf._FAILED.clear()
            shelf._FAILED.update(orig_failed)
            with shelf._STAT_CACHE_LOCK:
                shelf._STAT_CACHE.clear()
                shelf._STAT_CACHE.update(orig_stat)

        self.addCleanup(restore)

        shelf._SEEN.clear()
        shelf._FAILED.clear()
        shelf.clear_stat_cache()

        files = []
        for label in ('a', 'b', 'c'):
            path = self.library / f'{label}.epub'
            path.write_bytes(make_epub(f'Libro {label.upper()}', [f'Contenido {label.upper()}.']))
            aged(path)
            files.append(path)

        inserted = []

        def flaky_insert(_book, source):
            if source == str(files[1]):
                raise RuntimeError('db busy')
            inserted.append(source)

        with mock.patch.object(Path, 'read_bytes', side_effect=AssertionError('sync should pass Path, not read_bytes')):
            with mock.patch.object(shelf, 'candidates', return_value=files):
                added = shelf.sync(self.library, lambda _digest: False, flaky_insert)

        self.assertEqual(added, 1)
        self.assertEqual(inserted, [str(files[0])])
        self.assertIn(str(files[0]), shelf._SEEN)
        self.assertNotIn(str(files[1]), shelf._SEEN)
        self.assertNotIn(str(files[2]), shelf._SEEN)


if __name__ == '__main__':
    unittest.main()
