"""Extract bounded, ordered text using Poppler or the EPUB spine."""
import hashlib
import io
import json
import os
import posixpath
import re
import struct
import subprocess
import tempfile
import threading
import unicodedata
import zipfile
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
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
    def __init__(self):
        super().__init__()
        self.skip = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style', 'head', 'svg'):
            self.skip += 1
        if not self.skip and tag in ('p', 'br', 'li', 'div', 'section', 'h1', 'h2', 'h3', 'tr'):
            self.parts.append(' ')

    def handle_endtag(self, tag):
        if tag in ('script', 'style', 'head', 'svg'):
            self.skip = max(0, self.skip - 1)
        if tag in ('p', 'li', 'div', 'section', 'h1', 'h2', 'h3', 'td'):
            self.parts.append(' ')

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def command(args, data=None, timeout=40):
    try:
        result = subprocess.run(args, input=data, capture_output=True, timeout=timeout, check=True)
    except FileNotFoundError as exc:
        raise ValueError(f'Falta instalar {args[0]}.') from exc
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f'{args[0]} no pudo procesar el archivo o el audio.') from exc
    return result.stdout


def epub_sections(data):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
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
        for ref in package.findall('./{*}spine/{*}itemref'):
            if ref.get('linear') == 'no':
                continue
            link = urlsplit(manifest[ref.attrib['idref']])
            if link.scheme or link.netloc:
                continue
            entry = posixpath.normpath(posixpath.join(posixpath.dirname(opf), unquote(link.path)))
            html = XHTML()
            html.feed(archive.read(entry).decode('utf-8-sig', errors='replace'))
            sections.append(''.join(html.parts))
        return (title.text or '') if title is not None else '', sections


def fragments(sections, *, visual_pages=False):
    result = []
    for page, raw in enumerate(sections, 1):
        text = re.sub(r'(?<=\w)-\s*\n\s*(?=\w)', '', raw)
        text = ' '.join(text.split())
        if visual_pages and not text:
            text = 'Esta página está disponible en vista de página y no contiene texto extraíble.'
        for sentence in re.split(r'(?<=[.!?…])\s+', text):
            while len(sentence) > 300:
                split = sentence.rfind(' ', 120, 300)
                split = 300 if split == -1 else split
                result.append(dict(page=page, text=sentence[:split]))
                sentence = sentence[split:].strip()
            if sentence:
                result.append(dict(page=page, text=sentence))
            if len(result) > 60000:
                raise ValueError('El documento contiene demasiados fragmentos.')
    if not result:
        raise ValueError('El archivo no contiene texto legible.')
    return result


def extract(name, data):
    kind = name.rsplit('.', 1)[-1].lower()
    if kind == 'pdf' and data.lstrip().startswith(b'%PDF-'):
        title = name.rsplit('.', 1)[0]
        raw = command(['pdftotext', '-enc', 'UTF-8', '-', '-'], data)
        if len(raw) > 8_000_000:
            raise ValueError('El texto extraído supera 8 MB.')
        sections = raw.decode().removesuffix('\f').split('\f')
    elif kind == 'epub':
        try:
            title, sections = epub_sections(data)
        except (KeyError, ET.ParseError, zipfile.BadZipFile, RuntimeError) as exc:
            raise ValueError('No se pudo abrir el EPUB.') from exc
    else:
        raise ValueError('Elegí un PDF o EPUB válido.')
    return dict(id=hashlib.sha256(data).hexdigest(), title=title or name, kind=kind,
                parts=fragments(sections, visual_pages=kind == 'pdf'), pages=len(sections))


def png_size(data):
    """Dimensiones (ancho, alto) en píxeles de una imagen PNG, leídas del IHDR."""
    if data[:8] != b'\x89PNG\r\n\x1a\n':
        raise ValueError('La imagen renderizada no es un PNG.')
    return struct.unpack('>II', data[16:24])


def render_size(data, page):
    """Tamaño en píxeles de la página renderizada por pdftoppm a escala fija."""
    png = command(['pdftoppm', '-f', str(page), '-l', str(page), '-scale-to', '1500',
                   '-singlefile', '-png', '-'], data)
    return png_size(png)


def page_words(data, page):
    """Palabras de la página con su rect en puntos PDF (origen arriba-izquierda)."""
    html = command(['pdftotext', '-bbox', '-f', str(page), '-l', str(page), '-', '-'], data).decode('utf-8')
    page_match = re.search(r'<page width="([\d.]+)" height="([\d.]+)"', html)
    width = float(page_match.group(1)) if page_match else None
    height = float(page_match.group(2)) if page_match else None
    words = []
    for match in re.finditer(
            r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">([^<]*)</word>', html):
        words.append(dict(xMin=float(match.group(1)), yMin=float(match.group(2)),
                          xMax=float(match.group(3)), yMax=float(match.group(4)),
                          text=match.group(5)))
    return dict(width=width, height=height, words=words)


def _norm_word(word):
    return ''.join(c for c in unicodedata.normalize('NFD', word.lower())
                   if not unicodedata.combining(c)).strip('.,;:¡¿!?()[]"\'…')


def locate_fragment(data, page, fragment):
    """Rect del pasaje en puntos PDF, o None si no se localiza con certeza.

    Busca las palabras del pasaje como subsecuencia ordenada de las palabras de
    la página (ignorando mayúsculas, acentos y puntuación adjunta) y devuelve el
    rectángulo que las contiene. Nunca inventa coordenadas: si el pasaje no se
    encuentra, devuelve None.
    """
    layout = page_words(data, page)
    if layout['width'] is None or not layout['words']:
        return None
    target = [_norm_word(w) for w in fragment.split() if _norm_word(w)]
    if not target:
        return None
    words = layout['words']
    span = None
    m = len(target)
    for start in range(len(words) - m + 1):
        if all(_norm_word(words[start + k]['text']) == target[k] for k in range(m)):
            span = range(start, start + m)
            break
    if span is None:
        return None
    return dict(xMin=min(words[p]['xMin'] for p in span),
                yMin=min(words[p]['yMin'] for p in span),
                xMax=max(words[p]['xMax'] for p in span),
                yMax=max(words[p]['yMax'] for p in span))


def page_layout(data, page):
    """Coordenadas de palabras y tamaño de imagen de una página.

    Devuelve dict con width/height del PDF en puntos, la lista de palabras con
    sus rectos, y imageSize (ancho, alto en píxeles) de la imagen renderizada
    por pdftoppm a escala fija. Nunca se inventan coordenadas.
    """
    layout = page_words(data, page)
    image_size = render_size(data, page)
    layout['imageSize'] = dict(width=image_size[0], height=image_size[1])
    return layout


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


def fragment_location(data, page, fragment):
    """Rect del pasaje en píxeles de la imagen renderizada, o None.

    Devuelve dict con x, y, width, height en píxeles de la imagen de pdftoppm,
    más imageWidth/imageHeight. Devuelve None si el pasaje no es localizable,
    sin inventar coordenadas.
    """
    rect = locate_fragment(data, page, fragment)
    if rect is None:
        return None
    layout = page_layout(data, page)
    return scale_rect(rect, layout)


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


def _extract_pdf_toc(data):
    """Extract PDF bookmarks/outline as [{title, page, level}] using pdftohtml."""
    if not data or not data.lstrip().startswith(b'%PDF-'):
        return []
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix='.pdf', delete=False) as tf:
            tf.write(data)
            tmp_path = tf.name
        raw = command(
            ['pdftohtml', '-xml', '-i', '-f', '1', '-l', '1', '-stdout', tmp_path],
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


def _extract_epub_toc(data):
    """Extract EPUB3 nav or EPUB2 NCX table of contents as [{title, page, level}]."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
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


def extract_toc(name, data):
    """Extract table of contents for a PDF or EPUB as [{title, page, level}].

    Returns an empty list gracefully when the document has no outline/TOC or
    cannot be parsed.
    """
    kind = (name or '').rsplit('.', 1)[-1].lower()
    if kind == 'pdf' or (data and data.lstrip().startswith(b'%PDF-')):
        return _extract_pdf_toc(data)
    if kind == 'epub':
        return _extract_epub_toc(data)
    return []


# ---------------------------------------------------------------------------
# Bounded LRU + on-disk page render cache & predictive background prefetcher
# ---------------------------------------------------------------------------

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
    """Bounded in-memory LRU + optional on-disk cache for PDF pages and layout JSON."""

    def __init__(self, cache_dir=None, max_memory_pages=64, max_memory_layouts=128):
        self.cache_dir = Path(cache_dir) if cache_dir is not None else None
        self.max_memory_pages = max(1, int(max_memory_pages))
        self.max_memory_layouts = max(1, int(max_memory_layouts))
        self._pages = OrderedDict()
        self._layouts = OrderedDict()
        self._lock = threading.Lock()
        self._inflight = set()
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix='lumbre-page')

    def configure(self, cache_dir=None, max_memory_pages=None, max_memory_layouts=None):
        with self._lock:
            if cache_dir is not None:
                self.cache_dir = Path(cache_dir)
            if max_memory_pages is not None:
                self.max_memory_pages = max(1, int(max_memory_pages))
            if max_memory_layouts is not None:
                self.max_memory_layouts = max(1, int(max_memory_layouts))

    @staticmethod
    def _safe_id(book_id):
        return re.sub(r'[^a-zA-Z0-9_-]', '', str(book_id or '')) or 'unknown'

    def _png_path(self, book_id, page, dpi):
        if self.cache_dir is None:
            return None
        return self.cache_dir / self._safe_id(book_id) / f'p{int(page)}-d{int(dpi)}.png'

    def _json_path(self, book_id, page, dpi, kind):
        if self.cache_dir is None:
            return None
        return self.cache_dir / self._safe_id(book_id) / f'p{int(page)}-d{int(dpi)}.{kind}.json'

    def get_png(self, book_id, page, dpi=1500):
        key = (str(book_id), int(page), int(dpi))
        with self._lock:
            cached = self._pages.pop(key, None)
            if cached is not None:
                self._pages[key] = cached
                return cached
        disk = self._png_path(*key)
        if disk is not None and disk.is_file():
            try:
                data = disk.read_bytes()
            except OSError:
                return None
            self._store_png_mem(key, data)
            return data
        return None

    def _store_png_mem(self, key, data):
        with self._lock:
            self._pages.pop(key, None)
            self._pages[key] = data
            while len(self._pages) > self.max_memory_pages:
                self._pages.popitem(last=False)

    def put_png(self, book_id, page, data, dpi=1500):
        key = (str(book_id), int(page), int(dpi))
        self._store_png_mem(key, data)
        disk = self._png_path(*key)
        if disk is not None:
            try:
                _atomic_write(disk, data)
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
        disk = self._json_path(book_id, page, dpi, kind)
        if disk is not None and disk.is_file():
            try:
                data = json.loads(disk.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                return None
            self._store_json_mem(key, data)
            return data
        return None

    def _store_json_mem(self, key, data):
        with self._lock:
            self._layouts.pop(key, None)
            self._layouts[key] = data
            while len(self._layouts) > self.max_memory_layouts:
                self._layouts.popitem(last=False)

    def _put_json(self, book_id, page, dpi, kind, data):
        key = (str(book_id), int(page), int(dpi), kind)
        self._store_json_mem(key, data)
        disk = self._json_path(book_id, page, dpi, kind)
        if disk is not None:
            try:
                _atomic_write(disk, json.dumps(data, ensure_ascii=False).encode('utf-8'))
            except OSError:
                pass
        return data

    def get_words(self, book_id, page, dpi=1500):
        return self._get_json(book_id, page, dpi, 'words')

    def put_words(self, book_id, page, words_data, dpi=1500):
        return self._put_json(book_id, page, dpi, 'words', words_data)

    def get_layout(self, book_id, page, dpi=1500):
        return self._get_json(book_id, page, dpi, 'layout')

    def put_layout(self, book_id, page, layout_data, dpi=1500):
        return self._put_json(book_id, page, dpi, 'layout', layout_data)

    def render_page(self, book_id, pdf_bytes_fn, page, dpi=1500):
        """Return cached PNG bytes for `(book_id, page, dpi)`, rendering on miss."""
        page_num = int(page)
        scale = int(dpi)
        hit = self.get_png(book_id, page_num, scale)
        if hit is not None:
            return hit
        pdf_bytes = pdf_bytes_fn() if callable(pdf_bytes_fn) else pdf_bytes_fn
        png = command(
            ['pdftoppm', '-f', str(page_num), '-l', str(page_num),
             '-scale-to', str(scale), '-singlefile', '-png', '-'],
            pdf_bytes,
        )
        return self.put_png(book_id, page_num, png, scale)

    def prefetch_pages(self, book_id, pdf_bytes_fn, pages, dpi=1500):
        """Schedule deduplicated background renders for `pages` using max_workers=2."""
        scale = int(dpi)
        scheduled = []
        for raw_page in pages or ():
            try:
                page_num = int(raw_page)
            except (TypeError, ValueError):
                continue
            if page_num < 1:
                continue
            key = (str(book_id), page_num, scale)
            if self.get_png(*key) is not None:
                continue
            with self._lock:
                if key in self._inflight:
                    continue
                self._inflight.add(key)

            def _job(k=key, fn=pdf_bytes_fn):
                try:
                    if self.get_png(*k) is None:
                        self.render_page(k[0], fn, k[1], k[2])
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
            self._pages.clear()
            self._layouts.clear()


DEFAULT_PAGE_CACHE = PageRenderCache()


def configure_page_cache(cache_dir=None, max_memory_pages=None, max_memory_layouts=None):
    """Configure the module-level `DEFAULT_PAGE_CACHE` (e.g. with DATA / 'pages')."""
    DEFAULT_PAGE_CACHE.configure(cache_dir, max_memory_pages, max_memory_layouts)
    return DEFAULT_PAGE_CACHE


def prefetch_pages(book_id, pdf_bytes_fn, pages, cache=None, dpi=1500):
    """Predictive background PDF page prefetcher (deduplicated, bounded pool)."""
    target = cache if cache is not None else DEFAULT_PAGE_CACHE
    return target.prefetch_pages(book_id, pdf_bytes_fn, pages, dpi=dpi)
