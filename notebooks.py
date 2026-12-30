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


def _yaml_quote(value: str) -> str:
    cleaned = re.sub(r'[\x00-\x1f\x7f]+', ' ', str(value or '')).strip()
    cleaned = cleaned.replace('\\', '\\\\').replace('"', '\\"')
    return f'"{cleaned}"'


def _unquote_yaml_scalar(raw: str) -> str:
    val = (raw or '').strip()
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        return re.sub(r'\\(["\\])', r'\1', val[1:-1])
    if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
        return val[1:-1].replace("''", "'")
    return val


def _parse_frontmatter_field(fm: str, field: str) -> str | None:
    if not fm:
        return None
    pattern = re.compile(rf'^{re.escape(field)}\s*:\s*(.*)$')
    lines = fm.splitlines()
    for line in lines[1:]:
        if line.strip() == '---':
            break
        match = pattern.match(line)
        if match:
            value = _unquote_yaml_scalar(match.group(1)).strip()
            return value or None
    return None


def _clean_book_id(book_id: str | None) -> str | None:
    if not isinstance(book_id, str):
        return None
    cleaned = re.sub(r'[\x00-\x1f\x7f]+', ' ', book_id).strip()
    return cleaned or None


def _stamp_frontmatter_book_id(fm: str, book_id: str | None) -> str:
    clean_id = _clean_book_id(book_id)
    if clean_id is None:
        return fm
    quoted = f'book_id: {_yaml_quote(clean_id)}'
    if not fm:
        return f'---\n{quoted}\n---\n'
    if _parse_frontmatter_field(fm, 'book_id') is not None:
        return fm
    lines = fm.splitlines()
    insert_at = 1
    for idx, line in enumerate(lines[1:], start=1):
        if line.strip() == '---':
            break
        if re.match(r'^title\s*:', line):
            insert_at = idx + 1
            break
    lines.insert(insert_at, quoted)
    return '\n'.join(lines) + '\n'


def _base_notebook_slug(book_title: str) -> str:
    slug = _SLUG_RE.sub('-', (book_title or 'libro').strip()).strip('-_').lower()
    return slug[:80] or 'libro'


def _hash_suffix(value: str, length: int = 8) -> str:
    return hashlib.sha256(value.encode('utf-8')).hexdigest()[:length]


def notebook_filename_for_title(book_title: str, book_id: str | None = None) -> str:
    slug = _base_notebook_slug(book_title)
    clean_id = _clean_book_id(book_id)
    if clean_id is not None:
        return f'{slug}-{_hash_suffix(clean_id)}.md'
    return f'{slug}.md'


def _normalize_book_title(book_title: str) -> str:
    raw_title = book_title if isinstance(book_title, str) else ''
    return re.sub(r'\s+', ' ', re.sub(r'[\x00-\x1f\x7f]+', ' ', raw_title)).strip() or 'Sin título'


def _inspect_notebook_owner(target: Path, normalized_title: str, clean_id: str | None) -> str:
    """Inspect a candidate notebook path and return one of: unused, symlink, match, conflict."""
    if target.is_symlink():
        return 'symlink'
    if not target.exists():
        return 'unused'
    if not target.is_file():
        return 'conflict'
    try:
        local_text = target.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError):
        return 'conflict'

    fm, _body = split_frontmatter(local_text)
    existing_id = _parse_frontmatter_field(fm, 'book_id')
    existing_title = _parse_frontmatter_field(fm, 'title')
    norm_existing_title = _normalize_book_title(existing_title) if existing_title else None

    if clean_id is not None and existing_id is not None:
        return 'match' if existing_id == clean_id else 'conflict'
    if norm_existing_title is not None and norm_existing_title.casefold() != normalized_title.casefold():
        return 'conflict'
    return 'match'


def resolve_notebook_filename(
    nb_dir: Path | str,
    book_title: str,
    book_id: str | None = None,
) -> str:
    """Resolve a collision-safe flat `.md` notebook filename under `nb_dir`.

    Keeps `<slug>.md` when unused, when its YAML frontmatter `book_id:` matches,
    or when migrating a legacy file without a conflicting `book_id` / normalized `title`.
    Routes conflicts deterministically to `<slug>-<sha256[:8]>.md`.
    """
    root = Path(nb_dir)
    slug = _base_notebook_slug(book_title)
    base_name = safe_notebook_name(f'{slug}.md')
    base_path = root / base_name
    if base_path.is_symlink():
        return base_name

    clean_id = _clean_book_id(book_id)
    normalized_title = _normalize_book_title(book_title)
    digest_input = clean_id if clean_id is not None else normalized_title
    full_digest = hashlib.sha256(digest_input.encode('utf-8')).hexdigest()

    first_unused_hashed: str | None = None
    for prefix_len in (8, 12, 16, 24, 32):
        max_slug = 160 - 1 - prefix_len - 3  # "-<hex>.md"
        cand_name = safe_notebook_name(f'{slug[:max_slug]}-{full_digest[:prefix_len]}.md')
        status = _inspect_notebook_owner(root / cand_name, normalized_title, clean_id)
        if status == 'match':
            return cand_name
        if status == 'unused' and first_unused_hashed is None:
            first_unused_hashed = cand_name

    base_status = _inspect_notebook_owner(base_path, normalized_title, clean_id)
    if base_status in ('unused', 'match'):
        return base_name
    if first_unused_hashed is not None:
        return first_unused_hashed
    return safe_notebook_name(f'{slug[:80]}-{full_digest[:32]}.md')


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
    book_id: str | None = None,
) -> dict[str, str]:
    """Export annotations into an idempotent marker-delimited section in a collision-safe `.md` file."""
    root = Path(nb_dir)
    root.mkdir(parents=True, exist_ok=True)
    safe_name = safe_notebook_name(resolve_notebook_filename(root, book_title, book_id=book_id))
    target = root / safe_name

    rendered = annotation_store.export_markdown(book_title, annotations_list)
    rendered_fm, rendered_body = split_frontmatter(rendered)
    managed_block = _managed_annotations_block(rendered_body)

    if not target.exists():
        fm = _stamp_frontmatter_book_id(rendered_fm, book_id)
        if fm and not fm.endswith('\n'):
            fm = f'{fm}\n'
        content = f'{fm}\n{managed_block}\n' if fm else f'{managed_block}\n'
        _atomic_write_text(target, content)
        return {'name': safe_name, 'status': 'added'}

    local_text = target.read_text(encoding='utf-8')
    updated_text = _apply_managed_annotations(local_text, book_title, managed_block)
    if updated_text == local_text:
        return {'name': safe_name, 'status': 'unchanged'}

    _atomic_write_text(target, updated_text)
    return {'name': safe_name, 'status': 'updated'}
