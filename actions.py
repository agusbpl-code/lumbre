"""Zero-latency local command router and validated LLM action schema for Lumbre."""
import json
import re
import unicodedata
from difflib import SequenceMatcher

ALLOWED_COLORS = {
    'yellow': 'yellow',
    'amarillo': 'yellow',
    'amarilla': 'yellow',
    'dorado': 'yellow',
    'cyan': 'cyan',
    'cian': 'cyan',
    'celeste': 'cyan',
    'azul': 'cyan',
    'blue': 'cyan',
    'pink': 'pink',
    'rosa': 'pink',
    'rosado': 'pink',
    'rosada': 'pink',
    'red': 'pink',
    'rojo': 'pink',
    'green': 'green',
    'verde': 'green',
    'orange': 'orange',
    'naranja': 'orange',
}
VALID_COLOR_VALUES = frozenset({'yellow', 'cyan', 'pink', 'green', 'orange'})
VALID_PLAYBACK = frozenset({'play', 'pause', 'next', 'prev'})
VALID_ACTION_TYPES = frozenset({
    'go_to_page',
    'go_to_fragment',
    'open_book',
    'highlight',
    'bookmark',
    'search',
    'set_speed',
    'playback',
})
FILLER_WORDS = frozenset({
    'el', 'la', 'los', 'las', 'de', 'del', 'un', 'una', 'unos', 'unas',
    'pdf', 'epub', 'libro', 'documento', 'archivo', 'apunte', 'texto', 'en',
})


def _norm(text):
    decomposed = unicodedata.normalize('NFD', (text or '').lower())
    cleaned = ''.join(c for c in decomposed if not unicodedata.combining(c))
    return ' '.join(re.findall(r'[a-z0-9.,:]+', cleaned))


def _norm_tokens(text):
    decomposed = unicodedata.normalize('NFD', (text or '').lower())
    cleaned = ''.join(c for c in decomposed if not unicodedata.combining(c))
    return [w for w in re.findall(r'[a-z0-9]+', cleaned) if w not in FILLER_WORDS]


def clamp_speed(rate):
    try:
        value = float(rate)
    except (TypeError, ValueError):
        return 1.0
    return round(max(0.5, min(2.5, value)), 2)


def normalize_color(value, default='yellow'):
    if not isinstance(value, str):
        return default
    key = _norm(value).strip()
    return ALLOWED_COLORS.get(key, default)


def fuzzy_match_books(query, catalog):
    """Return ranked list of matching book dicts from catalog for a query string."""
    if not catalog:
        return []
    q_raw = _norm(query)
    q_tokens = _norm_tokens(query)
    if not q_tokens and not q_raw:
        return []

    scored = []
    for item in catalog:
        book_id = item.get('id', '')
        title = item.get('title', '')
        if not book_id or not title:
            continue
        t_raw = _norm(title)
        t_tokens = _norm_tokens(title)
        t_set = set(t_tokens)
        q_set = set(q_tokens)

        score = 0.0
        if q_raw == t_raw or (q_tokens and q_tokens == t_tokens):
            score = 1.0
        else:
            q_joined = ' '.join(q_tokens)
            t_joined = ' '.join(t_tokens)
            if q_joined and t_joined and q_joined in t_joined:
                score = 0.90 + 0.05 * (len(q_joined) / max(len(t_joined), 1))
            elif q_set and t_set:
                overlap = len(q_set & t_set) / len(q_set)
                ratio = SequenceMatcher(None, q_joined, t_joined).ratio()
                if overlap >= 1.0:
                    score = 0.85
                elif overlap > 0:
                    score = max(0.55 * overlap + 0.35 * ratio, ratio)
                else:
                    score = ratio * 0.85
            else:
                score = SequenceMatcher(None, q_raw, t_raw).ratio() * 0.8

        if score >= 0.45:
            scored.append((score, item))

    scored.sort(key=lambda pair: (-pair[0], len(pair[1].get('title', ''))))
    return scored


def _current_part(book, position):
    parts = book.get('parts', []) if book else []
    if parts and 0 <= position < len(parts):
        return parts[position]
    return {'page': 1, 'text': ''}


def _first_fragment_for_page(book, page):
    parts = book.get('parts', []) if book else []
    for idx, part in enumerate(parts):
        if part.get('page') == page:
            return idx
    return None


def _parse_color_and_clean(text):
    color = 'yellow'
    match = re.search(
        r'\s+(?:en\s+)?(amarill[oa]|cian|cyan|celeste|azul|rosa|rosad[oa]|rojo|verde|naranja)\s*$',
        text,
        flags=re.IGNORECASE,
    )
    if match:
        color = normalize_color(match.group(1))
        text = text[:match.start()].strip()
    return color, text


def parse_local_command(text, book=None, position=0, catalog=None, toc=None, current_speed=1.0):
    """Deterministic <1ms Spanish command router.

    Returns (actions, answer) when the input is an explicit reader command,
    or (None, None) when it should be treated as a normal question for the LLM.
    """
    if not isinstance(text, str):
        return None, None
    raw = text.strip()
    if not raw:
        return None, None
    norm = _norm(raw).strip('.,!?¿¡ ')
    part = _current_part(book, position)
    current_page = int(part.get('page', 1) or 1)
    quote = part.get('text', '')
    pages_total = int(book.get('pages', 0) or 0) if book else 0

    # 1. Open book: «Abrí el PDF de ...», «Abrime ...», «Cambiá al libro ...»
    open_match = re.match(
        r'^(?:abr[ií](?:me)?|abre(?:me)?|cambi[aá]\s+(?:al?|de)\s+(?:libro|pdf|epub|documento)|mostr[aá](?:me)?\s+el\s+(?:libro|pdf|epub|documento))\s+(.+)$',
        raw,
        flags=re.IGNORECASE,
    )
    if open_match:
        target = open_match.group(1).strip().strip('"\'«»')
        # Avoid hijacking "abrí la página 12"
        page_in_open = re.fullmatch(r'(?:la\s+)?p[aá]g(?:ina)?\.?\s*(\d{1,6})', target, flags=re.IGNORECASE)
        if not page_in_open:
            cleaned = re.sub(
                r'^(?:el\s+|la\s+)?(?:pdf|epub|libro|documento|archivo|apunte)\s+(?:de\s+|del\s+|sobre\s+)?',
                '',
                target,
                flags=re.IGNORECASE,
            ).strip()
            query = cleaned or target
            matches = fuzzy_match_books(query, catalog or [])
            if not matches:
                return [], f'No encontré ningún libro que coincida con «{query}».'
            if len(matches) >= 2 and matches[0][0] < 0.99 and (matches[0][0] - matches[1][0]) < 0.12:
                titles = ', '.join(m[1]['title'] for m in matches[:4])
                return [], f'Encontré varios libros parecidos: {titles}. Decime cuál querés abrir.'
            chosen = matches[0][1]
            return (
                [{'type': 'open_book', 'book_id': chosen['id'], 'title': chosen['title']}],
                f'Abriendo «{chosen["title"]}».',
            )

    # 2. Go to page: «Andá a la página 12», «Página 12», «Ir a página 5»
    page_match = re.fullmatch(
        r'(?:(?:and[aá]|ve|ir|salt[aá]|abr[ií]|mostr[aá](?:me)?)\s+(?:a\s+)?(?:la\s+)?)?(?:p[aá]g(?:ina)?\.?|pag\.?|hoja)\s*(\d{1,6})',
        raw.strip('.,!?¿¡ '),
        flags=re.IGNORECASE,
    )
    if page_match:
        page = int(page_match.group(1))
        if pages_total and not (1 <= page <= pages_total):
            return [], f'Ese número de página está fuera de rango (1 a {pages_total}).'
        return (
            [{'type': 'go_to_page', 'page': page}],
            f'Yendo a la página {page}.',
        )

    # 3. Next / previous chapter
    if re.fullmatch(r'(?:siguiente|pr[oó]ximo)\s+cap[ií]tulo|(?:avanz[aá]|salt[aá])\s+(?:de|al\s+siguiente)\s+cap[ií]tulo', norm):
        if toc:
            next_entries = [item for item in toc if int(item.get('page', 0)) > current_page]
            if next_entries:
                target_entry = next_entries[0]
                target_page = int(target_entry['page'])
                title = target_entry.get('title', f'página {target_page}')
                return (
                    [{'type': 'go_to_page', 'page': target_page}],
                    f'Pasando a «{title}» (página {target_page}).',
                )
        next_page = current_page + 1
        if pages_total and next_page <= pages_total:
            return ([{'type': 'go_to_page', 'page': next_page}], f'Pasando a la página {next_page}.')
        return [], 'Ya estás en el último capítulo.'

    if re.fullmatch(r'(?:cap[ií]tulo\s+anterior|anterior\s+cap[ií]tulo)', norm):
        if toc:
            prev_entries = [item for item in toc if int(item.get('page', 0)) < current_page]
            if prev_entries:
                target_entry = prev_entries[-1]
                target_page = int(target_entry['page'])
                title = target_entry.get('title', f'página {target_page}')
                return (
                    [{'type': 'go_to_page', 'page': target_page}],
                    f'Volviendo a «{title}» (página {target_page}).',
                )
        prev_page = max(1, current_page - 1)
        return ([{'type': 'go_to_page', 'page': prev_page}], f'Volviendo a la página {prev_page}.')

    # 4. Highlight: «Subrayá este párrafo [en amarillo/cian/rosa]», «Resaltá esto en cian»
    hl_match = re.match(
        r'^(?:subray[aá]|resalt[aá]|marc[aá])(?:\s+(?:este\s+p[aá]rrafo|este\s+fragmento|esto|esta\s+frase|el\s+p[aá]rrafo|el\s+fragmento))?(?:\s+(?:en\s+)?(amarill[oa]|cian|cyan|celeste|azul|rosa|rosad[oa]|rojo|verde|naranja))?(?:\s*[:\-]\s*(.+))?$',
        raw.strip('.,!?¿¡ '),
        flags=re.IGNORECASE,
    )
    if hl_match and not re.match(r'^marc[aá]\s+(?:un\s+)?marcador', raw, flags=re.IGNORECASE):
        color = normalize_color(hl_match.group(1) or 'yellow')
        note = (hl_match.group(2) or '').strip()
        color_label = {'yellow': 'amarillo', 'cyan': 'cian', 'pink': 'rosa', 'green': 'verde', 'orange': 'naranja'}.get(color, color)
        return (
            [{
                'type': 'highlight',
                'fragment_idx': position,
                'page': current_page,
                'quote': quote,
                'note': note,
                'color': color,
            }],
            f'Subrayado en {color_label} (página {current_page}).',
        )

    # 5. Note: «Anotá: ...», «Nota: ...», «Agregá una nota: ...»
    note_match = re.match(
        r'^(?:anot[aá]|agreg[aá]\s+(?:una\s+)?nota|guard[aá]\s+(?:una\s+)?nota|nota)\s*[:\-]?\s+(.+)$',
        raw,
        flags=re.IGNORECASE,
    )
    if note_match:
        note_text = note_match.group(1).strip()
        color, note_text = _parse_color_and_clean(note_text)
        return (
            [{
                'type': 'highlight',
                'fragment_idx': position,
                'page': current_page,
                'quote': quote,
                'note': note_text,
                'color': color,
            }],
            f'Nota guardada en la página {current_page}.',
        )

    # 6. Bookmark: «Guardá marcador [etiqueta]», «Marcador: ...», «Poné un marcador»
    bm_match = re.match(
        r'^(?:guard[aá]|pon[eé]|agreg[aá]|marc[aá])?\s*(?:un\s+)?marcador(?:\s*[:\-]\s*|\s+)?(.*)$',
        raw.strip('.,!?¿¡ '),
        flags=re.IGNORECASE,
    )
    if bm_match and ('marcador' in norm):
        label = (bm_match.group(1) or '').strip() or f'Página {current_page}'
        return (
            [{
                'type': 'bookmark',
                'fragment_idx': position,
                'page': current_page,
                'label': label,
            }],
            f'Marcador guardado en la página {current_page}.',
        )

    # 7. Search: «Buscá ...», «Buscar ...»
    search_match = re.match(
        r'^(?:busc[aá](?:me)?|encontr[aá](?:me)?|busca(?:r)?)\s+(.+)$',
        raw.strip('.,!?¿¡ '),
        flags=re.IGNORECASE,
    )
    if search_match:
        query = search_match.group(1).strip().strip('"\'«»')
        if query:
            return (
                [{'type': 'search', 'query': query}],
                f'Buscando «{query}» en el documento.',
            )

    # 8. Speed: «Velocidad 1.5», «Poné la velocidad en 1,25», «Más rápido», «Más lento», «Velocidad normal»
    speed_match = re.fullmatch(
        r'(?:(?:pon[eé]|cambi[aá]|ajust[aá])\s+)?(?:la\s+)?velocidad(?:\s+(?:a|en))?\s*(\d+(?:[.,]\d+)?)\s*(?:x|×)?',
        raw.strip('.,!?¿¡ '),
        flags=re.IGNORECASE,
    )
    if speed_match:
        rate = clamp_speed(speed_match.group(1).replace(',', '.'))
        return (
            [{'type': 'set_speed', 'rate': rate}],
            f'Velocidad ajustada a {rate:g}×.',
        )
    if re.fullmatch(r'(?:velocidad\s+normal|velocidad\s+por\s+defecto)', norm):
        return ([{'type': 'set_speed', 'rate': 1.0}], 'Velocidad ajustada a 1×.')
    if re.fullmatch(r'(?:m[aá]s\s+r[aá]pido|aceler[aá]|sub[ií]\s+la\s+velocidad)', norm):
        rate = clamp_speed(float(current_speed) + 0.25)
        return ([{'type': 'set_speed', 'rate': rate}], f'Velocidad ajustada a {rate:g}×.')
    if re.fullmatch(r'(?:m[aá]s\s+lento|desaceler[aá]|baj[aá]\s+la\s+velocidad)', norm):
        rate = clamp_speed(float(current_speed) - 0.25)
        return ([{'type': 'set_speed', 'rate': rate}], f'Velocidad ajustada a {rate:g}×.')

    # 9. Playback: «Pausá», «Reproducí», «Siguiente», «Anterior»
    if re.fullmatch(r'(?:paus[aá]|pausa|par[aá]|deten[eé]|stop|silencio)', norm):
        return ([{'type': 'playback', 'command': 'pause'}], 'Lectura en pausa.')
    if re.fullmatch(r'(?:reproduc[ií]|reproduce|play|continu[aá]|segu[ií]|reanud[aá]|retom[aá])(?:\s+(?:la\s+)?lectura)?', norm):
        return ([{'type': 'playback', 'command': 'play'}], 'Reanudando lectura.')
    if re.fullmatch(r'(?:siguiente|pr[oó]ximo|avanz[aá])(?:\s+(?:fragmento|p[aá]rrafo|frase))?', norm):
        return ([{'type': 'playback', 'command': 'next'}], 'Avanzando al siguiente fragmento.')
    if re.fullmatch(r'(?:anterior|volv[eé]|atr[aá]s|retroced[eé])(?:\s+(?:fragmento|p[aá]rrafo|frase))?', norm):
        return ([{'type': 'playback', 'command': 'prev'}], 'Volviendo al fragmento anterior.')

    return None, None


def validate_actions(raw_actions, book=None, position=0, catalog=None):
    """Sanitize and validate a list of action dicts returned by an LLM or router."""
    if not isinstance(raw_actions, list):
        return []
    parts = book.get('parts', []) if book else []
    pages_total = int(book.get('pages', 0) or 0) if book else 0
    catalog_by_id = {b['id']: b for b in (catalog or []) if isinstance(b, dict) and 'id' in b}
    part = _current_part(book, position)
    validated = []

    for item in raw_actions:
        if not isinstance(item, dict):
            continue
        kind = item.get('type')
        if kind not in VALID_ACTION_TYPES:
            continue
        if kind == 'go_to_page':
            try:
                page = int(item.get('page'))
            except (TypeError, ValueError):
                continue
            if page < 1 or (pages_total and page > pages_total):
                continue
            validated.append({'type': 'go_to_page', 'page': page})
        elif kind == 'go_to_fragment':
            try:
                pos = int(item.get('position'))
            except (TypeError, ValueError):
                continue
            if pos < 0 or (parts and pos >= len(parts)):
                continue
            validated.append({'type': 'go_to_fragment', 'position': pos})
        elif kind == 'open_book':
            book_id = item.get('book_id', '')
            title = item.get('title', '')
            if book_id in catalog_by_id:
                validated.append({
                    'type': 'open_book',
                    'book_id': book_id,
                    'title': catalog_by_id[book_id]['title'],
                })
            elif isinstance(title, str) and title.strip() and catalog:
                matches = fuzzy_match_books(title, catalog)
                if matches:
                    chosen = matches[0][1]
                    validated.append({
                        'type': 'open_book',
                        'book_id': chosen['id'],
                        'title': chosen['title'],
                    })
        elif kind == 'highlight':
            try:
                frag_idx = int(item.get('fragment_idx', position))
            except (TypeError, ValueError):
                frag_idx = position
            if parts and not (0 <= frag_idx < len(parts)):
                frag_idx = position
            frag_part = parts[frag_idx] if parts and 0 <= frag_idx < len(parts) else part
            try:
                page = int(item.get('page', frag_part.get('page', 1)))
            except (TypeError, ValueError):
                page = int(frag_part.get('page', 1) or 1)
            quote = item.get('quote')
            if not isinstance(quote, str) or not quote.strip():
                quote = frag_part.get('text', '')
            note = item.get('note', '')
            note = note.strip()[:2000] if isinstance(note, str) else ''
            color = normalize_color(item.get('color', 'yellow'))
            validated.append({
                'type': 'highlight',
                'fragment_idx': frag_idx,
                'page': page,
                'quote': quote[:2000],
                'note': note,
                'color': color,
            })
        elif kind == 'bookmark':
            try:
                frag_idx = int(item.get('fragment_idx', position))
            except (TypeError, ValueError):
                frag_idx = position
            if parts and not (0 <= frag_idx < len(parts)):
                frag_idx = position
            frag_part = parts[frag_idx] if parts and 0 <= frag_idx < len(parts) else part
            try:
                page = int(item.get('page', frag_part.get('page', 1)))
            except (TypeError, ValueError):
                page = int(frag_part.get('page', 1) or 1)
            label = item.get('label', '')
            label = label.strip()[:200] if isinstance(label, str) and label.strip() else f'Página {page}'
            validated.append({
                'type': 'bookmark',
                'fragment_idx': frag_idx,
                'page': page,
                'label': label,
            })
        elif kind == 'search':
            query = item.get('query', '')
            if isinstance(query, str) and query.strip():
                validated.append({'type': 'search', 'query': query.strip()[:200]})
        elif kind == 'set_speed':
            validated.append({'type': 'set_speed', 'rate': clamp_speed(item.get('rate', 1.0))})
        elif kind == 'playback':
            cmd = item.get('command')
            if isinstance(cmd, str) and cmd.lower() in VALID_PLAYBACK:
                validated.append({'type': 'playback', 'command': cmd.lower()})

    return validated


def extract_llm_response(raw_text, book=None, position=0, catalog=None):
    """Parse LLM output into (answer_str, validated_actions_list).

    If the model returned structured JSON `{"answer": ..., "actions": [...]}`,
    extract both. Otherwise fall back gracefully to `(raw_text, [])`.
    """
    if not isinstance(raw_text, str):
        return '', []
    stripped = raw_text.strip()
    candidate = stripped
    fenced = re.fullmatch(r'```(?:json)?\s*(\{.*\})\s*```', stripped, flags=re.DOTALL | re.IGNORECASE)
    if fenced:
        candidate = fenced.group(1)
    if candidate.startswith('{') and candidate.endswith('}'):
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict) and isinstance(parsed.get('answer'), str):
                actions = validate_actions(parsed.get('actions', []), book=book, position=position, catalog=catalog)
                return parsed['answer'].strip()[:4000], actions
        except json.JSONDecodeError:
            pass
    return stripped[:4000], []
