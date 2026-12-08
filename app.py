"""Local HTTP adapter. Bind exclusively to loopback."""
import argparse
import errno
import fcntl
import json
import mimetypes
import os
import re
import sqlite3
import sys
from contextlib import contextmanager
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, unquote, urlsplit

import shelf
from books import DEMO, command, extract, fragments, fragment_location as book_fragment_location
from narration import NarrationCache
from providers import MockProvider, OpenAIProvider, context
from voice import VoiceBusy, can_listen, can_wake, cloud_speech, speak, transcribe, transcribe_pcm, wake_feed, wake_stop

WEB = Path(__file__).resolve().parent / 'web'
DEFAULT_PORT = 8765
DATA = Path(os.environ.get('LECTOR_DATA', Path.home() / '.local/share/lector-omarchy'))
LIBRARY = shelf.root(DATA)
NARRATION = NarrationCache(DATA / 'narration')
STATIC = {'/': 'index.html', '/style.css': 'style.css', '/app.mjs': 'app.mjs', '/flow.mjs': 'flow.mjs'}


@contextmanager
def database():
    db = sqlite3.connect(DATA / 'library.sqlite3')
    try:
        with db:
            yield db
    finally:
        db.close()


def initialize():
    with database() as db:
        db.execute('CREATE TABLE IF NOT EXISTS books (id TEXT PRIMARY KEY, book TEXT, pdf BLOB, position INTEGER DEFAULT 0)')
        columns = {row[1] for row in db.execute('PRAGMA table_info(books)')}
        if 'source' not in columns:
            db.execute('ALTER TABLE books ADD COLUMN source TEXT')
        demo = dict(id='demo', title='Una pregunta cambia la lectura', kind='demo', pages=len(DEMO), parts=fragments(DEMO))
        db.execute('INSERT OR IGNORE INTO books (id, book) VALUES (?, ?)', ('demo', json.dumps(demo)))


def refresh_library():
    """Incorporar PDF/EPUB nuevos de la carpeta dedicada al catálogo."""
    with database() as db:
        known = {row[0] for row in db.execute('SELECT id FROM books')}

    def insert(book, source):
        with database() as db:
            db.execute('INSERT OR IGNORE INTO books (id, book, pdf, source) VALUES (?, ?, NULL, ?)',
                       (book['id'], json.dumps(book), source))
        known.add(book['id'])

    try:
        return shelf.sync(LIBRARY, known.__contains__, insert)
    except OSError as exc:
        print(f'No se pudo revisar la biblioteca: {exc}', file=sys.stderr, flush=True)
        return 0


@lru_cache(maxsize=3)
def read_book(identifier):
    with database() as db:
        row = db.execute('SELECT book FROM books WHERE id=?', (identifier,)).fetchone()
    if not row:
        raise ValueError('No se encontró el libro.')
    return json.loads(row[0])


@lru_cache(maxsize=8)
def book_pdf(identifier):
    """PDF importado (BLOB) o copiado a mano en la biblioteca."""
    with database() as db:
        row = db.execute('SELECT pdf, source FROM books WHERE id=?', (identifier,)).fetchone()
    data = row and (row[0] or shelf.read_source(LIBRARY, row[1]))
    if not data:
        raise ValueError('No se encontró el PDF del libro.')
    return data


@lru_cache(maxsize=8)
def render_pdf(identifier, page):
    return command(['pdftoppm', '-f', str(page), '-l', str(page), '-scale-to', '1500',
                    '-singlefile', '-png', '-'], book_pdf(identifier))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def output(self, body, mime='application/json', status=200):
        if mime == 'application/json':
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'self'; media-src 'self' blob:; object-src 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def body(self, limit):
        size = int(self.headers.get('Content-Length', 0))
        if not 0 < size <= limit:
            raise ValueError('El tamaño del envío no es válido.')
        data = self.rfile.read(size)
        if len(data) != size:
            raise ValueError('El envío quedó incompleto.')
        return data

    def read_json(self):
        result = json.loads(self.body(24576))
        if not isinstance(result, dict):
            raise ValueError('Se esperaba un objeto JSON.')
        return result

    def do_GET(self):
        self.dispatch(False)

    def do_POST(self):
        self.dispatch(True)

    def dispatch(self, post):
        origin = f'http://127.0.0.1:{self.server.server_port}'
        try:
            if self.headers.get('Host') != origin.removeprefix('http://'):
                return self.output({'error': 'Servidor local.'}, status=403)
            if post and self.headers.get('Origin') != origin:
                return self.output({'error': 'Solicitud fuera de la aplicación.'}, status=403)
            self.route(urlsplit(self.path).path, post)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (ValueError, KeyError, TypeError) as exc:
            self.output({'error': str(exc)}, status=400)
        except HTTPError as exc:
            self.output({'error': f'OpenAI devolvió un error HTTP {exc.code}.'}, status=502)
        except (URLError, TimeoutError):
            self.output({'error': 'Se agotó el tiempo de conexión o el servicio es inaccesible.'}, status=502)

    def route(self, path, post):
        if not post and path in STATIC:
            file = WEB / STATIC[path]
            return self.output(file.read_bytes(), mimetypes.guess_type(file.name)[0] or 'text/javascript')
        if not post and path == '/config':
            return self.output(dict(voice=can_listen(), wake=can_wake(),
                                    openai=bool(os.environ.get('OPENAI_API_KEY')),
                                    chatgpt=self.server.auth.status(), library=str(LIBRARY)))
        if not post and path == '/models/api':
            return self.output(list(OpenAIProvider.models))
        if not post and path == '/models/chatgpt':
            return self.output(self.server.auth.models())
        if not post and path == '/auth/callback':
            message = self.server.auth.finish(urlsplit(self.path).query,
                                              f'http://127.0.0.1:{self.server.server_port}/auth/callback')
            return self.output(message.encode(), 'text/plain; charset=utf-8')
        if not post and path == '/books':
            refresh_library()
            with database() as db:
                rows = db.execute('SELECT book FROM books ORDER BY rowid DESC').fetchall()
            return self.output([{k: book[k] for k in ('id', 'title', 'kind')} for (value,) in rows
                                for book in [json.loads(value)]])
        match = re.fullmatch(r'/books/(demo|[a-f0-9]{64})(?:/page/(\d{1,6}))?', path)
        if not post and match:
            identifier, page = match.groups()
            book = read_book(identifier)
            if page is not None:
                if not 1 <= int(page) <= book['pages']:
                    raise ValueError('Número de página inválido.')
                return self.output(render_pdf(identifier, int(page)), 'image/png')
            with database() as db:
                position, = db.execute('SELECT position FROM books WHERE id=?', (identifier,)).fetchone()
            return self.output(dict(book, position=position, narrationSaved=NARRATION.saved(identifier),
                                    cloudNarrationSaved=NARRATION.saved(identifier, 'cloud')))
        locate_match = re.fullmatch(r'/books/(demo|[a-f0-9]{64})/page/(\d{1,6})/locate', path)
        if not post and locate_match:
            identifier, page = locate_match.groups()
            try:
                position = int(parse_qs(urlsplit(self.path).query).get('position', ['-1'])[0])
            except (TypeError, ValueError):
                position = -1
            book = read_book(identifier)
            if not 0 <= position < len(book['parts']):
                raise ValueError('Posición de fragmento inválida.')
            part = book['parts'][position]
            location = book_fragment_location(book_pdf(identifier), part['page'], part['text'])
            if location is None:
                return self.output({'locatable': False})
            return self.output(dict(location, locatable=True))
        if not post:
            return self.output({'error': 'Ruta desconocida.'}, status=404)
        if path == '/auth/start':
            return self.output(dict(url=self.server.auth.start(f'http://127.0.0.1:{self.server.server_port}/auth/callback')))
        if path == '/auth/logout':
            return self.output(dict(revoked=self.server.auth.logout()))
        if path == '/import':
            data = self.body(50 * 1024 * 1024)
            name = unquote(self.headers.get('X-Book-Name', ''))
            book = extract(name, data)
            with database() as db:
                row = db.execute('SELECT source FROM books WHERE id=?', (book['id'],)).fetchone()
            source = None
            if not (row and shelf.stored(LIBRARY, row[0])):
                try:
                    source = str(shelf.put(LIBRARY, name, data, book['kind']))
                except OSError as exc:
                    print(f'No se pudo copiar a la biblioteca: {exc}', file=sys.stderr, flush=True)
            with database() as db:
                db.execute('INSERT OR IGNORE INTO books (id, book, pdf) VALUES (?, ?, ?)',
                           (book['id'], json.dumps(book), data if book['kind'] == 'pdf' else None))
                if source:
                    db.execute('UPDATE books SET source=? WHERE id=?', (source, book['id']))
            return self.output(dict(id=book['id']))
        if path == '/transcribe':
            return self.output(dict(text=transcribe(self.body(2 * 1024 * 1024))))
        if path == '/transcribe/pcm':
            return self.output(dict(text=transcribe_pcm(self.body(2 * 1024 * 1024))))
        if path == '/wake':
            session = self.headers.get('X-Wake-Session', '')
            detected, text = wake_feed(session, self.body(256 * 1024))
            return self.output(dict(wake=detected, text=text))
        if path == '/wake/stop':
            wake_stop(self.read_json().get('session'))
            return self.output({'ok': True})
        data = self.read_json()
        if path in ('/speak', '/narration'):
            voice_mode = data.get('voiceMode', 'local')
            if voice_mode not in ('local', 'cloud'):
                raise ValueError('Modo de voz inválido.')
        if path == '/narration' or (path == '/speak' and 'id' in data):
            identifier, index = data.get('id'), data.get('position')
            if not isinstance(identifier, str) or not re.fullmatch(r'demo|[a-f0-9]{64}', identifier):
                raise ValueError('Identificador de libro inválido.')
            parts = read_book(identifier)['parts']
            if type(index) is not int or not 0 <= index < len(parts):
                raise ValueError('Posición inválida.')
            mode = 'play' if path == '/speak' else data.get('mode')
            if mode not in ('play', 'prefetch', 'prepare', 'save') or (path == '/narration' and mode == 'play'):
                raise ValueError('Modo de narración inválido.')
            try:
                audio = NARRATION.clip(identifier, index, parts[index]['text'], mode, len(parts), voice_mode)
            except VoiceBusy:
                return self.output({'error': 'Voz ocupada.'}, status=409)
            except OSError as exc:
                raise ValueError('No se pudo acceder a la narración guardada.') from exc
            if mode == 'play':
                return self.output(audio, 'audio/wav')
            return self.output({'ok': True})
        if path == '/speak':
            word = data.get('text')
            if not isinstance(word, str) or not 1 <= len(word) <= 4000:
                raise ValueError('Texto de audio inválido.')
            return self.output(cloud_speech(word) if voice_mode == 'cloud' else speak(word), 'audio/wav')
        if path in ('/progress', '/ask'):
            identifier = data.get('id')
            if not isinstance(identifier, str) or not re.fullmatch(r'demo|[a-f0-9]{64}', identifier):
                raise ValueError('Identificador de libro inválido.')
            book = read_book(identifier)
            index = data.get('position')
            if type(index) is not int or not 0 <= index < len(book['parts']):
                raise ValueError('Posición inválida.')
            if path == '/progress':
                with database() as db:
                    db.execute('UPDATE books SET position=? WHERE id=?', (index, identifier))
                return self.output({'ok': True})
            question = data.get('question')
            if not isinstance(question, str) or not 1 <= len(question.strip()) <= 600:
                raise ValueError('Escribí una pregunta de hasta 600 caracteres.')
            available = {'mock': MockProvider(), 'api': OpenAIProvider(), 'chatgpt': self.server.auth}
            provider = available[data.get('provider', 'mock')]
            history = data.get('history', [])[-4:]
            if not isinstance(history, list) or any(not isinstance(turn, dict) for turn in history):
                raise ValueError('Historial inválido.')
            model = data.get('model', '')
            if not isinstance(model, str):
                raise ValueError('Modelo inválido.')
            excerpts = context(book, index, question)
            if model and data.get('provider') in ('api', 'chatgpt'):
                answer = provider.answer(question, excerpts, history, model=model)
            else:
                answer = provider.answer(question, excerpts, history)
            return self.output(dict(answer=answer[:4000]))
        return self.output({'error': 'Ruta desconocida.'}, status=404)


def main():
    from chatgpt import ChatGPTProvider
    parser = argparse.ArgumentParser(description='Lector local de PDF y EPUB')
    startup = parser.add_mutually_exclusive_group()
    startup.add_argument('--port', type=int, default=DEFAULT_PORT)
    startup.add_argument('--desktop', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.exit(2, 'El puerto debe estar entre 0 y 65535.\n')
    os.umask(0o077)
    DATA.mkdir(parents=True, exist_ok=True)
    try:
        shelf.ensure(LIBRARY)
    except OSError as exc:
        print(f'No se pudo crear la carpeta de la biblioteca: {exc}', file=sys.stderr, flush=True)
    with (DATA / 'instance.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.exit(1, 'Ya hay un lector usando esta biblioteca.\n')
        initialize()
        with ThreadingHTTPServer(('127.0.0.1', args.port), Handler, bind_and_activate=False) as server:
            port = args.port
            try:
                try:
                    server.server_bind()
                except OSError as exc:
                    if not args.desktop or exc.errno != errno.EADDRINUSE:
                        raise
                    port = 0
                    server.server_address = ('127.0.0.1', port)
                    server.server_bind()
                server.server_activate()
            except OSError as exc:
                if port and exc.errno == errno.EADDRINUSE:
                    parser.exit(1, f'El puerto {port} está ocupado.\n')
                parser.exit(1, f'No se pudo abrir el servidor local (puerto {port}, error {exc.errno}).\n')
            server.auth = ChatGPTProvider(DATA)
            print(f'http://127.0.0.1:{server.server_port}', flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass


if __name__ == '__main__':
    main()
