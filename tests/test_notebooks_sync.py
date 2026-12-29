"""Tests for Markdown notebooks merge, stats sync, device queue, OPDS 1.2, and HTTP sync routes."""
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET

import app
import db as db_mod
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


if __name__ == '__main__':
    unittest.main()
