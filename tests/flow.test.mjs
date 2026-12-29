import test from 'node:test';
import assert from 'node:assert/strict';
import {
  initial,
  transition as step,
  clampSpeed,
  estimateReadingMinutes,
  normalizeColor,
  getPrefetchPages,
  findPageStartPosition,
  filterAnnotationsForPage,
  buildPageImageUrl,
  isEditableTarget,
  normalizeAnnotationRects,
  normalizeAction,
  planAgentActions,
  describeAction,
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
