export const initial = Object.freeze({ mode: 'paused', position: 0, size: 0, epoch: 0 });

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
