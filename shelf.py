"""Carpeta dedicada de biblioteca: ingreso acotado y copias seguras.

La carpeta contiene únicamente documentos que el usuario decidió incorporar.
Nunca se recorre otra ubicación ni se siguen enlaces simbólicos: un enlace que
apunte afuera se ignora tanto para lecturas como para escrituras.
"""
import hashlib
import os
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from books import extract

SUFFIXES = {'.pdf': 'pdf', '.epub': 'epub'}
KINDS = frozenset(SUFFIXES.values())
SETTLE_SECONDS = 2.0
MAX_DEPTH = 4
MAX_FILES = 2000
MAX_ENTRIES = 20000
MAX_FILE_BYTES = 50 * 1024 * 1024
RETRIES = 64

_LOCK = threading.Lock()
_SEEN = {}
_FAILED = {}
_STAT_CACHE = {}  # path_str -> (mtime_ns, size, sha256)
_STAT_CACHE_LOCK = threading.Lock()


def root(data):
    """Biblioteca configurable, por defecto dentro del directorio de datos."""
    override = os.environ.get('LECTOR_LIBRARY', '').strip()
    base = Path(override).expanduser() if override else Path(data) / 'library'
    return base.resolve()


def ensure(directory):
    directory = Path(directory).expanduser()
    directory.mkdir(parents=True, exist_ok=True)
    return directory.resolve()


def contained(directory, path):
    """El destino real pertenece a la biblioteca y no a un enlace externo."""
    try:
        base = os.path.realpath(directory)
        target = os.path.realpath(path)
        return os.path.commonpath([base, target]) == base
    except (OSError, ValueError):
        return False


def candidates(directory, extensions=None):
    """Archivos con las extensiones indicadas dentro de la biblioteca, sin enlaces ni puntos."""
    allowed = SUFFIXES if extensions is None else {ext.lower() for ext in extensions}
    pending = [(Path(directory), 0)]
    scanned = yielded = 0
    while pending and yielded < MAX_FILES and scanned < MAX_ENTRIES:
        current, depth = pending.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    scanned += 1
                    if scanned >= MAX_ENTRIES or yielded >= MAX_FILES:
                        return
                    if entry.name.startswith('.'):
                        continue
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if depth < MAX_DEPTH:
                                pending.append((Path(entry.path), depth + 1))
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    if Path(entry.name).suffix.lower() in allowed:
                        yielded += 1
                        yield Path(entry.path)
        except OSError:
            continue


def digest_of(path):
    """SHA-256 hex digest with stat-cache keyed by (mtime_ns, size)."""
    key = str(path)
    try:
        info = os.lstat(key)
        stat_key = (info.st_mtime_ns, info.st_size)
    except OSError:
        stat_key = None
    if stat_key is not None:
        with _STAT_CACHE_LOCK:
            cached = _STAT_CACHE.get(key)
            if cached is not None and cached[0] == stat_key[0] and cached[1] == stat_key[1]:
                return cached[2]
    result = hashlib.sha256()
    with Path(path).open('rb') as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b''):
            result.update(chunk)
    digest = result.hexdigest()
    if stat_key is not None:
        with _STAT_CACHE_LOCK:
            _STAT_CACHE[key] = (stat_key[0], stat_key[1], digest)
    return digest


def clear_stat_cache():
    """Clear the in-memory path -> (mtime_ns, size, sha256) cache."""
    with _STAT_CACHE_LOCK:
        _STAT_CACHE.clear()


def safe_name(name, kind):
    """Nombre de archivo sin rutas, controles ni extensiones cruzadas."""
    base = os.path.basename((name or '').replace('\\', '/'))
    base = ''.join(char for char in base if char.isprintable()).strip().lstrip('.')
    stem = base.rsplit('.', 1)[0] if '.' in base else base
    stem = ' '.join(stem.split())[:80]
    return f'{stem or "documento"}.{kind}'


def numbered(filename, index):
    if not index:
        return filename
    stem, _, extension = filename.rpartition('.')
    return f'{stem} ({index}).{extension}'


def put(directory, name, data, kind):
    """Copia atómica dentro de la biblioteca sin sobrescribir archivos ajenos."""
    if kind not in KINDS:
        raise ValueError('Solo se guardan PDF o EPUB en la biblioteca.')
    base = ensure(directory)
    filename = safe_name(name, kind)
    with _LOCK:
        for index in range(RETRIES):
            target = base / numbered(filename, index)
            temporary = base / f'.lumbre-{secrets.token_hex(8)}.part'
            handle = os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb')
            try:
                with handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                try:
                    os.link(temporary, target)
                except FileExistsError:
                    continue
                return target
            finally:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
    raise ValueError('No se pudo guardar el archivo en la biblioteca.')


def read_source(directory, source):
    """Bytes del documento guardado en la biblioteca, o None si ya no está."""
    if not stored(directory, source):
        return None
    try:
        return Path(source).read_bytes() or None
    except OSError:
        return None


def stored(directory, source):
    """La ruta guardada existe, es absoluta, regular y sigue dentro de la biblioteca."""
    if not source:
        return False
    path = Path(source)
    return (path.is_absolute() and not path.is_symlink() and Path(path).is_file()
            and contained(directory, path))


def _extract_item(item):
    path, _key, _signature, digest = item
    try:
        return extract(path.name, path, book_id=digest), None
    except Exception as exc:
        return None, exc


def sync(directory, lookup, insert):
    """Incorporar archivos nuevos. Devuelve cuántos libros se agregaron.

    `lookup(digest)` indica si el libro ya existe; `insert(book, source)` lo
    guarda. Solo se intenta con archivos que dejaron de cambiar y se reintenta
    cuando cambian de tamaño, fecha o permisos.
    """
    base = ensure(directory)
    added = 0
    current = {}
    to_extract = []
    aborted = False
    with _LOCK:
        now = time.time()
        # Phase 1: cheap stat scan, single-pass SHA-256, and serialized lookup().
        for path in candidates(base):
            key = str(path)
            try:
                info = os.lstat(path)
            except OSError:
                continue
            if not os.path.isfile(key) or os.path.islink(key):
                continue
            signature = (info.st_size, info.st_mtime_ns, info.st_mode)
            current[key] = signature
            if _SEEN.get(key) == signature or _FAILED.get(key) == signature:
                continue
            if info.st_size > MAX_FILE_BYTES or not contained(base, path):
                _FAILED[key] = signature
                continue
            if now - info.st_mtime < SETTLE_SECONDS:
                current.pop(key, None)
                continue
            try:
                digest = digest_of(path)
                if lookup(digest):
                    _SEEN[key] = signature
                    continue
            except Exception:
                # Un documento dañado o a medio copiar no debe tumbar el catálogo.
                _FAILED[key] = signature
                continue
            to_extract.append((path, key, signature, digest))

        # Phase 2: path-first extraction (parallelized across bounded workers).
        if len(to_extract) == 1:
            extracted = [_extract_item(to_extract[0])]
        elif to_extract:
            max_workers = min(4, os.cpu_count() or 2, len(to_extract))
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                extracted = list(pool.map(_extract_item, to_extract))
        else:
            extracted = []

        # Phase 3: strictly serialized insert() and _SEEN/_FAILED mutations.
        for idx, ((_path, key, signature, _digest), (book, err)) in enumerate(zip(to_extract, extracted)):
            if err is not None:
                # Un documento dañado o a medio copiar no debe tumbar el catálogo.
                _FAILED[key] = signature
                continue
            try:
                insert(book, key)
            except Exception:
                aborted = True
                for rem_idx in range(idx, len(to_extract)):
                    rem_key = to_extract[rem_idx][1]
                    current.pop(rem_key, None)
                    _SEEN.pop(rem_key, None)
                break
            _SEEN[key] = signature
            added += 1

        if aborted:
            _SEEN.update(current)
        else:
            _SEEN.clear()
            _SEEN.update(current)
            for key in [key for key in _FAILED if key not in current]:
                del _FAILED[key]
    if not aborted:
        with _STAT_CACHE_LOCK:
            for key in [key for key in _STAT_CACHE if key not in current]:
                del _STAT_CACHE[key]
    return added


def _snapshot(directory):
    """Cheap directory signature mapping str(path) -> (size, mtime_ns, mode)."""
    snap = {}
    for path in candidates(directory):
        key = str(path)
        try:
            info = os.lstat(key)
        except OSError:
            continue
        snap[key] = (info.st_size, info.st_mtime_ns, info.st_mode)
    return snap


class LibraryWatcher:
    """Lightweight debounced background watcher for the library folder.

    Polls candidate stat signatures without reading or hashing files and invokes
    `on_change()` after changes settle for `debounce` seconds.
    """

    def __init__(self, directory, on_change, interval=1.0, debounce=0.25):
        self.directory = Path(directory)
        self.on_change = on_change
        self.interval = max(0.05, float(interval))
        self.debounce = max(0.0, float(debounce))
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = None
        self._last_snapshot = {}

    def is_running(self):
        return self._thread is not None and self._thread.is_alive()

    def start(self):
        if self.is_running():
            return self
        self._stop.clear()
        try:
            self._last_snapshot = _snapshot(self.directory)
        except OSError:
            self._last_snapshot = {}
        self._thread = threading.Thread(
            target=self._run, name='lumbre-shelf-watcher', daemon=True
        )
        self._thread.start()
        return self

    def stop(self, timeout=2.0):
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None

    def trigger(self):
        """Force an immediate rescan on the watcher thread."""
        self._wake.set()

    def _run(self):
        pending_since = None
        pending_snap = None
        while not self._stop.is_set():
            self._wake.wait(timeout=self.interval)
            self._wake.clear()
            if self._stop.is_set():
                break
            try:
                snap = _snapshot(self.directory)
            except OSError:
                continue
            if snap != self._last_snapshot:
                now = time.monotonic()
                if pending_snap != snap:
                    pending_snap = snap
                    pending_since = now
                if now - pending_since >= self.debounce:
                    self._last_snapshot = snap
                    pending_snap = None
                    pending_since = None
                    try:
                        self.on_change()
                    except Exception:
                        pass
            else:
                pending_snap = None
                pending_since = None
