"""Reading statistics, multi-device state sync, and book send queue (stdlib only).

Absorbed and unified from `biblioteca-sync/server/reading_stats.py` into Lumbre.
"""
from __future__ import annotations

import json
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

_DEVICE_RE = re.compile(r'[^A-Za-z0-9._-]+')
VALID_QUEUE_STATUSES = frozenset({'pending', 'delivered', 'downloaded', 'failed', 'cancelled'})


def sanitize_device_name(raw: str | None) -> str:
    """Normalize a device identifier to safe ASCII characters (max 48 chars)."""
    if not isinstance(raw, str):
        return 'unknown'
    cleaned = _DEVICE_RE.sub('-', raw.strip()).strip('-._')
    return cleaned[:48] if cleaned else 'unknown'


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _parse_iso_utc(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp into UTC, treating naive strings as UTC."""
    text = str(value or '').strip()
    if not text:
        return None
    if text.endswith(('Z', 'z')):
        text = text[:-1] + '+00:00'
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _make_book_key(md5_or_id: str, title: str, authors: str = '') -> str:
    m = (md5_or_id or '').strip().lower()
    if m:
        return m
    return f'title:{(title or "").strip().lower()}|{(authors or "").strip().lower()}'


def register_device(
    conn: Any,
    device_id: str,
    name: str | None = None,
    platform: str = 'unknown',
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    dev_id = sanitize_device_name(device_id)
    dev_name = str(name or dev_id).strip()[:80] or dev_id
    plat = str(platform or 'unknown').strip()[:32]
    meta_json = json.dumps(metadata or {}, ensure_ascii=False)[:4000]
    now = _utc_now()
    conn.execute(
        '''
        INSERT INTO sync_devices (device_id, name, platform, last_sync, metadata_json)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(device_id) DO UPDATE SET
            name=excluded.name,
            platform=CASE WHEN excluded.platform != 'unknown' THEN excluded.platform ELSE sync_devices.platform END,
            last_sync=excluded.last_sync,
            metadata_json=CASE WHEN excluded.metadata_json != '{}' THEN excluded.metadata_json ELSE sync_devices.metadata_json END
        ''',
        (dev_id, dev_name, plat, now, meta_json),
    )
    row = conn.execute(
        'SELECT device_id, name, platform, last_sync, books_count, events_count, metadata_json '
        'FROM sync_devices WHERE device_id = ?',
        (dev_id,),
    ).fetchone()
    return _device_row(row)


def _device_row(row: Any) -> dict[str, Any]:
    try:
        meta = json.loads(row[6] or '{}')
    except (TypeError, ValueError):
        meta = {}
    return {
        'device_id': row[0],
        'name': row[1],
        'platform': row[2],
        'last_sync': row[3],
        'books_count': int(row[4] or 0),
        'events_count': int(row[5] or 0),
        'metadata': meta,
    }


def list_devices(conn: Any) -> list[dict[str, Any]]:
    rows = conn.execute(
        'SELECT device_id, name, platform, last_sync, books_count, events_count, metadata_json '
        'FROM sync_devices ORDER BY last_sync DESC'
    ).fetchall()
    return [_device_row(r) for r in rows]


def enqueue_book_for_device(
    conn: Any,
    device_id: str,
    book_id: str,
    title: str,
    transport: str = 'native',
) -> dict[str, Any]:
    dev_id = sanitize_device_name(device_id)
    if not isinstance(book_id, str) or not book_id.strip():
        raise ValueError('Identificador de libro inválido.')
    safe_title = str(title or book_id).strip()[:200]
    safe_transport = str(transport or 'native').strip()[:32]
    now = _utc_now()

    # Ensure device exists in registry
    existing_dev = conn.execute(
        'SELECT 1 FROM sync_devices WHERE device_id = ?',
        (dev_id,),
    ).fetchone()
    if not existing_dev:
        register_device(conn, dev_id, name=dev_id, platform='unknown')

    # Deduplicate identical pending queue items
    dup = conn.execute(
        "SELECT id, device_id, book_id, title, status, transport, created_at, updated_at "
        "FROM device_queue WHERE device_id = ? AND book_id = ? AND status = 'pending'",
        (dev_id, book_id),
    ).fetchone()
    if dup:
        return _queue_row(dup)

    item_id = uuid.uuid4().hex
    conn.execute(
        '''
        INSERT INTO device_queue (id, device_id, book_id, title, status, transport, created_at, updated_at)
        VALUES (?, ?, ?, ?, 'pending', ?, ?, ?)
        ''',
        (item_id, dev_id, book_id, safe_title, safe_transport, now, now),
    )
    row = conn.execute(
        'SELECT id, device_id, book_id, title, status, transport, created_at, updated_at '
        'FROM device_queue WHERE id = ?',
        (item_id,),
    ).fetchone()
    return _queue_row(row)


def _queue_row(row: Any) -> dict[str, Any]:
    return {
        'id': row[0],
        'device_id': row[1],
        'book_id': row[2],
        'title': row[3],
        'status': row[4],
        'transport': row[5],
        'created_at': row[6],
        'updated_at': row[7],
    }


def list_device_queue(conn: Any, device_id: str, status: str | None = None) -> list[dict[str, Any]]:
    dev_id = sanitize_device_name(device_id)
    if status:
        rows = conn.execute(
            'SELECT id, device_id, book_id, title, status, transport, created_at, updated_at '
            'FROM device_queue WHERE device_id = ? AND status = ? ORDER BY created_at DESC',
            (dev_id, status),
        ).fetchall()
    else:
        rows = conn.execute(
            'SELECT id, device_id, book_id, title, status, transport, created_at, updated_at '
            'FROM device_queue WHERE device_id = ? ORDER BY created_at DESC',
            (dev_id,),
        ).fetchall()
    return [_queue_row(r) for r in rows]


def update_queue_item(conn: Any, device_id: str, item_id: str, status: str) -> bool:
    dev_id = sanitize_device_name(device_id)
    if status not in VALID_QUEUE_STATUSES:
        raise ValueError('Estado de cola inválido.')
    cur = conn.execute(
        'UPDATE device_queue SET status = ?, updated_at = ? WHERE id = ? AND device_id = ?',
        (status, _utc_now(), item_id, dev_id),
    )
    return cur.rowcount > 0


def _latest_book_state(conn: Any, book_id: str) -> dict[str, Any] | None:
    """Return the winning sync_state row for book_id across all devices (LWW in UTC)."""
    rows = conn.execute(
        'SELECT book_id, device_id, position, page, percent, updated_at '
        'FROM sync_state WHERE book_id = ?',
        (book_id,),
    ).fetchall()
    if not rows:
        return None

    def _sort_key(row: Any) -> tuple[Any, ...]:
        dt = _parse_iso_utc(row[5])
        pos = int(row[2] or 0)
        dev_id = str(row[1] or '')
        if dt is not None:
            return (1, dt, pos, dev_id)
        return (0, str(row[5] or ''), pos, dev_id)

    return _state_row(max(rows, key=_sort_key))


def sync_reading_state(
    conn: Any,
    book_id: str,
    device_id: str,
    position: int,
    page: int = 1,
    percent: float = 0.0,
    updated_at: str | None = None,
) -> dict[str, Any]:
    if not isinstance(book_id, str) or not book_id.strip():
        raise ValueError('Identificador de libro inválido.')
    dev_id = sanitize_device_name(device_id)
    pos = max(0, int(position or 0))
    pg = max(1, int(page or 1))
    pct = round(max(0.0, min(100.0, float(percent or 0.0))), 2)
    ts = str(updated_at or _utc_now()).strip()[:64]

    existing = conn.execute(
        'SELECT updated_at FROM sync_state WHERE book_id = ? AND device_id = ?',
        (book_id, dev_id),
    ).fetchone()
    if existing:
        existing_dt = _parse_iso_utc(existing[0])
        incoming_dt = _parse_iso_utc(ts)
        is_older = (
            existing_dt > incoming_dt
            if existing_dt is not None and incoming_dt is not None
            else str(existing[0]) > ts
        )
        if is_older:
            # Keep newer state (last-write-wins by parsed UTC timestamp)
            row = conn.execute(
                'SELECT book_id, device_id, position, page, percent, updated_at '
                'FROM sync_state WHERE book_id = ? AND device_id = ?',
                (book_id, dev_id),
            ).fetchone()
            return _state_row(row)

    conn.execute(
        '''
        INSERT INTO sync_state (book_id, device_id, position, page, percent, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(book_id, device_id) DO UPDATE SET
            position=excluded.position,
            page=excluded.page,
            percent=excluded.percent,
            updated_at=excluded.updated_at
        ''',
        (book_id, dev_id, pos, pg, pct, ts),
    )
    # Mirror winning progress across all devices into `books` when book exists locally
    latest = _latest_book_state(conn, book_id)
    if latest is not None:
        conn.execute('UPDATE books SET position = ? WHERE id = ?', (latest['position'], book_id))
    return {
        'book_id': book_id,
        'device_id': dev_id,
        'position': pos,
        'page': pg,
        'percent': pct,
        'updated_at': ts,
    }


def _state_row(row: Any) -> dict[str, Any]:
    return {
        'book_id': row[0],
        'device_id': row[1],
        'position': int(row[2] or 0),
        'page': int(row[3] or 1),
        'percent': float(row[4] or 0.0),
        'updated_at': row[5],
    }


def get_reading_states(
    conn: Any,
    book_id: str | None = None,
    device_id: str | None = None,
) -> list[dict[str, Any]]:
    clauses = []
    params: list[Any] = []
    if book_id:
        clauses.append('book_id = ?')
        params.append(book_id)
    if device_id:
        clauses.append('device_id = ?')
        params.append(sanitize_device_name(device_id))
    where = ('WHERE ' + ' AND '.join(clauses)) if clauses else ''
    rows = conn.execute(
        f'SELECT book_id, device_id, position, page, percent, updated_at '
        f'FROM sync_state {where} ORDER BY updated_at DESC',
        params,
    ).fetchall()
    return [_state_row(r) for r in rows]


def ingest_stats(conn: Any, payload: dict[str, Any]) -> dict[str, int]:
    """Idempotently ingest books and page_events stats from a device."""
    device = sanitize_device_name(payload.get('device') or payload.get('device_id'))
    books = payload.get('books') or []
    events = payload.get('page_events') or payload.get('events') or []
    if not isinstance(books, list) or not isinstance(events, list):
        raise ValueError('Formato de estadísticas inválido.')

    books_upserted = 0
    for item in books[:500]:
        if not isinstance(item, dict):
            continue
        title = str(item.get('title') or '').strip()[:200]
        authors = str(item.get('authors') or '').strip()[:200]
        book_id = str(item.get('book_id') or item.get('md5') or '').strip()
        key = _make_book_key(item.get('book_key') or book_id, title, authors)
        pages = max(0, int(item.get('pages') or 0))
        cur_page = max(0, int(item.get('current_page') or 0))
        pct = round(max(0.0, min(100.0, float(item.get('percent_finished') or 0.0))), 2)
        total_time = max(0, int(item.get('total_read_time') or item.get('total_read_seconds') or 0))
        total_pages = max(0, int(item.get('total_read_pages') or 0))
        last_open = max(0, int(item.get('last_open') or time.time()))
        conn.execute(
            '''
            INSERT INTO reading_stats_books
            (book_key, book_id, title, authors, pages, current_page, percent_finished,
             total_read_time, total_read_pages, last_open, last_device)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(book_key) DO UPDATE SET
                title=CASE WHEN excluded.title != '' THEN excluded.title ELSE reading_stats_books.title END,
                authors=CASE WHEN excluded.authors != '' THEN excluded.authors ELSE reading_stats_books.authors END,
                pages=MAX(reading_stats_books.pages, excluded.pages),
                current_page=CASE WHEN excluded.last_open >= reading_stats_books.last_open THEN excluded.current_page ELSE reading_stats_books.current_page END,
                percent_finished=MAX(reading_stats_books.percent_finished, excluded.percent_finished),
                total_read_time=MAX(reading_stats_books.total_read_time, excluded.total_read_time),
                total_read_pages=MAX(reading_stats_books.total_read_pages, excluded.total_read_pages),
                last_open=MAX(reading_stats_books.last_open, excluded.last_open),
                last_device=CASE WHEN excluded.last_open >= reading_stats_books.last_open THEN excluded.last_device ELSE reading_stats_books.last_device END
            ''',
            (key, book_id, title, authors, pages, cur_page, pct, total_time, total_pages, last_open, device),
        )
        books_upserted += 1

    events_added = 0
    for ev in events[:5000]:
        if not isinstance(ev, dict):
            continue
        key = _make_book_key(ev.get('book_key') or ev.get('book_id') or ev.get('md5') or '', ev.get('title', ''), ev.get('authors', ''))
        page = max(0, int(ev.get('page') or 0))
        start_time = int(ev.get('start_time') or 0)
        duration = max(0, int(ev.get('duration') or 0))
        if start_time <= 0:
            continue
        cur = conn.execute(
            '''
            INSERT INTO reading_page_events (book_key, device, page, start_time, duration)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(book_key, page, start_time) DO UPDATE SET
                duration = MAX(reading_page_events.duration, excluded.duration)
            WHERE excluded.duration > reading_page_events.duration
            ''',
            (key, device, page, start_time, duration),
        )
        events_added += cur.rowcount

    register_device(conn, device, name=device, platform=str(payload.get('platform') or 'unknown'))
    conn.execute(
        'UPDATE sync_devices SET books_count = ?, events_count = ? WHERE device_id = ?',
        (
            conn.execute('SELECT COUNT(*) FROM reading_stats_books WHERE last_device = ?', (device,)).fetchone()[0],
            conn.execute('SELECT COUNT(*) FROM reading_page_events WHERE device = ?', (device,)).fetchone()[0],
            device,
        ),
    )
    return {'device': device, 'books_upserted': books_upserted, 'events_added': events_added}


def _compute_streak(day_seconds: dict[str, int], today: Any) -> int:
    streak = 0
    cursor = today
    if day_seconds.get(cursor.isoformat(), 0) <= 0:
        cursor = cursor - timedelta(days=1)
    while day_seconds.get(cursor.isoformat(), 0) > 0:
        streak += 1
        cursor = cursor - timedelta(days=1)
    return streak


def get_stats_summary(conn: Any, days: int = 30, device: str | None = None) -> dict[str, Any]:
    clamped_days = max(1, min(365, int(days or 30)))
    device_filter = sanitize_device_name(device) if device else None
    today = datetime.now(timezone.utc).date()
    window_days = max(clamped_days, 30)
    cutoff_ts = int(
        (datetime(today.year, today.month, today.day, tzinfo=timezone.utc) - timedelta(days=window_days)).timestamp()
    )

    if device_filter:
        ev_rows = conn.execute(
            'SELECT start_time, duration, book_key, page FROM reading_page_events WHERE device = ? AND start_time >= ?',
            (device_filter, cutoff_ts),
        ).fetchall()
    else:
        ev_rows = conn.execute(
            'SELECT start_time, duration, book_key, page FROM reading_page_events WHERE start_time >= ?',
            (cutoff_ts,),
        ).fetchall()

    day_seconds: dict[str, int] = {}
    day_pages: dict[str, set[tuple[str, int]]] = {}
    for r in ev_rows:
        d_str = datetime.fromtimestamp(int(r[0]), tz=timezone.utc).date().isoformat()
        day_seconds[d_str] = day_seconds.get(d_str, 0) + int(r[1] or 0)
        day_pages.setdefault(d_str, set()).add((str(r[2]), int(r[3] or 0)))

    daily = [
        {
            'date': (today - timedelta(days=offset)).isoformat(),
            'seconds': day_seconds.get((today - timedelta(days=offset)).isoformat(), 0),
            'pages': len(day_pages.get((today - timedelta(days=offset)).isoformat(), set())),
        }
        for offset in range(clamped_days - 1, -1, -1)
    ]

    book_rows = conn.execute(
        'SELECT book_key, book_id, title, authors, pages, current_page, percent_finished, '
        'total_read_time, total_read_pages, last_open, last_device '
        'FROM reading_stats_books ORDER BY last_open DESC, title ASC'
    ).fetchall()

    books_out = []
    total_read_seconds = 0
    total_read_pages = 0
    finished_books = 0
    for r in book_rows:
        if device_filter and str(r[10]) != device_filter:
            continue
        pct = float(r[6] or 0.0)
        secs = int(r[7] or 0)
        pgs = int(r[8] or 0)
        total_read_seconds += secs
        total_read_pages += pgs
        if pct >= 98.0:
            finished_books += 1
        books_out.append({
            'book_key': r[0],
            'book_id': r[1],
            'title': r[2],
            'authors': r[3],
            'pages': int(r[4] or 0),
            'current_page': int(r[5] or 0),
            'percent_finished': round(pct, 1),
            'total_read_seconds': secs,
            'total_read_pages': pgs,
            'last_open': int(r[9] or 0),
            'last_device': r[10],
        })

    if device_filter:
        active_rows = conn.execute(
            "SELECT date(start_time, 'unixepoch') FROM reading_page_events "
            "WHERE device = ? AND start_time > 0 AND duration > 0 "
            "GROUP BY date(start_time, 'unixepoch')",
            (device_filter,),
        ).fetchall()
    else:
        active_rows = conn.execute(
            "SELECT date(start_time, 'unixepoch') FROM reading_page_events "
            "WHERE start_time > 0 AND duration > 0 "
            "GROUP BY date(start_time, 'unixepoch')"
        ).fetchall()
    active_days = {str(r[0]): 1 for r in active_rows if r[0]}

    return {
        'total_books': len(books_out),
        'finished_books': finished_books,
        'in_progress_books': len(books_out) - finished_books,
        'total_read_seconds': total_read_seconds,
        'total_read_pages': total_read_pages,
        'today_seconds': day_seconds.get(today.isoformat(), 0),
        'last_7_days_seconds': sum(day_seconds.get((today - timedelta(days=i)).isoformat(), 0) for i in range(7)),
        'last_30_days_seconds': sum(day_seconds.get((today - timedelta(days=i)).isoformat(), 0) for i in range(30)),
        'streak_days': _compute_streak(active_days, today),
        'daily': daily,
        'devices': list_devices(conn),
        'books': books_out,
    }
