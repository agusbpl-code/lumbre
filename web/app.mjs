import {
  buildPageImageUrl,
  isEditableTarget,
  initial,
  transition,
  clampSpeed,
  estimateReadingMinutes,
  normalizeColor,
  getPrefetchPages,
  findPageStartPosition,
  filterAnnotationsForPage,
  normalizeAnnotationRects,
  planAgentActions,
  describeAction,
} from './flow.mjs';

const $ = id => document.getElementById(id);
const labels = {
  paused: 'En pausa', reading: 'Leyendo', question: 'Lectura interrumpida',
  listening: 'Escuchando', transcribing: 'Transcribiendo', thinking: 'Preparando respuesta',
  answering: 'Respondiendo', finished: 'Lectura finalizada',
};
const providers = { mock: 'Modo de prueba', ollama: 'Ollama (local)', chatgpt: 'ChatGPT', api: 'API de OpenAI' };
const conversationModes = ['question', 'listening', 'transcribing', 'thinking', 'answering'];

let state = initial;
let book;
let config;
let turns = [];
let answer = '';
let audio;
let audioUrl;
let recorder;
let stream;
let recordTimer;
let controller;
let pageKey;
let textView = false;
let queue = Promise.resolve();
let saveTimer;
let loadVersion = 0;
let provider = localStorage.getItem('provider') || 'mock';
if (!Object.hasOwn(providers, provider)) provider = 'mock';
let einkMode = localStorage.getItem('einkMode') === '1';
let autocrop = localStorage.getItem('autocrop') === '1';
const readingThemes = ['dark', 'sepia', 'paper'];
const readingFontSizes = ['16', '18', '20', '22', '24', '26'];
const readingLineHeights = ['1.4', '1.6', '1.85', '2.05'];
let readingTheme = localStorage.getItem('readingTheme') || 'dark';
if (!readingThemes.includes(readingTheme)) readingTheme = 'dark';
let readingFontSize = localStorage.getItem('readingFontSize') || '18';
if (!readingFontSizes.includes(readingFontSize)) readingFontSize = '18';
let readingLineHeight = localStorage.getItem('readingLineHeight') || '1.85';
if (!readingLineHeights.includes(readingLineHeight)) readingLineHeight = '1.85';

let playbackSpeed = clampSpeed(localStorage.getItem('playbackSpeed') || 1.0);
let annotations = [];
let tocItems = [];
let searchResults = [];
let selectedColor = normalizeColor(localStorage.getItem('highlightColor') || 'yellow');
let activeTab = 'notes';
let studyOpen = localStorage.getItem('studyOpen') === '1';
let searchTimer;
let searchController;
let searchVersion = 0;
let memoryController;
let memoryVersion = 0;
let lastFocusBeforeStudy = null;
const prefetchedPages = new Set();
const followCache = new Map();
let followVersion = 0;
let dragDepth = 0;
let sessionStartMs = null;
const webDeviceId = localStorage.getItem('deviceId') || 'web-browser';

async function request(path, options = {}) {
  const result = await fetch(path, options);
  if (!result.ok) {
    let text = 'La operación falló.';
    try {
      const error = await result.json();
      text = error.error || text;
    } catch { /* keep generic message */ }
    throw new Error(text);
  }
  return result;
}

const get = async (path, options) => (await request(path, options)).json();
const post = (path, data) => request(path, {
  method: 'POST',
  body: JSON.stringify(data),
  headers: { 'Content-Type': 'application/json' },
});
const del = path => request(path, { method: 'DELETE' });
const message = text => { $('error').textContent = text; $('error').hidden = !text; };

function cleanup() {
  controller?.abort();
  controller = undefined;
  if (audio) {
    audio.onended = audio.onerror = null;
    audio.pause();
    audio.removeAttribute('src');
    audio.load();
  }
  if (audioUrl) URL.revokeObjectURL(audioUrl);
  audio = audioUrl = undefined;
  clearTimeout(recordTimer);
  if (recorder?.state === 'recording') {
    recorder.onstop = null;
    recorder.stop();
  }
  stream?.getTracks().forEach(track => track.stop());
  recorder = stream = undefined;
}

function dispatch(event) {
  const old = state;
  const next = transition(old, event);
  if (old === next) return false;
  cleanup();
  state = next;
  draw();
  if (old.position !== next.position || ['pause', 'interrupt', 'ended'].includes(event.type)) {
    save(['pause', 'interrupt', 'ended'].includes(event.type));
  }
  if (next.mode === 'reading') say(book.parts[next.position].text, next.epoch);
  if (next.mode === 'answering') say(answer, next.epoch);
  return true;
}

function flushSave() {
  clearTimeout(saveTimer);
  saveTimer = undefined;
  if (!book) return;
  const data = { id: book.id, position: state.position };
  queue = queue.catch(() => {}).then(() => post('/progress', data)).catch(() => {
    message('No se pudo guardar el progreso.');
  });
}

function save(immediate = false) {
  if (!book) return;
  if (immediate) return flushSave();
  clearTimeout(saveTimer);
  saveTimer = setTimeout(flushSave, 180);
}

function setSpeed(rate, persist = true) {
  const clamped = clampSpeed(rate);
  playbackSpeed = clamped;
  if ($('speed')) $('speed').value = String(clamped);
  if (audio) audio.playbackRate = clamped;
  localStorage.setItem('playbackSpeed', String(clamped));
  if (persist) {
    post('/config', { playback_speed: clamped }).catch(() => {});
  }
  if (book) drawEta(book.parts[state.position]);
}

function fail(error, epoch) {
  if (state.epoch !== epoch) return;
  dispatch({ type: 'failed', epoch });
  message(error.message);
}

async function say(text, epoch) {
  controller = new AbortController();
  try {
    const response = await request('/speak', {
      method: 'POST',
      signal: controller.signal,
      body: JSON.stringify({
        text,
        ...(book ? { id: book.id, position: state.position } : {}),
      }),
      headers: { 'Content-Type': 'application/json' },
    });
    const wav = await response.blob();
    if (state.epoch !== epoch) return;
    audioUrl = URL.createObjectURL(wav);
    audio = new Audio(audioUrl);
    audio.playbackRate = playbackSpeed;
    audio.onended = () => dispatch({ type: 'ended', epoch });
    audio.onerror = () => fail(new Error('No se pudo reproducir la voz local.'), epoch);
    await audio.play();
  } catch (error) { fail(error, epoch); }
}

function prefetchAdjacentPages(part) {
  if (!book || book.kind !== 'pdf') return;
  const minPage = book.parts[0]?.page ?? 1;
  const maxPage = book.parts.at(-1)?.page ?? book.pages ?? 1;
  for (const target of getPrefetchPages(part.page, minPage, maxPage)) {
    const cacheKey = `${book.id}/${target}/${einkMode}/${autocrop}`;
    if (prefetchedPages.has(cacheKey)) continue;
    prefetchedPages.add(cacheKey);
    const img = new Image();
    img.decoding = 'async';
    img.src = buildPageImageUrl(book.id, target, { eink: einkMode, crop: autocrop });
  }
}

function appendRectElement(layer, rect, className, title = '') {
  const el = document.createElement('div');
  el.className = `pdf-rect ${className}`;
  el.style.left = `${(rect.x * 100).toFixed(3)}%`;
  el.style.top = `${(rect.y * 100).toFixed(3)}%`;
  el.style.width = `${(rect.w * 100).toFixed(3)}%`;
  el.style.height = `${(rect.h * 100).toFixed(3)}%`;
  if (title) el.title = title;
  layer.append(el);
}

function renderPdfOverlays(part) {
  const layer = document.querySelector('#document .pdf-overlays');
  if (!layer || !book || book.kind !== 'pdf' || textView) return;
  layer.replaceChildren();

  const pageNotes = filterAnnotationsForPage(annotations, part.page);
  for (const item of pageNotes) {
    const rects = normalizeAnnotationRects(item.rect_json ?? item.rect);
    const color = normalizeColor(item.color);
    const label = item.note ? `${item.note}\n«${item.quote || ''}»` : (item.quote || 'Resaltado');
    for (const rect of rects) {
      appendRectElement(layer, rect, `hl-${color}`, label);
    }
  }

  const fKey = `${book.id}/${state.position}`;
  const cachedFollow = followCache.get(fKey);
  if (cachedFollow && cachedFollow !== 'none') {
    for (const rect of cachedFollow) {
      appendRectElement(layer, rect, 'follow', 'Fragmento actual');
    }
  }
}

async function fetchFollowLocation(part) {
  if (!book || book.kind !== 'pdf' || textView) return;
  const fKey = `${book.id}/${state.position}`;
  if (followCache.has(fKey)) {
    renderPdfOverlays(part);
    return;
  }
  const ticket = ++followVersion;
  const currentBookId = book.id;
  const currentPos = state.position;
  try {
    const loc = await get(`/books/${currentBookId}/page/${part.page}/locate?position=${currentPos}`);
    if (loc && loc.locatable !== false) {
      followCache.set(fKey, normalizeAnnotationRects(loc));
    } else {
      followCache.set(fKey, 'none');
    }
    if (ticket === followVersion && book?.id === currentBookId && state.position === currentPos) {
      renderPdfOverlays(part);
    }
  } catch {
    followCache.set(fKey, 'none');
  }
}

function drawDocument(part) {
  const key = `${book.id}/${part.page}/${textView}/${einkMode}/${autocrop}`;
  const container = $('document');
  if (key !== pageKey) {
    pageKey = key;
    container.replaceChildren();
    container.scrollTop = 0;
    if (book.kind === 'pdf' && !textView) {
      const stage = document.createElement('div');
      stage.className = 'pdf-stage';
      const image = document.createElement('img');
      image.src = buildPageImageUrl(book.id, part.page, { eink: einkMode, crop: autocrop });
      image.alt = `Página ${part.page} del PDF`;
      image.onerror = () => { if (pageKey === key) message('No se pudo mostrar la página.'); };
      const overlays = document.createElement('div');
      overlays.className = 'pdf-overlays';
      overlays.setAttribute('aria-hidden', 'true');
      stage.append(image, overlays);
      container.append(stage);
      prefetchAdjacentPages(part);
    } else {
      const paragraph = document.createElement('p');
      for (let i = state.position; i >= 0 && book.parts[i].page === part.page; i--) {
        if (i === 0 || book.parts[i - 1].page !== part.page) {
          for (let j = i; j < book.parts.length && book.parts[j].page === part.page; j++) {
            const button = document.createElement('button');
            button.dataset.part = j;
            button.textContent = book.parts[j].text;
            button.onclick = () => dispatch({ type: 'seek', position: j });
            paragraph.append(button, ' ');
          }
          break;
        }
      }
      container.append(paragraph);
    }
  }
  if (book.kind === 'pdf' && !textView) {
    renderPdfOverlays(part);
    fetchFollowLocation(part);
  }
  container.querySelector('.active')?.classList.remove('active');
  container.querySelector(`[data-part="${state.position}"]`)?.classList.add('active');
}

function drawEta(part) {
  const etaEl = $('eta');
  if (!etaEl || !book || !part) return;
  const remaining = state.mode === 'finished' ? 0 : Math.max(0, state.size - state.position);
  const mins = estimateReadingMinutes(remaining, playbackSpeed);
  let activeChapter = '';
  let bestPage = -Infinity;
  for (const item of tocItems) {
    const itemPage = Number(item?.page);
    if (item?.page != null && Number.isFinite(itemPage) && itemPage <= part.page && itemPage >= bestPage && item.title) {
      bestPage = itemPage;
      activeChapter = String(item.title).trim();
    }
  }
  const parts = [];
  if (mins > 0) parts.push(`~${mins} min`);
  if (activeChapter) parts.push(activeChapter);
  etaEl.textContent = parts.join(' · ');
}

function draw() {
  if (!book) return;
  const part = book.parts[state.position];
  $('title').textContent = book.title;
  $('format').textContent = { demo: 'Libro de muestra', pdf: 'PDF', epub: 'EPUB' }[book.kind];
  $('view').hidden = book.kind !== 'pdf';
  $('view').textContent = textView ? 'Ver página' : 'Ver texto';
  $('page').textContent = `${part.page} / ${book.pages}`;
  drawEta(part);
  $('previous').disabled = part.page === book.parts[0].page;
  $('next').disabled = part.page === book.parts.at(-1).page;
  $('fragment').textContent = part.text;
  $('status').textContent = labels[state.mode];
  $('progress').value = state.mode === 'finished' ? 1 : state.position / state.size;
  $('play').textContent = state.mode === 'reading' ? 'Pausar' : 'Reproducir';
  $('form').hidden = !conversationModes.includes(state.mode);
  $('send').disabled = state.mode !== 'question';
  $('input').readOnly = state.mode !== 'question';
  $('mic').disabled = !config?.voice || !['question', 'listening'].includes(state.mode);
  $('mic').textContent = state.mode === 'listening' ? 'Terminar grabación' : 'Usar micrófono';
  $('provider-label').textContent = providers[provider];
  if ($('speed')) $('speed').value = String(playbackSpeed);
  drawDocument(part);
}

function drawTurns() {
  const list = $('conversation');
  list.replaceChildren();
  if (!turns.length) {
    const empty = document.createElement('p');
    empty.className = 'empty';
    empty.textContent = 'Interrumpí la lectura para preguntar sobre el pasaje.';
    list.append(empty);
  }
  for (const turn of turns) {
    const item = document.createElement('div');
    item.className = 'turn';
    const question = document.createElement('p');
    const reply = document.createElement('p');
    question.textContent = turn.question;
    reply.textContent = turn.answer;
    item.append(question, reply);
    if (turn.badges?.length) {
      const badges = document.createElement('div');
      badges.className = 'action-badges';
      for (const label of turn.badges) {
        const badge = document.createElement('span');
        badge.className = 'action-badge';
        badge.textContent = label;
        badges.append(badge);
      }
      item.append(badges);
    }
    list.append(item);
  }
  list.scrollTop = list.scrollHeight;
}

function isFocusableVisible(el) {
  if (!el || typeof el.focus !== 'function' || !el.isConnected) return false;
  if (el.hidden || el.disabled || el.closest?.('[hidden]')) return false;
  if (el === document.body || el === document.documentElement) return false;
  return true;
}

function setStudyOpen(open, { restoreFocus = false } = {}) {
  const nextOpen = Boolean(open);
  const sidebar = $('study-sidebar');
  if (nextOpen && !studyOpen) {
    const active = document.activeElement;
    if (isFocusableVisible(active) && !sidebar.contains(active)) {
      lastFocusBeforeStudy = active;
    } else {
      lastFocusBeforeStudy = null;
    }
  }
  const focusWasInside = sidebar.contains(document.activeElement);
  studyOpen = nextOpen;
  sidebar.hidden = !studyOpen;
  $('layout').classList.toggle('with-study', studyOpen);
  $('toggle-study').setAttribute('aria-expanded', String(studyOpen));
  localStorage.setItem('studyOpen', studyOpen ? '1' : '0');
  if (!studyOpen && (restoreFocus || focusWasInside)) {
    const candidates = [lastFocusBeforeStudy, $('play'), $('document')];
    for (const el of candidates) {
      if (el && el !== sidebar && !sidebar.contains(el) && isFocusableVisible(el)) {
        el.focus();
        break;
      }
    }
  }
}

function setStudyTab(tab) {
  activeTab = ['notes', 'toc', 'search', 'sync'].includes(tab) ? tab : 'notes';
  for (const name of ['notes', 'toc', 'search', 'sync']) {
    const selected = name === activeTab;
    $(`tab-${name}`).setAttribute('aria-selected', String(selected));
    $(`pane-${name}`).hidden = !selected;
  }
  if (activeTab === 'sync') refreshSyncPanel();
}

function drawRenderToggles() {
  const einkBtn = $('eink-toggle');
  const cropBtn = $('crop-toggle');
  if (einkBtn) einkBtn.setAttribute('aria-pressed', String(einkMode));
  if (cropBtn) cropBtn.setAttribute('aria-pressed', String(autocrop));
}

function applyReadingPrefs() {
  const root = document.documentElement;
  root.dataset.readingTheme = readingTheme;
  root.style.setProperty('--paper-size', `${readingFontSize}px`);
  root.style.setProperty('--paper-leading', readingLineHeight);
  if ($('reading-theme')) $('reading-theme').value = readingTheme;
  if ($('reading-font-size')) $('reading-font-size').value = readingFontSize;
  if ($('reading-line-height')) $('reading-line-height').value = readingLineHeight;
}

function setSyncStatus(text) {
  const el = $('sync-status');
  if (!el) return;
  el.textContent = text || '';
  el.hidden = !text;
}

function renderSyncItems(items, mode) {
  const list = $('memory-list');
  if (!list) return;
  list.replaceChildren();
  if (!Array.isArray(items) || !items.length) {
    const empty = document.createElement('p');
    empty.className = 'empty';
    empty.textContent = mode === 'memory'
      ? 'Sin coincidencias en memoria SSOT.'
      : 'Sin dispositivos registrados todavía.';
    list.append(empty);
    return;
  }
  for (const item of items) {
    const card = document.createElement('div');
    card.className = 'study-item';
    const head = document.createElement('div');
    head.className = 'study-item-head';
    head.textContent = mode === 'memory'
      ? `[${item.scope || 'memoria'}]`
      : `${item.name || item.device_id || 'dispositivo'} · pend: ${item.pending_queue || 0}`;
    const body = document.createElement('p');
    body.className = 'study-item-note';
    body.textContent = mode === 'memory'
      ? String(item.content || '')
      : `Última sync: ${item.last_sync || '—'}`;
    card.append(head, body);
    list.append(card);
  }
}

async function refreshSyncPanel() {
  try {
    const [devRes, statsRes] = await Promise.all([
      get('/api/devices'),
      get('/api/sync/stats'),
    ]);
    const statsEl = $('sync-stats');
    if (statsEl && statsRes) {
      const mins = Math.round((statsRes.today_seconds || 0) / 60);
      statsEl.textContent = `Racha: ${statsRes.streak_days || 0} d · Hoy: ${mins} min · Libros: ${statsRes.total_books || 0}`;
    }
    renderSyncItems(devRes && devRes.devices ? devRes.devices : [], 'devices');
  } catch (err) {
    setSyncStatus(err.message || 'No se pudo cargar el estado de sync.');
  }
}

async function sendCurrentBookToDevice(target) {
  if (!book || !book.id) return;
  try {
    const res = await request(`/api/devices/${encodeURIComponent(target)}/queue`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ book_id: book.id, title: book.title || book.id }),
    });
    if (!res.ok) throw new Error('No se pudo encolar el libro.');
    setSyncStatus(`Encolado «${book.title || book.id}» para ${target}.`);
    refreshSyncPanel();
  } catch (err) {
    setSyncStatus(err.message || 'Error al enviar.');
  }
}

async function triggerSync() {
  try {
    const res = await request('/api/sync/trigger', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: '{}',
    });
    const data = await res.json();
    setSyncStatus(data.ok ? 'Sincronización completa.' : 'Modo local (sin hub remoto configurado).');
    refreshSyncPanel();
  } catch (err) {
    setSyncStatus(err.message || 'Error al sincronizar.');
  }
}

async function searchMemory(query) {
  const token = ++memoryVersion;
  memoryController?.abort();
  memoryController = undefined;
  const q = String(query || '').trim();
  if (!q) {
    refreshSyncPanel();
    return;
  }
  const activeController = new AbortController();
  memoryController = activeController;
  try {
    const data = await get(`/api/sync/memory?q=${encodeURIComponent(q)}`, { signal: activeController.signal });
    if (token !== memoryVersion) return;
    renderSyncItems(data && data.results ? data.results : [], 'memory');
  } catch (err) {
    if (err?.name === 'AbortError' || token !== memoryVersion) return;
    setSyncStatus(err.message || 'Error buscando memoria.');
  } finally {
    if (memoryController === activeController) memoryController = undefined;
  }
}

function drawColorPicker() {
  document.querySelectorAll('.swatch').forEach(btn => {
    btn.setAttribute('aria-pressed', String(btn.dataset.color === selectedColor));
  });
}

function drawNotes() {
  const list = $('notes-list');
  list.replaceChildren();
  if (!annotations.length) {
    const empty = document.createElement('p');
    empty.className = 'empty';
    empty.textContent = 'Sin resaltados ni notas en este libro.';
    list.append(empty);
    return;
  }
  for (const item of annotations) {
    const card = document.createElement('article');
    card.className = 'study-item';

    const head = document.createElement('div');
    head.className = 'study-item-head';
    const meta = document.createElement('span');
    meta.textContent = `Pág. ${item.page ?? '—'} · Frag. ${(item.fragment_idx ?? 0) + 1}`;
    const delBtn = document.createElement('button');
    delBtn.type = 'button';
    delBtn.className = 'study-del';
    delBtn.textContent = '✕';
    delBtn.title = 'Eliminar anotación';
    delBtn.setAttribute('aria-label', 'Eliminar anotación');
    delBtn.onclick = () => deleteAnnotation(item.id);
    head.append(meta, delBtn);

    const jump = document.createElement('button');
    jump.type = 'button';
    jump.className = 'study-jump';
    jump.onclick = () => {
      if (Number.isInteger(item.fragment_idx)) dispatch({ type: 'seek', position: item.fragment_idx });
      else if (Number.isInteger(item.page)) jumpToPage(item.page);
    };
    const quote = document.createElement('p');
    quote.className = `study-item-quote color-${normalizeColor(item.color)}`;
    quote.textContent = item.quote || 'Marcador';
    jump.append(quote);

    card.append(head, jump);
    if (item.note) {
      const note = document.createElement('p');
      note.className = 'study-item-note';
      note.textContent = item.note;
      card.append(note);
    }
    list.append(card);
  }
}

function drawToc() {
  const list = $('toc-list');
  list.replaceChildren();
  if (!tocItems.length) {
    const empty = document.createElement('p');
    empty.className = 'empty';
    empty.textContent = 'Este libro no tiene índice.';
    list.append(empty);
    return;
  }
  for (const item of tocItems) {
    const btn = document.createElement('button');
    btn.type = 'button';
    const lvl = Math.max(0, Math.min(3, Number(item.level) || 0));
    btn.className = `toc-item toc-lvl-${lvl}`;
    if (item.page != null) {
      const pageSpan = document.createElement('span');
      pageSpan.className = 'toc-page';
      pageSpan.textContent = `p. ${item.page}`;
      btn.append(pageSpan);
    }
    const titleSpan = document.createElement('span');
    titleSpan.textContent = item.title || 'Sección';
    btn.append(titleSpan);
    btn.onclick = () => {
      if (item.page != null) jumpToPage(Number(item.page));
    };
    list.append(btn);
  }
}

function drawSearchResults() {
  const list = $('search-results');
  list.replaceChildren();
  const q = $('search-input').value.trim();
  if (!q) {
    const empty = document.createElement('p');
    empty.className = 'empty';
    empty.textContent = 'Escribí para buscar con Ctrl+F.';
    list.append(empty);
    return;
  }
  if (!searchResults.length) {
    const empty = document.createElement('p');
    empty.className = 'empty';
    empty.textContent = `Sin resultados para «${q}».`;
    list.append(empty);
    return;
  }
  for (const hit of searchResults) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'search-hit';
    const meta = document.createElement('small');
    const sameBook = !hit.book_id || hit.book_id === book?.id;
    meta.textContent = sameBook
      ? `Pág. ${hit.page ?? '—'} · Frag. ${(hit.fragment_idx ?? 0) + 1}`
      : `${hit.title || hit.book_id} · Pág. ${hit.page ?? '—'}`;
    const snippet = document.createElement('span');
    const rawSnippet = String(hit.snippet || hit.text || '');
    for (const part of rawSnippet.split(/(<mark>[\s\S]*?<\/mark>)/gi)) {
      if (!part) continue;
      const match = part.match(/^<mark>([\s\S]*?)<\/mark>$/i);
      if (match) {
        const mark = document.createElement('mark');
        mark.textContent = match[1];
        snippet.append(mark);
      } else {
        snippet.append(part);
      }
    }
    btn.append(meta, snippet);
    btn.onclick = async () => {
      if (hit.book_id && hit.book_id !== book?.id) {
        await load(hit.book_id);
      }
      if (Number.isInteger(hit.fragment_idx)) dispatch({ type: 'seek', position: hit.fragment_idx });
      else if (Number.isInteger(hit.page)) jumpToPage(hit.page);
    };
    list.append(btn);
  }
}

async function refreshAnnotations(bookId = book?.id) {
  if (!bookId) return;
  try {
    const res = await get(`/books/${bookId}/annotations`);
    if (book?.id !== bookId) return;
    annotations = Array.isArray(res) ? res : (res.annotations || []);
  } catch {
    annotations = [];
  }
  drawNotes();
  if (book && book.kind === 'pdf' && !textView) renderPdfOverlays(book.parts[state.position]);
}

async function refreshToc(bookId = book?.id) {
  if (!bookId) return;
  try {
    const res = await get(`/books/${bookId}/toc`);
    if (book?.id !== bookId) return;
    tocItems = Array.isArray(res) ? res : (res.toc || []);
  } catch {
    tocItems = [];
  }
  drawToc();
  if (book?.id === bookId) drawEta(book.parts[state.position]);
}

async function createAnnotation({ fragment_idx, page, quote, note, color } = {}) {
  if (!book) return null;
  const idx = Number.isInteger(fragment_idx) ? fragment_idx : state.position;
  const part = book.parts[idx] || book.parts[state.position];
  const payload = {
    fragment_idx: idx,
    page: page ?? part.page,
    quote: quote || part.text,
    note: note ?? $('note-text').value.trim(),
    color: normalizeColor(color ?? selectedColor),
  };
  try {
    const created = await (await post(`/books/${book.id}/annotations`, payload)).json();
    $('note-text').value = '';
    await refreshAnnotations(book.id);
    return created;
  } catch (error) {
    message(error.message);
    return null;
  }
}

async function deleteAnnotation(id) {
  if (!book || !id) return;
  const previous = annotations;
  annotations = annotations.filter(item => item.id !== id);
  drawNotes();
  if (book.kind === 'pdf' && !textView) renderPdfOverlays(book.parts[state.position]);
  try {
    await del(`/books/${book.id}/annotations/${encodeURIComponent(id)}`);
  } catch (error) {
    annotations = previous;
    drawNotes();
    if (book && book.kind === 'pdf' && !textView) renderPdfOverlays(book.parts[state.position]);
    message(error.message);
  }
}

async function exportAnnotationsMarkdown() {
  if (!book) return;
  try {
    const res = await request(`/books/${book.id}/annotations/export.md`);
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    const safeTitle = (book.title || book.id).toLowerCase().replace(/[^a-z0-9]+/gi, '-').replace(/^-|-$/g, '');
    a.download = `${safeTitle || 'anotaciones'}.md`;
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  } catch (error) {
    message(error.message);
  }
}

async function runSearch(query) {
  const token = ++searchVersion;
  searchController?.abort();
  searchController = undefined;
  const q = String(query || '').trim();
  if (!q) {
    searchResults = [];
    drawSearchResults();
    return;
  }
  const activeController = new AbortController();
  searchController = activeController;
  try {
    const params = new URLSearchParams({ q });
    if (book?.id) params.set('book_id', book.id);
    const res = await get(`/search?${params.toString()}`, { signal: activeController.signal });
    if (token !== searchVersion) return;
    searchResults = Array.isArray(res) ? res : (res.results || []);
  } catch (error) {
    if (error?.name === 'AbortError' || token !== searchVersion) return;
    searchResults = [];
    message(error.message);
  } finally {
    if (searchController === activeController) searchController = undefined;
  }
  if (token === searchVersion) drawSearchResults();
}

function jumpToPage(page) {
  if (!book) return false;
  const pos = findPageStartPosition(book.parts, page);
  if (pos === null) return false;
  dispatch({ type: 'seek', position: pos });
  return true;
}

async function executeActions(rawActions, createdAnnotations = []) {
  const part = book?.parts[state.position];
  const planned = planAgentActions(rawActions, {
    size: book?.parts.length ?? 0,
    position: state.position,
    page: part?.page,
  });
  const badges = [];
  const serverCreatedCount = Array.isArray(createdAnnotations) ? createdAnnotations.length : 0;

  for (const action of planned) {
    badges.push(describeAction(action));
    switch (action.type) {
      case 'open_book':
        if (action.book_id && action.book_id !== book?.id) await load(action.book_id);
        break;
      case 'go_to_page':
        jumpToPage(action.page);
        break;
      case 'go_to_fragment':
        dispatch({ type: 'seek', position: action.position });
        break;
      case 'highlight':
        if (!serverCreatedCount) await createAnnotation(action);
        break;
      case 'bookmark':
        if (!serverCreatedCount) {
          await createAnnotation({
            fragment_idx: action.fragment_idx,
            page: action.page,
            quote: book?.parts[action.fragment_idx]?.text || '',
            note: action.label,
            color: 'cyan',
          });
        }
        break;
      case 'search':
        setStudyOpen(true);
        setStudyTab('search');
        $('search-input').value = action.query;
        await runSearch(action.query);
        break;
      case 'set_speed':
        setSpeed(action.rate, false);
        break;
      case 'playback':
        if (action.command === 'play') dispatch({ type: 'play' });
        else if (action.command === 'pause') dispatch({ type: 'pause' });
        else if (action.command === 'next') move(1);
        else if (action.command === 'prev') move(-1);
        break;
      default:
        break;
    }
  }
  if (serverCreatedCount && book) await refreshAnnotations(book.id);
  return badges.filter(Boolean);
}

function flushReadingStats({ keepalive = false } = {}) {
  if (!book || sessionStartMs == null) return;
  const nowMs = Date.now();
  const duration = Math.round((nowMs - sessionStartMs) / 1000);
  const startTime = Math.floor(sessionStartMs / 1000);
  sessionStartMs = !document.hidden ? nowMs : null;
  if (duration < 1) return;
  const part = book.parts[state.position] || book.parts[0];
  const pct = book.parts.length
    ? Math.round((Math.min(state.position + 1, book.parts.length) / book.parts.length) * 10000) / 100
    : 0;
  const payload = {
    device_id: webDeviceId,
    platform: 'web',
    books: [{
      book_id: book.id,
      title: book.title || book.id,
      pages: book.pages || 0,
      current_page: part?.page || 0,
      percent_finished: pct,
      last_open: Math.floor(nowMs / 1000),
    }],
    page_events: [{
      book_id: book.id,
      title: book.title || book.id,
      page: part?.page || 0,
      start_time: startTime,
      duration,
    }],
  };
  try {
    fetch('/api/sync/stats', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      keepalive,
    }).catch(() => {});
  } catch { /* ignore stats errors */ }
}

async function importBookFile(file) {
  if (!file) return;
  message('');
  $('file').disabled = true;
  try {
    const { id } = await (await request('/import', {
      method: 'POST',
      body: file,
      headers: { 'X-Book-Name': encodeURIComponent(file.name) },
    })).json();
    await listBooks(id);
  } catch (error) { message(error.message); }
  finally { $('file').disabled = false; }
}

async function load(id) {
  const version = ++loadVersion;
  if (book) {
    flushReadingStats();
    dispatch({ type: 'pause' });
  }
  await queue;
  const result = await get('/books/' + id);
  if (version !== loadVersion) return;
  book = result;
  sessionStartMs = !document.hidden ? Date.now() : null;
  textView = false;
  annotations = [];
  tocItems = [];
  searchResults = [];
  followCache.clear();
  $('library').value = id;
  $('input').value = '';
  turns = [];
  drawTurns();
  drawNotes();
  drawToc();
  drawSearchResults();
  dispatch({ type: 'load', position: result.position, size: result.parts.length });
  localStorage.setItem('book', id);
  Promise.all([refreshAnnotations(id), refreshToc(id)]).catch(() => {});
}

async function listBooks(id) {
  const books = await get('/books');
  $('library').replaceChildren(...books.map(item => new Option(item.title, item.id)));
  await load(books.some(item => item.id === id) ? id : 'demo');
}

function toggle() {
  if (!book) return;
  message('');
  if (state.mode === 'finished') dispatch({ type: 'seek', position: 0 });
  dispatch({ type: state.mode === 'reading' ? 'pause' : 'play' });
}

function interrupt() {
  if (!book) return;
  message('');
  dispatch({ type: 'interrupt' });
  if (config?.voice) startRecording();
  else $('input').focus();
}

async function startRecording() {
  if (state.mode === 'listening') {
    recorder?.stop();
    return;
  }
  if (!dispatch({ type: 'record' })) return;
  const { epoch } = state;
  try {
    const mic = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    });
    if (epoch !== state.epoch) {
      mic.getTracks().forEach(track => track.stop());
      return;
    }
    stream = mic;
    recorder = new MediaRecorder(stream, { mimeType: 'audio/webm;codecs=opus' });
    const chunks = [];
    recorder.ondataavailable = ({ data }) => { if (data.size) chunks.push(data); };
    recorder.onerror = () => fail(new Error('Falló la grabación del micrófono.'), epoch);
    recorder.onstop = async () => {
      if (!dispatch({ type: 'transcribe', epoch })) return;
      const ticket = state.epoch;
      controller = new AbortController();
      try {
        const response = await request('/transcribe', { method: 'POST', signal: controller.signal, body: new Blob(chunks) });
        const { text } = await response.json();
        if (!dispatch({ type: 'transcribed', epoch: ticket })) return;
        if (text) $('input').value = text.slice(0, 600);
        else message('No se reconoció voz. Podés volver a grabar o escribir.');
        $('input').focus();
      } catch (error) { fail(error, ticket); }
    };
    recorder.start();
    recordTimer = setTimeout(() => { if (recorder?.state === 'recording') recorder.stop(); }, 18000);
  } catch { fail(new Error('No se pudo abrir el micrófono. Revisá el permiso o escribí la pregunta.'), epoch); }
}

$('form').onsubmit = async event => {
  event.preventDefault();
  const question = $('input').value.trim();
  if (!question || !dispatch({ type: 'ask' })) return;
  message('');
  const { epoch, position } = state;
  try {
    controller = new AbortController();
    const response = await request('/ask', {
      method: 'POST',
      signal: controller.signal,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        id: book.id,
        position,
        provider,
        question,
        history: turns.slice(-4).map(turn => ({ question: turn.question, answer: turn.answer.slice(0, 600) })),
      }),
    });
    const reply = await response.json();
    if (state.epoch !== epoch) return;
    answer = reply.answer;
    const turn = { question, answer, badges: [] };
    turns.push(turn);
    $('input').value = '';
    drawTurns();
    dispatch({ type: 'answer', epoch });
    if (Array.isArray(reply.actions) && reply.actions.length) {
      executeActions(reply.actions, reply.created_annotations).then(badges => {
        if (badges.length) {
          turn.badges = badges;
          drawTurns();
        }
      }).catch(() => {});
    }
  } catch (error) { fail(error, epoch); }
};

function move(direction) {
  if (!book) return;
  const page = book.parts[state.position].page;
  let part = state.position;
  while (part >= 0 && part < book.parts.length && book.parts[part].page === page) part += direction;
  if (part < 0 || part >= book.parts.length) return;
  while (part > 0 && book.parts[part - 1].page === book.parts[part].page) part--;
  dispatch({ type: 'seek', position: part });
}

async function refreshConfig() {
  config = await get('/config');
  if (config.playback_speed != null) {
    setSpeed(config.playback_speed, false);
  }
  const account = config.chatgpt;
  $('account').textContent = account.error || (account.connected ? account.email || 'Cuenta conectada' : 'Cuenta sin vincular.');
  $('login').hidden = !account.available || account.connected;
  $('logout').hidden = !account.connected;
  $('voice').textContent = config.voice
    ? 'Transcripción local habilitada. El navegador aplica cancelación de eco si está disponible.'
    : 'Para habilitar el micrófono, ejecutá ./setup.sh --voz y reiniciá el lector.';
  $('provider').querySelector('[value=chatgpt]').disabled = !account.connected;
  $('provider').querySelector('[value=api]').disabled = !config.openai;
  if ((provider === 'chatgpt' && !account.connected) || (provider === 'api' && !config.openai)) provider = 'mock';
  $('provider').value = provider;
  draw();
}

$('login').onclick = async event => {
  event.preventDefault();
  const tab = window.open('about:blank', '_blank');
  if (tab) tab.opener = null;
  try {
    const { url } = await (await post('/auth/start', {})).json();
    if (tab) tab.location = url;
    else location.assign(url);
    let attempts = 0;
    const poll = setInterval(async () => {
      if (++attempts > 300) return clearInterval(poll);
      try {
        await refreshConfig();
        if (config.chatgpt.connected || config.chatgpt.error) clearInterval(poll);
      } catch { clearInterval(poll); }
    }, 1800);
  } catch (error) {
    tab?.close();
    $('account').textContent = error.message;
  }
};
$('logout').onclick = async () => {
  try { await post('/auth/logout', {}); await refreshConfig(); }
  catch (error) { $('account').textContent = error.message; }
};
$('provider').onchange = event => {
  provider = event.target.value;
  localStorage.setItem('provider', provider);
  draw();
};
$('reading-theme').onchange = event => {
  const value = event.target.value;
  readingTheme = readingThemes.includes(value) ? value : 'dark';
  localStorage.setItem('readingTheme', readingTheme);
  applyReadingPrefs();
};
$('reading-font-size').onchange = event => {
  const value = event.target.value;
  readingFontSize = readingFontSizes.includes(value) ? value : '18';
  localStorage.setItem('readingFontSize', readingFontSize);
  applyReadingPrefs();
};
$('reading-line-height').onchange = event => {
  const value = event.target.value;
  readingLineHeight = readingLineHeights.includes(value) ? value : '1.85';
  localStorage.setItem('readingLineHeight', readingLineHeight);
  applyReadingPrefs();
};
$('settings').onclick = () => {
  $('preferences').showModal();
  refreshConfig().catch(error => { $('account').textContent = error.message; });
};
$('close').onclick = () => $('preferences').close();
$('view').onclick = () => { textView = !textView; draw(); };
$('previous').onclick = () => move(-1);
$('next').onclick = () => move(1);
$('play').onclick = toggle;
$('resume').onclick = toggle;
$('question').onclick = interrupt;
$('mic').onclick = startRecording;
$('speed').onchange = event => setSpeed(event.target.value, true);
$('toggle-study').onclick = () => setStudyOpen(!studyOpen);
document.querySelectorAll('.study-tabs button').forEach(btn => {
  btn.onclick = () => setStudyTab(btn.dataset.tab);
});
document.querySelectorAll('.swatch').forEach(btn => {
  btn.onclick = () => {
    selectedColor = normalizeColor(btn.dataset.color);
    localStorage.setItem('highlightColor', selectedColor);
    drawColorPicker();
  };
});
$('quick-highlight').onclick = () => createAnnotation();
$('export-md').onclick = exportAnnotationsMarkdown;
$('eink-toggle').onclick = () => {
  einkMode = !einkMode;
  localStorage.setItem('einkMode', einkMode ? '1' : '0');
  drawRenderToggles();
  draw();
};
$('crop-toggle').onclick = () => {
  autocrop = !autocrop;
  localStorage.setItem('autocrop', autocrop ? '1' : '0');
  drawRenderToggles();
  draw();
};
$('send-tablet').onclick = () => sendCurrentBookToDevice('tablet');
$('send-kindle').onclick = () => sendCurrentBookToDevice('kindle');
$('sync-now').onclick = () => triggerSync();
$('memory-form').onsubmit = event => {
  event.preventDefault();
  searchMemory($('memory-input').value);
};
$('search-form').onsubmit = event => {
  event.preventDefault();
  runSearch($('search-input').value);
};
$('search-input').oninput = () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => runSearch($('search-input').value), 160);
};
$('library').onchange = event => load(event.target.value).catch(error => message(error.message));
$('file').onchange = async event => {
  const file = event.target.files[0];
  if (!file) return;
  event.target.value = '';
  await importBookFile(file);
};

function hasDraggedFiles(event) {
  return Array.from(event.dataTransfer?.types || []).includes('Files');
}

document.body.addEventListener('dragenter', event => {
  if (!hasDraggedFiles(event)) return;
  dragDepth += 1;
  document.body.classList.add('drop-active');
});
document.body.addEventListener('dragover', event => {
  if (!hasDraggedFiles(event)) return;
  event.preventDefault();
  event.dataTransfer.dropEffect = 'copy';
  document.body.classList.add('drop-active');
});
document.body.addEventListener('dragleave', event => {
  if (!hasDraggedFiles(event)) return;
  dragDepth = Math.max(0, dragDepth - 1);
  if (dragDepth === 0) document.body.classList.remove('drop-active');
});
document.body.addEventListener('drop', async event => {
  if (!hasDraggedFiles(event)) return;
  event.preventDefault();
  dragDepth = 0;
  document.body.classList.remove('drop-active');
  const file = event.dataTransfer?.files?.[0];
  if (!file) return;
  if (!/\.(pdf|epub)$/i.test(file.name)) {
    message('Solo se admiten archivos PDF o EPUB.');
    return;
  }
  await importBookFile(file);
});

setInterval(() => {
  if (book && !document.hidden) flushReadingStats();
}, 60_000);

document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    flushReadingStats({ keepalive: true });
  } else if (book && sessionStartMs == null) {
    sessionStartMs = Date.now();
  }
});

document.addEventListener('keydown', event => {
  if ((event.ctrlKey || event.metaKey) && ['f', 'k'].includes(event.key.toLowerCase())) {
    event.preventDefault();
    setStudyOpen(true);
    setStudyTab('search');
    $('search-input').focus();
    $('search-input').select();
    return;
  }
  if (event.key === 'Escape' && studyOpen && !$('preferences').open) {
    setStudyOpen(false, { restoreFocus: true });
    return;
  }
  if (event.repeat || event.ctrlKey || event.altKey || event.metaKey || $('preferences').open ||
      isEditableTarget(event.target)) return;
  if (event.code === 'Space' && !event.target.closest('button, a')) { event.preventDefault(); toggle(); }
  if (event.code === 'KeyQ') { event.preventDefault(); interrupt(); }
  if (event.key === '/') {
    event.preventDefault();
    setStudyOpen(true);
    setStudyTab('search');
    $('search-input').focus();
    $('search-input').select();
  }
  if (event.key === 'e' || event.key === 'E') { $('eink-toggle').click(); }
  if (event.key === 'c' || event.key === 'C') { $('crop-toggle').click(); }
  if ((event.key === 'm' || event.key === 'M') && book) {
    event.preventDefault();
    const part = book.parts[state.position];
    if (part) {
      createAnnotation({
        fragment_idx: state.position,
        page: part.page,
        quote: part.text,
        note: `Marcador · Pág. ${part.page}`,
        color: 'cyan',
      });
    }
  }
  if (event.shiftKey && event.key.toLowerCase() === 'h' && book) {
    event.preventDefault();
    const part = book.parts[state.position];
    if (part) {
      createAnnotation({
        fragment_idx: state.position,
        page: part.page,
        quote: part.text,
        note: '',
        color: selectedColor || 'yellow',
      });
    }
  }
  if (event.key === 'j') { $('document').scrollBy({ top: 140, behavior: 'smooth' }); }
  if (event.key === 'k') { $('document').scrollBy({ top: -140, behavior: 'smooth' }); }
});

applyReadingPrefs();
drawRenderToggles();
setStudyOpen(studyOpen);
setStudyTab(activeTab);
drawColorPicker();
setSpeed(playbackSpeed, false);
Promise.all([listBooks(localStorage.getItem('book')), refreshConfig()]).catch(error => message(error.message));
