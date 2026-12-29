"""Tests for built-in Lumbre MCP server (`mcp_server.py`)."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import db as db_mod
import mcp_server
import notebooks as notebooks_mod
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
        self.assertEqual(init['result']['serverInfo']['version'], '0.3.0')
        self.assertIn('resources', init['result']['capabilities'])

        listed = mcp_server.handle_message({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'}, **self.kwargs)
        tools_by_name = {t['name']: t for t in listed['result']['tools']}
        names = set(tools_by_name)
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
            'update_annotation',
            'delete_annotation',
            'export_study_pack',
        ):
            self.assertIn(expected, names)
            self.assertIs(tools_by_name[expected]['inputSchema'].get('additionalProperties'), False)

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

    def test_annotation_crud_validation_and_notebook_sync(self):
        db_path = self.data / 'library.sqlite3'
        db_mod.initialize(db_path)
        with db_mod.connection(db_path) as conn:
            conn.execute(
                'INSERT INTO books (id, book, position) VALUES (?, ?, ?)',
                ('book-crud', json.dumps({'id': 'book-crud', 'title': 'Libro Demo', 'kind': 'epub'}), 42),
            )

        # Invalid book_id rejected on add/update/delete
        for bad_bid in ('', '../secret', 'a/b', 'a\\b', 'bad\x00id'):
            bad_add = mcp_server.call_tool(
                'add_annotation',
                {'book_id': bad_bid, 'quote': 'Cita'},
                **self.kwargs,
            )
            self.assertTrue(bad_add['isError'], msg=bad_bid)
            bad_upd = mcp_server.call_tool(
                'update_annotation',
                {'book_id': bad_bid, 'annotation_id': 'abc', 'note': 'x'},
                **self.kwargs,
            )
            self.assertTrue(bad_upd['isError'], msg=bad_bid)
            bad_del = mcp_server.call_tool(
                'delete_annotation',
                {'book_id': bad_bid, 'annotation_id': 'abc'},
                **self.kwargs,
            )
            self.assertTrue(bad_del['isError'], msg=bad_bid)

        real_sync = notebooks_mod.sync_annotations_to_notebook
        with mock.patch.object(notebooks_mod, 'sync_annotations_to_notebook', wraps=real_sync) as spy:
            add_res = mcp_server.call_tool(
                'add_annotation',
                {
                    'book_id': 'book-crud',
                    'fragment_idx': 1,
                    'page': 10,
                    'quote': 'Primera cita',
                    'note': 'Nota inicial',
                    'color': 'yellow',
                },
                **self.kwargs,
            )
            self.assertFalse(add_res['isError'])
            created = json.loads(add_res['content'][0]['text'])
            ann_id = created['id']
            self.assertEqual(created['notebook_sync']['name'], 'libro-demo.md')
            self.assertEqual(created['notebook_sync']['status'], 'added')

            nb_path = self.nbs / 'libro-demo.md'
            self.assertTrue(nb_path.is_file())
            self.assertIn('Primera cita', nb_path.read_text(encoding='utf-8'))

            upd_res = mcp_server.call_tool(
                'update_annotation',
                {
                    'book_id': 'book-crud',
                    'annotation_id': ann_id,
                    'note': 'Nota actualizada',
                    'color': 'green',
                    'quote': 'Cita editada',
                },
                **self.kwargs,
            )
            self.assertFalse(upd_res['isError'])
            updated = json.loads(upd_res['content'][0]['text'])
            self.assertEqual(updated['note'], 'Nota actualizada')
            self.assertEqual(updated['color'], 'green')
            self.assertEqual(updated['quote'], 'Cita editada')
            self.assertEqual(updated['notebook_sync']['name'], 'libro-demo.md')
            self.assertIn('Nota actualizada', nb_path.read_text(encoding='utf-8'))

            # Invalid color and missing annotation return errors without syncing
            call_count_before = spy.call_count
            bad_color = mcp_server.call_tool(
                'update_annotation',
                {'book_id': 'book-crud', 'annotation_id': ann_id, 'color': 'purple'},
                **self.kwargs,
            )
            self.assertTrue(bad_color['isError'])
            missing_upd = mcp_server.call_tool(
                'update_annotation',
                {'book_id': 'book-crud', 'annotation_id': 'no-such-id', 'note': 'x'},
                **self.kwargs,
            )
            self.assertTrue(missing_upd['isError'])
            missing_del = mcp_server.call_tool(
                'delete_annotation',
                {'book_id': 'book-crud', 'annotation_id': 'no-such-id'},
                **self.kwargs,
            )
            self.assertTrue(missing_del['isError'])
            self.assertEqual(spy.call_count, call_count_before)

            del_res = mcp_server.call_tool(
                'delete_annotation',
                {'book_id': 'book-crud', 'annotation_id': ann_id},
                **self.kwargs,
            )
            self.assertFalse(del_res['isError'])
            deleted = json.loads(del_res['content'][0]['text'])
            self.assertTrue(deleted['deleted'])
            self.assertEqual(deleted['notebook_sync']['name'], 'libro-demo.md')

            self.assertEqual(spy.call_count, 3)
            self.assertEqual(spy.call_args_list[0].args[1], 'Libro Demo')
            self.assertEqual(len(spy.call_args_list[0].args[2]), 1)
            self.assertEqual(spy.call_args_list[1].args[1], 'Libro Demo')
            self.assertEqual(spy.call_args_list[1].args[2][0]['quote'], 'Cita editada')
            self.assertEqual(spy.call_args_list[2].args[1], 'Libro Demo')
            self.assertEqual(spy.call_args_list[2].args[2], [])

        # Confirm removed from DB
        get_res = mcp_server.call_tool('get_annotations', {'book_id': 'book-crud'}, **self.kwargs)
        self.assertEqual(json.loads(get_res['content'][0]['text'])['annotations'], [])

    def test_export_study_pack_and_notebook_safety(self):
        db_path = self.data / 'library.sqlite3'
        db_mod.initialize(db_path)
        with db_mod.connection(db_path) as conn:
            conn.execute(
                'INSERT INTO books (id, book, position, source) VALUES (?, ?, ?, ?)',
                (
                    'book-sp',
                    json.dumps({'id': 'book-sp', 'title': 'Redes Neuronales', 'author': 'A. Turing', 'kind': 'pdf', 'pages': 120}),
                    55,
                    'local',
                ),
            )
            stats_mod.sync_reading_state(conn, 'book-sp', 'kindle', position=55, page=42, percent=35.0)

        mcp_server.call_tool(
            'memory_add',
            {
                'scope': 'libro',
                'book_slug': 'redes-neuronales',
                'title': 'Backpropagation',
                'tags': 'ml gradiente',
                'content': 'La regla de la cadena permite propagar gradientes.',
            },
            **self.kwargs,
        )
        mcp_server.call_tool(
            'add_annotation',
            {'book_id': 'book-sp', 'fragment_idx': 2, 'page': 12, 'quote': 'Cita destacada', 'note': 'Clave', 'color': 'cyan'},
            **self.kwargs,
        )
        mcp_server.call_tool(
            'add_annotation',
            {'book_id': 'book-sp', 'fragment_idx': 5, 'page': 42, 'quote': 'Marcador cap 3', 'source': 'bookmark'},
            **self.kwargs,
        )

        res = mcp_server.call_tool('export_study_pack', {'book_id': 'book-sp'}, **self.kwargs)
        self.assertFalse(res['isError'])
        data = json.loads(res['content'][0]['text'])
        self.assertNotIn('notebook', data)
        self.assertEqual(data['book_slug'], 'redes-neuronales')
        self.assertEqual(data['annotations_count'], 2)
        self.assertEqual(data['memory_count'], 1)
        self.assertEqual(data['reading_states_count'], 1)
        md = data['markdown']
        self.assertTrue(md.startswith('---\n'))
        self.assertIn('title: "Redes Neuronales"', md)
        self.assertIn('author: "A. Turing"', md)
        self.assertIn('book_slug: redes-neuronales', md)
        self.assertIn('tags: [lumbre, lectura, study-pack]', md)
        self.assertIn('kindle', md)
        self.assertIn('35.0%', md)
        self.assertIn('Backpropagation', md)
        self.assertIn('regla de la cadena', md)
        self.assertIn('## Marcadores', md)
        self.assertIn('Marcador cap 3', md)
        self.assertIn('### Página 12', md)
        self.assertIn('> Cita destacada', md)
        self.assertIn('**Nota:** Clave', md)

        # Write to notebook atomically
        res_write = mcp_server.call_tool(
            'export_study_pack',
            {'book_id': 'book-sp', 'write_to_notebook': True},
            **self.kwargs,
        )
        self.assertFalse(res_write['isError'])
        write_data = json.loads(res_write['content'][0]['text'])
        nb_info = write_data['notebook']
        self.assertEqual(nb_info['name'], 'redes-neuronales.md')
        nb_target = Path(nb_info['path'])
        self.assertEqual(nb_target.resolve().parent, self.nbs.resolve())
        self.assertTrue(nb_target.is_file())
        nb_text = nb_target.read_text(encoding='utf-8')
        self.assertIn('regla de la cadena', nb_text)
        self.assertIn('Cita destacada', nb_text)

        # Traversal title is sanitized inside notebooks dir
        with db_mod.connection(db_path) as conn:
            conn.execute(
                'INSERT INTO books (id, book, position) VALUES (?, ?, ?)',
                ('evil-book', json.dumps({'id': 'evil-book', 'title': '../../etc/passwd', 'kind': 'txt'}), 0),
            )
        evil_res = mcp_server.call_tool(
            'export_study_pack',
            {'book_id': 'evil-book', 'write_to_notebook': True},
            **self.kwargs,
        )
        self.assertFalse(evil_res['isError'])
        evil_nb = Path(json.loads(evil_res['content'][0]['text'])['notebook']['path']).resolve()
        self.assertEqual(evil_nb.parent, self.nbs.resolve())

        # Symlink escaping notebooks dir is blocked
        outside = self.root / 'outside.md'
        outside.write_text('secret', encoding='utf-8')
        with db_mod.connection(db_path) as conn:
            conn.execute(
                'INSERT INTO books (id, book, position) VALUES (?, ?, ?)',
                ('sym-book', json.dumps({'id': 'sym-book', 'title': 'Escape Sym', 'kind': 'txt'}), 0),
            )
        (self.nbs / 'escape-sym.md').symlink_to(outside)
        sym_res = mcp_server.call_tool(
            'export_study_pack',
            {'book_id': 'sym-book', 'write_to_notebook': True},
            **self.kwargs,
        )
        self.assertTrue(sym_res['isError'])

        # Bad args
        self.assertTrue(
            mcp_server.call_tool('export_study_pack', {'book_id': '../bad'}, **self.kwargs)['isError']
        )
        self.assertTrue(
            mcp_server.call_tool('export_study_pack', {'book_id': 'book-sp', 'write_to_notebook': 'yes'}, **self.kwargs)['isError']
        )

    def test_memory_resources_list_read_and_guards(self):
        # Singletons are listed even before files exist; reading missing returns -32002
        initial_list = mcp_server.handle_message({'jsonrpc': '2.0', 'id': 1, 'method': 'resources/list'}, **self.kwargs)
        initial_uris = {r['uri'] for r in initial_list['result']['resources']}
        self.assertIn('lumbre://memory/perfil', initial_uris)
        self.assertIn('lumbre://memory/dudas', initial_uris)
        self.assertIn('lumbre://memory/conexiones', initial_uris)

        missing_perfil = mcp_server.handle_message(
            {'jsonrpc': '2.0', 'id': 2, 'method': 'resources/read', 'params': {'uri': 'lumbre://memory/perfil'}},
            **self.kwargs,
        )
        self.assertEqual(missing_perfil['error']['code'], -32002)

        # Populate all 4 scopes
        mcp_server.call_tool('memory_add', {'scope': 'perfil', 'content': 'Prefiere ejemplos concretos.'}, **self.kwargs)
        mcp_server.call_tool('memory_add', {'scope': 'dudas', 'content': '¿Qué es la entropía cruzada?'}, **self.kwargs)
        mcp_server.call_tool('memory_add', {'scope': 'conexiones', 'content': 'Bayes y compresión.'}, **self.kwargs)
        mcp_server.call_tool(
            'memory_add',
            {'scope': 'libro', 'book_slug': 'mi-libro', 'content': 'Idea central del capítulo 1.'},
            **self.kwargs,
        )

        listed = mcp_server.handle_message({'jsonrpc': '2.0', 'id': 3, 'method': 'resources/list'}, **self.kwargs)
        uris = {r['uri'] for r in listed['result']['resources']}
        for expected_uri in (
            'lumbre://memory/perfil',
            'lumbre://memory/dudas',
            'lumbre://memory/conexiones',
            'lumbre://memory/libro/mi-libro',
        ):
            self.assertIn(expected_uri, uris)

        for uri, needle in (
            ('lumbre://memory/perfil', 'ejemplos concretos'),
            ('lumbre://memory/dudas', 'entropía cruzada'),
            ('lumbre://memory/conexiones', 'compresión'),
            ('lumbre://memory/libro/mi-libro', 'capítulo 1'),
        ):
            resp = mcp_server.handle_message(
                {'jsonrpc': '2.0', 'id': 4, 'method': 'resources/read', 'params': {'uri': uri}},
                **self.kwargs,
            )
            item = resp['result']['contents'][0]
            self.assertEqual(item['mimeType'], 'text/markdown')
            self.assertIn(needle, item['text'])

        # Missing resources return -32002
        for missing_uri in (
            'lumbre://memory/libro/no-existe',
            'lumbre://memory/desconocido',
        ):
            err = mcp_server.handle_message(
                {'jsonrpc': '2.0', 'id': 5, 'method': 'resources/read', 'params': {'uri': missing_uri}},
                **self.kwargs,
            )
            self.assertEqual(err['error']['code'], -32002, msg=missing_uri)

        # Symlink escaping memory/libros returns -32602
        outside = self.root / 'secret.md'
        outside.write_text('top secret', encoding='utf-8')
        (self.mem / 'libros' / 'escape.md').symlink_to(outside)

        # Invalid URIs and traversal attempts return -32602
        for bad_uri in (
            'lumbre://memory/',
            'lumbre://memory/libro',
            'lumbre://memory/libro/',
            'lumbre://memory/../etc/passwd',
            'lumbre://memory/%2e%2e%2fetc%2fpasswd',
            'lumbre://memory/libro/../perfil',
            'lumbre://memory/libro/%2e%2e%2fperfil',
            'lumbre://memory/libro/a/b',
            'lumbre://memory/libro/foo%252e%252e',
            'lumbre://memory/libro/.hidden',
            'lumbre://memory/libro/mi-libro?x=1',
            'lumbre://memory/libro/mi-libro#frag',
            'lumbre://memory/libro/mi-libro%00.md',
            'lumbre://memory/libro/escape',
        ):
            err = mcp_server.handle_message(
                {'jsonrpc': '2.0', 'id': 6, 'method': 'resources/read', 'params': {'uri': bad_uri}},
                **self.kwargs,
            )
            self.assertEqual(err['error']['code'], -32602, msg=bad_uri)


if __name__ == '__main__':
    unittest.main()
