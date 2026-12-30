"""Persistent SSOT Agent Memory stored as open Markdown + YAML frontmatter and indexed in SQLite FTS5.

Default layout under `LECTOR_MEMORY` (or `<library_parent>/memoria` / `<data>/memoria`):
    perfil.md          # Reader profile, style, preferences
    dudas.md           # Open concepts and questions (open / resolved)
    conexiones.md      # Cross-book connections and ideas
    libros/<slug>.md   # Episodic memory per book
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import db as db_mod

VALID_SCOPES = frozenset({'perfil', 'dudas', 'conexiones', 'libro'})
VALID_OPS = frozenset({'upsert', 'append', 'resolve'})

_FRONTMATTER_RE = re.compile(r'\A(---\r?\n.*?\r?\n---\r?\n?)', re.DOTALL)
_SEPARATOR_RE = re.compile(r'\r?\n---\r?\n')
_SLUG_RE = re.compile(r'[^a-zA-Z0-9_-]+')


def sanitize_slug(raw: str | None) -> str:
    slug = _SLUG_RE.sub('-', (raw or 'libro').strip()).strip('-_').lower()
    return slug[:80] or 'libro'


def memory_root(data_dir: Path | str, library_dir: Path | str | None = None) -> Path:
    """Resolve `LECTOR_MEMORY`, defaulting to `<library_parent>/memoria` or `<data>/memoria`."""
    override = os.environ.get('LECTOR_MEMORY', '').strip()
    if override:
        return Path(override).expanduser().resolve()
    if library_dir is not None:
        lib = Path(library_dir).expanduser().resolve()
        if lib.name.lower() in ('libros', 'library'):
            return (lib.parent / 'memoria').resolve()
        return (lib / 'memoria').resolve()
    return (Path(data_dir).expanduser().resolve() / 'memoria').resolve()


def ensure_memory_layout(mem_dir: Path | str) -> Path:
    root = Path(mem_dir)
    root.mkdir(parents=True, exist_ok=True)
    (root / 'libros').mkdir(parents=True, exist_ok=True)
    return root


def normalize_hash(text: str) -> str:
    normalized = '\n'.join(line.rstrip() for line in (text or '').strip().splitlines())
    return hashlib.sha256(normalized.encode('utf-8')).hexdigest()


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _target_file(mem_dir: Path, scope: str, book_slug: str = '') -> Path:
    ensure_memory_layout(mem_dir)
    if scope == 'perfil':
        return mem_dir / 'perfil.md'
    if scope == 'dudas':
        return mem_dir / 'dudas.md'
    if scope == 'conexiones':
        return mem_dir / 'conexiones.md'
    slug = sanitize_slug(book_slug)
    return mem_dir / 'libros' / f'{slug}.md'


def _split_frontmatter(text: str) -> tuple[str, str]:
    match = _FRONTMATTER_RE.match(text or '')
    if not match:
        return '', (text or '')
    return match.group(1), (text or '')[match.end():]


def _split_blocks(body: str) -> list[str]:
    return [part.strip() for part in _SEPARATOR_RE.split(body or '') if part.strip()]


def _format_frontmatter(scope: str, book_slug: str, updated_at: str) -> str:
    lines = [
        '---',
        f'scope: {scope}',
    ]
    if scope == 'libro' and book_slug:
        lines.append(f'book_slug: {sanitize_slug(book_slug)}')
    lines.extend([
        f'updated_at: {updated_at}',
        'tags: [lumbre, memoria]',
        '---',
    ])
    return '\n'.join(lines) + '\n'


def _write_memory_file(target: Path, scope: str, book_slug: str, blocks: list[str], updated_at: str) -> None:
    fm = _format_frontmatter(scope, book_slug, updated_at)
    body = '\n\n---\n\n'.join(b.strip() for b in blocks if b.strip())
    content = f'{fm}\n{body}\n' if body else fm
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f'.{target.stem}-', suffix='.tmp')
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _index_entry_fts(conn: Any, entry_id: str, scope: str, book_slug: str, title: str, tags: str, content: str) -> None:
    conn.execute('DELETE FROM memory_fts WHERE entry_id = ?', (entry_id,))
    conn.execute(
        'INSERT INTO memory_fts (entry_id, scope, book_slug, title, tags, content) VALUES (?, ?, ?, ?, ?, ?)',
        (entry_id, scope, book_slug, title, tags, content),
    )


def apply_delta(conn: Any, mem_dir: Path | str, delta: dict[str, Any]) -> dict[str, Any]:
    """Apply an idempotent memory delta to SQLite SSOT, FTS5 index, and open Markdown file."""
    if not isinstance(delta, dict):
        raise ValueError('Delta de memoria inválido.')

    scope = str(delta.get('scope') or '').strip().lower()
    if scope not in VALID_SCOPES:
        raise ValueError(f'Ámbito de memoria inválido: {scope!r}.')

    op = str(delta.get('op') or 'append').strip().lower()
    if op not in VALID_OPS:
        raise ValueError(f'Operación de memoria inválida: {op!r}.')

    raw_content = delta.get('content')
    if not isinstance(raw_content, str) or not raw_content.strip():
        raise ValueError('El contenido de memoria no puede estar vacío.')
    content = raw_content.strip()[:16000]

    book_slug = sanitize_slug(delta.get('book_slug')) if scope == 'libro' else ''
    title = str(delta.get('title') or '').strip()[:200]
    tags_raw = delta.get('tags') or ''
    if isinstance(tags_raw, list):
        tags = ' '.join(str(t).strip() for t in tags_raw if str(t).strip())[:300]
    else:
        tags = str(tags_raw).strip()[:300]

    device_id = re.sub(r'[^A-Za-z0-9._-]+', '-', str(delta.get('device_id') or 'local')).strip('-._')[:48] or 'local'
    timestamp = str(delta.get('timestamp') or _utc_now()).strip()[:64]
    content_hash = normalize_hash(content)

    # Stable delta_id allows exact idempotency across retries and devices.
    provided_id = str(delta.get('id') or delta.get('delta_id') or '').strip()
    if provided_id:
        delta_id = provided_id[:128]
    else:
        delta_id = hashlib.sha256(f'{scope}|{book_slug}|{op}|{content_hash}'.encode('utf-8')).hexdigest()[:32]

    existing_delta = conn.execute(
        'SELECT seq FROM memory_deltas WHERE delta_id = ?',
        (delta_id,),
    ).fetchone()
    if existing_delta:
        return {
            'status': 'unchanged',
            'id': delta_id,
            'seq': int(existing_delta[0]),
            'scope': scope,
            'book_slug': book_slug,
            'content_hash': content_hash,
        }

    if op in ('append', 'upsert'):
        dup = conn.execute(
            'SELECT id FROM memory_entries WHERE scope = ? AND book_slug = ? AND content_hash = ?',
            (scope, book_slug, content_hash),
        ).fetchone()
        if dup:
            return {
                'status': 'unchanged',
                'id': str(dup[0]),
                'seq': latest_seq(conn),
                'scope': scope,
                'book_slug': book_slug,
                'content_hash': content_hash,
            }

    entry_id = str(delta.get('entry_id') or delta_id)[:128]
    mem_path = Path(mem_dir)
    target = _target_file(mem_path, scope, book_slug)
    existing_text = target.read_text(encoding='utf-8') if target.is_file() else ''
    _, body = _split_frontmatter(existing_text)
    blocks = _split_blocks(body)
    seen_hashes = {normalize_hash(b) for b in blocks}

    old_hash: str | None = None
    if op == 'resolve':
        old_hash = normalize_hash(raw_content.strip()[:16000])
        resolved_block = content if '[resuelta]' in content.lower() else f'[resuelta] {content}'
        target_needle = old_hash
        replaced = False
        new_blocks = []
        for b in blocks:
            if normalize_hash(b) == target_needle:
                new_blocks.append(resolved_block)
                replaced = True
            else:
                new_blocks.append(b)
        if not replaced and normalize_hash(resolved_block) not in seen_hashes:
            new_blocks.append(resolved_block)
        blocks = new_blocks
        content = resolved_block
        content_hash = normalize_hash(content)
    elif op == 'upsert' and scope == 'perfil':
        blocks = [content]
    else:
        if content_hash not in seen_hashes:
            blocks.append(content)

    # Execute SQLite writes before updating the Markdown file so DB errors never leave disk ahead of DB.
    if op == 'resolve' and old_hash is not None:
        conn.execute(
            'DELETE FROM memory_fts WHERE entry_id IN ('
            'SELECT id FROM memory_entries WHERE scope = ? AND book_slug = ? AND content_hash = ?)',
            (scope, book_slug, old_hash),
        )
        conn.execute(
            'DELETE FROM memory_entries WHERE scope = ? AND book_slug = ? AND content_hash = ?',
            (scope, book_slug, old_hash),
        )

    conn.execute(
        '''
        INSERT INTO memory_entries (id, scope, book_slug, title, tags, content, content_hash, device_id, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            scope=excluded.scope,
            book_slug=excluded.book_slug,
            title=excluded.title,
            tags=excluded.tags,
            content=excluded.content,
            content_hash=excluded.content_hash,
            device_id=excluded.device_id,
            updated_at=excluded.updated_at
        ''',
        (entry_id, scope, book_slug, title, tags, content, content_hash, device_id, timestamp),
    )
    if op == 'upsert' and scope == 'perfil':
        conn.execute(
            "DELETE FROM memory_fts WHERE scope = 'perfil' AND entry_id != ?",
            (entry_id,),
        )
        conn.execute(
            "DELETE FROM memory_entries WHERE scope = 'perfil' AND id != ?",
            (entry_id,),
        )
    _index_entry_fts(conn, entry_id, scope, book_slug, title, tags, content)

    payload_json = json.dumps(
        {
            'id': delta_id,
            'entry_id': entry_id,
            'device_id': device_id,
            'timestamp': timestamp,
            'scope': scope,
            'book_slug': book_slug,
            'title': title,
            'tags': tags,
            'op': op,
            'content': content,
            'hash': content_hash,
        },
        ensure_ascii=False,
    )
    cur = conn.execute(
        '''
        INSERT INTO memory_deltas (delta_id, device_id, timestamp, scope, book_slug, op, payload_json, content_hash)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ''',
        (delta_id, device_id, timestamp, scope, book_slug, op, payload_json, content_hash),
    )
    _write_memory_file(target, scope, book_slug, blocks, timestamp)
    return {
        'status': 'applied',
        'id': delta_id,
        'entry_id': entry_id,
        'seq': int(cur.lastrowid or 0),
        'scope': scope,
        'book_slug': book_slug,
        'content_hash': content_hash,
    }


def latest_seq(conn: Any) -> int:
    row = conn.execute('SELECT COALESCE(MAX(seq), 0) FROM memory_deltas').fetchone()
    return int(row[0] or 0) if row else 0


def list_deltas_since(conn: Any, since_seq: int = 0, limit: int = 200) -> list[dict[str, Any]]:
    since = max(0, int(since_seq or 0))
    clamped = max(1, min(1000, int(limit or 200)))
    rows = conn.execute(
        'SELECT seq, payload_json FROM memory_deltas WHERE seq > ? ORDER BY seq ASC LIMIT ?',
        (since, clamped),
    ).fetchall()
    result = []
    for row in rows:
        try:
            payload = json.loads(row[1])
        except (TypeError, ValueError):
            payload = {}
        payload['seq'] = int(row[0])
        result.append(payload)
    return result


def search_memory(conn: Any, query: str, book_slug: str | None = None, limit: int = 8) -> list[dict[str, Any]]:
    """Fast FTS5 retrieval over SSOT memory entries."""
    fts_expr = db_mod._fts_query(query)
    if not fts_expr:
        return []
    clamped = max(1, min(50, int(limit or 8)))
    try:
        if book_slug:
            slug = sanitize_slug(book_slug)
            rows = conn.execute(
                '''
                SELECT m.entry_id, m.scope, m.book_slug, m.title, m.tags, m.content, bm25(memory_fts) AS rank
                FROM memory_fts m
                WHERE memory_fts MATCH ? AND (m.book_slug = ? OR m.scope IN ('perfil', 'dudas', 'conexiones'))
                ORDER BY rank ASC
                LIMIT ?
                ''',
                (fts_expr, slug, clamped),
            ).fetchall()
        else:
            rows = conn.execute(
                '''
                SELECT m.entry_id, m.scope, m.book_slug, m.title, m.tags, m.content, bm25(memory_fts) AS rank
                FROM memory_fts m
                WHERE memory_fts MATCH ?
                ORDER BY rank ASC
                LIMIT ?
                ''',
                (fts_expr, clamped),
            ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [
        {
            'id': r[0],
            'scope': r[1],
            'book_slug': r[2],
            'title': r[3],
            'tags': r[4],
            'content': r[5],
            'score': round(float(r[6] or 0.0), 4),
        }
        for r in rows
    ]


def list_entries(conn: Any, scope: str | None = None, book_slug: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    clamped = max(1, min(500, int(limit or 100)))
    clauses = []
    params: list[Any] = []
    if scope:
        clauses.append('scope = ?')
        params.append(scope)
    if book_slug:
        clauses.append('book_slug = ?')
        params.append(sanitize_slug(book_slug))
    where = ('WHERE ' + ' AND '.join(clauses)) if clauses else ''
    params.append(clamped)
    rows = conn.execute(
        f'SELECT id, scope, book_slug, title, tags, content, content_hash, device_id, updated_at '
        f'FROM memory_entries {where} ORDER BY updated_at DESC LIMIT ?',
        params,
    ).fetchall()
    return [
        {
            'id': r[0],
            'scope': r[1],
            'book_slug': r[2],
            'title': r[3],
            'tags': r[4],
            'content': r[5],
            'content_hash': r[6],
            'device_id': r[7],
            'updated_at': r[8],
        }
        for r in rows
    ]


def sync_from_disk(conn: Any, mem_dir: Path | str) -> dict[str, int]:
    """Scan Markdown SSOT files on disk and index any blocks missing from SQLite/FTS5."""
    root = ensure_memory_layout(mem_dir)
    report = {'indexed': 0, 'skipped': 0}

    targets: list[tuple[Path, str, str]] = [
        (root / 'perfil.md', 'perfil', ''),
        (root / 'dudas.md', 'dudas', ''),
        (root / 'conexiones.md', 'conexiones', ''),
    ]
    books_dir = root / 'libros'
    if books_dir.is_dir():
        for item in sorted(books_dir.iterdir()):
            if item.is_file() and item.suffix.lower() == '.md' and not item.name.startswith('.'):
                targets.append((item, 'libro', sanitize_slug(item.stem)))

    existing_keys: set[tuple[str, str, str]] = {
        (row[0], row[1], row[2])
        for row in conn.execute('SELECT scope, book_slug, content_hash FROM memory_entries').fetchall()
    }

    now = _utc_now()
    for path, scope, book_slug in targets:
        if not path.is_file():
            continue
        raw = path.read_text(encoding='utf-8', errors='replace')
        _, body = _split_frontmatter(raw)
        for block in _split_blocks(body):
            h = normalize_hash(block)
            key = (scope, book_slug, h)
            if key in existing_keys:
                report['skipped'] += 1
                continue
            entry_id = hashlib.sha256(f'{scope}|{book_slug}|{h}'.encode('utf-8')).hexdigest()[:32]
            conn.execute(
                '''
                INSERT OR IGNORE INTO memory_entries
                (id, scope, book_slug, title, tags, content, content_hash, device_id, updated_at)
                VALUES (?, ?, ?, ?, '', ?, ?, 'disk', ?)
                ''',
                (entry_id, scope, book_slug, book_slug or scope, block, h, now),
            )
            _index_entry_fts(conn, entry_id, scope, book_slug, book_slug or scope, '', block)
            existing_keys.add(key)
            report['indexed'] += 1
    return report
