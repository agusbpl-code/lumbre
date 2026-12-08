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


def candidates(directory):
    """Archivos PDF/EPUB dentro de la biblioteca, sin enlaces ni puntos."""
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
                    if Path(entry.name).suffix.lower() in SUFFIXES:
                        yielded += 1
                        yield Path(entry.path)
        except OSError:
            continue


def digest_of(path):
    result = hashlib.sha256()
    with Path(path).open('rb') as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b''):
            result.update(chunk)
    return result.hexdigest()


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


def sync(directory, lookup, insert):
    """Incorporar archivos nuevos. Devuelve cuántos libros se agregaron.

    `lookup(digest)` indica si el libro ya existe; `insert(book, source)` lo
    guarda. Solo se intenta con archivos que dejaron de cambiar y se reintenta
    cuando cambian de tamaño, fecha o permisos.
    """
    base = ensure(directory)
    added = 0
    current = {}
    with _LOCK:
        now = time.time()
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
                if lookup(digest_of(path)):
                    _SEEN[key] = signature
                    continue
                data = path.read_bytes()
                book = extract(path.name, data)
            except Exception:
                # Un documento dañado o a medio copiar no debe tumbar el catálogo.
                _FAILED[key] = signature
                continue
            try:
                insert(book, key)
            except Exception:
                current.pop(key, None)
                break
            _SEEN[key] = signature
            added += 1
        _SEEN.clear()
        _SEEN.update(current)
        for key in [key for key in _FAILED if key not in current]:
            del _FAILED[key]
    return added
