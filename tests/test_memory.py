"""Tests for persistent SSOT agent memory (`memory.py`)."""
import concurrent.futures
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

import db as db_mod
import memory as memory_mod


class MemorySSOTTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / 'library.sqlite3'
        self.mem_dir = self.root / 'memoria'
        self.conn = db_mod.initialize(self.db_path)

    def tearDown(self):
        db_mod.close_all(self.db_path)
        self.tmp.cleanup()

    def test_apply_delta_idempotent_and_markdown_files(self):
        delta = {
            'scope': 'libro',
            'book_slug': 'pensar-rapido',
            'op': 'append',
            'device_id': 'tablet-m740',
            'content': 'Sistema 1 opera de forma automática y rápida.',
            'title': 'Sistema 1',
            'tags': ['psicologia', 'sesgos'],
        }
        r1 = memory_mod.apply_delta(self.conn, self.mem_dir, delta)
        r2 = memory_mod.apply_delta(self.conn, self.mem_dir, delta)
        self.conn.commit()

        self.assertEqual(r1['status'], 'applied')
        self.assertEqual(r2['status'], 'unchanged')

        md_file = self.mem_dir / 'libros' / 'pensar-rapido.md'
        self.assertTrue(md_file.is_file())
        text = md_file.read_text(encoding='utf-8')
        self.assertIn('scope: libro', text)
        self.assertEqual(text.count('Sistema 1 opera de forma automática'), 1)

    def test_fts5_search_and_latency(self):
        memory_mod.apply_delta(self.conn, self.mem_dir, {
            'scope': 'perfil',
            'op': 'upsert',
            'content': 'Prefiere explicaciones directas en español rioplatense con ejemplos concretos.',
        })
        memory_mod.apply_delta(self.conn, self.mem_dir, {
            'scope': 'dudas',
            'op': 'append',
            'content': 'Duda abierta sobre la regularización L2 en regresión logística.',
        })
        memory_mod.apply_delta(self.conn, self.mem_dir, {
            'scope': 'conexiones',
            'op': 'append',
            'content': 'El sesgo de anclaje se conecta con las heurísticas de disponibilidad.',
        })
        self.conn.commit()

        t0 = time.perf_counter()
        hits = memory_mod.search_memory(self.conn, 'regresion logistica')
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertTrue(hits)
        self.assertEqual(hits[0]['scope'], 'dudas')
        self.assertLess(elapsed_ms, 20.0)

    def test_resolve_delta_and_incremental_since(self):
        r1 = memory_mod.apply_delta(self.conn, self.mem_dir, {
            'scope': 'dudas',
            'op': 'append',
            'content': 'Qué significa entropía cruzada',
        })
        r2 = memory_mod.apply_delta(self.conn, self.mem_dir, {
            'scope': 'dudas',
            'op': 'resolve',
            'content': 'Qué significa entropía cruzada',
        })
        self.conn.commit()

        deltas = memory_mod.list_deltas_since(self.conn, since_seq=r1['seq'])
        self.assertEqual(len(deltas), 1)
        self.assertEqual(deltas[0]['op'], 'resolve')
        self.assertEqual(deltas[0]['seq'], r2['seq'])

        dudas_text = (self.mem_dir / 'dudas.md').read_text(encoding='utf-8')
        self.assertIn('[resuelta]', dudas_text)

    def test_sync_from_disk_indexes_external_markdown(self):
        memory_mod.ensure_memory_layout(self.mem_dir)
        (self.mem_dir / 'conexiones.md').write_text(
            '---\nscope: conexiones\n---\n\nConectar teoría de juegos con mercados.\n\n---\n\nRevisar paradoja de Simpson.\n',
            encoding='utf-8',
        )
        report = memory_mod.sync_from_disk(self.conn, self.mem_dir)
        self.conn.commit()
        self.assertEqual(report['indexed'], 2)

        hits = memory_mod.search_memory(self.conn, 'paradoja simpson')
        self.assertEqual(len(hits), 1)

    def test_sync_from_disk_50_blocks_idempotent(self):
        memory_mod.ensure_memory_layout(self.mem_dir)
        blocks = [f'Nota de memoria número {i}: idea única sobre lectura.' for i in range(50)]
        content = '---\nscope: conexiones\n---\n\n' + '\n\n---\n\n'.join(blocks) + '\n'
        (self.mem_dir / 'conexiones.md').write_text(content, encoding='utf-8')

        first = memory_mod.sync_from_disk(self.conn, self.mem_dir)
        self.conn.commit()
        self.assertEqual(first['indexed'], 50)
        self.assertEqual(first['skipped'], 0)

        second = memory_mod.sync_from_disk(self.conn, self.mem_dir)
        self.conn.commit()
        self.assertEqual(second['indexed'], 0)
        self.assertEqual(second['skipped'], 50)

    def test_validation_rejects_invalid_scope_and_empty_content(self):
        with self.assertRaises(ValueError):
            memory_mod.apply_delta(self.conn, self.mem_dir, {'scope': 'invalid', 'content': 'hola'})
        with self.assertRaises(ValueError):
            memory_mod.apply_delta(self.conn, self.mem_dir, {'scope': 'dudas', 'content': '   '})

    def test_concurrent_memory_writes_leave_no_tmp_files(self):
        target = memory_mod._target_file(self.mem_dir, 'dudas')

        def write_one(i: int) -> None:
            memory_mod._write_memory_file(
                target,
                'dudas',
                '',
                [f'Entrada concurrente {i}'],
                f'2026-01-01T00:00:{i % 60:02d}+00:00',
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(write_one, range(40)))

        self.assertTrue(target.is_file())
        leftover_tmp = [p.name for p in target.parent.iterdir() if p.name.endswith('.tmp')]
        self.assertEqual(leftover_tmp, [])
        content = target.read_text(encoding='utf-8')
        self.assertIn('scope: dudas', content)
        self.assertIn('Entrada concurrente ', content)

    def test_search_memory_returns_empty_on_operational_error(self):
        class FailingConn:
            def execute(self, *_args, **_kwargs):
                raise sqlite3.OperationalError('fts5 syntax error')

        self.assertEqual(memory_mod.search_memory(FailingConn(), 'entropia'), [])
        self.assertEqual(memory_mod.search_memory(FailingConn(), 'entropia', book_slug='demo'), [])

    def test_resolve_removes_stale_unresolved_entry_and_fts_row(self):
        memory_mod.apply_delta(self.conn, self.mem_dir, {
            'scope': 'dudas',
            'op': 'append',
            'content': 'Qué significa entropía cruzada en clasificación',
        })
        r_res = memory_mod.apply_delta(self.conn, self.mem_dir, {
            'scope': 'dudas',
            'op': 'resolve',
            'content': 'Qué significa entropía cruzada en clasificación',
        })
        self.conn.commit()

        entries = memory_mod.list_entries(self.conn, scope='dudas')
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]['id'], r_res['entry_id'])
        self.assertTrue(entries[0]['content'].startswith('[resuelta]'))

        hits = memory_mod.search_memory(self.conn, 'entropia cruzada')
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]['id'], r_res['entry_id'])
        self.assertTrue(hits[0]['content'].startswith('[resuelta]'))

    def test_perfil_upsert_replaces_stale_entry_and_fts_row(self):
        memory_mod.apply_delta(self.conn, self.mem_dir, {
            'scope': 'perfil',
            'op': 'upsert',
            'content': 'Perfil inicial: prefiere resúmenes cortos y lenguaje técnico.',
        })
        r2 = memory_mod.apply_delta(self.conn, self.mem_dir, {
            'scope': 'perfil',
            'op': 'upsert',
            'content': 'Perfil actualizado: prefiere analogías cotidianas y lenguaje directo.',
        })
        self.conn.commit()

        entries = memory_mod.list_entries(self.conn, scope='perfil')
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]['id'], r2['entry_id'])
        self.assertIn('Perfil actualizado', entries[0]['content'])

        self.assertEqual(memory_mod.search_memory(self.conn, 'resúmenes cortos'), [])
        hits = memory_mod.search_memory(self.conn, 'analogías cotidianas')
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]['id'], r2['entry_id'])

    def test_apply_delta_db_error_leaves_markdown_unchanged(self):
        memory_mod.apply_delta(self.conn, self.mem_dir, {
            'scope': 'dudas',
            'op': 'append',
            'content': 'Duda persistida inicialmente.',
        })
        self.conn.commit()

        dudas_path = self.mem_dir / 'dudas.md'
        before_text = dudas_path.read_text(encoding='utf-8')

        class FailingWriteConn:
            def __init__(self, real_conn):
                self._conn = real_conn

            def execute(self, sql, params=()):
                if 'INSERT INTO memory_deltas' in sql:
                    raise sqlite3.OperationalError('disk full on memory_deltas')
                return self._conn.execute(sql, params)

        with self.assertRaises(sqlite3.OperationalError):
            memory_mod.apply_delta(FailingWriteConn(self.conn), self.mem_dir, {
                'scope': 'dudas',
                'op': 'append',
                'content': 'Duda que falla al persistir en SQLite.',
            })
        self.conn.rollback()

        self.assertEqual(dudas_path.read_text(encoding='utf-8'), before_text)
        self.assertEqual(len(memory_mod.list_entries(self.conn, scope='dudas')), 1)
        self.assertEqual(memory_mod.search_memory(self.conn, 'falla al persistir'), [])


if __name__ == '__main__':
    unittest.main()
