"""Extract bounded, ordered text using Poppler or the EPUB spine."""
import hashlib
import io
import posixpath
import re
import struct
import subprocess
import unicodedata
import zipfile
from html.parser import HTMLParser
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
