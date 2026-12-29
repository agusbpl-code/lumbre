import {
  buildPageImageUrl,
  isEditableTarget,
  initial,
  transition,
  clampSpeed,
  SPEED_OPTIONS,
  ANNOTATION_COLORS,
  estimateReadingMinutes,
  normalizeColor,
  getPrefetchPages,
  getSpreadPages,
  stepSpreadPage,
  findPageStartPosition,
  filterAnnotationsForPage,
  normalizeAnnotationRects,
  planAgentActions,
  describeAction,
  scrubberRatioToPosition,
  positionToScrubberRatio,
  computeChapterTicks,
  findChapterAtPosition,
  buildDailyActivityBars,
  startVisualSelection,
  extendVisualSelection,
  getVisualRange,
  buildMultiFragmentQuote,
  isBookmarkAnnotation,
  filterNotesList,
  createJumpHistory,
  recordJump,
  jumpBack,
  jumpForward,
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
let spreadMode = localStorage.getItem('spreadMode') === '1';
let lastViewportWide = window.innerWidth >= 900;
let resizeTimer;
const readingThemes = ['dark', 'sepia', 'paper'];
const readingFontSizes = ['16', '18', '20', '22', '24', '26'];
const readingLineHeights = ['1.4', '1.6', '1.85', '2.05'];
const readingFontFamilies = {
  serif: 'Georgia, serif',
  sans: 'system-ui, -apple-system, sans-serif',
  mono: 'ui-monospace, SFMono-Regular, Menlo, monospace',
};
const readingWidths = ['54ch', '64ch', '78ch'];
const readingAligns = ['left', 'justify'];
const dailyGoalOptions = [10, 15, 30, 45, 60];
const colorLabels = {
  yellow: 'Amarillo',
  cyan: 'Cian',
  pink: 'Rosa',
  green: 'Verde',
  orange: 'Naranja',
};
let readingTheme = localStorage.getItem('readingTheme') || 'dark';
if (!readingThemes.includes(readingTheme)) readingTheme = 'dark';
let readingFontSize = localStorage.getItem('readingFontSize') || '18';
if (!readingFontSizes.includes(readingFontSize)) readingFontSize = '18';
let readingLineHeight = localStorage.getItem('readingLineHeight') || '1.85';
if (!readingLineHeights.includes(readingLineHeight)) readingLineHeight = '1.85';
let readingFontFamily = localStorage.getItem('readingFontFamily') || 'serif';
if (!Object.hasOwn(readingFontFamilies, readingFontFamily)) readingFontFamily = 'serif';
let readingWidth = localStorage.getItem('readingWidth') || '64ch';
if (!readingWidths.includes(readingWidth)) readingWidth = '64ch';
let readingAlign = localStorage.getItem('readingAlign') || 'left';
if (!readingAligns.includes(readingAlign)) readingAlign = 'left';
let dailyGoalMinutes = Number.parseInt(localStorage.getItem('dailyGoalMinutes') || '15', 10);
if (!dailyGoalOptions.includes(dailyGoalMinutes)) dailyGoalMinutes = 15;
let lastStatsRes = null;
let editingAnnotationId = null;
let typoPopoverOpen = false;
let lastFocusBeforeGoto = null;
let lastFocusBeforeRestoreConfirm = null;
let resolveRestoreConfirm = null;
let pendingRestoreDecision = false;
let backupBusy = false;
const MAX_BACKUP_BYTES = 256 * 1024 * 1024;

let playbackSpeed = clampSpeed(localStorage.getItem('playbackSpeed') || 1.0);
let annotations = [];
let notesFilterKind = 'all';
let notesFilterColor = null;
let jumpHistory = createJumpHistory();
let tocItems = [];
let searchResults = [];
let searchScope = 'book';
let catalogBooks = [];
let selectedColor = normalizeColor(localStorage.getItem('highlightColor') || 'yellow');
let activeTab = 'notes';
let studyOpen = localStorage.getItem('studyOpen') === '1';
let searchTimer;
let searchController;
let searchVersion = 0;
let memoryController;
let memoryVersion = 0;
let lastFocusBeforeStudy = null;
let lastFocusBeforeLibrary = null;
let scrubberDragging = false;
let scrubberDragPos = null;
let scrubberTicks = [];
let visualSelection = null;
const prefetchedPages = new Set();
const followCache = new Map();
const FOLLOW_CACHE_MAX = 512;
let followVersion = 0;

function setFollowCache(key, value) {
  if (followCache.has(key)) followCache.delete(key);
  followCache.set(key, value);
  while (followCache.size > FOLLOW_CACHE_MAX) {
    const oldest = followCache.keys().next().value;
    followCache.delete(oldest);
  }
}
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
const patch = (path, data) => request(path, {
  method: 'PATCH',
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

function currentSpread(page) {
  if (!book) return { active: false, left: 1, right: null, pages: [1] };
  const totalPages = Math.max(Number(book.pages) || 0, book.parts?.at(-1)?.page || 0);
  return getSpreadPages(page, totalPages, {
    enabled: spreadMode,
    viewportWidth: window.innerWidth,
    kind: book.kind,
    textView,
  });
}

function prefetchAdjacentPages(part, spread = currentSpread(part.page)) {
  if (!book || book.kind !== 'pdf') return;
  const minPage = book.parts[0]?.page ?? 1;
  const maxPage = Math.max(book.parts.at(-1)?.page ?? 1, Number(book.pages) || 0);
  let targets;
  if (spread.active) {
    const visible = new Set(spread.pages);
    const baseLeft = spread.left;
    const baseRight = spread.right ?? spread.left;
    targets = [];
    for (const candidate of [baseRight + 1, baseRight + 2, baseLeft - 1, baseLeft - 2]) {
      if (candidate >= minPage && candidate <= maxPage && !visible.has(candidate) && !targets.includes(candidate)) {
        targets.push(candidate);
      }
    }
  } else {
    targets = getPrefetchPages(part.page, minPage, maxPage);
  }
  for (const target of targets) {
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
  if (!book || book.kind !== 'pdf' || textView) return;
  const layers = document.querySelectorAll('#document .pdf-overlays');
  if (!layers.length) return;

  const fKey = `${book.id}/${state.position}`;
  const cachedFollow = followCache.get(fKey);

  for (const layer of layers) {
    layer.replaceChildren();
    const layerPage = Number.parseInt(layer.dataset.page || '', 10) || part.page;
    const pageNotes = filterAnnotationsForPage(annotations, layerPage);
    for (const item of pageNotes) {
      const rects = normalizeAnnotationRects(item.rect_json ?? item.rect);
      const color = normalizeColor(item.color);
      const label = item.note ? `${item.note}\n«${item.quote || ''}»` : (item.quote || 'Resaltado');
      for (const rect of rects) {
        appendRectElement(layer, rect, `hl-${color}`, label);
      }
    }

    if (layerPage === part.page && cachedFollow && cachedFollow !== 'none') {
      for (const rect of cachedFollow) {
        appendRectElement(layer, rect, 'follow', 'Fragmento actual');
      }
    }
  }
}

async function fetchFollowLocation(part) {
  if (!book || book.kind !== 'pdf' || textView) return;
  const fKey = `${book.id}/${state.position}`;
  if (followCache.has(fKey)) {
    setFollowCache(fKey, followCache.get(fKey));
    renderPdfOverlays(part);
    return;
  }
  const ticket = ++followVersion;
  const currentBookId = book.id;
  const currentPos = state.position;
  try {
    const loc = await get(`/books/${currentBookId}/page/${part.page}/locate?position=${currentPos}`);
    if (book?.id !== currentBookId) return;
    if (loc && loc.locatable !== false) {
      setFollowCache(fKey, normalizeAnnotationRects(loc));
    } else {
      setFollowCache(fKey, 'none');
    }
    if (ticket === followVersion && book?.id === currentBookId && state.position === currentPos) {
      renderPdfOverlays(part);
    }
  } catch {
    if (book?.id === currentBookId) setFollowCache(fKey, 'none');
  }
}

function drawVisualSelection() {
  const pill = $('visual-mode-pill');
  const container = $('document');
  if (container) {
    container.querySelectorAll('.visual-selected').forEach(el => el.classList.remove('visual-selected'));
  }
  const range = visualSelection ? getVisualRange(visualSelection) : null;
  if (!range || !book) {
    if (pill) {
      pill.textContent = '';
      pill.hidden = true;
    }
    return;
  }
  if (pill) {
    pill.textContent = `Visual: #${range.start + 1}–#${range.end + 1} · Y guardar · Esc cancelar`;
    pill.hidden = false;
  }
  if (container) {
    for (let i = range.start; i <= range.end; i++) {
      container.querySelector(`[data-part="${i}"]`)?.classList.add('visual-selected');
    }
  }
}

function exitVisualMode() {
  if (!visualSelection) return;
  visualSelection = null;
  drawVisualSelection();
}

function buildPdfStage(pageNum, key) {
  const stage = document.createElement('div');
  stage.className = 'pdf-stage';
  stage.dataset.page = String(pageNum);
  const image = document.createElement('img');
  image.src = buildPageImageUrl(book.id, pageNum, { eink: einkMode, crop: autocrop });
  image.alt = `Página ${pageNum} del PDF`;
  image.onerror = () => { if (pageKey === key) message('No se pudo mostrar la página.'); };
  const overlays = document.createElement('div');
  overlays.className = 'pdf-overlays';
  overlays.dataset.page = String(pageNum);
  overlays.setAttribute('aria-hidden', 'true');
  stage.append(image, overlays);
  return stage;
}

function drawDocument(part, spread = currentSpread(part.page)) {
  const isDual = spread.active && spread.right !== null;
  const spreadKey = isDual ? `${spread.left}-${spread.right}` : `${part.page}`;
  const key = `${book.id}/${spreadKey}/${textView}/${einkMode}/${autocrop}/${isDual}`;
  const container = $('document');
  if (key !== pageKey) {
    pageKey = key;
    container.replaceChildren();
    container.scrollTop = 0;
    if (book.kind === 'pdf' && !textView) {
      if (isDual) {
        const spreadEl = document.createElement('div');
        spreadEl.className = 'pdf-spread';
        spreadEl.append(buildPdfStage(spread.left, key), buildPdfStage(spread.right, key));
        container.append(spreadEl);
      } else {
        container.append(buildPdfStage(part.page, key));
      }
      prefetchAdjacentPages(part, spread);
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
  drawVisualSelection();
}

function drawEta(part) {
  const etaEl = $('eta');
  if (!etaEl || !book || !part) return;
  const remaining = state.mode === 'finished' ? 0 : Math.max(0, state.size - state.position);
  const mins = estimateReadingMinutes(remaining, playbackSpeed);
  const activeChapter = findChapterAtPosition(tocItems, state.position, part.page, state.size, book.pages);
  const parts = [];
  if (mins > 0) parts.push(`~${mins} min`);
  if (activeChapter?.title) parts.push(activeChapter.title);
  etaEl.textContent = parts.join(' · ');
}

function updateScrubberVisual(ratio, valueText = null) {
  const clamped = Math.max(0, Math.min(1, Number.isFinite(Number(ratio)) ? Number(ratio) : 0));
  const pct = (clamped * 100).toFixed(3);
  const fill = $('scrubber-fill');
  const thumb = $('scrubber-thumb');
  const scrubber = $('scrubber');
  if (fill) fill.style.width = `${pct}%`;
  if (thumb) thumb.style.left = `${pct}%`;
  if ($('progress')) $('progress').value = clamped;
  if (scrubber) {
    const rounded = Math.round(clamped * 100);
    scrubber.setAttribute('aria-valuenow', String(rounded));
    scrubber.setAttribute('aria-valuetext', valueText ?? `${rounded}%`);
  }
}

function drawScrubberTicks() {
  const container = $('scrubber-ticks');
  if (!container) return;
  container.replaceChildren();
  scrubberTicks = book ? computeChapterTicks(tocItems, state.size || book.parts.length, book.pages, book.parts) : [];
  for (const tick of scrubberTicks) {
    const el = document.createElement('span');
    el.className = 'scrubber-tick';
    el.dataset.level = String(tick.level);
    el.style.left = `${(tick.ratio * 100).toFixed(3)}%`;
    el.title = tick.page != null ? `Pág. ${tick.page} · ${tick.title}` : tick.title;
    container.append(el);
  }
}

function describeScrubberRatio(ratio) {
  if (!book || !book.parts.length) return { pos: 0, page: 1, text: '' };
  const pos = scrubberRatioToPosition(ratio, state.size || book.parts.length);
  const part = book.parts[pos] || book.parts[0];
  const page = part?.page ?? 1;
  const totalPages = book.pages || 1;
  const chapter = findChapterAtPosition(tocItems, pos, page, state.size || book.parts.length, totalPages);
  const text = chapter?.title ? `Pág. ${page} / ${totalPages} · ${chapter.title}` : `Pág. ${page} / ${totalPages}`;
  return { pos, page, text };
}

function scrubberRatioFromClientX(clientX) {
  const scrubber = $('scrubber');
  if (!scrubber) return 0;
  const rect = scrubber.getBoundingClientRect();
  if (rect.width <= 0) return 0;
  return Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
}

function showScrubberTooltip(ratio) {
  const tip = $('scrubber-tooltip');
  if (!tip || !book || !book.parts.length) return;
  const { text } = describeScrubberRatio(ratio);
  tip.textContent = text;
  const pct = Math.max(6, Math.min(94, ratio * 100));
  tip.style.left = `${pct.toFixed(2)}%`;
  tip.hidden = false;
}

function hideScrubberTooltip() {
  const tip = $('scrubber-tooltip');
  if (tip) tip.hidden = true;
}

function draw() {
  if (!book) return;
  const part = book.parts[state.position];
  const spread = currentSpread(part.page);
  const isDual = spread.active && spread.right !== null;
  $('title').textContent = book.title;
  $('format').textContent = { demo: 'Libro de muestra', pdf: 'PDF', epub: 'EPUB' }[book.kind];
  $('view').hidden = book.kind !== 'pdf';
  $('view').textContent = textView ? 'Ver página' : 'Ver texto';
  $('page').textContent = isDual
    ? `${spread.left}–${spread.right} / ${book.pages}`
    : `${part.page} / ${book.pages}`;
  drawEta(part);
  const minPage = book.parts[0].page;
  const maxPage = book.parts.at(-1).page;
  $('previous').disabled = isDual ? spread.left <= minPage : part.page === minPage;
  $('next').disabled = isDual ? spread.right >= maxPage : part.page === maxPage;
  drawJumpButtons();
  $('fragment').textContent = part.text;
  $('status').textContent = labels[state.mode];
  if (!scrubberDragging) {
    const ratio = positionToScrubberRatio(state.position, state.size, state.mode === 'finished');
    const info = describeScrubberRatio(ratio);
    updateScrubberVisual(ratio, info.text || `${Math.round(ratio * 100)}%`);
  }
  $('play').textContent = state.mode === 'reading' ? 'Pausar' : 'Reproducir';
  $('form').hidden = !conversationModes.includes(state.mode);
  $('send').disabled = state.mode !== 'question';
  $('input').readOnly = state.mode !== 'question';
  $('mic').disabled = !config?.voice || !['question', 'listening'].includes(state.mode);
  $('mic').textContent = state.mode === 'listening' ? 'Terminar grabación' : 'Usar micrófono';
  $('provider-label').textContent = providers[provider];
  if ($('speed')) $('speed').value = String(playbackSpeed);
  drawDocument(part, spread);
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
  const spreadBtn = $('spread-toggle');
  if (einkBtn) einkBtn.setAttribute('aria-pressed', String(einkMode));
  if (cropBtn) cropBtn.setAttribute('aria-pressed', String(autocrop));
  if (spreadBtn) spreadBtn.setAttribute('aria-pressed', String(spreadMode));
}

function applyReadingPrefs() {
  const root = document.documentElement;
  root.dataset.readingTheme = readingTheme;
  root.style.setProperty('--paper-size', `${readingFontSize}px`);
  root.style.setProperty('--paper-leading', readingLineHeight);
  root.style.setProperty('--paper-font', readingFontFamilies[readingFontFamily]);
  root.style.setProperty('--paper-width', readingWidth);
  root.style.setProperty('--paper-align', readingAlign);
  if ($('reading-theme')) $('reading-theme').value = readingTheme;
  if ($('reading-font-size')) $('reading-font-size').value = readingFontSize;
  if ($('reading-line-height')) $('reading-line-height').value = readingLineHeight;
  if ($('typo-font-size')) $('typo-font-size').value = readingFontSize;
  if ($('typo-line-height')) $('typo-line-height').value = readingLineHeight;
  const prefValues = {
    theme: readingTheme,
    fontFamily: readingFontFamily,
    width: readingWidth,
    align: readingAlign,
  };
  document.querySelectorAll('#typo-popover [data-pref]').forEach(btn => {
    const key = btn.dataset.pref;
    btn.setAttribute('aria-pressed', String(btn.dataset.value === prefValues[key]));
  });
}

function setTypoPopoverOpen(open, { restoreFocus = false } = {}) {
  const pop = $('typo-popover');
  const toggleBtn = $('typo-toggle');
  if (!pop || !toggleBtn) return;
  const wasInside = pop.contains(document.activeElement);
  typoPopoverOpen = Boolean(open);
  pop.hidden = !typoPopoverOpen;
  toggleBtn.setAttribute('aria-expanded', String(typoPopoverOpen));
  if (!typoPopoverOpen && (restoreFocus || wasInside)) {
    toggleBtn.focus();
  }
}

function setReadingPref(key, value) {
  if (key === 'theme') {
    readingTheme = readingThemes.includes(value) ? value : 'dark';
    localStorage.setItem('readingTheme', readingTheme);
  } else if (key === 'fontSize') {
    readingFontSize = readingFontSizes.includes(value) ? value : '18';
    localStorage.setItem('readingFontSize', readingFontSize);
  } else if (key === 'lineHeight') {
    readingLineHeight = readingLineHeights.includes(value) ? value : '1.85';
    localStorage.setItem('readingLineHeight', readingLineHeight);
  } else if (key === 'fontFamily') {
    readingFontFamily = Object.hasOwn(readingFontFamilies, value) ? value : 'serif';
    localStorage.setItem('readingFontFamily', readingFontFamily);
  } else if (key === 'width') {
    readingWidth = readingWidths.includes(value) ? value : '64ch';
    localStorage.setItem('readingWidth', readingWidth);
  } else if (key === 'align') {
    readingAlign = readingAligns.includes(value) ? value : 'left';
    localStorage.setItem('readingAlign', readingAlign);
  }
  applyReadingPrefs();
}

function renderGoalWidget(stats) {
  const goalSelect = $('daily-goal');
  if (goalSelect) goalSelect.value = String(dailyGoalMinutes);
  const goalSeconds = dailyGoalMinutes * 60;
  const todaySeconds = Math.max(0, Number(stats?.today_seconds) || 0);
  const todayMins = Math.round(todaySeconds / 60);
  const pct = goalSeconds > 0 ? Math.min(100, Math.round((todaySeconds / goalSeconds) * 100)) : 0;

  const prog = $('goal-progress');
  const fill = $('goal-bar-fill');
  if (prog) {
    prog.setAttribute('aria-valuenow', String(pct));
    prog.classList.toggle('is-complete', todaySeconds >= goalSeconds);
  }
  if (fill) fill.style.width = `${pct}%`;

  const summary = $('goal-summary');
  if (summary) {
    summary.textContent = todaySeconds >= goalSeconds
      ? `Hoy: ${todayMins} / ${dailyGoalMinutes} min · ¡Meta cumplida!`
      : `Hoy: ${todayMins} / ${dailyGoalMinutes} min (${pct}%)`;
  }

  const streakEl = $('activity-streak');
  if (streakEl) streakEl.textContent = `${stats?.streak_days || 0} d`;

  const chart = $('activity-chart');
  if (!chart) return;
  chart.replaceChildren();
  const bars = buildDailyActivityBars(stats?.daily, 14);
  for (const bar of bars) {
    const col = document.createElement('div');
    col.className = 'activity-bar';
    if (bar.seconds > 0) col.classList.add('has-activity');
    if (bar.seconds >= goalSeconds) col.classList.add('meets-goal');
    if (bar.isToday) col.classList.add('is-today');
    const titleParts = [];
    if (bar.label) titleParts.push(bar.label);
    titleParts.push(`${bar.minutes} min`);
    if (bar.pages > 0) titleParts.push(`${bar.pages} págs.`);
    col.title = titleParts.join(' · ');
    const barFill = document.createElement('span');
    barFill.className = 'activity-bar-fill';
    if (bar.seconds > 0) barFill.style.height = `${bar.heightPct}%`;
    col.append(barFill);
    chart.append(col);
  }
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
    lastStatsRes = statsRes || null;
    const statsEl = $('sync-stats');
    if (statsEl && statsRes) {
      const mins = Math.round((statsRes.today_seconds || 0) / 60);
      statsEl.textContent = `Racha: ${statsRes.streak_days || 0} d · Hoy: ${mins} min · Libros: ${statsRes.total_books || 0}`;
    }
    renderGoalWidget(lastStatsRes);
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
  document.querySelectorAll('.note-composer .swatch').forEach(btn => {
    btn.setAttribute('aria-pressed', String(btn.dataset.color === selectedColor));
  });
}

function drawNotesFilterBar() {
  const counts = {
    all: filterNotesList(annotations, { kind: 'all', color: notesFilterColor }).length,
    highlights: filterNotesList(annotations, { kind: 'highlights', color: notesFilterColor }).length,
    notes: filterNotesList(annotations, { kind: 'notes', color: notesFilterColor }).length,
    bookmarks: filterNotesList(annotations, { kind: 'bookmarks', color: notesFilterColor }).length,
  };
  document.querySelectorAll('#notes-filters .filter-chip').forEach(btn => {
    const kind = btn.dataset.kind;
    btn.setAttribute('aria-pressed', String(kind === notesFilterKind));
    const countEl = btn.querySelector('.chip-count');
    if (countEl && Object.hasOwn(counts, kind)) {
      countEl.textContent = String(counts[kind]);
    }
  });
  document.querySelectorAll('#notes-filters [data-filter-color]').forEach(btn => {
    const val = btn.dataset.filterColor || null;
    btn.setAttribute('aria-pressed', String(val === notesFilterColor));
  });
}

function drawNotes() {
  drawNotesFilterBar();
  const list = $('notes-list');
  list.replaceChildren();
  if (!annotations.length) {
    const empty = document.createElement('p');
    empty.className = 'empty';
    empty.textContent = 'Sin resaltados ni notas en este libro.';
    list.append(empty);
    return;
  }
  const filtered = filterNotesList(annotations, { kind: notesFilterKind, color: notesFilterColor });
  if (!filtered.length) {
    const emptyWrap = document.createElement('div');
    emptyWrap.className = 'empty-filter-state';
    const empty = document.createElement('p');
    empty.className = 'empty';
    empty.textContent = 'Sin elementos con este filtro.';
    const resetBtn = document.createElement('button');
    resetBtn.type = 'button';
    resetBtn.className = 'secondary reset-filters-btn';
    resetBtn.textContent = 'Limpiar filtros';
    resetBtn.onclick = () => {
      notesFilterKind = 'all';
      notesFilterColor = null;
      drawNotes();
    };
    emptyWrap.append(empty, resetBtn);
    list.append(emptyWrap);
    return;
  }
  let focusTextarea = null;
  for (const item of filtered) {
    const card = document.createElement('article');
    card.className = 'study-item';
    const isEditing = editingAnnotationId === item.id;

    const head = document.createElement('div');
    head.className = 'study-item-head';
    const metaWrap = document.createElement('span');
    metaWrap.className = 'study-item-meta';
    const meta = document.createElement('span');
    meta.textContent = `Pág. ${item.page ?? '—'} · Frag. ${(item.fragment_idx ?? 0) + 1}`;
    metaWrap.append(meta);
    if (isBookmarkAnnotation(item)) {
      const bmBadge = document.createElement('span');
      bmBadge.className = 'bookmark-badge';
      bmBadge.textContent = 'Marcador';
      metaWrap.append(bmBadge);
    }
    const actions = document.createElement('div');
    actions.className = 'study-item-actions';

    const editBtn = document.createElement('button');
    editBtn.type = 'button';
    editBtn.className = 'study-edit';
    editBtn.textContent = '✎';
    editBtn.title = 'Editar anotación';
    editBtn.setAttribute('aria-label', 'Editar anotación');
    editBtn.setAttribute('aria-expanded', String(isEditing));
    editBtn.onclick = () => {
      editingAnnotationId = isEditing ? null : item.id;
      drawNotes();
    };

    const delBtn = document.createElement('button');
    delBtn.type = 'button';
    delBtn.className = 'study-del';
    delBtn.textContent = '✕';
    delBtn.title = 'Eliminar anotación';
    delBtn.setAttribute('aria-label', 'Eliminar anotación');
    delBtn.onclick = () => deleteAnnotation(item.id);

    actions.append(editBtn, delBtn);
    head.append(metaWrap, actions);

    const jump = document.createElement('button');
    jump.type = 'button';
    jump.className = 'study-jump';
    jump.onclick = () => {
      if (Number.isInteger(item.fragment_idx)) jumpToPosition(item.fragment_idx);
      else if (Number.isInteger(item.page)) jumpToPage(item.page);
    };
    const quote = document.createElement('p');
    quote.className = `study-item-quote color-${normalizeColor(item.color)}`;
    quote.textContent = item.quote || 'Marcador';
    jump.append(quote);

    card.append(head, jump);

    if (isEditing) {
      let draftColor = normalizeColor(item.color);
      const editForm = document.createElement('form');
      editForm.className = 'note-edit-form';

      const colorRow = document.createElement('div');
      colorRow.className = 'color-picker note-edit-colors';
      colorRow.setAttribute('role', 'group');
      colorRow.setAttribute('aria-label', 'Color de la anotación');
      const swatchBtns = [];
      for (const color of ANNOTATION_COLORS) {
        const sw = document.createElement('button');
        sw.type = 'button';
        sw.className = `swatch swatch-${color}`;
        sw.dataset.color = color;
        sw.title = colorLabels[color] || color;
        sw.setAttribute('aria-pressed', String(color === draftColor));
        sw.onclick = () => {
          draftColor = color;
          quote.className = `study-item-quote color-${draftColor}`;
          for (const b of swatchBtns) b.setAttribute('aria-pressed', String(b.dataset.color === draftColor));
        };
        swatchBtns.push(sw);
        colorRow.append(sw);
      }

      const textarea = document.createElement('textarea');
      textarea.rows = 2;
      textarea.maxLength = 600;
      textarea.value = item.note || '';
      textarea.placeholder = 'Nota opcional…';
      textarea.setAttribute('aria-label', 'Texto de la nota');
      textarea.onkeydown = event => {
        if (event.key === 'Escape') {
          event.stopPropagation();
          editingAnnotationId = null;
          drawNotes();
        }
      };

      const controls = document.createElement('div');
      controls.className = 'controls';
      const saveBtn = document.createElement('button');
      saveBtn.type = 'submit';
      saveBtn.className = 'primary';
      saveBtn.textContent = 'Guardar';
      const cancelBtn = document.createElement('button');
      cancelBtn.type = 'button';
      cancelBtn.className = 'secondary';
      cancelBtn.textContent = 'Cancelar';
      cancelBtn.onclick = () => {
        editingAnnotationId = null;
        drawNotes();
      };
      controls.append(saveBtn, cancelBtn);

      editForm.onsubmit = event => {
        event.preventDefault();
        updateAnnotation(item.id, { note: textarea.value.trim(), color: draftColor });
      };

      editForm.append(colorRow, textarea, controls);
      card.append(editForm);
      focusTextarea = textarea;
    } else if (item.note) {
      const note = document.createElement('p');
      note.className = 'study-item-note';
      note.textContent = item.note;
      card.append(note);
    }
    list.append(card);
  }
  if (focusTextarea) focusTextarea.focus();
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

function getCatalogTitle(bookId) {
  if (!bookId) return '';
  if (book?.id === bookId && book.title) return book.title;
  const match = catalogBooks.find(item => item.id === bookId);
  return match?.title || '';
}

function setSearchScope(scope, { rerun = true } = {}) {
  searchScope = scope === 'library' ? 'library' : 'book';
  const bookBtn = $('search-scope-book');
  const libBtn = $('search-scope-library');
  const label = $('search-label');
  if (bookBtn) bookBtn.setAttribute('aria-pressed', String(searchScope === 'book'));
  if (libBtn) libBtn.setAttribute('aria-pressed', String(searchScope === 'library'));
  if (label) {
    label.textContent = searchScope === 'library' ? 'Buscar en toda la biblioteca' : 'Buscar en el libro';
  }
  const q = $('search-input')?.value?.trim() || '';
  if (rerun && q) runSearch(q);
  else drawSearchResults();
}

function drawSearchResults() {
  const list = $('search-results');
  list.replaceChildren();
  const q = $('search-input').value.trim();
  if (!q) {
    const empty = document.createElement('p');
    empty.className = 'empty';
    empty.textContent = searchScope === 'library'
      ? 'Escribí para buscar en toda la biblioteca (Ctrl+Shift+F).'
      : 'Escribí para buscar con Ctrl+F.';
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
    meta.className = 'search-hit-meta';
    const sameBook = !hit.book_id || hit.book_id === book?.id;
    if (!sameBook || searchScope === 'library') {
      const badge = document.createElement('span');
      badge.className = 'search-book-badge';
      badge.textContent = hit.book_title || hit.title || getCatalogTitle(hit.book_id) || hit.book_id || 'Libro';
      const pageLabel = document.createElement('span');
      pageLabel.textContent = `Pág. ${hit.page ?? '—'}`;
      meta.append(badge, pageLabel);
    } else {
      meta.textContent = `Pág. ${hit.page ?? '—'} · Frag. ${(hit.fragment_idx ?? 0) + 1}`;
    }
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
      try {
        const switchedBook = Boolean(hit.book_id && hit.book_id !== book?.id);
        if (switchedBook) {
          await load(hit.book_id);
        }
        const fragIdx = hit.fragment_idx != null ? Number(hit.fragment_idx) : NaN;
        const pageNum = hit.page != null ? Number(hit.page) : NaN;
        if (Number.isInteger(fragIdx) && fragIdx >= 0) jumpToPosition(fragIdx, { record: !switchedBook });
        else if (Number.isInteger(pageNum) && pageNum > 0) jumpToPage(pageNum, { record: !switchedBook });
      } catch (error) {
        message(error.message);
      }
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
    if (book?.id !== bookId) return;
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
  if (book?.id === bookId) {
    drawScrubberTicks();
    drawEta(book.parts[state.position]);
  }
}

async function createAnnotation({ fragment_idx, page, quote, note, color, source = 'user' } = {}) {
  if (!book) return null;
  const targetBookId = book.id;
  const idx = Number.isInteger(fragment_idx) ? fragment_idx : state.position;
  const part = book.parts[idx] || book.parts[state.position];
  const payload = {
    fragment_idx: idx,
    page: page ?? part.page,
    quote: quote || part.text,
    note: note ?? $('note-text').value.trim(),
    color: normalizeColor(color ?? selectedColor),
    source: typeof source === 'string' && source.trim() ? source.trim() : 'user',
  };
  try {
    const created = await (await post(`/books/${targetBookId}/annotations`, payload)).json();
    if (book?.id !== targetBookId) return null;
    $('note-text').value = '';
    await refreshAnnotations(targetBookId);
    return created;
  } catch (error) {
    if (book?.id !== targetBookId) return null;
    message(error.message);
    return null;
  }
}

async function updateAnnotation(id, changes) {
  if (!book || !id) return null;
  const targetBookId = book.id;
  const idx = annotations.findIndex(item => item.id === id);
  if (idx < 0) return null;
  const payload = {};
  if ('note' in changes) payload.note = String(changes.note ?? '').trim();
  if ('color' in changes) payload.color = normalizeColor(changes.color);
  if ('quote' in changes) payload.quote = String(changes.quote ?? '');

  const previous = annotations;
  const optimistic = { ...annotations[idx], ...payload };
  annotations = annotations.map(item => (item.id === id ? optimistic : item));
  editingAnnotationId = null;
  drawNotes();
  if (book.kind === 'pdf' && !textView) renderPdfOverlays(book.parts[state.position]);
  try {
    const res = await patch(`/books/${targetBookId}/annotations/${encodeURIComponent(id)}`, payload);
    const updated = await res.json();
    if (book?.id !== targetBookId) return null;
    if (updated && typeof updated === 'object') {
      annotations = annotations.map(item => (item.id === id ? { ...item, ...updated } : item));
      drawNotes();
      if (book.kind === 'pdf' && !textView) renderPdfOverlays(book.parts[state.position]);
    }
    return updated;
  } catch (error) {
    if (book?.id !== targetBookId) return null;
    annotations = previous;
    drawNotes();
    if (book.kind === 'pdf' && !textView) renderPdfOverlays(book.parts[state.position]);
    message(error.message);
    return null;
  }
}

async function deleteAnnotation(id) {
  if (!book || !id) return;
  const targetBookId = book.id;
  const previous = annotations;
  if (editingAnnotationId === id) editingAnnotationId = null;
  annotations = annotations.filter(item => item.id !== id);
  drawNotes();
  if (book.kind === 'pdf' && !textView) renderPdfOverlays(book.parts[state.position]);
  try {
    await del(`/books/${targetBookId}/annotations/${encodeURIComponent(id)}`);
  } catch (error) {
    if (book?.id !== targetBookId) return;
    annotations = previous;
    drawNotes();
    if (book.kind === 'pdf' && !textView) renderPdfOverlays(book.parts[state.position]);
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
    if (searchScope !== 'library' && book?.id) params.set('book_id', book.id);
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

function drawJumpButtons() {
  const backBtn = $('jump-back');
  const fwdBtn = $('jump-forward');
  if (backBtn) backBtn.disabled = !book || !jumpHistory.back.length;
  if (fwdBtn) fwdBtn.disabled = !book || !jumpHistory.forward.length;
}

function jumpToPosition(position, { record = true } = {}) {
  if (!book || !book.parts.length) return false;
  const n = Number(position);
  if (!Number.isFinite(n)) return false;
  const target = Math.max(0, Math.min(book.parts.length - 1, Math.floor(n)));
  const from = state.position;
  if (record && target !== from) {
    jumpHistory = recordJump(jumpHistory, from, target);
  }
  const changed = dispatch({ type: 'seek', position: target });
  drawJumpButtons();
  return changed || target === from;
}

function jumpToPage(page, { record = true } = {}) {
  if (!book) return false;
  const pos = findPageStartPosition(book.parts, page);
  if (pos === null) return false;
  return jumpToPosition(pos, { record });
}

function goJumpBack() {
  if (!book) return;
  const res = jumpBack(jumpHistory, state.position);
  if (res.position === null) return;
  jumpHistory = res.history;
  dispatch({ type: 'seek', position: res.position });
  drawJumpButtons();
}

function goJumpForward() {
  if (!book) return;
  const res = jumpForward(jumpHistory, state.position);
  if (res.position === null) return;
  jumpHistory = res.history;
  dispatch({ type: 'seek', position: res.position });
  drawJumpButtons();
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
        jumpToPosition(action.position);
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
            source: 'bookmark',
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
  visualSelection = null;
  drawVisualSelection();
  annotations = [];
  notesFilterKind = 'all';
  notesFilterColor = null;
  jumpHistory = createJumpHistory();
  editingAnnotationId = null;
  tocItems = [];
  searchResults = [];
  followCache.clear();
  $('library').value = id;
  $('input').value = '';
  turns = [];
  scrubberTicks = [];
  drawTurns();
  drawNotes();
  drawToc();
  drawScrubberTicks();
  drawSearchResults();
  dispatch({ type: 'load', position: result.position, size: result.parts.length });
  localStorage.setItem('book', id);
  Promise.all([refreshAnnotations(id), refreshToc(id)]).catch(() => {});
}

function normalizeFilterText(text) {
  return String(text || '')
    .normalize('NFD')
    .replace(/[\u0300-\u036f]/g, '')
    .toLowerCase();
}

function coverHue(key) {
  const s = String(key || 'lumbre');
  let hash = 0;
  for (let i = 0; i < s.length; i++) hash = (hash * 31 + s.charCodeAt(i)) >>> 0;
  return hash % 360;
}

function getBookPercent(item) {
  if (!item) return null;
  if (book && item.id === book.id && state.size > 0) {
    return Math.round(positionToScrubberRatio(state.position, state.size, state.mode === 'finished') * 100);
  }
  const explicit = item.percent ?? item.percent_finished ?? item.progress_percent;
  if (explicit != null && explicit !== '' && Number.isFinite(Number(explicit))) {
    return Math.max(0, Math.min(100, Math.round(Number(explicit))));
  }
  if (item.position != null && Number(item.total_fragments) > 1) {
    return Math.round(positionToScrubberRatio(item.position, item.total_fragments) * 100);
  }
  if (item.page != null && Number(item.pages) > 0) {
    return Math.max(0, Math.min(100, Math.round((Number(item.page) / Number(item.pages)) * 100)));
  }
  return null;
}

function formatKindBadge(kind) {
  return { pdf: 'PDF', epub: 'EPUB', demo: 'DEMO' }[String(kind || '').toLowerCase()] || 'LIBRO';
}

function drawLibraryGrid() {
  const grid = $('library-grid');
  const countEl = $('library-count');
  if (!grid) return;
  const query = normalizeFilterText($('library-filter')?.value || '').trim();
  const filtered = query
    ? catalogBooks.filter(item => normalizeFilterText(item.title || item.id).includes(query))
    : catalogBooks;

  if (countEl) {
    countEl.textContent = query
      ? `${filtered.length} / ${catalogBooks.length} libros`
      : `${catalogBooks.length} ${catalogBooks.length === 1 ? 'libro' : 'libros'}`;
  }

  grid.replaceChildren();
  if (!filtered.length) {
    const empty = document.createElement('p');
    empty.className = 'empty';
    empty.textContent = query ? `Sin libros que coincidan con «${$('library-filter').value.trim()}».` : 'La biblioteca está vacía.';
    grid.append(empty);
    return;
  }

  for (const item of filtered) {
    const card = document.createElement('button');
    card.type = 'button';
    card.className = 'library-card';
    card.setAttribute('role', 'listitem');
    if (book?.id && item.id === book.id) {
      card.classList.add('is-active');
      card.setAttribute('aria-current', 'true');
    }

    const cover = document.createElement('div');
    cover.className = 'book-cover';
    const kindLabel = formatKindBadge(item.kind);

    const fallback = document.createElement('div');
    fallback.className = 'cover-fallback';
    fallback.style.setProperty('--cover-hue', String(coverHue(item.id || item.title)));
    const eyebrow = document.createElement('span');
    eyebrow.className = 'cover-fallback-eyebrow';
    eyebrow.textContent = kindLabel;
    const fallbackTitle = document.createElement('span');
    fallbackTitle.className = 'cover-fallback-title';
    fallbackTitle.textContent = item.title || item.id;
    fallback.append(eyebrow, fallbackTitle);
    cover.append(fallback);

    const shouldTryImg = item.kind !== 'demo'
      && item.cover_url !== null
      && item.cover_url !== false
      && item.cover_url !== '';
    if (shouldTryImg) {
      const img = document.createElement('img');
      img.loading = 'lazy';
      img.decoding = 'async';
      img.alt = '';
      img.src = typeof item.cover_url === 'string'
        ? item.cover_url
        : `/books/${encodeURIComponent(item.id)}/cover`;
      img.onerror = () => { img.remove(); };
      cover.append(img);
    }

    const badge = document.createElement('span');
    badge.className = 'book-format-badge';
    badge.textContent = kindLabel;
    cover.append(badge);

    const meta = document.createElement('div');
    meta.className = 'book-card-meta';
    const title = document.createElement('span');
    title.className = 'book-card-title';
    title.textContent = item.title || item.id;
    meta.append(title);

    const pct = getBookPercent(item);
    const prog = document.createElement('div');
    prog.className = 'book-card-progress';
    const bar = document.createElement('div');
    bar.className = 'book-card-bar';
    const fill = document.createElement('span');
    fill.style.width = `${pct ?? 0}%`;
    bar.append(fill);
    const pctLabel = document.createElement('span');
    pctLabel.className = 'book-card-pct';
    pctLabel.textContent = pct != null ? `${pct}%` : '—';
    prog.append(bar, pctLabel);
    meta.append(prog);

    card.append(cover, meta);
    card.onclick = () => {
      closeLibraryModal();
      load(item.id).catch(error => message(error.message));
    };
    grid.append(card);
  }
}

async function refreshCatalogOnly() {
  try {
    const books = await get('/books');
    if (!Array.isArray(books)) return;
    catalogBooks = books;
    const currentVal = $('library').value;
    $('library').replaceChildren(...books.map(item => new Option(item.title, item.id)));
    if (book?.id && books.some(item => item.id === book.id)) $('library').value = book.id;
    else if (currentVal && books.some(item => item.id === currentVal)) $('library').value = currentVal;
    if ($('library-modal')?.open) drawLibraryGrid();
  } catch { /* keep cached catalog */ }
}

function openLibraryModal() {
  const modal = $('library-modal');
  if (!modal) return;
  if (!modal.open) {
    const active = document.activeElement;
    lastFocusBeforeLibrary = isFocusableVisible(active) && !modal.contains(active) ? active : $('open-library');
    drawLibraryGrid();
    modal.showModal();
    refreshCatalogOnly();
  }
  const filter = $('library-filter');
  if (filter) {
    filter.focus();
    filter.select();
  }
}

function closeLibraryModal() {
  const modal = $('library-modal');
  if (modal?.open) modal.close();
}

async function listBooks(id) {
  const books = await get('/books');
  catalogBooks = Array.isArray(books) ? books : [];
  $('library').replaceChildren(...catalogBooks.map(item => new Option(item.title, item.id)));
  if ($('library-modal')?.open) drawLibraryGrid();
  await load(catalogBooks.some(item => item.id === id) ? id : 'demo');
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
  const spread = currentSpread(page);
  if (spread.active) {
    const totalPages = Math.max(Number(book.pages) || 0, book.parts.at(-1)?.page || 0);
    const targetPage = stepSpreadPage(page, totalPages, direction);
    if (targetPage === page) return;
    let pos = findPageStartPosition(book.parts, targetPage);
    if (pos === null) {
      if (direction > 0) {
        pos = book.parts.findIndex(p => Number(p.page) >= targetPage);
      } else {
        for (let i = book.parts.length - 1; i >= 0; i--) {
          if (Number(book.parts[i].page) <= targetPage) {
            pos = i;
            break;
          }
        }
        if (pos !== null) {
          while (pos > 0 && book.parts[pos - 1].page === book.parts[pos].page) pos--;
        }
      }
    }
    if (pos !== null && pos >= 0 && pos < book.parts.length) {
      dispatch({ type: 'seek', position: pos });
    }
    return;
  }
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
function hasOpenDialog() {
  return Boolean(
    $('preferences')?.open ||
    $('library-modal')?.open ||
    $('goto-page-modal')?.open ||
    $('restore-confirm-modal')?.open
  );
}

function stepPlaybackSpeed(direction) {
  const current = clampSpeed(playbackSpeed);
  if (direction > 0) {
    const next = SPEED_OPTIONS.find(rate => rate > current + 0.001);
    setSpeed(next ?? SPEED_OPTIONS.at(-1), true);
  } else {
    const next = [...SPEED_OPTIONS].reverse().find(rate => rate < current - 0.001);
    setSpeed(next ?? SPEED_OPTIONS[0], true);
  }
}

function openGotoPageModal() {
  const modal = $('goto-page-modal');
  const input = $('goto-page-input');
  const label = $('goto-page-label');
  const err = $('goto-page-error');
  if (!modal || !input || !book) return;
  const part = book.parts[state.position] || book.parts[0];
  const maxPage = Math.max(1, Number(book.pages) || book.parts.at(-1)?.page || 1);
  if (label) label.textContent = `Número de página (1 – ${maxPage})`;
  input.min = '1';
  input.max = String(maxPage);
  input.value = String(part?.page ?? 1);
  if (err) { err.textContent = ''; err.hidden = true; }
  if (!modal.open) {
    const active = document.activeElement;
    lastFocusBeforeGoto = isFocusableVisible(active) && !modal.contains(active) ? active : $('document');
    modal.showModal();
  }
  input.focus();
  input.select();
}

function closeGotoPageModal() {
  const modal = $('goto-page-modal');
  if (modal?.open) modal.close();
}

function setBackupStatus(text, { isError = false } = {}) {
  const el = $('backup-status');
  if (!el) return;
  el.textContent = text || '';
  el.hidden = !text;
  el.classList.toggle('is-error', Boolean(text && isError));
}

function setBackupControlsDisabled(disabled) {
  const flag = Boolean(disabled);
  const downloadBtn = $('backup-download');
  const restoreInput = $('backup-restore');
  const includeBooks = $('backup-include-books');
  if (downloadBtn) downloadBtn.disabled = flag;
  if (restoreInput) restoreInput.disabled = flag;
  if (includeBooks) includeBooks.disabled = flag;
  restoreInput?.closest?.('label.import')?.classList.toggle('is-disabled', flag);
}

function finishRestoreConfirmModal() {
  const modal = $('restore-confirm-modal');
  const confirmed = pendingRestoreDecision;
  pendingRestoreDecision = false;
  const candidates = [lastFocusBeforeRestoreConfirm, $('backup-restore'), $('backup-download'), $('close'), $('settings'), $('document')];
  lastFocusBeforeRestoreConfirm = null;
  for (const el of candidates) {
    if (el && !modal?.contains(el) && isFocusableVisible(el)) {
      el.focus();
      break;
    }
  }
  if (resolveRestoreConfirm) {
    const resolve = resolveRestoreConfirm;
    resolveRestoreConfirm = null;
    resolve(confirmed);
  }
}

function closeRestoreConfirmModal(confirmed = false) {
  const modal = $('restore-confirm-modal');
  pendingRestoreDecision = Boolean(confirmed);
  if (modal?.open) modal.close();
  else finishRestoreConfirmModal();
}

function confirmRestoreBackup(file) {
  const modal = $('restore-confirm-modal');
  if (!modal) return Promise.resolve(false);
  if (resolveRestoreConfirm) {
    const prev = resolveRestoreConfirm;
    resolveRestoreConfirm = null;
    prev(false);
  }
  const nameEl = $('restore-confirm-filename');
  if (nameEl) nameEl.textContent = file?.name || 'backup.zip';
  const active = document.activeElement;
  lastFocusBeforeRestoreConfirm = isFocusableVisible(active) && !modal.contains(active) ? active : $('backup-restore');
  pendingRestoreDecision = false;
  return new Promise(resolve => {
    resolveRestoreConfirm = resolve;
    if (!modal.open) modal.showModal();
    $('confirm-restore-cancel')?.focus();
  });
}

async function downloadBackup() {
  if (backupBusy) return;
  const includeBooks = Boolean($('backup-include-books')?.checked);
  backupBusy = true;
  setBackupControlsDisabled(true);
  setBackupStatus('Preparando copia de seguridad…');
  try {
    const res = await request(`/api/backup?include_books=${includeBooks ? '1' : '0'}`);
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    const stamp = new Date().toISOString().slice(0, 10);
    a.download = `lumbre-backup-${stamp}.zip`;
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    setBackupStatus('Backup descargado.');
  } catch (error) {
    setBackupStatus(error.message || 'No se pudo descargar el backup.', { isError: true });
  } finally {
    setBackupControlsDisabled(false);
    backupBusy = false;
  }
}

async function restoreBackupFile(file) {
  if (!file || backupBusy) return;
  if (file.size > MAX_BACKUP_BYTES) {
    setBackupStatus('El archivo supera el tamaño máximo permitido de 256 MB.', { isError: true });
    return;
  }
  const confirmed = await confirmRestoreBackup(file);
  if (!confirmed) {
    setBackupStatus('Restauración cancelada.');
    return;
  }
  if (backupBusy) return;
  backupBusy = true;
  setBackupControlsDisabled(true);
  setBackupStatus('Restaurando backup…');
  try {
    const bytes = await file.arrayBuffer();
    await request('/api/restore', {
      method: 'POST',
      body: bytes,
      headers: { 'Content-Type': 'application/zip' },
    });
    prefetchedPages.clear();
    followCache.clear();
    setBackupStatus('Backup restaurado. Actualizando biblioteca…');
    await Promise.allSettled([
      listBooks(book?.id),
      refreshConfig(),
      refreshSyncPanel(),
    ]);
    setBackupStatus('Backup restaurado correctamente.');
  } catch (error) {
    setBackupStatus(error.message || 'No se pudo restaurar el backup.', { isError: true });
  } finally {
    setBackupControlsDisabled(false);
    backupBusy = false;
  }
}

$('reading-theme').onchange = event => setReadingPref('theme', event.target.value);
$('reading-font-size').onchange = event => setReadingPref('fontSize', event.target.value);
$('reading-line-height').onchange = event => setReadingPref('lineHeight', event.target.value);
$('typo-font-size')?.addEventListener('change', event => setReadingPref('fontSize', event.target.value));
$('typo-line-height')?.addEventListener('change', event => setReadingPref('lineHeight', event.target.value));
document.querySelectorAll('#typo-popover [data-pref]').forEach(btn => {
  btn.onclick = () => setReadingPref(btn.dataset.pref, btn.dataset.value);
});
$('typo-toggle')?.addEventListener('click', event => {
  event.stopPropagation();
  setTypoPopoverOpen(!typoPopoverOpen);
});
document.addEventListener('click', event => {
  if (!typoPopoverOpen) return;
  if (!event.target.closest?.('.typo-anchor')) setTypoPopoverOpen(false);
});
$('daily-goal')?.addEventListener('change', event => {
  const val = Number.parseInt(event.target.value, 10);
  dailyGoalMinutes = dailyGoalOptions.includes(val) ? val : 15;
  localStorage.setItem('dailyGoalMinutes', String(dailyGoalMinutes));
  renderGoalWidget(lastStatsRes);
});
$('backup-download')?.addEventListener('click', downloadBackup);
$('backup-restore')?.addEventListener('change', async event => {
  const file = event.target.files?.[0];
  event.target.value = '';
  if (file) await restoreBackupFile(file);
});
$('close-restore-confirm')?.addEventListener('click', () => closeRestoreConfirmModal(false));
$('confirm-restore-cancel')?.addEventListener('click', () => closeRestoreConfirmModal(false));
$('confirm-restore-accept')?.addEventListener('click', () => closeRestoreConfirmModal(true));
$('restore-confirm-modal')?.addEventListener('cancel', () => {
  pendingRestoreDecision = false;
});
$('restore-confirm-modal')?.addEventListener('click', event => {
  if (event.target === $('restore-confirm-modal')) closeRestoreConfirmModal(false);
});
$('restore-confirm-modal')?.addEventListener('close', finishRestoreConfirmModal);
$('goto-page-form')?.addEventListener('submit', event => {
  event.preventDefault();
  const input = $('goto-page-input');
  const err = $('goto-page-error');
  const page = Number.parseInt(input?.value || '', 10);
  if (!Number.isInteger(page) || page < 1 || !jumpToPage(page)) {
    if (err) {
      err.textContent = Number.isInteger(page) ? `No se encontró la página ${page}.` : 'Ingresá un número válido.';
      err.hidden = false;
    }
    return;
  }
  closeGotoPageModal();
});
$('close-goto-page')?.addEventListener('click', closeGotoPageModal);
$('cancel-goto-page')?.addEventListener('click', closeGotoPageModal);
$('goto-page-modal')?.addEventListener('click', event => {
  if (event.target === $('goto-page-modal')) closeGotoPageModal();
});
$('goto-page-modal')?.addEventListener('close', () => {
  const candidates = [lastFocusBeforeGoto, $('document'), $('play')];
  for (const el of candidates) {
    if (el && !$('goto-page-modal').contains(el) && isFocusableVisible(el)) {
      el.focus();
      break;
    }
  }
});
$('settings').onclick = () => {
  $('preferences').showModal();
  refreshConfig().catch(error => { $('account').textContent = error.message; });
};
$('close').onclick = () => $('preferences').close();
$('view').onclick = () => { textView = !textView; draw(); };
$('jump-back')?.addEventListener('click', goJumpBack);
$('jump-forward')?.addEventListener('click', goJumpForward);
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
document.querySelectorAll('.note-composer .swatch').forEach(btn => {
  btn.onclick = () => {
    selectedColor = normalizeColor(btn.dataset.color);
    localStorage.setItem('highlightColor', selectedColor);
    drawColorPicker();
  };
});
document.querySelectorAll('#notes-filters .filter-chip').forEach(btn => {
  btn.onclick = () => {
    notesFilterKind = btn.dataset.kind || 'all';
    drawNotes();
  };
});
document.querySelectorAll('#notes-filters [data-filter-color]').forEach(btn => {
  btn.onclick = () => {
    const val = btn.dataset.filterColor || null;
    notesFilterColor = val && notesFilterColor === val ? null : val;
    drawNotes();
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
$('spread-toggle')?.addEventListener('click', () => {
  spreadMode = !spreadMode;
  localStorage.setItem('spreadMode', spreadMode ? '1' : '0');
  drawRenderToggles();
  draw();
});
window.addEventListener('resize', () => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(() => {
    const isWide = window.innerWidth >= 900;
    if (isWide === lastViewportWide) return;
    lastViewportWide = isWide;
    if (book && spreadMode && book.kind === 'pdf' && !textView) draw();
  }, 100);
});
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
$('search-scope-book').onclick = () => setSearchScope('book');
$('search-scope-library').onclick = () => setSearchScope('library');
$('open-library').onclick = openLibraryModal;
$('close-library').onclick = closeLibraryModal;
$('library-filter').oninput = drawLibraryGrid;
$('library-modal').addEventListener('close', () => {
  const candidates = [lastFocusBeforeLibrary, $('open-library'), $('play'), $('document')];
  for (const el of candidates) {
    if (el && !$('library-modal').contains(el) && isFocusableVisible(el)) {
      el.focus();
      break;
    }
  }
});
$('library-modal').addEventListener('click', event => {
  if (event.target === $('library-modal')) closeLibraryModal();
});
const scrubberEl = $('scrubber');
if (scrubberEl) {
  scrubberEl.addEventListener('pointerdown', event => {
    if (event.button !== 0 || !book || !book.parts.length) return;
    scrubberDragging = true;
    scrubberEl.classList.add('is-scrubbing');
    try { scrubberEl.setPointerCapture(event.pointerId); } catch { /* ignore */ }
    const ratio = scrubberRatioFromClientX(event.clientX);
    const info = describeScrubberRatio(ratio);
    scrubberDragPos = info.pos;
    updateScrubberVisual(ratio, info.text);
    showScrubberTooltip(ratio);
  });
  scrubberEl.addEventListener('pointermove', event => {
    if (!book || !book.parts.length) return;
    const ratio = scrubberRatioFromClientX(event.clientX);
    if (scrubberDragging) {
      const info = describeScrubberRatio(ratio);
      scrubberDragPos = info.pos;
      updateScrubberVisual(ratio, info.text);
    }
    showScrubberTooltip(ratio);
  });
  const finishScrub = (event, commit) => {
    if (!scrubberDragging) return;
    scrubberDragging = false;
    scrubberEl.classList.remove('is-scrubbing');
    try { scrubberEl.releasePointerCapture(event.pointerId); } catch { /* ignore */ }
    const targetPos = scrubberDragPos;
    scrubberDragPos = null;
    if (commit && Number.isInteger(targetPos)) {
      jumpToPosition(targetPos);
    } else if (book) {
      const ratio = positionToScrubberRatio(state.position, state.size, state.mode === 'finished');
      const info = describeScrubberRatio(ratio);
      updateScrubberVisual(ratio, info.text);
    }
  };
  scrubberEl.addEventListener('pointerup', event => finishScrub(event, true));
  scrubberEl.addEventListener('pointercancel', event => finishScrub(event, false));
  scrubberEl.addEventListener('pointerleave', () => {
    if (!scrubberDragging) hideScrubberTooltip();
  });
  scrubberEl.addEventListener('keydown', event => {
    if (!book || !book.parts.length) return;
    let target = null;
    if (event.key === 'ArrowLeft' || event.key === 'ArrowDown') target = state.position - 1;
    else if (event.key === 'ArrowRight' || event.key === 'ArrowUp') target = state.position + 1;
    else if (event.key === 'Home') target = 0;
    else if (event.key === 'End') target = state.size - 1;
    else if (event.key === 'PageDown') { event.preventDefault(); move(1); return; }
    else if (event.key === 'PageUp') { event.preventDefault(); move(-1); return; }
    if (target !== null) {
      event.preventDefault();
      dispatch({ type: 'seek', position: target });
    }
  });
}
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
  const key = event.key.toLowerCase();
  const mod = event.ctrlKey || event.metaKey;
  if (mod && event.shiftKey && key === 'f') {
    if (isEditableTarget(event.target) || hasOpenDialog()) return;
    event.preventDefault();
    setStudyOpen(true);
    setStudyTab('search');
    setSearchScope('library', { rerun: true });
    $('search-input').focus();
    $('search-input').select();
    return;
  }
  if (mod && !event.shiftKey && !event.altKey && key === 'g') {
    if (isEditableTarget(event.target) || hasOpenDialog() || !book) return;
    event.preventDefault();
    setTypoPopoverOpen(false);
    openGotoPageModal();
    return;
  }
  if (mod && !event.shiftKey && !event.altKey && key === 'l') {
    if (isEditableTarget(event.target) || $('preferences').open || $('goto-page-modal')?.open) return;
    event.preventDefault();
    setTypoPopoverOpen(false);
    openLibraryModal();
    return;
  }
  if (mod && !event.shiftKey && ['f', 'k'].includes(key)) {
    if ($('library-modal').open || $('goto-page-modal')?.open) return;
    event.preventDefault();
    setStudyOpen(true);
    setStudyTab('search');
    if (searchScope !== 'book') setSearchScope('book', { rerun: true });
    $('search-input').focus();
    $('search-input').select();
    return;
  }
  if (event.key === 'Escape') {
    if (hasOpenDialog()) return;
    if (visualSelection) {
      event.preventDefault();
      exitVisualMode();
      return;
    }
    if (typoPopoverOpen) {
      setTypoPopoverOpen(false, { restoreFocus: true });
      return;
    }
    if (studyOpen) {
      setStudyOpen(false, { restoreFocus: true });
      return;
    }
  }
  if (event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey) {
    if (isEditableTarget(event.target) || hasOpenDialog() || !book) return;
    if (event.key === 'ArrowLeft') {
      event.preventDefault();
      goJumpBack();
      return;
    }
    if (event.key === 'ArrowRight') {
      event.preventDefault();
      goJumpForward();
      return;
    }
  }
  if (event.repeat || event.ctrlKey || event.altKey || event.metaKey || hasOpenDialog() ||
      isEditableTarget(event.target)) return;
  if (key === 'v' && !event.shiftKey && book && book.parts.length) {
    event.preventDefault();
    visualSelection = visualSelection ? null : startVisualSelection(state.position);
    drawVisualSelection();
    return;
  }
  if (visualSelection && book) {
    if (key === 'j' || event.key === 'ArrowDown') {
      event.preventDefault();
      visualSelection = extendVisualSelection(visualSelection, 1, book.parts.length);
      drawVisualSelection();
      return;
    }
    if (key === 'k' || event.key === 'ArrowUp') {
      event.preventDefault();
      visualSelection = extendVisualSelection(visualSelection, -1, book.parts.length);
      drawVisualSelection();
      return;
    }
    if (key === 'y' || event.key === 'Enter') {
      event.preventDefault();
      const range = getVisualRange(visualSelection);
      if (range) {
        const multi = buildMultiFragmentQuote(book.parts, range.start, range.end);
        createAnnotation({
          fragment_idx: multi.fragment_idx,
          page: multi.page,
          quote: multi.quote,
          note: $('note-text')?.value?.trim() || '',
          color: selectedColor || 'yellow',
        });
      }
      exitVisualMode();
      return;
    }
  }
  if (event.key === '[') { event.preventDefault(); stepPlaybackSpeed(-1); return; }
  if (event.key === ']') { event.preventDefault(); stepPlaybackSpeed(1); return; }
  if (event.code === 'Space' && !event.target.closest('button, a')) { event.preventDefault(); toggle(); }
  if (event.code === 'KeyQ') { event.preventDefault(); interrupt(); }
  if (event.key === '/') {
    event.preventDefault();
    setStudyOpen(true);
    setStudyTab('search');
    $('search-input').focus();
    $('search-input').select();
  }
  if (!event.shiftKey && key === 'e') { $('eink-toggle').click(); }
  if (!event.shiftKey && key === 'c') { $('crop-toggle').click(); }
  if (key === 's') { event.preventDefault(); $('spread-toggle')?.click(); }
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
        source: 'bookmark',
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
renderGoalWidget(null);
drawRenderToggles();
setStudyOpen(studyOpen);
setStudyTab(activeTab);
drawColorPicker();
setSpeed(playbackSpeed, false);
Promise.all([listBooks(localStorage.getItem('book')), refreshConfig()]).catch(error => message(error.message));
