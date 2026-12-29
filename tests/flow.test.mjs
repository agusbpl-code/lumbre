import test from 'node:test';
import assert from 'node:assert/strict';
import {
  initial,
  transition as step,
  clampSpeed,
  estimateReadingMinutes,
  normalizeColor,
  getPrefetchPages,
  getSpreadPages,
  stepSpreadPage,
  findPageStartPosition,
  filterAnnotationsForPage,
  buildPageImageUrl,
  isEditableTarget,
  normalizeAnnotationRects,
  normalizeAction,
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
} from '../web/flow.mjs';

test('interrupts reading, answers follow-ups, and resumes the same sentence', () => {
  let state = step(initial, { type: 'load', size: 5, position: 2 });
  state = step(state, { type: 'play' });
  const oldSpeech = state.epoch;
  state = step(state, { type: 'interrupt' });
  assert.equal(state.mode, 'question');
  assert.equal(state, step(state, { type: 'ended', epoch: oldSpeech }));
  for (const event of ['record', 'transcribe', 'transcribed', 'ask', 'answer', 'ended', 'ask', 'answer', 'ended']) {
    state = step(state, { type: event, epoch: state.epoch });
    assert.equal(state.position, 2);
  }
  assert.equal(state.mode, 'question');
  state = step(state, { type: 'play' });
  assert.equal(state.position, 2);
  state = step(state, { type: 'ended', epoch: state.epoch });
  assert.equal(state.position, 3);
});

test('late transcription or answer cannot resume after cancellation', () => {
  const ready = step(initial, { type: 'load', size: 3, position: 1 });
  const question = step(ready, { type: 'interrupt' });
  const thinking = step(question, { type: 'ask' });
  const resumed = step(thinking, { type: 'play' });
  assert.equal(step(resumed, { type: 'answer', epoch: thinking.epoch }), resumed);
  const transcribing = step(step(question, { type: 'record' }), { type: 'transcribe' });
  assert.equal(step(resumed, { type: 'transcribed', epoch: transcribing.epoch }), resumed);
});

test('recovers from device failure and stops at end of book', () => {
  const ready = step(initial, { type: 'load', size: 4, position: 3 });
  const reading = step(ready, { type: 'play' });
  const question = step(reading, { type: 'interrupt' });
  assert.equal(step(step(question, { type: 'record' }), { type: 'failed' }).mode, 'question');
  assert.equal(step(reading, { type: 'failed' }).mode, 'paused');
  const finished = step(reading, { type: 'ended' });
  assert.equal(finished.mode, 'finished');
  assert.equal(finished.position, 3);
});

test('clampSpeed bounds UI rate cleanly between 0.75 and 2.0', () => {
  assert.equal(clampSpeed(0.25), 0.75);
  assert.equal(clampSpeed(1.5), 1.5);
  assert.equal(clampSpeed(3.0), 2.0);
  assert.equal(clampSpeed('1.25'), 1.25);
  assert.equal(clampSpeed(NaN), 1.0);
  assert.equal(clampSpeed(undefined), 1.0);
});

test('estimateReadingMinutes computes deterministic ETA with clamped speed', () => {
  assert.equal(estimateReadingMinutes(0), 0);
  assert.equal(estimateReadingMinutes(-5), 0);
  assert.equal(estimateReadingMinutes(NaN), 0);
  assert.equal(estimateReadingMinutes(1, 2.0), 1);
  assert.equal(estimateReadingMinutes(5, 1.0), 1);
  assert.equal(estimateReadingMinutes(30, 1.0), 6);
  assert.equal(estimateReadingMinutes(30, 2.0), 3);
  assert.equal(estimateReadingMinutes(30, 5.0), 3);
  assert.equal(estimateReadingMinutes(30, 0.2), 8);
});

test('normalizeColor maps Spanish and English names to supported palette', () => {
  assert.equal(normalizeColor('amarillo'), 'yellow');
  assert.equal(normalizeColor('cian'), 'cyan');
  assert.equal(normalizeColor('rosa'), 'pink');
  assert.equal(normalizeColor('verde'), 'green');
  assert.equal(normalizeColor('unknown'), 'yellow');
});

test('getPrefetchPages returns bounded page+1 and page-1 without duplicates', () => {
  assert.deepEqual(getPrefetchPages(1, 1, 5), [2]);
  assert.deepEqual(getPrefetchPages(3, 1, 5), [4, 2]);
  assert.deepEqual(getPrefetchPages(5, 1, 5), [4]);
  assert.deepEqual(getPrefetchPages(1, 1, 1), []);
});

test('findPageStartPosition and filterAnnotationsForPage locate page data', () => {
  const parts = [
    { page: 1, text: 'uno' },
    { page: 1, text: 'dos' },
    { page: 2, text: 'tres' },
    { page: 4, text: 'cuatro' },
  ];
  assert.equal(findPageStartPosition(parts, 2), 2);
  assert.equal(findPageStartPosition(parts, 3), null);
  const anns = [
    { id: 'a1', page: 1, quote: 'uno' },
    { id: 'a2', page: 2, quote: 'tres' },
    { id: 'a3', page: 2, quote: 'otro' },
  ];
  assert.deepEqual(filterAnnotationsForPage(anns, 2).map(a => a.id), ['a2', 'a3']);
});

test('normalizeAnnotationRects converts pixel and normalized rects safely', () => {
  const pixelJson = JSON.stringify({ x: 100, y: 200, width: 300, height: 100, imageWidth: 1000, imageHeight: 1000 });
  assert.deepEqual(normalizeAnnotationRects(pixelJson), [{ x: 0.1, y: 0.2, w: 0.3, h: 0.1 }]);

  const normArray = [{ x: 0.2, y: 0.3, w: 0.4, h: 0.1 }];
  assert.deepEqual(normalizeAnnotationRects(normArray), [{ x: 0.2, y: 0.3, w: 0.4, h: 0.1 }]);

  assert.deepEqual(normalizeAnnotationRects('not-json'), []);
  assert.deepEqual(normalizeAnnotationRects(null), []);
  assert.deepEqual(normalizeAnnotationRects({ x: 150, y: 200, width: 50, height: 20 }), []);
});

test('planAgentActions normalizes all 8 action types and drops invalid entries', () => {
  const raw = [
    { type: 'go_to_page', page: 4 },
    { type: 'go_to_fragment', position: 99 },
    { type: 'open_book', book_id: 'abc123', title: 'Libro' },
    { type: 'highlight', color: 'rosa', note: 'Clave' },
    { type: 'bookmark', label: 'Repasar' },
    { type: 'search', query: '  sesgo  ' },
    { type: 'set_speed', rate: 2.8 },
    { type: 'playback', command: 'PAUSE' },
    { type: 'unknown_action' },
    { type: 'go_to_page', page: 0 },
    { type: 'search', query: '   ' },
  ];
  const planned = planAgentActions(raw, { size: 10, position: 3, page: 2 });
  assert.equal(planned.length, 8);
  assert.deepEqual(planned[0], { type: 'go_to_page', page: 4 });
  assert.deepEqual(planned[1], { type: 'go_to_fragment', position: 9 });
  assert.deepEqual(planned[2], { type: 'open_book', book_id: 'abc123', title: 'Libro' });
  assert.deepEqual(planned[3], { type: 'highlight', fragment_idx: 3, page: 2, quote: '', note: 'Clave', color: 'pink' });
  assert.deepEqual(planned[4], { type: 'bookmark', fragment_idx: 3, page: 2, label: 'Repasar' });
  assert.deepEqual(planned[5], { type: 'search', query: 'sesgo' });
  assert.deepEqual(planned[6], { type: 'set_speed', rate: 2.0 });
  assert.deepEqual(planned[7], { type: 'playback', command: 'pause' });
  assert.equal(normalizeAction({ type: 'playback', command: 'invalid' }), null);
  assert.equal(describeAction(planned[6]), 'Velocidad 2×');
});

test('buildPageImageUrl and isEditableTarget support E-Ink, autocrop and safe shortcuts', () => {
  assert.equal(buildPageImageUrl('abc', 3), '/books/abc/page/3');
  assert.equal(buildPageImageUrl('abc', 3, { eink: true }), '/books/abc/page/3?format=eink');
  assert.equal(buildPageImageUrl('abc', 3, { eink: true, crop: true }), '/books/abc/page/3?format=eink&crop=1');
  assert.equal(isEditableTarget({ tagName: 'INPUT' }), true);
  assert.equal(isEditableTarget({ tagName: 'textarea' }), true);
  assert.equal(isEditableTarget({ tagName: 'DIV', isContentEditable: true }), true);
  assert.equal(isEditableTarget({ tagName: 'BODY' }), false);
});

test('scrubberRatioToPosition and positionToScrubberRatio clamp ratios cleanly', () => {
  assert.equal(scrubberRatioToPosition(0, 10), 0);
  assert.equal(scrubberRatioToPosition(1, 10), 9);
  assert.equal(scrubberRatioToPosition(0.5, 11), 5);
  assert.equal(scrubberRatioToPosition(-0.4, 10), 0);
  assert.equal(scrubberRatioToPosition(1.8, 10), 9);
  assert.equal(scrubberRatioToPosition(0.7, 1), 0);
  assert.equal(scrubberRatioToPosition(0.5, 0), 0);
  assert.equal(scrubberRatioToPosition(NaN, 10), 0);

  assert.equal(positionToScrubberRatio(0, 11), 0);
  assert.equal(positionToScrubberRatio(5, 11), 0.5);
  assert.equal(positionToScrubberRatio(10, 11), 1);
  assert.equal(positionToScrubberRatio(0, 1), 0);
  assert.equal(positionToScrubberRatio(0, 1, true), 1);
  assert.equal(positionToScrubberRatio(3, 11, true), 1);
});

test('computeChapterTicks maps tocItems using parts, fragment_idx, or pages and degrades gracefully', () => {
  assert.deepEqual(computeChapterTicks([], 10, 5), []);
  assert.deepEqual(computeChapterTicks(null, 10, 5), []);
  assert.deepEqual(computeChapterTicks([{ title: 'Intro', page: 1 }], 0, 0), []);

  const parts = [
    { page: 1 }, { page: 1 },
    { page: 2 }, { page: 2 },
    { page: 3 },
  ];
  const toc = [
    { title: 'Capítulo 1', page: 1, level: 0 },
    { title: 'Capítulo 2', page: 2, level: 1 },
    { title: 'Epílogo', page: 3, level: 0 },
    { title: '   ', page: 2, level: 0 },
  ];
  const byParts = computeChapterTicks(toc, 5, 3, parts);
  assert.equal(byParts.length, 3);
  assert.deepEqual(byParts.map(t => ({ title: t.title, ratio: t.ratio, level: t.level })), [
    { title: 'Capítulo 1', ratio: 0, level: 0 },
    { title: 'Capítulo 2', ratio: 0.5, level: 1 },
    { title: 'Epílogo', ratio: 1, level: 0 },
  ]);

  const byPages = computeChapterTicks(
    [{ title: 'Inicio', page: 1, level: 0 }, { title: 'Mitad', page: 6, level: 0 }, { title: 'Fin', page: 11, level: 0 }],
    0,
    11,
  );
  assert.deepEqual(byPages.map(t => t.ratio), [0, 0.5, 1]);

  const byFrag = computeChapterTicks(
    [{ title: 'Parte A', fragment_idx: 2, level: 0 }, { title: 'Parte B', fragment_idx: 4, level: 1 }],
    5,
    0,
  );
  assert.deepEqual(byFrag.map(t => t.ratio), [0.5, 1]);
});

test('findChapterAtPosition resolves active chapter by page, fragment, or interpolated ratio', () => {
  const toc = [
    { title: 'Prólogo', page: 1, level: 0 },
    { title: 'Capítulo 1', page: 3, level: 0 },
    { title: 'Sección 1.1', page: 5, level: 1 },
    { title: 'Capítulo 2', page: 8, level: 0 },
  ];
  assert.equal(findChapterAtPosition([], 0, 1), null);
  assert.equal(findChapterAtPosition(toc, 0, 1)?.title, 'Prólogo');
  assert.equal(findChapterAtPosition(toc, 4, 4)?.title, 'Capítulo 1');
  assert.equal(findChapterAtPosition(toc, 10, 6)?.title, 'Sección 1.1');
  assert.equal(findChapterAtPosition(toc, 18, 9)?.title, 'Capítulo 2');
  assert.equal(findChapterAtPosition(toc, 9, null, 10, 10)?.title, 'Capítulo 2');

  const fragToc = [
    { title: 'A', fragment_idx: 0 },
    { title: 'B', fragment_idx: 5 },
  ];
  assert.equal(findChapterAtPosition(fragToc, 3, null)?.title, 'A');
  assert.equal(findChapterAtPosition(fragToc, 6, null)?.title, 'B');
});

test('buildDailyActivityBars pads, slices, normalizes heights and sanitizes values', () => {
  const empty = buildDailyActivityBars([], 14);
  assert.equal(empty.length, 14);
  assert.equal(empty.every(b => b.seconds === 0 && b.heightPct === 0 && b.ratio === 0), true);
  assert.equal(empty.at(-1).isToday, true);
  assert.equal(empty[0].isToday, false);

  const nullBars = buildDailyActivityBars(null, 5);
  assert.equal(nullBars.length, 5);

  const short = buildDailyActivityBars([
    { date: '2026-12-28', seconds: 900, pages: 5 },
    { date: '2026-12-29', seconds: 1800, pages: 12 },
  ], 4);
  assert.equal(short.length, 4);
  assert.equal(short[0].date, '');
  assert.equal(short[1].heightPct, 0);
  assert.deepEqual(short[2], {
    date: '2026-12-28',
    label: '28/12',
    seconds: 900,
    minutes: 15,
    pages: 5,
    ratio: 0.5,
    heightPct: 50,
    isToday: false,
  });
  assert.deepEqual(short[3], {
    date: '2026-12-29',
    label: '29/12',
    seconds: 1800,
    minutes: 30,
    pages: 12,
    ratio: 1,
    heightPct: 100,
    isToday: true,
  });

  const many = Array.from({ length: 30 }, (_, i) => ({
    date: `2026-12-${String(i + 1).padStart(2, '0')}`,
    seconds: i === 29 ? 600 : (i === 0 ? 9999 : 300),
    pages: i === 29 ? 4 : 2,
  }));
  const last14 = buildDailyActivityBars(many, 14);
  assert.equal(last14.length, 14);
  assert.equal(last14[0].date, '2026-12-17');
  assert.equal(last14[13].date, '2026-12-30');
  assert.equal(last14[13].heightPct, 100);
  assert.equal(last14[0].heightPct, 50);

  const sanitized = buildDailyActivityBars([
    { date: '2026-12-28', seconds: -50, pages: -3 },
    { date: '2026-12-29', seconds: NaN, pages: 'bad' },
  ], 2);
  assert.equal(sanitized.every(b => b.seconds === 0 && b.pages === 0 && b.heightPct === 0), true);
});

test('visual selection helpers start, extend, sort and build capped multi-fragment quotes', () => {
  const sel = startVisualSelection(2);
  assert.deepEqual(sel, { anchor: 2, end: 2 });
  assert.deepEqual(startVisualSelection(-3), { anchor: 0, end: 0 });
  assert.deepEqual(startVisualSelection('bad'), { anchor: 0, end: 0 });

  const down = extendVisualSelection(sel, 2, 5);
  assert.deepEqual(down, { anchor: 2, end: 4 });
  assert.deepEqual(sel, { anchor: 2, end: 2 });
  assert.deepEqual(extendVisualSelection(down, 5, 5), { anchor: 2, end: 4 });

  const up = extendVisualSelection(sel, -4, 5);
  assert.deepEqual(up, { anchor: 2, end: 0 });
  assert.deepEqual(getVisualRange(up), { start: 0, end: 2 });
  assert.deepEqual(getVisualRange(down), { start: 2, end: 4 });
  assert.equal(getVisualRange(null), null);
  assert.equal(extendVisualSelection(null, 1, 5), null);

  const parts = [
    { page: 1, text: 'Primera frase.' },
    { page: 1, text: '  Segunda   frase. ' },
    { page: 2, text: 'Tercera frase.' },
    { page: 2, text: '   ' },
    { page: 3, text: 'Cuarta frase.' },
  ];
  assert.deepEqual(buildMultiFragmentQuote(parts, 2, 0), {
    fragment_idx: 0,
    page: 1,
    quote: 'Primera frase. Segunda frase. Tercera frase.',
  });
  assert.deepEqual(buildMultiFragmentQuote(parts, 2, 99), {
    fragment_idx: 2,
    page: 2,
    quote: 'Tercera frase. Cuarta frase.',
  });
  assert.deepEqual(buildMultiFragmentQuote([], 0, 2), {
    fragment_idx: 0,
    page: null,
    quote: '',
  });

  const longParts = Array.from({ length: 10 }, (_, i) => ({
    page: i + 1,
    text: 'a'.repeat(600),
  }));
  const capped = buildMultiFragmentQuote(longParts, 0, 9);
  assert.equal(capped.fragment_idx, 0);
  assert.equal(capped.page, 1);
  assert.equal(capped.quote.length, 4000);
});

test('filterNotesList separates highlights, notes, bookmarks (including legacy prefix) and colors', () => {
  const sample = [
    { id: 'h1', color: 'yellow', quote: 'Solo resaltado', note: '', source: 'user' },
    { id: 'n1', color: 'pink', quote: 'Con nota', note: 'Idea importante', source: 'user' },
    { id: 'b1', color: 'cyan', quote: 'Pasaje marcado', note: 'Repasar luego', source: 'bookmark' },
    { id: 'b2', color: 'cyan', quote: 'Legado', note: 'Marcador · Pág. 4', source: 'user' },
    { id: 'h2', color: 'green', quote: 'Otro resaltado', note: '   ', source: 'user' },
  ];

  assert.equal(isBookmarkAnnotation(sample[0]), false);
  assert.equal(isBookmarkAnnotation(sample[1]), false);
  assert.equal(isBookmarkAnnotation(sample[2]), true);
  assert.equal(isBookmarkAnnotation(sample[3]), true);
  assert.equal(isBookmarkAnnotation({ note: 'marcador clave' }), true);
  assert.equal(isBookmarkAnnotation(null), false);

  assert.deepEqual(filterNotesList(null, { kind: 'all' }), []);
  assert.deepEqual(filterNotesList(sample, { kind: 'all' }).map(a => a.id), ['h1', 'n1', 'b1', 'b2', 'h2']);
  assert.deepEqual(filterNotesList(sample, { kind: 'highlights' }).map(a => a.id), ['h1', 'h2']);
  assert.deepEqual(filterNotesList(sample, { kind: 'notes' }).map(a => a.id), ['n1']);
  assert.deepEqual(filterNotesList(sample, { kind: 'bookmarks' }).map(a => a.id), ['b1', 'b2']);
  assert.deepEqual(filterNotesList(sample, { kind: 'all', color: 'cyan' }).map(a => a.id), ['b1', 'b2']);
  assert.deepEqual(filterNotesList(sample, { kind: 'notes', color: 'pink' }).map(a => a.id), ['n1']);
  assert.deepEqual(filterNotesList(sample, { kind: 'highlights', color: 'pink' }), []);
  assert.deepEqual(filterNotesList(sample, { kind: 'unknown', color: 'all' }).map(a => a.id), ['h1', 'n1', 'b1', 'b2', 'h2']);
});

test('getSpreadPages enforces cover offset, viewport breakpoint, format and odd/even endings', () => {
  const widePdf = { enabled: true, viewportWidth: 1200, kind: 'pdf', textView: false };

  // Cover page stays solo while spread mode remains active
  assert.deepEqual(getSpreadPages(1, 5, widePdf), { active: true, left: 1, right: null, pages: [1] });

  // Interior spreads pair even left with odd right
  assert.deepEqual(getSpreadPages(2, 5, widePdf), { active: true, left: 2, right: 3, pages: [2, 3] });
  assert.deepEqual(getSpreadPages(3, 5, widePdf), { active: true, left: 2, right: 3, pages: [2, 3] });
  assert.deepEqual(getSpreadPages(4, 5, widePdf), { active: true, left: 4, right: 5, pages: [4, 5] });
  assert.deepEqual(getSpreadPages(5, 5, widePdf), { active: true, left: 4, right: 5, pages: [4, 5] });

  // Even total pages leave the final page solo
  assert.deepEqual(getSpreadPages(4, 4, widePdf), { active: true, left: 4, right: null, pages: [4] });
  assert.deepEqual(getSpreadPages(2, 4, widePdf), { active: true, left: 2, right: 3, pages: [2, 3] });

  // Clamping out-of-range page numbers
  assert.deepEqual(getSpreadPages(99, 5, widePdf), { active: true, left: 4, right: 5, pages: [4, 5] });
  assert.deepEqual(getSpreadPages(0, 5, widePdf), { active: true, left: 1, right: null, pages: [1] });

  // Disabled conditions: narrow viewport (< 900px), textView, EPUB, disabled flag, single-page PDF
  assert.deepEqual(getSpreadPages(2, 5, { ...widePdf, viewportWidth: 899 }), { active: false, left: 2, right: null, pages: [2] });
  assert.deepEqual(getSpreadPages(2, 5, { ...widePdf, viewportWidth: 900 }), { active: true, left: 2, right: 3, pages: [2, 3] });
  assert.deepEqual(getSpreadPages(2, 5, { ...widePdf, textView: true }), { active: false, left: 2, right: null, pages: [2] });
  assert.deepEqual(getSpreadPages(2, 5, { ...widePdf, kind: 'epub' }), { active: false, left: 2, right: null, pages: [2] });
  assert.deepEqual(getSpreadPages(2, 5, { ...widePdf, enabled: false }), { active: false, left: 2, right: null, pages: [2] });
  assert.deepEqual(getSpreadPages(1, 1, widePdf), { active: false, left: 1, right: null, pages: [1] });
});

test('stepSpreadPage moves cleanly by spread forward and backward matching desktop parity', () => {
  // Odd total pages: 1, [2-3], [4-5]
  assert.equal(stepSpreadPage(1, 5, 1), 2);
  assert.equal(stepSpreadPage(2, 5, 1), 4);
  assert.equal(stepSpreadPage(3, 5, 1), 4);
  assert.equal(stepSpreadPage(4, 5, 1), 4);
  assert.equal(stepSpreadPage(5, 5, 1), 5);
  assert.equal(stepSpreadPage(5, 5, -1), 2);
  assert.equal(stepSpreadPage(4, 5, -1), 2);
  assert.equal(stepSpreadPage(3, 5, -1), 1);
  assert.equal(stepSpreadPage(2, 5, -1), 1);
  assert.equal(stepSpreadPage(1, 5, -1), 1);

  // Even total pages: 1, [2-3], 4
  assert.equal(stepSpreadPage(1, 4, 1), 2);
  assert.equal(stepSpreadPage(2, 4, 1), 4);
  assert.equal(stepSpreadPage(3, 4, 1), 4);
  assert.equal(stepSpreadPage(4, 4, 1), 4);
  assert.equal(stepSpreadPage(4, 4, -1), 2);

  // Small documents
  assert.equal(stepSpreadPage(1, 3, 1), 2);
  assert.equal(stepSpreadPage(2, 3, 1), 2);
  assert.equal(stepSpreadPage(3, 3, 1), 3);
  assert.equal(stepSpreadPage(3, 3, -1), 1);
  assert.equal(stepSpreadPage(1, 2, 1), 2);
  assert.equal(stepSpreadPage(2, 2, -1), 1);
  assert.equal(stepSpreadPage(1, 1, 1), 1);
  assert.equal(stepSpreadPage(1, 1, -1), 1);
  assert.equal(stepSpreadPage(1, 0, 1), 0);
});

test('jump history records, deduplicates, navigates back/forward and enforces cap of 50', () => {
  let history = createJumpHistory();
  assert.deepEqual(history, { back: [], forward: [], limit: 50 });

  assert.deepEqual(jumpBack(history, 0), { history, position: null });
  assert.deepEqual(jumpForward(history, 0), { history, position: null });

  // Same-position jump is ignored
  assert.equal(recordJump(history, 5, 5), history);
  assert.equal(recordJump(history, -1, 5), history);

  // Record explicit jumps
  history = recordJump(history, 0, 10);
  history = recordJump(history, 10, 25);
  assert.deepEqual(history.back, [0, 10]);
  assert.deepEqual(history.forward, []);

  // Going back pushes current onto forward
  const back1 = jumpBack(history, 25);
  assert.equal(back1.position, 10);
  assert.deepEqual(back1.history.back, [0]);
  assert.deepEqual(back1.history.forward, [25]);

  const back2 = jumpBack(back1.history, 10);
  assert.equal(back2.position, 0);
  assert.deepEqual(back2.history.back, []);
  assert.deepEqual(back2.history.forward, [25, 10]);

  assert.equal(jumpBack(back2.history, 0).position, null);

  // Going forward returns to 10
  const fwd1 = jumpForward(back2.history, 0);
  assert.equal(fwd1.position, 10);
  assert.deepEqual(fwd1.history.back, [0]);
  assert.deepEqual(fwd1.history.forward, [25]);

  // New jump clears forward and deduplicates consecutive identical `from`
  const branched = recordJump(fwd1.history, 10, 40);
  assert.deepEqual(branched.back, [0, 10]);
  assert.deepEqual(branched.forward, []);
  const duped = recordJump(branched, 10, 50);
  assert.deepEqual(duped.back, [0, 10]);

  // Cap at 50 entries
  let capped = createJumpHistory();
  for (let i = 0; i < 65; i++) {
    capped = recordJump(capped, i, i + 1);
  }
  assert.equal(capped.back.length, 50);
  assert.equal(capped.back[0], 15);
  assert.equal(capped.back.at(-1), 64);
});
