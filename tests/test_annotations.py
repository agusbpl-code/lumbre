"""Unit tests for annotations CRUD, Poppler PDF bbox calculation, and Markdown export."""
import json
import shutil
import tempfile
import unittest
from pathlib import Path

import annotations
import db as db_mod
from fixtures import pdf


class AnnotationsTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / 'test.sqlite3'
        self.conn = db_mod.initialize(self.db_path)

    def tearDown(self):
        db_mod.close_all(self.db_path)
        self.tmpdir.cleanup()

    def test_crud_ordering_and_validation(self):
        book_id = 'a' * 64
        a1 = annotations.create_annotation(
            self.conn, book_id, fragment_idx=3, page=5,
            quote='Tercera cita.', note='revisar', color='cyan', source='user',
        )
        a2 = annotations.create_annotation(
            self.conn, book_id, fragment_idx=0, page=1,
            quote='Primera cita.', note='', color='amarillo', source='agent',
        )
        a3 = annotations.create_annotation(
            self.conn, book_id, fragment_idx=1, page=1,
            quote='Segunda cita.', note='marcador', color='rosa', source='bookmark',
        )
        self.conn.commit()

        self.assertEqual(a2['color'], 'yellow')
        self.assertEqual(a3['color'], 'pink')

        listed = annotations.list_annotations(self.conn, book_id)
        self.assertEqual([item['id'] for item in listed], [a2['id'], a3['id'], a1['id']])

        # Delete existing succeeds; deleting again or wrong book returns False.
        self.assertFalse(annotations.delete_annotation(self.conn, 'b' * 64, a1['id']))
        self.assertTrue(annotations.delete_annotation(self.conn, book_id, a1['id']))
        self.conn.commit()
        self.assertFalse(annotations.delete_annotation(self.conn, book_id, a1['id']))
        self.assertEqual(len(annotations.list_annotations(self.conn, book_id)), 2)

        # Validation errors
        with self.assertRaises(ValueError):
            annotations.create_annotation(self.conn, '', 0, 1, 'cita')
        with self.assertRaises(ValueError):
            annotations.create_annotation(self.conn, book_id, -1, 1, 'cita')
        with self.assertRaises(ValueError):
            annotations.create_annotation(self.conn, book_id, 0, 0, 'cita')
        with self.assertRaises(ValueError):
            annotations.create_annotation(self.conn, book_id, 0, 1, 123)

    @unittest.skipUnless(shutil.which('pdftotext') and shutil.which('pdftoppm'), 'Poppler requerido')
    def test_poppler_bbox_auto_computed_for_pdf(self):
        book_id = 'f' * 64
        pdf_bytes = pdf()
        item = annotations.create_annotation(
            self.conn,
            book_id,
            fragment_idx=1,
            page=1,
            quote='La segunda frase.',
            note='bbox test',
            color='yellow',
            pdf_bytes=pdf_bytes,
        )
        self.conn.commit()

        self.assertIsNotNone(item['rect_json'])
        self.assertIsInstance(item['rect'], dict)
        self.assertEqual(json.loads(item['rect_json']), item['rect'])
        for key in ('x', 'y', 'width', 'height', 'imageWidth', 'imageHeight'):
            self.assertIn(key, item['rect'])
        self.assertGreater(item['rect']['width'], 0)
        self.assertGreater(item['rect']['height'], 0)
        self.assertGreater(item['rect']['imageWidth'], 0)
        self.assertGreater(item['rect']['imageHeight'], 0)

        # Non-matching quote should store None instead of inventing coordinates.
        miss = annotations.create_annotation(
            self.conn,
            book_id,
            fragment_idx=2,
            page=1,
            quote='texto que no existe en esta pagina',
            pdf_bytes=pdf_bytes,
        )
        self.assertIsNone(miss['rect'])
        self.assertIsNone(miss['rect_json'])

    def test_export_markdown_format(self):
        empty_md = annotations.export_markdown('Mi libro', [])
        self.assertIn('title: "Mi libro"', empty_md)
        self.assertIn('annotations: 0', empty_md)
        self.assertIn('_Sin anotaciones todavía._', empty_md)

        items = [
            {
                'fragment_idx': 2,
                'page': 12,
                'quote': 'La sigmoide transforma el puntaje.',
                'note': 'Idea central',
                'color': 'cyan',
                'source': 'agent',
                'created_at': '2026-12-29T00:00:00+00:00',
            },
            {
                'fragment_idx': 0,
                'page': 1,
                'quote': 'Una pregunta cambia la forma de leer.',
                'note': '',
                'color': 'yellow',
                'source': 'bookmark',
                'created_at': '2026-12-29T00:00:01+00:00',
            },
        ]
        md = annotations.export_markdown('Lumbre "Notas"', items)
        self.assertIn(r'title: "Lumbre \"Notas\""', md)
        self.assertIn('annotations: 2', md)
        self.assertIn('tags: [lumbre, lectura]', md)
        self.assertIn('# Lumbre "Notas"', md)
        # Grouped and ordered by page
        self.assertLess(md.index('## Página 1'), md.index('## Página 12'))
        self.assertIn('> Una pregunta cambia la forma de leer.', md)
        self.assertIn('`#0` · Amarillo #amarillo · #marcador', md)
        self.assertIn('> La sigmoide transforma el puntaje.', md)
        self.assertIn('**Nota:** Idea central', md)
        self.assertIn('`#2` · Cian #cian · #agente', md)

    def test_update_annotation_and_validation(self):
        book_id = 'c' * 64
        created = annotations.create_annotation(
            self.conn, book_id, fragment_idx=0, page=2,
            quote='Cita original.', note='Nota inicial', color='yellow', source='user',
        )
        self.conn.commit()

        # Partial update: note and color (Spanish alias), quote untouched
        updated = annotations.update_annotation(
            self.conn, book_id, created['id'],
            note='  Nota editada  ', color='verde',
        )
        self.conn.commit()
        self.assertIsNotNone(updated)
        self.assertEqual(updated['note'], 'Nota editada')
        self.assertEqual(updated['color'], 'green')
        self.assertEqual(updated['quote'], 'Cita original.')

        # Quote trimming and 4000-char bound; unknown color preserves existing color
        long_note = 'n' * 5000
        long_quote = 'q' * 5000
        bounded = annotations.update_annotation(
            self.conn, book_id, created['id'],
            note=long_note, quote=long_quote, color='color-inexistente',
        )
        self.conn.commit()
        self.assertEqual(len(bounded['note']), 4000)
        self.assertEqual(len(bounded['quote']), 4000)
        self.assertEqual(bounded['color'], 'green')

        # Missing or wrong book_id returns None
        self.assertIsNone(annotations.update_annotation(self.conn, 'd' * 64, created['id'], note='x'))
        self.assertIsNone(annotations.update_annotation(self.conn, book_id, '0' * 32, note='x'))

        # Non-string note/quote raises ValueError
        with self.assertRaises(ValueError):
            annotations.update_annotation(self.conn, book_id, created['id'], note=123)
        with self.assertRaises(ValueError):
            annotations.update_annotation(self.conn, book_id, created['id'], quote=['no'])

        # updated_at exists by default, matches created_at on create, and advances on update
        self.assertIn('updated_at', created)
        self.assertEqual(created['updated_at'], created['created_at'])
        self.assertIn('updated_at', updated)
        self.assertGreater(updated['updated_at'], created['updated_at'])
        self.assertGreater(bounded['updated_at'], updated['updated_at'])

        listed = annotations.list_annotations(self.conn, book_id)
        self.assertEqual(listed[0]['updated_at'], bounded['updated_at'])

    def test_updated_at_schema_fresh_and_migration_backfill(self):
        # Fresh DB created by init_schema has updated_at column.
        cols = {row[1] for row in self.conn.execute('PRAGMA table_info(annotations)').fetchall()}
        self.assertIn('updated_at', cols)

        # Calling create -> list -> update returns and advances updated_at.
        book_id = 'e' * 64
        created = annotations.create_annotation(
            self.conn, book_id, fragment_idx=0, page=1,
            quote='Cita con timestamp.', note='inicial', color='yellow',
        )
        self.assertTrue(created['created_at'])
        self.assertEqual(created['updated_at'], created['created_at'])

        listed_before = annotations.list_annotations(self.conn, book_id)
        self.assertEqual(listed_before[0]['updated_at'], created['created_at'])

        updated = annotations.update_annotation(self.conn, book_id, created['id'], note='editada')
        self.assertGreater(updated['updated_at'], created['updated_at'])

        listed_after = annotations.list_annotations(self.conn, book_id)
        self.assertEqual(listed_after[0]['updated_at'], updated['updated_at'])

        # Existing DB without updated_at column is migrated and backfilled idempotently.
        legacy_path = Path(self.tmpdir.name) / 'legacy.sqlite3'
        legacy_conn = db_mod.get_connection(legacy_path)
        try:
            legacy_conn.execute(
                'CREATE TABLE annotations ('
                'id TEXT PRIMARY KEY, '
                'book_id TEXT NOT NULL, '
                'fragment_idx INTEGER NOT NULL, '
                'page INTEGER, '
                'quote TEXT NOT NULL, '
                "note TEXT NOT NULL DEFAULT '', "
                "color TEXT NOT NULL DEFAULT 'yellow', "
                'rect_json TEXT, '
                "source TEXT NOT NULL DEFAULT 'user', "
                'created_at TEXT NOT NULL)'
            )
            legacy_conn.execute(
                'INSERT INTO annotations '
                '(id, book_id, fragment_idx, page, quote, note, color, rect_json, source, created_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                ('legacy1', book_id, 0, 1, 'Cita vieja.', 'nota vieja', 'yellow', None, 'user', '2025-01-02T03:04:05+00:00'),
            )
            legacy_conn.commit()

            db_mod.init_schema(legacy_conn)
            db_mod.init_schema(legacy_conn)  # idempotent second run

            migrated_cols = {row[1] for row in legacy_conn.execute('PRAGMA table_info(annotations)').fetchall()}
            self.assertIn('updated_at', migrated_cols)

            migrated_rows = annotations.list_annotations(legacy_conn, book_id)
            self.assertEqual(len(migrated_rows), 1)
            self.assertEqual(migrated_rows[0]['updated_at'], '2025-01-02T03:04:05+00:00')

            after_edit = annotations.update_annotation(legacy_conn, book_id, 'legacy1', note='nota nueva')
            self.assertGreater(after_edit['updated_at'], '2025-01-02T03:04:05+00:00')
        finally:
            db_mod.close_all(legacy_path)


if __name__ == '__main__':
    unittest.main()
