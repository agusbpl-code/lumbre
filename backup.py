"""Stdlib-only WAL-safe backup ZIP creation and validated atomic restore for Lumbre."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import stat
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

SCHEMA_VERSION = 1
MANIFEST_NAME = 'manifest.json'
DB_ARCHIVE_NAME = 'library.sqlite3'
MAX_ENTRIES = 5000
MAX_UNCOMPRESSED_BYTES = 1024 * 1024 * 1024  # 1 GiB
MAX_COMPRESSION_RATIO = 200
RATIO_CHECK_THRESHOLD = 1024 * 1024  # 1 MiB
_CHUNK_SIZE = 65536
_SQLITE_MAGIC = b'SQLite format 3\x00'


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open('rb') as handle:
        while True:
            chunk = handle.read(_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _iter_safe_files(root: Path, prefix: str):
    """Yield `(arcname, file_path)` for regular non-symlink files inside `root`."""
    if not root.is_dir():
        return
    resolved_root = root.resolve()
    for dirpath, dirnames, filenames in os.walk(resolved_root, followlinks=False):
        cur_dir = Path(dirpath)
        dirnames[:] = sorted(
            d for d in dirnames
            if not (cur_dir / d).is_symlink()
        )
        for fname in sorted(filenames):
            if fname.startswith('.') and fname.endswith('.tmp'):
                continue
            full = cur_dir / fname
            if full.is_symlink() or not full.is_file():
                continue
            try:
                resolved = full.resolve()
                rel = resolved.relative_to(resolved_root)
            except ValueError:
                continue
            arcname = PurePosixPath(prefix, *rel.parts).as_posix()
            yield arcname, resolved


def _snapshot_sqlite(db_path: Path, dest_path: Path) -> None:
    if not db_path.is_file():
        raise FileNotFoundError(f'No se encontró la base de datos: {db_path}')
    src_conn = sqlite3.connect(str(db_path), timeout=5.0)
    dst_conn = sqlite3.connect(str(dest_path), timeout=5.0)
    try:
        src_conn.backup(dst_conn)
        dst_conn.commit()
    finally:
        dst_conn.close()
        src_conn.close()


def create_backup_zip(
    db_path: Path | str,
    memory_dir: Path | str,
    notebooks_dir: Path | str,
    library_dir: Path | str | None = None,
    *,
    include_books: bool = False,
) -> Path:
    """Create a WAL-safe backup ZIP in a temp file and return its `Path`."""
    db_file = Path(db_path)
    mem_root = Path(memory_dir)
    nb_root = Path(notebooks_dir)
    lib_root = Path(library_dir) if library_dir is not None else None

    entries: dict[str, dict[str, Any]] = {}
    tmp_zip_fd, tmp_zip_name = tempfile.mkstemp(prefix='lumbre-backup-', suffix='.zip')
    os.close(tmp_zip_fd)
    tmp_zip_path = Path(tmp_zip_name)

    try:
        with tempfile.TemporaryDirectory(prefix='lumbre-snap-') as snap_dir:
            snap_db = Path(snap_dir) / DB_ARCHIVE_NAME
            _snapshot_sqlite(db_file, snap_db)

            with zipfile.ZipFile(tmp_zip_path, mode='w', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
                def _add_file(arcname: str, file_path: Path) -> None:
                    digest, size = _sha256_file(file_path)
                    zf.write(file_path, arcname=arcname)
                    entries[arcname] = {'sha256': digest, 'size': size}

                _add_file(DB_ARCHIVE_NAME, snap_db)
                for arcname, fp in _iter_safe_files(mem_root, 'memoria'):
                    _add_file(arcname, fp)
                for arcname, fp in _iter_safe_files(nb_root, 'notebooks'):
                    _add_file(arcname, fp)
                if include_books and lib_root is not None:
                    for arcname, fp in _iter_safe_files(lib_root, 'library'):
                        _add_file(arcname, fp)

                manifest = {
                    'schema_version': SCHEMA_VERSION,
                    'created_at': _utc_now(),
                    'include_books': bool(include_books),
                    'entries': entries,
                }
                manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode('utf-8')
                zf.writestr(MANIFEST_NAME, manifest_bytes)
        return tmp_zip_path
    except BaseException:
        tmp_zip_path.unlink(missing_ok=True)
        raise


def _validate_arcname(name: str) -> PurePosixPath:
    if not isinstance(name, str) or not name:
        raise ValueError('El archivo ZIP contiene una ruta vacía o inválida.')
    if '\x00' in name or '\\' in name:
        raise ValueError(f'El archivo ZIP contiene una ruta peligrosa: "{name}".')
    if name.startswith('/'):
        raise ValueError(f'El archivo ZIP contiene una ruta absoluta no permitida: "{name}".')
    # Reject Windows drive letters like C:...
    if len(name) >= 2 and name[1] == ':' and name[0].isalpha():
        raise ValueError(f'El archivo ZIP contiene una ruta absoluta no permitida: "{name}".')
    parsed = PurePosixPath(name)
    if parsed.is_absolute() or '..' in parsed.parts:
        raise ValueError(f'El archivo ZIP contiene una ruta con escape de directorio: "{name}".')
    return parsed


def _is_symlink(info: zipfile.ZipInfo) -> bool:
    mode_type = stat.S_IFMT(info.external_attr >> 16)
    return mode_type == stat.S_IFLNK


def _atomic_replace_file(src: Path, dst: Path, allowed_root: Path | None = None) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if allowed_root is not None:
        resolved_root = allowed_root.resolve()
        resolved_parent = dst.parent.resolve()
        try:
            resolved_parent.relative_to(resolved_root)
        except ValueError as exc:
            raise ValueError(f'Ruta de destino fuera del directorio permitido: "{dst}".') from exc
        if dst.is_symlink():
            raise ValueError(f'El destino es un enlace simbólico no permitido: "{dst}".')

    fd, tmp_name = tempfile.mkstemp(dir=dst.parent, prefix='.restore-', suffix='.tmp')
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, 'wb') as out_fh, src.open('rb') as in_fh:
            while True:
                chunk = in_fh.read(_CHUNK_SIZE)
                if not chunk:
                    break
                out_fh.write(chunk)
            out_fh.flush()
            os.fsync(out_fh.fileno())
        os.replace(tmp_path, dst)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _verify_sqlite_file(path: Path) -> None:
    with path.open('rb') as fh:
        header = fh.read(len(_SQLITE_MAGIC))
    if header != _SQLITE_MAGIC:
        raise ValueError('La base de datos dentro del respaldo no es un archivo SQLite válido.')
    conn = sqlite3.connect(str(path), timeout=5.0)
    try:
        row = conn.execute('PRAGMA quick_check').fetchone()
        if not row or str(row[0]).lower() != 'ok':
            raise ValueError('La base de datos dentro del respaldo no pasó la verificación de integridad.')
    except sqlite3.DatabaseError as exc:
        raise ValueError('La base de datos dentro del respaldo está dañada.') from exc
    finally:
        conn.close()


def _is_hex_sha256(value: Any) -> bool:
    if not isinstance(value, str) or len(value) != 64:
        return False
    return all(ch in '0123456789abcdefABCDEF' for ch in value)


def _open_zip_source(zip_path_or_bytes: Path | str | bytes | bytearray | memoryview):
    if isinstance(zip_path_or_bytes, (bytes, bytearray, memoryview)):
        import io
        return zipfile.ZipFile(io.BytesIO(zip_path_or_bytes), mode='r')
    return zipfile.ZipFile(Path(zip_path_or_bytes), mode='r')


def restore_backup_zip(
    zip_path_or_bytes: Path | str | bytes | bytearray | memoryview,
    db_path: Path | str,
    memory_dir: Path | str,
    notebooks_dir: Path | str,
    library_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Validate a Lumbre backup ZIP strictly and restore files atomically.

    Raises `ValueError` with a Spanish error message on invalid/malicious archives
    before modifying any destination file.
    """
    db_dest = Path(db_path)
    mem_dest = Path(memory_dir)
    nb_dest = Path(notebooks_dir)
    lib_dest = Path(library_dir) if library_dir is not None else None

    try:
        zf = _open_zip_source(zip_path_or_bytes)
    except (zipfile.BadZipFile, OSError, TypeError) as exc:
        raise ValueError('El archivo ZIP de respaldo está dañado o no es válido.') from exc

    with zf:
        infos = zf.infolist()
        if not infos:
            raise ValueError('El archivo ZIP de respaldo está vacío.')
        if len(infos) > MAX_ENTRIES:
            raise ValueError(f'El archivo ZIP excede el máximo permitido de {MAX_ENTRIES} entradas.')

        seen_names: set[str] = set()
        file_infos: dict[str, zipfile.ZipInfo] = {}
        declared_total = 0

        for info in infos:
            if info.flag_bits & 0x1:
                raise ValueError('No se admiten archivos ZIP cifrados.')
            if _is_symlink(info):
                raise ValueError(f'El archivo ZIP contiene un enlace simbólico no permitido: "{info.filename}".')
            mode_type = stat.S_IFMT(info.external_attr >> 16)
            if mode_type != 0 and mode_type not in (stat.S_IFREG, stat.S_IFDIR):
                raise ValueError(f'El archivo ZIP contiene un tipo de archivo no permitido: "{info.filename}".')

            parsed = _validate_arcname(info.filename)
            if info.filename in seen_names:
                raise ValueError(f'El archivo ZIP contiene entradas duplicadas: "{info.filename}".')
            seen_names.add(info.filename)

            if info.is_dir():
                continue

            if info.file_size < 0 or info.compress_size < 0:
                raise ValueError('El archivo ZIP contiene metadatos de tamaño inválidos.')
            declared_total += info.file_size
            if declared_total > MAX_UNCOMPRESSED_BYTES:
                raise ValueError('El archivo ZIP excede el tamaño máximo descomprimido permitido (1 GiB).')
            if info.file_size > RATIO_CHECK_THRESHOLD:
                if info.compress_size == 0 or (info.file_size / info.compress_size) > MAX_COMPRESSION_RATIO:
                    raise ValueError('El archivo ZIP excede la relación de compresión permitida.')

            canonical = parsed.as_posix()
            if canonical in file_infos:
                raise ValueError(f'El archivo ZIP contiene entradas duplicadas: "{canonical}".')
            file_infos[canonical] = info

        if MANIFEST_NAME not in file_infos:
            raise ValueError('El respaldo no incluye manifest.json.')

        manifest_info = file_infos[MANIFEST_NAME]
        if manifest_info.file_size > 16 * 1024 * 1024:
            raise ValueError('manifest.json excede el tamaño máximo permitido.')
        try:
            with zf.open(manifest_info, 'r') as mfh:
                manifest_raw = mfh.read(16 * 1024 * 1024 + 1)
            if len(manifest_raw) > 16 * 1024 * 1024:
                raise ValueError('manifest.json excede el tamaño máximo permitido.')
            manifest = json.loads(manifest_raw.decode('utf-8'))
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError('manifest.json no contiene JSON válido.') from exc

        if not isinstance(manifest, dict):
            raise ValueError('manifest.json debe ser un objeto JSON.')
        schema_version = manifest.get('schema_version')
        if type(schema_version) is not int or schema_version != SCHEMA_VERSION:
            raise ValueError(f'Versión de respaldo incompatible: {schema_version!r}.')
        manifest_entries = manifest.get('entries')
        if not isinstance(manifest_entries, dict) or not manifest_entries:
            raise ValueError('manifest.json no contiene un mapa válido de archivos.')

        expected_hashes: dict[str, tuple[str, int | None]] = {}
        for raw_name, meta in manifest_entries.items():
            parsed = _validate_arcname(raw_name)
            canonical = parsed.as_posix()
            if not isinstance(meta, dict):
                raise ValueError(f'Metadatos inválidos en manifest.json para "{canonical}".')
            sha = meta.get('sha256')
            if not _is_hex_sha256(sha):
                raise ValueError(f'Hash SHA-256 inválido en manifest.json para "{canonical}".')
            size_val = meta.get('size')
            if size_val is not None and (type(size_val) is not int or size_val < 0):
                raise ValueError(f'Tamaño inválido en manifest.json para "{canonical}".')
            if canonical != DB_ARCHIVE_NAME:
                if len(parsed.parts) < 2 or parsed.parts[0] not in ('memoria', 'notebooks', 'library'):
                    raise ValueError(f'Ruta no permitida en el respaldo: "{canonical}".')
            expected_hashes[canonical] = (sha.lower(), size_val)

        archive_files = set(file_infos.keys()) - {MANIFEST_NAME}
        manifest_files = set(expected_hashes.keys())
        if archive_files != manifest_files:
            missing = sorted(manifest_files - archive_files)
            extra = sorted(archive_files - manifest_files)
            if missing:
                raise ValueError(f'Faltan archivos declarados en manifest.json: "{missing[0]}".')
            raise ValueError(f'El archivo ZIP contiene archivos no declarados en manifest.json: "{extra[0]}".')

        with tempfile.TemporaryDirectory(prefix='lumbre-restore-') as stage_root_str:
            stage_root = Path(stage_root_str)
            actual_total = 0
            staged_files: list[tuple[str, PurePosixPath, Path]] = []

            for canonical in sorted(archive_files):
                info = file_infos[canonical]
                expected_sha, expected_size = expected_hashes[canonical]
                parsed = PurePosixPath(canonical)
                staged_path = stage_root.joinpath(*parsed.parts)
                staged_path.parent.mkdir(parents=True, exist_ok=True)

                digest = hashlib.sha256()
                written = 0
                try:
                    with zf.open(info, 'r') as src_fh, staged_path.open('wb') as dst_fh:
                        while True:
                            chunk = src_fh.read(_CHUNK_SIZE)
                            if not chunk:
                                break
                            written += len(chunk)
                            actual_total += len(chunk)
                            if actual_total > MAX_UNCOMPRESSED_BYTES:
                                raise ValueError('El archivo ZIP excede el tamaño máximo descomprimido permitido (1 GiB).')
                            digest.update(chunk)
                            dst_fh.write(chunk)
                except ValueError:
                    raise
                except Exception as exc:
                    raise ValueError(f'No se pudo extraer "{canonical}" del respaldo.') from exc

                if expected_size is not None and written != expected_size:
                    raise ValueError(f'Tamaño inconsistente para "{canonical}".')
                if not hmac.compare_digest(digest.hexdigest(), expected_sha):
                    raise ValueError(f'Verificación de integridad SHA-256 fallida para "{canonical}".')
                staged_files.append((canonical, parsed, staged_path))

            if DB_ARCHIVE_NAME in archive_files:
                _verify_sqlite_file(stage_root / DB_ARCHIVE_NAME)

            restored_db = False
            restored_memory = 0
            restored_notebooks = 0
            restored_library = 0
            skipped_library = 0

            for canonical, parsed, staged_path in staged_files:
                if canonical == DB_ARCHIVE_NAME:
                    db_dest.parent.mkdir(parents=True, exist_ok=True)
                    _atomic_replace_file(staged_path, db_dest)
                    for suffix in ('-wal', '-shm'):
                        sidecar = db_dest.with_name(db_dest.name + suffix)
                        sidecar.unlink(missing_ok=True)
                    restored_db = True
                elif parsed.parts[0] == 'memoria':
                    rel = Path(*parsed.parts[1:])
                    _atomic_replace_file(staged_path, mem_dest / rel, allowed_root=mem_dest)
                    restored_memory += 1
                elif parsed.parts[0] == 'notebooks':
                    rel = Path(*parsed.parts[1:])
                    _atomic_replace_file(staged_path, nb_dest / rel, allowed_root=nb_dest)
                    restored_notebooks += 1
                elif parsed.parts[0] == 'library':
                    if lib_dest is None:
                        skipped_library += 1
                    else:
                        rel = Path(*parsed.parts[1:])
                        _atomic_replace_file(staged_path, lib_dest / rel, allowed_root=lib_dest)
                        restored_library += 1

    return {
        'ok': True,
        'schema_version': schema_version,
        'created_at': str(manifest.get('created_at', '')),
        'restored_db': restored_db,
        'restored_memory': restored_memory,
        'restored_notebooks': restored_notebooks,
        'restored_library': restored_library,
        'skipped_library': skipped_library,
    }
