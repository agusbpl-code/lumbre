"""Local text-to-speech and optional offline speech recognition."""
import importlib.util
import io
import json
import logging
import os
import re
import shutil
import time
import unicodedata
import wave
from functools import lru_cache
from pathlib import Path
from threading import Lock, Thread
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from xml.sax.saxutils import escape

from books import command

MODEL = Path(os.environ.get('LECTOR_VOSK_MODEL', Path(os.environ.get('LECTOR_DATA', Path.home() / '.local/share/lector-omarchy')) / 'vosk-model-small-es-0.42'))
CLOUD_VOICE = "es-AR-ElenaNeural"
VOICE = os.environ.get('LECTOR_VOICE', 'es-419')
SPEED = os.environ.get('LECTOR_SPEED', '165')
model_lock = Lock()
piper_lock = Lock()
_piper_state_lock = Lock()
_fg_waiters = 0
wake_lock = Lock()
wake_sessions = {}
WAKE_SESSION_TTL = 30.0
WAKE_SESSION_LIMIT = 2
WAKE_WORDS = re.compile(r'\b(?:esper(?:a|ar|en|ame)|(?:ey|ei|eh)[\s,]+(?:lux|luz))\b')
# TODO(wake-v2): reemplazar/complementar Vosk grammar por un modelo ONNX dedicado de
# openWakeWord entrenado para «ey lux» rioplatense (no «jei») para detección instantánea (~80 ms).
WAKE_GRAMMAR = json.dumps([
    'ey lux', 'ey luz', 'ei lux', 'ei luz', 'eh lux', 'eh luz',
    'espera', 'esperame', 'esperen',
    '[unk]',
])
MAX_TRANSCRIBE_PCM_BYTES = 4 * 1024 * 1024
MAX_WAKE_CHUNK_BYTES = 256 * 1024
MAX_CLOUD_SPEECH_CHARS = 5000


def _validate_pcm(pcm, max_bytes):
    if not isinstance(pcm, (bytes, bytearray)):
        raise ValueError('El audio PCM debe ser bytes.')
    if len(pcm) > max_bytes or len(pcm) % 2 != 0:
        raise ValueError('Tamaño de audio PCM inválido.')
    return bytes(pcm) if isinstance(pcm, bytearray) else pcm


def can_listen():
    return bool(MODEL.is_dir() and shutil.which('ffmpeg') and importlib.util.find_spec('vosk'))


def can_wake():
    """Wake detection needs the local model and Vosk, but not FFmpeg."""
    return bool(MODEL.is_dir() and (MODEL / 'am' / 'final.mdl').is_file()
                and (MODEL / 'conf' / 'model.conf').is_file()
                and importlib.util.find_spec('vosk'))


def normalize_words(text):
    decomposed = unicodedata.normalize('NFD', text.lower())
    return ''.join(character for character in decomposed if unicodedata.category(character) != 'Mn')


def contains_wake(text):
    """True when the local recognizer heard «esperá» or «espera»."""
    return bool(WAKE_WORDS.search(normalize_words(text)))


def configured_piper_model():
    if 'LECTOR_PIPER_MODEL' in os.environ:
        return os.environ['LECTOR_PIPER_MODEL']
    data_home = Path(os.environ.get('XDG_DATA_HOME') or Path.home() / '.local/share')
    path = data_home / 'piper/voices/es_AR-daniela-high.onnx'
    return str(path) if path.is_file() else None


@lru_cache(maxsize=1)
def load_piper(model):
    path = Path(model).expanduser().absolute()
    config = path.with_name(path.name + '.json')
    if path.suffix != '.onnx' or not path.is_file() or not config.is_file():
        raise FileNotFoundError
    from piper import PiperVoice
    return PiperVoice.load(str(path), config_path=str(config), use_cuda=False)


class VoiceBusy(Exception):
    pass


def cloud_speech(text):
    if not isinstance(text, str):
        raise ValueError('El texto para la voz online debe ser texto.')
    text = text.strip()
    if not text or len(text) > MAX_CLOUD_SPEECH_CHARS:
        raise ValueError('El texto para la voz online está vacío o es demasiado largo.')
    region = os.environ.get('AZURE_SPEECH_REGION', '').strip()
    key = os.environ.get('AZURE_SPEECH_KEY', '').strip()
    if not key or not re.fullmatch(r'[a-z0-9]+', region):
        raise ValueError('Configurá AZURE_SPEECH_KEY y AZURE_SPEECH_REGION para usar la voz online.')
    ssml = (f'<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" xml:lang="es-AR">'
            f'<voice name="{CLOUD_VOICE}">{escape(text)}</voice></speak>')
    request = Request(f'https://{region}.tts.speech.microsoft.com/cognitiveservices/v1',
                      data=ssml.encode(), headers={
                          'Ocp-Apim-Subscription-Key': key,
                          'Content-Type': 'application/ssml+xml',
                          'X-Microsoft-OutputFormat': 'riff-24khz-16bit-mono-pcm',
                          'User-Agent': 'Lumbre',
                      })
    try:
        with urlopen(request, timeout=20) as response:
            audio = response.read(32 * 1024 * 1024 + 1)
    except HTTPError as exc:
        raise ValueError(f'Azure Speech rechazó la solicitud (HTTP {exc.code}).') from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise ValueError('No se pudo conectar con Azure Speech.') from exc
    if len(audio) > 32 * 1024 * 1024 or not audio.startswith(b'RIFF') or audio[8:12] != b'WAVE':
        raise ValueError('Azure Speech no devolvió audio WAV válido.')
    return audio


def warmup_piper(daemon=True):
    """Opt-in non-blocking preload of the configured Piper model under piper_lock."""
    model = configured_piper_model()
    if not model:
        return None

    def _preload():
        with _piper_state_lock:
            if _fg_waiters > 0 or not piper_lock.acquire(blocking=False):
                return
        try:
            load_piper(model)
        except Exception as exc:
            logging.getLogger(__name__).warning(
                'No se pudo precargar Piper (%s).', type(exc).__name__)
        finally:
            piper_lock.release()

    thread = Thread(target=_preload, name='lumbre-piper-warmup', daemon=daemon)
    thread.start()
    return thread


def speak(text, *, background=False, priority=None, is_prefetch=False):
    global _fg_waiters
    if priority is not None:
        if priority not in ('fg', 'bg'):
            raise ValueError("priority debe ser 'fg' o 'bg'.")
        is_bg = priority == 'bg'
    else:
        is_bg = bool(background or is_prefetch)
    if model := configured_piper_model():
        if is_bg:
            with _piper_state_lock:
                if _fg_waiters > 0 or not piper_lock.acquire(blocking=False):
                    raise VoiceBusy
            acquired = True
        else:
            with _piper_state_lock:
                _fg_waiters += 1
            try:
                acquired = piper_lock.acquire(timeout=0.5)
            finally:
                with _piper_state_lock:
                    _fg_waiters -= 1
        if not acquired:
            logging.getLogger(__name__).warning(
                'Piper está ocupado; se utilizará eSpeak NG.')
        else:
            try:
                voice = load_piper(model)
                audio = io.BytesIO()
                with wave.open(audio, 'wb') as wav:
                    voice.synthesize_wav(text, wav)
                    if not wav.getnframes():
                        raise ValueError
                return audio.getvalue()
            except Exception as exc:
                if is_bg:
                    raise ValueError('Piper no pudo generar la narración para guardar.') from exc
                logging.getLogger(__name__).warning(
                    'Piper no pudo generar audio (%s); se utilizará eSpeak NG.',
                    type(exc).__name__)
            finally:
                piper_lock.release()
    return command(['espeak-ng', '-v', VOICE, '-s', SPEED, '--stdout', '--stdin'], text.encode(), timeout=12)


@lru_cache(maxsize=1)
def load_model():
    from vosk import Model, SetLogLevel
    SetLogLevel(-1)
    return Model(str(MODEL))


def _recognizer(grammar=None):
    from vosk import KaldiRecognizer
    with model_lock:
        model = load_model()
    if grammar is not None:
        return KaldiRecognizer(model, 16000, grammar)
    return KaldiRecognizer(model, 16000)


def _recognize(recognizer, pcm):
    segments = []
    for start in range(0, len(pcm), 8000):
        if recognizer.AcceptWaveform(pcm[start:start + 8000]):
            segments.append(json.loads(recognizer.Result()).get('text', ''))
    segments.append(json.loads(recognizer.FinalResult()).get('text', ''))
    return ' '.join(filter(None, segments))


def transcribe(audio):
    if not can_listen():
        raise ValueError('Instalá el modelo de voz usando ./setup.sh --voz.')
    pcm = command(['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error',
                   '-protocol_whitelist', 'pipe', '-f', 'webm', '-i', 'pipe:0',
                   '-t', '21', '-ac', '1', '-ar', '16000', '-f', 's16le', 'pipe:1'], audio, timeout=15)
    return _recognize(_recognizer(), pcm)


def transcribe_pcm(pcm):
    """Recognize raw 16 kHz mono signed-16 samples without FFmpeg or disk."""
    if not can_wake():
        raise ValueError('Instalá el modelo de voz usando ./setup.sh --voz.')
    pcm = _validate_pcm(pcm, MAX_TRANSCRIBE_PCM_BYTES)
    return _recognize(_recognizer(), pcm)


class WakeSession:
    """One streaming recognizer per explicit listening session."""

    def __init__(self):
        self.recognizer = _recognizer(WAKE_GRAMMAR)
        self.lock = Lock()
        self.used = time.monotonic()

    def feed(self, pcm):
        pcm = _validate_pcm(pcm, MAX_WAKE_CHUNK_BYTES)
        with self.lock:
            self.used = time.monotonic()
            if self.recognizer.AcceptWaveform(pcm):
                text = json.loads(self.recognizer.Result()).get('text', '')
            else:
                text = json.loads(self.recognizer.PartialResult()).get('partial', '')
        return contains_wake(text), text


def _expire_wake_sessions():
    cutoff = time.monotonic() - WAKE_SESSION_TTL
    for session, entry in list(wake_sessions.items()):
        if entry.used < cutoff:
            wake_sessions.pop(session, None)


def wake_feed(session, pcm):
    if not can_wake():
        raise ValueError('Instalá el modelo de voz usando ./setup.sh --voz.')
    if not isinstance(session, str) or not re.fullmatch(r'[0-9a-f]{16,64}', session):
        raise ValueError('Sesión de escucha inválida.')
    with wake_lock:
        _expire_wake_sessions()
        entry = wake_sessions.get(session)
        if entry is None:
            if len(wake_sessions) >= WAKE_SESSION_LIMIT:
                oldest = min(wake_sessions, key=lambda key: wake_sessions[key].used)
                wake_sessions.pop(oldest, None)
            entry = wake_sessions[session] = WakeSession()
        entry.used = time.monotonic()
    return entry.feed(pcm)


def wake_stop(session):
    with wake_lock:
        wake_sessions.pop(session, None)
