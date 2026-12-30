#!/usr/bin/env python3
"""Built-in Lumbre MCP server (pure Python stdlib, JSON-RPC 2.0 over stdio).

Run directly:
    ./lux-server --mcp
    python3 mcp_server.py
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import quote, unquote

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import annotations as annotation_store  # noqa: E402
import books as books_mod  # noqa: E402
import db as db_mod  # noqa: E402
import memory as memory_mod  # noqa: E402
import notebooks as notebooks_mod  # noqa: E402
import opds as opds_mod  # noqa: E402
import shelf  # noqa: E402
import stats as stats_mod  # noqa: E402

PROTOCOL_VERSION = '2024-11-05'
SERVER_INFO = {'name': 'lumbre', 'version': '0.3.0'}

_SAFE_SLUG_RE = re.compile(r'^[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}$')
_MEMORY_SINGLETONS: dict[str, tuple[str, str, str]] = {
    'perfil': ('perfil.md', 'Memoria: perfil del lector', 'Preferencias, estilo y contexto global del lector.'),
    'dudas': ('dudas.md', 'Memoria: dudas abiertas', 'Conceptos y preguntas abiertas o resueltas.'),
    'conexiones': ('conexiones.md', 'Memoria: conexiones', 'Conexiones e ideas entre libros.'),
}
_VALID_ANNOTATION_COLORS = frozenset({'yellow', 'cyan', 'pink', 'green', 'orange'})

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
        'name': 'update_annotation',
        'description': 'Update note, color, and/or quote of an existing annotation and sync the book notebook.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'book_id': {'type': 'string'},
                'annotation_id': {'type': 'string'},
                'note': {'type': 'string'},
                'color': {'type': 'string', 'enum': ['yellow', 'cyan', 'pink', 'green', 'orange']},
                'quote': {'type': 'string'},
            },
            'required': ['book_id', 'annotation_id'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'delete_annotation',
        'description': 'Delete an annotation by id for a book and sync the book notebook.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'book_id': {'type': 'string'},
                'annotation_id': {'type': 'string'},
            },
            'required': ['book_id', 'annotation_id'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'export_study_pack',
        'description': (
            'Export an Obsidian-ready YAML-frontmatter Markdown study pack combining book metadata, '
            'reading progress, SSOT memory entries, and grouped annotations/bookmarks.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'book_id': {'type': 'string'},
                'write_to_notebook': {'type': 'boolean'},
            },
            'required': ['book_id'],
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
    {
        'name': 'read_pages',
        'description': 'Read text from a page or section range of a book (max 10 entries, 24000 chars).',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'book_id': {'type': 'string'},
                'from_page': {'type': 'integer', 'minimum': 1, 'default': 1},
                'to_page': {'type': 'integer', 'minimum': 1},
            },
            'required': ['book_id'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'get_toc',
        'description': 'Return the table of contents / chapter outline for a book.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'book_id': {'type': 'string'},
            },
            'required': ['book_id'],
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


def _validate_book_id(book_id: Any) -> str:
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


def _validate_annotation_id(annotation_id: Any) -> str:
    if (
        not isinstance(annotation_id, str)
        or not annotation_id.strip()
        or '\x00' in annotation_id
        or len(annotation_id) > 128
    ):
        raise ValueError('Identificador de anotación inválido.')
    return annotation_id.strip()


def _validate_memory_slug(slug: Any) -> str:
    if (
        not isinstance(slug, str)
        or not slug
        or '\x00' in slug
        or '?' in slug
        or '#' in slug
        or '/' in slug
        or '\\' in slug
        or '..' in slug
        or not _SAFE_SLUG_RE.match(slug)
    ):
        raise ValueError('Slug de memoria inválido.')
    return slug


def _yaml_quote(value: str) -> str:
    cleaned = re.sub(r'[\x00-\x1f\x7f]+', ' ', str(value or '')).strip()
    cleaned = cleaned.replace('\\', '\\\\').replace('"', '\\"')
    return f'"{cleaned}"'


def _book_record(conn: Any, book_id: str) -> dict[str, Any] | None:
    row = conn.execute('SELECT book, position, source FROM books WHERE id = ?', (book_id,)).fetchone()
    if row is None:
        return None
    meta: dict[str, Any] = {}
    if row[0]:
        try:
            parsed = json.loads(row[0])
            if isinstance(parsed, dict):
                meta = parsed
        except (TypeError, ValueError):
            meta = {}
    pages_val = meta.get('pages') or meta.get('page_count') or 0
    try:
        pages_int = int(pages_val)
    except (TypeError, ValueError):
        pages_int = 0
    return {
        'id': book_id,
        'title': str(meta.get('title') or '').strip(),
        'kind': str(meta.get('kind') or '').strip(),
        'author': str(meta.get('author') or meta.get('authors') or '').strip(),
        'pages': max(0, pages_int),
        'position': row[1] if row[1] is not None else 0,
        'source': str(row[2] or '').strip(),
    }


def _sync_book_notebook(conn: Any, nbs: Path, book_id: str) -> dict[str, str] | None:
    record = _book_record(conn, book_id)
    if not record or not record['title']:
        return None
    anns = annotation_store.list_annotations(conn, book_id)
    return notebooks_mod.sync_annotations_to_notebook(nbs, record['title'], anns, book_id=book_id)


def _format_study_pack_markdown(
    *,
    book_id: str,
    title: str,
    book_slug: str,
    book_meta: dict[str, Any] | None,
    reading_states: list[dict[str, Any]],
    memory_entries: list[dict[str, Any]],
    annotations: list[dict[str, Any]],
) -> str:
    from datetime import datetime, timezone

    clean_title = re.sub(r'\s+', ' ', re.sub(r'[\x00-\x1f\x7f]+', ' ', title)).strip() or book_id
    bookmarks = [a for a in annotations if a.get('source') == 'bookmark']
    highlights = [a for a in annotations if a.get('source') != 'bookmark']
    today = datetime.now(timezone.utc).date().isoformat()

    fm = [
        '---',
        f'title: {_yaml_quote(clean_title)}',
        f'book_id: {_yaml_quote(book_id)}',
        f'book_slug: {book_slug}',
    ]
    if book_meta:
        if book_meta.get('author'):
            fm.append(f'author: {_yaml_quote(book_meta["author"])}')
        if book_meta.get('kind'):
            fm.append(f'kind: {_yaml_quote(book_meta["kind"])}')
        if book_meta.get('pages'):
            fm.append(f'pages: {book_meta["pages"]}')
    fm.extend([
        f'exported: {today}',
        f'annotations: {len(highlights)}',
        f'bookmarks: {len(bookmarks)}',
        f'memory_entries: {len(memory_entries)}',
        'tags: [lumbre, lectura, study-pack]',
        '---',
        '',
        f'# {clean_title}',
        '',
    ])

    lines = list(fm)

    # Book metadata summary
    meta_items: list[str] = [f'- **ID:** `{book_id}`', f'- **Slug:** `{book_slug}`']
    if book_meta:
        if book_meta.get('author'):
            meta_items.append(f'- **Autor:** {book_meta["author"]}')
        if book_meta.get('kind'):
            meta_items.append(f'- **Formato:** {book_meta["kind"]}')
        if book_meta.get('pages'):
            meta_items.append(f'- **Páginas:** {book_meta["pages"]}')
        if book_meta.get('source'):
            meta_items.append(f'- **Origen:** `{book_meta["source"]}`')
    lines.append('## Ficha')
    lines.append('')
    lines.extend(meta_items)
    lines.append('')

    # Reading progress
    lines.append('## Progreso de lectura')
    lines.append('')
    if reading_states:
        for st in reading_states:
            dev = st.get('device_id') or 'local'
            page = st.get('page')
            pct = st.get('percent')
            pos = st.get('position')
            upd = st.get('updated_at') or ''
            parts = [f'**{dev}**']
            if page is not None:
                parts.append(f'página {page}')
            if pct is not None:
                parts.append(f'{float(pct):.1f}%')
            if pos is not None:
                parts.append(f'pos `{pos}`')
            if upd:
                parts.append(f'({upd})')
            lines.append('- ' + ' · '.join(parts))
        lines.append('')
    elif book_meta and book_meta.get('position'):
        lines.append(f'- Posición local: `{book_meta["position"]}`')
        lines.append('')
    else:
        lines.append('_Sin progreso registrado._')
        lines.append('')

    # Memory entries
    lines.append('## Memoria del libro')
    lines.append('')
    if memory_entries:
        for entry in memory_entries:
            heading = str(entry.get('title') or '').strip()
            tags = str(entry.get('tags') or '').strip()
            upd = str(entry.get('updated_at') or '').strip()
            content = str(entry.get('content') or '').strip()
            if heading:
                lines.append(f'### {heading}')
                lines.append('')
            if content:
                lines.append(content)
                lines.append('')
            meta_bits = []
            if tags:
                meta_bits.append(tags)
            if upd:
                meta_bits.append(upd)
            if meta_bits:
                lines.append(f'*{" · ".join(meta_bits)}*')
                lines.append('')
    else:
        lines.append('_Sin entradas de memoria para este libro._')
        lines.append('')

    # Bookmarks
    if bookmarks:
        lines.append('## Marcadores')
        lines.append('')
        ordered_bm = sorted(
            bookmarks,
            key=lambda a: (a.get('page') or 0, a.get('fragment_idx', 0), a.get('created_at', '')),
        )
        for item in ordered_bm:
            page = item.get('page')
            frag_idx = item.get('fragment_idx', 0)
            quote_text = (item.get('quote') or '').strip()
            note = (item.get('note') or '').strip()
            prefix = f'Página {page}' if page else 'General'
            lines.append(f'- **{prefix}** (`#{frag_idx}` · #marcador)')
            if quote_text:
                for qline in quote_text.splitlines():
                    lines.append(f'  > {qline}')
            if note:
                lines.append(f'  - **Nota:** {note}')
        lines.append('')

    # Grouped highlights and notes
    lines.append('## Anotaciones')
    lines.append('')
    if not highlights:
        lines.append('_Sin anotaciones todavía._')
        lines.append('')
        return '\n'.join(lines)

    ordered = sorted(
        highlights,
        key=lambda a: (a.get('page') or 0, a.get('fragment_idx', 0), a.get('created_at', '')),
    )
    grouped: dict[int, list[dict[str, Any]]] = {}
    for item in ordered:
        grouped.setdefault(item.get('page') or 0, []).append(item)

    for page_key in sorted(grouped):
        heading = f'### Página {page_key}' if page_key else '### Notas generales'
        lines.append(heading)
        lines.append('')
        for item in grouped[page_key]:
            color = item.get('color', 'yellow')
            tag = annotation_store.COLOR_TAGS.get(color, f'#{color}')
            label = annotation_store.COLOR_LABELS.get(color, color)
            source = item.get('source', 'user')
            frag_idx = item.get('fragment_idx', 0)
            quote_text = (item.get('quote') or '').strip()
            note = (item.get('note') or '').strip()
            meta = f'`#{frag_idx}` · {label} {tag}'
            if source == 'agent':
                meta += ' · #agente'
            if quote_text:
                for qline in quote_text.splitlines():
                    lines.append(f'> {qline}')
                lines.append('')
            if note:
                lines.append(f'**Nota:** {note}')
                lines.append('')
            lines.append(f'*{meta}*')
            lines.append('')

    return '\n'.join(lines)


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
                bid = _validate_book_id(args.get('book_id'))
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
                sync_res = _sync_book_notebook(conn, nbs, bid)
                result = dict(created)
                if sync_res is not None:
                    result['notebook_sync'] = sync_res
                return _tool_result(result)
            if name == 'update_annotation':
                bid = _validate_book_id(args.get('book_id'))
                ann_id = _validate_annotation_id(args.get('annotation_id'))
                note_arg = args.get('note')
                if note_arg is not None and not isinstance(note_arg, str):
                    return _tool_result({'error': '`note` debe ser texto.'}, is_error=True)
                color_arg = args.get('color')
                if color_arg is not None:
                    if not isinstance(color_arg, str) or color_arg not in _VALID_ANNOTATION_COLORS:
                        return _tool_result({'error': '`color` inválido.'}, is_error=True)
                quote_arg = args.get('quote')
                if quote_arg is not None and not isinstance(quote_arg, str):
                    return _tool_result({'error': '`quote` debe ser texto.'}, is_error=True)
                updated = annotation_store.update_annotation(
                    conn,
                    bid,
                    ann_id,
                    note=note_arg,
                    color=color_arg,
                    quote=quote_arg,
                )
                if updated is None:
                    return _tool_result({'error': 'Anotación no encontrada.'}, is_error=True)
                sync_res = _sync_book_notebook(conn, nbs, bid)
                result = dict(updated)
                if sync_res is not None:
                    result['notebook_sync'] = sync_res
                return _tool_result(result)
            if name == 'delete_annotation':
                bid = _validate_book_id(args.get('book_id'))
                ann_id = _validate_annotation_id(args.get('annotation_id'))
                deleted = annotation_store.delete_annotation(conn, bid, ann_id)
                if not deleted:
                    return _tool_result({'deleted': False, 'error': 'Anotación no encontrada.'}, is_error=True)
                sync_res = _sync_book_notebook(conn, nbs, bid)
                payload: dict[str, Any] = {'deleted': True, 'book_id': bid, 'annotation_id': ann_id}
                if sync_res is not None:
                    payload['notebook_sync'] = sync_res
                return _tool_result(payload)
            if name == 'export_study_pack':
                bid = _validate_book_id(args.get('book_id'))
                raw_write = args.get('write_to_notebook', False)
                if not isinstance(raw_write, bool):
                    return _tool_result({'error': '`write_to_notebook` debe ser booleano.'}, is_error=True)
                book_meta = _book_record(conn, bid)
                title = (book_meta['title'] if book_meta and book_meta['title'] else bid)
                book_slug = memory_mod.sanitize_slug(title)
                bid_slug = memory_mod.sanitize_slug(bid)
                candidate_slugs = [book_slug] if book_slug == bid_slug else [book_slug, bid_slug]
                seen_mem_ids: set[str] = set()
                mem_entries: list[dict[str, Any]] = []
                for slug in candidate_slugs:
                    for entry in memory_mod.list_entries(conn, scope='libro', book_slug=slug, limit=100):
                        eid = str(entry.get('id') or '')
                        if eid and eid in seen_mem_ids:
                            continue
                        if eid:
                            seen_mem_ids.add(eid)
                        mem_entries.append(entry)
                reading_states = stats_mod.get_reading_states(conn, book_id=bid)
                anns = annotation_store.list_annotations(conn, bid)
                markdown = _format_study_pack_markdown(
                    book_id=bid,
                    title=title,
                    book_slug=book_slug,
                    book_meta=book_meta,
                    reading_states=reading_states,
                    memory_entries=mem_entries,
                    annotations=anns,
                )
                result = {
                    'book_id': bid,
                    'book_slug': book_slug,
                    'title': title,
                    'markdown': markdown,
                    'annotations_count': len(anns),
                    'memory_count': len(mem_entries),
                    'reading_states_count': len(reading_states),
                }
                if raw_write:
                    nb_root = nbs.resolve()
                    filename = notebooks_mod.safe_notebook_name(
                        notebooks_mod.resolve_notebook_filename(nb_root, title, book_id=bid)
                    )
                    target = (nb_root / filename).resolve()
                    if os.path.commonpath([str(nb_root), str(target)]) != str(nb_root):
                        raise ValueError('Acceso fuera del directorio de notebooks.')
                    outcome = notebooks_mod.sync_notebook_content(nb_root, filename, markdown)
                    result['notebook'] = {
                        'name': filename,
                        'path': str(target),
                        'status': outcome,
                    }
                return _tool_result(result)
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
            if name == 'read_pages':
                bid = _validate_book_id(args.get('book_id'))
                raw_row = conn.execute('SELECT book FROM books WHERE id = ?', (bid,)).fetchone()
                if not raw_row or not raw_row[0]:
                    return _tool_result({'error': f'Libro no encontrado: {bid}'}, is_error=True)
                book = json.loads(raw_row[0])
                parts = book.get('parts') or []
                from_pg = _clamp_int(args.get('from_page'), 1, 1, 100000)
                to_pg = _clamp_int(args.get('to_page'), from_pg, from_pg, min(from_pg + 9, 100000))
                selected = []
                total_chars = 0
                for idx, part in enumerate(parts):
                    pg = part.get('page')
                    pg_num = int(pg) if isinstance(pg, int) else (idx + 1)
                    if from_pg <= pg_num <= to_pg:
                        txt = books_mod.repair_shifted_cid_text(str(part.get('text') or ''))
                        if total_chars + len(txt) > 24000:
                            remaining = max(0, 24000 - total_chars)
                            if remaining > 0:
                                selected.append({'index': idx, 'page': pg_num, 'text': txt[:remaining]})
                            break
                        selected.append({'index': idx, 'page': pg_num, 'text': txt})
                        total_chars += len(txt)
                if not selected and parts:
                    lo = max(0, from_pg - 1)
                    hi = min(len(parts), to_pg)
                    for idx in range(lo, hi):
                        part = parts[idx]
                        pg = part.get('page')
                        pg_num = int(pg) if isinstance(pg, int) else (idx + 1)
                        txt = books_mod.repair_shifted_cid_text(str(part.get('text') or ''))
                        if total_chars + len(txt) > 24000:
                            remaining = max(0, 24000 - total_chars)
                            if remaining > 0:
                                selected.append({'index': idx, 'page': pg_num, 'text': txt[:remaining]})
                            break
                        selected.append({'index': idx, 'page': pg_num, 'text': txt})
                        total_chars += len(txt)
                return _tool_result({
                    'book_id': bid,
                    'title': book.get('title') or bid,
                    'kind': book.get('kind') or '',
                    'total_parts': len(parts),
                    'from_page': from_pg,
                    'to_page': to_pg,
                    'pages': selected,
                })
            if name == 'get_toc':
                bid = _validate_book_id(args.get('book_id'))
                raw_row = conn.execute('SELECT book FROM books WHERE id = ?', (bid,)).fetchone()
                if not raw_row or not raw_row[0]:
                    return _tool_result({'error': f'Libro no encontrado: {bid}'}, is_error=True)
                book = json.loads(raw_row[0])
                toc = book.get('toc') or []
                if not toc:
                    parts = book.get('parts') or []
                    toc = [
                        {'title': (str(p.get('text') or '').splitlines()[0][:80] if p.get('text') else f"Sección {i + 1}"), 'page': p.get('page', i + 1), 'index': i}
                        for i, p in enumerate(parts[:80])
                    ]
                return _tool_result({
                    'book_id': bid,
                    'title': book.get('title') or bid,
                    'kind': book.get('kind') or '',
                    'toc': toc,
                })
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
    _data, _lib, mem, nbs, db_path = _resolve_dirs(data_dir, library_dir, memory_dir, notebooks_dir)
    resources: list[dict[str, Any]] = [
        {
            'uri': 'lumbre://catalog',
            'name': 'Catálogo de libros',
            'description': 'Libros indexados en SQLite y archivos en disco bajo LECTOR_LIBRARY.',
            'mimeType': 'application/json',
        }
    ]
    for scope, (_filename, label, desc) in _MEMORY_SINGLETONS.items():
        resources.append({
            'uri': f'lumbre://memory/{scope}',
            'name': label,
            'description': desc,
            'mimeType': 'text/markdown',
        })
    book_slugs: set[str] = set()
    libros_dir = mem / 'libros'
    if libros_dir.is_dir():
        for item in sorted(libros_dir.iterdir()):
            if not item.is_file() or item.is_symlink() or item.name.startswith('.'):
                continue
            if item.suffix.lower() != '.md':
                continue
            if _SAFE_SLUG_RE.match(item.stem):
                book_slugs.add(item.stem)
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
        for (raw_slug,) in conn.execute(
            "SELECT DISTINCT book_slug FROM memory_entries WHERE scope = 'libro' AND book_slug != ''"
        ).fetchall():
            if isinstance(raw_slug, str) and _SAFE_SLUG_RE.match(raw_slug):
                book_slugs.add(raw_slug)
        for slug in sorted(book_slugs):
            resources.append({
                'uri': f'lumbre://memory/libro/{quote(slug, safe="")}',
                'name': f'Memoria: {slug}',
                'description': f'Memoria episódica del libro "{slug}".',
                'mimeType': 'text/markdown',
            })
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
    _data, lib, mem, nbs, db_path = _resolve_dirs(data_dir, library_dir, memory_dir, notebooks_dir)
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
    if uri.startswith('lumbre://memory/'):
        raw_tail = uri[len('lumbre://memory/'):]
        if not raw_tail or '\x00' in raw_tail or '?' in raw_tail or '#' in raw_tail:
            raise ValueError('URI de memoria inválida.')
        tail = unquote(raw_tail)
        if not tail or '\x00' in tail or '?' in tail or '#' in tail or '\\' in tail or '..' in tail:
            raise ValueError('URI de memoria inválida.')
        mem_root = mem.resolve()
        if tail in _MEMORY_SINGLETONS:
            filename = _MEMORY_SINGLETONS[tail][0]
            target = (mem_root / filename).resolve()
            if os.path.commonpath([str(mem_root), str(target)]) != str(mem_root):
                raise ValueError('Acceso fuera del directorio de memoria.')
            if not target.is_file():
                raise FileNotFoundError(f'Recurso de memoria no encontrado: {uri}')
            return {
                'contents': [{
                    'uri': uri,
                    'mimeType': 'text/markdown',
                    'text': target.read_text(encoding='utf-8'),
                }]
            }
        if tail.startswith('libro/'):
            slug = _validate_memory_slug(tail[len('libro/'):])
            libros_root = (mem_root / 'libros').resolve()
            if os.path.commonpath([str(mem_root), str(libros_root)]) != str(mem_root):
                raise ValueError('Acceso fuera del directorio de memoria.')
            target = (libros_root / f'{slug}.md').resolve()
            if (
                os.path.commonpath([str(libros_root), str(target)]) != str(libros_root)
                or os.path.commonpath([str(mem_root), str(target)]) != str(mem_root)
            ):
                raise ValueError('Acceso fuera del directorio de memoria.')
            if not target.is_file():
                raise FileNotFoundError(f'Recurso de memoria no encontrado: {uri}')
            return {
                'contents': [{
                    'uri': uri,
                    'mimeType': 'text/markdown',
                    'text': target.read_text(encoding='utf-8'),
                }]
            }
        if '/' in tail or tail == 'libro':
            raise ValueError('URI de memoria inválida.')
        raise LookupError(f'Recurso de memoria no encontrado: {uri}')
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
