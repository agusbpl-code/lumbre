"""Idempotent Markdown notebook merging and bidirectional annotation sync (stdlib only).

Absorbed and unified from `biblioteca-sync/server/notebook_merge.py` into Lumbre.
Files live under `LECTOR_NOTEBOOKS` (default `<library_parent>/notebooks` or `<data>/notebooks`)
as open Markdown + YAML frontmatter compatible with Obsidian.
"""
from __future__ import annotations

import hashlib
import os
import re
import tempfile
from pathlib import Path
from typing import Any

import annotations as annotation_store

ANNOTATIONS_START_MARKER = '<!-- lumbre:annotations:start -->'
ANNOTATIONS_END_MARKER = '<!-- lumbre:annotations:end -->'

_FRONTMATTER_RE = re.compile(r'\A(---\r?\n.*?\r?\n---\r?\n?)', re.DOTALL)
_SEPARATOR_RE = re.compile(r'\r?\n---\r?\n')
_SLUG_RE = re.compile(r'[^a-zA-Z0-9_-]+')
_LEGACY_SUBHEADING_RE = re.compile(r'^(?:## (?:Página \d+|Notas generales)|_Sin anotaciones todavía\._)$')
_LEGACY_META_RE = re.compile(r'^\*`#\d+` · .+\*$')


def notebooks_root(data_dir: Path | str, library_dir: Path | str | None = None) -> Path:
    override = os.environ.get('LECTOR_NOTEBOOKS', '').strip()
    if override:
        return Path(override).expanduser().resolve()
    if library_dir is not None:
        lib = Path(library_dir).expanduser().resolve()
        if lib.name.lower() in ('libros', 'library'):
            return (lib.parent / 'notebooks').resolve()
        return (lib / 'notebooks').resolve()
    return (Path(data_dir).expanduser().resolve() / 'notebooks').resolve()


def safe_notebook_name(name: str) -> str:
    """Validate a flat `.md` notebook filename, rejecting traversal and hidden files."""
    if not isinstance(name, str):
        raise ValueError('Nombre de notebook inválido.')
    cleaned = name.strip()
    if (
        not cleaned
        or cleaned.startswith('.')
        or '/' in cleaned
        or '\\' in cleaned
        or '..' in cleaned
        or not cleaned.lower().endswith('.md')
        or len(cleaned) > 160
    ):
        raise ValueError('Nombre de notebook inválido.')
    return cleaned


def split_frontmatter(text: str) -> tuple[str, str]:
    """Split optional YAML frontmatter from the Markdown body."""
    match = _FRONTMATTER_RE.match(text or '')
    if not match:
        return '', (text or '')
    return match.group(1), (text or '')[match.end():]


def _split_entries(body: str) -> list[str]:
    chunks: list[str] = []
    for part in _SEPARATOR_RE.split(body or ''):
        stripped = part.strip()
        if stripped:
            chunks.append(stripped)
    return chunks


def _entry_key(entry: str) -> str:
    normalized = '\n'.join(line.rstrip() for line in entry.strip().splitlines())
    return hashlib.sha256(normalized.encode('utf-8')).hexdigest()


def merge_notebook_markdown(local_text: str, remote_text: str) -> str:
    """Merge remote notebook entries into local Markdown without duplicates.

    Preserves local YAML frontmatter and all local entries/edits, appending only
    entries present in `remote_text` that are not already in `local_text`.
    """
    local_fm, local_body = split_frontmatter(local_text)
    remote_fm, remote_body = split_frontmatter(remote_text)

    local_entries = _split_entries(local_body)
    remote_entries = _split_entries(remote_body)

    seen = {_entry_key(entry) for entry in local_entries}
    new_entries: list[str] = []
    for entry in remote_entries:
        key = _entry_key(entry)
        if key not in seen:
            seen.add(key)
            new_entries.append(entry)

    if not new_entries and local_text:
        return local_text

    fm = local_fm or remote_fm
    combined = local_entries + new_entries
    body = '\n\n---\n\n'.join(combined)
    if fm:
        if not fm.endswith('\n'):
            fm += '\n'
        return f'{fm}\n{body}\n' if body else fm
    return f'{body}\n' if body else ''


def list_notebooks(nb_dir: Path | str) -> list[dict[str, Any]]:
    root = Path(nb_dir)
    if not root.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for item in sorted(root.iterdir()):
        if not item.is_file() or item.is_symlink() or item.name.startswith('.'):
            continue
        if item.suffix.lower() != '.md':
            continue
        try:
            st = item.stat()
        except OSError:
            continue
        out.append({
            'name': item.name,
            'size': st.st_size,
            'mtime': int(st.st_mtime),
        })
    return out


def read_notebook(nb_dir: Path | str, name: str) -> str:
    safe_name = safe_notebook_name(name)
    root = Path(nb_dir).resolve()
    target = (root / safe_name).resolve()
    if os.path.commonpath([str(root), str(target)]) != str(root):
        raise ValueError('Acceso fuera del directorio de notebooks.')
    if not target.is_file():
        raise FileNotFoundError(f'No se encontró el notebook {safe_name}.')
    return target.read_text(encoding='utf-8')


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f'.{target.stem}-', suffix='.tmp')
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def sync_notebook_content(nb_dir: Path | str, name: str, remote_text: str) -> str:
    """Sync a single notebook Markdown file into `nb_dir`.

    Returns one of: "added", "updated", "unchanged".
    """
    safe_name = safe_notebook_name(name)
    root = Path(nb_dir)
    root.mkdir(parents=True, exist_ok=True)
    target = root / safe_name
    if not target.exists():
        _atomic_write_text(target, remote_text)
        return 'added'

    local_text = target.read_text(encoding='utf-8')
    merged = merge_notebook_markdown(local_text, remote_text)
    if merged == local_text:
        return 'unchanged'

    _atomic_write_text(target, merged)
    return 'updated'


def notebook_filename_for_title(book_title: str) -> str:
    slug = _SLUG_RE.sub('-', (book_title or 'libro').strip()).strip('-_').lower()
    slug = slug[:80] or 'libro'
    return f'{slug}.md'


def _normalize_book_title(book_title: str) -> str:
    raw_title = book_title if isinstance(book_title, str) else ''
    return re.sub(r'\s+', ' ', re.sub(r'[\x00-\x1f\x7f]+', ' ', raw_title)).strip() or 'Sin título'


def _managed_annotations_block(rendered_body: str) -> str:
    body = (rendered_body or '').strip()
    if body:
        return f'{ANNOTATIONS_START_MARKER}\n{body}\n{ANNOTATIONS_END_MARKER}'
    return f'{ANNOTATIONS_START_MARKER}\n{ANNOTATIONS_END_MARKER}'


def _is_legacy_generated_block(entry: str, normalized_title: str) -> bool:
    lines = [line.strip() for line in (entry or '').strip().splitlines() if line.strip()]
    if len(lines) < 2 or lines[0] != f'# {normalized_title}':
        return False
    if not _LEGACY_SUBHEADING_RE.match(lines[1]):
        return False
    for line in lines[2:]:
        if (
            _LEGACY_SUBHEADING_RE.match(line)
            or line.startswith('>')
            or line.startswith('**Nota:**')
            or _LEGACY_META_RE.match(line)
        ):
            continue
        return False
    return True


def _apply_managed_annotations(local_text: str, book_title: str, managed_block: str) -> str:
    """Replace only the managed annotations section, preserving all user prose outside markers."""
    start_idx = local_text.find(ANNOTATIONS_START_MARKER)
    if start_idx != -1:
        end_idx = local_text.find(ANNOTATIONS_END_MARKER, start_idx + len(ANNOTATIONS_START_MARKER))
        if end_idx != -1:
            end_after = end_idx + len(ANNOTATIONS_END_MARKER)
            return f'{local_text[:start_idx]}{managed_block}{local_text[end_after:]}'

    # Initial migration: file has no managed markers yet.
    local_fm, local_body = split_frontmatter(local_text)
    normalized_title = _normalize_book_title(book_title)
    entries = _split_entries(local_body)
    has_legacy = any(_is_legacy_generated_block(entry, normalized_title) for entry in entries)

    if has_legacy:
        kept_entries = [entry for entry in entries if not _is_legacy_generated_block(entry, normalized_title)]
        parts: list[str] = []
        if kept_entries:
            parts.append('\n\n---\n\n'.join(kept_entries))
        parts.append(managed_block)
        body = '\n\n'.join(parts)
        if local_fm:
            fm = local_fm if local_fm.endswith('\n') else f'{local_fm}\n'
            return f'{fm}\n{body}\n'
        return f'{body}\n'

    # Pure freeform notebook: preserve existing content verbatim and append managed block once.
    if not local_text:
        return f'{managed_block}\n'
    prefix = local_text.rstrip('\n')
    if not prefix:
        return f'{local_text}{managed_block}\n'
    return f'{prefix}\n\n{managed_block}\n'


def sync_annotations_to_notebook(
    nb_dir: Path | str,
    book_title: str,
    annotations_list: list[dict[str, Any]],
) -> dict[str, str]:
    """Export annotations into an idempotent marker-delimited section in `<slug>.md`."""
    filename = notebook_filename_for_title(book_title)
    safe_name = safe_notebook_name(filename)
    root = Path(nb_dir)
    root.mkdir(parents=True, exist_ok=True)
    target = root / safe_name

    rendered = annotation_store.export_markdown(book_title, annotations_list)
    rendered_fm, rendered_body = split_frontmatter(rendered)
    managed_block = _managed_annotations_block(rendered_body)

    if not target.exists():
        fm = rendered_fm if (not rendered_fm or rendered_fm.endswith('\n')) else f'{rendered_fm}\n'
        content = f'{fm}\n{managed_block}\n' if fm else f'{managed_block}\n'
        _atomic_write_text(target, content)
        return {'name': safe_name, 'status': 'added'}

    local_text = target.read_text(encoding='utf-8')
    updated_text = _apply_managed_annotations(local_text, book_title, managed_block)
    if updated_text == local_text:
        return {'name': safe_name, 'status': 'unchanged'}

    _atomic_write_text(target, updated_text)
    return {'name': safe_name, 'status': 'updated'}
