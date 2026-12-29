#!/usr/bin/env python3
"""Built-in Lumbre MCP server (pure Python stdlib, JSON-RPC 2.0 over stdio).

Run directly:
    ./lector --mcp
    python3 mcp_server.py
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import quote, unquote

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import annotations as annotation_store  # noqa: E402
import db as db_mod  # noqa: E402
import memory as memory_mod  # noqa: E402
import notebooks as notebooks_mod  # noqa: E402
import opds as opds_mod  # noqa: E402
import shelf  # noqa: E402
import stats as stats_mod  # noqa: E402

PROTOCOL_VERSION = '2024-11-05'
SERVER_INFO = {'name': 'lumbre', 'version': '0.2.0'}

TOOLS: list[dict[str, Any]] = [
    {
        'name': 'lumbre_status',
        'description': 'Return Lumbre library, notebook, memory, and device counts.',
        'inputSchema': {'type': 'object', 'properties': {}, 'additionalProperties': False},
    },
    {
        'name': 'list_books',
        'description': 'List books indexed in Lumbre SQLite catalog and on disk under LECTOR_LIBRARY.',
        'inputSchema': {'type': 'object', 'properties': {}, 'additionalProperties': False},
    },
    {
        'name': 'search_books',
        'description': 'Case-insensitive substring search across catalog titles and library paths.',
        'inputSchema': {
            'type': 'object',
            'properties': {'query': {'type': 'string'}},
            'required': ['query'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'search_text',
        'description': 'Full-text FTS5 search across indexed book fragments.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'query': {'type': 'string'},
                'book_id': {'type': 'string'},
                'limit': {'type': 'integer'},
            },
            'required': ['query'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'get_annotations',
        'description': 'List highlights, notes, and bookmarks for a book.',
        'inputSchema': {
            'type': 'object',
            'properties': {'book_id': {'type': 'string'}},
            'required': ['book_id'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'add_annotation',
        'description': 'Create a persistent annotation (highlight, note, or bookmark) for a book.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'book_id': {'type': 'string'},
                'fragment_idx': {'type': 'integer', 'minimum': 0},
                'page': {'type': 'integer', 'minimum': 1},
                'quote': {'type': 'string'},
                'note': {'type': 'string'},
                'color': {'type': 'string', 'enum': ['yellow', 'cyan', 'pink', 'green', 'orange']},
                'source': {'type': 'string', 'enum': ['user', 'agent', 'bookmark']},
            },
            'required': ['book_id', 'quote'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'list_notebooks',
        'description': 'List Markdown (.md) reading notebooks under LECTOR_NOTEBOOKS.',
        'inputSchema': {'type': 'object', 'properties': {}, 'additionalProperties': False},
    },
    {
        'name': 'read_notebook',
        'description': 'Read a Markdown (.md) notebook by filename (blocks path traversal).',
        'inputSchema': {
            'type': 'object',
            'properties': {'name': {'type': 'string'}},
            'required': ['name'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'memory_search',
        'description': 'Search the agent persistent SSOT memory via SQLite FTS5 (<1ms).',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'query': {'type': 'string'},
                'book_slug': {'type': 'string'},
                'limit': {'type': 'integer'},
            },
            'required': ['query'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'memory_add',
        'description': 'Apply an idempotent memory delta to Lumbre SSOT (perfil, dudas, conexiones, libro).',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'scope': {'type': 'string', 'enum': ['perfil', 'dudas', 'conexiones', 'libro']},
                'content': {'type': 'string'},
                'book_slug': {'type': 'string'},
                'title': {'type': 'string'},
                'tags': {'type': 'string'},
                'op': {'type': 'string', 'enum': ['upsert', 'append', 'resolve']},
                'device_id': {'type': 'string'},
            },
            'required': ['scope', 'content'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'reading_stats',
        'description': 'Return unified multi-device reading statistics (streak, daily time, progress).',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'days': {'type': 'integer'},
                'device': {'type': 'string'},
            },
            'additionalProperties': False,
        },
    },
    {
        'name': 'get_reading_state',
        'description': 'Get synchronized reading states (position, page, percent) filtered by book_id and/or device_id.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'book_id': {'type': 'string'},
                'device_id': {'type': 'string'},
            },
            'additionalProperties': False,
        },
    },
    {
        'name': 'list_devices',
        'description': 'List registered Lumbre devices and their sync status.',
        'inputSchema': {'type': 'object', 'properties': {}, 'additionalProperties': False},
    },
    {
        'name': 'send_to_device',
        'description': 'Enqueue a book for native sync delivery to a target device (tablet, kindle, etc.).',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'device_id': {'type': 'string'},
                'book_id': {'type': 'string'},
                'title': {'type': 'string'},
            },
            'required': ['device_id', 'book_id'],
            'additionalProperties': False,
        },
    },
]


_INITIALIZED_DBS: set[str] = set()


def _clamp_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        num = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, num))


def _ensure_db(db_path: Path) -> None:
    resolved = str(db_path.resolve())
    if resolved in _INITIALIZED_DBS and db_path.exists():
        return
    db_mod.initialize(db_path)
    _INITIALIZED_DBS.add(resolved)


def _validate_book_id(book_id: str) -> str:
    if (
        not isinstance(book_id, str)
        or not book_id.strip()
        or '\x00' in book_id
        or '/' in book_id
        or '\\' in book_id
        or '..' in book_id
        or len(book_id) > 256
    ):
        raise ValueError('Identificador de libro inválido.')
    return book_id.strip()


def _tool_result(payload: Any, is_error: bool = False) -> dict[str, Any]:
    text = json.dumps(payload, ensure_ascii=False, indent=2) if not isinstance(payload, str) else payload
    return {
        'content': [{'type': 'text', 'text': text}],
        'isError': is_error,
    }


def _resolve_dirs(
    data_dir: Path | str | None = None,
    library_dir: Path | str | None = None,
    memory_dir: Path | str | None = None,
    notebooks_dir: Path | str | None = None,
) -> tuple[Path, Path, Path, Path, Path]:
    data = Path(data_dir or os.environ.get('LECTOR_DATA', Path.home() / '.local/share/lector-omarchy')).expanduser().resolve()
    lib = Path(library_dir).expanduser().resolve() if library_dir else shelf.root(data)
    mem = Path(memory_dir).expanduser().resolve() if memory_dir else memory_mod.memory_root(data, lib)
    nbs = Path(notebooks_dir).expanduser().resolve() if notebooks_dir else notebooks_mod.notebooks_root(data, lib)
    db_path = data / 'library.sqlite3'
    return data, lib, mem, nbs, db_path


def _catalog_rows(conn: Any) -> list[dict[str, Any]]:
    rows = conn.execute('SELECT book FROM books ORDER BY rowid DESC').fetchall()
    out = []
    for (val,) in rows:
        try:
            b = json.loads(val)
            out.append({'id': b.get('id', ''), 'title': b.get('title', ''), 'kind': b.get('kind', '')})
        except (TypeError, ValueError):
            continue
    return out


def call_tool(
    name: str,
    arguments: Mapping[str, Any] | None = None,
    *,
    data_dir: Path | str | None = None,
    library_dir: Path | str | None = None,
    memory_dir: Path | str | None = None,
    notebooks_dir: Path | str | None = None,
) -> dict[str, Any]:
    args = dict(arguments or {})
    data, lib, mem, nbs, db_path = _resolve_dirs(data_dir, library_dir, memory_dir, notebooks_dir)
    try:
        _ensure_db(db_path)
        with db_mod.connection(db_path) as conn:
            if name == 'lumbre_status':
                return _tool_result({
                    'library_dir': str(lib),
                    'memory_dir': str(mem),
                    'notebooks_dir': str(nbs),
                    'books_catalog': len(_catalog_rows(conn)),
                    'books_disk': len(opds_mod.list_library_books(lib)),
                    'notebooks': len(notebooks_mod.list_notebooks(nbs)),
                    'memory_entries': conn.execute('SELECT COUNT(*) FROM memory_entries').fetchone()[0],
                    'devices': len(stats_mod.list_devices(conn)),
                })
            if name == 'list_books':
                return _tool_result({
                    'catalog': _catalog_rows(conn),
                    'files': opds_mod.list_library_books(lib),
                })
            if name == 'search_books':
                q = str(args.get('query') or '').strip().lower()
                if not q:
                    return _tool_result({'error': '`query` es requerido.'}, is_error=True)
                cat = [b for b in _catalog_rows(conn) if q in b['title'].lower() or q in b['id'].lower()]
                files = opds_mod.list_library_books(lib, query=q)
                return _tool_result({'query': q, 'catalog': cat, 'files': files})
            if name == 'search_text':
                q = str(args.get('query') or '').strip()
                bid = str(args.get('book_id') or '').strip() or None
                limit = _clamp_int(args.get('limit'), 25, 1, 200)
                return _tool_result({'query': q, 'results': db_mod.search_fts(conn, q, book_id=bid, limit=limit)})
            if name == 'get_annotations':
                bid = str(args.get('book_id') or '').strip()
                if not bid:
                    return _tool_result({'error': '`book_id` es requerido.'}, is_error=True)
                return _tool_result({'book_id': bid, 'annotations': annotation_store.list_annotations(conn, bid)})
            if name == 'add_annotation':
                bid = str(args.get('book_id') or '').strip()
                if not bid:
                    return _tool_result({'error': '`book_id` es requerido.'}, is_error=True)
                raw_frag = args.get('fragment_idx', 0)
                if raw_frag is None:
                    raw_frag = 0
                if type(raw_frag) is not int or raw_frag < 0:
                    return _tool_result({'error': '`fragment_idx` debe ser un entero >= 0.'}, is_error=True)
                raw_page = args.get('page')
                if raw_page is not None and (type(raw_page) is not int or raw_page < 1):
                    return _tool_result({'error': '`page` debe ser un entero >= 1.'}, is_error=True)
                quote_text = args.get('quote')
                if not isinstance(quote_text, str):
                    return _tool_result({'error': '`quote` debe ser texto.'}, is_error=True)
                note = str(args.get('note') or '')
                color = str(args.get('color') or 'yellow')
                source = str(args.get('source') or 'agent')
                created = annotation_store.create_annotation(
                    conn,
                    book_id=bid,
                    fragment_idx=raw_frag,
                    page=raw_page,
                    quote=quote_text,
                    note=note,
                    color=color,
                    source=source,
                )
                return _tool_result(created)
            if name == 'list_notebooks':
                return _tool_result({'notebooks': notebooks_mod.list_notebooks(nbs)})
            if name == 'read_notebook':
                nb_name = str(args.get('name') or '').strip()
                content = notebooks_mod.read_notebook(nbs, nb_name)
                return _tool_result({'name': nb_name, 'content': content})
            if name == 'memory_search':
                q = str(args.get('query') or '').strip()
                slug = str(args.get('book_slug') or '').strip() or None
                limit = _clamp_int(args.get('limit'), 8, 1, 100)
                return _tool_result({'query': q, 'results': memory_mod.search_memory(conn, q, book_slug=slug, limit=limit)})
            if name == 'memory_add':
                res = memory_mod.apply_delta(conn, mem, args)
                return _tool_result(res)
            if name == 'reading_stats':
                days = _clamp_int(args.get('days'), 30, 1, 365)
                dev = str(args.get('device') or '').strip() or None
                return _tool_result(stats_mod.get_stats_summary(conn, days=days, device=dev))
            if name == 'get_reading_state':
                bid = str(args.get('book_id') or '').strip() or None
                dev_id = str(args.get('device_id') or '').strip() or None
                return _tool_result({'states': stats_mod.get_reading_states(conn, book_id=bid, device_id=dev_id)})
            if name == 'list_devices':
                return _tool_result({'devices': stats_mod.list_devices(conn)})
            if name == 'send_to_device':
                dev_id = str(args.get('device_id') or '').strip()
                bid = str(args.get('book_id') or '').strip()
                title = str(args.get('title') or bid).strip()
                if not dev_id or not bid:
                    return _tool_result({'error': '`device_id` y `book_id` son requeridos.'}, is_error=True)
                item = stats_mod.enqueue_book_for_device(conn, dev_id, bid, title, transport='native')
                return _tool_result(item)
            return _tool_result({'error': f'Herramienta desconocida: {name}'}, is_error=True)
    except Exception as exc:
        return _tool_result({'error': str(exc)}, is_error=True)


def list_resources(
    *,
    data_dir: Path | str | None = None,
    library_dir: Path | str | None = None,
    memory_dir: Path | str | None = None,
    notebooks_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    _data, _lib, _mem, nbs, db_path = _resolve_dirs(data_dir, library_dir, memory_dir, notebooks_dir)
    resources: list[dict[str, Any]] = [
        {
            'uri': 'lumbre://catalog',
            'name': 'Catálogo de libros',
            'description': 'Libros indexados en SQLite y archivos en disco bajo LECTOR_LIBRARY.',
            'mimeType': 'application/json',
        }
    ]
    for nb in notebooks_mod.list_notebooks(nbs):
        nb_name = nb['name']
        resources.append({
            'uri': f'lumbre://notebooks/{quote(nb_name, safe="")}',
            'name': nb_name,
            'description': f'Notebook Markdown ({nb["size"]} bytes).',
            'mimeType': 'text/markdown',
        })
    _ensure_db(db_path)
    with db_mod.connection(db_path) as conn:
        for book in _catalog_rows(conn):
            bid = book.get('id', '')
            if not bid:
                continue
            title = book.get('title') or bid
            resources.append({
                'uri': f'lumbre://annotations/{quote(bid, safe="")}',
                'name': f'Anotaciones: {title}',
                'description': 'Resaltados, notas y marcadores del libro.',
                'mimeType': 'application/json',
            })
    return resources


def read_resource(
    uri: str,
    *,
    data_dir: Path | str | None = None,
    library_dir: Path | str | None = None,
    memory_dir: Path | str | None = None,
    notebooks_dir: Path | str | None = None,
) -> dict[str, Any]:
    if not isinstance(uri, str) or not uri.startswith('lumbre://'):
        raise ValueError('URI de recurso inválida.')
    _data, lib, _mem, nbs, db_path = _resolve_dirs(data_dir, library_dir, memory_dir, notebooks_dir)
    if uri == 'lumbre://catalog':
        _ensure_db(db_path)
        with db_mod.connection(db_path) as conn:
            payload = {
                'catalog': _catalog_rows(conn),
                'files': opds_mod.list_library_books(lib),
            }
        return {
            'contents': [{
                'uri': uri,
                'mimeType': 'application/json',
                'text': json.dumps(payload, ensure_ascii=False, indent=2),
            }]
        }
    if uri.startswith('lumbre://notebooks/'):
        raw_name = uri[len('lumbre://notebooks/'):]
        nb_name = unquote(raw_name)
        if '\x00' in nb_name or '?' in nb_name or '#' in nb_name:
            raise ValueError('Nombre de notebook inválido.')
        content = notebooks_mod.read_notebook(nbs, nb_name)
        return {
            'contents': [{
                'uri': uri,
                'mimeType': 'text/markdown',
                'text': content,
            }]
        }
    if uri.startswith('lumbre://annotations/'):
        raw_bid = uri[len('lumbre://annotations/'):]
        bid = _validate_book_id(unquote(raw_bid))
        _ensure_db(db_path)
        with db_mod.connection(db_path) as conn:
            payload = {
                'book_id': bid,
                'annotations': annotation_store.list_annotations(conn, bid),
            }
        return {
            'contents': [{
                'uri': uri,
                'mimeType': 'application/json',
                'text': json.dumps(payload, ensure_ascii=False, indent=2),
            }]
        }
    raise LookupError(f'Recurso no encontrado: {uri}')


def handle_message(
    message: Mapping[str, Any],
    *,
    data_dir: Path | str | None = None,
    library_dir: Path | str | None = None,
    memory_dir: Path | str | None = None,
    notebooks_dir: Path | str | None = None,
) -> dict[str, Any] | None:
    msg_id = message.get('id')
    method = message.get('method')
    params = message.get('params') or {}
    is_notification = 'id' not in message

    if method == 'notifications/initialized' or is_notification:
        return None
    if method == 'ping':
        return {'jsonrpc': '2.0', 'id': msg_id, 'result': {}}
    if method == 'initialize':
        return {
            'jsonrpc': '2.0',
            'id': msg_id,
            'result': {
                'protocolVersion': PROTOCOL_VERSION,
                'capabilities': {'tools': {}, 'resources': {}},
                'serverInfo': SERVER_INFO,
            },
        }
    if method == 'resources/list':
        res_list = list_resources(
            data_dir=data_dir,
            library_dir=library_dir,
            memory_dir=memory_dir,
            notebooks_dir=notebooks_dir,
        )
        return {'jsonrpc': '2.0', 'id': msg_id, 'result': {'resources': res_list}}
    if method == 'resources/read':
        uri = params.get('uri') if isinstance(params, Mapping) else None
        if not isinstance(uri, str) or not uri:
            return {
                'jsonrpc': '2.0',
                'id': msg_id,
                'error': {'code': -32602, 'message': 'Invalid params: `uri` required'},
            }
        try:
            res = read_resource(
                uri,
                data_dir=data_dir,
                library_dir=library_dir,
                memory_dir=memory_dir,
                notebooks_dir=notebooks_dir,
            )
        except ValueError as exc:
            return {'jsonrpc': '2.0', 'id': msg_id, 'error': {'code': -32602, 'message': str(exc)}}
        except (FileNotFoundError, LookupError) as exc:
            return {'jsonrpc': '2.0', 'id': msg_id, 'error': {'code': -32002, 'message': str(exc)}}
        return {'jsonrpc': '2.0', 'id': msg_id, 'result': res}
    if method == 'tools/list':
        return {'jsonrpc': '2.0', 'id': msg_id, 'result': {'tools': TOOLS}}
    if method == 'tools/call':
        tool_name = params.get('name')
        tool_args = params.get('arguments')
        if not isinstance(tool_name, str):
            return {
                'jsonrpc': '2.0',
                'id': msg_id,
                'error': {'code': -32602, 'message': 'Invalid params: `name` required'},
            }
        if tool_args is None:
            tool_args = {}
        if not isinstance(tool_args, Mapping):
            return {
                'jsonrpc': '2.0',
                'id': msg_id,
                'error': {'code': -32602, 'message': 'Invalid params: `arguments` must be an object'},
            }
        res = call_tool(
            tool_name,
            tool_args,
            data_dir=data_dir,
            library_dir=library_dir,
            memory_dir=memory_dir,
            notebooks_dir=notebooks_dir,
        )
        return {'jsonrpc': '2.0', 'id': msg_id, 'result': res}
    return {
        'jsonrpc': '2.0',
        'id': msg_id,
        'error': {'code': -32601, 'message': f'Method not found: {method}'},
    }


def main() -> None:
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError as exc:
            err = {'jsonrpc': '2.0', 'id': None, 'error': {'code': -32700, 'message': f'Parse error: {exc}'}}
            sys.stdout.write(json.dumps(err, ensure_ascii=False) + '\n')
            sys.stdout.flush()
            continue
        if not isinstance(message, Mapping):
            err = {'jsonrpc': '2.0', 'id': None, 'error': {'code': -32600, 'message': 'Invalid Request'}}
            sys.stdout.write(json.dumps(err, ensure_ascii=False) + '\n')
            sys.stdout.flush()
            continue
        resp = handle_message(message)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + '\n')
            sys.stdout.flush()


if __name__ == '__main__':
    main()
