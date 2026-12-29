"""Thread-safe SQLite WAL connection pool, schema migrations, and FTS5 search."""
import json
import re
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

PRAGMAS = (
    'PRAGMA journal_mode=WAL',
    'PRAGMA synchronous=NORMAL',
    'PRAGMA temp_store=MEMORY',
    'PRAGMA mmap_size=268435456',
    'PRAGMA cache_size=-65536',
    'PRAGMA busy_timeout=5000',
    'PRAGMA foreign_keys=ON',
)

_TOKEN_RE = re.compile(r'\w+', re.UNICODE)

_local = threading.local()
_registry_lock = threading.Lock()
_open_connections = {}  # db_key -> list[tuple[thread_id, Connection]]
_initialized_paths = set()


def _db_key(db_path):
    path = Path(db_path)
    if str(path) == ':memory:':
        return ':memory:'
    return str(path.resolve())


def _configure_connection(conn):
    conn.row_factory = sqlite3.Row
    for pragma in PRAGMAS:
        try:
            conn.execute(pragma)
        except sqlite3.OperationalError:
            # e.g., :memory: databases ignore journal_mode=WAL
            pass
    return conn


def _create_connection(db_path):
    path_str = str(db_path)
    if path_str != ':memory:':
        Path(path_str).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path_str, timeout=5.0, check_same_thread=False)
    return _configure_connection(conn)


def get_connection(db_path):
    """Return a thread-local WAL-configured SQLite connection for `db_path`."""
    key = _db_key(db_path)
    conns = getattr(_local, 'conns', None)
    if conns is None:
        conns = {}
        _local.conns = conns
    conn = conns.get(key)
    if conn is not None:
        try:
            # Fast liveness check; cheap no-op if open.
            conn.execute('SELECT 1')
            return conn
        except sqlite3.ProgrammingError:
            conns.pop(key, None)
    conn = _create_connection(db_path)
    conns[key] = conn
    with _registry_lock:
        _open_connections.setdefault(key, []).append((threading.get_ident(), conn))
    return conn


@contextmanager
def connection(db_path):
    """Context manager yielding a pooled thread-local connection inside a transaction."""
    conn = get_connection(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def close_all(db_path=None):
    """Close pooled connections (all, or only those for `db_path`)."""
    with _registry_lock:
        if db_path is None:
            keys = list(_open_connections.keys())
        else:
            keys = [_db_key(db_path)]
        for key in keys:
            entries = _open_connections.pop(key, [])
            for _, conn in entries:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            _initialized_paths.discard(key)
    conns = getattr(_local, 'conns', None)
    if conns is not None:
        if db_path is None:
            conns.clear()
        else:
            conns.pop(_db_key(db_path), None)


def init_schema(conn):
    """Idempotently create tables, indexes, FTS5 virtual table, and new columns."""
    conn.execute(
        'CREATE TABLE IF NOT EXISTS books ('
        'id TEXT PRIMARY KEY, '
        'book TEXT, '
        'pdf BLOB, '
        'position INTEGER DEFAULT 0)'
    )
    columns = {row[1] for row in conn.execute('PRAGMA table_info(books)').fetchall()}
    if 'source' not in columns:
        conn.execute('ALTER TABLE books ADD COLUMN source TEXT')
    if 'book_toc' not in columns:
        conn.execute('ALTER TABLE books ADD COLUMN book_toc TEXT')

    conn.execute(
        'CREATE TABLE IF NOT EXISTS annotations ('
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
    conn.execute(
        'CREATE INDEX IF NOT EXISTS idx_annotations_book_page_frag '
        'ON annotations (book_id, page, fragment_idx)'
    )

    conn.execute(
        'CREATE VIRTUAL TABLE IF NOT EXISTS fragments_fts USING fts5('
        'book_id UNINDEXED, '
        'fragment_idx UNINDEXED, '
        'page UNINDEXED, '
        'text, '
        "tokenize='unicode61 remove_diacritics 2')"
    )
    conn.execute(
        'CREATE TABLE IF NOT EXISTS settings ('
        'key TEXT PRIMARY KEY, '
        'value TEXT NOT NULL)'
    )
    conn.commit()
    return conn


def initialize(db_path):
    """Ensure schema is initialized for `db_path` and return the thread's connection."""
    conn = get_connection(db_path)
    key = _db_key(db_path)
    if key not in _initialized_paths or key == ':memory:':
        init_schema(conn)
        if key != ':memory:':
            _initialized_paths.add(key)
    return conn


def _fts_query(raw_query):
    """Convert arbitrary user text into a safe FTS5 MATCH query expression."""
    tokens = _TOKEN_RE.findall(raw_query or '')
    if not tokens:
        return ''
    # Quote each token to prevent syntax errors; add prefix wildcard on the last token
    # when length >= 2 for snappy incremental Ctrl+F search.
    parts = []
    for idx, tok in enumerate(tokens[:16]):
        escaped = tok.replace('"', '""')
        if idx == len(tokens[:16]) - 1 and len(tok) >= 2:
            parts.append(f'"{escaped}"*')
        else:
            parts.append(f'"{escaped}"')
    return ' AND '.join(parts)


def index_book_fragments(conn, book_id, fragments):
    """Replace FTS5 index entries for `book_id` with `fragments`.

    `fragments` is an iterable of dicts with `text` and optional `page` keys
    (matching `books.extract(...)['parts']`).
    """
    rows = []
    for idx, part in enumerate(fragments or ()):
        text = part.get('text', '') if isinstance(part, dict) else str(part)
        if not text:
            continue
        page = part.get('page') if isinstance(part, dict) else None
        rows.append((book_id, idx, page, text))
    conn.execute('DELETE FROM fragments_fts WHERE book_id = ?', (book_id,))
    if rows:
        conn.executemany(
            'INSERT INTO fragments_fts (book_id, fragment_idx, page, text) VALUES (?, ?, ?, ?)',
            rows,
        )
    return len(rows)


def is_book_indexed(conn, book_id):
    """Return True if `fragments_fts` already has at least one row for `book_id`."""
    row = conn.execute(
        'SELECT 1 FROM fragments_fts WHERE book_id = ? LIMIT 1',
        (book_id,),
    ).fetchone()
    return row is not None


def search_fts(conn, query, book_id=None, limit=25):
    """Search indexed book fragments with BM25 ranking and highlighted snippets.

    Returns a list of dicts:
        {book_id, fragment_idx, page, text, snippet, score}
    """
    fts_expr = _fts_query(query)
    if not fts_expr:
        return []
    safe_limit = max(1, min(int(limit or 25), 200))
    if book_id:
        sql = (
            'SELECT book_id, fragment_idx, page, text, '
            "snippet(fragments_fts, 3, '<mark>', '</mark>', '…', 18) AS snippet, "
            'bm25(fragments_fts) AS score '
            'FROM fragments_fts '
            'WHERE fragments_fts MATCH ? AND book_id = ? '
            'ORDER BY score LIMIT ?'
        )
        params = (fts_expr, book_id, safe_limit)
    else:
        sql = (
            'SELECT book_id, fragment_idx, page, text, '
            "snippet(fragments_fts, 3, '<mark>', '</mark>', '…', 18) AS snippet, "
            'bm25(fragments_fts) AS score '
            'FROM fragments_fts '
            'WHERE fragments_fts MATCH ? '
            'ORDER BY score LIMIT ?'
        )
        params = (fts_expr, safe_limit)
    try:
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError:
        return []
    return [
        {
            'book_id': row[0],
            'fragment_idx': int(row[1]),
            'page': int(row[2]) if row[2] is not None else None,
            'text': row[3],
            'snippet': row[4],
            'score': float(row[5]),
        }
        for row in rows
    ]


def set_book_toc(conn, book_id, toc):
    """Persist extracted TOC list as JSON on the `books.book_toc` column."""
    conn.execute(
        'UPDATE books SET book_toc = ? WHERE id = ?',
        (json.dumps(toc, ensure_ascii=False), book_id),
    )


def get_book_toc(conn, book_id):
    """Return cached TOC list for `book_id`, or None if not yet stored."""
    row = conn.execute('SELECT book_toc FROM books WHERE id = ?', (book_id,)).fetchone()
    if row is None or row[0] is None:
        return None
    try:
        data = json.loads(row[0])
        return data if isinstance(data, list) else None
    except (TypeError, ValueError):
        return None
