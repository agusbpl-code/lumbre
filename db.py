"""Thread-safe SQLite WAL connection pool, schema migrations, and FTS5 search."""
import itertools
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
        _reap_dead_connections_locked([key])
        _open_connections.setdefault(key, []).append((threading.get_ident(), conn))
    return conn


def _reap_dead_connections_locked(keys=None):
    """Prune and close connections belonging to dead threads. Caller holds `_registry_lock`."""
    live_tids = {t.ident for t in threading.enumerate()}
    target_keys = list(_open_connections.keys()) if keys is None else keys
    closed = 0
    for key in target_keys:
        entries = _open_connections.get(key)
        if not entries:
            continue
        alive = []
        for tid, conn in entries:
            if tid in live_tids:
                alive.append((tid, conn))
            else:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
                closed += 1
        if alive:
            _open_connections[key] = alive
        else:
            _open_connections.pop(key, None)
    return closed


def reap_dead_connections(path=None):
    """Close and remove pooled connections whose owning threads are no longer alive."""
    with _registry_lock:
        keys = None if path is None else [_db_key(path)]
        return _reap_dead_connections_locked(keys)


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
        'created_at TEXT NOT NULL, '
        'updated_at TEXT)'
    )
    ann_columns = {row[1] for row in conn.execute('PRAGMA table_info(annotations)').fetchall()}
    if 'updated_at' not in ann_columns:
        conn.execute('ALTER TABLE annotations ADD COLUMN updated_at TEXT')
    conn.execute('UPDATE annotations SET updated_at = created_at WHERE updated_at IS NULL')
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
    # Persistent SSOT agent memory + delta log + FTS5 index
    conn.execute(
        'CREATE TABLE IF NOT EXISTS memory_entries ('
        'id TEXT PRIMARY KEY, '
        'scope TEXT NOT NULL, '
        "book_slug TEXT NOT NULL DEFAULT '', "
        "title TEXT NOT NULL DEFAULT '', "
        "tags TEXT NOT NULL DEFAULT '', "
        'content TEXT NOT NULL, '
        'content_hash TEXT NOT NULL, '
        "device_id TEXT NOT NULL DEFAULT 'local', "
        'updated_at TEXT NOT NULL)'
    )
    conn.execute(
        'CREATE INDEX IF NOT EXISTS idx_memory_scope_slug_hash '
        'ON memory_entries (scope, book_slug, content_hash)'
    )
    conn.execute(
        'CREATE INDEX IF NOT EXISTS idx_memory_entries_updated_at '
        'ON memory_entries (updated_at)'
    )
    conn.execute(
        'CREATE TABLE IF NOT EXISTS memory_deltas ('
        'seq INTEGER PRIMARY KEY AUTOINCREMENT, '
        'delta_id TEXT UNIQUE NOT NULL, '
        'device_id TEXT NOT NULL, '
        'timestamp TEXT NOT NULL, '
        'scope TEXT NOT NULL, '
        "book_slug TEXT NOT NULL DEFAULT '', "
        'op TEXT NOT NULL, '
        'payload_json TEXT NOT NULL, '
        'content_hash TEXT NOT NULL)'
    )
    conn.execute(
        'CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5('
        'entry_id UNINDEXED, '
        'scope UNINDEXED, '
        'book_slug UNINDEXED, '
        'title, '
        'tags, '
        'content, '
        "tokenize='unicode61 remove_diacritics 2')"
    )
    # Multi-device sync state, reading stats, devices, send queue, undo log
    conn.execute(
        'CREATE TABLE IF NOT EXISTS sync_state ('
        'book_id TEXT NOT NULL, '
        'device_id TEXT NOT NULL, '
        'position INTEGER NOT NULL DEFAULT 0, '
        'page INTEGER NOT NULL DEFAULT 1, '
        'percent REAL NOT NULL DEFAULT 0.0, '
        'updated_at TEXT NOT NULL, '
        'PRIMARY KEY (book_id, device_id))'
    )
    conn.execute(
        'CREATE TABLE IF NOT EXISTS reading_stats_books ('
        'book_key TEXT PRIMARY KEY, '
        "book_id TEXT DEFAULT '', "
        "title TEXT NOT NULL DEFAULT '', "
        "authors TEXT NOT NULL DEFAULT '', "
        'pages INTEGER DEFAULT 0, '
        'current_page INTEGER DEFAULT 0, '
        'percent_finished REAL DEFAULT 0.0, '
        'total_read_time INTEGER DEFAULT 0, '
        'total_read_pages INTEGER DEFAULT 0, '
        'last_open INTEGER DEFAULT 0, '
        "last_device TEXT DEFAULT '')"
    )
    conn.execute(
        'CREATE INDEX IF NOT EXISTS idx_reading_stats_books_last_device '
        'ON reading_stats_books (last_device)'
    )
    conn.execute(
        'CREATE TABLE IF NOT EXISTS reading_page_events ('
        'book_key TEXT NOT NULL, '
        'device TEXT NOT NULL, '
        'page INTEGER NOT NULL, '
        'start_time INTEGER NOT NULL, '
        'duration INTEGER NOT NULL DEFAULT 0, '
        'PRIMARY KEY (book_key, page, start_time))'
    )
    conn.execute(
        'CREATE INDEX IF NOT EXISTS idx_reading_page_events_device '
        'ON reading_page_events (device)'
    )
    conn.execute(
        'CREATE INDEX IF NOT EXISTS idx_reading_page_events_start_time '
        'ON reading_page_events (start_time)'
    )
    conn.execute(
        'CREATE TABLE IF NOT EXISTS sync_devices ('
        'device_id TEXT PRIMARY KEY, '
        'name TEXT NOT NULL, '
        "platform TEXT NOT NULL DEFAULT 'unknown', "
        'last_sync TEXT NOT NULL, '
        'books_count INTEGER DEFAULT 0, '
        'events_count INTEGER DEFAULT 0, '
        "metadata_json TEXT NOT NULL DEFAULT '{}')"
    )
    conn.execute(
        'CREATE TABLE IF NOT EXISTS device_queue ('
        'id TEXT PRIMARY KEY, '
        'device_id TEXT NOT NULL, '
        'book_id TEXT NOT NULL, '
        'title TEXT NOT NULL, '
        "status TEXT NOT NULL DEFAULT 'pending', "
        "transport TEXT NOT NULL DEFAULT 'native', "
        'created_at TEXT NOT NULL, '
        'updated_at TEXT NOT NULL)'
    )
    conn.execute(
        'CREATE INDEX IF NOT EXISTS idx_device_queue_dev_status '
        'ON device_queue (device_id, status)'
    )
    conn.execute(
        'CREATE TABLE IF NOT EXISTS action_history ('
        'id INTEGER PRIMARY KEY AUTOINCREMENT, '
        'book_id TEXT NOT NULL, '
        'action_type TEXT NOT NULL, '
        'undo_json TEXT NOT NULL, '
        'created_at TEXT NOT NULL)'
    )
    conn.commit()
    return conn


def initialize(db_path):
    """Ensure schema is initialized for `db_path` and return the thread's connection."""
    conn = get_connection(db_path)
    key = _db_key(db_path)
    with _registry_lock:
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


def index_book_fragments(conn, book_id, fragments, *, batch_size=500):
    """Replace FTS5 index entries for `book_id` with `fragments`.

    `fragments` is an iterable of dicts with `text` and optional `page` keys
    (matching `books.extract(...)['parts']`).
    """
    if is_book_indexed(conn, book_id):
        conn.execute('DELETE FROM fragments_fts WHERE book_id = ?', (book_id,))

    def _iter_rows():
        for idx, part in enumerate(fragments or ()):
            text = part.get('text', '') if isinstance(part, dict) else str(part)
            if not text:
                continue
            page = part.get('page') if isinstance(part, dict) else None
            yield (book_id, idx, page, text)

    chunk_size = max(1, int(batch_size or 500))
    rows_iter = _iter_rows()
    total = 0
    while True:
        batch = list(itertools.islice(rows_iter, chunk_size))
        if not batch:
            break
        conn.executemany(
            'INSERT INTO fragments_fts (book_id, fragment_idx, page, text) VALUES (?, ?, ?, ?)',
            batch,
        )
        total += len(batch)
    return total


def is_book_indexed(conn, book_id):
    """Return True if `fragments_fts` already has at least one row for `book_id`."""
    row = conn.execute(
        'SELECT 1 FROM fragments_fts WHERE book_id = ? LIMIT 1',
        (book_id,),
    ).fetchone()
    return row is not None


def list_indexed_book_ids(conn):
    """Return the set of `book_id` values currently present in `fragments_fts`."""
    rows = conn.execute('SELECT DISTINCT book_id FROM fragments_fts').fetchall()
    return {row[0] for row in rows}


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
