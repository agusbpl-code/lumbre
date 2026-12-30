"""Built-in OPDS 1.2 Atom catalog, OpenSearch descriptor, safe download and cover extraction (stdlib only).

Absorbed and unified from `biblioteca-sync/server/server.py` into Lumbre.
"""
from __future__ import annotations

import hashlib
import mimetypes
import os
import posixpath
import stat
import tempfile
import threading
import time
import zipfile
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, unquote
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

import shelf

BOOK_EXTENSIONS = frozenset({'.epub', '.pdf', '.azw3', '.mobi', '.fb2', '.djvu', '.cbz', '.cbr'})
MIME_MAP = {
    '.epub': 'application/epub+zip',
    '.pdf': 'application/pdf',
    '.mobi': 'application/x-mobipocket-ebook',
    '.azw3': 'application/vnd.amazon.ebook',
    '.fb2': 'application/x-fictionbook+xml',
    '.djvu': 'image/vnd.djvu',
    '.cbz': 'application/vnd.comicbook+zip',
    '.cbr': 'application/vnd.comicbook-rar',
}
_DEFAULT_THUMB_MIME = {
    '.pdf': 'image/png',
    '.epub': 'image/jpeg',
}

CATALOG_CACHE_TTL = 2.0
MAX_FEED_CACHE_ENTRIES = 128
MAX_COVER_CACHE_ENTRIES = 64
MAX_COVER_CACHE_BYTES = 16 * 1024 * 1024
NEGATIVE_COVER_TTL = 30.0
MAX_NEGATIVE_COVER_ENTRIES = 256

_CATALOG_LOCK = threading.Lock()
_CATALOG_CACHE: dict[str, tuple[float, int, list[tuple[dict[str, Any], tuple[str, int, int]]]]] = {}
_FEED_CACHE: OrderedDict[tuple[str, str, str, str], tuple[float, int, bytes]] = OrderedDict()

_COVER_CACHE_LOCK = threading.Lock()
_COVER_CACHE: OrderedDict[tuple[str, int, int], tuple[bytes, str]] = OrderedDict()
_COVER_CACHE_BYTES = 0
_NEGATIVE_COVER_CACHE: OrderedDict[tuple[str, int, int], float] = OrderedDict()


def clear_caches() -> None:
    """Clear in-memory cover, catalog, and OPDS feed caches."""
    global _COVER_CACHE_BYTES
    with _COVER_CACHE_LOCK:
        _COVER_CACHE.clear()
        _COVER_CACHE_BYTES = 0
        _NEGATIVE_COVER_CACHE.clear()
    with _CATALOG_LOCK:
        _CATALOG_CACHE.clear()
        _FEED_CACHE.clear()


def _cover_ram_get(key: tuple[str, int, int]) -> tuple[bytes, str] | None:
    with _COVER_CACHE_LOCK:
        hit = _COVER_CACHE.get(key)
        if hit is not None:
            _COVER_CACHE.move_to_end(key)
        return hit


def _cover_ram_put(key: tuple[str, int, int], data: bytes, mime: str) -> None:
    global _COVER_CACHE_BYTES
    size = len(data)
    if size > MAX_COVER_CACHE_BYTES or MAX_COVER_CACHE_ENTRIES <= 0:
        return
    with _COVER_CACHE_LOCK:
        _NEGATIVE_COVER_CACHE.pop(key, None)
        old = _COVER_CACHE.pop(key, None)
        if old is not None:
            _COVER_CACHE_BYTES -= len(old[0])
        _COVER_CACHE[key] = (data, mime)
        _COVER_CACHE_BYTES += size
        while len(_COVER_CACHE) > MAX_COVER_CACHE_ENTRIES or _COVER_CACHE_BYTES > MAX_COVER_CACHE_BYTES:
            _, (evicted_data, _) = _COVER_CACHE.popitem(last=False)
            _COVER_CACHE_BYTES -= len(evicted_data)


def _cover_neg_hit(key: tuple[str, int, int]) -> bool:
    now = time.monotonic()
    with _COVER_CACHE_LOCK:
        exp = _NEGATIVE_COVER_CACHE.get(key)
        if exp is None:
            return False
        if now < exp:
            _NEGATIVE_COVER_CACHE.move_to_end(key)
            return True
        _NEGATIVE_COVER_CACHE.pop(key, None)
        return False


def _cover_neg_put(key: tuple[str, int, int]) -> None:
    if NEGATIVE_COVER_TTL <= 0 or MAX_NEGATIVE_COVER_ENTRIES <= 0:
        return
    exp = time.monotonic() + NEGATIVE_COVER_TTL
    with _COVER_CACHE_LOCK:
        _NEGATIVE_COVER_CACHE[key] = exp
        _NEGATIVE_COVER_CACHE.move_to_end(key)
        while len(_NEGATIVE_COVER_CACHE) > MAX_NEGATIVE_COVER_ENTRIES:
            _NEGATIVE_COVER_CACHE.popitem(last=False)


def resolve_library_file(library_dir: Path | str, raw_rel: str) -> Path:
    """Safely resolve a relative path inside `library_dir`, blocking traversal, hidden files and symlinks."""
    rel = unquote(raw_rel or '').replace('\\', '/').lstrip('/')
    parts = [p for p in rel.split('/') if p]
    if not parts or any(p in ('.', '..') or p.startswith('.') or p.lower().endswith('.sdr') for p in parts):
        raise ValueError('Ruta de biblioteca inválida.')
    base = Path(library_dir).resolve()
    candidate = base.joinpath(*parts)
    if candidate.is_symlink() or not shelf.contained(base, candidate):
        raise ValueError('Acceso fuera de la biblioteca.')
    if not candidate.is_file():
        raise FileNotFoundError('Archivo no encontrado.')
    return candidate


def _list_library_entries(
    base: Path,
) -> tuple[int, list[tuple[dict[str, Any], tuple[str, int, int]]]] | None:
    try:
        dir_st = base.stat()
    except OSError:
        return None
    if not stat.S_ISDIR(dir_st.st_mode):
        return None
    dir_mtime_ns = dir_st.st_mtime_ns
    base_key = str(base)
    now = time.monotonic()
    with _CATALOG_LOCK:
        cached = _CATALOG_CACHE.get(base_key)
        if cached is not None and cached[1] == dir_mtime_ns and (now - cached[0]) < CATALOG_CACHE_TTL:
            return dir_mtime_ns, cached[2]

    entries: list[tuple[dict[str, Any], tuple[str, int, int]]] = []
    for path in sorted(shelf.candidates(base, extensions=BOOK_EXTENSIONS)):
        rel = path.relative_to(base).as_posix()
        try:
            st = path.stat()
        except OSError:
            continue
        item = {
            'rel': rel,
            'title': path.stem,
            'ext': path.suffix.lower(),
            'mime': MIME_MAP.get(path.suffix.lower(), 'application/octet-stream'),
            'size': st.st_size,
            'mtime': int(st.st_mtime),
        }
        entries.append((item, (str(path), st.st_mtime_ns, st.st_size)))

    with _CATALOG_LOCK:
        _CATALOG_CACHE[base_key] = (now, dir_mtime_ns, entries)
    return dir_mtime_ns, entries


def list_library_books(library_dir: Path | str, query: str = '') -> list[dict[str, Any]]:
    base = Path(library_dir).resolve()
    res = _list_library_entries(base)
    if res is None:
        return []
    _dir_mtime_ns, entries = res
    needle = (query or '').strip().lower()
    if not needle:
        return [dict(item) for item, _ in entries]
    return [dict(item) for item, _ in entries if needle in item['rel'].lower()]


def build_opensearch_xml(base_url: str = '') -> bytes:
    prefix = base_url.rstrip('/')
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<OpenSearchDescription xmlns="http://a9.com/-/spec/opensearch/1.1/">\n'
        '  <ShortName>Lumbre</ShortName>\n'
        '  <Description>Buscar libros en Lumbre</Description>\n'
        f'  <Url type="application/atom+xml;profile=opds-catalog" '
        f'template="{escape(prefix)}/opds/search?q={{searchTerms}}"/>\n'
        '</OpenSearchDescription>\n'
    )
    return xml.encode('utf-8')


def _read_cover_disk_mime(cache_dir: Path, ckey: tuple[str, int, int]) -> str | None:
    cache_key = f'{ckey[0]}:{ckey[1]}:{ckey[2]}'.encode('utf-8')
    cache_path = cache_dir / f'{hashlib.sha256(cache_key).hexdigest()}.cover'
    try:
        with cache_path.open('rb') as fh:
            header = fh.read(64)
    except OSError:
        return None
    sep = header.find(b'\n')
    if sep <= 0:
        return None
    mime = header[:sep].decode('ascii', errors='ignore').strip()
    return mime if mime.startswith('image/') else None


def _infer_thumbnail_mime(
    item: dict[str, Any],
    ckey: tuple[str, int, int],
    cover_cache_dir: Path | None = None,
) -> str:
    cover_hit = _cover_ram_get(ckey)
    if cover_hit is not None:
        return cover_hit[1]
    if cover_cache_dir is not None:
        disk_mime = _read_cover_disk_mime(cover_cache_dir, ckey)
        if disk_mime is not None:
            return disk_mime
    return _DEFAULT_THUMB_MIME.get(item['ext'], 'image/png')


def build_opds_feed(
    library_dir: Path | str,
    base_url: str = '',
    title: str = 'Lumbre Biblioteca',
    query: str = '',
    cover_cache_dir: Path | str | None = None,
) -> bytes:
    base = Path(library_dir).resolve()
    cover_dir = Path(cover_cache_dir) if cover_cache_dir is not None else None
    prefix = base_url.rstrip('/')
    query_val = query or ''
    feed_key = (str(base), prefix, title, query_val)
    try:
        dir_st = base.stat()
        dir_mtime_ns: int | None = dir_st.st_mtime_ns if stat.S_ISDIR(dir_st.st_mode) else None
    except OSError:
        dir_mtime_ns = None

    now_mono = time.monotonic()
    if dir_mtime_ns is not None:
        with _CATALOG_LOCK:
            cached = _FEED_CACHE.get(feed_key)
            if cached is not None and cached[1] == dir_mtime_ns and (now_mono - cached[0]) < CATALOG_CACHE_TTL:
                _FEED_CACHE.move_to_end(feed_key)
                return cached[2]

    res = _list_library_entries(base)
    entries = res[1] if res is not None else []
    actual_mtime_ns = res[0] if res is not None else None
    needle = query_val.strip().lower()
    filtered = [(item, ckey) for item, ckey in entries if not needle or needle in item['rel'].lower()]

    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    feed_id = f'urn:lumbre:opds:{escape(query_val or "root")}'
    self_href = f'{prefix}/opds/search?q={quote(query_val, safe="")}' if query_val else f'{prefix}/opds'
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<feed xmlns="http://www.w3.org/2005/Atom" '
        'xmlns:opds="http://opds-spec.org/2010/catalog">',
        f'  <id>{feed_id}</id>',
        f'  <title>{escape(title)}</title>',
        f'  <updated>{now}</updated>',
        '  <author><name>Lumbre</name></author>',
        f'  <link rel="self" href="{escape(self_href)}" '
        'type="application/atom+xml;profile=opds-catalog;kind=acquisition"/>',
        f'  <link rel="start" href="{escape(prefix)}/opds" '
        'type="application/atom+xml;profile=opds-catalog;kind=acquisition"/>',
        f'  <link rel="search" href="{escape(prefix)}/opds/opensearch.xml" '
        'type="application/opensearchdescription+xml"/>',
    ]
    for item, ckey in filtered:
        rel_q = quote(item['rel'], safe='/')
        updated = datetime.fromtimestamp(item['mtime'], tz=timezone.utc).replace(microsecond=0).isoformat()
        thumb_mime = _infer_thumbnail_mime(item, ckey, cover_cache_dir=cover_dir)
        lines.extend([
            '  <entry>',
            f'    <id>urn:lumbre:book:{escape(rel_q)}</id>',
            f'    <title>{escape(item["title"])}</title>',
            f'    <updated>{updated}</updated>',
            f'    <link rel="http://opds-spec.org/acquisition" '
            f'href="{escape(prefix)}/download/{escape(rel_q)}" '
            f'type="{escape(item["mime"])}"/>',
            f'    <link rel="http://opds-spec.org/image/thumbnail" '
            f'href="{escape(prefix)}/cover/{escape(rel_q)}" '
            f'type="{escape(thumb_mime)}"/>',
            '  </entry>',
        ])
    lines.append('</feed>')
    payload = ('\n'.join(lines) + '\n').encode('utf-8')
    if actual_mtime_ns is not None:
        with _CATALOG_LOCK:
            _FEED_CACHE[feed_key] = (now_mono, actual_mtime_ns, payload)
            _FEED_CACHE.move_to_end(feed_key)
            while len(_FEED_CACHE) > MAX_FEED_CACHE_ENTRIES:
                _FEED_CACHE.popitem(last=False)
    return payload


MAX_COVER_BYTES = 5 * 1024 * 1024


def extract_epub_cover(file_path: Path) -> tuple[bytes, str] | None:
    """Extract cover image (bytes, mime) from an EPUB if present."""
    try:
        with zipfile.ZipFile(file_path) as zf:
            names = set(zf.namelist())
            if 'META-INF/container.xml' not in names:
                return None
            container = ET.fromstring(zf.read('META-INF/container.xml'))
            root = container.find('.//{*}rootfile')
            if root is None or 'full-path' not in root.attrib:
                return None
            opf_path = root.attrib['full-path']
            if opf_path not in names:
                return None
            package = ET.fromstring(zf.read(opf_path))
            manifest: dict[str, tuple[str, str]] = {}
            cover_id = ''
            for item in package.findall('./{*}manifest/{*}item'):
                iid = item.attrib.get('id', '')
                href = item.attrib.get('href', '')
                mtype = item.attrib.get('media-type', '')
                props = item.attrib.get('properties', '')
                manifest[iid] = (href, mtype)
                if 'cover-image' in props and mtype.startswith('image/'):
                    cover_id = iid
            if not cover_id:
                for meta in package.findall('./{*}metadata/{*}meta'):
                    if meta.attrib.get('name') == 'cover':
                        cover_id = meta.attrib.get('content', '')
                        break
            if cover_id and cover_id in manifest:
                href, mtype = manifest[cover_id]
                entry = posixpath.normpath(posixpath.join(posixpath.dirname(opf_path), unquote(href)))
                if entry in names:
                    if zf.getinfo(entry).file_size > MAX_COVER_BYTES:
                        return None
                    data = zf.read(entry)
                    if len(data) <= MAX_COVER_BYTES:
                        mime = mtype or mimetypes.guess_type(entry)[0] or 'image/jpeg'
                        return data, mime
    except (zipfile.BadZipFile, ET.ParseError, KeyError, OSError):
        return None
    return None


def cover_cache_path(cache_dir: Path | str, file_path: Path) -> Path:
    """Compute a deterministic cache file path keyed by resolved path, mtime_ns, and size."""
    st = file_path.stat()
    key = f'{file_path.resolve()}:{st.st_mtime_ns}:{st.st_size}'.encode('utf-8')
    return Path(cache_dir) / f'{hashlib.sha256(key).hexdigest()}.cover'


def _write_atomic(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix='.cover-', suffix='.tmp')
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, 'wb') as fh:
            fh.write(payload)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def cached_cover(
    cache_dir: Path | str,
    file_path: Path,
    render_pdf_page1: Callable[[Path], bytes] | None = None,
) -> tuple[bytes, str] | None:
    """Extract a book cover and cache it in a bounded RAM LRU and atomically on disk."""
    try:
        resolved = file_path.resolve()
        st = resolved.stat()
        ram_key = (str(resolved), st.st_mtime_ns, st.st_size)
    except OSError:
        return extract_cover(file_path, render_pdf_page1=render_pdf_page1)

    ram_hit = _cover_ram_get(ram_key)
    if ram_hit is not None:
        return ram_hit
    if _cover_neg_hit(ram_key):
        return None

    cache_key = f'{ram_key[0]}:{ram_key[1]}:{ram_key[2]}'.encode('utf-8')
    cache_path = Path(cache_dir) / f'{hashlib.sha256(cache_key).hexdigest()}.cover'

    try:
        raw = cache_path.read_bytes()
        sep = raw.find(b'\n')
        if sep > 0:
            mime = raw[:sep].decode('ascii', errors='ignore').strip() or 'image/png'
            data = raw[sep + 1:]
            if data:
                _cover_ram_put(ram_key, data, mime)
                return data, mime
    except OSError:
        pass

    result = extract_cover(file_path, render_pdf_page1=render_pdf_page1)
    if not result:
        if render_pdf_page1 is not None or file_path.suffix.lower() != '.pdf':
            _cover_neg_put(ram_key)
        return None
    data, mime = result
    try:
        _write_atomic(cache_path, mime.encode('ascii', errors='ignore') + b'\n' + data)
    except OSError:
        pass
    _cover_ram_put(ram_key, data, mime)
    return data, mime


def extract_cover(
    file_path: Path,
    render_pdf_page1: Callable[[Path], bytes] | None = None,
) -> tuple[bytes, str] | None:
    ext = file_path.suffix.lower()
    if ext == '.epub':
        return extract_epub_cover(file_path)
    if ext == '.pdf' and render_pdf_page1 is not None:
        try:
            png = render_pdf_page1(file_path)
            if png:
                return png, 'image/png'
        except Exception:
            return None
    return None
