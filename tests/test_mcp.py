"""Tests for built-in Lumbre MCP server (`mcp_server.py`)."""
import json
import tempfile
import unittest
from pathlib import Path

import db as db_mod
import mcp_server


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

        listed = mcp_server.handle_message({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'}, **self.kwargs)
        names = {t['name'] for t in listed['result']['tools']}
        for expected in ('lumbre_status', 'memory_add', 'memory_search', 'list_notebooks', 'read_notebook', 'send_to_device', 'reading_stats'):
            self.assertIn(expected, names)

        # Notification produces no response
        notif = mcp_server.handle_message({'jsonrpc': '2.0', 'method': 'notifications/initialized'}, **self.kwargs)
        self.assertIsNone(notif)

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
