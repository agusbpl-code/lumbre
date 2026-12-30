export const initial = Object.freeze({ mode: 'paused', position: 0, size: 0, epoch: 0 });

export const SPEED_MIN = 0.75;
export const SPEED_MAX = 2.0;
export const SPEED_OPTIONS = Object.freeze([0.75, 1.0, 1.25, 1.5, 1.75, 2.0]);
export const ANNOTATION_COLORS = Object.freeze(['yellow', 'cyan', 'pink', 'green', 'orange']);

export function transition(state, event) {
  const { mode, size, position, epoch } = state;
  if ('epoch' in event && event.epoch !== epoch) return state;
  const enter = (mode, position = state.position) => ({ ...state, mode, position, epoch: epoch + 1 });
  switch (event.type) {
    case 'load': return { ...enter('paused', event.position), size: event.size };
    case 'play': return size ? enter('reading') : state;
    case 'pause': return enter('paused');
    case 'seek': return size ? enter('paused', Math.max(0, Math.min(size - 1, event.position))) : state;
    case 'interrupt': return size ? enter('question') : state;
    case 'record': return mode === 'question' ? enter('listening') : state;
    case 'transcribe': return mode === 'listening' ? enter('transcribing') : state;
    case 'transcribed': return mode === 'transcribing' ? enter('question') : state;
    case 'ask': return mode === 'question' ? enter('thinking') : state;
    case 'answer': return mode === 'thinking' ? enter('answering') : state;
    case 'ended':
      if (mode === 'answering') return enter('question');
      if (mode !== 'reading') return state;
      return position + 1 < size ? enter('reading', position + 1) : enter('finished');
    case 'failed':
      if (mode === 'reading') return enter('paused');
      if (['listening', 'transcribing', 'thinking', 'answering'].includes(mode)) return enter('question');
      return state;
    default: return state;
  }
}

export function clampSpeed(rate, min = SPEED_MIN, max = SPEED_MAX) {
  const n = Number(rate);
  if (!Number.isFinite(n)) return 1.0;
  return Math.round(Math.max(min, Math.min(max, n)) * 100) / 100;
}

export function estimateReadingMinutes(remainingFragments, speed = 1.0) {
  const remaining = Number(remainingFragments);
  if (!Number.isFinite(remaining) || remaining <= 0) return 0;
  const clampedSpeed = clampSpeed(speed);
  return Math.max(1, Math.round((remaining * 12) / (60 * clampedSpeed)));
}

export function normalizeColor(color) {
  const c = String(color || '').toLowerCase();
  if (c === 'amarillo' || c === 'yellow') return 'yellow';
  if (c === 'cian' || c === 'celeste' || c === 'azul' || c === 'cyan' || c === 'blue') return 'cyan';
  if (c === 'rosa' || c === 'pink' || c === 'magenta') return 'pink';
  if (c === 'verde' || c === 'green') return 'green';
  if (c === 'naranja' || c === 'orange') return 'orange';
  return 'yellow';
}

export function getPrefetchPages(currentPage, minPage = 1, maxPage = 1) {
  const page = Number(currentPage);
  const lo = Number(minPage);
  const hi = Number(maxPage);
  if (!Number.isInteger(page) || !Number.isInteger(lo) || !Number.isInteger(hi) || hi < lo) return [];
  const out = [];
  for (const candidate of [page + 1, page - 1]) {
    if (candidate >= lo && candidate <= hi && candidate !== page && !out.includes(candidate)) {
      out.push(candidate);
    }
  }
  return out;
}

export function getSpreadPages(page, totalPages, { enabled = false, viewportWidth = 0, kind = 'pdf', textView = false } = {}) {
  const total = Math.max(0, Math.floor(Number(totalPages) || 0));
  const p = total > 0 ? Math.max(1, Math.min(total, Math.floor(Number(page) || 1))) : 1;
  const active = Boolean(enabled) && Number(viewportWidth) >= 900 && kind === 'pdf' && !textView && total > 1;
  if (!active || p <= 1) {
    return { active, left: p, right: null, pages: [p] };
  }
  const left = p % 2 === 0 ? p : p - 1;
  const right = left + 1 <= total ? left + 1 : null;
  return {
    active,
    left,
    right,
    pages: right !== null ? [left, right] : [left],
  };
}

export function stepSpreadPage(page, totalPages, direction) {
  const total = Math.max(0, Math.floor(Number(totalPages) || 0));
  if (total <= 1) return total > 0 ? 1 : 0;
  const cur = Math.max(1, Math.min(total, Math.floor(Number(page) || 1)));
  const dir = Number(direction) >= 0 ? 1 : -1;
  if (dir > 0) {
    if (cur <= 1) return Math.min(total, 2);
    const spreadLeft = cur % 2 === 0 ? cur : cur - 1;
    const target = spreadLeft + 2;
    return target <= total ? target : cur;
  }
  if (cur <= 1) return 1;
  const spreadLeft = cur % 2 === 0 ? cur : cur - 1;
  return spreadLeft <= 2 ? 1 : spreadLeft - 2;
}

export function findPageStartPosition(parts, page) {
  if (!Array.isArray(parts) || !Number.isFinite(Number(page))) return null;
  const target = Number(page);
  const idx = parts.findIndex(part => Number(part?.page) === target);
  return idx >= 0 ? idx : null;
}

export function filterAnnotationsForPage(annotations, page) {
  if (!Array.isArray(annotations)) return [];
  const target = Number(page);
  return annotations.filter(item => item && Number(item.page) === target);
}

export function buildPageImageUrl(bookId, page, { eink = false, crop = false } = {}) {
  const safeId = encodeURIComponent(String(bookId || ''));
  const p = Math.max(1, Number.parseInt(page, 10) || 1);
  const params = [];
  if (eink) params.push('format=eink');
  if (crop) params.push('crop=1');
  const qs = params.length > 0 ? `?${params.join('&')}` : '';
  return `/books/${safeId}/page/${p}${qs}`;
}

export function isEditableTarget(target) {
  if (!target || typeof target !== 'object') return false;
  const tag = String(target.tagName || '').toUpperCase();
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || Boolean(target.isContentEditable);
}

function toNormalizedRect(raw) {
  if (!raw || typeof raw !== 'object') return null;
  const imgW = Number(raw.imageWidth ?? raw.image_width ?? 0);
  const imgH = Number(raw.imageHeight ?? raw.image_height ?? 0);
  const x = Number(raw.x ?? raw.left ?? raw.xMin);
  const y = Number(raw.y ?? raw.top ?? raw.yMin);
  const w = raw.width != null || raw.w != null
    ? Number(raw.width ?? raw.w)
    : (raw.xMax != null && Number.isFinite(x) ? Number(raw.xMax) - x : NaN);
  const h = raw.height != null || raw.h != null
    ? Number(raw.height ?? raw.h)
    : (raw.yMax != null && Number.isFinite(y) ? Number(raw.yMax) - y : NaN);
  if (![x, y, w, h].every(Number.isFinite) || w <= 0 || h <= 0) return null;

  let nx = x, ny = y, nw = w, nh = h;
  if (imgW > 0 && imgH > 0) {
    nx = x / imgW;
    ny = y / imgH;
    nw = w / imgW;
    nh = h / imgH;
  } else if (x > 1 || y > 1 || w > 1 || h > 1) {
    return null;
  }
  const cx = Math.max(0, Math.min(1, nx));
  const cy = Math.max(0, Math.min(1, ny));
  const cw = Math.max(0, Math.min(1 - cx, nw));
  const ch = Math.max(0, Math.min(1 - cy, nh));
  if (cw <= 0 || ch <= 0) return null;
  return { x: cx, y: cy, w: cw, h: ch };
}

export function normalizeAnnotationRects(rectInput) {
  if (!rectInput) return [];
  let parsed = rectInput;
  if (typeof rectInput === 'string') {
    try { parsed = JSON.parse(rectInput); }
    catch { return []; }
  }
  if (!parsed || typeof parsed !== 'object') return [];
  const list = Array.isArray(parsed)
    ? parsed
    : Array.isArray(parsed.rects) ? parsed.rects : [parsed];
  const rects = [];
  for (const item of list) {
    const norm = toNormalizedRect(item);
    if (norm) rects.push(norm);
  }
  return rects;
}

export function normalizeAction(raw, context = {}) {
  if (!raw || typeof raw !== 'object') return null;
  const type = String(raw.type || '').trim();
  const size = Number(context.size) || 0;
  switch (type) {
    case 'go_to_page': {
      const page = Number(raw.page);
      if (!Number.isInteger(page) || page < 1) return null;
      return { type, page };
    }
    case 'go_to_fragment': {
      const pos = Number(raw.position ?? raw.fragment_idx);
      if (!Number.isInteger(pos) || pos < 0) return null;
      const position = size > 0 ? Math.max(0, Math.min(size - 1, pos)) : pos;
      return { type, position };
    }
    case 'open_book': {
      const bookId = String(raw.book_id ?? raw.id ?? '').trim();
      if (!bookId) return null;
      return { type, book_id: bookId, title: String(raw.title || '') };
    }
    case 'highlight': {
      const posRaw = raw.fragment_idx ?? raw.position ?? context.position ?? 0;
      const pos = Number(posRaw);
      return {
        type,
        fragment_idx: Number.isInteger(pos) && pos >= 0 ? pos : 0,
        page: raw.page != null ? Number(raw.page) : (context.page ?? null),
        quote: String(raw.quote || ''),
        note: String(raw.note || ''),
        color: normalizeColor(raw.color),
      };
    }
    case 'bookmark': {
      const posRaw = raw.fragment_idx ?? raw.position ?? context.position ?? 0;
      const pos = Number(posRaw);
      return {
        type,
        fragment_idx: Number.isInteger(pos) && pos >= 0 ? pos : 0,
        page: raw.page != null ? Number(raw.page) : (context.page ?? null),
        label: String(raw.label || raw.note || 'Marcador'),
      };
    }
    case 'search': {
      const query = String(raw.query ?? raw.q ?? '').trim();
      if (!query) return null;
      return { type, query };
    }
    case 'set_speed': {
      const rate = clampSpeed(raw.rate ?? raw.speed ?? 1.0);
      return { type, rate };
    }
    case 'playback': {
      const command = String(raw.command || '').toLowerCase();
      if (!['play', 'pause', 'next', 'prev'].includes(command)) return null;
      return { type, command };
    }
    default:
      return null;
  }
}

export function planAgentActions(actions, context = {}) {
  if (!Array.isArray(actions)) return [];
  const planned = [];
  for (const action of actions) {
    const normalized = normalizeAction(action, context);
    if (normalized) planned.push(normalized);
  }
  return planned;
}

export function clamp01(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return 0;
  return Math.max(0, Math.min(1, n));
}

export function scrubberRatioToPosition(ratio, totalFragments) {
  const size = Number(totalFragments);
  if (!Number.isFinite(size) || size <= 1) return 0;
  const maxIndex = Math.floor(size) - 1;
  return Math.round(clamp01(ratio) * maxIndex);
}

export function positionToScrubberRatio(position, totalFragments, finished = false) {
  if (finished) return 1;
  const size = Number(totalFragments);
  if (!Number.isFinite(size) || size <= 1) return 0;
  const maxIndex = Math.floor(size) - 1;
  const pos = Number(position);
  if (!Number.isFinite(pos)) return 0;
  return clamp01(pos / maxIndex);
}

export function computeChapterTicks(tocItems, totalFragments, totalPages, parts = null) {
  if (!Array.isArray(tocItems) || !tocItems.length) return [];
  const size = Number(totalFragments) || (Array.isArray(parts) ? parts.length : 0);
  const pages = Number(totalPages) || 0;
  if (size <= 0 && pages <= 0) return [];

  const ticks = [];
  for (const item of tocItems) {
    if (!item || typeof item !== 'object') continue;
    const title = String(item.title || '').trim();
    if (!title) continue;
    const rawPage = item.page != null ? Number(item.page) : NaN;
    const rawFrag = item.fragment_idx != null ? Number(item.fragment_idx) : NaN;
    let ratio = null;
    let resolvedFrag = Number.isInteger(rawFrag) && rawFrag >= 0 ? rawFrag : null;

    if (resolvedFrag === null && Number.isFinite(rawPage) && Array.isArray(parts) && parts.length > 0) {
      const idx = findPageStartPosition(parts, rawPage);
      if (idx !== null) resolvedFrag = idx;
    }

    if (resolvedFrag !== null && size > 1) {
      ratio = clamp01(resolvedFrag / (size - 1));
    } else if (Number.isFinite(rawPage) && pages > 1) {
      ratio = clamp01((rawPage - 1) / (pages - 1));
    } else if (Number.isFinite(rawPage) && pages === 1) {
      ratio = 0;
    } else if (resolvedFrag !== null && size === 1) {
      ratio = 0;
    }

    if (ratio === null) continue;
    const level = Math.max(0, Math.min(3, Number(item.level) || 0));
    ticks.push({
      title,
      page: Number.isFinite(rawPage) ? rawPage : null,
      fragment_idx: resolvedFrag,
      level,
      ratio,
    });
  }

  ticks.sort((a, b) => a.ratio - b.ratio || a.level - b.level);
  const deduped = [];
  for (const tick of ticks) {
    const prev = deduped.at(-1);
    if (prev && Math.abs(prev.ratio - tick.ratio) < 0.0005 && prev.title === tick.title) {
      continue;
    }
    deduped.push(tick);
  }
  return deduped;
}

export function findChapterAtPosition(tocItems, position, page, totalFragments = 0, totalPages = 0) {
  if (!Array.isArray(tocItems) || !tocItems.length) return null;
  const posNum = position != null ? Number(position) : NaN;
  let targetPage = page != null ? Number(page) : NaN;
  if (!Number.isFinite(targetPage) && Number.isFinite(posNum) && Number(totalFragments) > 1 && Number(totalPages) > 0) {
    const ratio = clamp01(posNum / (Number(totalFragments) - 1));
    targetPage = 1 + Math.round(ratio * Math.max(0, Number(totalPages) - 1));
  }

  let bestByPage = null;
  let bestPage = -Infinity;
  let bestByFrag = null;
  let bestFrag = -Infinity;

  for (const item of tocItems) {
    if (!item || typeof item !== 'object') continue;
    const title = String(item.title || '').trim();
    if (!title) continue;
    const itemPage = item.page != null ? Number(item.page) : NaN;
    const itemFrag = item.fragment_idx != null ? Number(item.fragment_idx) : NaN;
    if (Number.isFinite(targetPage) && Number.isFinite(itemPage) && itemPage <= targetPage && itemPage >= bestPage) {
      bestPage = itemPage;
      bestByPage = { ...item, title };
    }
    if (Number.isFinite(posNum) && Number.isFinite(itemFrag) && itemFrag <= posNum && itemFrag >= bestFrag) {
      bestFrag = itemFrag;
      bestByFrag = { ...item, title };
    }
  }
  return bestByFrag || bestByPage || null;
}

export function buildDailyActivityBars(daily, days = 14) {
  const count = Math.max(1, Math.min(90, Number.parseInt(days, 10) || 14));
  const rawList = Array.isArray(daily) ? daily.filter(item => item && typeof item === 'object') : [];
  const slice = rawList.slice(-count).map(item => {
    const date = typeof item.date === 'string' ? item.date.trim() : '';
    const m = date.match(/^(\d{4})-(\d{2})-(\d{2})$/);
    const label = m ? `${m[3]}/${m[2]}` : date;
    const rawSec = Number(item.seconds);
    const seconds = Number.isFinite(rawSec) && rawSec > 0 ? Math.round(rawSec) : 0;
    const rawPages = Number(item.pages);
    const pages = Number.isFinite(rawPages) && rawPages > 0 ? Math.round(rawPages) : 0;
    return { date, label, seconds, minutes: Math.round(seconds / 60), pages };
  });

  const padCount = Math.max(0, count - slice.length);
  const padded = [];
  for (let i = 0; i < padCount; i++) {
    padded.push({ date: '', label: '', seconds: 0, minutes: 0, pages: 0 });
  }
  const combined = padded.concat(slice);
  const maxSeconds = combined.reduce((max, item) => Math.max(max, item.seconds), 0);

  return combined.map((item, idx) => {
    const ratio = maxSeconds > 0 ? clamp01(item.seconds / maxSeconds) : 0;
    return {
      ...item,
      ratio,
      heightPct: Math.round(ratio * 100),
      isToday: idx === count - 1,
    };
  });
}

export function startVisualSelection(anchor = 0) {
  const n = Number(anchor);
  const idx = Number.isFinite(n) && n >= 0 ? Math.floor(n) : 0;
  return { anchor: idx, end: idx };
}

export function extendVisualSelection(sel, delta = 0, size = 0) {
  if (!sel || typeof sel !== 'object') return null;
  const total = Number(size);
  const maxIdx = Number.isFinite(total) && total > 0 ? Math.floor(total) - 1 : 0;
  const anchorRaw = Number(sel.anchor);
  const endRaw = Number(sel.end);
  const anchor = Number.isFinite(anchorRaw) ? Math.max(0, Math.min(maxIdx, Math.floor(anchorRaw))) : 0;
  const currentEnd = Number.isFinite(endRaw) ? Math.floor(endRaw) : anchor;
  const step = Number(delta);
  const nextEnd = Number.isFinite(step) ? currentEnd + Math.trunc(step) : currentEnd;
  return { anchor, end: Math.max(0, Math.min(maxIdx, nextEnd)) };
}

export function getVisualRange(sel) {
  if (!sel || typeof sel !== 'object') return null;
  const anchorRaw = Number(sel.anchor);
  const endRaw = Number(sel.end);
  if (!Number.isFinite(anchorRaw) || !Number.isFinite(endRaw)) return null;
  const a = Math.max(0, Math.floor(anchorRaw));
  const b = Math.max(0, Math.floor(endRaw));
  return { start: Math.min(a, b), end: Math.max(a, b) };
}

export function buildMultiFragmentQuote(parts, start, end, maxChars = 4000) {
  if (!Array.isArray(parts) || parts.length === 0) {
    return { fragment_idx: 0, page: null, quote: '' };
  }
  const last = parts.length - 1;
  const rawStart = Number(start);
  const rawEnd = Number(end);
  const s = Number.isFinite(rawStart) ? Math.max(0, Math.min(last, Math.floor(rawStart))) : 0;
  const e = Number.isFinite(rawEnd) ? Math.max(0, Math.min(last, Math.floor(rawEnd))) : s;
  const lo = Math.min(s, e);
  const hi = Math.max(s, e);
  const chunks = [];
  for (let i = lo; i <= hi; i++) {
    const text = String(parts[i]?.text ?? '').trim();
    if (text) chunks.push(text);
  }
  const limit = Number.isFinite(Number(maxChars)) && Number(maxChars) > 0 ? Math.floor(Number(maxChars)) : 4000;
  const quote = chunks.join(' ').replace(/\s+/g, ' ').trim().slice(0, limit);
  const startPart = parts[lo];
  const page = startPart?.page != null ? startPart.page : null;
  return { fragment_idx: lo, page, quote };
}

export function isBookmarkAnnotation(item) {
  if (!item || typeof item !== 'object') return false;
  if (String(item.source || '').trim().toLowerCase() === 'bookmark') return true;
  return /^Marcador\b/i.test(String(item.note || '').trim());
}

export function filterNotesList(annotations, { kind = 'all', color = null } = {}) {
  if (!Array.isArray(annotations)) return [];
  const normalizedKind = ['all', 'highlights', 'notes', 'bookmarks'].includes(kind) ? kind : 'all';
  const colorRaw = color == null ? '' : String(color).trim().toLowerCase();
  const targetColor = colorRaw && colorRaw !== 'all' ? normalizeColor(colorRaw) : null;

  return annotations.filter(item => {
    if (!item || typeof item !== 'object') return false;
    if (targetColor && normalizeColor(item.color) !== targetColor) return false;
    if (normalizedKind === 'all') return true;
    const isBookmark = isBookmarkAnnotation(item);
    if (normalizedKind === 'bookmarks') return isBookmark;
    const hasNote = String(item.note || '').trim().length > 0;
    if (normalizedKind === 'notes') return !isBookmark && hasNote;
    if (normalizedKind === 'highlights') return !isBookmark && !hasNote;
    return true;
  });
}

export const JUMP_HISTORY_LIMIT = 50;

function toValidJumpPosition(pos) {
  const n = Number(pos);
  if (!Number.isFinite(n) || n < 0) return null;
  return Math.floor(n);
}

export function createJumpHistory(limit = JUMP_HISTORY_LIMIT) {
  const n = Number(limit);
  const capped = Number.isInteger(n) && n >= 1 ? n : JUMP_HISTORY_LIMIT;
  return { back: [], forward: [], limit: capped };
}

export function recordJump(history, fromPos, toPos) {
  const current = history && typeof history === 'object' ? history : createJumpHistory();
  const limit = Number.isInteger(current.limit) && current.limit >= 1 ? current.limit : JUMP_HISTORY_LIMIT;
  const from = toValidJumpPosition(fromPos);
  const to = toValidJumpPosition(toPos);
  if (from === null || to === null || from === to) return current;
  const prevBack = Array.isArray(current.back) ? current.back : [];
  const nextBack = prevBack.at(-1) === from ? prevBack : [...prevBack, from].slice(-limit);
  return { back: nextBack, forward: [], limit };
}

export function jumpBack(history, currentPos) {
  const current = history && typeof history === 'object' ? history : createJumpHistory();
  const limit = Number.isInteger(current.limit) && current.limit >= 1 ? current.limit : JUMP_HISTORY_LIMIT;
  const prevBack = Array.isArray(current.back) ? current.back : [];
  if (!prevBack.length) return { history: current, position: null };
  const target = prevBack.at(-1);
  const nextBack = prevBack.slice(0, -1);
  const prevForward = Array.isArray(current.forward) ? current.forward : [];
  const from = toValidJumpPosition(currentPos);
  const nextForward = from !== null && prevForward.at(-1) !== from
    ? [...prevForward, from].slice(-limit)
    : prevForward;
  return { history: { back: nextBack, forward: nextForward, limit }, position: target };
}

export function jumpForward(history, currentPos) {
  const current = history && typeof history === 'object' ? history : createJumpHistory();
  const limit = Number.isInteger(current.limit) && current.limit >= 1 ? current.limit : JUMP_HISTORY_LIMIT;
  const prevForward = Array.isArray(current.forward) ? current.forward : [];
  if (!prevForward.length) return { history: current, position: null };
  const target = prevForward.at(-1);
  const nextForward = prevForward.slice(0, -1);
  const prevBack = Array.isArray(current.back) ? current.back : [];
  const from = toValidJumpPosition(currentPos);
  const nextBack = from !== null && prevBack.at(-1) !== from
    ? [...prevBack, from].slice(-limit)
    : prevBack;
  return { history: { back: nextBack, forward: nextForward, limit }, position: target };
}

export function describeAction(action) {
  switch (action?.type) {
    case 'go_to_page': return `Ir a pág. ${action.page}`;
    case 'go_to_fragment': return `Ir a fragmento ${action.position + 1}`;
    case 'open_book': return `Abrir «${action.title || action.book_id}»`;
    case 'highlight': return `Resaltado (${action.color})`;
    case 'bookmark': return `Marcador guardado`;
    case 'search': return `Buscar «${action.query}»`;
    case 'set_speed': return `Velocidad ${action.rate.toFixed(2).replace(/\.00$/, '')}×`;
    case 'playback': return ({ play: 'Reproducir', pause: 'Pausar', next: 'Siguiente', prev: 'Anterior' })[action.command] || action.command;
    default: return '';
  }
}
