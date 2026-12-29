"""Built-in OPDS 1.2 Atom catalog, OpenSearch descriptor, safe download and cover extraction (stdlib only).

Absorbed and unified from `biblioteca-sync/server/server.py` into Lumbre.
"""
from __future__ import annotations

import hashlib
import mimetypes
import os
import posixpath
import tempfile
import zipfile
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


def list_library_books(library_dir: Path | str, query: str = '') -> list[dict[str, Any]]:
    base = Path(library_dir).resolve()
    if not base.is_dir():
        return []
    needle = (query or '').strip().lower()
    items: list[dict[str, Any]] = []
    for path in sorted(shelf.candidates(base)):
        if path.suffix.lower() not in BOOK_EXTENSIONS:
            continue
        rel = path.relative_to(base).as_posix()
        if needle and needle not in rel.lower():
            continue
        try:
            st = path.stat()
        except OSError:
            continue
        items.append({
            'rel': rel,
            'title': path.stem,
            'ext': path.suffix.lower(),
            'mime': MIME_MAP.get(path.suffix.lower(), 'application/octet-stream'),
            'size': st.st_size,
            'mtime': int(st.st_mtime),
        })
    return items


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


def build_opds_feed(
    library_dir: Path | str,
    base_url: str = '',
    title: str = 'Lumbre Biblioteca',
    query: str = '',
) -> bytes:
    prefix = base_url.rstrip('/')
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    books = list_library_books(library_dir, query=query)
    feed_id = f'urn:lumbre:opds:{escape(query or "root")}'
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<feed xmlns="http://www.w3.org/2005/Atom" '
        'xmlns:opds="http://opds-spec.org/2010/catalog">',
        f'  <id>{feed_id}</id>',
        f'  <title>{escape(title)}</title>',
        f'  <updated>{now}</updated>',
        '  <author><name>Lumbre</name></author>',
        f'  <link rel="self" href="{escape(prefix)}/opds" '
        'type="application/atom+xml;profile=opds-catalog;kind=acquisition"/>',
        f'  <link rel="start" href="{escape(prefix)}/opds" '
        'type="application/atom+xml;profile=opds-catalog;kind=acquisition"/>',
        f'  <link rel="search" href="{escape(prefix)}/opds/opensearch.xml" '
        'type="application/opensearchdescription+xml"/>',
    ]
    for item in books:
        rel_q = quote(item['rel'], safe='/')
        updated = datetime.fromtimestamp(item['mtime'], tz=timezone.utc).replace(microsecond=0).isoformat()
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
            'type="image/png"/>',
            '  </entry>',
        ])
    lines.append('</feed>')
    return ('\n'.join(lines) + '\n').encode('utf-8')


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
    """Extract a book cover and cache it atomically on disk keyed by path, mtime_ns, and size."""
    try:
        cache_path = cover_cache_path(cache_dir, file_path)
    except OSError:
        return extract_cover(file_path, render_pdf_page1=render_pdf_page1)

    try:
        raw = cache_path.read_bytes()
        sep = raw.find(b'\n')
        if sep > 0:
            mime = raw[:sep].decode('ascii', errors='ignore').strip() or 'image/png'
            data = raw[sep + 1:]
            if data:
                return data, mime
    except OSError:
        pass

    result = extract_cover(file_path, render_pdf_page1=render_pdf_page1)
    if not result:
        return None
    data, mime = result
    try:
        _write_atomic(cache_path, mime.encode('ascii', errors='ignore') + b'\n' + data)
    except OSError:
        pass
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
