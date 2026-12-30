"""Local dictionary lookup, Wikipedia REST summary lookup, and selection AI presets.

Pure Python stdlib (zero external dependencies).
"""

import json
import os
import unicodedata
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

_EDGE_PUNCT = '.,;:!?"\'()[]{}«»—–'
_MAX_WIKI_BYTES = 256 * 1024
_MISS_LOCAL_HINT = (
    'Sin coincidencia en diccionarios locales. Podés agregar archivos .json o .tsv '
    'en ~/.local/share/lector-omarchy/dictionaries/ o usar Lux AI.'
)
_MISS_WIKI_HINT = (
    'No se encontró artículo en Wikipedia. Usá «🤖 Wiki» para que el agente redacte '
    'una ficha enciclopédica.'
)


def normalize_term(term):
    """Strip, lowercase, remove combining accents, and trim edge punctuation."""
    if not isinstance(term, str):
        return ''
    text = term.strip().strip(_EDGE_PUNCT).strip().lower()
    decomposed = unicodedata.normalize('NFKD', text)
    stripped = ''.join(ch for ch in decomposed if not unicodedata.combining(ch))
    return stripped.strip(_EDGE_PUNCT).strip()


def _default_dict_dir():
    env_dir = (os.environ.get('LECTOR_DICTIONARIES') or '').strip()
    if env_dir:
        return Path(env_dir)
    data_dir = Path(os.environ.get('LECTOR_DATA', Path.home() / '.local/share/lector-omarchy'))
    return data_dir / 'dictionaries'


def _plural_fallbacks(clean_term):
    if len(clean_term) <= 4:
        return []
    candidates = []
    if clean_term.endswith('es'):
        candidates.append(clean_term[:-2])
    if clean_term.endswith('s'):
        candidates.append(clean_term[:-1])
    return [c for c in candidates if c and c != clean_term]


def _iter_entries(path):
    """Yield (orig_term, definition) pairs from a .json or .tsv dictionary file."""
    suffix = path.suffix.lower()
    try:
        raw = path.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError):
        return
    if suffix == '.json':
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return
        if isinstance(data, dict):
            for key, value in data.items():
                if isinstance(key, str) and isinstance(value, str):
                    yield key.strip(), value.strip()
        elif isinstance(data, list):
            for item in data:
                if isinstance(item, dict):
                    orig = item.get('term')
                    defn = item.get('definition')
                    if isinstance(orig, str) and isinstance(defn, str):
                        yield orig.strip(), defn.strip()
    elif suffix == '.tsv':
        for line in raw.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith('#'):
                continue
            if '\t' not in line:
                continue
            orig, defn = line.split('\t', 1)
            orig = orig.strip()
            defn = defn.strip()
            if orig and defn:
                yield orig, defn


def define_local(term, dict_dir=None):
    """Look up a term in local .json / .tsv dictionaries."""
    clean_term = normalize_term(term)
    if not clean_term:
        return {'found': False, 'term': '', 'hint': _MISS_LOCAL_HINT}

    base_dir = Path(dict_dir) if dict_dir is not None else _default_dict_dir()
    if not base_dir.is_dir():
        return {'found': False, 'term': clean_term, 'hint': _MISS_LOCAL_HINT}

    fallbacks = set(_plural_fallbacks(clean_term))
    fallback_hit = None

    files = sorted(
        p for p in base_dir.iterdir()
        if p.is_file() and p.suffix.lower() in ('.json', '.tsv')
    )
    for path in files:
        for orig_term, definition in _iter_entries(path):
            if not definition:
                continue
            norm_key = normalize_term(orig_term)
            if norm_key == clean_term:
                return {
                    'found': True,
                    'term': orig_term,
                    'definition': definition,
                    'source': path.name,
                }
            if fallback_hit is None and norm_key in fallbacks:
                fallback_hit = {
                    'found': True,
                    'term': orig_term,
                    'definition': definition,
                    'source': path.name,
                }

    if fallback_hit is not None:
        return fallback_hit
    return {'found': False, 'term': clean_term, 'hint': _MISS_LOCAL_HINT}


def lookup_wikipedia(term, langs=('es', 'en'), timeout=6):
    """Fetch a concise Wikipedia REST summary, trying each language in order."""
    clean = (term or '').strip().strip(_EDGE_PUNCT).strip() if isinstance(term, str) else ''
    if not clean:
        return {'found': False, 'term': '', 'hint': _MISS_WIKI_HINT}

    slug = quote(clean.replace(' ', '_'), safe='')
    for lang in langs:
        url = f'https://{lang}.wikipedia.org/api/rest_v1/page/summary/{slug}'
        req = Request(url, headers={'User-Agent': 'LuxReader/1.0', 'Accept': 'application/json'})
        try:
            with urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, 'status', 200)
                if status != 200:
                    continue
                payload = resp.read(_MAX_WIKI_BYTES)
        except HTTPError as exc:
            try:
                exc.close()
            except Exception:
                pass
            continue
        except (URLError, TimeoutError, OSError):
            continue
        try:
            data = json.loads(payload.decode('utf-8'))
        except (UnicodeDecodeError, ValueError, TypeError):
            continue
        if not isinstance(data, dict):
            continue
        extract = data.get('extract')
        if not isinstance(extract, str) or not extract.strip():
            continue
        title = str(data.get('title') or clean).strip()
        content_urls = data.get('content_urls') if isinstance(data.get('content_urls'), dict) else {}
        desktop = content_urls.get('desktop') if isinstance(content_urls.get('desktop'), dict) else {}
        page_url = desktop.get('page') or f'https://{lang}.wikipedia.org/wiki/{quote(title.replace(" ", "_"))}'
        return {
            'found': True,
            'title': title,
            'lang': lang,
            'extract': extract.strip(),
            'url': page_url,
        }

    return {'found': False, 'term': clean, 'hint': _MISS_WIKI_HINT}


def build_selection_prompt(mode, selection):
    """Build a structured prompt for a selected passage given a preset mode."""
    clean_mode = (mode or '').strip().lower() if isinstance(mode, str) else ''
    clean_sel = selection.strip() if isinstance(selection, str) else ''
    if not clean_sel:
        raise ValueError('La selección está vacía.')

    if clean_mode == 'translate':
        return (
            'Traducí al español de forma concisa y natural el siguiente fragmento, '
            'respetando el contexto de la página actual y sin agregar relleno:\n\n'
            f'«{clean_sel}»'
        )
    if clean_mode == 'simple':
        return (
            'Explicá en lenguaje cotidiano, simple y sin jerga innecesaria el siguiente '
            'fragmento (incluí una analogía breve si ayuda a entenderlo):\n\n'
            f'«{clean_sel}»'
        )
    if clean_mode == 'deep':
        return (
            'Hacé un análisis profundo del siguiente fragmento: fundamentos, matices, '
            'supuestos implícitos, relación con el capítulo actual y, si resulta útil, '
            'referencias cruzadas con mis notas u otros libros mediante MCP:\n\n'
            f'«{clean_sel}»'
        )
    if clean_mode == 'wiki':
        return (
            'Redactá una ficha enciclopédica estructurada sobre el siguiente término o '
            'concepto usando exactamente estas secciones: Definición, Origen / Contexto, '
            'Puntos clave, Relación con la lectura y Véase también.\n\n'
            f'«{clean_sel}»'
        )
    raise ValueError(f'Preset inválido: {clean_mode or "(vacío)"}. Usá translate, simple, deep o wiki.')
