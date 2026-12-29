"""Tests for Markdown notebooks merge, stats sync, device queue, OPDS 1.2, and HTTP sync routes."""
import hashlib
import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, unquote, urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET

import app
import db as db_mod
import memory as memory_mod
import notebooks as notebooks_mod
import opds as opds_mod
import stats as stats_mod


class NotebooksAndOpdsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.nb_dir = self.root / 'notebooks'
        self.lib_dir = self.root / 'libros'
        self.lib_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / 'library.sqlite3'
        self.conn = db_mod.initialize(self.db_path)

    def tearDown(self):
        db_mod.close_all(self.db_path)
        self.tmp.cleanup()

    def test_merge_notebook_idempotent_preserves_frontmatter(self):
        local = '---\ntitle: "Demo"\n---\n\nEntrada uno\n\n---\n\nEntrada dos\n'
        remote = '---\ntitle: "Otro"\n---\n\nEntrada dos\n\n---\n\nEntrada tres\n'
        merged = notebooks_mod.merge_notebook_markdown(local, remote)
        self.assertIn('title: "Demo"', merged)
        self.assertEqual(merged.count('Entrada dos'), 1)
        self.assertIn('Entrada tres', merged)

        s1 = notebooks_mod.sync_notebook_content(self.nb_dir, 'demo.md', local)
        s2 = notebooks_mod.sync_notebook_content(self.nb_dir, 'demo.md', remote)
        s3 = notebooks_mod.sync_notebook_content(self.nb_dir, 'demo.md', remote)
        self.assertEqual((s1, s2, s3), ('added', 'updated', 'unchanged'))

    def test_atomic_notebook_writes_leave_no_tmp_files(self):
        initial = '---\ntitle: "Atomic"\n---\n\nPrimera entrada\n'
        updated = '---\ntitle: "Atomic"\n---\n\nSegunda entrada\n'

        self.assertEqual(notebooks_mod.sync_notebook_content(self.nb_dir, 'atomic.md', initial), 'added')
        self.assertEqual([p.name for p in self.nb_dir.iterdir() if p.name.endswith('.tmp')], [])
        self.assertEqual((self.nb_dir / 'atomic.md').read_text(encoding='utf-8'), initial)

        self.assertEqual(notebooks_mod.sync_notebook_content(self.nb_dir, 'atomic.md', updated), 'updated')
        self.assertEqual([p.name for p in self.nb_dir.iterdir() if p.name.endswith('.tmp')], [])
        text = (self.nb_dir / 'atomic.md').read_text(encoding='utf-8')
        self.assertIn('Primera entrada', text)
        self.assertIn('Segunda entrada', text)

    def test_notebook_path_traversal_blocked(self):
        for bad in ('../secret.md', 'sub/a.md', '.hidden.md', 'notas.txt', ''):
            with self.assertRaises(ValueError):
                notebooks_mod.safe_notebook_name(bad)

    def test_sync_annotations_managed_section_dedup_and_preserves_prose(self):
        title = 'Mi Libro Demo'
        filename = notebooks_mod.notebook_filename_for_title(title)
        target = self.nb_dir / filename

        def _ann(idx, page, quote, note='', color='yellow'):
            return {
                'id': f'ann-{idx}',
                'fragment_idx': idx,
                'page': page,
                'quote': quote,
                'note': note,
                'color': color,
                'source': 'user',
                'created_at': f'2026-12-29T10:00:0{idx}+00:00',
            }

        # Add 3 highlights one by one (previously caused O(N^2) duplication).
        anns = [_ann(0, 1, 'Primera cita destacada.', 'nota uno')]
        r1 = notebooks_mod.sync_annotations_to_notebook(self.nb_dir, title, anns)
        self.assertEqual(r1, {'name': filename, 'status': 'added'})

        anns.append(_ann(1, 2, 'Segunda cita destacada.', 'nota dos', color='cyan'))
        r2 = notebooks_mod.sync_annotations_to_notebook(self.nb_dir, title, anns)
        self.assertEqual(r2, {'name': filename, 'status': 'updated'})

        anns.append(_ann(2, 3, 'Tercera cita destacada.', 'nota tres', color='green'))
        r3 = notebooks_mod.sync_annotations_to_notebook(self.nb_dir, title, anns)
        self.assertEqual(r3, {'name': filename, 'status': 'updated'})

        # Unchanged sync is a no-op.
        r_same = notebooks_mod.sync_annotations_to_notebook(self.nb_dir, title, anns)
        self.assertEqual(r_same, {'name': filename, 'status': 'unchanged'})

        # Insert custom frontmatter and freeform user prose outside the managed markers.
        current = target.read_text(encoding='utf-8')
        start_pos = current.index(notebooks_mod.ANNOTATIONS_START_MARKER)
        end_pos = current.index(notebooks_mod.ANNOTATIONS_END_MARKER) + len(notebooks_mod.ANNOTATIONS_END_MARKER)
        with_prose = (
            '---\ntitle: "Mi Libro Demo"\ncustom_tag: personal\n---\n\n'
            '## Mis reflexiones previas\n\nTexto libre antes.\n\n'
            f'{current[start_pos:end_pos]}\n\n'
            '## Conclusión personal\n\nTexto libre después.\n'
        )
        target.write_text(with_prose, encoding='utf-8')

        # Edit 1 note.
        anns[1]['note'] = 'nota dos editada'
        r_edit = notebooks_mod.sync_annotations_to_notebook(self.nb_dir, title, anns)
        self.assertEqual(r_edit, {'name': filename, 'status': 'updated'})

        # Delete 1 annotation.
        anns.pop(0)
        r_del = notebooks_mod.sync_annotations_to_notebook(self.nb_dir, title, anns)
        self.assertEqual(r_del, {'name': filename, 'status': 'updated'})

        final = target.read_text(encoding='utf-8')
        # Exactly 1 managed block.
        self.assertEqual(final.count(notebooks_mod.ANNOTATIONS_START_MARKER), 1)
        self.assertEqual(final.count(notebooks_mod.ANNOTATIONS_END_MARKER), 1)
        # Deleted quote removed; remaining quotes appear exactly once; edited note applied.
        self.assertNotIn('Primera cita destacada.', final)
        self.assertNotIn('nota dos\n', final)
        self.assertEqual(final.count('Segunda cita destacada.'), 1)
        self.assertEqual(final.count('nota dos editada'), 1)
        self.assertEqual(final.count('Tercera cita destacada.'), 1)
        self.assertEqual(final.count('nota tres'), 1)
        # Freeform prose & custom frontmatter preserved verbatim.
        self.assertIn('custom_tag: personal', final)
        self.assertIn('## Mis reflexiones previas\n\nTexto libre antes.', final)
        self.assertIn('## Conclusión personal\n\nTexto libre después.', final)
        # No temp files left behind.
        self.assertEqual([p.name for p in self.nb_dir.iterdir() if p.name.endswith('.tmp')], [])

    def test_sync_annotations_migrates_legacy_file_without_markers(self):
        title = 'Libro Legado'
        filename = notebooks_mod.notebook_filename_for_title(title)
        self.nb_dir.mkdir(parents=True, exist_ok=True)
        target = self.nb_dir / filename

        # Legacy file with user prose plus two duplicated generated blocks and no markers.
        legacy_text = (
            '---\n'
            'title: "Libro Legado"\n'
            'tags: [lumbre, lectura]\n'
            '---\n\n'
            '## Notas del lector\n\n'
            'Prosa libre que debe sobrevivir.\n\n'
            '---\n\n'
            '# Libro Legado\n\n'
            '## Página 1\n\n'
            '> Cita antigua.\n\n'
            '*`#0` · Amarillo #amarillo*\n\n'
            '---\n\n'
            '# Libro Legado\n\n'
            '## Página 1\n\n'
            '> Cita antigua.\n\n'
            '*`#0` · Amarillo #amarillo*\n\n'
            '## Página 2\n\n'
            '> Cita vigente.\n\n'
            '*`#1` · Cian #cian*\n'
        )
        target.write_text(legacy_text, encoding='utf-8')

        res = notebooks_mod.sync_annotations_to_notebook(
            self.nb_dir,
            title,
            [{
                'id': 'a1',
                'fragment_idx': 1,
                'page': 2,
                'quote': 'Cita vigente.',
                'note': 'actual',
                'color': 'cyan',
                'source': 'user',
                'created_at': '2026-12-29T10:00:00+00:00',
            }],
        )
        self.assertEqual(res, {'name': filename, 'status': 'updated'})

        migrated = target.read_text(encoding='utf-8')
        self.assertEqual(migrated.count(notebooks_mod.ANNOTATIONS_START_MARKER), 1)
        self.assertEqual(migrated.count(notebooks_mod.ANNOTATIONS_END_MARKER), 1)
        self.assertIn('Prosa libre que debe sobrevivir.', migrated)
        self.assertNotIn('Cita antigua.', migrated)
        self.assertEqual(migrated.count('Cita vigente.'), 1)
        self.assertEqual(migrated.count('# Libro Legado'), 1)
        self.assertEqual([p.name for p in self.nb_dir.iterdir() if p.name.endswith('.tmp')], [])

        # Pure freeform file without legacy blocks appends managed section cleanly.
        freeform_title = 'Notas Libres'
        freeform_file = self.nb_dir / notebooks_mod.notebook_filename_for_title(freeform_title)
        freeform_file.write_text('# Apuntes propios\n\nTexto manual.\n', encoding='utf-8')
        res_free = notebooks_mod.sync_annotations_to_notebook(
            self.nb_dir,
            freeform_title,
            [{
                'id': 'f1',
                'fragment_idx': 0,
                'page': 1,
                'quote': 'Cita añadida.',
                'note': '',
                'color': 'yellow',
                'source': 'user',
                'created_at': '2026-12-29T11:00:00+00:00',
            }],
        )
        self.assertEqual(res_free['status'], 'updated')
        freeform_after = freeform_file.read_text(encoding='utf-8')
        self.assertIn('# Apuntes propios\n\nTexto manual.', freeform_after)
        self.assertEqual(freeform_after.count(notebooks_mod.ANNOTATIONS_START_MARKER), 1)
        self.assertEqual(freeform_after.count('Cita añadida.'), 1)
        self.assertEqual([p.name for p in self.nb_dir.iterdir() if p.name.endswith('.tmp')], [])

    def test_notebook_collision_accented_vs_plain(self):
        def _ann(aid, quote):
            return {
                'id': aid,
                'fragment_idx': 0,
                'page': 1,
                'quote': quote,
                'note': '',
                'color': 'yellow',
                'source': 'user',
                'created_at': '2026-12-29T12:00:00+00:00',
            }

        r_accent = notebooks_mod.sync_annotations_to_notebook(
            self.nb_dir, 'Año 1', [_ann('a1', 'Cita con eñe.')], book_id='id-ano-tilde'
        )
        r_plain = notebooks_mod.sync_annotations_to_notebook(
            self.nb_dir, 'Ano 1', [_ann('a2', 'Cita sin eñe.')], book_id='id-ano-plain'
        )
        self.assertNotEqual(r_accent['name'], r_plain['name'])
        self.assertEqual((r_accent['status'], r_plain['status']), ('added', 'added'))

        text_accent = (self.nb_dir / r_accent['name']).read_text(encoding='utf-8')
        text_plain = (self.nb_dir / r_plain['name']).read_text(encoding='utf-8')
        self.assertIn('Cita con eñe.', text_accent)
        self.assertNotIn('Cita sin eñe.', text_accent)
        self.assertIn('book_id: "id-ano-tilde"', text_accent)
        self.assertIn('Cita sin eñe.', text_plain)
        self.assertNotIn('Cita con eñe.', text_plain)
        self.assertIn('book_id: "id-ano-plain"', text_plain)

        # Simulated legacy accent-folded collision on the exact same filename (no book_id)
        legacy_title = 'Año X'
        self.assertEqual(notebooks_mod.notebook_filename_for_title('Ano X'), 'ano-x.md')
        (self.nb_dir / 'ano-x.md').write_text(
            f'---\ntitle: "{legacy_title}"\n---\n\nProsa original.\n', encoding='utf-8'
        )
        r_conflict = notebooks_mod.sync_annotations_to_notebook(
            self.nb_dir, 'Ano X', [_ann('a3', 'Cita nueva Ano X.')]
        )
        expected_hash = hashlib.sha256('Ano X'.encode('utf-8')).hexdigest()[:8]
        self.assertEqual(r_conflict['name'], f'ano-x-{expected_hash}.md')
        self.assertEqual(r_conflict['status'], 'added')
        self.assertIn('Prosa original.', (self.nb_dir / 'ano-x.md').read_text(encoding='utf-8'))
        self.assertIn('Cita nueva Ano X.', (self.nb_dir / r_conflict['name']).read_text(encoding='utf-8'))

        # Idempotent re-sync keeps the exact same files and leaves no .tmp files
        self.assertEqual(
            notebooks_mod.sync_annotations_to_notebook(
                self.nb_dir, 'Año 1', [_ann('a1', 'Cita con eñe.')], book_id='id-ano-tilde'
            ),
            {'name': r_accent['name'], 'status': 'unchanged'},
        )
        self.assertEqual(
            notebooks_mod.sync_annotations_to_notebook(
                self.nb_dir, 'Ano X', [_ann('a3', 'Cita nueva Ano X.')]
            ),
            {'name': r_conflict['name'], 'status': 'unchanged'},
        )
        self.assertEqual([p.name for p in self.nb_dir.iterdir() if p.name.endswith('.tmp')], [])

    def test_notebook_collision_cjk_vs_cyrillic_and_idempotent(self):
        def _ann(aid, quote):
            return {
                'id': aid,
                'fragment_idx': 0,
                'page': 1,
                'quote': quote,
                'note': '',
                'color': 'cyan',
                'source': 'user',
                'created_at': '2026-12-29T12:00:00+00:00',
            }

        # Without book_id, both "日本語" and "Русский" collapse to base slug "libro.md"
        r_ja = notebooks_mod.sync_annotations_to_notebook(
            self.nb_dir, '日本語', [_ann('j1', '日本語の引用')]
        )
        r_ru = notebooks_mod.sync_annotations_to_notebook(
            self.nb_dir, 'Русский', [_ann('r1', 'Русская цитата')]
        )
        expected_ru_hash = hashlib.sha256('Русский'.encode('utf-8')).hexdigest()[:8]
        self.assertEqual(r_ja, {'name': 'libro.md', 'status': 'added'})
        self.assertEqual(r_ru, {'name': f'libro-{expected_ru_hash}.md', 'status': 'added'})

        ja_text = (self.nb_dir / r_ja['name']).read_text(encoding='utf-8')
        ru_text = (self.nb_dir / r_ru['name']).read_text(encoding='utf-8')
        self.assertIn('日本語の引用', ja_text)
        self.assertNotIn('Русская цитата', ja_text)
        self.assertIn('Русская цитата', ru_text)
        self.assertNotIn('日本語の引用', ru_text)

        # Re-syncing both stays on their exact files, even if libro.md is removed later
        self.assertEqual(
            notebooks_mod.sync_annotations_to_notebook(
                self.nb_dir, '日本語', [_ann('j1', '日本語の引用')]
            ),
            {'name': 'libro.md', 'status': 'unchanged'},
        )
        self.assertEqual(
            notebooks_mod.sync_annotations_to_notebook(
                self.nb_dir, 'Русский', [_ann('r1', 'Русская цитата')]
            ),
            {'name': f'libro-{expected_ru_hash}.md', 'status': 'unchanged'},
        )
        (self.nb_dir / 'libro.md').unlink()
        self.assertEqual(
            notebooks_mod.resolve_notebook_filename(self.nb_dir, 'Русский'),
            f'libro-{expected_ru_hash}.md',
        )
        self.assertEqual([p.name for p in self.nb_dir.iterdir() if p.name.endswith('.tmp')], [])

    def test_notebook_collision_same_title_distinct_book_ids(self):
        def _ann(aid, quote):
            return {
                'id': aid,
                'fragment_idx': 0,
                'page': 1,
                'quote': quote,
                'note': '',
                'color': 'green',
                'source': 'user',
                'created_at': '2026-12-29T12:00:00+00:00',
            }

        title = 'Manual'
        self.assertEqual(notebooks_mod.notebook_filename_for_title(title), 'manual.md')
        self.assertNotEqual(
            notebooks_mod.notebook_filename_for_title(title, book_id='book-alpha'),
            notebooks_mod.notebook_filename_for_title(title, book_id='book-beta'),
        )

        # First book takes manual.md and stamps book_id in frontmatter
        r1 = notebooks_mod.sync_annotations_to_notebook(
            self.nb_dir, title, [_ann('a1', 'Cita de Alpha.')], book_id='book-alpha'
        )
        self.assertEqual(r1, {'name': 'manual.md', 'status': 'added'})

        # Second book with identical title routes to manual-<sha256[:8]>.md
        expected_beta_hash = hashlib.sha256(b'book-beta').hexdigest()[:8]
        r2 = notebooks_mod.sync_annotations_to_notebook(
            self.nb_dir, title, [_ann('b1', 'Cita de Beta.')], book_id='book-beta'
        )
        self.assertEqual(r2, {'name': f'manual-{expected_beta_hash}.md', 'status': 'added'})

        alpha_text = (self.nb_dir / r1['name']).read_text(encoding='utf-8')
        beta_text = (self.nb_dir / r2['name']).read_text(encoding='utf-8')
        self.assertIn('book_id: "book-alpha"', alpha_text)
        self.assertIn('Cita de Alpha.', alpha_text)
        self.assertNotIn('Cita de Beta.', alpha_text)
        self.assertIn('book_id: "book-beta"', beta_text)
        self.assertIn('Cita de Beta.', beta_text)
        self.assertNotIn('Cita de Alpha.', beta_text)

        # Idempotent re-sync and updates keep each book in its own file
        r1_upd = notebooks_mod.sync_annotations_to_notebook(
            self.nb_dir, title, [_ann('a1', 'Cita Alpha editada.')], book_id='book-alpha'
        )
        r2_same = notebooks_mod.sync_annotations_to_notebook(
            self.nb_dir, title, [_ann('b1', 'Cita de Beta.')], book_id='book-beta'
        )
        self.assertEqual(r1_upd, {'name': 'manual.md', 'status': 'updated'})
        self.assertEqual(r2_same, {'name': f'manual-{expected_beta_hash}.md', 'status': 'unchanged'})

        # Even if manual.md is deleted, book-beta keeps its hashed notebook
        (self.nb_dir / 'manual.md').unlink()
        self.assertEqual(
            notebooks_mod.resolve_notebook_filename(self.nb_dir, title, book_id='book-beta'),
            f'manual-{expected_beta_hash}.md',
        )
        # Re-creating book-alpha picks manual.md without touching book-beta
        r1_again = notebooks_mod.sync_annotations_to_notebook(
            self.nb_dir, title, [_ann('a1', 'Cita Alpha nueva.')], book_id='book-alpha'
        )
        self.assertEqual(r1_again, {'name': 'manual.md', 'status': 'added'})
        self.assertIn('Cita de Beta.', (self.nb_dir / r2['name']).read_text(encoding='utf-8'))
        self.assertEqual([p.name for p in self.nb_dir.iterdir() if p.name.endswith('.tmp')], [])

    def test_notebook_legacy_migration_matches_title_without_book_id(self):
        legacy = self.nb_dir / 'libro-viejo.md'
        self.nb_dir.mkdir(parents=True, exist_ok=True)
        legacy.write_text('---\ntitle: "Libro Viejo"\n---\n\nNotas previas.\n', encoding='utf-8')
        self.assertEqual(
            notebooks_mod.resolve_notebook_filename(self.nb_dir, 'Libro Viejo', book_id='legacy-1'),
            'libro-viejo.md',
        )
        res = notebooks_mod.sync_annotations_to_notebook(
            self.nb_dir,
            'Libro Viejo',
            [{
                'id': 'l1',
                'fragment_idx': 0,
                'page': 1,
                'quote': 'Cita migrada.',
                'note': '',
                'color': 'yellow',
                'source': 'user',
                'created_at': '2026-12-29T12:00:00+00:00',
            }],
            book_id='legacy-1',
        )
        self.assertEqual(res, {'name': 'libro-viejo.md', 'status': 'updated'})
        after = legacy.read_text(encoding='utf-8')
        self.assertIn('Notas previas.', after)
        self.assertIn('Cita migrada.', after)
        self.assertEqual([p.name for p in self.nb_dir.iterdir() if p.name.endswith('.tmp')], [])

    def test_stats_dedup_streak_and_device_queue(self):
        now = int(time.time())
        payload = {
            'device': 'kindle 4!',
            'platform': 'kindle',
            'books': [{'md5': 'abc123', 'title': 'Dune', 'authors': 'Herbert', 'pages': 500, 'current_page': 120, 'percent_finished': 24.0, 'total_read_time': 3600, 'total_read_pages': 120, 'last_open': now}],
            'page_events': [
                {'md5': 'abc123', 'page': 1, 'start_time': now - 60, 'duration': 45},
                {'md5': 'abc123', 'page': 1, 'start_time': now - 60, 'duration': 45},
            ],
        }
        r1 = stats_mod.ingest_stats(self.conn, payload)
        r2 = stats_mod.ingest_stats(self.conn, payload)
        self.assertEqual(r1['events_added'], 1)
        self.assertEqual(r2['events_added'], 0)
        self.assertEqual(r1['device'], 'kindle-4')

        summary = stats_mod.get_stats_summary(self.conn, days=7)
        self.assertEqual(summary['total_books'], 1)
        self.assertGreaterEqual(summary['streak_days'], 1)

        item = stats_mod.enqueue_book_for_device(self.conn, 'tablet', 'demo', 'Demo')
        dup = stats_mod.enqueue_book_for_device(self.conn, 'tablet', 'demo', 'Demo')
        self.assertEqual(item['id'], dup['id'])
        self.assertEqual(len(stats_mod.list_device_queue(self.conn, 'tablet', status='pending')), 1)
        self.assertTrue(stats_mod.update_queue_item(self.conn, 'tablet', item['id'], 'downloaded'))
        self.assertEqual(len(stats_mod.list_device_queue(self.conn, 'tablet', status='pending')), 0)

    def test_sync_reading_state_lww_mixed_timezones(self):
        # 12:00+02:00 == 10:00 UTC
        s1 = stats_mod.sync_reading_state(
            self.conn, 'book1', 'tablet', position=10, page=1, percent=10.0,
            updated_at='2026-01-01T12:00:00+02:00',
        )
        self.assertEqual(s1['position'], 10)

        # 10:30+00:00 is newer than 12:00+02:00 (10:00 UTC)
        s2 = stats_mod.sync_reading_state(
            self.conn, 'book1', 'tablet', position=20, page=2, percent=20.0,
            updated_at='2026-01-01T10:30:00+00:00',
        )
        self.assertEqual(s2['position'], 20)

        # 11:00Z is newer than 10:30+00:00
        s3 = stats_mod.sync_reading_state(
            self.conn, 'book1', 'tablet', position=30, page=3, percent=30.0,
            updated_at='2026-01-01T11:00:00Z',
        )
        self.assertEqual(s3['position'], 30)

        # 12:45+02:00 == 10:45 UTC, which is older than 11:00Z despite larger wall clock
        s4 = stats_mod.sync_reading_state(
            self.conn, 'book1', 'tablet', position=15, page=1, percent=15.0,
            updated_at='2026-01-01T12:45:00+02:00',
        )
        self.assertEqual(s4['position'], 30)

        # Naive timestamp is treated as UTC: 11:05:00 > 11:00Z
        s5 = stats_mod.sync_reading_state(
            self.conn, 'book1', 'tablet', position=40, page=4, percent=40.0,
            updated_at='2026-01-01T11:05:00',
        )
        self.assertEqual(s5['position'], 40)

    def test_sync_reading_state_multidevice_lww_keeps_latest_book_position(self):
        self.conn.execute(
            'INSERT INTO books (id, book, position) VALUES (?, ?, ?)',
            ('book-multi', json.dumps({'id': 'book-multi', 'title': 'Multi', 'parts': []}), 0),
        )
        # Newer tablet state: 14:00+02:00 == 12:00 UTC
        t_res = stats_mod.sync_reading_state(
            self.conn, 'book-multi', 'tablet', position=80, page=8, percent=80.0,
            updated_at='2026-06-01T14:00:00+02:00',
        )
        self.assertEqual(t_res['position'], 80)
        self.assertEqual(
            self.conn.execute('SELECT position FROM books WHERE id = ?', ('book-multi',)).fetchone()[0],
            80,
        )

        # Older kindle state with larger wall-clock string: 15:30+04:00 == 11:30 UTC
        k_res = stats_mod.sync_reading_state(
            self.conn, 'book-multi', 'kindle', position=5, page=1, percent=5.0,
            updated_at='2026-06-01T15:30:00+04:00',
        )
        self.assertEqual(k_res['position'], 5)
        # books.position must remain at winning tablet position 80
        self.assertEqual(
            self.conn.execute('SELECT position FROM books WHERE id = ?', ('book-multi',)).fetchone()[0],
            80,
        )
        winner = stats_mod._latest_book_state(self.conn, 'book-multi')
        self.assertIsNotNone(winner)
        self.assertEqual(winner['device_id'], 'tablet')
        self.assertEqual(winner['position'], 80)

        # Tie on UTC instant (12:00Z == 14:00+02:00) resolves deterministically
        tie_res = stats_mod.sync_reading_state(
            self.conn, 'book-multi', 'ereader', position=80, page=8, percent=80.0,
            updated_at='2026-06-01T12:00:00Z',
        )
        self.assertEqual(tie_res['position'], 80)
        tie_winner = stats_mod._latest_book_state(self.conn, 'book-multi')
        self.assertEqual(tie_winner['device_id'], 'tablet')

        # Unparseable timestamp does not beat a valid UTC timestamp
        bad_ts_res = stats_mod.sync_reading_state(
            self.conn, 'book-multi', 'legacy', position=2, page=1, percent=2.0,
            updated_at='zzzz-not-a-date',
        )
        self.assertEqual(bad_ts_res['position'], 2)
        self.assertEqual(
            self.conn.execute('SELECT position FROM books WHERE id = ?', ('book-multi',)).fetchone()[0],
            80,
        )

        # Truly newer kindle state advances books.position
        k_new = stats_mod.sync_reading_state(
            self.conn, 'book-multi', 'kindle', position=90, page=9, percent=90.0,
            updated_at='2026-06-01T12:05:00Z',
        )
        self.assertEqual(k_new['position'], 90)
        self.assertEqual(
            self.conn.execute('SELECT position FROM books WHERE id = ?', ('book-multi',)).fetchone()[0],
            90,
        )

        # Fallback string compare when all timestamps are unparseable
        self.conn.execute(
            'INSERT INTO books (id, book, position) VALUES (?, ?, ?)',
            ('book-fallback', json.dumps({'id': 'book-fallback', 'title': 'Fallback', 'parts': []}), 0),
        )
        stats_mod.sync_reading_state(
            self.conn, 'book-fallback', 'dev-a', position=33, page=3, percent=33.0,
            updated_at='rev-002',
        )
        stats_mod.sync_reading_state(
            self.conn, 'book-fallback', 'dev-b', position=11, page=1, percent=11.0,
            updated_at='rev-001',
        )
        self.assertEqual(
            self.conn.execute('SELECT position FROM books WHERE id = ?', ('book-fallback',)).fetchone()[0],
            33,
        )
        self.assertIsNone(stats_mod._latest_book_state(self.conn, 'nonexistent-book'))

    def test_ingest_stats_duration_upsert_keeps_max(self):
        now = int(time.time())
        r1 = stats_mod.ingest_stats(self.conn, {
            'device': 'kindle',
            'page_events': [{'md5': 'bookmax', 'page': 5, 'start_time': now - 10, 'duration': 45}],
        })
        self.assertEqual(r1['events_added'], 1)

        # Larger duration updates via MAX
        r2 = stats_mod.ingest_stats(self.conn, {
            'device': 'kindle',
            'page_events': [{'md5': 'bookmax', 'page': 5, 'start_time': now - 10, 'duration': 90}],
        })
        self.assertEqual(r2['events_added'], 1)

        # Smaller duration does not regress
        r3 = stats_mod.ingest_stats(self.conn, {
            'device': 'kindle',
            'page_events': [{'md5': 'bookmax', 'page': 5, 'start_time': now - 10, 'duration': 30}],
        })
        self.assertEqual(r3['events_added'], 0)

        summary = stats_mod.get_stats_summary(self.conn, days=7, device='kindle')
        self.assertEqual(summary['today_seconds'], 90)

    def test_opds_feed_opensearch_and_traversal_guard(self):
        (self.lib_dir / 'ensayo.pdf').write_bytes(b'%PDF-1.4\n%test\n')
        feed = opds_mod.build_opds_feed(self.lib_dir, base_url='http://127.0.0.1:8788')
        root = ET.fromstring(feed)
        self.assertTrue(root.tag.endswith('feed'))
        self.assertIn(b'/download/ensayo.pdf', feed)

        os_xml = opds_mod.build_opensearch_xml('http://127.0.0.1:8788')
        self.assertIn(b'OpenSearchDescription', os_xml)

        with self.assertRaises(ValueError):
            opds_mod.resolve_library_file(self.lib_dir, '../etc/passwd')
        with self.assertRaises(ValueError):
            opds_mod.resolve_library_file(self.lib_dir, '.hidden.pdf')


class SyncHttpServerTests(unittest.TestCase):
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
        self.server.run_mode = 'headless'
        self.server.hub_url = ''
        self.server.device_id = 'test-hub'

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

    def _get(self, path):
        with urlopen(self.base + path, timeout=5) as resp:
            return resp.status, resp.read()

    def _post(self, path, payload, headers=None):
        hdrs = {'Content-Type': 'application/json'}
        if headers:
            hdrs.update(headers)
        req = Request(self.base + path, json.dumps(payload).encode('utf-8'), hdrs, method='POST')
        with urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read())

    def test_sync_endpoints_and_status(self):
        code, raw = self._get('/api/status')
        self.assertEqual(code, 200)
        status = json.loads(raw)
        self.assertEqual(status['service'], 'lumbre')
        self.assertEqual(status['mode'], 'headless')

        # Memory push + idempotency + search
        c1, r1 = self._post('/api/sync/memory', {
            'scope': 'dudas', 'op': 'append', 'device_id': 'tablet', 'content': 'Concepto de entropía en física'
        })
        c2, r2 = self._post('/api/sync/memory', {
            'scope': 'dudas', 'op': 'append', 'device_id': 'tablet', 'content': 'Concepto de entropía en física'
        })
        self.assertEqual((c1, r1['applied']), (200, 1))
        self.assertEqual((c2, r2['unchanged']), (200, 1))

        _, raw_q = self._get('/api/sync/memory?q=entropia')
        self.assertTrue(json.loads(raw_q)['results'])

        # State sync
        _, st = self._post('/api/sync/state', {'book_id': 'demo', 'device_id': 'tablet', 'position': 2, 'page': 2, 'percent': 66.6})
        self.assertEqual(st['position'], 2)
        _, raw_st = self._get('/api/sync/state?book_id=demo')
        self.assertEqual(len(json.loads(raw_st)['states']), 1)

        # Device queue
        code_q, queued = self._post('/api/devices/tablet/queue', {'book_id': 'demo', 'title': 'Demo'})
        self.assertEqual(code_q, 201)
        self.assertEqual(queued['status'], 'pending')

        # Notebooks sync
        _, nb = self._post('/api/sync/notebooks', {'name': 'demo.md', 'content': '---\ntitle: Demo\n---\n\nNota 1\n'})
        self.assertEqual(nb['status'], 'added')

        # OPDS
        code_opds, xml = self._get('/opds')
        self.assertEqual(code_opds, 200)
        self.assertIn(b'<feed', xml)

        # Cross-origin POST rejected even in hub mode
        with self.assertRaises(HTTPError) as ctx:
            self._post('/api/sync/state', {'book_id': 'demo', 'position': 0}, headers={'Origin': 'http://evil.example'})
        self.assertEqual(ctx.exception.code, 403)
        ctx.exception.close()

    def test_status_counts_update_immediately_after_notebook_sync(self):
        _, raw1 = self._get('/api/status')
        s1 = json.loads(raw1)
        self.assertEqual(s1['books_disk'], 0)
        self.assertEqual(s1['notebooks'], 0)

        # Repeated poll within TTL returns consistent counts
        _, raw2 = self._get('/api/status')
        s2 = json.loads(raw2)
        self.assertEqual((s2['books_disk'], s2['notebooks']), (0, 0))

        # POST /api/sync/notebooks invalidates _STATUS_DISK_CACHE immediately
        _, nb = self._post('/api/sync/notebooks', {'name': 'cache-test.md', 'content': '---\ntitle: Cache\n---\n\nHola\n'})
        self.assertEqual(nb['status'], 'added')

        _, raw3 = self._get('/api/status')
        s3 = json.loads(raw3)
        self.assertEqual(s3['books_disk'], 0)
        self.assertEqual(s3['notebooks'], 1)

    def test_batch_sync_state_and_backwards_compat(self):
        # Single object remains backwards compatible
        _, single = self._post('/api/sync/state', {
            'book_id': 'single-book', 'device_id': 'kindle', 'position': 7, 'page': 3, 'percent': 12.5
        })
        self.assertEqual(single['book_id'], 'single-book')
        self.assertEqual(single['position'], 7)
        self.assertNotIn('applied', single)

        # Batch >20 states in a single request
        states = [
            {'book_id': f'book-{i:03d}', 'device_id': 'tablet', 'position': i, 'page': i + 1, 'percent': float(i % 100)}
            for i in range(25)
        ]
        code, res = self._post('/api/sync/state', {'states': states})
        self.assertEqual(code, 200)
        self.assertEqual(res['applied'], 25)
        self.assertEqual(len(res['states']), 25)

        _, raw_all = self._get('/api/sync/state?device_id=tablet')
        self.assertEqual(len(json.loads(raw_all)['states']), 25)

        # Batch >200 is clamped to 200 items in a single transaction
        big_states = [
            {'book_id': f'big-{i:03d}', 'device_id': 'bigdev', 'position': i, 'page': 1, 'percent': 1.0}
            for i in range(215)
        ]
        code_big, res_big = self._post('/api/sync/state', {'states': big_states})
        self.assertEqual(code_big, 200)
        self.assertEqual(res_big['applied'], 200)
        self.assertEqual(len(res_big['states']), 200)
        _, raw_big = self._get('/api/sync/state?device_id=bigdev')
        self.assertEqual(len(json.loads(raw_big)['states']), 200)

    def _start_mock_hub(self, remote_deltas, state_holder=None):
        holder = state_holder if state_holder is not None else {}
        holder.setdefault('requests', [])
        holder.setdefault('fail_post_memory', False)
        holder.setdefault('fail_get_memory_since', None)
        holder.setdefault('pushed_batches', [])
        holder.setdefault('state_batches', [])
        holder.setdefault('remote_states', [])
        holder.setdefault('remote_notebooks', {})
        holder.setdefault('pushed_notebooks', [])
        holder.setdefault('pushed_stats', [])

        class MockHubHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def _send(self, code, payload):
                raw = json.dumps(payload, ensure_ascii=False).encode('utf-8')
                self.send_response(code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                parsed = urlsplit(self.path)
                query = parse_qs(parsed.query)
                holder['requests'].append(('GET', parsed.path, parsed.query, None))
                if parsed.path == '/api/sync/memory':
                    since = int(query.get('since', ['0'])[0])
                    if holder['fail_get_memory_since'] is not None and since == holder['fail_get_memory_since']:
                        return self._send(500, {'error': 'simulated get failure'})
                    page = [d for d in remote_deltas if d['seq'] > since][:200]
                    latest = max((d['seq'] for d in remote_deltas), default=0)
                    return self._send(200, {'deltas': page, 'latest_seq': latest})
                if parsed.path == '/api/sync/state':
                    return self._send(200, {'states': list(holder['remote_states'])})
                if parsed.path == '/api/sync/notebooks':
                    nbs = [
                        {'name': name, 'size': len(content.encode('utf-8')), 'mtime': 1}
                        for name, content in sorted(holder['remote_notebooks'].items())
                    ]
                    return self._send(200, {'notebooks': nbs})
                if parsed.path.startswith('/api/sync/notebooks/'):
                    name = unquote(parsed.path.removeprefix('/api/sync/notebooks/'))
                    if name not in holder['remote_notebooks']:
                        return self._send(404, {'error': 'not found'})
                    return self._send(200, {'name': name, 'content': holder['remote_notebooks'][name]})
                return self._send(404, {'error': 'not found'})

            def do_POST(self):
                parsed = urlsplit(self.path)
                length = int(self.headers.get('Content-Length', '0'))
                body = json.loads(self.rfile.read(length).decode('utf-8')) if length else {}
                holder['requests'].append(('POST', parsed.path, parsed.query, body))
                if parsed.path == '/api/sync/memory':
                    if holder['fail_post_memory']:
                        return self._send(500, {'error': 'simulated post failure'})
                    deltas = body.get('deltas', [])
                    holder['pushed_batches'].append(deltas)
                    return self._send(200, {'applied': len(deltas), 'unchanged': 0, 'latest_seq': len(deltas)})
                if parsed.path == '/api/sync/state':
                    holder['state_batches'].append(body)
                    states = body.get('states', []) if isinstance(body.get('states'), list) else [body]
                    return self._send(200, {'applied': len(states), 'states': states})
                if parsed.path == '/api/sync/notebooks':
                    name = body.get('name', '')
                    content = body.get('content', '')
                    holder['pushed_notebooks'].append({'name': name, 'content': content})
                    if name not in holder['remote_notebooks']:
                        holder['remote_notebooks'][name] = content
                        return self._send(200, {'name': name, 'status': 'added'})
                    merged = notebooks_mod.merge_notebook_markdown(holder['remote_notebooks'][name], content)
                    if merged == holder['remote_notebooks'][name]:
                        return self._send(200, {'name': name, 'status': 'unchanged'})
                    holder['remote_notebooks'][name] = merged
                    return self._send(200, {'name': name, 'status': 'updated'})
                if parsed.path == '/api/sync/stats':
                    holder['pushed_stats'].append(body)
                    books = body.get('books') or []
                    events = body.get('page_events') or []
                    return self._send(200, {
                        'device': body.get('device', 'unknown'),
                        'books_upserted': len(books),
                        'events_added': len(events),
                    })
                return self._send(404, {'error': 'not found'})

        srv = ThreadingHTTPServer(('127.0.0.1', 0), MockHubHandler)
        thr = threading.Thread(target=srv.serve_forever, daemon=True)
        thr.start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close(), thr.join(timeout=2)))
        return f'http://127.0.0.1:{srv.server_port}', holder

    def _cursor_values(self, hub_url):
        digest = hashlib.sha256(hub_url.rstrip('/').encode('utf-8')).hexdigest()[:16]
        with app.database() as conn:
            rows = conn.execute(
                'SELECT key, value FROM settings WHERE key IN (?, ?)',
                (f'hub_sync:{digest}:push_seq', f'hub_sync:{digest}:pull_seq'),
            ).fetchall()
        vals = {r[0]: int(r[1]) for r in rows}
        return (
            vals.get(f'hub_sync:{digest}:push_seq', 0),
            vals.get(f'hub_sync:{digest}:pull_seq', 0),
        )

    def test_hub_sync_persists_cursors_and_batches_states(self):
        remote_deltas = [
            {'id': 'rem-1', 'seq': 10, 'scope': 'dudas', 'op': 'append', 'device_id': 'hub', 'content': 'Remota uno'},
            {'id': 'rem-2', 'seq': 11, 'scope': 'dudas', 'op': 'append', 'device_id': 'hub', 'content': 'Remota dos'},
        ]
        hub_url, holder = self._start_mock_hub(remote_deltas)

        with app.database() as conn:
            memory_mod.apply_delta(conn, app.MEMORY_DIR, {
                'id': 'loc-1', 'scope': 'dudas', 'op': 'append', 'device_id': 'pc', 'content': 'Local uno',
            })
            memory_mod.apply_delta(conn, app.MEMORY_DIR, {
                'id': 'loc-2', 'scope': 'dudas', 'op': 'append', 'device_id': 'pc', 'content': 'Local dos',
            })
            for i in range(25):
                stats_mod.sync_reading_state(conn, f'b-{i}', 'pc', position=i, page=i + 1, percent=10.0)

        r1 = app._sync_with_hub(hub_url)
        self.assertTrue(r1['ok'])
        self.assertEqual(r1['pushed_deltas'], 2)
        self.assertEqual(r1['pulled_deltas'], 2)
        # push_seq advances past local (1..2) and contiguous pulled (3..4) to prevent echo-back
        self.assertEqual(self._cursor_values(hub_url), (4, 11))
        # All 25 states sent in one batch POST
        self.assertEqual(len(holder['state_batches']), 1)
        self.assertEqual(len(holder['state_batches'][0]['states']), 25)

        # Second sync with no new deltas pushes 0 deltas and pulls with ?since=11
        holder['requests'].clear()
        holder['pushed_batches'].clear()
        r2 = app._sync_with_hub(hub_url)
        self.assertTrue(r2['ok'])
        self.assertEqual(r2['pushed_deltas'], 0)
        self.assertEqual(r2['pulled_deltas'], 0)
        self.assertEqual(holder['pushed_batches'], [])
        get_mem = [req for req in holder['requests'] if req[0] == 'GET' and req[1] == '/api/sync/memory']
        self.assertEqual(len(get_mem), 1)
        self.assertEqual(get_mem[0][2], 'since=11')
        self.assertEqual(self._cursor_values(hub_url), (4, 11))

    def test_hub_sync_paginates_over_200_deltas_without_skipping(self):
        total = 250
        remote_deltas = [
            {'id': f'r-{i}', 'seq': i, 'scope': 'dudas', 'op': 'append', 'device_id': 'hub', 'content': f'Remota {i}'}
            for i in range(1, total + 1)
        ]
        hub_url, holder = self._start_mock_hub(remote_deltas)

        with app.database() as conn:
            for i in range(1, total + 1):
                memory_mod.apply_delta(conn, app.MEMORY_DIR, {
                    'id': f'l-{i}', 'scope': 'dudas', 'op': 'append', 'device_id': 'pc', 'content': f'Local {i}',
                })

        res = app._sync_with_hub(hub_url)
        self.assertTrue(res['ok'])
        self.assertEqual(res['pushed_deltas'], total)
        self.assertEqual(res['pulled_deltas'], total)
        self.assertEqual([len(b) for b in holder['pushed_batches']], [200, 50])
        get_mem_queries = [req[2] for req in holder['requests'] if req[0] == 'GET' and req[1] == '/api/sync/memory']
        self.assertEqual(get_mem_queries, ['since=0', 'since=200'])
        self.assertEqual(self._cursor_values(hub_url), (500, 250))

    def test_hub_sync_failure_does_not_advance_cursors(self):
        total = 250
        remote_deltas = [
            {'id': f'rf-{i}', 'seq': i, 'scope': 'dudas', 'op': 'append', 'device_id': 'hub', 'content': f'FailRem {i}'}
            for i in range(1, total + 1)
        ]
        hub_url, holder = self._start_mock_hub(remote_deltas)

        with app.database() as conn:
            memory_mod.apply_delta(conn, app.MEMORY_DIR, {
                'id': 'lf-1', 'scope': 'dudas', 'op': 'append', 'device_id': 'pc', 'content': 'FailLoc 1',
            })

        # Failure on POST /api/sync/memory must not advance push_seq or pull_seq
        holder['fail_post_memory'] = True
        r_post_fail = app._sync_with_hub(hub_url)
        self.assertFalse(r_post_fail['ok'])
        self.assertEqual(self._cursor_values(hub_url), (0, 0))

        # POST succeeds, GET page 2 (since=200) fails -> push_seq=201 (1 local + 200 pulled), pull_seq stays at 200 (not 250)
        holder['fail_post_memory'] = False
        holder['fail_get_memory_since'] = 200
        r_pull_fail = app._sync_with_hub(hub_url)
        self.assertFalse(r_pull_fail['ok'])
        self.assertEqual(self._cursor_values(hub_url), (201, 200))

        # Retry succeeds from persisted cursors without re-pushing or skipping page 2
        holder['fail_get_memory_since'] = None
        holder['requests'].clear()
        holder['pushed_batches'].clear()
        r_retry = app._sync_with_hub(hub_url)
        self.assertTrue(r_retry['ok'])
        self.assertEqual(holder['pushed_batches'], [])
        self.assertEqual(r_retry['pulled_deltas'], 50)
        get_mem_queries = [req[2] for req in holder['requests'] if req[0] == 'GET' and req[1] == '/api/sync/memory']
        self.assertEqual(get_mem_queries, ['since=200'])
        self.assertEqual(self._cursor_values(hub_url), (251, 250))

    def test_progress_mirrors_into_sync_state(self):
        demo = app.read_book('demo')
        target_pos = min(2, len(demo['parts']) - 1)
        code, res = self._post('/progress', {'id': 'demo', 'position': target_pos}, headers={'Origin': self.base})
        self.assertEqual(code, 200)
        self.assertTrue(res['ok'])

        _, raw_states = self._get(f'/api/sync/state?book_id=demo&device_id={self.server.device_id}')
        states = json.loads(raw_states)['states']
        self.assertEqual(len(states), 1)
        self.assertEqual(states[0]['book_id'], 'demo')
        self.assertEqual(states[0]['device_id'], self.server.device_id)
        self.assertEqual(states[0]['position'], target_pos)
        self.assertEqual(states[0]['page'], demo['parts'][target_pos]['page'])
        self.assertEqual(states[0]['percent'], float(app._reading_percent(target_pos, len(demo['parts']))))

    def test_hub_sync_pulls_state_syncs_notebooks_and_pushes_stats(self):
        demo = app.read_book('demo')
        # Warm catalog cache before syncing
        app._list_catalog()

        holder = {
            'remote_states': [
                # Newer than local -> should apply and update catalog cache
                {
                    'book_id': 'demo',
                    'device_id': 'android',
                    'position': len(demo['parts']) - 1,
                    'page': demo['parts'][-1]['page'],
                    'percent': 100.0,
                    'updated_at': '2030-01-01T12:00:00Z',
                },
                # Older than local -> should NOT overwrite
                {
                    'book_id': 'demo',
                    'device_id': 'kindle',
                    'position': 0,
                    'page': 1,
                    'percent': 0.0,
                    'updated_at': '2020-01-01T00:00:00Z',
                },
            ],
            'remote_notebooks': {
                'remoto.md': '---\ntitle: "Remoto"\n---\n\nNota remota\n',
                'compartido.md': '---\ntitle: "Compartido"\n---\n\nEntrada hub\n',
            },
        }
        hub_url, holder = self._start_mock_hub([], state_holder=holder)

        # Local newer state for kindle
        with app.database() as conn:
            stats_mod.sync_reading_state(
                conn, 'demo', 'kindle', position=1, page=1, percent=20.0,
                updated_at='2029-01-01T00:00:00Z',
            )
            stats_mod.ingest_stats(conn, {
                'device': 'pc-local',
                'books': [{
                    'md5': 'statbook1', 'title': 'Dune', 'authors': 'Herbert',
                    'pages': 500, 'current_page': 50, 'percent_finished': 10.0,
                    'total_read_time': 1200, 'total_read_pages': 50, 'last_open': 1700000000,
                }],
                'page_events': [
                    {'md5': 'statbook1', 'page': 1, 'start_time': 1700000001, 'duration': 60},
                    {'md5': 'statbook1', 'page': 2, 'start_time': 1700000061, 'duration': 45},
                ],
            })

        # Local-only notebook + shared notebook with extra local entry
        notebooks_mod.sync_notebook_content(
            app.NOTEBOOKS_DIR, 'local.md', '---\ntitle: "Local"\n---\n\nNota local\n'
        )
        notebooks_mod.sync_notebook_content(
            app.NOTEBOOKS_DIR, 'compartido.md', '---\ntitle: "Compartido"\n---\n\nEntrada pc\n'
        )

        # Warm status cache right before sync to confirm invalidation
        before_books, before_nbs = app._status_disk_counts()
        self.assertEqual(before_nbs, 2)

        result = app._sync_with_hub(hub_url)
        self.assertTrue(result['ok'])
        self.assertEqual(result['pulled_states'], 1)
        self.assertEqual(result['synced_notebooks'], 3)
        self.assertEqual(result['pushed_stats'], 3)

        # Verify remote state merged and catalog cache updated
        with app.database() as conn:
            android_state = stats_mod.get_reading_states(conn, book_id='demo', device_id='android')
            kindle_state = stats_mod.get_reading_states(conn, book_id='demo', device_id='kindle')
        self.assertEqual(android_state[0]['position'], len(demo['parts']) - 1)
        self.assertEqual(kindle_state[0]['position'], 1)
        demo_cat = next(item for item in app._list_catalog() if item['id'] == 'demo')
        self.assertEqual(demo_cat['position'], len(demo['parts']) - 1)

        # Verify notebooks merged bidirectionally and status disk cache invalidated
        self.assertTrue((app.NOTEBOOKS_DIR / 'remoto.md').is_file())
        shared_local = (app.NOTEBOOKS_DIR / 'compartido.md').read_text(encoding='utf-8')
        self.assertIn('Entrada hub', shared_local)
        self.assertIn('Entrada pc', shared_local)
        self.assertIn('local.md', holder['remote_notebooks'])
        self.assertIn('Entrada pc', holder['remote_notebooks']['compartido.md'])
        self.assertIn('Entrada hub', holder['remote_notebooks']['compartido.md'])
        _, after_nbs = app._status_disk_counts()
        self.assertEqual(after_nbs, 3)

        # Verify stats pushed with device attribution
        self.assertEqual(len(holder['pushed_stats']), 1)
        pushed_payload = holder['pushed_stats'][0]
        self.assertEqual(pushed_payload['device'], 'pc-local')
        self.assertEqual(len(pushed_payload['books']), 1)
        self.assertEqual(len(pushed_payload['page_events']), 2)

        # Verify POST /ask sync_devices returns _sync_with_hub() result cleanly
        self.server.hub_url = hub_url
        code_ask, ask_res = self._post(
            '/ask',
            {'id': 'demo', 'position': 0, 'question': 'sincronizá los dispositivos'},
            headers={'Origin': self.base},
        )
        self.assertEqual(code_ask, 200)
        self.assertEqual(ask_res['actions'][0]['type'], 'sync_devices')
        sync_act_res = ask_res['actions'][0]['result']
        self.assertTrue(sync_act_res['ok'])
        self.assertIn('pulled_states', sync_act_res)
        self.assertIn('synced_notebooks', sync_act_res)
        self.assertIn('pushed_stats', sync_act_res)

    def test_hub_sync_multiple_devices_desc_order_keeps_newest_position(self):
        demo = app.read_book('demo')
        newest_pos = len(demo['parts']) - 1
        # Warm catalog cache before syncing
        app._list_catalog()

        # Hub returns states in DESC order (newest first, oldest last), including mixed TZ offsets
        holder = {
            'remote_states': [
                {
                    'book_id': 'demo',
                    'device_id': 'tablet',
                    'position': newest_pos,
                    'page': demo['parts'][newest_pos]['page'],
                    'percent': 100.0,
                    'updated_at': '2030-01-01T14:00:00+02:00',  # 12:00 UTC (winner)
                },
                {
                    'book_id': 'demo',
                    'device_id': 'kindle',
                    'position': 0,
                    'page': 1,
                    'percent': 0.0,
                    'updated_at': '2030-01-01T15:30:00+04:00',  # 11:30 UTC (older despite larger wall clock)
                },
                {
                    'book_id': 'demo',
                    'device_id': 'ereader',
                    'position': 1 if newest_pos > 1 else 0,
                    'page': 1,
                    'percent': 10.0,
                    'updated_at': '2025-01-01T00:00:00Z',  # oldest
                },
            ],
        }
        hub_url, _ = self._start_mock_hub([], state_holder=holder)

        result = app._sync_with_hub(hub_url)
        self.assertTrue(result['ok'])
        self.assertEqual(result['pulled_states'], 3)

        # Both books.position and _CATALOG_CACHE must hold the winning tablet position
        with app.database() as conn:
            db_pos = conn.execute('SELECT position FROM books WHERE id = ?', ('demo',)).fetchone()[0]
        self.assertEqual(db_pos, newest_pos)
        demo_cat = next(item for item in app._list_catalog() if item['id'] == 'demo')
        self.assertEqual(demo_cat['position'], newest_pos)

    def test_device_queue_enriches_download_url(self):
        sub_dir = app.LIBRARY / 'ensayos'
        sub_dir.mkdir(parents=True, exist_ok=True)
        disk_pdf = sub_dir / 'Mi Libro.pdf'
        disk_pdf.write_bytes(b'%PDF-1.4\n%queue test\n')
        book_id = hashlib.sha256(b'queue-book').hexdigest()
        with app.database() as conn:
            conn.execute(
                'INSERT INTO books (id, book, pdf, source) VALUES (?, ?, NULL, ?)',
                (book_id, json.dumps({'id': book_id, 'title': 'Mi Libro', 'kind': 'pdf', 'pages': 1, 'parts': []}), str(disk_pdf)),
            )
            stats_mod.enqueue_book_for_device(conn, 'kindle', book_id, 'Mi Libro')
            stats_mod.enqueue_book_for_device(conn, 'kindle', 'demo', 'Demo sin archivo')

        _, raw = self._get('/api/devices/kindle/queue')
        queue = json.loads(raw)['queue']
        by_bid = {item['book_id']: item for item in queue}
        self.assertEqual(by_bid[book_id]['download_url'], '/download/ensayos/Mi%20Libro.pdf')
        self.assertNotIn('download_url', by_bid['demo'])

    def test_content_disposition_sanitization(self):
        self.assertEqual(app._content_disposition_attachment('libro.pdf'), 'attachment; filename="libro.pdf"')
        self.assertEqual(
            app._content_disposition_attachment('evil"\r\nX-Injected: 1\nname.md'),
            'attachment; filename="evilX-Injected: 1name.md"',
        )
        self.assertEqual(app._content_disposition_attachment('"\r\n"'), 'attachment; filename="archivo"')

        with urlopen(self.base + '/books/demo/annotations/export.md', timeout=5) as resp:
            cd = resp.headers.get('Content-Disposition', '')
        self.assertTrue(cd.startswith('attachment; filename="'))
        self.assertTrue(cd.endswith('"'))
        self.assertNotIn('\r', cd)
        self.assertNotIn('\n', cd)


if __name__ == '__main__':
    unittest.main()
