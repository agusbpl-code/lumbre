import { initial, transition } from './flow.mjs';

const $ = id => document.getElementById(id);
const labels = { paused: 'En pausa', reading: 'Leyendo', question: 'Lectura interrumpida',
  listening: 'Escuchando', transcribing: 'Transcribiendo', thinking: 'Preparando respuesta',
  answering: 'Respondiendo', finished: 'Lectura finalizada' };
const providers = { mock: 'Modo de prueba', chatgpt: 'ChatGPT', api: 'API de OpenAI' };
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
let loadVersion = 0;
let provider = localStorage.getItem('provider') || 'mock';
if (!Object.hasOwn(providers, provider)) provider = 'mock';

async function request(path, options = {}) {
  const result = await fetch(path, options);
  if (!result.ok) {
    const error = await result.json();
    throw new Error(error.error || 'La operación falló.');
  }
  return result;
}

const get = async path => (await request(path)).json();
const post = (path, data) => request(path, { method: 'POST', body: JSON.stringify(data),
  headers: { 'Content-Type': 'application/json' } });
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
  if (old.position !== next.position || ['pause', 'interrupt', 'ended'].includes(event.type)) save();
  if (next.mode === 'reading') say(book.parts[next.position].text, next.epoch);
  if (next.mode === 'answering') say(answer, next.epoch);
  return true;
}

function save() {
  if (!book) return;
  const data = { id: book.id, position: state.position };
  queue = queue.catch(() => {}).then(() => post('/progress', data)).catch(() => {
    message('No se pudo guardar el progreso.');
  });
}

function fail(error, epoch) {
  if (state.epoch !== epoch) return;
  dispatch({ type: 'failed', epoch });
  message(error.message);
}

async function say(text, epoch) {
  controller = new AbortController();
  try {
    const response = await request('/speak', { method: 'POST', signal: controller.signal,
      body: JSON.stringify({ text }), headers: { 'Content-Type': 'application/json' } });
    const wav = await response.blob();
    if (state.epoch !== epoch) return;
    audioUrl = URL.createObjectURL(wav);
    audio = new Audio(audioUrl);
    audio.onended = () => dispatch({ type: 'ended', epoch });
    audio.onerror = () => fail(new Error('No se pudo reproducir la voz local.'), epoch);
    await audio.play();
  } catch (error) { fail(error, epoch); }
}

function drawDocument(part) {
  const key = `${book.id}/${part.page}/${textView}`;
  const container = $('document');
  if (key !== pageKey) {
    pageKey = key;
    container.replaceChildren();
    container.scrollTop = 0;
    if (book.kind === 'pdf' && !textView) {
      const image = document.createElement('img');
      image.src = `/books/${book.id}/page/${part.page}`;
      image.alt = `Página ${part.page} del PDF`;
      image.onerror = () => { if (pageKey === key) message('No se pudo mostrar la página.'); };
      container.append(image);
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
  container.querySelector('.active')?.classList.remove('active');
  container.querySelector(`[data-part="${state.position}"]`)?.classList.add('active');
}

function draw() {
  if (!book) return;
  const part = book.parts[state.position];
  $('title').textContent = book.title;
  $('format').textContent = { demo: 'Libro de muestra', pdf: 'PDF', epub: 'EPUB' }[book.kind];
  $('view').hidden = book.kind !== 'pdf';
  $('view').textContent = textView ? 'Ver página' : 'Ver texto';
  $('page').textContent = `${part.page} / ${book.pages}`;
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
    list.append(item);
  }
  list.scrollTop = list.scrollHeight;
}

async function load(id) {
  const version = ++loadVersion;
  if (book) dispatch({ type: 'pause' });
  await queue;
  const result = await get('/books/' + id);
  if (version !== loadVersion) return;
  book = result;
  textView = false;
  $('library').value = id;
  $('input').value = '';
  turns = [];
  drawTurns();
  dispatch({ type: 'load', position: result.position, size: result.parts.length });
  localStorage.setItem('book', id);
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
    const mic = await navigator.mediaDevices.getUserMedia({ audio: {
      echoCancellation: true, noiseSuppression: true, autoGainControl: true,
    } });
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
    const response = await request('/ask', { method: 'POST', signal: controller.signal,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id: book.id, position, provider, question,
        history: turns.slice(-4).map(turn => ({ question: turn.question, answer: turn.answer.slice(0, 600) })) }) });
    const reply = await response.json();
    if (state.epoch !== epoch) return;
    answer = reply.answer;
    turns.push({ question, answer });
    $('input').value = '';
    drawTurns();
    dispatch({ type: 'answer', epoch });
  } catch (error) { fail(error, epoch); }
};

function move(direction) {
  const page = book.parts[state.position].page;
  let part = state.position;
  while (part >= 0 && part < book.parts.length && book.parts[part].page === page) part += direction;
  if (part < 0 || part >= book.parts.length) return;
  while (part > 0 && book.parts[part - 1].page === book.parts[part].page) part--;
  dispatch({ type: 'seek', position: part });
}

async function refreshConfig() {
  config = await get('/config');
  const account = config.chatgpt;
  $('account').textContent = account.error || (account.connected ? account.email || 'Cuenta conectada' : 'Cuenta sin vincular.');
  $('login').hidden = !account.available || account.connected;
  $('logout').hidden = !account.connected;
  $('voice').textContent = config.voice ? 'Transcripción local habilitada. El navegador aplica cancelación de eco si está disponible.' :
    'Para habilitar el micrófono, ejecutá ./setup.sh --voz y reiniciá el lector.';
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
$('library').onchange = event => load(event.target.value).catch(error => message(error.message));
$('file').onchange = async event => {
  const file = event.target.files[0];
  if (!file) return;
  event.target.value = '';
  message('');
  $('file').disabled = true;
  try {
    const { id } = await (await request('/import', { method: 'POST', body: file,
      headers: { 'X-Book-Name': encodeURIComponent(file.name) } })).json();
    await listBooks(id);
  } catch (error) { message(error.message); }
  finally { $('file').disabled = false; }
};

document.addEventListener('keydown', event => {
  if (event.repeat || event.ctrlKey || event.altKey || event.metaKey || $('preferences').open ||
      event.target.closest('input, textarea, select')) return;
  if (event.code === 'Space' && !event.target.closest('button, a')) { event.preventDefault(); toggle(); }
  if (event.code === 'KeyQ') { event.preventDefault(); interrupt(); }
});

Promise.all([listBooks(localStorage.getItem('book')), refreshConfig()]).catch(error => message(error.message));
