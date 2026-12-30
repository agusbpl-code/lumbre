"""Local HTTP adapter. Bind exclusively to loopback."""
import argparse
import atexit
import errno
import fcntl
import gzip
import hashlib
import hmac
import io
import json
import mimetypes
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, unquote, urlsplit
from urllib.request import Request, urlopen

import actions as action_router
import annotations as annotation_store
import backup as backup_mod
import books as books_mod
import db as db_mod
import lookup as lookup_mod
import memory as memory_mod
import notebooks as notebooks_mod
import opds as opds_mod
import providers as providers_mod
import shelf
import stats as stats_mod
from books import DEMO, command, extract, fragments, fragment_location as book_fragment_location
from narration import NarrationCache
from providers import MockProvider, OllamaProvider, OpenAIProvider, context
from voice import VoiceBusy, active_stt_backend, can_listen, can_wake, cloud_speech, speak, transcribe, transcribe_pcm, wake_feed, wake_stop

WEB = Path(__file__).resolve().parent / 'web'
DEFAULT_PORT = 8765
HUB_DEFAULT_PORT = 8788
DATA = Path(os.environ.get('LECTOR_DATA', Path.home() / '.local/share/lector-omarchy'))
DB_PATH = DATA / 'library.sqlite3'
LIBRARY = shelf.root(DATA)
MEMORY_DIR = memory_mod.memory_root(DATA, LIBRARY)
NOTEBOOKS_DIR = notebooks_mod.notebooks_root(DATA, LIBRARY)
HUB_URL = os.environ.get('LUMBRE_HUB_URL', '').strip()
DEVICE_ID = stats_mod.sanitize_device_name(os.environ.get('LUMBRE_DEVICE_ID') or socket.gethostname())
NARRATION = NarrationCache(DATA / 'narration')
STATIC = {'/': 'index.html', '/style.css': 'style.css', '/app.mjs': 'app.mjs', '/flow.mjs': 'flow.mjs'}
BOOK_ID_RE = r'demo|[a-f0-9]{64}'
_RE_BOOK_ID = re.compile(BOOK_ID_RE)
_RE_BOOK = re.compile(rf'/books/({BOOK_ID_RE})(?:/page/(\d{{1,6}}))?')
_RE_BOOK_COVER = re.compile(rf'/books/({BOOK_ID_RE})/cover')
_RE_TOC = re.compile(rf'/books/({BOOK_ID_RE})/toc')
_RE_ANN = re.compile(rf'/books/({BOOK_ID_RE})/annotations')
_RE_ANN_ITEM = re.compile(rf'/books/({BOOK_ID_RE})/annotations/([a-f0-9]{{32}})')
_RE_ANN_EXPORT = re.compile(rf'/books/({BOOK_ID_RE})/annotations/export\.md')
_RE_LOCATE = re.compile(rf'/books/({BOOK_ID_RE})/page/(\d{{1,6}})/locate')
_RE_PAGE_BLOCKS = re.compile(rf'/books/({BOOK_ID_RE})/page/(\d{{1,6}})/blocks')
_RE_PAGE_WORDS = re.compile(rf'/books/({BOOK_ID_RE})/page/(\d{{1,6}})/words')
_RE_TABLE_SUMMARY = re.compile(rf'/books/({BOOK_ID_RE})/table-summary')
_RE_COVER = re.compile(r'/cover/(.*)')
_RE_DEVICE_QUEUE = re.compile(r'/api/devices/([A-Za-z0-9._-]{1,48})/queue')
_RE_DEVICE_QUEUE_ITEM = re.compile(r'/api/devices/([A-Za-z0-9._-]{1,48})/queue/([a-f0-9]{32})')


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 64


_RESTORE_LOCK = threading.Lock()
_HUB_SYNC_LOCK = threading.Lock()
_DB_GATE_COND = threading.Condition(threading.Lock())
_DB_GATE_LOCAL = threading.local()
_DB_GATE_READERS = 0
_DB_GATE_WRITER_ACTIVE = False
_DB_GATE_WRITERS_WAITING = 0


@contextmanager
def _db_read_gate():
    global _DB_GATE_READERS
    depth = getattr(_DB_GATE_LOCAL, 'depth', 0)
    if depth > 0:
        _DB_GATE_LOCAL.depth = depth + 1
        try:
            yield
        finally:
            _DB_GATE_LOCAL.depth = depth
        return
    with _DB_GATE_COND:
        while _DB_GATE_WRITER_ACTIVE or _DB_GATE_WRITERS_WAITING > 0:
            _DB_GATE_COND.wait()
        _DB_GATE_READERS += 1
    _DB_GATE_LOCAL.depth = 1
    try:
        yield
    finally:
        _DB_GATE_LOCAL.depth = 0
        with _DB_GATE_COND:
            _DB_GATE_READERS -= 1
            if _DB_GATE_READERS == 0:
                _DB_GATE_COND.notify_all()


@contextmanager
def _db_write_gate():
    global _DB_GATE_WRITER_ACTIVE, _DB_GATE_WRITERS_WAITING
    with _DB_GATE_COND:
        _DB_GATE_WRITERS_WAITING += 1
        try:
            while _DB_GATE_WRITER_ACTIVE or _DB_GATE_READERS > 0:
                _DB_GATE_COND.wait()
            _DB_GATE_WRITER_ACTIVE = True
        finally:
            _DB_GATE_WRITERS_WAITING -= 1
    try:
        yield
    finally:
        with _DB_GATE_COND:
            _DB_GATE_WRITER_ACTIVE = False
            _DB_GATE_COND.notify_all()


@contextmanager
def database():
    with _db_read_gate():
        with db_mod.connection(DB_PATH) as conn:
            yield conn


def _get_playback_speed(conn):
    row = conn.execute("SELECT value FROM settings WHERE key='playback_speed'").fetchone()
    if not row:
        return 1.0
    return action_router.clamp_speed(row[0])


def _set_playback_speed(conn, rate):
    clamped = action_router.clamp_speed(rate)
    conn.execute(
        "INSERT INTO settings (key, value) VALUES ('playback_speed', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(clamped),),
    )
    return clamped


_KNOWN_PROVIDERS = ('mock', 'api', 'openai', 'chatgpt', 'ollama', 'gemini', 'openai_compat', 'local_cli')
_LLM_ACTION_PROVIDERS = ('api', 'openai', 'chatgpt', 'ollama', 'gemini', 'openai_compat', 'local_cli')
_SECRET_EXACT_KEYS = frozenset({'api_key', 'apikey', 'secret', 'token', 'password', 'credentials', 'authorization', 'auth_header'})
_SECRET_KEY_SUFFIXES = ('_api_key', '_apikey', '_secret', '_token', '_password', '_credential', '_credentials')
_RE_TABLE_SEP = re.compile(r'^[\s|+\-:=]+$')


def _normalize_provider_name(name):
    raw = str(name or 'mock').strip().lower()
    return raw or 'mock'


def _strip_secrets(obj):
    if isinstance(obj, dict):
        clean = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in _SECRET_EXACT_KEYS or kl.endswith(_SECRET_KEY_SUFFIXES):
                continue
            clean[k] = _strip_secrets(v)
        return clean
    if isinstance(obj, list):
        return [_strip_secrets(item) for item in obj]
    return obj


def _provider_models(cls_name, default=()):
    cls = getattr(providers_mod, cls_name, None)
    models = getattr(cls, 'models', None)
    if isinstance(models, (list, tuple)):
        return list(models)
    return list(default)


def _provider_catalog(auth=None):
    chatgpt_connected = False
    chatgpt_models = []
    if auth is not None:
        try:
            chatgpt_connected = bool((auth.status() or {}).get('connected'))
        except Exception:
            chatgpt_connected = False
        try:
            chatgpt_models = list(auth.models() or [])
        except Exception:
            chatgpt_models = []
    chatgpt_entry = {
        'id': 'chatgpt',
        'label': 'ChatGPT (OAuth)',
        'kind': 'oauth',
        'configured': chatgpt_connected,
        'env_vars': [],
        'models': chatgpt_models,
    }
    catalog_fn = getattr(providers_mod, 'get_provider_catalog', None)
    if callable(catalog_fn):
        try:
            catalog = catalog_fn()
            if isinstance(catalog, list):
                cleaned = _strip_secrets(catalog)
                if not any(isinstance(item, dict) and item.get('id') == 'chatgpt' for item in cleaned):
                    cleaned.append(chatgpt_entry)
                return cleaned
            if isinstance(catalog, dict):
                return _strip_secrets(catalog)
        except Exception:
            pass
    local_cli_cmd = (os.environ.get('LECTOR_CLI_COMMAND') or '').strip()
    local_cli_configured = bool(
        local_cli_cmd
        and not any(c.isspace() or ord(c) < 32 for c in local_cli_cmd)
        and shutil.which(local_cli_cmd)
    )
    return [
        {
            'id': 'mock',
            'label': 'Modo de prueba local',
            'kind': 'mock',
            'configured': True,
            'env_vars': [],
            'models': [],
        },
        {
            'id': 'ollama',
            'label': 'Ollama (local)',
            'kind': 'local',
            'configured': bool((os.environ.get('LECTOR_OLLAMA_URL') or '').strip()),
            'env_vars': ['LECTOR_OLLAMA_URL', 'LECTOR_OLLAMA_MODEL'],
            'models': _provider_models('OllamaProvider', OllamaProvider.models),
        },
        {
            'id': 'openai_compat',
            'label': 'Servidor OpenAI-compatible',
            'kind': 'local_or_cloud',
            'configured': bool((os.environ.get('OPENAI_COMPAT_URL') or '').strip()),
            'env_vars': ['OPENAI_COMPAT_URL', 'OPENAI_COMPAT_KEY', 'OPENAI_COMPAT_MODEL'],
            'models': _provider_models('OpenAICompatProvider', ()),
        },
        {
            'id': 'openai',
            'label': 'OpenAI API',
            'kind': 'cloud',
            'configured': bool((os.environ.get('OPENAI_API_KEY') or '').strip()),
            'env_vars': ['OPENAI_API_KEY', 'OPENAI_MODEL'],
            'models': _provider_models('OpenAIProvider', OpenAIProvider.models),
        },
        {
            'id': 'gemini',
            'label': 'Google Gemini API',
            'kind': 'cloud',
            'configured': bool((os.environ.get('GEMINI_API_KEY') or '').strip()),
            'env_vars': ['GEMINI_API_KEY', 'GEMINI_MODEL'],
            'models': _provider_models('GeminiApiProvider', ('gemini-2.5-flash', 'gemini-2.5-pro')),
        },
        {
            'id': 'local_cli',
            'label': 'CLI local (opcional)',
            'kind': 'cli',
            'configured': local_cli_configured,
            'env_vars': ['LECTOR_CLI_COMMAND', 'LECTOR_CLI_MODE'],
            'models': _provider_models('LocalCliProvider', ()),
        },
        chatgpt_entry,
    ]


_ANSI_ESCAPE_RE = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')
_AGY_MODEL_LINE_RE = re.compile(r'^([a-zA-Z0-9][a-zA-Z0-9._-]{2,})\s+(.+)$')
_AGY_MODELS_CACHE_TTL = 60.0
_AGY_MODELS_CACHE = {'ts': 0.0, 'models': None, 'bin': ''}


def _clear_agy_models_cache():
    _AGY_MODELS_CACHE['ts'] = 0.0
    _AGY_MODELS_CACHE['models'] = None
    _AGY_MODELS_CACHE['bin'] = ''


def _parse_agy_models_output(raw_output):
    models = []
    seen = set()
    for line in (raw_output or '').split('\n'):
        if '\r' in line:
            line = line.rsplit('\r', 1)[-1]
        line = _ANSI_ESCAPE_RE.sub('', line).strip()
        if not line:
            continue
        match = _AGY_MODEL_LINE_RE.match(line)
        if not match:
            continue
        model_id = match.group(1)
        if model_id.lower() in ('fetching', 'loading', 'available', 'model', 'id', 'error'):
            continue
        if model_id not in seen:
            seen.add(model_id)
            models.append(model_id)
    return models


def _fetch_agy_models(agy_bin):
    now = time.monotonic()
    if (
        _AGY_MODELS_CACHE['models'] is not None
        and _AGY_MODELS_CACHE['bin'] == agy_bin
        and (now - _AGY_MODELS_CACHE['ts']) < _AGY_MODELS_CACHE_TTL
    ):
        return list(_AGY_MODELS_CACHE['models'])
    try:
        proc = subprocess.run(
            [agy_bin, 'models'],
            capture_output=True,
            text=True,
            timeout=8,
        )
        parsed = _parse_agy_models_output(proc.stdout) if proc.returncode == 0 else []
    except (OSError, subprocess.SubprocessError):
        parsed = []
    if parsed:
        _AGY_MODELS_CACHE['ts'] = now
        _AGY_MODELS_CACHE['models'] = list(parsed)
        _AGY_MODELS_CACHE['bin'] = agy_bin
    else:
        _clear_agy_models_cache()
    return parsed


def _detect_local_cli_models():
    """Return selectable local CLI executables/models detected on PATH."""
    found = []
    seen = set()
    env_cmd = (os.environ.get('LECTOR_CLI_COMMAND') or '').strip()
    candidates = ([env_cmd] if env_cmd else []) + ['agy', 'gemini', 'claude', 'codex']
    for name in candidates:
        if not name or name in seen or any(c.isspace() or ord(c) < 32 for c in name):
            continue
        resolved = shutil.which(name)
        if resolved:
            seen.add(name)
            found.append(name)
            if name == 'agy':
                for sub in _fetch_agy_models(resolved):
                    entry = f'agy:{sub}'
                    if entry not in seen:
                        seen.add(entry)
                        found.append(entry)
    return found or list(_provider_models('LocalCliProvider', ())) or ['default']


def _detect_openai_compat_models():
    models = _provider_models('OpenAICompatProvider', ())
    if models:
        return models
    default_model = (os.environ.get('OPENAI_COMPAT_MODEL') or 'local-model').strip()
    return [default_model or 'local-model']


def _get_provider_settings(conn):
    rows = conn.execute(
        "SELECT key, value FROM settings WHERE key IN ('provider', 'provider_model')"
    ).fetchall()
    mapping = {row[0]: row[1] for row in rows}
    prov = _normalize_provider_name(mapping.get('provider', 'mock'))
    if prov not in _KNOWN_PROVIDERS:
        prov = 'mock'
    model = str(mapping.get('provider_model') or '').strip()
    return prov, model


def _set_provider_settings(conn, provider_name=None, model=None):
    if provider_name is not None:
        prov = _normalize_provider_name(provider_name)
        if prov not in _KNOWN_PROVIDERS:
            raise ValueError(f'Proveedor inválido: {prov}.')
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('provider', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (prov,),
        )
    if model is not None:
        if not isinstance(model, str) or len(model) > 128:
            raise ValueError('Modelo inválido.')
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('provider_model', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (model.strip(),),
        )


def provider(name, auth=None):
    """Instantiate an LLM provider by name, guarding optional providers."""
    canonical = _normalize_provider_name(name)
    if canonical == 'mock':
        return MockProvider()
    if canonical in ('api', 'openai'):
        return OpenAIProvider()
    if canonical == 'chatgpt':
        if auth is None:
            raise ValueError('Proveedor ChatGPT no disponible.')
        return auth
    if canonical == 'ollama':
        return OllamaProvider()
    if canonical == 'gemini':
        cls = getattr(providers_mod, 'GeminiApiProvider', None)
        if cls is None:
            raise ValueError('Proveedor Gemini no disponible en esta instalación.')
        return cls()
    if canonical == 'openai_compat':
        cls = getattr(providers_mod, 'OpenAICompatProvider', None)
        if cls is None:
            raise ValueError('Proveedor OpenAI compatible no disponible en esta instalación.')
        return cls()
    if canonical == 'local_cli':
        cls = getattr(providers_mod, 'LocalCliProvider', None)
        if cls is None:
            raise ValueError('Proveedor CLI local no disponible en esta instalación.')
        return cls()
    raise ValueError(f'Proveedor desconocido: {canonical}.')


def _remap_norm_rect_to_crop(rect_dict, cb):
    """Remap a normalized {x, y, w, h} rect from full-page space into cropped-page space."""
    cx = float(cb['x'])
    cy = float(cb['y'])
    cw = float(cb['w'])
    ch = float(cb['h'])
    x = float(rect_dict['x'])
    y = float(rect_dict['y'])
    w = float(rect_dict['w'])
    h = float(rect_dict['h'])
    x0 = max(0.0, min(1.0, (x - cx) / cw))
    y0 = max(0.0, min(1.0, (y - cy) / ch))
    x1 = max(0.0, min(1.0, (x + w - cx) / cw))
    y1 = max(0.0, min(1.0, (y + h - cy) / ch))
    return {
        'x': round(x0, 6),
        'y': round(y0, 6),
        'w': round(max(0.0, x1 - x0), 6),
        'h': round(max(0.0, y1 - y0), 6),
    }


def _normalize_page_words(source, page_num, identifier):
    norm_fn = getattr(books_mod, 'page_words_normalized', None)
    if callable(norm_fn):
        raw = norm_fn(source, page_num, book_id=identifier)
        if isinstance(raw, dict) and isinstance(raw.get('words'), list):
            width = raw.get('width')
            height = raw.get('height')
            words_in = raw['words']
            if all(isinstance(w, dict) and 'x' in w and 'y' in w and 'w' in w and 'h' in w for w in words_in):
                words = [
                    {
                        'text': str(w.get('text', '')),
                        'x': round(max(0.0, min(1.0, float(w['x']))), 6),
                        'y': round(max(0.0, min(1.0, float(w['y']))), 6),
                        'w': round(max(0.0, min(1.0, float(w['w']))), 6),
                        'h': round(max(0.0, min(1.0, float(w['h']))), 6),
                        'line': int(w.get('line', 0)),
                        'block': int(w.get('block', 0)),
                    }
                    for w in words_in
                ]
                return {'book_id': identifier, 'page': page_num, 'width': width, 'height': height, 'words': words}
            layout = raw
        else:
            layout = books_mod.page_words(source, page_num, book_id=identifier)
    else:
        layout = books_mod.page_words(source, page_num, book_id=identifier)

    width = layout.get('width')
    height = layout.get('height')
    raw_words = layout.get('words') or []
    if not width or not height:
        return {'book_id': identifier, 'page': page_num, 'width': width, 'height': height, 'words': []}

    w_f = float(width)
    h_f = float(height)
    words = []
    line = 0
    line_cy = None
    line_h = 0.0
    for item in raw_words:
        if not isinstance(item, dict):
            continue
        x_min = float(item.get('xMin', 0.0))
        y_min = float(item.get('yMin', 0.0))
        x_max = float(item.get('xMax', x_min))
        y_max = float(item.get('yMax', y_min))
        wh = max(1.0, y_max - y_min)
        cy = (y_min + y_max) / 2.0
        if line_cy is None:
            line_cy = cy
            line_h = wh
        elif abs(cy - line_cy) > max(2.0, 0.5 * max(wh, line_h)):
            line += 1
            line_cy = cy
            line_h = wh
        else:
            line_h = max(line_h, wh)
        x = max(0.0, min(1.0, x_min / w_f))
        y = max(0.0, min(1.0, y_min / h_f))
        nw = max(0.0, min(1.0 - x, (x_max - x_min) / w_f))
        nh = max(0.0, min(1.0 - y, (y_max - y_min) / h_f))
        words.append({
            'text': str(item.get('text', '')),
            'x': round(x, 6),
            'y': round(y, 6),
            'w': round(nw, 6),
            'h': round(nh, 6),
            'line': line,
        })
    return {'book_id': identifier, 'page': page_num, 'width': width, 'height': height, 'words': words}


def _mock_table_summary(clean_text, page=None):
    raw_lines = [line.strip() for line in clean_text.splitlines() if line.strip()]
    content_lines = [line for line in raw_lines if not _RE_TABLE_SEP.fullmatch(line)]
    if not content_lines:
        loc = f' (página {page})' if page else ''
        return f'Resumen de tabla{loc}: tabla sin filas de datos legibles.'

    def _split_row(line):
        if '|' in line:
            cells = [c.strip() for c in line.strip('|').split('|')]
            return [c for c in cells if c]
        if '\t' in line:
            return [c.strip() for c in line.split('\t') if c.strip()]
        return [re.sub(r'\s+', ' ', line).strip()]

    rows = [_split_row(line) for line in content_lines]
    header = rows[0]
    data_count = max(0, len(rows) - 1)
    clean_header = [cell.replace('|', ' ').strip() for cell in header[:8] if cell.strip()]
    loc = f' (página {page})' if page else ''
    if len(clean_header) > 1:
        header_desc = ', '.join(clean_header)
        row_label = 'fila de datos' if data_count == 1 else 'filas de datos'
        return (
            f'Resumen de tabla{loc}: {data_count} {row_label} '
            f'con columnas {header_desc}. '
            f'Podés abrir la tabla original para consultar cada cifra.'
        )
    total_rows = len(content_lines)
    row_label = 'fila' if total_rows == 1 else 'filas'
    preview = clean_header[0][:80] if clean_header else ''
    if preview:
        return (
            f'Resumen de tabla{loc}: {total_rows} {row_label}, '
            f'encabezada por «{preview}». '
            f'Podés abrir la tabla original para consultar cada cifra.'
        )
    return f'Resumen de tabla{loc}: {total_rows} {row_label}.'


def _index_if_needed(conn, identifier, book):
    if not db_mod.is_book_indexed(conn, identifier):
        db_mod.index_book_fragments(conn, identifier, book.get('parts', []))


def _index_missing_books(conn):
    indexed = db_mod.list_indexed_book_ids(conn)
    all_ids = [row[0] for row in conn.execute('SELECT id FROM books').fetchall()]
    missing = [bid for bid in all_ids if bid not in indexed]
    if not missing:
        return 0
    count = 0
    for bid in missing:
        row = conn.execute('SELECT book FROM books WHERE id=?', (bid,)).fetchone()
        if not row or not row[0]:
            continue
        try:
            book_data = json.loads(row[0])
        except (TypeError, ValueError):
            continue
        db_mod.index_book_fragments(conn, bid, book_data.get('parts', []))
        count += 1
    return count


def _extract_toc_safe(name, data):
    extractor = getattr(books_mod, 'extract_toc', None)
    if extractor is None or not data:
        return None
    try:
        toc = extractor(name, data)
    except Exception:
        toc = []
    return toc if isinstance(toc, list) else None


def _store_toc_safe(conn, identifier, name, data):
    extractor = getattr(books_mod, 'extract_toc', None)
    if extractor is None or not data:
        return None
    toc = _extract_toc_safe(name, data)
    if toc is None:
        return []
    db_mod.set_book_toc(conn, identifier, toc)
    return toc


def _compute_annotation_rect_json(pdf_source, page, quote, book_id):
    if not pdf_source or not page or not isinstance(quote, str) or type(page) is not int or page < 1:
        return None
    clean_quote = quote.strip()[:4000]
    if not clean_quote:
        return None
    locator = getattr(annotation_store, 'book_fragment_location', book_fragment_location)
    try:
        location = locator(pdf_source, page, clean_quote, book_id=book_id)
        if location is not None:
            return json.dumps(location, ensure_ascii=False)
    except Exception:
        return None
    return None


_FTS_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix='lumbre-fts')


def _shutdown_executors():
    _FTS_EXECUTOR.shutdown(wait=False)
    shutdown_fn = getattr(NARRATION, 'shutdown', None)
    if callable(shutdown_fn):
        shutdown_fn(wait=False)


atexit.register(_shutdown_executors)
_STATIC_CACHE = {}
_CATALOG_CACHE = {}
_CATALOG_CACHE_LOCK = threading.Lock()
_STATUS_DISK_CACHE = {}
_STATUS_DISK_TTL = 5.0
_PAGE_ETAG_CACHE = OrderedDict()
_PAGE_ETAG_CACHE_LOCK = threading.Lock()
_PAGE_ETAG_CACHE_MAX = 512
_MAX_RESTORE_BYTES = 256 * 1024 * 1024


def _reading_percent(position, parts_count):
    try:
        total = int(parts_count or 0)
        pos = int(position or 0)
    except (TypeError, ValueError):
        return 0
    if total <= 0 or pos <= 0:
        return 0
    clamped = min(pos, total - 1)
    if total == 1:
        return 100
    return max(0, min(100, round(((clamped + 1) / total) * 100)))


def _invalidate_catalog_cache():
    with _CATALOG_CACHE_LOCK:
        _CATALOG_CACHE.pop(str(DB_PATH), None)


def _update_catalog_progress(identifier, position):
    key = str(DB_PATH)
    with _CATALOG_CACHE_LOCK:
        cached = _CATALOG_CACHE.get(key)
        if cached is None:
            return
        pos = max(0, int(position))
        for item in cached:
            if item['id'] == identifier:
                item['position'] = pos
                item['percent'] = _reading_percent(pos, item.get('parts_count', 0))
                break


def _content_disposition_attachment(filename):
    clean = re.sub(r'["\r\n]+', '', str(filename or 'archivo')).strip() or 'archivo'
    return f'attachment; filename="{clean}"'


def _book_disk_path(source):
    if not source:
        return None
    src_path = Path(source)
    if not src_path.is_absolute():
        src_path = LIBRARY / src_path
    if src_path.is_file() and shelf.contained(LIBRARY, src_path):
        return src_path
    return None


def _queue_download_urls(conn, items):
    book_ids = sorted({item.get('book_id') for item in items if item.get('book_id')})
    if not book_ids:
        return {}
    placeholders = ','.join('?' for _ in book_ids)
    rows = conn.execute(
        f'SELECT id, source FROM books WHERE id IN ({placeholders}) AND source IS NOT NULL',
        book_ids,
    ).fetchall()
    base_real = os.path.realpath(LIBRARY)
    urls = {}
    for bid, source in rows:
        src_path = _book_disk_path(source)
        if src_path is None:
            continue
        try:
            rel = os.path.relpath(os.path.realpath(src_path), base_real).replace(os.sep, '/')
        except ValueError:
            continue
        if rel and not rel.startswith('..') and not any(p.startswith('.') for p in rel.split('/')):
            urls[bid] = '/download/' + quote(rel, safe='/')
    return urls


def _invalidate_status_disk_cache():
    _STATUS_DISK_CACHE.pop((str(LIBRARY), str(NOTEBOOKS_DIR)), None)


def _status_disk_counts():
    key = (str(LIBRARY), str(NOTEBOOKS_DIR))
    now = time.monotonic()
    cached = _STATUS_DISK_CACHE.get(key)
    if cached is not None and (now - cached[0]) < _STATUS_DISK_TTL:
        return cached[1], cached[2]
    books_disk = len(opds_mod.list_library_books(LIBRARY))
    notebooks_count = len(notebooks_mod.list_notebooks(NOTEBOOKS_DIR))
    _STATUS_DISK_CACHE[key] = (now, books_disk, notebooks_count)
    return books_disk, notebooks_count


def _normalize_etag(token):
    t = (token or '').strip()
    if t.startswith('W/'):
        t = t[2:].strip()
    return t


def _etag_matches(header, etag):
    if not header or not etag:
        return False
    target = _normalize_etag(etag)
    if not target:
        return False
    for part in header.split(','):
        candidate = part.strip()
        if not candidate:
            continue
        if candidate == '*':
            return True
        if _normalize_etag(candidate) == target:
            return True
    return False


def _get_page_etag(cache_key, png):
    with _PAGE_ETAG_CACHE_LOCK:
        etag = _PAGE_ETAG_CACHE.get(cache_key)
        if etag is not None:
            _PAGE_ETAG_CACHE.move_to_end(cache_key)
            return etag
    etag = f'"{hashlib.sha256(png).hexdigest()[:16]}"'
    with _PAGE_ETAG_CACHE_LOCK:
        _PAGE_ETAG_CACHE[cache_key] = etag
        _PAGE_ETAG_CACHE.move_to_end(cache_key)
        while len(_PAGE_ETAG_CACHE) > _PAGE_ETAG_CACHE_MAX:
            _PAGE_ETAG_CACHE.popitem(last=False)
    return etag


def _clear_page_etag_cache():
    with _PAGE_ETAG_CACHE_LOCK:
        _PAGE_ETAG_CACHE.clear()


def _clear_page_cache():
    cache = getattr(books_mod, 'DEFAULT_PAGE_CACHE', None)
    if cache is None:
        return
    clear_fn = getattr(cache, 'clear', None)
    if callable(clear_fn):
        clear_fn()
    cache_dir = getattr(cache, 'cache_dir', None)
    if cache_dir is not None:
        cache_path = Path(cache_dir)
        if cache_path.is_dir():
            for child in list(cache_path.iterdir()):
                try:
                    if child.is_dir() and not child.is_symlink():
                        shutil.rmtree(child, ignore_errors=True)
                    else:
                        child.unlink(missing_ok=True)
                except OSError:
                    pass


def _validate_restore_zip(raw_zip):
    if not raw_zip:
        raise ValueError('El archivo ZIP de respaldo está vacío.')
    try:
        with zipfile.ZipFile(io.BytesIO(raw_zip), mode='r') as zf:
            infos = zf.infolist()
            if not infos:
                raise ValueError('El archivo ZIP de respaldo está vacío.')
            manifest_info = next((i for i in infos if i.filename == backup_mod.MANIFEST_NAME), None)
            if manifest_info is None:
                raise ValueError('El respaldo no incluye manifest.json.')
            if manifest_info.flag_bits & 0x1:
                raise ValueError('No se admiten archivos ZIP cifrados.')
            if manifest_info.file_size > 16 * 1024 * 1024:
                raise ValueError('manifest.json excede el tamaño máximo permitido.')
            with zf.open(manifest_info, 'r') as mfh:
                raw_manifest = mfh.read(16 * 1024 * 1024 + 1)
            if len(raw_manifest) > 16 * 1024 * 1024:
                raise ValueError('manifest.json excede el tamaño máximo permitido.')
            manifest = json.loads(raw_manifest.decode('utf-8'))
            if not isinstance(manifest, dict):
                raise ValueError('manifest.json debe ser un objeto JSON.')
    except ValueError:
        raise
    except (zipfile.BadZipFile, OSError, RuntimeError, zipfile.LargeZipFile, UnicodeDecodeError) as exc:
        raise ValueError('El archivo ZIP de respaldo está dañado o no es válido.') from exc


def _read_static_cached(file: Path):
    key = str(file)
    st = file.stat()
    cached = _STATIC_CACHE.get(key)
    if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2], cached[3], cached[4]
    raw = file.read_bytes()
    raw_gzip = gzip.compress(raw, compresslevel=5) if len(raw) >= 1024 else None
    etag = f'"{hashlib.sha256(raw).hexdigest()[:16]}"'
    _STATIC_CACHE[key] = (st.st_mtime_ns, st.st_size, raw, raw_gzip, etag)
    return raw, raw_gzip, etag


def _schedule_fts_index(identifier, parts):
    def _job():
        try:
            with database() as conn:
                db_mod.index_book_fragments(conn, identifier, parts)
        except Exception:
            pass
    _FTS_EXECUTOR.submit(_job)


def initialize():
    DATA.mkdir(parents=True, exist_ok=True)
    db_mod.initialize(DB_PATH)
    books_mod.configure_page_cache(DATA / 'pages')
    memory_mod.ensure_memory_layout(MEMORY_DIR)
    NOTEBOOKS_DIR.mkdir(parents=True, exist_ok=True)
    with database() as conn:
        demo = dict(id='demo', title='Una pregunta cambia la lectura', kind='demo', pages=len(DEMO), parts=fragments(DEMO))
        conn.execute('INSERT OR IGNORE INTO books (id, book) VALUES (?, ?)', ('demo', json.dumps(demo)))
        _index_if_needed(conn, 'demo', demo)
        memory_mod.sync_from_disk(conn, MEMORY_DIR)
    _invalidate_catalog_cache()


def refresh_library():
    """Incorporar PDF/EPUB nuevos de la carpeta dedicada al catálogo."""
    with database() as conn:
        known = {row[0] for row in conn.execute('SELECT id FROM books')}

    def insert(book, source):
        src_path = _book_disk_path(source)
        toc = _extract_toc_safe(src_path.name, src_path) if src_path is not None else None
        with database() as conn:
            conn.execute('INSERT OR IGNORE INTO books (id, book, pdf, source) VALUES (?, ?, NULL, ?)',
                         (book['id'], json.dumps(book), source))
            if toc is not None:
                db_mod.set_book_toc(conn, book['id'], toc)
        _schedule_fts_index(book['id'], book.get('parts', []))
        _invalidate_catalog_cache()
        known.add(book['id'])

    try:
        return shelf.sync(LIBRARY, known.__contains__, insert)
    except OSError as exc:
        print(f'No se pudo revisar la biblioteca: {exc}', file=sys.stderr, flush=True)
        return 0


def _list_catalog():
    key = str(DB_PATH)
    with _CATALOG_CACHE_LOCK:
        cached = _CATALOG_CACHE.get(key)
        if cached is not None:
            return [dict(item) for item in cached]
    with database() as conn:
        rows = conn.execute('SELECT id, book, position FROM books ORDER BY rowid DESC').fetchall()
    items = []
    for row_id, value, pos in rows:
        book = json.loads(value)
        book_id = book.get('id', row_id)
        kind = book.get('kind', '')
        parts = book.get('parts')
        parts_count = len(parts) if isinstance(parts, list) else int(book.get('parts_count') or 0)
        position = max(0, int(pos or 0))
        items.append({
            'id': book_id,
            'title': book.get('title', book_id),
            'kind': kind,
            'pages': int(book.get('pages') or 0),
            'position': position,
            'parts_count': parts_count,
            'percent': _reading_percent(position, parts_count),
            'cover_url': f'/books/{book_id}/cover' if kind in ('pdf', 'epub') else None,
        })
    with _CATALOG_CACHE_LOCK:
        _CATALOG_CACHE[key] = items
        return [dict(item) for item in items]


@lru_cache(maxsize=16)
def read_book(identifier):
    with database() as conn:
        row = conn.execute('SELECT book FROM books WHERE id=?', (identifier,)).fetchone()
    if not row:
        raise ValueError('No se encontró el libro.')
    return json.loads(row[0])


@lru_cache(maxsize=2)
def book_pdf(identifier):
    """PDF importado (BLOB) o copiado a mano en la biblioteca."""
    with database() as conn:
        row = conn.execute('SELECT pdf, source FROM books WHERE id=?', (identifier,)).fetchone()
    data = row and (row[0] or shelf.read_source(LIBRARY, row[1]))
    if not data:
        raise ValueError('No se encontró el PDF del libro.')
    return data


def book_pdf_source(identifier):
    """Return a disk `Path` when available (zero RAM copy) or fall back to raw PDF bytes."""
    with database() as conn:
        row = conn.execute('SELECT pdf, source FROM books WHERE id=?', (identifier,)).fetchone()
    if not row:
        raise ValueError('No se encontró el PDF del libro.')
    blob, source = row[0], row[1]
    src_path = _book_disk_path(source)
    if src_path is not None:
        return src_path
    if blob:
        return blob
    raise ValueError('No se encontró el PDF del libro.')


def _book_pdf_source_or_none(identifier):
    try:
        return book_pdf_source(identifier)
    except ValueError:
        return None


def _book_pdf_or_none(identifier):
    try:
        return book_pdf(identifier)
    except ValueError:
        return None


def render_pdf(identifier, page, dpi=1500, fmt='rgb', crop=False):
    cache = getattr(books_mod, 'DEFAULT_PAGE_CACHE', None)
    if cache is not None and hasattr(cache, 'render_page'):
        return cache.render_page(
            identifier,
            lambda: book_pdf_source(identifier),
            page,
            dpi=dpi,
            fmt=fmt,
            crop=crop,
        )
    return books_mod.render_pdf_page(book_pdf_source(identifier), page, scale_to=dpi, fmt=fmt, crop=crop)


def _prefetch_adjacent_pages(identifier, page, total_pages, dpi=1500, fmt='rgb', crop=False):
    prefetch_fn = getattr(books_mod, 'prefetch_pages', None)
    if prefetch_fn is None:
        return
    targets = [p for p in (page + 1, page + 2, page - 1) if 1 <= p <= total_pages and p != page]
    if not targets:
        return
    try:
        prefetch_fn(identifier, lambda: book_pdf_source(identifier), targets, dpi=dpi, fmt=fmt, crop=crop)
    except Exception:
        pass


def _prefetch_adjacent_narration(identifier, index, parts, voice_mode):
    prefetch_fn = getattr(NARRATION, 'prefetch', None)
    if prefetch_fn is None:
        return
    targets = [p for p in (index + 1, index + 2) if 0 <= p < len(parts)]
    if not targets:
        return
    try:
        prefetch_fn(
            identifier,
            voice_mode,
            targets,
            lambda pos: (cloud_speech(parts[pos]['text']) if voice_mode == 'cloud' else speak(parts[pos]['text'], background=True)),
        )
    except Exception:
        pass


def _get_book_toc(identifier, book):
    with database() as conn:
        toc = db_mod.get_book_toc(conn, identifier)
        if toc is not None:
            return toc
        row = conn.execute('SELECT pdf, source FROM books WHERE id=?', (identifier,)).fetchone()
    data = None
    name = f"{book.get('title', identifier)}.{book.get('kind', 'pdf')}"
    if row:
        blob, source = row[0], row[1]
        data = _book_disk_path(source) or blob
        if source:
            name = Path(source).name
    if data and book.get('kind') in ('pdf', 'epub'):
        extractor = getattr(books_mod, 'extract_toc', None)
        if extractor is None:
            return []
        extracted = _extract_toc_safe(name, data)
        if extracted is not None:
            with database() as conn:
                db_mod.set_book_toc(conn, identifier, extracted)
            return extracted
        return []
    return []


def _slugify(text):
    slug = re.sub(r'[^a-zA-Z0-9_-]+', '-', (text or 'libro').strip()).strip('-').lower()
    return slug[:80] or 'libro'


def _utc_now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _record_undo(conn, book_id, action_type, undo_payload):
    conn.execute(
        'INSERT INTO action_history (book_id, action_type, undo_json, created_at) VALUES (?, ?, ?, ?)',
        (book_id, action_type, json.dumps(undo_payload, ensure_ascii=False), _utc_now()),
    )


def _sync_book_notebook_safe(conn, identifier, book_title):
    try:
        items = annotation_store.list_annotations(conn, identifier)
        notebooks_mod.sync_annotations_to_notebook(
            NOTEBOOKS_DIR, book_title, items, book_id=identifier
        )
    except OSError:
        pass


def _try_fallback_delivery(book_id, title, target):
    """Best-effort optional LAN delivery via LocalSend HTTP or `adb push` if configured."""
    localsend_url = os.environ.get('LECTOR_LOCALSEND_URL', '').strip()
    if localsend_url:
        try:
            payload = json.dumps({'book_id': book_id, 'title': title, 'target': target}).encode('utf-8')
            req = Request(localsend_url.rstrip('/') + '/api/localsend/v2/prepare-upload', payload,
                          {'Content-Type': 'application/json'})
            with urlopen(req, timeout=3):
                return 'localsend'
        except Exception:
            pass
    if target == 'tablet' and os.environ.get('LECTOR_ENABLE_ADB_PUSH') == '1':
        try:
            with database() as conn:
                row = conn.execute('SELECT source FROM books WHERE id=?', (book_id,)).fetchone()
            if row and row[0] and shelf.contained(LIBRARY, row[0]):
                subprocess.run(['adb', 'push', row[0], '/sdcard/Books/'], capture_output=True, timeout=15, check=True)
                return 'adb'
        except Exception:
            pass
    return 'native'


_SYNC_BATCH_SIZE = 200


def _hub_cursor_key(base, kind):
    digest = hashlib.sha256(base.encode('utf-8')).hexdigest()[:16]
    return f'hub_sync:{digest}:{kind}'


def _get_sync_cursor(conn, base, kind):
    key = _hub_cursor_key(base, kind)
    row = conn.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
    if not row:
        return 0
    try:
        return max(0, int(row[0]))
    except (TypeError, ValueError):
        return 0


def _set_sync_cursor(conn, base, kind, seq):
    key = _hub_cursor_key(base, kind)
    val = str(max(0, int(seq)))
    conn.execute(
        'INSERT INTO settings (key, value) VALUES (?, ?) '
        'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
        (key, val),
    )


def _validate_hub_token(raw):
    if raw is None or raw == '':
        return ''
    if not isinstance(raw, str):
        raise ValueError('LUMBRE_HUB_TOKEN inválido.')
    if len(raw) > 256 or any(not (0x21 <= ord(ch) <= 0x7E) for ch in raw):
        raise ValueError(
            'LUMBRE_HUB_TOKEN inválido: usá solo caracteres ASCII imprimibles sin espacios (máximo 256).'
        )
    return raw


def _verify_bearer_token(auth_header, expected_token):
    if not isinstance(auth_header, str) or not expected_token:
        return False
    parts = auth_header.split(' ')
    if len(parts) != 2 or parts[0].lower() != 'bearer':
        return False
    candidate = parts[1]
    if not candidate:
        return False
    return hmac.compare_digest(candidate.encode('utf-8'), expected_token.encode('utf-8'))


def _hub_request(url, data=None, headers=None, method=None):
    hdrs = dict(headers or {})
    token = _validate_hub_token(os.environ.get('LUMBRE_HUB_TOKEN', ''))
    if token and not any(k.lower() == 'authorization' for k in hdrs):
        hdrs['Authorization'] = f'Bearer {token}'
    return Request(url, data=data, headers=hdrs, method=method)


def _sync_with_hub(hub_url):
    """Push/pull memory deltas, reading state, notebooks, and reading stats with a remote Lumbre hub."""
    base = (hub_url or '').strip().rstrip('/')
    if not base:
        return {'ok': False, 'reason': 'no_hub_url'}
    if not _HUB_SYNC_LOCK.acquire(blocking=False):
        return {'ok': False, 'reason': 'sync_in_progress'}
    try:
        return _sync_with_hub_locked(base)
    finally:
        _HUB_SYNC_LOCK.release()


def _sync_with_hub_locked(base):
    with database() as conn:
        push_seq = _get_sync_cursor(conn, base, 'push_seq')
        pull_seq = _get_sync_cursor(conn, base, 'pull_seq')
        states = stats_mod.get_reading_states(conn)
        stat_book_rows = conn.execute(
            'SELECT book_key, book_id, title, authors, pages, current_page, percent_finished, '
            'total_read_time, total_read_pages, last_open, last_device FROM reading_stats_books'
        ).fetchall()
        stat_event_rows = conn.execute(
            'SELECT book_key, device, page, start_time, duration FROM reading_page_events'
        ).fetchall()
    pushed_deltas = 0
    pulled_deltas = 0
    pulled_states = 0
    synced_nb_names = set()
    notebooks_changed = False
    pushed_stats = 0
    try:
        while True:
            with database() as conn:
                batch = memory_mod.list_deltas_since(conn, push_seq, limit=_SYNC_BATCH_SIZE)
            if not batch:
                break
            req = _hub_request(
                base + '/api/sync/memory',
                json.dumps({'deltas': batch, 'device_id': DEVICE_ID}, ensure_ascii=False).encode('utf-8'),
                {'Content-Type': 'application/json'},
            )
            with urlopen(req, timeout=10) as resp:
                status = getattr(resp, 'status', 200)
                if not (200 <= status < 300):
                    raise RuntimeError(f'HTTP {status}')
                data = json.load(resp)
                pushed_deltas += int(data.get('applied', 0))
            next_push_seq = max((int(d.get('seq', 0) or 0) for d in batch), default=0)
            if next_push_seq > push_seq:
                push_seq = next_push_seq
                with database() as conn:
                    _set_sync_cursor(conn, base, 'push_seq', push_seq)
            else:
                break
            if len(batch) < _SYNC_BATCH_SIZE:
                break

        while True:
            req = _hub_request(f'{base}/api/sync/memory?since={pull_seq}')
            with urlopen(req, timeout=10) as resp:
                status = getattr(resp, 'status', 200)
                if not (200 <= status < 300):
                    raise RuntimeError(f'HTTP {status}')
                remote = json.load(resp)
            batch = remote.get('deltas', [])
            if not batch:
                break
            with database() as conn:
                pulled_seqs = set()
                for d in batch:
                    res = memory_mod.apply_delta(conn, MEMORY_DIR, d)
                    if res.get('status') == 'applied':
                        pulled_deltas += 1
                        if res.get('seq'):
                            pulled_seqs.add(int(res['seq']))
                if pulled_seqs:
                    rows = conn.execute(
                        'SELECT seq FROM memory_deltas WHERE seq > ? AND seq <= ? ORDER BY seq ASC',
                        (push_seq, max(pulled_seqs)),
                    ).fetchall()
                    new_push_seq = push_seq
                    for row in rows:
                        seq_val = int(row[0])
                        if seq_val in pulled_seqs:
                            new_push_seq = seq_val
                        else:
                            break
                    if new_push_seq > push_seq:
                        push_seq = new_push_seq
                        _set_sync_cursor(conn, base, 'push_seq', push_seq)
                next_pull_seq = max((int(d.get('seq', 0) or 0) for d in batch), default=0)
                if next_pull_seq > pull_seq:
                    pull_seq = next_pull_seq
                    _set_sync_cursor(conn, base, 'pull_seq', pull_seq)
                else:
                    break
            if len(batch) < _SYNC_BATCH_SIZE:
                break

        for i in range(0, len(states), _SYNC_BATCH_SIZE):
            chunk = states[i:i + _SYNC_BATCH_SIZE]
            req = _hub_request(
                base + '/api/sync/state',
                json.dumps({'states': chunk}, ensure_ascii=False).encode('utf-8'),
                {'Content-Type': 'application/json'},
            )
            with urlopen(req, timeout=10) as resp:
                status = getattr(resp, 'status', 200)
                if not (200 <= status < 300):
                    raise RuntimeError(f'HTTP {status}')

        # Pull remote reading states and merge with local (LWW UTC)
        req = _hub_request(f'{base}/api/sync/state')
        with urlopen(req, timeout=10) as resp:
            status = getattr(resp, 'status', 200)
            if not (200 <= status < 300):
                raise RuntimeError(f'HTTP {status}')
            remote_state_payload = json.load(resp)
        remote_states = remote_state_payload.get('states', [])
        if isinstance(remote_states, list) and remote_states:
            affected_books = set()
            updated_progress = []
            with database() as conn:
                for item in remote_states:
                    if not isinstance(item, dict):
                        continue
                    book_id = item.get('book_id') or item.get('id')
                    if not isinstance(book_id, str) or not book_id.strip():
                        continue
                    dev_id = stats_mod.sanitize_device_name(item.get('device_id') or DEVICE_ID)
                    before = conn.execute(
                        'SELECT position, updated_at FROM sync_state WHERE book_id = ? AND device_id = ?',
                        (book_id, dev_id),
                    ).fetchone()
                    res = stats_mod.sync_reading_state(
                        conn,
                        book_id,
                        dev_id,
                        item.get('position', 0),
                        page=item.get('page', 1),
                        percent=item.get('percent', 0.0),
                        updated_at=item.get('updated_at'),
                    )
                    if before is None or res['position'] != before[0] or res['updated_at'] != before[1]:
                        pulled_states += 1
                        affected_books.add(res['book_id'])
                for bid in sorted(affected_books):
                    latest = stats_mod._latest_book_state(conn, bid)
                    if latest is not None:
                        updated_progress.append((bid, latest['position']))
            for bid, pos in updated_progress:
                _update_catalog_progress(bid, pos)

        # Bidirectionally sync notebooks
        local_notebooks = notebooks_mod.list_notebooks(NOTEBOOKS_DIR)
        local_nb_names = {entry['name'] for entry in local_notebooks}
        req = _hub_request(f'{base}/api/sync/notebooks')
        with urlopen(req, timeout=10) as resp:
            status = getattr(resp, 'status', 200)
            if not (200 <= status < 300):
                raise RuntimeError(f'HTTP {status}')
            remote_nb_payload = json.load(resp)
        remote_nb_entries = remote_nb_payload.get('notebooks', [])
        remote_contents = {}
        if isinstance(remote_nb_entries, list):
            for entry in remote_nb_entries:
                if not isinstance(entry, dict):
                    continue
                raw_name = entry.get('name', '')
                try:
                    safe_name = notebooks_mod.safe_notebook_name(raw_name)
                except ValueError:
                    continue
                try:
                    req = _hub_request(f'{base}/api/sync/notebooks/{quote(safe_name, safe="")}')
                    with urlopen(req, timeout=10) as resp:
                        status = getattr(resp, 'status', 200)
                        if not (200 <= status < 300):
                            raise RuntimeError(f'HTTP {status}')
                        nb_data = json.load(resp)
                except HTTPError as exc:
                    code = exc.code
                    exc.close()
                    if code == 404:
                        continue
                    raise
                remote_content = nb_data.get('content')
                if not isinstance(remote_content, str):
                    continue
                remote_contents[safe_name] = remote_content
                status_word = notebooks_mod.sync_notebook_content(NOTEBOOKS_DIR, safe_name, remote_content)
                if status_word in ('added', 'updated'):
                    synced_nb_names.add(safe_name)
                    notebooks_changed = True
        if notebooks_changed:
            _invalidate_status_disk_cache()

        for safe_name in sorted(local_nb_names):
            try:
                local_content = notebooks_mod.read_notebook(NOTEBOOKS_DIR, safe_name)
            except (FileNotFoundError, ValueError, OSError):
                continue
            if safe_name in remote_contents and local_content == remote_contents[safe_name]:
                continue
            req = _hub_request(
                base + '/api/sync/notebooks',
                json.dumps({'name': safe_name, 'content': local_content}, ensure_ascii=False).encode('utf-8'),
                {'Content-Type': 'application/json'},
            )
            with urlopen(req, timeout=10) as resp:
                status = getattr(resp, 'status', 200)
                if not (200 <= status < 300):
                    raise RuntimeError(f'HTTP {status}')
                nb_res = json.load(resp)
            if nb_res.get('status') in ('added', 'updated'):
                synced_nb_names.add(safe_name)

        # Push local reading_stats_books + reading_page_events grouped by device
        stats_by_device = {}
        for row in stat_book_rows:
            dev = stats_mod.sanitize_device_name(row[10] or DEVICE_ID)
            bucket = stats_by_device.setdefault(dev, {'books': [], 'page_events': []})
            bucket['books'].append({
                'book_key': row[0],
                'book_id': row[1],
                'title': row[2],
                'authors': row[3],
                'pages': int(row[4] or 0),
                'current_page': int(row[5] or 0),
                'percent_finished': float(row[6] or 0.0),
                'total_read_time': int(row[7] or 0),
                'total_read_pages': int(row[8] or 0),
                'last_open': int(row[9] or 0),
            })
        for row in stat_event_rows:
            dev = stats_mod.sanitize_device_name(row[1] or DEVICE_ID)
            bucket = stats_by_device.setdefault(dev, {'books': [], 'page_events': []})
            bucket['page_events'].append({
                'book_key': row[0],
                'page': int(row[2] or 0),
                'start_time': int(row[3] or 0),
                'duration': int(row[4] or 0),
            })
        for dev in sorted(stats_by_device):
            books_list = stats_by_device[dev]['books']
            events_list = stats_by_device[dev]['page_events']
            max_books_chunk = 500
            max_events_chunk = 5000
            book_chunks = [books_list[i:i + max_books_chunk] for i in range(0, len(books_list), max_books_chunk)] or [[]]
            event_chunks = [events_list[i:i + max_events_chunk] for i in range(0, len(events_list), max_events_chunk)] or [[]]
            total_chunks = max(len(book_chunks), len(event_chunks))
            for idx in range(total_chunks):
                b_chunk = book_chunks[idx] if idx < len(book_chunks) else []
                e_chunk = event_chunks[idx] if idx < len(event_chunks) else []
                if not b_chunk and not e_chunk:
                    continue
                req = _hub_request(
                    base + '/api/sync/stats',
                    json.dumps({'device': dev, 'books': b_chunk, 'page_events': e_chunk}, ensure_ascii=False).encode('utf-8'),
                    {'Content-Type': 'application/json'},
                )
                with urlopen(req, timeout=10) as resp:
                    status = getattr(resp, 'status', 200)
                    if not (200 <= status < 300):
                        raise RuntimeError(f'HTTP {status}')
                    stat_res = json.load(resp)
                pushed_stats += int(stat_res.get('books_upserted', 0)) + int(stat_res.get('events_added', 0))
    except Exception as exc:
        if isinstance(exc, HTTPError):
            exc.close()
        return {'ok': False, 'error': str(exc)}
    return {
        'ok': True,
        'hub': base,
        'pushed_deltas': pushed_deltas,
        'pulled_deltas': pulled_deltas,
        'pulled_states': pulled_states,
        'synced_notebooks': len(synced_nb_names),
        'pushed_stats': pushed_stats,
        'push_seq': push_seq,
        'pull_seq': pull_seq,
    }


def _write_cover_atomic(path: Path, payload: bytes):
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


def _book_cover(identifier):
    """Return `(bytes, mime)` cover for a catalog book, or None if unavailable."""
    if identifier == 'demo':
        return None
    with database() as conn:
        row = conn.execute('SELECT book, pdf, source FROM books WHERE id=?', (identifier,)).fetchone()
    if not row:
        return None
    try:
        book = json.loads(row[0]) if row[0] else {}
    except (TypeError, ValueError):
        return None
    kind = book.get('kind', '')
    if kind not in ('pdf', 'epub'):
        return None
    blob, source = row[1], row[2]
    src_path = None
    if source:
        candidate = Path(source)
        if not candidate.is_absolute():
            candidate = LIBRARY / candidate
        if shelf.stored(LIBRARY, str(candidate)):
            src_path = candidate
    covers_dir = DATA / 'covers'
    if src_path is not None:
        return opds_mod.cached_cover(
            covers_dir,
            src_path,
            render_pdf_page1=lambda p: books_mod.render_pdf_page(p, 1, scale_to=480),
        )
    if blob and kind == 'pdf':
        cache_path = covers_dir / f'blob-{identifier}.cover'
        try:
            raw = cache_path.read_bytes()
            sep = raw.find(b'\n')
            if sep > 0 and raw[sep + 1:]:
                mime = raw[:sep].decode('ascii', errors='ignore').strip() or 'image/png'
                return raw[sep + 1:], mime
        except OSError:
            pass
        try:
            png = books_mod.render_pdf_page(blob, 1, scale_to=480)
        except Exception:
            return None
        if not png:
            return None
        try:
            _write_cover_atomic(cache_path, b'image/png\n' + png)
        except OSError:
            pass
        return png, 'image/png'
    return None


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    disable_nagle_algorithm = True

    def _send_cover(self, cover):
        if not cover:
            return self.output({'error': 'Sin portada.'}, status=404)
        data, mime = cover
        etag = f'"{hashlib.sha256(data).hexdigest()[:16]}"'
        cache_headers = {'ETag': etag, 'Cache-Control': 'private, max-age=3600'}
        if _etag_matches(self.headers.get('If-None-Match'), etag):
            return self.output(b'', mime, status=304, headers=cache_headers)
        return self.output(data, mime, headers=cache_headers)

    def log_message(self, *_):
        pass

    def output(self, body, mime='application/json', status=200, headers=None):
        if mime == 'application/json':
            body = json.dumps(body, ensure_ascii=False).encode()
        extra = dict(headers or {})
        base_mime = mime.split(';', 1)[0].strip().lower()
        compressible = (
            base_mime in (
                'application/json',
                'application/javascript',
                'application/atom+xml',
                'application/opensearchdescription+xml',
            )
            or base_mime.startswith('text/')
        )
        accept_encoding = (self.headers.get('Accept-Encoding') or '').lower()
        if status != 304 and 'Content-Encoding' not in extra and len(body) >= 1024 and compressible and 'gzip' in accept_encoding:
            body = gzip.compress(body, compresslevel=5)
            extra['Content-Encoding'] = 'gzip'
            extra['Vary'] = 'Accept-Encoding'
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(body)))
        if 'Cache-Control' not in extra:
            self.send_header('Cache-Control', 'no-store')
        for key, value in extra.items():
            self.send_header(key, value)
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'self'; media-src 'self' blob:; object-src 'none'; frame-ancestors 'none'")
        self.end_headers()
        if status != 304:
            self.wfile.write(body)

    def stream_file(self, path, mime='application/octet-stream', headers=None, status=200):
        file_path = Path(path)
        size = file_path.stat().st_size
        extra = dict(headers or {})
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(size))
        if 'Cache-Control' not in extra:
            self.send_header('Cache-Control', 'no-store')
        for key, value in extra.items():
            self.send_header(key, value)
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'self'; media-src 'self' blob:; object-src 'none'; frame-ancestors 'none'")
        self.end_headers()
        if status == 304 or self.command == 'HEAD':
            return
        try:
            with file_path.open('rb') as handle:
                while True:
                    chunk = handle.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def body(self, limit):
        size = int(self.headers.get('Content-Length', 0))
        if not 0 < size <= limit:
            raise ValueError('El tamaño del envío no es válido.')
        data = self.rfile.read(size)
        if len(data) != size:
            raise ValueError('El envío quedó incompleto.')
        return data

    def read_json(self, limit=24576):
        result = json.loads(self.body(limit))
        if not isinstance(result, dict):
            raise ValueError('Se esperaba un objeto JSON.')
        return result

    def do_GET(self):
        self.dispatch('GET')

    def do_POST(self):
        self.dispatch('POST')

    def do_PATCH(self):
        self.dispatch('PATCH')

    def do_DELETE(self):
        self.dispatch('DELETE')

    def _config_payload(self):
        with database() as conn:
            speed = _get_playback_speed(conn)
            active_provider, active_model = _get_provider_settings(conn)
        local_cli_cmd = (os.environ.get('LECTOR_CLI_COMMAND') or '').strip()
        local_cli_configured = bool(
            local_cli_cmd
            and not any(c.isspace() or ord(c) < 32 for c in local_cli_cmd)
            and shutil.which(local_cli_cmd)
        )
        return dict(
            voice=can_listen(),
            wake=can_wake(),
            stt_backend=active_stt_backend(),
            openai=bool((os.environ.get('OPENAI_API_KEY') or '').strip()),
            ollama=bool((os.environ.get('LECTOR_OLLAMA_URL') or '').strip()),
            gemini=bool((os.environ.get('GEMINI_API_KEY') or '').strip()),
            openai_compat=bool((os.environ.get('OPENAI_COMPAT_URL') or '').strip()),
            local_cli=local_cli_configured,
            chatgpt=self.server.auth.status(),
            provider=active_provider,
            model=active_model,
            providers=_provider_catalog(self.server.auth),
            library=str(LIBRARY),
            memory=str(MEMORY_DIR),
            notebooks=str(NOTEBOOKS_DIR),
            hub_url=getattr(self.server, 'hub_url', HUB_URL),
            mode=getattr(self.server, 'run_mode', 'hub-gui'),
            device_id=getattr(self.server, 'device_id', DEVICE_ID),
            playback_speed=speed,
        )

    def dispatch(self, method):
        path = urlsplit(self.path).path
        hub_mode = bool(getattr(self.server, 'hub_mode', False))
        hub_token = getattr(self.server, 'hub_token', '') or ''
        is_sync_or_opds = (
            path.startswith('/api/sync/')
            or path == '/api/status'
            or path == '/api/devices'
            or path.startswith('/api/devices/')
            or path.startswith('/opds')
            or path.startswith('/download/')
            or path.startswith('/cover/')
        )
        host = (self.headers.get('Host') or '').strip()
        expected_origin = f'http://127.0.0.1:{self.server.server_port}'
        req_origin = self.headers.get('Origin')
        try:
            if hub_mode:
                if not host:
                    return self.output({'error': 'Host inválido.'}, status=403)
                if method in ('POST', 'PATCH', 'DELETE') and req_origin is not None and req_origin not in (f'http://{host}', f'https://{host}'):
                    return self.output({'error': 'Solicitud fuera de la aplicación.'}, status=403)
                if hub_token:
                    auth_header = self.headers.get('Authorization') or ''
                    if not _verify_bearer_token(auth_header, hub_token):
                        return self.output(
                            {'error': 'Token de hub requerido o inválido.'},
                            status=401,
                            headers={'WWW-Authenticate': 'Bearer realm="lumbre"'},
                        )
            else:
                if host != expected_origin.removeprefix('http://'):
                    return self.output({'error': 'Servidor local.'}, status=403)
                if method in ('POST', 'PATCH', 'DELETE'):
                    if is_sync_or_opds and req_origin is None:
                        pass
                    elif req_origin != expected_origin:
                        return self.output({'error': 'Solicitud fuera de la aplicación.'}, status=403)
            self.route(path, method)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (ValueError, KeyError, TypeError) as exc:
            self.output({'error': str(exc)}, status=400)
        except HTTPError as exc:
            self.output({'error': f'OpenAI devolvió un error HTTP {exc.code}.'}, status=502)
        except (URLError, TimeoutError):
            self.output({'error': 'Se agotó el tiempo de conexión o el servicio es inaccesible.'}, status=502)

    def route(self, path, method):
        query = parse_qs(urlsplit(self.path).query)

        # ---- PATCH routes ----
        if method == 'PATCH':
            patch_match = _RE_ANN_ITEM.fullmatch(path)
            if patch_match:
                identifier, aid = patch_match.groups()
                data = self.read_json()
                note = data['note'] if 'note' in data else None
                color = data['color'] if 'color' in data else None
                quote = data['quote'] if 'quote' in data else None
                with database() as conn:
                    prev = conn.execute(
                        'SELECT note, color, quote FROM annotations WHERE id = ? AND book_id = ?',
                        (aid, identifier),
                    ).fetchone()
                    if not prev:
                        return self.output({'error': 'No se encontró la anotación.'}, status=404)
                    updated = annotation_store.update_annotation(
                        conn,
                        identifier,
                        aid,
                        note=note,
                        color=color,
                        quote=quote,
                    )
                    if updated is None:
                        return self.output({'error': 'No se encontró la anotación.'}, status=404)
                    _record_undo(
                        conn,
                        identifier,
                        'update_annotation',
                        {
                            'annotation_id': aid,
                            'prev': {
                                'note': prev['note'],
                                'color': prev['color'],
                                'quote': prev['quote'],
                            },
                        },
                    )
                    try:
                        _sync_book_notebook_safe(conn, identifier, read_book(identifier).get('title', identifier))
                    except ValueError:
                        pass
                return self.output(updated, status=200)
            return self.output({'error': 'Ruta desconocida.'}, status=404)

        # ---- DELETE routes ----
        if method == 'DELETE':
            del_match = _RE_ANN_ITEM.fullmatch(path)
            if del_match:
                identifier, aid = del_match.groups()
                with database() as conn:
                    deleted = annotation_store.delete_annotation(conn, identifier, aid)
                    if deleted:
                        try:
                            _sync_book_notebook_safe(conn, identifier, read_book(identifier).get('title', identifier))
                        except ValueError:
                            pass
                if not deleted:
                    return self.output({'error': 'No se encontró la anotación.'}, status=404)
                return self.output({'ok': True, 'id': aid})
            q_del = _RE_DEVICE_QUEUE_ITEM.fullmatch(path)
            if q_del:
                dev_id, item_id = q_del.groups()
                with database() as conn:
                    ok = stats_mod.update_queue_item(conn, dev_id, item_id, 'cancelled')
                if not ok:
                    return self.output({'error': 'Ítem no encontrado.'}, status=404)
                return self.output({'ok': True, 'id': item_id})
            return self.output({'error': 'Ruta desconocida.'}, status=404)

        # ---- GET routes ----
        if method == 'GET':
            if path in STATIC:
                file = WEB / STATIC[path]
                raw, raw_gzip, etag = _read_static_cached(file)
                mime = mimetypes.guess_type(file.name)[0] or 'text/javascript'
                cache_headers = {'ETag': etag, 'Cache-Control': 'private, no-cache'}
                if _etag_matches(self.headers.get('If-None-Match'), etag):
                    return self.output(b'', mime, status=304, headers=cache_headers)
                accept_encoding = (self.headers.get('Accept-Encoding') or '').lower()
                if raw_gzip is not None and 'gzip' in accept_encoding:
                    cache_headers['Content-Encoding'] = 'gzip'
                    cache_headers['Vary'] = 'Accept-Encoding'
                    return self.output(raw_gzip, mime, headers=cache_headers)
                return self.output(raw, mime, headers=cache_headers)
            if path == '/config':
                return self.output(self._config_payload())
            if path == '/lookup/define':
                q = (query.get('q', [''])[0] or '').strip()
                return self.output(lookup_mod.define_local(q))
            if path == '/lookup/wiki':
                q = (query.get('q', [''])[0] or '').strip()
                return self.output(lookup_mod.lookup_wikipedia(q))
            if path == '/api/backup':
                inc_raw = (query.get('include_books', ['0'])[0] or '0').strip().lower()
                include_books = inc_raw in ('1', 'true', 'yes', 'si')
                with _db_read_gate():
                    zip_path = backup_mod.create_backup_zip(
                        DB_PATH,
                        MEMORY_DIR,
                        NOTEBOOKS_DIR,
                        LIBRARY,
                        include_books=include_books,
                    )
                try:
                    return self.stream_file(
                        zip_path,
                        'application/zip',
                        headers={'Content-Disposition': 'attachment; filename="lumbre-backup.zip"'},
                    )
                finally:
                    try:
                        zip_path.unlink(missing_ok=True)
                    except OSError:
                        pass
            if path == '/api/status':
                books_disk, notebooks_count = _status_disk_counts()
                with database() as conn:
                    mem_count = conn.execute('SELECT COUNT(*) FROM memory_entries').fetchone()[0]
                    dev_count = conn.execute('SELECT COUNT(*) FROM sync_devices').fetchone()[0]
                    latest_mem_seq = memory_mod.latest_seq(conn)
                return self.output({
                    'ok': True,
                    'service': 'lumbre',
                    'mode': getattr(self.server, 'run_mode', 'hub-gui'),
                    'device_id': getattr(self.server, 'device_id', DEVICE_ID),
                    'hub_url': getattr(self.server, 'hub_url', HUB_URL),
                    'books_catalog': len(_list_catalog()),
                    'books_disk': books_disk,
                    'notebooks': notebooks_count,
                    'memory_entries': mem_count,
                    'memory_seq': latest_mem_seq,
                    'devices': dev_count,
                })
            if path == '/api/sync/state':
                book_id = (query.get('book_id', [''])[0] or '').strip() or None
                dev_id = (query.get('device_id', [''])[0] or '').strip() or None
                with database() as conn:
                    return self.output({'states': stats_mod.get_reading_states(conn, book_id=book_id, device_id=dev_id)})
            if path == '/api/sync/notebooks':
                return self.output({'notebooks': notebooks_mod.list_notebooks(NOTEBOOKS_DIR)})
            if path.startswith('/api/sync/notebooks/'):
                nb_name = unquote(path.removeprefix('/api/sync/notebooks/'))
                try:
                    content = notebooks_mod.read_notebook(NOTEBOOKS_DIR, nb_name)
                except FileNotFoundError:
                    return self.output({'error': 'Notebook no encontrado.'}, status=404)
                return self.output({'name': nb_name, 'content': content})
            if path == '/api/sync/memory':
                q = (query.get('q', [''])[0] or '').strip()
                scope = (query.get('scope', [''])[0] or '').strip() or None
                slug = (query.get('book_slug', [''])[0] or '').strip() or None
                since_raw = query.get('since', ['0'])[0]
                try:
                    since = max(0, int(since_raw))
                except (TypeError, ValueError):
                    since = 0
                with database() as conn:
                    if q:
                        results = memory_mod.search_memory(conn, q, book_slug=slug, limit=16)
                        return self.output({'query': q, 'results': results, 'latest_seq': memory_mod.latest_seq(conn)})
                    if 'since' in query:
                        return self.output({
                            'deltas': memory_mod.list_deltas_since(conn, since_seq=since),
                            'latest_seq': memory_mod.latest_seq(conn),
                        })
                    return self.output({
                        'entries': memory_mod.list_entries(conn, scope=scope, book_slug=slug),
                        'latest_seq': memory_mod.latest_seq(conn),
                    })
            if path == '/api/sync/stats':
                try:
                    days = int(query.get('days', ['30'])[0])
                except (TypeError, ValueError):
                    days = 30
                dev = (query.get('device', [''])[0] or '').strip() or None
                with database() as conn:
                    return self.output(stats_mod.get_stats_summary(conn, days=days, device=dev))
            if path == '/api/devices':
                with database() as conn:
                    devices = stats_mod.list_devices(conn)
                    counts = dict(conn.execute(
                        "SELECT device_id, COUNT(*) FROM device_queue WHERE status = 'pending' GROUP BY device_id"
                    ).fetchall())
                    for d in devices:
                        d['pending_queue'] = int(counts.get(d['device_id'], 0))
                return self.output({'devices': devices})
            q_get = _RE_DEVICE_QUEUE.fullmatch(path)
            if q_get:
                dev_id = q_get.group(1)
                status_filter = (query.get('status', [''])[0] or '').strip() or None
                with database() as conn:
                    queue_items = stats_mod.list_device_queue(conn, dev_id, status=status_filter)
                    dl_urls = _queue_download_urls(conn, queue_items)
                for item in queue_items:
                    url = dl_urls.get(item.get('book_id'))
                    if url:
                        item['download_url'] = url
                return self.output({'device_id': dev_id, 'queue': queue_items})
            if path == '/opds':
                base_url = f'http://{self.headers.get("Host") or f"127.0.0.1:{self.server.server_port}"}'
                return self.output(opds_mod.build_opds_feed(LIBRARY, base_url=base_url, cover_cache_dir=DATA / 'covers'), 'application/atom+xml; charset=utf-8')
            if path == '/opds/opensearch.xml':
                base_url = f'http://{self.headers.get("Host") or f"127.0.0.1:{self.server.server_port}"}'
                return self.output(opds_mod.build_opensearch_xml(base_url=base_url), 'application/opensearchdescription+xml; charset=utf-8')
            if path == '/opds/search':
                q = (query.get('q', [''])[0] or '').strip()
                base_url = f'http://{self.headers.get("Host") or f"127.0.0.1:{self.server.server_port}"}'
                return self.output(opds_mod.build_opds_feed(LIBRARY, base_url=base_url, title=f'Lumbre: {q}', query=q, cover_cache_dir=DATA / 'covers'), 'application/atom+xml; charset=utf-8')
            if path.startswith('/download/'):
                rel = path.removeprefix('/download/')
                try:
                    target = opds_mod.resolve_library_file(LIBRARY, rel)
                except FileNotFoundError:
                    return self.output({'error': 'Archivo no encontrado.'}, status=404)
                mime = opds_mod.MIME_MAP.get(target.suffix.lower(), 'application/octet-stream')
                return self.stream_file(target, mime, headers={'Content-Disposition': _content_disposition_attachment(target.name)})
            cover_match = _RE_COVER.fullmatch(path)
            if cover_match:
                rel = cover_match.group(1)
                try:
                    target = opds_mod.resolve_library_file(LIBRARY, rel)
                except FileNotFoundError:
                    return self.output({'error': 'Archivo no encontrado.'}, status=404)
                cover = opds_mod.cached_cover(
                    DATA / 'covers',
                    target,
                    render_pdf_page1=lambda p: books_mod.render_pdf_page(p, 1, scale_to=480),
                )
                return self._send_cover(cover)
            if path == '/models/api':
                return self.output(list(OpenAIProvider.models))
            if path == '/models/openai':
                return self.output(list(OpenAIProvider.models))
            if path == '/models/ollama':
                return self.output(list(OllamaProvider.models))
            if path == '/models/gemini':
                return self.output(_provider_models('GeminiApiProvider', ('gemini-2.5-flash', 'gemini-2.5-pro')))
            if path == '/models/openai_compat':
                return self.output(_detect_openai_compat_models())
            if path == '/models/local_cli':
                return self.output(_detect_local_cli_models())
            if path == '/models/chatgpt':
                return self.output(self.server.auth.models())
            if path == '/auth/callback':
                message = self.server.auth.finish(urlsplit(self.path).query,
                                                  f'http://127.0.0.1:{self.server.server_port}/auth/callback')
                return self.output(message.encode(), 'text/plain; charset=utf-8')
            if path == '/books':
                refresh_library()
                return self.output(_list_catalog())
            if path == '/search':
                q = (query.get('q', [''])[0] or '').strip()
                book_id = (query.get('book_id', [''])[0] or '').strip() or None
                if book_id is not None and not _RE_BOOK_ID.fullmatch(book_id):
                    raise ValueError('Identificador de libro inválido.')
                try:
                    limit = max(1, min(100, int(query.get('limit', ['25'])[0])))
                except (TypeError, ValueError):
                    limit = 25
                if not q:
                    return self.output({'query': '', 'results': []})
                with database() as conn:
                    if book_id:
                        if not db_mod.is_book_indexed(conn, book_id):
                            _index_if_needed(conn, book_id, read_book(book_id))
                    else:
                        _index_missing_books(conn)
                    results = db_mod.search_fts(conn, q, book_id=book_id, limit=limit)
                catalog_by_id = {b['id']: b for b in _list_catalog()}
                if any(hit['book_id'] not in catalog_by_id for hit in results):
                    _invalidate_catalog_cache()
                    catalog_by_id = {b['id']: b for b in _list_catalog()}
                for hit in results:
                    meta = catalog_by_id.get(hit['book_id']) or {}
                    title = meta.get('title', '')
                    hit['book_title'] = title
                    hit['title'] = title
                    hit['book_kind'] = meta.get('kind', '')
                return self.output({'query': q, 'results': results})

            book_cover_match = _RE_BOOK_COVER.fullmatch(path)
            if book_cover_match:
                identifier = book_cover_match.group(1)
                return self._send_cover(_book_cover(identifier))

            toc_match = _RE_TOC.fullmatch(path)
            if toc_match:
                identifier = toc_match.group(1)
                book = read_book(identifier)
                return self.output({'id': identifier, 'toc': _get_book_toc(identifier, book)})

            ann_match = _RE_ANN.fullmatch(path)
            if ann_match:
                identifier = ann_match.group(1)
                read_book(identifier)
                with database() as conn:
                    items = annotation_store.list_annotations(conn, identifier)
                return self.output({'id': identifier, 'annotations': items})

            export_match = _RE_ANN_EXPORT.fullmatch(path)
            if export_match:
                identifier = export_match.group(1)
                book = read_book(identifier)
                with database() as conn:
                    items = annotation_store.list_annotations(conn, identifier)
                markdown = annotation_store.export_markdown(book.get('title', identifier), items)
                filename = f"{_slugify(book.get('title', identifier))}-notas.md"
                return self.output(
                    markdown.encode('utf-8'),
                    'text/markdown; charset=utf-8',
                    headers={'Content-Disposition': _content_disposition_attachment(filename)},
                )

            match = _RE_BOOK.fullmatch(path)
            if match:
                identifier, page = match.groups()
                book = read_book(identifier)
                if page is not None:
                    page_num = int(page)
                    if not 1 <= page_num <= book['pages']:
                        raise ValueError('Número de página inválido.')
                    fmt = books_mod.normalize_render_format(query.get('format', ['rgb'])[0] or 'rgb')
                    crop_raw = (query.get('crop', ['0'])[0] or '0').strip().lower()
                    crop = crop_raw in ('1', 'true', 'yes', 'si')
                    try:
                        scale = max(400, min(2400, int(query.get('scale', ['1500'])[0])))
                    except (TypeError, ValueError):
                        scale = 1500
                    png = render_pdf(identifier, page_num, dpi=scale, fmt=fmt, crop=crop)
                    etag = _get_page_etag((identifier, page_num, scale, fmt, crop), png)
                    cache_headers = {'ETag': etag, 'Cache-Control': 'private, max-age=3600'}
                    _prefetch_adjacent_pages(identifier, page_num, book['pages'], dpi=scale, fmt=fmt, crop=crop)
                    if _etag_matches(self.headers.get('If-None-Match'), etag):
                        return self.output(b'', 'image/png', status=304, headers=cache_headers)
                    return self.output(png, 'image/png', headers=cache_headers)
                with database() as conn:
                    row = conn.execute('SELECT position FROM books WHERE id=?', (identifier,)).fetchone()
                if row is None:
                    return self.output({'error': 'No se encontró el libro.'}, status=404)
                position = row[0]
                return self.output(dict(book, position=position, narrationSaved=NARRATION.saved(identifier),
                                        cloudNarrationSaved=NARRATION.saved(identifier, 'cloud')))

            blocks_match = _RE_PAGE_BLOCKS.fullmatch(path)
            if blocks_match:
                identifier, page = blocks_match.groups()
                try:
                    book = read_book(identifier)
                except ValueError:
                    return self.output({'error': 'No se encontró el libro.'}, status=404)
                page_num = int(page)
                total_pages = int(book.get('pages') or 0)
                if not 1 <= page_num <= total_pages:
                    return self.output({'error': 'Número de página inválido.'}, status=404)
                parts = book.get('parts') or []
                blocks = []
                for idx, part in enumerate(parts):
                    if int(part.get('page', -1)) != page_num:
                        continue
                    heading_val = part.get('heading')
                    raw_type = part.get('block_type') or part.get('type')
                    if raw_type in (None, '', 'text', 'paragraph') and heading_val is True:
                        block_type = 'heading'
                    else:
                        block_type = raw_type or 'paragraph'
                    blocks.append({
                        'idx': idx,
                        'page': int(part.get('page', page_num)),
                        'text': part.get('text', ''),
                        'type': block_type,
                        'block_type': block_type,
                        'heading': heading_val,
                    })
                return self.output({
                    'book_id': identifier,
                    'page': page_num,
                    'pages': total_pages,
                    'blocks': blocks,
                })

            words_match = _RE_PAGE_WORDS.fullmatch(path)
            if words_match:
                identifier, page = words_match.groups()
                try:
                    book = read_book(identifier)
                except ValueError:
                    return self.output({'error': 'No se encontró el libro.'}, status=404)
                if book.get('kind') != 'pdf':
                    return self.output({'error': 'Solo disponible para libros PDF.'}, status=404)
                page_num = int(page)
                total_pages = int(book.get('pages') or 0)
                if not 1 <= page_num <= total_pages:
                    return self.output({'error': 'Número de página inválido.'}, status=404)
                pdf_source = _book_pdf_source_or_none(identifier)
                if pdf_source is None:
                    return self.output({'error': 'No se encontró el PDF del libro.'}, status=404)
                crop = (query.get('crop') == ['1'])
                payload = _normalize_page_words(pdf_source, page_num, identifier)
                if crop:
                    png = books_mod.DEFAULT_PAGE_CACHE.render_page(
                        identifier, lambda: pdf_source, page_num, dpi=1500, fmt='rgb', crop=True
                    )
                    cb = books_mod.png_crop_box(png)
                    if cb is not None:
                        remapped_words = []
                        for w in payload.get('words', []):
                            nr = _remap_norm_rect_to_crop(w, cb)
                            item = dict(w)
                            item.update(nr)
                            remapped_words.append(item)
                        payload = dict(payload, words=remapped_words, cropBox=cb)
                body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
                etag_src = (b'crop:1\n' if crop else b'crop:0\n') + body
                etag = f'"{hashlib.sha256(etag_src).hexdigest()[:16]}"'
                cache_headers = {'ETag': etag, 'Cache-Control': 'private, max-age=3600'}
                if _etag_matches(self.headers.get('If-None-Match'), etag):
                    return self.output(b'', 'application/json; charset=utf-8', status=304, headers=cache_headers)
                return self.output(body, 'application/json; charset=utf-8', headers=cache_headers)

            locate_match = _RE_LOCATE.fullmatch(path)
            if locate_match:
                identifier, page = locate_match.groups()
                crop = (query.get('crop') == ['1'])
                try:
                    position = int(query.get('position', ['-1'])[0])
                except (TypeError, ValueError):
                    position = -1
                book = read_book(identifier)
                if not 0 <= position < len(book['parts']):
                    raise ValueError('Posición de fragmento inválida.')
                part = book['parts'][position]
                pdf_source = book_pdf_source(identifier)
                location = book_fragment_location(pdf_source, part['page'], part['text'], book_id=identifier)
                if location is None:
                    return self.output({'locatable': False})
                payload = dict(location, locatable=True)
                if 'rect' not in payload and all(k in payload for k in ('x', 'y', 'width', 'height')):
                    payload['rect'] = {
                        'x': payload['x'],
                        'y': payload['y'],
                        'width': payload['width'],
                        'height': payload['height'],
                    }
                if 'imageSize' not in payload and 'imageWidth' in payload and 'imageHeight' in payload:
                    payload['imageSize'] = {
                        'width': payload['imageWidth'],
                        'height': payload['imageHeight'],
                    }
                if 'rects' not in payload and 'rect' in payload:
                    payload['rects'] = [dict(payload['rect'])]
                if 'normRects' not in payload:
                    payload['normRects'] = []
                if crop:
                    png = books_mod.DEFAULT_PAGE_CACHE.render_page(
                        identifier, lambda: pdf_source, part['page'], dpi=1500, fmt='rgb', crop=True
                    )
                    cb = books_mod.png_crop_box(png)
                    if cb is not None:
                        img_w, img_h = books_mod.png_size(png)
                        remapped_norm = [_remap_norm_rect_to_crop(nr, cb) for nr in payload['normRects']]
                        remapped_rects = [
                            {
                                'x': nr['x'] * img_w,
                                'y': nr['y'] * img_h,
                                'width': nr['w'] * img_w,
                                'height': nr['h'] * img_h,
                            }
                            for nr in remapped_norm
                        ]
                        payload['normRects'] = remapped_norm
                        payload['rects'] = remapped_rects
                        payload['imageWidth'] = img_w
                        payload['imageHeight'] = img_h
                        payload['imageSize'] = {'width': img_w, 'height': img_h}
                        payload['cropBox'] = cb
                        if remapped_rects:
                            ux0 = min(r['x'] for r in remapped_rects)
                            uy0 = min(r['y'] for r in remapped_rects)
                            ux1 = max(r['x'] + r['width'] for r in remapped_rects)
                            uy1 = max(r['y'] + r['height'] for r in remapped_rects)
                            union_box = {
                                'x': ux0,
                                'y': uy0,
                                'width': max(0.0, ux1 - ux0),
                                'height': max(0.0, uy1 - uy0),
                            }
                            payload['x'] = union_box['x']
                            payload['y'] = union_box['y']
                            payload['width'] = union_box['width']
                            payload['height'] = union_box['height']
                            payload['rect'] = union_box
                return self.output(payload)

            return self.output({'error': 'Ruta desconocida.'}, status=404)

        # ---- POST routes ----
        if path == '/auth/start':
            return self.output(dict(url=self.server.auth.start(f'http://127.0.0.1:{self.server.server_port}/auth/callback')))
        if path == '/auth/logout':
            return self.output(dict(revoked=self.server.auth.logout()))
        if path == '/api/restore':
            content_type = (self.headers.get('Content-Type') or '').split(';', 1)[0].strip().lower()
            if content_type not in ('', 'application/zip', 'application/x-zip-compressed'):
                raise ValueError('Se esperaba Content-Type: application/zip.')
            raw_zip = self.body(_MAX_RESTORE_BYTES)
            _validate_restore_zip(raw_zip)
            with _RESTORE_LOCK:
                with _db_write_gate():
                    try:
                        db_mod.close_all(DB_PATH)
                        result = backup_mod.restore_backup_zip(raw_zip, DB_PATH, MEMORY_DIR, NOTEBOOKS_DIR, LIBRARY)
                    finally:
                        db_mod.initialize(DB_PATH)
                with database() as conn:
                    memory_mod.sync_from_disk(conn, MEMORY_DIR)
                _invalidate_catalog_cache()
                _invalidate_status_disk_cache()
                read_book.cache_clear()
                book_pdf.cache_clear()
                _clear_page_etag_cache()
                opds_mod.clear_caches()
                _clear_page_cache()
                clear_fn = getattr(NARRATION, 'clear', None)
                if callable(clear_fn):
                    clear_fn()
            return self.output(result, status=200)
        if path == '/import':
            data = self.body(50 * 1024 * 1024)
            name = unquote(self.headers.get('X-Book-Name', ''))
            book = extract(name, data)
            with database() as conn:
                row = conn.execute('SELECT source FROM books WHERE id=?', (book['id'],)).fetchone()
            existing_source = row[0] if (row and shelf.stored(LIBRARY, row[0])) else None
            source = existing_source
            if not source:
                try:
                    source = str(shelf.put(LIBRARY, name, data, book['kind']))
                except OSError as exc:
                    print(f'No se pudo copiar a la biblioteca: {exc}', file=sys.stderr, flush=True)
            pdf_blob = data if (book['kind'] == 'pdf' and not source) else None
            toc = _extract_toc_safe(name, data)
            with database() as conn:
                conn.execute('INSERT OR IGNORE INTO books (id, book, pdf, source) VALUES (?, ?, ?, ?)',
                             (book['id'], json.dumps(book), pdf_blob, source))
                if source and existing_source is None:
                    conn.execute('UPDATE books SET source=? WHERE id=?', (source, book['id']))
                db_mod.index_book_fragments(conn, book['id'], book.get('parts', []))
                if toc is not None:
                    db_mod.set_book_toc(conn, book['id'], toc)
            _invalidate_catalog_cache()
            _invalidate_status_disk_cache()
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

        table_summary_match = _RE_TABLE_SUMMARY.fullmatch(path)
        json_limit = 512 * 1024 if path.startswith('/api/sync/') else (128 * 1024 if table_summary_match else 24576)
        data = self.read_json(limit=json_limit)

        if path == '/api/sync/state':
            if isinstance(data.get('states'), list):
                items = data['states'][:_SYNC_BATCH_SIZE]
                applied = []
                default_dev = getattr(self.server, 'device_id', DEVICE_ID)
                updated_progress = []
                with database() as conn:
                    seen_devs = set()
                    affected_books = set()
                    for item in items:
                        if not isinstance(item, dict):
                            raise ValueError('Estado de lectura inválido.')
                        book_id = item.get('book_id') or item.get('id')
                        dev_id = item.get('device_id') or default_dev
                        position = item.get('position', 0)
                        page = item.get('page', 1)
                        percent = item.get('percent', 0.0)
                        updated_at = item.get('updated_at')
                        res = stats_mod.sync_reading_state(
                            conn, book_id, dev_id, position, page=page, percent=percent, updated_at=updated_at
                        )
                        applied.append(res)
                        seen_devs.add(res['device_id'])
                        affected_books.add(res['book_id'])
                    for dev_id in seen_devs:
                        stats_mod.register_device(conn, dev_id, name=dev_id)
                    for bid in sorted(affected_books):
                        latest = stats_mod._latest_book_state(conn, bid)
                        if latest is not None:
                            updated_progress.append((bid, latest['position']))
                for bid, pos in updated_progress:
                    _update_catalog_progress(bid, pos)
                return self.output({'applied': len(applied), 'states': applied})
            book_id = data.get('book_id') or data.get('id')
            dev_id = data.get('device_id') or getattr(self.server, 'device_id', DEVICE_ID)
            position = data.get('position', 0)
            page = data.get('page', 1)
            percent = data.get('percent', 0.0)
            updated_at = data.get('updated_at')
            latest = None
            with database() as conn:
                res = stats_mod.sync_reading_state(conn, book_id, dev_id, position, page=page, percent=percent, updated_at=updated_at)
                stats_mod.register_device(conn, dev_id, name=dev_id)
                latest = stats_mod._latest_book_state(conn, res['book_id'])
            if latest is not None:
                _update_catalog_progress(res['book_id'], latest['position'])
            return self.output(res)

        if path == '/api/sync/notebooks':
            name = data.get('name', '')
            content = data.get('content', '')
            if not isinstance(content, str):
                raise ValueError('Contenido de notebook inválido.')
            status_word = notebooks_mod.sync_notebook_content(NOTEBOOKS_DIR, name, content)
            _invalidate_status_disk_cache()
            return self.output({'name': name, 'status': status_word})

        if path == '/api/sync/memory':
            deltas = data.get('deltas') if isinstance(data.get('deltas'), list) else [data]
            applied = 0
            unchanged = 0
            results = []
            with database() as conn:
                for d in deltas[:200]:
                    res = memory_mod.apply_delta(conn, MEMORY_DIR, d)
                    results.append(res)
                    if res.get('status') == 'applied':
                        applied += 1
                    else:
                        unchanged += 1
                seq = memory_mod.latest_seq(conn)
            return self.output({'applied': applied, 'unchanged': unchanged, 'latest_seq': seq, 'results': results})

        if path == '/api/sync/stats':
            with database() as conn:
                return self.output(stats_mod.ingest_stats(conn, data))

        if path == '/api/sync/trigger':
            hub_url = data.get('hub_url') or getattr(self.server, 'hub_url', HUB_URL)
            return self.output(_sync_with_hub(hub_url))

        if path == '/api/devices':
            dev_id = data.get('device_id') or data.get('id')
            if not dev_id:
                raise ValueError('`device_id` es requerido.')
            with database() as conn:
                dev = stats_mod.register_device(
                    conn,
                    dev_id,
                    name=data.get('name'),
                    platform=data.get('platform', 'unknown'),
                    metadata=data.get('metadata'),
                )
            return self.output(dev)

        q_post = _RE_DEVICE_QUEUE.fullmatch(path)
        if q_post:
            dev_id = q_post.group(1)
            book_id = str(data.get('book_id') or '').strip()
            title = str(data.get('title') or book_id).strip()
            if 'item_id' in data and 'status' in data:
                with database() as conn:
                    ok = stats_mod.update_queue_item(conn, dev_id, str(data['item_id']), str(data['status']))
                return self.output({'ok': ok})
            transport = _try_fallback_delivery(book_id, title, dev_id)
            with database() as conn:
                item = stats_mod.enqueue_book_for_device(conn, dev_id, book_id, title, transport=transport)
            return self.output(item, status=201)

        if path == '/config':
            with database() as conn:
                if 'playback_speed' in data:
                    _set_playback_speed(conn, data['playback_speed'])
                if 'provider' in data or 'model' in data:
                    _set_provider_settings(
                        conn,
                        provider_name=data.get('provider') if 'provider' in data else None,
                        model=data.get('model') if 'model' in data else None,
                    )
            return self.output(self._config_payload())

        if table_summary_match:
            identifier = table_summary_match.group(1)
            try:
                book = read_book(identifier)
            except ValueError:
                return self.output({'error': 'No se encontró el libro.'}, status=404)
            text = data.get('text')
            if not isinstance(text, str):
                raise ValueError('El texto de la tabla debe ser una cadena.')
            clean_text = text.strip()
            if not clean_text:
                raise ValueError('El texto de la tabla no puede estar vacío.')
            if len(clean_text) > 16000:
                raise ValueError('El texto de la tabla supera los 16000 caracteres.')
            context_text = data.get('context', '')
            if context_text is None:
                context_text = ''
            if not isinstance(context_text, str):
                raise ValueError('Contexto de tabla inválido.')
            context_text = context_text.strip()[:4000]
            page = data.get('page')
            total_pages = int(book.get('pages') or 0)
            if page is not None:
                if type(page) is not int or not 1 <= page <= total_pages:
                    raise ValueError('Número de página inválido.')
            fragment_idx = data.get('fragment_idx')
            parts = book.get('parts') or []
            if fragment_idx is not None:
                if type(fragment_idx) is not int or (parts and not 0 <= fragment_idx < len(parts)):
                    raise ValueError('Índice de fragmento inválido.')
                if page is None and parts:
                    page = parts[fragment_idx].get('page')
            with database() as conn:
                cfg_provider, cfg_model = _get_provider_settings(conn)
            provider_name = _normalize_provider_name(data.get('provider') if 'provider' in data else cfg_provider)
            model = data.get('model', cfg_model if 'provider' not in data else '')
            if not isinstance(model, str):
                raise ValueError('Modelo inválido.')
            if provider_name == 'mock':
                summary = _mock_table_summary(clean_text, page=page)
            else:
                active_provider = provider(provider_name, auth=self.server.auth)
                prompt_fn = getattr(providers_mod, 'summarize_table_prompt', None)
                if callable(prompt_fn):
                    try:
                        question = prompt_fn(clean_text, context_text)
                    except TypeError:
                        question = prompt_fn(clean_text)
                    excerpts = (
                        context_text
                        if clean_text in str(question)
                        else (f'Contexto cercano: {context_text}\n\nTabla:\n{clean_text}' if context_text else f'Tabla:\n{clean_text}')
                    )
                else:
                    question = (
                        'Resumí esta tabla en español en 2 a 4 frases claras y concisas pensadas para leerse en voz alta. '
                        'Explicá los ejes o columnas, las tendencias principales y las cifras clave. '
                        'No leas barras verticales (|), guiones ni celdas crudas una por una.'
                    )
                    excerpts = (
                        (f"Libro: {book.get('title', '')}\n" if book.get('title') else '')
                        + (f'Página: {page}\n' if page else '')
                        + (f'Contexto cercano: {context_text}\n' if context_text else '')
                        + f'Tabla:\n{clean_text}'
                    )
                if model and provider_name in _LLM_ACTION_PROVIDERS:
                    raw_answer = active_provider.answer(question, excerpts, [], model=model)
                else:
                    raw_answer = active_provider.answer(question, excerpts, [])
                summary, _ = action_router.extract_llm_response(
                    raw_answer, book=book, position=fragment_idx or 0, catalog=[]
                )
                summary = (summary or raw_answer or '').strip()[:4000]
            return self.output({
                'book_id': identifier,
                'page': page,
                'fragment_idx': fragment_idx,
                'provider': provider_name,
                'summary': summary,
            })

        ann_post = _RE_ANN.fullmatch(path)
        if ann_post:
            identifier = ann_post.group(1)
            book = read_book(identifier)
            parts = book.get('parts', [])
            fragment_idx = data.get('fragment_idx', 0)
            if type(fragment_idx) is not int or (parts and not 0 <= fragment_idx < len(parts)):
                raise ValueError('Índice de fragmento inválido.')
            part = parts[fragment_idx] if parts else {'page': 1, 'text': ''}
            page = data.get('page', part.get('page', 1))
            quote = data.get('quote')
            if quote is None:
                quote = part.get('text', '')
            note = data.get('note', '')
            color = data.get('color', 'yellow')
            source = data.get('source', 'user')
            rect_json = data.get('rect_json')
            if rect_json is None and book.get('kind') == 'pdf':
                pdf_source = _book_pdf_source_or_none(identifier)
                rect_json = _compute_annotation_rect_json(pdf_source, page, quote, identifier)
            with database() as conn:
                created = annotation_store.create_annotation(
                    conn,
                    identifier,
                    fragment_idx,
                    page,
                    quote,
                    note=note,
                    color=color,
                    source=source,
                    rect_json=rect_json,
                    pdf_bytes=None,
                )
                _record_undo(conn, identifier, 'create_annotation', {'annotation_id': created['id']})
                _sync_book_notebook_safe(conn, identifier, book.get('title', identifier))
            return self.output(created, status=201)

        if path in ('/speak', '/narration'):
            voice_mode = data.get('voiceMode', 'local')
            if voice_mode not in ('local', 'cloud'):
                raise ValueError('Modo de voz inválido.')
        if path == '/narration' or (path == '/speak' and 'id' in data):
            identifier, index = data.get('id'), data.get('position')
            if not isinstance(identifier, str) or not _RE_BOOK_ID.fullmatch(identifier):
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
                _prefetch_adjacent_narration(identifier, index, parts, voice_mode)
                return self.output(audio, 'audio/wav')
            return self.output({'ok': True})
        if path == '/speak':
            word = data.get('text')
            if not isinstance(word, str) or not 1 <= len(word) <= 4000:
                raise ValueError('Texto de audio inválido.')
            word = books_mod.repair_shifted_cid_text(word)
            return self.output(cloud_speech(word) if voice_mode == 'cloud' else speak(word), 'audio/wav')
        if path in ('/progress', '/ask'):
            identifier = data.get('id')
            is_ephemeral = False
            book = None
            index = data.get('position')
            if isinstance(identifier, str) and _RE_BOOK_ID.fullmatch(identifier):
                try:
                    book = read_book(identifier)
                except ValueError:
                    book = None
            raw_page_text = data.get('page_text') if path == '/ask' else None
            visible_page_text = ''
            visible_page_num = (index + 1) if (type(index) is int and index >= 0) else None
            if path == '/ask' and isinstance(raw_page_text, str) and raw_page_text.strip():
                visible_page_text = books_mod.repair_shifted_cid_text(raw_page_text.strip()[:16000])
            if book is None:
                if path == '/ask' and visible_page_text:
                    is_ephemeral = True
                    page_num = visible_page_num or 1
                    title_raw = str(data.get('title') or identifier or 'Documento').strip()[:200]
                    book = {
                        'id': identifier if isinstance(identifier, str) and identifier else 'local',
                        'title': title_raw or 'Documento',
                        'kind': 'pdf',
                        'parts': [{
                            'page': page_num,
                            'text': visible_page_text,
                        }],
                    }
                    index = 0
                elif not isinstance(identifier, str) or not _RE_BOOK_ID.fullmatch(identifier):
                    raise ValueError('Identificador de libro inválido.')
                else:
                    raise ValueError('No se encontró el libro.')
            if not is_ephemeral and path == '/ask' and visible_page_text and (
                book.get('kind') != 'pdf'
                or type(index) is not int
                or not 0 <= index < len(book['parts'])
            ):
                parts = book.get('parts') or []
                vis_terms = providers_mod.terms(visible_page_text)
                if vis_terms and parts:
                    best_idx = max(
                        range(len(parts)),
                        key=lambda i: len(vis_terms & providers_mod.terms(parts[i].get('text') or '')),
                    )
                    if vis_terms & providers_mod.terms(parts[best_idx].get('text') or ''):
                        index = best_idx
                if type(index) is not int or not 0 <= index < len(parts):
                    index = max(0, min(int(index) if isinstance(index, int) else 0, max(0, len(parts) - 1)))
            if not is_ephemeral and (type(index) is not int or not 0 <= index < len(book['parts'])):
                raise ValueError('Posición inválida.')
            if path == '/progress':
                part = book['parts'][index]
                with database() as conn:
                    conn.execute('UPDATE books SET position=? WHERE id=?', (index, identifier))
                    stats_mod.sync_reading_state(
                        conn,
                        identifier,
                        getattr(self.server, 'device_id', DEVICE_ID),
                        index,
                        page=part['page'],
                        percent=_reading_percent(index, len(book['parts'])),
                    )
                _update_catalog_progress(identifier, index)
                return self.output({'ok': True})
            question = data.get('question')
            preset_used = False
            if (not isinstance(question, str) or not question.strip()) and data.get('preset'):
                question = lookup_mod.build_selection_prompt(data.get('preset'), data.get('selection'))
                preset_used = True
            max_q_len = 6000 if preset_used else 600
            if not isinstance(question, str) or not 1 <= len(question.strip()) <= max_q_len:
                raise ValueError('Escribí una pregunta de hasta 600 caracteres.')
            catalog = [] if is_ephemeral else _list_catalog()
            toc = [] if is_ephemeral else _get_book_toc(identifier, book)
            with database() as conn:
                current_speed = _get_playback_speed(conn)
                saved_provider, saved_model = _get_provider_settings(conn)

            # Fast path: deterministic offline Spanish command router (<1 ms)
            if is_ephemeral:
                local_actions, local_answer = None, None
            else:
                local_actions, local_answer = action_router.parse_local_command(
                    question,
                    book=book,
                    position=index,
                    catalog=catalog,
                    toc=toc,
                    current_speed=current_speed,
                )
            if local_actions is not None:
                answer = local_answer or ''
                act_list = action_router.validate_actions(local_actions, book=book, position=index, catalog=catalog)
            else:
                raw_prov = data.get('provider')
                if isinstance(raw_prov, str) and raw_prov.strip():
                    provider_name = _normalize_provider_name(raw_prov)
                else:
                    provider_name = saved_provider
                active_provider = provider(provider_name, auth=self.server.auth)
                history = data.get('history', [])[-4:]
                if not isinstance(history, list) or any(not isinstance(turn, dict) for turn in history):
                    raise ValueError('Historial inválido.')
                raw_model = data.get('model')
                if raw_model is None:
                    model = saved_model
                elif not isinstance(raw_model, str):
                    raise ValueError('Modelo inválido.')
                else:
                    model = raw_model or saved_model
                study_intent = None if is_ephemeral else action_router.extract_study_intent(question, catalog)
                with database() as conn:
                    mem_hits = memory_mod.search_memory(conn, question, book_slug=_slugify(book.get('title', '')), limit=4)
                    ann_hits = []
                    if study_intent:
                        target_bid = (study_intent.get('book') or {}).get('id') or identifier
                        ann_hits = annotation_store.list_annotations(conn, target_bid)
                excerpts = context(
                    book,
                    index,
                    question,
                    memory_snippets=mem_hits,
                    annotations=ann_hits,
                    visible_page_text=visible_page_text,
                    visible_page_num=visible_page_num,
                    book_meta={
                        'id': identifier,
                        'title': book.get('title', ''),
                        'kind': book.get('kind', ''),
                    },
                )
                if model and provider_name in _LLM_ACTION_PROVIDERS:
                    raw_answer = active_provider.answer(question, excerpts, history, model=model)
                else:
                    raw_answer = active_provider.answer(question, excerpts, history)
                if provider_name in _LLM_ACTION_PROVIDERS and not is_ephemeral:
                    answer, act_list = action_router.extract_llm_response(
                        raw_answer, book=book, position=index, catalog=catalog
                    )
                else:
                    answer, act_list = raw_answer, []

            created_annotations = []
            sync_acts = []
            if act_list:
                needs_pdf_bbox = book.get('kind') == 'pdf' and any(
                    act['type'] in ('highlight', 'bookmark') for act in act_list
                )
                pdf_source = _book_pdf_source_or_none(identifier) if needs_pdf_bbox else None
                precomputed_rects = []
                for act in act_list:
                    if act['type'] == 'highlight':
                        precomputed_rects.append(
                            _compute_annotation_rect_json(pdf_source, act['page'], act['quote'], identifier)
                        )
                    elif act['type'] == 'bookmark':
                        part = book['parts'][act['fragment_idx']]
                        precomputed_rects.append(
                            _compute_annotation_rect_json(pdf_source, act['page'], part.get('text', ''), identifier)
                        )
                    else:
                        precomputed_rects.append(None)
                with database() as conn:
                    for act, rect_json in zip(act_list, precomputed_rects):
                        kind = act['type']
                        if kind == 'highlight':
                            created = annotation_store.create_annotation(
                                conn,
                                identifier,
                                act['fragment_idx'],
                                act['page'],
                                act['quote'],
                                note=act.get('note', ''),
                                color=act.get('color', 'yellow'),
                                source='agent',
                                rect_json=rect_json,
                                pdf_bytes=None,
                            )
                            created_annotations.append(created)
                            _record_undo(conn, identifier, 'create_annotation', {'annotation_id': created['id']})
                            _sync_book_notebook_safe(conn, identifier, book.get('title', identifier))
                        elif kind == 'bookmark':
                            part = book['parts'][act['fragment_idx']]
                            created = annotation_store.create_annotation(
                                conn,
                                identifier,
                                act['fragment_idx'],
                                act['page'],
                                part.get('text', ''),
                                note=act.get('label', f"Página {act['page']}"),
                                color='cyan',
                                source='bookmark',
                                rect_json=rect_json,
                                pdf_bytes=None,
                            )
                            created_annotations.append(created)
                            _record_undo(conn, identifier, 'create_annotation', {'annotation_id': created['id']})
                            _sync_book_notebook_safe(conn, identifier, book.get('title', identifier))
                        elif kind == 'set_speed':
                            prev_speed = _get_playback_speed(conn)
                            _set_playback_speed(conn, act['rate'])
                            _record_undo(conn, identifier, 'set_speed', {'rate': prev_speed})
                        elif kind == 'send_to_device':
                            transport = _try_fallback_delivery(act['book_id'], act['title'], act['target'])
                            stats_mod.enqueue_book_for_device(conn, act['target'], act['book_id'], act['title'], transport=transport)
                        elif kind == 'sync_devices':
                            sync_acts.append(act)
                        elif kind == 'undo_last_action':
                            last = conn.execute(
                                'SELECT id, book_id, action_type, undo_json FROM action_history ORDER BY id DESC LIMIT 1'
                            ).fetchone()
                            if last:
                                target_bid, act_type = last[1], last[2]
                                payload = json.loads(last[3] or '{}')
                                if act_type == 'create_annotation' and payload.get('annotation_id'):
                                    annotation_store.delete_annotation(conn, target_bid, payload['annotation_id'])
                                    try:
                                        _sync_book_notebook_safe(conn, target_bid, read_book(target_bid).get('title', target_bid))
                                    except ValueError:
                                        pass
                                elif act_type == 'update_annotation' and payload.get('annotation_id'):
                                    prev = payload.get('prev') or {}
                                    annotation_store.update_annotation(
                                        conn,
                                        target_bid,
                                        payload['annotation_id'],
                                        note=prev.get('note'),
                                        color=prev.get('color'),
                                        quote=prev.get('quote'),
                                    )
                                    try:
                                        _sync_book_notebook_safe(conn, target_bid, read_book(target_bid).get('title', target_bid))
                                    except ValueError:
                                        pass
                                elif act_type == 'set_speed' and 'rate' in payload:
                                    _set_playback_speed(conn, payload['rate'])
                                conn.execute('DELETE FROM action_history WHERE id = ?', (last[0],))
                                answer = 'Última acción revertida.'
                            else:
                                answer = 'No hay acciones recientes para deshacer.'
                for act in sync_acts:
                    sync_res = _sync_with_hub(getattr(self.server, 'hub_url', HUB_URL))
                    act['result'] = sync_res
                    if sync_res.get('ok'):
                        answer = (
                            f"Sincronización completa: "
                            f"{sync_res.get('pushed_deltas', 0)} deltas enviados, "
                            f"{sync_res.get('pulled_deltas', 0)} recibidos, "
                            f"{sync_res.get('pulled_states', 0)} estados actualizados, "
                            f"{sync_res.get('synced_notebooks', 0)} notebooks sincronizados, "
                            f"{sync_res.get('pushed_stats', 0)} estadísticas enviadas."
                        )
                    elif sync_res.get('reason') == 'no_hub_url':
                        answer = 'No hay hub remoto configurado para sincronizar.'
                    elif sync_res.get('reason') == 'sync_in_progress':
                        answer = 'Ya hay una sincronización en curso.'
                    else:
                        answer = f"No se pudo sincronizar con el hub: {sync_res.get('error', 'error desconocido')}."

            return self.output(dict(
                answer=answer[:4000],
                actions=act_list,
                created_annotations=created_annotations,
            ))
        return self.output({'error': 'Ruta desconocida.'}, status=404)


def main():
    from chatgpt import ChatGPTProvider
    parser = argparse.ArgumentParser(description='Lector local / Hub multi-dispositivo de PDF y EPUB')
    startup = parser.add_mutually_exclusive_group()
    startup.add_argument('--port', type=int, default=None)
    startup.add_argument('--desktop', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--hub', action='store_true', help='Ejecutar como hub headless multi-dispositivo (0.0.0.0:8788)')
    parser.add_argument('--mode', choices=('hub-gui', 'headless', 'device'), default=None)
    parser.add_argument('--host', default=None)
    parser.add_argument('--hub-url', default=HUB_URL)
    parser.add_argument('--device-id', default=DEVICE_ID)
    args = parser.parse_args()

    run_mode = 'headless' if args.hub else (args.mode or ('device' if args.hub_url else 'hub-gui'))
    hub_mode = bool(args.hub or run_mode == 'headless')
    host = args.host or ('0.0.0.0' if args.hub else '127.0.0.1')
    port = args.port if args.port is not None else (HUB_DEFAULT_PORT if args.hub else DEFAULT_PORT)

    if not 0 <= port <= 65535:
        parser.exit(2, 'El puerto debe estar entre 0 y 65535.\n')
    try:
        hub_token = _validate_hub_token(os.environ.get('LUMBRE_HUB_TOKEN', ''))
    except ValueError as exc:
        parser.exit(2, f'{exc}\n')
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
        with ReusableThreadingHTTPServer((host, port), Handler, bind_and_activate=False) as server:
            try:
                try:
                    server.server_bind()
                except OSError as exc:
                    if not args.desktop or exc.errno != errno.EADDRINUSE:
                        raise
                    port = 0
                    server.server_address = (host, port)
                    server.server_bind()
                server.server_activate()
            except OSError as exc:
                if port and exc.errno == errno.EADDRINUSE:
                    parser.exit(1, f'El puerto {port} está ocupado.\n')
                parser.exit(1, f'No se pudo abrir el servidor local (puerto {port}, error {exc.errno}).\n')
            server.auth = ChatGPTProvider(DATA)
            server.hub_mode = hub_mode
            server.hub_token = hub_token
            server.run_mode = run_mode
            server.hub_url = (args.hub_url or '').strip()
            server.device_id = stats_mod.sanitize_device_name(args.device_id)
            print(f'http://{host}:{server.server_port}', flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass


if __name__ == '__main__':
    main()
