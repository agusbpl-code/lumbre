"""Persistent annotations (highlights, notes, bookmarks) and Obsidian Markdown export."""
import json
import re
import uuid
from datetime import datetime, timedelta, timezone

from actions import normalize_color
from books import fragment_location as book_fragment_location

COLOR_TAGS = {
    'yellow': '#amarillo',
    'cyan': '#cian',
    'pink': '#rosa',
    'green': '#verde',
    'orange': '#naranja',
}
COLOR_LABELS = {
    'yellow': 'Amarillo',
    'cyan': 'Cian',
    'pink': 'Rosa',
    'green': 'Verde',
    'orange': 'Naranja',
}
VALID_SOURCES = frozenset({'user', 'agent', 'bookmark'})
MAX_BOOK_ID_LEN = 256
MAX_RECT_JSON_BYTES = 16384


def _row_to_dict(row):
    rect_json = row['rect_json']
    rect = None
    if rect_json:
        try:
            rect = json.loads(rect_json)
        except (TypeError, ValueError):
            rect = None
    item = {
        'id': row['id'],
        'book_id': row['book_id'],
        'fragment_idx': row['fragment_idx'],
        'page': row['page'],
        'quote': row['quote'],
        'note': row['note'],
        'color': row['color'],
        'rect_json': rect_json,
        'rect': rect,
        'source': row['source'],
        'created_at': row['created_at'],
        'updated_at': row['updated_at'] if 'updated_at' in row.keys() and row['updated_at'] is not None else row['created_at'],
    }
    return item


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec='microseconds')


def _next_timestamp(prev_ts):
    now_dt = datetime.now(timezone.utc)
    if prev_ts:
        try:
            prev_dt = datetime.fromisoformat(prev_ts.replace('Z', '+00:00'))
            if prev_dt.tzinfo is None:
                prev_dt = prev_dt.replace(tzinfo=timezone.utc)
            if now_dt <= prev_dt:
                now_dt = prev_dt + timedelta(microseconds=1)
        except ValueError:
            pass
    return now_dt.isoformat(timespec='microseconds')


def list_annotations(conn, book_id):
    """Return all annotations for a book ordered by page, fragment index, and creation time."""
    rows = conn.execute(
        '''
        SELECT id, book_id, fragment_idx, page, quote, note, color, rect_json, source, created_at, updated_at
        FROM annotations
        WHERE book_id = ?
        ORDER BY COALESCE(page, 0) ASC, fragment_idx ASC, created_at ASC
        ''',
        (book_id,),
    ).fetchall()
    return [_row_to_dict(row) for row in rows]


def create_annotation(
    conn,
    book_id,
    fragment_idx,
    page,
    quote,
    note='',
    color='yellow',
    source='user',
    rect_json=None,
    pdf_bytes=None,
):
    """Create a persistent annotation, computing PDF bbox via Poppler when pdf_bytes is given."""
    if not isinstance(book_id, str):
        raise ValueError('Identificador de libro inválido.')
    book_id = book_id.strip()
    if not book_id or len(book_id) > MAX_BOOK_ID_LEN:
        raise ValueError('Identificador de libro inválido.')
    if type(fragment_idx) is not int or fragment_idx < 0:
        raise ValueError('Índice de fragmento inválido.')
    if page is not None:
        if type(page) is not int or page < 1:
            raise ValueError('Número de página inválido.')
    if not isinstance(quote, str):
        raise ValueError('La cita debe ser texto.')
    quote = quote.strip()[:4000]
    note = note.strip()[:4000] if isinstance(note, str) else ''
    color = normalize_color(color, default='yellow')
    source = source if source in VALID_SOURCES else 'user'

    if rect_json is None and pdf_bytes and page and quote:
        try:
            location = book_fragment_location(pdf_bytes, page, quote, book_id=book_id)
            if location is not None:
                rect_json = json.dumps(location, ensure_ascii=False)
        except Exception:
            rect_json = None
    elif isinstance(rect_json, (dict, list)):
        encoded = json.dumps(rect_json, ensure_ascii=False)
        rect_json = encoded if len(encoded.encode('utf-8')) <= MAX_RECT_JSON_BYTES else None
    elif isinstance(rect_json, str):
        if len(rect_json.encode('utf-8')) > MAX_RECT_JSON_BYTES:
            rect_json = None
        else:
            try:
                parsed = json.loads(rect_json)
            except (TypeError, ValueError):
                rect_json = None
            else:
                if not isinstance(parsed, (dict, list)):
                    rect_json = None
    elif rect_json is not None:
        rect_json = None

    annotation_id = uuid.uuid4().hex
    created_at = _now_iso()
    updated_at = created_at
    conn.execute(
        '''
        INSERT INTO annotations (id, book_id, fragment_idx, page, quote, note, color, rect_json, source, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''',
        (annotation_id, book_id, fragment_idx, page, quote, note, color, rect_json, source, created_at, updated_at),
    )
    row = conn.execute(
        '''
        SELECT id, book_id, fragment_idx, page, quote, note, color, rect_json, source, created_at, updated_at
        FROM annotations
        WHERE id = ?
        ''',
        (annotation_id,),
    ).fetchone()
    return _row_to_dict(row)


def update_annotation(conn, book_id, annotation_id, *, note=None, color=None, quote=None):
    """Update note, color, and/or quote for an existing annotation. Returns updated dict or None."""
    if not isinstance(book_id, str) or not book_id.strip():
        return None
    if not isinstance(annotation_id, str) or not annotation_id.strip():
        return None

    select_cols = 'id, book_id, fragment_idx, page, quote, note, color, rect_json, source, created_at, updated_at'

    existing = conn.execute(
        f'SELECT {select_cols} FROM annotations WHERE id = ? AND book_id = ?',
        (annotation_id, book_id),
    ).fetchone()
    if existing is None:
        return None

    updates = []
    params = []

    if note is not None:
        if not isinstance(note, str):
            raise ValueError('La nota debe ser texto.')
        updates.append('note = ?')
        params.append(note.strip()[:4000])

    if color is not None:
        normalized_color = normalize_color(color, default=existing['color'])
        updates.append('color = ?')
        params.append(normalized_color)

    if quote is not None:
        if not isinstance(quote, str):
            raise ValueError('La cita debe ser texto.')
        updates.append('quote = ?')
        params.append(quote.strip()[:4000])

    if updates:
        prev_ts = existing['updated_at'] or existing['created_at']
        updated_at = _next_timestamp(prev_ts)
        updates.append('updated_at = ?')
        params.append(updated_at)
        params.extend((annotation_id, book_id))
        conn.execute(
            f"UPDATE annotations SET {', '.join(updates)} WHERE id = ? AND book_id = ?",
            params,
        )

    row = conn.execute(
        f'SELECT {select_cols} FROM annotations WHERE id = ? AND book_id = ?',
        (annotation_id, book_id),
    ).fetchone()
    return _row_to_dict(row) if row is not None else None


def delete_annotation(conn, book_id, annotation_id):
    """Delete an annotation belonging to book_id. Returns True if a row was deleted."""
    if not isinstance(annotation_id, str) or not annotation_id.strip():
        return False
    cursor = conn.execute(
        'DELETE FROM annotations WHERE id = ? AND book_id = ?',
        (annotation_id, book_id),
    )
    return cursor.rowcount > 0


def export_markdown(book_title, annotations):
    """Format annotations as Obsidian-ready Markdown grouped by page."""
    raw_title = book_title if isinstance(book_title, str) else ''
    title = re.sub(r'\s+', ' ', re.sub(r'[\x00-\x1f\x7f]+', ' ', raw_title)).strip() or 'Sin título'
    yaml_title = title.replace('\\', '\\\\').replace('"', '\\"')
    today = datetime.now(timezone.utc).date().isoformat()
    lines = [
        '---',
        f'title: "{yaml_title}"',
        f'exported: {today}',
        f'annotations: {len(annotations)}',
        'tags: [lumbre, lectura]',
        '---',
        '',
        f'# {title}',
        '',
    ]
    if not annotations:
        lines.append('_Sin anotaciones todavía._')
        lines.append('')
        return '\n'.join(lines)

    ordered = sorted(
        annotations,
        key=lambda a: (a.get('page') or 0, a.get('fragment_idx', 0), a.get('created_at', '')),
    )
    grouped = {}
    for item in ordered:
        page_key = item.get('page') or 0
        grouped.setdefault(page_key, []).append(item)

    for page_key in sorted(grouped):
        heading = f'## Página {page_key}' if page_key else '## Notas generales'
        lines.append(heading)
        lines.append('')
        for item in grouped[page_key]:
            color = item.get('color', 'yellow')
            tag = COLOR_TAGS.get(color, f'#{color}')
            label = COLOR_LABELS.get(color, color)
            source = item.get('source', 'user')
            frag_idx = item.get('fragment_idx', 0)
            quote = (item.get('quote') or '').strip()
            note = (item.get('note') or '').strip()
            meta = f'`#{frag_idx}` · {label} {tag}'
            if source == 'bookmark':
                meta += ' · #marcador'
            elif source == 'agent':
                meta += ' · #agente'
            if quote:
                quote_lines = quote.splitlines()
                for qline in quote_lines:
                    lines.append(f'> {qline}')
                lines.append('')
            if note:
                lines.append(f'**Nota:** {note}')
                lines.append('')
            lines.append(f'*{meta}*')
            lines.append('')

    return '\n'.join(lines)
