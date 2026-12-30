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
    'send_to_device',
    'sync_devices',
    'undo_last_action',
})
ORDINALS = {
    'primer': 0, 'primero': 0, 'primera': 0, '1er': 0, '1ro': 0, '1ra': 0,
    'segundo': 1, 'segunda': 1, '2do': 1, '2da': 1,
    'tercer': 2, 'tercero': 2, 'tercera': 2, '3er': 2, '3ro': 2, '3ra': 2,
    'cuarto': 3, 'cuarta': 3, '4to': 3, '4ta': 3,
    'quinto': 4, 'quinta': 4, '5to': 4, '5ta': 4,
    'ultimo': -1, 'ultima': -1, 'último': -1, 'última': -1,
}
DEVICE_ALIASES = {
    'tablet': 'tablet',
    'la tablet': 'tablet',
    'm740': 'tablet',
    'kindle': 'kindle',
    'el kindle': 'kindle',
    'kindle4': 'kindle',
    'kindle 4': 'kindle',
    'pc': 'pc',
    'netbook': 'netbook',
    'atom': 'netbook',
}
FILLER_WORDS = frozenset({
    'el', 'la', 'los', 'las', 'de', 'del', 'un', 'una', 'unos', 'unas',
    'pdf', 'epub', 'libro', 'documento', 'archivo', 'apunte', 'texto', 'en',
})


_RE_NORM = re.compile(r'[a-z0-9.,:]+')
_RE_TOKENS = re.compile(r'[a-z0-9]+')
_RE_COMPOUND_DELIM = re.compile(r'\s*(;|\b(?:despu[eé]s|luego|y)\b)\s*', flags=re.IGNORECASE)
_RE_COMPOUND_HINT = re.compile(r';|\b(?:despu[eé]s|luego|y)\b', flags=re.IGNORECASE)
_RE_NOTE_OPENER = re.compile(
    r'^(?:anot[aá]|agreg[aá]\s+(?:una\s+)?nota|guard[aá]\s+(?:una\s+)?nota|nota)\b',
    flags=re.IGNORECASE,
)
_RE_HIGHLIGHT_NOTE_OPENER = re.compile(
    r'^(?:subray[aá]|resalt[aá]|marc[aá])\b.*?(?:(?:con\s+)?nota\s*[:\-]|[:\-])',
    flags=re.IGNORECASE,
)
_RE_SEARCH_OPENER = re.compile(
    r'^(?:busc[aá](?:me)?|encontr[aá](?:me)?|busca(?:r)?)\s+',
    flags=re.IGNORECASE,
)


def _strip_accents(text):
    decomposed = unicodedata.normalize('NFD', (text or '').lower())
    return ''.join(c for c in decomposed if not unicodedata.combining(c))


def _norm_pair(text):
    """Single NFD pass returning (normalized_str, filtered_tokens)."""
    cleaned = _strip_accents(text)
    return (
        ' '.join(_RE_NORM.findall(cleaned)),
        [w for w in _RE_TOKENS.findall(cleaned) if w not in FILLER_WORDS],
    )


def _norm(text):
    return ' '.join(_RE_NORM.findall(_strip_accents(text)))


def _norm_tokens(text):
    return [w for w in _RE_TOKENS.findall(_strip_accents(text)) if w not in FILLER_WORDS]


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
    q_raw, q_tokens = _norm_pair(query)
    if not q_tokens and not q_raw:
        return []
    q_set = set(q_tokens)
    q_joined = ' '.join(q_tokens)

    scored = []
    for item in catalog:
        book_id = item.get('id', '')
        title = item.get('title', '')
        if not book_id or not title:
            continue
        if query == title:
            scored.append((1.0, item))
            continue
        t_raw, t_tokens = _norm_pair(title)

        score = 0.0
        if q_raw == t_raw or (q_tokens and q_tokens == t_tokens):
            score = 1.0
        else:
            t_joined = ' '.join(t_tokens)
            if q_joined and t_joined and q_joined in t_joined:
                score = 0.90 + 0.05 * (len(q_joined) / max(len(t_joined), 1))
            elif q_set and t_tokens:
                t_set = set(t_tokens)
                overlap = len(q_set & t_set) / len(q_set)
                if overlap >= 1.0:
                    score = 0.85
                else:
                    ratio = SequenceMatcher(None, q_joined, t_joined).ratio()
                    if overlap > 0:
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


def _resolve_ordinal_fragment(book, page, ordinal_word, fallback_pos):
    parts = book.get('parts', []) if book else []
    if not parts:
        return fallback_pos
    target_idx = ORDINALS.get((ordinal_word or '').lower(), 0)
    if target_idx >= 0:
        seen = 0
        last_hit = None
        for i, p in enumerate(parts):
            pg = p.get('page')
            if pg == page:
                if seen == target_idx:
                    return i
                seen += 1
                last_hit = i
            elif last_hit is not None and isinstance(pg, int) and pg > page:
                return last_hit
        return last_hit if last_hit is not None else fallback_pos
    last_hit = None
    for i in range(len(parts) - 1, -1, -1):
        if parts[i].get('page') == page:
            return i
    return fallback_pos


def _normalize_device_target(raw_target):
    cleaned = _norm(raw_target).strip()
    if cleaned in DEVICE_ALIASES:
        return DEVICE_ALIASES[cleaned]
    for alias, canonical in DEVICE_ALIASES.items():
        if alias in cleaned:
            return canonical
    slug = re.sub(r'[^a-zA-Z0-9._-]+', '-', cleaned).strip('-._')
    return slug[:48] or 'tablet'


def extract_study_intent(text, catalog=None):
    """Detect prompts asking to pull highlights/notes from a book for debate/review."""
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if re.match(r'^(?:anot[aá]|nota\s*:|agreg[aá]\s+(?:una\s+)?nota|guard[aá]\s+(?:una\s+)?nota|subray[aá]|resalt[aá])', stripped, flags=re.IGNORECASE):
        return None
    norm = _norm(stripped)
    if not any(k in norm for k in ('subrayad', 'anotacion', 'resaltad', 'debate', 'repaso')):
        return None
    if not any(k in norm for k in ('trae', 'dame', 'mostra', 'usa', 'revisa', 'arma', 'debate', 'repasa', 'pregunta')):
        return None
    m = re.search(
        r'(?:subrayados?|anotaciones?|notas?|resaltados?)\s+(?:de|del)\s+([^,;]+?)(?:\s+y\s+|\s*$)',
        stripped,
        flags=re.IGNORECASE,
    )
    book_match = None
    if m and catalog:
        query = m.group(1).strip().strip('"\'«»')
        matches = fuzzy_match_books(query, catalog)
        if matches:
            book_match = matches[0][1]
    return {'book': book_match, 'include_annotations': True, 'include_memory': True}


def _parse_single_command(text, book=None, position=0, catalog=None, toc=None, current_speed=1.0):
    """Parse a single atomic Spanish reader command."""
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

    # 0. Multi-device / undo commands
    if re.fullmatch(r'(?:deshac[eé]|deshacer)(?:\s+(?:la\s+)?[uú]ltima\s+acci[oó]n)?|revert[ií]\s+(?:la\s+)?[uú]ltima\s+acci[oó]n', raw.strip('.,!?¿¡ '), flags=re.IGNORECASE):
        return ([{'type': 'undo_last_action'}], 'Deshaciendo la última acción.')

    if re.fullmatch(r'(?:sincroniz[aá]|sincronizar)(?:\s+(?:los\s+)?(?:dispositivos|biblioteca|todo|memoria|notebooks?))?', raw.strip('.,!?¿¡ '), flags=re.IGNORECASE):
        return ([{'type': 'sync_devices'}], 'Sincronizando dispositivos y memoria.')

    send_match = re.match(
        r'^(?:mand[aá](?:le|me)?|envi[aá](?:le|me)?|pas[aá](?:le|me)?)\s+(.+?)\s+(?:a|al|hacia)\s+(?:la\s+|el\s+)?([a-zA-Z0-9._\- ]+)$',
        raw.strip('.,!?¿¡ '),
        flags=re.IGNORECASE,
    )
    if send_match:
        subject = send_match.group(1).strip().strip('"\'«»')
        target_raw = send_match.group(2).strip()
        target = _normalize_device_target(target_raw)
        if re.fullmatch(r'(?:este\s+libro|el\s+libro\s+actual|esto|el\s+pdf\s+actual|este\s+pdf|este\s+epub)', subject, flags=re.IGNORECASE):
            book_id = book.get('id', 'demo') if book else 'demo'
            title = book.get('title', 'Libro actual') if book else 'Libro actual'
            return (
                [{'type': 'send_to_device', 'book_id': book_id, 'title': title, 'target': target}],
                f'Encolando «{title}» para {target}.',
            )
        cleaned = re.sub(r'^(?:el\s+|la\s+)?(?:pdf|epub|libro|documento)\s+(?:de\s+|del\s+)?', '', subject, flags=re.IGNORECASE).strip()
        matches = fuzzy_match_books(cleaned or subject, catalog or [])
        if matches:
            chosen = matches[0][1]
            return (
                [{'type': 'send_to_device', 'book_id': chosen['id'], 'title': chosen['title'], 'target': target}],
                f'Encolando «{chosen["title"]}» para {target}.',
            )
        return [], f'No encontré ningún libro que coincida con «{cleaned or subject}».'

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

    # 3b. Go to chapter N (1-based index into toc) or matching title
    chap_match = re.fullmatch(
        r'(?:(?:and[aá]|ve|ir|salt[aá]|abr[ií]|mostr[aá](?:me)?)\s+(?:a\s+|al\s+)?)?cap[ií]tulo\s+(.+)',
        raw.strip('.,!?¿¡ '),
        flags=re.IGNORECASE,
    )
    if chap_match:
        chap_target = chap_match.group(1).strip().strip('"\'«»')
        if not toc:
            return [], 'Este libro no tiene índice de capítulos disponible.'
        num_match = re.fullmatch(r'(\d{1,4})', chap_target)
        if num_match:
            chap_num = int(num_match.group(1))
            if 1 <= chap_num <= len(toc):
                target_entry = toc[chap_num - 1]
                target_page = int(target_entry.get('page', 1) or 1)
                title = target_entry.get('title', f'página {target_page}')
                return (
                    [{'type': 'go_to_page', 'page': target_page}],
                    f'Yendo a «{title}» (página {target_page}).',
                )
            return [], f'Ese capítulo está fuera de rango (1 a {len(toc)}).'
        target_norm = _norm(chap_target)
        best_entry = None
        best_score = 0.0
        for entry in toc:
            entry_title = entry.get('title', '')
            if not entry_title:
                continue
            entry_norm = _norm(entry_title)
            if entry_norm == target_norm:
                best_entry = entry
                best_score = 1.0
                break
            if target_norm and target_norm in entry_norm:
                score = 0.9
            else:
                score = SequenceMatcher(None, target_norm, entry_norm).ratio()
            if score > best_score:
                best_score = score
                best_entry = entry
        if best_entry and best_score >= 0.6:
            target_page = int(best_entry.get('page', 1) or 1)
            title = best_entry.get('title', f'página {target_page}')
            return (
                [{'type': 'go_to_page', 'page': target_page}],
                f'Yendo a «{title}» (página {target_page}).',
            )
        return [], f'No encontré el capítulo «{chap_target}» en el índice.'

    # 4. Highlight: «Subrayá este/el segundo párrafo [en cian] [con nota: ...]»
    hl_match = re.match(
        r'^(?:subray[aá]|resalt[aá]|marc[aá])'
        r'(?:\s+(?:este\s+|el\s+|la\s+)?(?:(primer|primero|primera|1er|1ro|1ra|segundo|segunda|2do|2da|tercer|tercero|tercera|3er|3ro|3ra|cuarto|cuarta|4to|4ta|quinto|quinta|5to|5ta|[uú]ltimo|[uú]ltima)\s+)?(?:p[aá]rrafo|fragmento|frase|esto))?'
        r'(?:\s+(?:en\s+)?(amarill[oa]|cian|cyan|celeste|azul|rosa|rosad[oa]|rojo|verde|naranja))?'
        r'(?:\s+(?:con\s+)?nota\s*[:\-]\s*(.+)|\s*[:\-]\s*(.+))?$',
        raw.strip('.,!?¿¡ '),
        flags=re.IGNORECASE,
    )
    if hl_match and not re.match(r'^marc[aá]\s+(?:un\s+)?marcador', raw, flags=re.IGNORECASE):
        ordinal = hl_match.group(1)
        color = normalize_color(hl_match.group(2) or 'yellow')
        note = (hl_match.group(3) or hl_match.group(4) or '').strip()
        target_pos = _resolve_ordinal_fragment(book, current_page, ordinal, position) if ordinal else position
        target_part = _current_part(book, target_pos)
        target_quote = target_part.get('text', quote)
        target_page = int(target_part.get('page', current_page) or current_page)
        color_label = {'yellow': 'amarillo', 'cyan': 'cian', 'pink': 'rosa', 'green': 'verde', 'orange': 'naranja'}.get(color, color)
        return (
            [{
                'type': 'highlight',
                'fragment_idx': target_pos,
                'page': target_page,
                'quote': target_quote,
                'note': note,
                'color': color,
            }],
            f'Subrayado en {color_label} (página {target_page}).',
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


def _split_compound_clauses(raw, book=None, position=0, catalog=None, toc=None, current_speed=1.0):
    """Split a compound command on connectors outside quotes, preserving note/search tails."""
    quote_pairs = {'"': '"', "'": "'", '«': '»'}
    segments = []
    delims = []
    buf_start = 0
    i = 0
    n = len(raw)
    open_quote = None
    while i < n:
        ch = raw[i]
        if open_quote is not None:
            if ch == open_quote:
                open_quote = None
            i += 1
            continue
        if ch in quote_pairs:
            open_quote = quote_pairs[ch]
            i += 1
            continue
        m = _RE_COMPOUND_DELIM.match(raw, i)
        if m:
            seg = raw[buf_start:m.start()].strip()
            if seg:
                segments.append(seg)
                delims.append(m.group(0))
            buf_start = m.end()
            i = m.end()
            continue
        i += 1
    tail = raw[buf_start:].strip()
    if tail:
        segments.append(tail)
    elif delims:
        delims.pop()

    if len(segments) < 2:
        return segments

    clauses = []
    idx = 0
    while idx < len(segments):
        cur = segments[idx]
        if _RE_NOTE_OPENER.match(cur) or _RE_HIGHLIGHT_NOTE_OPENER.match(cur):
            while idx < len(delims) and delims[idx].strip() != ';':
                cur = cur + delims[idx] + segments[idx + 1]
                idx += 1
        elif _RE_SEARCH_OPENER.match(cur):
            while idx < len(delims) and delims[idx].strip() != ';':
                next_seg = segments[idx + 1]
                probe_acts, _ = _parse_single_command(
                    next_seg, book=book, position=position, catalog=catalog, toc=toc, current_speed=current_speed
                )
                if probe_acts is not None:
                    break
                cur = cur + delims[idx] + next_seg
                idx += 1
        clauses.append(cur.strip())
        idx += 1
    return clauses


def parse_local_command(text, book=None, position=0, catalog=None, toc=None, current_speed=1.0):
    """Deterministic <1ms Spanish command router supporting compound commands.

    Returns (actions, answer) when the input is an explicit reader command,
    or (None, None) when it should be treated as a normal question for the LLM.
    """
    if not isinstance(text, str):
        return None, None
    raw = text.strip()
    if not raw:
        return None, None

    # Study/debate prompts involving highlights always flow to the LLM with injected context.
    if extract_study_intent(raw, catalog) is not None:
        return None, None

    # Compound command split on explicit Spanish connectors (" y ", " después ", " luego ", "; ")
    # Run before atomic match when a connector is present so greedy commands like
    # open_book / search don't swallow subsequent clauses.
    if _RE_COMPOUND_HINT.search(raw):
        clauses = _split_compound_clauses(
            raw, book=book, position=position, catalog=catalog, toc=toc, current_speed=current_speed
        )
        if 2 <= len(clauses) <= 5:
            combined_actions = []
            answers = []
            virtual_book = book
            virtual_toc = toc
            virtual_pos = position
            virtual_speed = current_speed
            all_ok = True
            for clause in clauses:
                acts, ans = _parse_single_command(
                    clause,
                    book=virtual_book,
                    position=virtual_pos,
                    catalog=catalog,
                    toc=virtual_toc,
                    current_speed=virtual_speed,
                )
                if acts is None:
                    all_ok = False
                    break
                combined_actions.extend(acts)
                if ans:
                    answers.append(ans)
                for act in acts:
                    if act.get('type') == 'open_book':
                        virtual_pos = 0
                        virtual_book = None
                        virtual_toc = None
                    elif act.get('type') == 'go_to_page':
                        first_idx = _first_fragment_for_page(virtual_book, int(act['page']))
                        if first_idx is not None:
                            virtual_pos = first_idx
                    elif act.get('type') == 'go_to_fragment':
                        virtual_pos = int(act['position'])
                    elif act.get('type') == 'set_speed':
                        virtual_speed = float(act['rate'])
            if all_ok and combined_actions:
                return combined_actions, ' '.join(answers)

    # Atomic match (also handles titles/phrases containing non-command connectors)
    return _parse_single_command(
        raw, book=book, position=position, catalog=catalog, toc=toc, current_speed=current_speed
    )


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
        if not isinstance(kind, str) or kind not in VALID_ACTION_TYPES:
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
            if isinstance(book_id, str) and book_id in catalog_by_id:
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
        elif kind == 'send_to_device':
            target = _normalize_device_target(item.get('target', 'tablet'))
            book_id = str(item.get('book_id') or (book.get('id', '') if book else '')).strip()
            title = str(item.get('title') or (book.get('title', '') if book else book_id)).strip()[:200]
            if book_id:
                validated.append({
                    'type': 'send_to_device',
                    'book_id': book_id,
                    'title': title,
                    'target': target,
                })
        elif kind == 'sync_devices':
            validated.append({'type': 'sync_devices'})
        elif kind == 'undo_last_action':
            validated.append({'type': 'undo_last_action'})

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
