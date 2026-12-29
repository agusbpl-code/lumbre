"""Tests for built-in Lumbre MCP server (`mcp_server.py`)."""
import json
import tempfile
import unittest
from pathlib import Path

import db as db_mod
import mcp_server
import stats as stats_mod


class McpServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / 'data'
        self.lib = self.root / 'libros'
        self.mem = self.root / 'memoria'
        self.nbs = self.root / 'notebooks'
        self.data.mkdir(parents=True, exist_ok=True)
        self.lib.mkdir(parents=True, exist_ok=True)
        self.mem.mkdir(parents=True, exist_ok=True)
        self.nbs.mkdir(parents=True, exist_ok=True)
        (self.nbs / 'prueba.md').write_text('---\ntitle: Prueba\n---\n\nIdea clave.\n', encoding='utf-8')
        self.kwargs = dict(data_dir=self.data, library_dir=self.lib, memory_dir=self.mem, notebooks_dir=self.nbs)

    def tearDown(self):
        db_mod.close_all(self.data / 'library.sqlite3')
        self.tmp.cleanup()

    def test_initialize_and_tools_list(self):
        init = mcp_server.handle_message({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {}}, **self.kwargs)
        self.assertEqual(init['result']['serverInfo']['name'], 'lumbre')
        self.assertIn('resources', init['result']['capabilities'])

        listed = mcp_server.handle_message({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'}, **self.kwargs)
        names = {t['name'] for t in listed['result']['tools']}
        for expected in (
            'lumbre_status',
            'memory_add',
            'memory_search',
            'list_notebooks',
            'read_notebook',
            'send_to_device',
            'reading_stats',
            'get_reading_state',
            'add_annotation',
        ):
            self.assertIn(expected, names)

        # Notification produces no response
        notif = mcp_server.handle_message({'jsonrpc': '2.0', 'method': 'notifications/initialized'}, **self.kwargs)
        self.assertIsNone(notif)

    def test_ping(self):
        resp = mcp_server.handle_message({'jsonrpc': '2.0', 'id': 42, 'method': 'ping'}, **self.kwargs)
        self.assertEqual(resp, {'jsonrpc': '2.0', 'id': 42, 'result': {}})

    def test_resources_list_and_read(self):
        db_path = self.data / 'library.sqlite3'
        db_mod.initialize(db_path)
        with db_mod.connection(db_path) as conn:
            conn.execute(
                'INSERT INTO books (id, book, position) VALUES (?, ?, ?)',
                ('book-1', json.dumps({'id': 'book-1', 'title': 'Libro Demo', 'kind': 'pdf'}), 10),
            )
        mcp_server.call_tool(
            'add_annotation',
            {'book_id': 'book-1', 'fragment_idx': 2, 'page': 3, 'quote': 'Cita de prueba', 'note': 'Mi nota'},
            **self.kwargs,
        )

        listed = mcp_server.handle_message({'jsonrpc': '2.0', 'id': 10, 'method': 'resources/list'}, **self.kwargs)
        uris = {r['uri'] for r in listed['result']['resources']}
        self.assertIn('lumbre://catalog', uris)
        self.assertIn('lumbre://notebooks/prueba.md', uris)
        self.assertIn('lumbre://annotations/book-1', uris)

        cat = mcp_server.handle_message(
            {'jsonrpc': '2.0', 'id': 11, 'method': 'resources/read', 'params': {'uri': 'lumbre://catalog'}},
            **self.kwargs,
        )
        cat_data = json.loads(cat['result']['contents'][0]['text'])
        self.assertEqual(cat_data['catalog'][0]['id'], 'book-1')

        nb = mcp_server.handle_message(
            {'jsonrpc': '2.0', 'id': 12, 'method': 'resources/read', 'params': {'uri': 'lumbre://notebooks/prueba.md'}},
            **self.kwargs,
        )
        self.assertIn('Idea clave', nb['result']['contents'][0]['text'])

        ann = mcp_server.handle_message(
            {'jsonrpc': '2.0', 'id': 13, 'method': 'resources/read', 'params': {'uri': 'lumbre://annotations/book-1'}},
            **self.kwargs,
        )
        ann_data = json.loads(ann['result']['contents'][0]['text'])
        self.assertEqual(len(ann_data['annotations']), 1)
        self.assertEqual(ann_data['annotations'][0]['quote'], 'Cita de prueba')

        # Traversal and missing resources return JSON-RPC errors
        for bad_uri in (
            'lumbre://notebooks/../etc/passwd',
            'lumbre://notebooks/%2e%2e%2fetc%2fpasswd',
            'lumbre://annotations/../secret',
            'lumbre://annotations/%2e%2e%2fsecret',
            'file:///etc/passwd',
        ):
            err = mcp_server.handle_message(
                {'jsonrpc': '2.0', 'id': 14, 'method': 'resources/read', 'params': {'uri': bad_uri}},
                **self.kwargs,
            )
            self.assertEqual(err['error']['code'], -32602, msg=bad_uri)

        missing = mcp_server.handle_message(
            {'jsonrpc': '2.0', 'id': 15, 'method': 'resources/read', 'params': {'uri': 'lumbre://notebooks/nope.md'}},
            **self.kwargs,
        )
        self.assertEqual(missing['error']['code'], -32002)

    def test_get_reading_state_and_add_annotation(self):
        db_path = self.data / 'library.sqlite3'
        db_mod.initialize(db_path)
        with db_mod.connection(db_path) as conn:
            stats_mod.sync_reading_state(conn, 'book-s', 'kindle', position=120, page=5, percent=25.5)

        state_res = mcp_server.call_tool('get_reading_state', {'book_id': 'book-s', 'device_id': 'kindle'}, **self.kwargs)
        self.assertFalse(state_res['isError'])
        states = json.loads(state_res['content'][0]['text'])['states']
        self.assertEqual(len(states), 1)
        self.assertEqual(states[0]['page'], 5)
        self.assertEqual(states[0]['percent'], 25.5)

        add_res = mcp_server.call_tool(
            'add_annotation',
            {'book_id': 'book-s', 'fragment_idx': 0, 'page': 5, 'quote': 'Pasaje clave', 'color': 'cyan', 'source': 'agent'},
            **self.kwargs,
        )
        self.assertFalse(add_res['isError'])
        created = json.loads(add_res['content'][0]['text'])
        self.assertEqual(created['color'], 'cyan')
        self.assertEqual(created['source'], 'agent')

        bad_frag = mcp_server.call_tool(
            'add_annotation',
            {'book_id': 'book-s', 'fragment_idx': -1, 'quote': 'Oops'},
            **self.kwargs,
        )
        self.assertTrue(bad_frag['isError'])

    def test_invalid_numeric_args_are_clamped(self):
        res_search = mcp_server.call_tool('search_text', {'query': 'demo', 'limit': 'abc'}, **self.kwargs)
        self.assertFalse(res_search['isError'])

        res_mem = mcp_server.call_tool('memory_search', {'query': 'demo', 'limit': 999999}, **self.kwargs)
        self.assertFalse(res_mem['isError'])

        res_stats = mcp_server.call_tool('reading_stats', {'days': 'not-a-number'}, **self.kwargs)
        self.assertFalse(res_stats['isError'])
        stats_data = json.loads(res_stats['content'][0]['text'])
        self.assertEqual(len(stats_data['daily']), 30)

        res_stats_huge = mcp_server.call_tool('reading_stats', {'days': 99999}, **self.kwargs)
        self.assertFalse(res_stats_huge['isError'])
        self.assertEqual(len(json.loads(res_stats_huge['content'][0]['text'])['daily']), 365)

    def test_memory_notebook_device_and_traversal_guard(self):
        res_add = mcp_server.call_tool('memory_add', {
            'scope': 'dudas',
            'content': '¿Por qué funciona el descenso de gradiente?',
            'device_id': 'kindle',
        }, **self.kwargs)
        self.assertFalse(res_add['isError'])

        res_search = mcp_server.call_tool('memory_search', {'query': 'descenso gradiente'}, **self.kwargs)
        data = json.loads(res_search['content'][0]['text'])
        self.assertEqual(len(data['results']), 1)

        res_nb = mcp_server.call_tool('read_notebook', {'name': 'prueba.md'}, **self.kwargs)
        self.assertIn('Idea clave', res_nb['content'][0]['text'])

        res_bad = mcp_server.call_tool('read_notebook', {'name': '../etc/passwd'}, **self.kwargs)
        self.assertTrue(res_bad['isError'])

        res_send = mcp_server.call_tool('send_to_device', {'device_id': 'tablet', 'book_id': 'demo', 'title': 'Demo'}, **self.kwargs)
        self.assertFalse(res_send['isError'])
        res_devs = mcp_server.call_tool('list_devices', {}, **self.kwargs)
        self.assertIn('tablet', res_devs['content'][0]['text'])


if __name__ == '__main__':
    unittest.main()
