"""Extract bounded, ordered text using Poppler or the EPUB spine."""
import hashlib
import io
import json
import os
import posixpath
import queue
import re
import struct
import subprocess
import tempfile
import threading
import unicodedata
import zipfile
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from html import unescape as html_unescape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree as ET

DEMO = [
    "Una pregunta cambia la forma de leer. Mientras escuchás una explicación sobre un tema nuevo, podés detenerte para pedir un ejemplo. Después, al volver al texto, es más fácil reconocer la idea en el pasaje original.",
    "La regresión logística estima una probabilidad. Para calcularla, primero combina las variables en una suma ponderada. Luego aplica la función sigmoide a esa suma.",
    "Por ejemplo, para estimar si un correo es spam, el modelo puede combinar el número de enlaces y la presencia de ciertas palabras. La sigmoide transforma el puntaje en un valor entre cero y uno.",
]


class XHTML(HTMLParser):
    HEADING_TAGS = frozenset({'h1', 'h2', 'h3', 'h4', 'h5', 'h6'})
    BLOCK_TAGS = frozenset({
        'p', 'li', 'div', 'section', 'article', 'header', 'footer',
        'aside', 'main', 'nav', 'figure', 'figcaption', 'caption',
        'dt', 'dd', 'blockquote', 'pre', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
    })

    def __init__(self):
        super().__init__()
        self.skip = 0
        self.parts = []
        self.blocks = []
        self._buf = []
        self._heading_depth = 0
        self._table_depth = 0
        self._table_rows = []
        self._current_row = None
        self._current_cell = None

    def _flush_text_block(self):
        if self._buf:
            text = ' '.join(''.join(self._buf).split())
            self._buf = []
            if text:
                block = {'text': text, 'block_type': 'text'}
                if self._heading_depth > 0:
                    block['heading'] = True
                self.blocks.append(block)

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style', 'head', 'svg'):
            self.skip += 1
            return
        if self.skip:
            return
        if tag == 'table':
            if self._table_depth == 0:
                self._flush_text_block()
                self._table_rows = []
                self._current_row = None
                self._current_cell = None
            self._table_depth += 1
            self.parts.append(' ')
            return
        if self._table_depth > 0:
            if tag == 'tr':
                if self._table_depth == 1:
                    self._current_row = []
                self.parts.append(' ')
            elif tag in ('th', 'td'):
                if self._table_depth == 1:
                    if self._current_row is None:
                        self._current_row = []
                    self._current_cell = []
            elif tag == 'br' and self._current_cell is not None:
                self._current_cell.append(' ')
                self.parts.append(' ')
            return
        if tag in self.HEADING_TAGS:
            self._flush_text_block()
            self._heading_depth += 1
            self.parts.append(' ')
        elif tag == 'br':
            self._buf.append(' ')
            self.parts.append(' ')
        elif tag in self.BLOCK_TAGS or tag == 'tr':
            self._flush_text_block()
            self.parts.append(' ')

    def handle_endtag(self, tag):
        if tag in ('script', 'style', 'head', 'svg'):
            self.skip = max(0, self.skip - 1)
            return
        if self.skip:
            return
        if self._table_depth > 0:
            if tag in ('th', 'td'):
                if self._table_depth == 1 and self._current_cell is not None:
                    cell = ' '.join(''.join(self._current_cell).split())
                    self._current_row.append(cell)
                    self._current_cell = None
                self.parts.append(' ')
            elif tag == 'tr':
                if self._table_depth == 1 and self._current_row is not None:
                    if self._current_cell is not None:
                        cell = ' '.join(''.join(self._current_cell).split())
                        self._current_row.append(cell)
                        self._current_cell = None
                    if any(self._current_row):
                        self._table_rows.append(self._current_row)
                    self._current_row = None
            elif tag == 'table':
                self._table_depth -= 1
                if self._table_depth == 0:
                    if self._current_row is not None:
                        if self._current_cell is not None:
                            cell = ' '.join(''.join(self._current_cell).split())
                            self._current_row.append(cell)
                        if any(self._current_row):
                            self._table_rows.append(self._current_row)
                    lines = [' | '.join(row) for row in self._table_rows if any(row)]
                    if lines:
                        self.blocks.append({'text': '\n'.join(lines), 'block_type': 'table'})
                    self._table_rows = []
                    self._current_row = None
                    self._current_cell = None
            return
        if tag in self.HEADING_TAGS:
            self._flush_text_block()
            self._heading_depth = max(0, self._heading_depth - 1)
            self.parts.append(' ')
        elif tag in self.BLOCK_TAGS or tag == 'td':
            self._flush_text_block()
            self.parts.append(' ')

    def handle_data(self, data):
        if self.skip:
            return
        self.parts.append(data)
        if self._table_depth > 0:
            if self._current_cell is not None:
                self._current_cell.append(data)
            elif self._table_depth > 1:
                return
        else:
            self._buf.append(data)

    def close(self):
        super().close()
        if self._table_depth > 0:
            if self._current_row is not None:
                if self._current_cell is not None:
                    cell = ' '.join(''.join(self._current_cell).split())
                    self._current_row.append(cell)
                if any(self._current_row):
                    self._table_rows.append(self._current_row)
            lines = [' | '.join(row) for row in self._table_rows if any(row)]
            if lines:
                self.blocks.append({'text': '\n'.join(lines), 'block_type': 'table'})
            self._table_depth = 0
            self._table_rows = []
            self._current_row = None
            self._current_cell = None
        self._flush_text_block()


def command(args, data=None, timeout=40):
    try:
        result = subprocess.run(args, input=data, capture_output=True, timeout=timeout, check=True)
    except FileNotFoundError as exc:
        raise ValueError(f'Falta instalar {args[0]}.') from exc
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f'{args[0]} no pudo procesar el archivo o el audio.') from exc
    return result.stdout


def _is_pdf_source(source):
    """Return True if `source` (Path, str, or bytes) starts with a `%PDF-` header."""
    if isinstance(source, (str, Path)):
        try:
            with open(source, 'rb') as fh:
                head = fh.read(1024)
                while head and not head.lstrip():
                    head = fh.read(1024)
            return head.lstrip().startswith(b'%PDF-')
        except OSError:
            return False
    return bool(source) and source.lstrip().startswith(b'%PDF-')


def _sha256_source(source):
    """Compute SHA-256 hex digest of a Path/str (streaming) or bytes."""
    digest = hashlib.sha256()
    if isinstance(source, (str, Path)):
        with open(source, 'rb') as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b''):
                digest.update(chunk)
        return digest.hexdigest()
    digest.update(source)
    return digest.hexdigest()


def _epub_parse_sections(source):
    """Parse EPUB spine sections into (title, plain_sections, structured_blocks)."""
    zip_target = source if isinstance(source, (str, Path)) else io.BytesIO(source)
    with zipfile.ZipFile(zip_target) as archive:
        entries = archive.infolist()
        if len(entries) > 10000 or sum(e.file_size for e in entries) > 200_000_000:
            raise ValueError('El EPUB supera los límites de descompresión.')
        if 'META-INF/encryption.xml' in archive.namelist():
            encrypted = ET.fromstring(archive.read('META-INF/encryption.xml'))
            methods = [node.get('Algorithm') for node in encrypted.findall('.//{*}EncryptionMethod')]
            if any(method not in ('http://www.idpf.org/2008/embedding', 'http://ns.adobe.com/pdf/enc#RC') for method in methods):
                raise ValueError('El EPUB contiene recursos cifrados.')
        container = ET.fromstring(archive.read('META-INF/container.xml'))
        root = container.find('.//{*}rootfile')
        if root is None:
            raise ValueError('No se encontró el índice del EPUB.')
        opf = root.attrib['full-path']
        package = ET.fromstring(archive.read(opf))
        manifest = {node.attrib['id']: node.attrib['href'] for node in package.findall('./{*}manifest/{*}item')}
        title = package.find('./{*}metadata/{*}title')
        sections = []
        block_sections = []
        for ref in package.findall('./{*}spine/{*}itemref'):
            if ref.get('linear') == 'no':
                continue
            link = urlsplit(manifest[ref.attrib['idref']])
            if link.scheme or link.netloc:
                continue
            entry = posixpath.normpath(posixpath.join(posixpath.dirname(opf), unquote(link.path)))
            html = XHTML()
            html.feed(archive.read(entry).decode('utf-8-sig', errors='replace'))
            html.close()
            sections.append(''.join(html.parts))
            block_sections.append(html.blocks)
        return (title.text or '') if title is not None else '', sections, block_sections


def epub_sections(source):
    title, sections, _ = _epub_parse_sections(source)
    return title, sections


_TABLE_CAPTION_RE = re.compile(r'^(?:table|tabla)\s+\d+\b', re.IGNORECASE)
_MULTI_COL_RE = re.compile(r'(?:\t|\s{2,})')
_NUMERIC_TOKEN_RE = re.compile(r'[-+]?\d+(?:[.,]\d+)?%?')
_PAGE_NUMBER_LINE_RE = re.compile(r'^\d{1,4}$')
_RUNNING_HEADER_LINE_RE = re.compile(
    r'^(?:\d{1,4}(?:\t|[ ]{2,})\S.*|\S.*(?:\t|[ ]{2,})\d{1,4})$'
)
_COMPOUND_PREFIXES = frozenset({
    'self', 'non', 'pre', 'post', 'co', 're', 'sub', 'multi', 'cross',
    'well', 'high', 'low', 'real', 'two', 'one', 'anti', 'inter', 'intra',
    'semi', 'meta', 'pseudo', 'quasi', 'over', 'under', 'counter',
})


_CID_SHIFT_ANOMALY_RE = re.compile(r'[(+%)*"]|[0-9][A-Z]|[A-Z][0-9]')
_CID_STANDALONE_T_RE = re.compile(r'(?<!\S)t(?!\S)')
_CID_ALLOWED_CHARS = frozenset(
    'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789.,:;-• '
)
_CID_VOWELS = frozenset('aeiouyAEIOUY')


def _repair_shifted_cid_line(line):
    body = line.rstrip('\r\n\f')
    ending = line[len(body):]
    if not body:
        return line

    # Replace control chars (< 32, e.g. \x01 = space shifted by -31) with space first
    normalized = ''.join(' ' if ord(ch) < 32 else ch for ch in body)

    without_bullets = _CID_STANDALONE_T_RE.sub('', normalized)
    visible = [ch for ch in without_bullets if not ch.isspace()]
    if len(visible) < 4:
        return line

    lowercase_count = sum(1 for ch in visible if 'a' <= ch <= 'z')
    if lowercase_count / len(visible) >= 0.15:
        return line

    if not _CID_SHIFT_ANOMALY_RE.search(normalized):
        return line

    bulleted = _CID_STANDALONE_T_RE.sub('•', normalized)
    candidate = ''.join(chr(ord(ch) + 31) if 33 <= ord(ch) <= 95 else ch for ch in bulleted)
    if not candidate:
        return line

    allowed_count = sum(1 for ch in candidate if ch in _CID_ALLOWED_CHARS)
    if allowed_count / len(candidate) < 0.85:
        return line

    letters = [ch for ch in candidate if ('a' <= ch <= 'z') or ('A' <= ch <= 'Z')]
    if not letters:
        return line
    vowel_count = sum(1 for ch in letters if ch in _CID_VOWELS)
    if vowel_count / len(letters) < 0.22:
        return line

    return candidate + ending


def repair_shifted_cid_text(text):
    """Repair line-by-line CID-shifted PDF text (-31 offset) safely."""
    if not text:
        return text
    return ''.join(_repair_shifted_cid_line(line) for line in text.splitlines(keepends=True))


def _dehyphenate_text(text):
    """Join syllabic line-breaks while preserving compound/prefixed hyphens."""
    def _replace(match):
        prefix = match.group(1)
        nxt = match.group(2)
        lower = prefix.lower()
        if lower.endswith('ly') or lower in _COMPOUND_PREFIXES or (nxt and nxt[0].isupper()):
            return f'{prefix}-{nxt}'
        return f'{prefix}{nxt}'
    return re.sub(r'(\w+)-\s*\n\s*(\w+)', _replace, text)


def _is_header_or_pagenum_line(line):
    stripped = line.strip()
    if not stripped:
        return False
    return bool(_PAGE_NUMBER_LINE_RE.match(stripped) or _RUNNING_HEADER_LINE_RE.match(stripped))


def _strip_page_headers_footers(raw_blocks):
    """Strip isolated page numbers and running headers at the top/bottom of a PDF page."""
    blocks = [b for b in raw_blocks if b.strip()]
    if not blocks:
        return blocks

    total_lines = sum(len([ln for ln in b.splitlines() if ln.strip()]) for b in blocks)
    if total_lines <= 1:
        return blocks

    # Strip up to 2 leading header/page-number lines from the top of the page.
    removed_top = 0
    while blocks and removed_top < 2 and total_lines > 1:
        first = blocks[0]
        if _is_probable_pdf_table_block(first):
            break
        lines = first.splitlines()
        while lines and not lines[0].strip():
            lines.pop(0)
        if lines and _is_header_or_pagenum_line(lines[0]) and total_lines > 1:
            lines.pop(0)
            total_lines -= 1
            removed_top += 1
            rest = '\n'.join(lines).strip()
            if rest:
                blocks[0] = rest
            else:
                blocks.pop(0)
        else:
            break

    # Strip up to 1 trailing footer/page-number line from the bottom of the page.
    if blocks and total_lines > 1:
        last = blocks[-1]
        if not _is_probable_pdf_table_block(last):
            lines = last.splitlines()
            while lines and not lines[-1].strip():
                lines.pop()
            if lines and _is_header_or_pagenum_line(lines[-1]) and total_lines > 1:
                lines.pop()
                rest = '\n'.join(lines).strip()
                if rest:
                    blocks[-1] = rest
                else:
                    blocks.pop()

    return blocks


def _is_probable_pdf_table_block(block):
    lines = [line.strip() for line in block.splitlines() if line.strip()]
    if not lines:
        return False
    if _TABLE_CAPTION_RE.match(lines[0]):
        return True
    if len(lines) < 3:
        return False
    col_lines = 0
    numeric_col_lines = 0
    for line in lines:
        cols = [c for c in _MULTI_COL_RE.split(line) if c.strip()]
        if len(cols) >= 3 or (len(cols) >= 2 and any(_NUMERIC_TOKEN_RE.search(c) for c in cols)):
            col_lines += 1
            if any(_NUMERIC_TOKEN_RE.search(c) for c in cols):
                numeric_col_lines += 1
    return col_lines >= 3 and numeric_col_lines >= 2


def _append_sentence_fragments(result, page, text, *, heading=False):
    for sentence in re.split(r'(?<=[.!?…])\s+', text):
        while len(sentence) > 300:
            split = sentence.rfind(' ', 120, 300)
            split = 300 if split == -1 else split
            item = dict(page=page, text=sentence[:split])
            if heading:
                item['heading'] = True
            result.append(item)
            sentence = sentence[split:].strip()
        if sentence:
            item = dict(page=page, text=sentence)
            if heading:
                item['heading'] = True
            result.append(item)
        if len(result) > 60000:
            raise ValueError('El documento contiene demasiados fragmentos.')


def _append_table_fragments(result, page, table_text, max_chars=2000):
    lines = [line.rstrip() for line in table_text.splitlines() if line.strip()]
    if not lines:
        return
    if len('\n'.join(lines)) <= max_chars:
        result.append(dict(page=page, text='\n'.join(lines), block_type='table'))
        if len(result) > 60000:
            raise ValueError('El documento contiene demasiados fragmentos.')
        return
    header = lines[0]
    chunk = [header]
    size = len(header)
    for line in lines[1:]:
        add_len = len(line) + 1
        if len(chunk) > 1 and size + add_len > max_chars:
            result.append(dict(page=page, text='\n'.join(chunk), block_type='table'))
            if len(result) > 60000:
                raise ValueError('El documento contiene demasiados fragmentos.')
            chunk = [header, line]
            size = len(header) + add_len
        else:
            chunk.append(line)
            size += add_len
    if chunk:
        result.append(dict(page=page, text='\n'.join(chunk), block_type='table'))
        if len(result) > 60000:
            raise ValueError('El documento contiene demasiados fragmentos.')


def _fragments_from_blocks(block_sections):
    result = []
    for page, blocks in enumerate(block_sections, 1):
        for block in blocks:
            raw_text = block.get('text') or ''
            if block.get('block_type') == 'table':
                _append_table_fragments(result, page, raw_text)
            else:
                text = _dehyphenate_text(raw_text)
                text = ' '.join(text.split())
                if text:
                    _append_sentence_fragments(result, page, text, heading=bool(block.get('heading')))
    if not result:
        raise ValueError('El archivo no contiene texto legible.')
    return result


def fragments(sections, *, visual_pages=False):
    result = []
    for page, raw in enumerate(sections, 1):
        if visual_pages:
            raw_blocks = _strip_page_headers_footers(re.split(r'\n\s*\n+', raw))
            page_start = len(result)
            for block in raw_blocks:
                if _is_probable_pdf_table_block(block):
                    cleaned = '\n'.join(
                        re.sub(r'(?:\t|[ ]{2,})', ' | ', line.strip())
                        for line in block.splitlines() if line.strip()
                    )
                    _append_table_fragments(result, page, cleaned)
                else:
                    text = _dehyphenate_text(block)
                    text = ' '.join(text.split())
                    if text:
                        _append_sentence_fragments(result, page, text)
            if len(result) == page_start:
                result.append(dict(
                    page=page,
                    text='Esta página está disponible en vista de página y no contiene texto extraíble.',
                ))
            continue
        text = _dehyphenate_text(raw)
        text = ' '.join(text.split())
        if text:
            _append_sentence_fragments(result, page, text)
    if not result:
        raise ValueError('El archivo no contiene texto legible.')
    return result


def extract(name, source, *, book_id=None):
    kind = name.rsplit('.', 1)[-1].lower()
    is_path = isinstance(source, (str, Path))
    if kind == 'pdf' and _is_pdf_source(source):
        title = name.rsplit('.', 1)[0]
        if is_path:
            raw = command(['pdftotext', '-enc', 'UTF-8', str(source), '-'])
        else:
            raw = command(['pdftotext', '-enc', 'UTF-8', '-', '-'], source)
        if len(raw) > 8_000_000:
            raise ValueError('El texto extraído supera 8 MB.')
        sections = [repair_shifted_cid_text(s) for s in raw.decode().removesuffix('\f').split('\f')]
        parts = fragments(sections, visual_pages=True)
        pages = len(sections)
    elif kind == 'epub':
        try:
            title, sections, block_sections = _epub_parse_sections(source)
        except (KeyError, ET.ParseError, zipfile.BadZipFile, RuntimeError, OSError) as exc:
            raise ValueError('No se pudo abrir el EPUB.') from exc
        parts = _fragments_from_blocks(block_sections)
        pages = len(sections)
    else:
        raise ValueError('Elegí un PDF o EPUB válido.')
    digest = book_id if book_id is not None else _sha256_source(source)
    return dict(id=digest, title=title or name, kind=kind, parts=parts, pages=pages)


def png_size(data):
    """Dimensiones (ancho, alto) en píxeles de una imagen PNG, leídas del IHDR."""
    if data[:8] != b'\x89PNG\r\n\x1a\n':
        raise ValueError('La imagen renderizada no es un PNG.')
    return struct.unpack('>II', data[16:24])


_BYTES_ID_CACHE = OrderedDict()
_BYTES_ID_CACHE_MAX = 64
_BYTES_ID_CACHE_LOCK = threading.Lock()
_FAST_HASH_LIMIT = 262_144  # 256 KiB


def _bytes_fingerprint(view):
    """Fast length + multi-slice blake2b fingerprint (holds no reference to `view`)."""
    n = len(view)
    h = hashlib.blake2b(digest_size=16)
    h.update(struct.pack('<Q', n))
    chunk = 4096
    if n <= chunk * 8:
        h.update(view)
    else:
        step = (n - chunk) / 7.0
        for i in range(8):
            offset = int(round(i * step))
            h.update(view[offset:offset + chunk])
    return (n, h.digest())


def _source_cache_id(data, book_id=None):
    """Return a stable cache key without reading disk files or re-hashing large buffers."""
    if book_id is not None:
        return str(book_id)
    if isinstance(data, (str, Path)):
        src = Path(data)
        try:
            st = src.stat()
            tag = f'path:{src.resolve()}:{st.st_size}:{st.st_mtime_ns}'
        except OSError:
            tag = f'path:{src}'
        return hashlib.sha256(tag.encode('utf-8', errors='replace')).hexdigest()
    view = memoryview(data)
    if len(view) <= _FAST_HASH_LIMIT:
        return hashlib.sha256(view).hexdigest()
    fp = _bytes_fingerprint(view)
    with _BYTES_ID_CACHE_LOCK:
        digest = _BYTES_ID_CACHE.get(fp)
        if digest is not None:
            _BYTES_ID_CACHE.move_to_end(fp)
            return digest
    digest = hashlib.sha256(view).hexdigest()
    with _BYTES_ID_CACHE_LOCK:
        _BYTES_ID_CACHE[fp] = digest
        _BYTES_ID_CACHE.move_to_end(fp)
        while len(_BYTES_ID_CACHE) > _BYTES_ID_CACHE_MAX:
            _BYTES_ID_CACHE.popitem(last=False)
    return digest


def _cached_image_size(layout_dict):
    if not layout_dict:
        return None
    img_sz = layout_dict.get('imageSize')
    if img_sz and img_sz.get('width') and img_sz.get('height'):
        return (int(img_sz['width']), int(img_sz['height']))
    return None


def render_size(data, page, book_id=None):
    """Tamaño en píxeles de la página renderizada a escala fija (worker C++ o pdftoppm)."""
    cache_id = _source_cache_id(data, book_id)
    cached_layout = DEFAULT_PAGE_CACHE.get_layout(cache_id, page, dpi=1500)
    img_sz = _cached_image_size(cached_layout)
    if img_sz is not None:
        return img_sz
    cached = DEFAULT_PAGE_CACHE.get_png(cache_id, page, dpi=1500)
    if cached is not None:
        return png_size(cached)
    png = render_pdf_page(data, page, scale_to=1500, fmt='rgb', crop=False)
    DEFAULT_PAGE_CACHE.put_png(cache_id, page, png, dpi=1500)
    return png_size(png)


_BBOX_TOKEN_RE = re.compile(
    r'<(?P<close>/?)(?P<tag>block|line)\b[^>]*>'
    r'|<word\s+xMin="(-?[\d.]+)"\s+yMin="(-?[\d.]+)"\s+xMax="(-?[\d.]+)"\s+yMax="(-?[\d.]+)">([^<]*)</word>'
)
_BBOX_WORD_RE = re.compile(
    r'<word\s+xMin="(-?[\d.]+)"\s+yMin="(-?[\d.]+)"\s+xMax="(-?[\d.]+)"\s+yMax="(-?[\d.]+)">([^<]*)</word>'
)


def _parse_bbox_layout(html):
    page_match = re.search(r'<page width="([\d.]+)" height="([\d.]+)"', html)
    width = float(page_match.group(1)) if page_match else None
    height = float(page_match.group(2)) if page_match else None
    words = []
    block_idx = -1
    line_idx = -1
    for match in _BBOX_TOKEN_RE.finditer(html):
        tag = match.group('tag')
        if tag == 'block':
            if not match.group('close'):
                block_idx += 1
        elif tag == 'line':
            if not match.group('close'):
                line_idx += 1
        else:
            words.append(dict(
                xMin=float(match.group(3)),
                yMin=float(match.group(4)),
                xMax=float(match.group(5)),
                yMax=float(match.group(6)),
                text=html_unescape(match.group(7)),
                block=max(0, block_idx),
                line=max(0, line_idx),
            ))
    return dict(width=width, height=height, words=words)


def _parse_bbox_flat(html):
    page_match = re.search(r'<page width="([\d.]+)" height="([\d.]+)"', html)
    width = float(page_match.group(1)) if page_match else None
    height = float(page_match.group(2)) if page_match else None
    words = []
    for match in _BBOX_WORD_RE.finditer(html):
        words.append(dict(
            xMin=float(match.group(1)),
            yMin=float(match.group(2)),
            xMax=float(match.group(3)),
            yMax=float(match.group(4)),
            text=html_unescape(match.group(5)),
        ))
    return dict(width=width, height=height, words=words)


def page_words(data, page, book_id=None):
    """Palabras de la página con su rect en puntos PDF (origen arriba-izquierda)."""
    cache_id = _source_cache_id(data, book_id)
    cached = DEFAULT_PAGE_CACHE.get_words(cache_id, page, dpi=1500)
    if cached is not None:
        return cached
    cached_layout = DEFAULT_PAGE_CACHE.get_layout(cache_id, page, dpi=1500)
    if cached_layout is not None and cached_layout.get('words') is not None:
        result = dict(
            width=cached_layout.get('width'),
            height=cached_layout.get('height'),
            words=cached_layout['words'],
        )
        DEFAULT_PAGE_CACHE.put_words(cache_id, page, result, dpi=1500)
        return result
    is_path = isinstance(data, (str, Path))
    result = None
    try:
        if is_path:
            html = command(['pdftotext', '-bbox-layout', '-f', str(page), '-l', str(page), str(data), '-']).decode('utf-8')
        else:
            html = command(['pdftotext', '-bbox-layout', '-f', str(page), '-l', str(page), '-', '-'], data).decode('utf-8')
        parsed = _parse_bbox_layout(html)
        if parsed['words']:
            result = parsed
    except ValueError:
        result = None
    if result is None:
        if is_path:
            html = command(['pdftotext', '-bbox', '-f', str(page), '-l', str(page), str(data), '-']).decode('utf-8')
        else:
            html = command(['pdftotext', '-bbox', '-f', str(page), '-l', str(page), '-', '-'], data).decode('utf-8')
        result = _parse_bbox_flat(html)
    return DEFAULT_PAGE_CACHE.put_words(cache_id, page, result, dpi=1500)


def page_words_normalized(source, page, *, book_id=None):
    """Palabras de la página con coords normalizadas 0.0..1.0 y número de línea/bloque."""
    page_num = int(page)
    layout = page_words(source, page_num, book_id=book_id)
    width = layout.get('width')
    height = layout.get('height')
    raw_words = layout.get('words') or []
    if not width or not height or width <= 0 or height <= 0 or not raw_words:
        return dict(page=page_num, width=width, height=height, words=[])

    has_layout = all('line' in w for w in raw_words)
    normalized = []
    if has_layout:
        for w in raw_words:
            x0 = float(w['xMin'])
            y0 = float(w['yMin'])
            x1 = float(w['xMax'])
            y1 = float(w['yMax'])
            nx = max(0.0, min(1.0, x0 / width))
            ny = max(0.0, min(1.0, y0 / height))
            nw = max(0.0, min(1.0 - nx, (x1 - x0) / width))
            nh = max(0.0, min(1.0 - ny, (y1 - y0) / height))
            normalized.append(dict(
                text=w['text'],
                x=round(nx, 6),
                y=round(ny, 6),
                w=round(nw, 6),
                h=round(nh, 6),
                line=int(w['line']),
                block=int(w.get('block', 0)),
            ))
        return dict(page=page_num, width=width, height=height, words=normalized)

    # Fallback for flat -bbox output (no line/block indices): sort top-to-bottom,
    # left-to-right and cluster by vertical overlap without drifting line_mid.
    ordered = sorted(
        raw_words,
        key=lambda w: ((w['yMin'] + w['yMax']) * 0.5, w['xMin']),
    )
    line_idx = -1
    line_y0 = None
    line_y1 = None
    line_h = None
    for w in ordered:
        x0 = float(w['xMin'])
        y0 = float(w['yMin'])
        x1 = float(w['xMax'])
        y1 = float(w['yMax'])
        h = max(0.0, y1 - y0)
        if line_y0 is None or (min(y1, line_y1) - max(y0, line_y0)) <= 0.45 * min(h or 10.0, line_h):
            line_idx += 1
            line_y0 = y0
            line_y1 = y1
            line_h = h or 10.0
        nx = max(0.0, min(1.0, x0 / width))
        ny = max(0.0, min(1.0, y0 / height))
        nw = max(0.0, min(1.0 - nx, (x1 - x0) / width))
        nh = max(0.0, min(1.0 - ny, (y1 - y0) / height))
        normalized.append(dict(
            text=w['text'],
            x=round(nx, 6),
            y=round(ny, 6),
            w=round(nw, 6),
            h=round(nh, 6),
            line=line_idx,
            block=0,
        ))
    normalized.sort(key=lambda item: (item['line'], item['x']))
    return dict(page=page_num, width=width, height=height, words=normalized)


_WORD_STRIP_CHARS = '.,;:¡¿!?()[]{}"\'`“”‘’«»…—–-*†‡§'
_HYPHEN_ENDINGS = ('-', '\u2010', '\u2011', '\u00ad')
_STRAY_PAGE_NUM_RE = re.compile(r'^\d{1,5}$')


def _norm_word(word):
    cleaned = word.replace('\u00ad', '').lower()
    return ''.join(c for c in unicodedata.normalize('NFD', cleaned)
                   if not unicodedata.combining(c)).strip(_WORD_STRIP_CHARS)


def _norm_word_compact(word):
    return re.sub(r'[-\u2010\u2011\u00ad]', '', _norm_word(word))


def _has_trailing_hyphen(raw_word):
    stripped = raw_word.rstrip('.,;:!?)]}"\'”’»')
    return bool(stripped) and stripped.endswith(_HYPHEN_ENDINGS)


def _match_word_indices(words, target):
    """Return ordered list of matched word indices in `words`, or None."""
    n = len(words)
    m = len(target)
    if not n or not m:
        return None
    norm_words = [_norm_word(w['text']) for w in words]
    first = target[0]

    # Fast path: exact contiguous normalized subsequence.
    for start in range(n - m + 1):
        if norm_words[start] == first and norm_words[start:start + m] == target:
            return list(range(start, start + m))

    # Resilient path: handle hyphenated line breaks, stripped internal hyphens,
    # and isolated stray page numbers inside multi-word fragments.
    compact_target = [re.sub(r'[-\u2010\u2011\u00ad]', '', t) for t in target]
    allow_skip_num = m >= 3
    for start in range(n):
        nw0 = norm_words[start]
        if not nw0:
            continue
        cw0 = _norm_word_compact(words[start]['text'])
        ct0 = compact_target[0]
        if nw0 != first and cw0 != ct0 and not (
            _has_trailing_hyphen(words[start]['text']) and ct0.startswith(cw0) and len(cw0) >= 1
        ):
            continue

        indices = []
        i = start
        j = 0
        ok = True
        while j < m:
            if i >= n:
                ok = False
                break
            raw = words[i]['text']
            nw = norm_words[i]
            if not nw:
                i += 1
                continue
            cw = _norm_word_compact(raw)
            ct = compact_target[j]

            # Exact or hyphen-insensitive match.
            if nw == target[j] or (ct and cw == ct):
                indices.append(i)
                i += 1
                j += 1
                continue

            # PDF hyphenated word split across two words (e.g. "prob-" + "ability").
            if _has_trailing_hyphen(raw) and i + 1 < n and ct:
                k = i + 1
                combined = cw
                part_indices = [i]
                while k < n and len(combined) < len(ct):
                    nxt_raw = words[k]['text']
                    nxt_cw = _norm_word_compact(nxt_raw)
                    if not nxt_cw:
                        k += 1
                        continue
                    combined += nxt_cw
                    part_indices.append(k)
                    if combined == ct:
                        break
                    if not _has_trailing_hyphen(nxt_raw):
                        break
                    k += 1
                if combined == ct:
                    indices.extend(part_indices)
                    i = k + 1
                    j += 1
                    continue

            # Fragment word split across consecutive PDF words without hyphen.
            if j + 1 < m and cw == ct0 and i == start:
                ok = False
                break

            # Isolated stray page number inside a multi-word fragment.
            if allow_skip_num and j > 0 and _STRAY_PAGE_NUM_RE.match(raw.strip()):
                i += 1
                continue

            ok = False
            break

        if ok and j == m and indices:
            return indices
    return None


def _cluster_word_lines(matched_words):
    """Group matched word rects into visual lines and return (union_rect, line_rects)."""
    ordered = sorted(
        matched_words,
        key=lambda w: ((w['yMin'] + w['yMax']) * 0.5, w['xMin']),
    )
    lines = []
    line_mid = None
    line_h = None
    for w in ordered:
        y0 = float(w['yMin'])
        y1 = float(w['yMax'])
        h = max(0.0, y1 - y0)
        mid = (y0 + y1) * 0.5
        if line_mid is None or abs(mid - line_mid) > max(2.0, min(line_h, h or line_h) * 0.6):
            lines.append([w])
            line_mid = mid
            line_h = h or 10.0
        else:
            lines[-1].append(w)
            line_mid = (line_mid + mid) * 0.5
            line_h = max(line_h, h)

    line_rects = [
        dict(
            xMin=min(float(w['xMin']) for w in line),
            yMin=min(float(w['yMin']) for w in line),
            xMax=max(float(w['xMax']) for w in line),
            yMax=max(float(w['yMax']) for w in line),
        )
        for line in lines
    ]
    union_rect = dict(
        xMin=min(r['xMin'] for r in line_rects),
        yMin=min(r['yMin'] for r in line_rects),
        xMax=max(r['xMax'] for r in line_rects),
        yMax=max(r['yMax'] for r in line_rects),
    )
    return union_rect, line_rects


def locate_fragment_lines(data, page, fragment, *, layout=None, book_id=None):
    """Return (union_rect, line_rects) in PDF points, or (None, []) if not located."""
    if layout is None:
        layout = page_words(data, page, book_id=book_id)
    if layout['width'] is None or not layout['words']:
        return None, []
    target = [norm for w in fragment.split() if (norm := _norm_word(w))]
    if not target:
        return None, []
    words = layout['words']
    indices = _match_word_indices(words, target)
    if not indices:
        return None, []
    matched_words = [words[p] for p in indices]
    return _cluster_word_lines(matched_words)


def locate_fragment(data, page, fragment, *, layout=None, book_id=None):
    """Rect del pasaje en puntos PDF, o None si no se localiza con certeza.

    Busca las palabras del pasaje como subsecuencia ordenada de las palabras de
    la página (ignorando mayúsculas, acentos y puntuación adjunta) y devuelve el
    rectángulo que las contiene. Nunca inventa coordenadas: si el pasaje no se
    encuentra, devuelve None.
    """
    union_rect, _ = locate_fragment_lines(data, page, fragment, layout=layout, book_id=book_id)
    return union_rect


def page_layout(data, page, book_id=None):
    """Coordenadas de palabras y tamaño de imagen de una página.

    Devuelve dict con width/height del PDF en puntos, la lista de palabras con
    sus rectos, y imageSize (ancho, alto en píxeles) de la imagen renderizada
    por pdftoppm a escala fija. Nunca se inventan coordenadas.
    """
    cache_id = _source_cache_id(data, book_id)
    cached = DEFAULT_PAGE_CACHE.get_layout(cache_id, page, dpi=1500)
    if cached is not None and cached.get('words') is not None and _cached_image_size(cached) is not None:
        return cached
    layout = page_words(data, page, book_id=cache_id)
    image_size = render_size(data, page, book_id=cache_id)
    full_layout = dict(layout, imageSize=dict(width=image_size[0], height=image_size[1]))
    return DEFAULT_PAGE_CACHE.put_layout(cache_id, page, full_layout, dpi=1500)


def scale_rect(rect, layout):
    """Escala un rect de puntos PDF (origen arriba-izquierda) a píxeles de imagen."""
    if layout['width'] is None or layout['width'] == 0 or layout['height'] == 0:
        return None
    scale_x = layout['imageSize']['width'] / layout['width']
    scale_y = layout['imageSize']['height'] / layout['height']
    return dict(x=rect['xMin'] * scale_x,
                y=rect['yMin'] * scale_y,
                width=(rect['xMax'] - rect['xMin']) * scale_x,
                height=(rect['yMax'] - rect['yMin']) * scale_y,
                imageWidth=layout['imageSize']['width'],
                imageHeight=layout['imageSize']['height'])


def _normalize_rect(rect, page_w, page_h):
    if not page_w or not page_h or page_w <= 0 or page_h <= 0:
        return None
    nx = max(0.0, min(1.0, float(rect['xMin']) / page_w))
    ny = max(0.0, min(1.0, float(rect['yMin']) / page_h))
    nw = max(0.0, min(1.0 - nx, (float(rect['xMax']) - float(rect['xMin'])) / page_w))
    nh = max(0.0, min(1.0 - ny, (float(rect['yMax']) - float(rect['yMin'])) / page_h))
    return dict(x=round(nx, 6), y=round(ny, 6), w=round(nw, 6), h=round(nh, 6))


def fragment_location(data, page, fragment, book_id=None):
    """Rect del pasaje en píxeles de la imagen renderizada, o None.

    Devuelve dict con x, y, width, height en píxeles de la imagen de pdftoppm,
    imageWidth/imageHeight, imageSize, rect (unión), rects (por línea en px)
    y normRects (por línea normalizados 0.0..1.0). Devuelve None si el pasaje
    no es localizable, sin inventar coordenadas.
    """
    cache_id = _source_cache_id(data, book_id)
    layout = page_words(data, page, book_id=cache_id)
    union_rect, line_rects = locate_fragment_lines(data, page, fragment, layout=layout, book_id=cache_id)
    if union_rect is None:
        return None
    cached_layout = DEFAULT_PAGE_CACHE.get_layout(cache_id, page, dpi=1500)
    image_size = _cached_image_size(cached_layout)
    if image_size is None:
        image_size = render_size(data, page, book_id=cache_id)
        full_layout = dict(layout, imageSize=dict(width=image_size[0], height=image_size[1]))
        DEFAULT_PAGE_CACHE.put_layout(cache_id, page, full_layout, dpi=1500)
    else:
        full_layout = dict(layout, imageSize=dict(width=image_size[0], height=image_size[1]))
    scaled = scale_rect(union_rect, full_layout)
    if scaled is None:
        return None
    page_w = float(full_layout['width'])
    page_h = float(full_layout['height'])
    scale_x = full_layout['imageSize']['width'] / page_w
    scale_y = full_layout['imageSize']['height'] / page_h
    union_box = dict(
        x=scaled['x'],
        y=scaled['y'],
        width=scaled['width'],
        height=scaled['height'],
    )
    scaled_lines = [
        dict(
            x=r['xMin'] * scale_x,
            y=r['yMin'] * scale_y,
            width=(r['xMax'] - r['xMin']) * scale_x,
            height=(r['yMax'] - r['yMin']) * scale_y,
        )
        for r in line_rects
    ]
    norm_lines = [
        nr for r in line_rects
        if (nr := _normalize_rect(r, page_w, page_h)) is not None
    ]
    scaled['rect'] = union_box
    scaled['rects'] = scaled_lines
    scaled['normRects'] = norm_lines
    scaled['imageSize'] = dict(width=scaled['imageWidth'], height=scaled['imageHeight'])
    return scaled


# ---------------------------------------------------------------------------
# TOC extraction (PDF outline via Poppler + EPUB nav/NCX)
# ---------------------------------------------------------------------------

def _parse_outline_element(element, level=0, out=None):
    if out is None:
        out = []
    for child in element:
        tag = child.tag.rsplit('}', 1)[-1].lower()
        if tag == 'item':
            title = (child.text or '').strip()
            page_raw = child.get('page', '')
            try:
                page = int(page_raw)
            except (TypeError, ValueError):
                page = None
            if title and page is not None and page >= 1:
                out.append(dict(title=title, page=page, level=level))
        elif tag == 'outline':
            _parse_outline_element(child, level + 1, out)
    return out


def _extract_pdf_toc(source):
    """Extract PDF bookmarks/outline as [{title, page, level}] using pdftohtml."""
    if not _is_pdf_source(source):
        return []
    is_path = isinstance(source, (str, Path))
    tmp_path = None
    try:
        if is_path:
            pdf_path = str(source)
        else:
            with tempfile.NamedTemporaryFile(suffix='.pdf', delete=False) as tf:
                tf.write(source)
                tmp_path = tf.name
            pdf_path = tmp_path
        raw = command(
            ['pdftohtml', '-xml', '-i', '-f', '1', '-l', '1', '-stdout', pdf_path],
            timeout=20,
        )
    except (ValueError, OSError):
        return []
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    text = raw.decode('utf-8', errors='replace')
    start = text.find('<outline>')
    end = text.rfind('</outline>')
    if start == -1 or end == -1 or end <= start:
        return []
    snippet = text[start:end + len('</outline>')]
    try:
        root = ET.fromstring(snippet)
    except ET.ParseError:
        return []
    return _parse_outline_element(root, level=0)


class _NavTOCParser(HTMLParser):
    """Parse EPUB3 <nav epub:type='toc'> ordered list into [{title, href, level}]."""

    def __init__(self):
        super().__init__()
        self.in_nav = False
        self.nav_depth = 0
        self.ol_depth = 0
        self.in_link = False
        self.current_href = None
        self.current_text = []
        self.items = []

    def handle_starttag(self, tag, attrs):
        attr_map = {k.lower(): (v or '') for k, v in attrs}
        if tag == 'nav':
            nav_type = attr_map.get('epub:type', '') or attr_map.get('type', '')
            if self.in_nav or 'toc' in nav_type.split() or attr_map.get('role') == 'doc-toc':
                self.in_nav = True
                self.nav_depth += 1
            return
        if not self.in_nav:
            return
        if tag == 'ol':
            self.ol_depth += 1
        elif tag == 'a':
            self.in_link = True
            self.current_href = attr_map.get('href', '')
            self.current_text = []

    def handle_endtag(self, tag):
        if tag == 'nav' and self.in_nav:
            self.nav_depth -= 1
            if self.nav_depth <= 0:
                self.in_nav = False
                self.nav_depth = 0
            return
        if not self.in_nav:
            return
        if tag == 'ol':
            self.ol_depth = max(0, self.ol_depth - 1)
        elif tag == 'a' and self.in_link:
            title = ' '.join(''.join(self.current_text).split())
            if title and self.current_href:
                self.items.append((title, self.current_href, max(0, self.ol_depth - 1)))
            self.in_link = False
            self.current_href = None
            self.current_text = []

    def handle_data(self, data):
        if self.in_nav and self.in_link:
            self.current_text.append(data)


def _extract_epub_toc(source):
    """Extract EPUB3 nav or EPUB2 NCX table of contents as [{title, page, level}]."""
    try:
        zip_target = source if isinstance(source, (str, Path)) else io.BytesIO(source)
        with zipfile.ZipFile(zip_target) as archive:
            names = set(archive.namelist())
            if 'META-INF/container.xml' not in names:
                return []
            container = ET.fromstring(archive.read('META-INF/container.xml'))
            rootfile = container.find('.//{*}rootfile')
            if rootfile is None:
                return []
            opf = rootfile.attrib['full-path']
            opf_dir = posixpath.dirname(opf)
            package = ET.fromstring(archive.read(opf))

            manifest = {}
            nav_href = None
            ncx_href = None
            for item in package.findall('./{*}manifest/{*}item'):
                item_id = item.get('id', '')
                href = item.get('href', '')
                media = item.get('media-type', '')
                props = (item.get('properties') or '').split()
                manifest[item_id] = href
                if 'nav' in props and nav_href is None:
                    nav_href = href
                if (media == 'application/x-dtbncx+xml' or href.lower().endswith('.ncx')) and ncx_href is None:
                    ncx_href = href

            spine_pages = {}
            page_num = 0
            for ref in package.findall('./{*}spine/{*}itemref'):
                if ref.get('linear') == 'no':
                    continue
                href = manifest.get(ref.get('idref', ''))
                if not href:
                    continue
                link = urlsplit(href)
                if link.scheme or link.netloc:
                    continue
                page_num += 1
                norm = posixpath.normpath(posixpath.join(opf_dir, unquote(link.path)))
                spine_pages.setdefault(norm, page_num)

            def resolve_page(base_dir, href):
                link = urlsplit(href or '')
                if link.scheme or link.netloc or not link.path:
                    return 1
                norm = posixpath.normpath(posixpath.join(base_dir, unquote(link.path)))
                return spine_pages.get(norm, 1)

            if nav_href:
                nav_entry = posixpath.normpath(posixpath.join(opf_dir, unquote(urlsplit(nav_href).path)))
                if nav_entry in names:
                    parser = _NavTOCParser()
                    parser.feed(archive.read(nav_entry).decode('utf-8-sig', errors='replace'))
                    if parser.items:
                        nav_dir = posixpath.dirname(nav_entry)
                        return [
                            dict(title=title, page=resolve_page(nav_dir, href), level=level)
                            for title, href, level in parser.items
                        ]

            if ncx_href:
                ncx_entry = posixpath.normpath(posixpath.join(opf_dir, unquote(urlsplit(ncx_href).path)))
                if ncx_entry in names:
                    ncx_dir = posixpath.dirname(ncx_entry)
                    ncx_root = ET.fromstring(archive.read(ncx_entry))
                    items = []

                    def walk_navpoints(parent, level=0):
                        for np in parent.findall('./{*}navPoint'):
                            label = np.find('./{*}navLabel/{*}text')
                            content = np.find('./{*}content')
                            title = ' '.join(((label.text if label is not None else '') or '').split())
                            src = content.get('src', '') if content is not None else ''
                            if title:
                                items.append(dict(title=title, page=resolve_page(ncx_dir, src), level=level))
                            walk_navpoints(np, level + 1)

                    nav_map = ncx_root.find('./{*}navMap')
                    if nav_map is not None:
                        walk_navpoints(nav_map, 0)
                    return items
    except (KeyError, ET.ParseError, zipfile.BadZipFile, RuntimeError, OSError):
        return []
    return []


def extract_toc(name, source):
    """Extract table of contents for a PDF or EPUB as [{title, page, level}].

    Returns an empty list gracefully when the document has no outline/TOC or
    cannot be parsed.
    """
    kind = (name or '').rsplit('.', 1)[-1].lower()
    if kind == 'pdf':
        return _extract_pdf_toc(source)
    if kind == 'epub':
        return _extract_epub_toc(source)
    if _is_pdf_source(source):
        return _extract_pdf_toc(source)
    return []


# ---------------------------------------------------------------------------
# Persistent C++ PDF worker client + E-Ink/autocrop + MB-bounded LRU cache
# ---------------------------------------------------------------------------

import atexit  # noqa: E402

VALID_RENDER_FORMATS = frozenset({'rgb', 'eink', 'eink4', 'eink8'})
_WORKER_BIN_DEFAULT = Path(__file__).resolve().parent / 'native' / 'build' / 'lumbre_pdf_worker'


def normalize_render_format(fmt):
    key = str(fmt or 'rgb').strip().lower()
    if key not in VALID_RENDER_FORMATS:
        raise ValueError(f'Formato de renderizado inválido: {fmt!r}.')
    return 'eink4' if key == 'eink' else key


def _find_worker_binary():
    override = os.environ.get('LECTOR_PDF_WORKER', '').strip()
    if override:
        cand = Path(override)
        return cand if cand.is_file() and os.access(cand, os.X_OK) else None
    if _WORKER_BIN_DEFAULT.is_file() and os.access(_WORKER_BIN_DEFAULT, os.X_OK):
        return _WORKER_BIN_DEFAULT
    return None


class _PdfWorkerSlot:
    """Single lazily-started subprocess slot for `lumbre_pdf_worker`."""

    def __init__(self, get_binary):
        self._get_binary = get_binary
        self._proc = None
        self._lock = threading.RLock()

    def ensure_proc(self):
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        binary = self._get_binary()
        if binary is None or not binary.is_file():
            return None
        self._proc = subprocess.Popen(
            [str(binary)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
        return self._proc

    def kill(self):
        with self._lock:
            proc, self._proc = self._proc, None
            if proc is not None:
                for stream in (proc.stdin, proc.stdout):
                    if stream:
                        try:
                            stream.close()
                        except Exception:
                            pass
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass

    def close(self):
        with self._lock:
            proc, self._proc = self._proc, None
            if proc is not None:
                try:
                    if proc.stdin:
                        proc.stdin.close()
                    proc.terminate()
                    proc.wait(timeout=1.5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                finally:
                    if proc.stdout:
                        try:
                            proc.stdout.close()
                        except Exception:
                            pass


class PdfWorkerClient:
    """Thread-safe persistent subprocess pool for `lumbre_pdf_worker`."""

    def __init__(self, binary_path=None, pool_size=2):
        self._explicit_binary = Path(binary_path) if binary_path else None
        self._pool_size = max(1, int(pool_size))
        self._slots = [_PdfWorkerSlot(self._binary) for _ in range(self._pool_size)]
        self._pool = queue.Queue(maxsize=self._pool_size)
        for slot in self._slots:
            self._pool.put(slot)
        self._closed = False
        self._state_lock = threading.Lock()

    def _binary(self):
        return self._explicit_binary or _find_worker_binary()

    def available(self):
        return self._binary() is not None

    def _acquire_slot(self):
        return self._pool.get()

    def _release_slot(self, slot):
        with self._state_lock:
            closed = self._closed
        if closed:
            slot.close()
        self._pool.put(slot)

    def close(self):
        with self._state_lock:
            self._closed = True
            slots = list(self._slots)
        for slot in slots:
            slot.close()

    def ping(self):
        slot = self._acquire_slot()
        try:
            with slot._lock:
                with self._state_lock:
                    if self._closed:
                        return False
                proc = slot.ensure_proc()
                if proc is None:
                    return False
                try:
                    proc.stdin.write(b'PING\n')
                    proc.stdin.flush()
                    return proc.stdout.readline().strip() == b'PONG'
                except OSError:
                    slot.kill()
                    return False
        finally:
            self._release_slot(slot)

    def render(self, pdf_path, page, scale_to=1500, fmt='rgb', crop=False):
        norm_fmt = normalize_render_format(fmt)
        raw_path = str(pdf_path)
        if any(ord(c) < 32 for c in raw_path):
            return None
        path_str = str(Path(raw_path).resolve())
        if any(ord(c) < 32 for c in path_str):
            return None
        cmd = f'RENDER {int(page)} {int(scale_to)} {norm_fmt} {1 if crop else 0} {path_str}\n'.encode('utf-8')
        slot = self._acquire_slot()
        try:
            with slot._lock:
                for attempt in range(2):
                    with self._state_lock:
                        if self._closed:
                            return None
                    proc = slot.ensure_proc()
                    if proc is None:
                        return None
                    try:
                        proc.stdin.write(cmd)
                        proc.stdin.flush()
                        header = proc.stdout.readline().decode('utf-8', errors='replace').strip()
                        if header.startswith('OK '):
                            size = int(header[3:].strip())
                            chunks = []
                            remaining = size
                            while remaining > 0:
                                chunk = proc.stdout.read(remaining)
                                if not chunk:
                                    raise OSError('EOF from pdf worker')
                                chunks.append(chunk)
                                remaining -= len(chunk)
                            return b''.join(chunks)
                        if header.startswith('ERR '):
                            raise ValueError(f'Worker PDF: {header[4:]}')
                        raise OSError(f'Respuesta inválida del worker: {header!r}')
                    except OSError:
                        slot.kill()
                        if attempt == 1:
                            return None
            return None
        finally:
            self._release_slot(slot)


PDF_WORKER = PdfWorkerClient()
atexit.register(PDF_WORKER.close)


def png_crop_box(png_bytes):
    """Return {'x': cx, 'y': cy, 'w': cw, 'h': ch} from a PNG lumbre:crop tEXt chunk, or None."""
    if not png_bytes or len(png_bytes) < 8 or png_bytes[:8] != b'\x89PNG\r\n\x1a\n':
        return None
    offset = 8
    total = len(png_bytes)
    prefix = b'lumbre:crop\x00'
    while offset + 12 <= total:
        length = struct.unpack_from('>I', png_bytes, offset)[0]
        chunk_type = png_bytes[offset + 4:offset + 8]
        data_start = offset + 8
        data_end = data_start + length
        if data_end + 4 > total:
            return None
        if chunk_type == b'tEXt' and png_bytes[data_start:data_end].startswith(prefix):
            raw_val = png_bytes[data_start + len(prefix):data_end].decode('latin-1', errors='replace')
            parts = raw_val.split(',')
            if len(parts) != 4:
                return None
            try:
                cx, cy, cw, ch = (float(p.strip()) for p in parts)
            except ValueError:
                return None
            if 0.0 <= cx < 1.0 and 0.0 <= cy < 1.0 and 0.0 < cw <= 1.0 and 0.0 < ch <= 1.0:
                return {'x': cx, 'y': cy, 'w': cw, 'h': ch}
            return None
        if chunk_type in (b'IDAT', b'IEND'):
            return None
        offset = data_end + 4
    return None


def postprocess_png(png_bytes, fmt='rgb', crop=False):
    """Fallback autocrop & E-Ink quantization (8-bit or 4-bit 16-level gray) using Pillow."""
    norm_fmt = normalize_render_format(fmt)
    if norm_fmt == 'rgb' and not crop:
        return png_bytes
    try:
        from PIL import Image, PngImagePlugin
    except ImportError:
        return png_bytes
    with Image.open(io.BytesIO(png_bytes)) as img:
        pnginfo = None
        if crop:
            gray = img.convert('L')
            # Threshold white margins (< 245 is ink)
            mask = gray.point(lambda p: 255 if p < 245 else 0)
            bbox = mask.getbbox()
            if bbox:
                orig_w, orig_h = img.size
                x0 = max(0, bbox[0] - 12)
                y0 = max(0, bbox[1] - 12)
                x1 = min(orig_w, bbox[2] + 12)
                y1 = min(orig_h, bbox[3] + 12)
                if (x1 - x0) >= int(orig_w * 0.3) and (y1 - y0) >= int(orig_h * 0.3):
                    if x0 > 0 or y0 > 0 or x1 < orig_w or y1 < orig_h:
                        img = img.crop((x0, y0, x1, y1))
                        pnginfo = PngImagePlugin.PngInfo()
                        pnginfo.add_text(
                            'lumbre:crop',
                            f'{x0/orig_w:.6f},{y0/orig_h:.6f},{(x1-x0)/orig_w:.6f},{(y1-y0)/orig_h:.6f}',
                        )
        if norm_fmt == 'eink8':
            img = img.convert('L')
        elif norm_fmt == 'eink4':
            # Quantize to 16 evenly spaced E-Ink gray levels (0, 17, ..., 255)
            img = img.convert('L').point(lambda p: ((p + 8) // 17) * 17)
            img = img.convert('P', palette=Image.Palette.ADAPTIVE, colors=16)
        buf = io.BytesIO()
        save_kwargs = {'format': 'PNG', 'optimize': False, 'compress_level': 3}
        if pnginfo is not None:
            save_kwargs['pnginfo'] = pnginfo
        img.save(buf, **save_kwargs)
        return buf.getvalue()


def render_pdf_page(source, page, scale_to=1500, fmt='rgb', crop=False):
    """Render a PDF page from a disk `Path` (preferred, zero RAM copy) or raw `bytes`."""
    norm_fmt = normalize_render_format(fmt)
    page_num = int(page)
    scale = max(200, min(3200, int(scale_to)))
    if isinstance(source, (str, Path)):
        src_path = Path(source)
        if src_path.is_file() and PDF_WORKER.available():
            rendered = PDF_WORKER.render(src_path, page_num, scale_to=scale, fmt=norm_fmt, crop=bool(crop))
            if rendered is not None:
                return rendered
        png = command(
            ['pdftoppm', '-f', str(page_num), '-l', str(page_num),
             '-scale-to', str(scale), '-singlefile', '-png', str(src_path)],
        )
        return postprocess_png(png, fmt=norm_fmt, crop=bool(crop))
    else:
        pdf_bytes = source
        if PDF_WORKER.available():
            with tempfile.NamedTemporaryFile(suffix='.pdf', delete=True) as tmp:
                tmp.write(pdf_bytes)
                tmp.flush()
                rendered = PDF_WORKER.render(tmp.name, page_num, scale_to=scale, fmt=norm_fmt, crop=bool(crop))
                if rendered is not None:
                    return rendered
    png = command(
        ['pdftoppm', '-f', str(page_num), '-l', str(page_num),
         '-scale-to', str(scale), '-singlefile', '-png', '-'],
        pdf_bytes,
    )
    return postprocess_png(png, fmt=norm_fmt, crop=bool(crop))


def _atomic_write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix='.lumbre-cache-')
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(payload)
        os.replace(tmp_name, path)
    finally:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass


class PageRenderCache:
    """Bounded in-memory + on-disk LRU cache (enforces strict byte budgets) and predictive prefetcher."""

    def __init__(self, cache_dir=None, max_memory_pages=64, max_memory_layouts=128,
                 max_memory_bytes=None, max_disk_bytes=None):
        self.cache_dir = Path(cache_dir) if cache_dir is not None else None
        self.max_memory_pages = max(1, int(max_memory_pages))
        self.max_memory_layouts = max(1, int(max_memory_layouts))
        self.max_memory_bytes = int(
            max_memory_bytes if max_memory_bytes is not None
            else int(os.environ.get('LECTOR_CACHE_RAM_MB', '32')) * 1024 * 1024
        )
        self.max_disk_bytes = int(
            max_disk_bytes if max_disk_bytes is not None
            else int(os.environ.get('LECTOR_CACHE_DISK_MB', '128')) * 1024 * 1024
        )
        self._mem_bytes = 0
        self._pages = OrderedDict()
        self._layouts = OrderedDict()
        self._lock = threading.Lock()
        self._disk_writes = 0
        self._evicting = False
        self._generation = 0
        self._inflight = set()
        self._render_inflight = {}
        self._closed = False
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix='lumbre-page')

    def configure(self, cache_dir=None, max_memory_pages=None, max_memory_layouts=None,
                  max_memory_bytes=None, max_disk_bytes=None):
        with self._lock:
            if cache_dir is not None:
                self.cache_dir = Path(cache_dir)
            if max_memory_pages is not None:
                self.max_memory_pages = max(1, int(max_memory_pages))
            if max_memory_layouts is not None:
                self.max_memory_layouts = max(1, int(max_memory_layouts))
            if max_memory_bytes is not None:
                self.max_memory_bytes = max(1024, int(max_memory_bytes))
            if max_disk_bytes is not None:
                self.max_disk_bytes = max(1024, int(max_disk_bytes))

    @staticmethod
    def _safe_id(book_id):
        return re.sub(r'[^a-zA-Z0-9_-]', '', str(book_id or '')) or 'unknown'

    @staticmethod
    def _norm_key(book_id, page, dpi=1500, fmt='rgb', crop=False):
        norm_fmt = normalize_render_format(fmt)
        return (str(book_id), int(page), int(dpi), norm_fmt, bool(crop))

    def _png_path(self, book_id, page, dpi, fmt='rgb', crop=False):
        if self.cache_dir is None:
            return None
        norm_fmt = normalize_render_format(fmt)
        if norm_fmt == 'rgb' and not crop:
            return self.cache_dir / self._safe_id(book_id) / f'p{int(page)}-d{int(dpi)}.png'
        return self.cache_dir / self._safe_id(book_id) / f'p{int(page)}-d{int(dpi)}-{norm_fmt}-c{1 if crop else 0}.png'

    def _json_path(self, book_id, page, dpi, kind):
        if self.cache_dir is None:
            return None
        return self.cache_dir / self._safe_id(book_id) / f'p{int(page)}-d{int(dpi)}.{kind}.json'

    def memory_bytes(self):
        with self._lock:
            return self._mem_bytes

    def get_png(self, book_id, page, dpi=1500, fmt='rgb', crop=False):
        key = self._norm_key(book_id, page, dpi, fmt, crop)
        with self._lock:
            cached = self._pages.pop(key, None)
            if cached is not None:
                self._pages[key] = cached
                return cached
            gen = self._generation
        disk = self._png_path(*key)
        if disk is not None and disk.is_file():
            try:
                data = disk.read_bytes()
                os.utime(disk, None)
            except OSError:
                return None
            self._store_png_mem(key, data, expected_gen=gen)
            return data
        return None

    def _store_png_mem(self, key, data, expected_gen=None):
        size = len(data)
        # Refuse single items larger than half the RAM budget (KOReader willAccept lesson)
        oversized = self.max_memory_bytes > 0 and size > max(1, self.max_memory_bytes // 2)
        with self._lock:
            if expected_gen is not None and self._generation != expected_gen:
                return False
            if oversized:
                return True
            old = self._pages.pop(key, None)
            if old is not None:
                self._mem_bytes = max(0, self._mem_bytes - len(old))
            self._pages[key] = data
            self._mem_bytes += size
            while (len(self._pages) > self.max_memory_pages) or (self._mem_bytes > self.max_memory_bytes):
                _, evicted = self._pages.popitem(last=False)
                self._mem_bytes = max(0, self._mem_bytes - len(evicted))
        return True

    def _evict_disk_if_needed(self, force=False):
        if self.cache_dir is None or not self.cache_dir.is_dir():
            return
        with self._lock:
            self._disk_writes += 1
            should_run = force or (self._disk_writes % 8 == 0)
            if not should_run or self._evicting:
                return
            self._evicting = True
        try:
            entries = []
            total = 0
            for root, _, files in os.walk(self.cache_dir):
                for name in files:
                    if not name.endswith('.png'):
                        continue
                    fp = Path(root) / name
                    try:
                        st = fp.stat()
                        entries.append((st.st_mtime_ns, st.st_size, fp))
                        total += st.st_size
                    except OSError:
                        continue
            if total <= self.max_disk_bytes:
                return
            entries.sort(key=lambda item: item[0])
            for _, sz, fp in entries:
                if total <= self.max_disk_bytes:
                    break
                try:
                    fp.unlink()
                    total -= sz
                except OSError:
                    continue
        finally:
            with self._lock:
                self._evicting = False

    def put_png(self, book_id, page, data, dpi=1500, fmt='rgb', crop=False, expected_gen=None):
        key = self._norm_key(book_id, page, dpi, fmt, crop)
        if not self._store_png_mem(key, data, expected_gen=expected_gen):
            return data
        disk = self._png_path(*key)
        if disk is not None:
            try:
                with self._lock:
                    if expected_gen is not None and self._generation != expected_gen:
                        return data
                _atomic_write(disk, data)
                self._evict_disk_if_needed(force=(len(data) >= self.max_disk_bytes // 4))
            except OSError:
                pass
        return data

    def _get_json(self, book_id, page, dpi, kind):
        key = (str(book_id), int(page), int(dpi), kind)
        with self._lock:
            cached = self._layouts.pop(key, None)
            if cached is not None:
                self._layouts[key] = cached
                return cached
            gen = self._generation
        disk = self._json_path(book_id, page, dpi, kind)
        if disk is not None and disk.is_file():
            try:
                data = json.loads(disk.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                return None
            self._store_json_mem(key, data, expected_gen=gen)
            return data
        return None

    def _store_json_mem(self, key, data, expected_gen=None):
        with self._lock:
            if expected_gen is not None and self._generation != expected_gen:
                return False
            self._layouts.pop(key, None)
            self._layouts[key] = data
            while len(self._layouts) > self.max_memory_layouts:
                self._layouts.popitem(last=False)
        return True

    def _put_json(self, book_id, page, dpi, kind, data, expected_gen=None):
        key = (str(book_id), int(page), int(dpi), kind)
        if not self._store_json_mem(key, data, expected_gen=expected_gen):
            return data
        disk = self._json_path(book_id, page, dpi, kind)
        if disk is not None:
            try:
                with self._lock:
                    if expected_gen is not None and self._generation != expected_gen:
                        return data
                _atomic_write(disk, json.dumps(data, ensure_ascii=False).encode('utf-8'))
            except OSError:
                pass
        return data

    def get_words(self, book_id, page, dpi=1500):
        return self._get_json(book_id, page, dpi, 'words')

    def put_words(self, book_id, page, words_data, dpi=1500, expected_gen=None):
        return self._put_json(book_id, page, dpi, 'words', words_data, expected_gen=expected_gen)

    def get_layout(self, book_id, page, dpi=1500):
        return self._get_json(book_id, page, dpi, 'layout')

    def put_layout(self, book_id, page, layout_data, dpi=1500, expected_gen=None):
        return self._put_json(book_id, page, dpi, 'layout', layout_data, expected_gen=expected_gen)

    def render_page(self, book_id, pdf_source_fn, page, dpi=1500, fmt='rgb', crop=False):
        """Return cached PNG bytes for `(book_id, page, dpi, fmt, crop)`, rendering on miss."""
        key = self._norm_key(book_id, page, dpi, fmt, crop)
        hit = self.get_png(*key)
        if hit is not None:
            return hit
        with self._lock:
            cached = self._pages.pop(key, None)
            if cached is not None:
                self._pages[key] = cached
                return cached
            wait_event = self._render_inflight.get(key)
            if wait_event is None:
                my_event = threading.Event()
                self._render_inflight[key] = my_event
                gen = self._generation
                is_owner = True
            else:
                is_owner = False
        if not is_owner:
            wait_event.wait(timeout=30.0)
            hit = self.get_png(*key)
            if hit is not None:
                return hit
            with self._lock:
                gen = self._generation
            source = pdf_source_fn() if callable(pdf_source_fn) else pdf_source_fn
            png = render_pdf_page(source, key[1], scale_to=key[2], fmt=key[3], crop=key[4])
            return self.put_png(key[0], key[1], png, dpi=key[2], fmt=key[3], crop=key[4], expected_gen=gen)
        try:
            source = pdf_source_fn() if callable(pdf_source_fn) else pdf_source_fn
            png = render_pdf_page(source, key[1], scale_to=key[2], fmt=key[3], crop=key[4])
            return self.put_png(key[0], key[1], png, dpi=key[2], fmt=key[3], crop=key[4], expected_gen=gen)
        finally:
            with self._lock:
                if self._render_inflight.get(key) is my_event:
                    self._render_inflight.pop(key, None)
            my_event.set()

    def prefetch_pages(self, book_id, pdf_source_fn, pages, dpi=1500, fmt='rgb', crop=False):
        """Schedule deduplicated background renders for `pages` using max_workers=2."""
        norm_fmt = normalize_render_format(fmt)
        scale = int(dpi)
        crop_b = bool(crop)
        scheduled = []
        for raw_page in pages or ():
            try:
                page_num = int(raw_page)
            except (TypeError, ValueError):
                continue
            if page_num < 1:
                continue
            key = (str(book_id), page_num, scale, norm_fmt, crop_b)
            if self.get_png(*key) is not None:
                continue
            with self._lock:
                if self._closed or key in self._inflight:
                    continue
                self._inflight.add(key)

            def _job(k=key, fn=pdf_source_fn):
                try:
                    if self.get_png(*k) is None:
                        self.render_page(k[0], fn, k[1], dpi=k[2], fmt=k[3], crop=k[4])
                except Exception:
                    pass
                finally:
                    with self._lock:
                        self._inflight.discard(k)

            self._executor.submit(_job)
            scheduled.append(page_num)
        return scheduled

    def clear(self):
        with self._lock:
            self._generation += 1
            self._pages.clear()
            self._layouts.clear()
            self._mem_bytes = 0

    def shutdown(self, wait=False):
        with self._lock:
            self._closed = True
            executor = self._executor
        if executor is not None:
            executor.shutdown(wait=wait)


DEFAULT_PAGE_CACHE = PageRenderCache()
atexit.register(DEFAULT_PAGE_CACHE.shutdown)


def configure_page_cache(cache_dir=None, max_memory_pages=None, max_memory_layouts=None,
                         max_memory_bytes=None, max_disk_bytes=None):
    """Configure the module-level `DEFAULT_PAGE_CACHE` (e.g. with DATA / 'pages')."""
    DEFAULT_PAGE_CACHE.configure(cache_dir, max_memory_pages, max_memory_layouts,
                                 max_memory_bytes, max_disk_bytes)
    return DEFAULT_PAGE_CACHE


def prefetch_pages(book_id, pdf_source_fn, pages, cache=None, dpi=1500, fmt='rgb', crop=False):
    """Predictive background PDF page prefetcher (deduplicated, bounded pool)."""
    target = cache if cache is not None else DEFAULT_PAGE_CACHE
    return target.prefetch_pages(book_id, pdf_source_fn, pages, dpi=dpi, fmt=fmt, crop=crop)
