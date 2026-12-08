import test from 'node:test';
import assert from 'node:assert/strict';
import { initial, transition as step } from '../web/flow.mjs';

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
