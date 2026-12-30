import http.client
import io
import json
import os
import tempfile
import unittest
import wave
from http.server import HTTPServer
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock, patch

import voice
from app import Handler


class WakeTests(unittest.TestCase):
    def setUp(self):
        voice.wake_sessions.clear()
        self.addCleanup(voice.wake_sessions.clear)

    def test_wake_words_normalize_accents_and_boundaries(self):
        self.assertTrue(voice.contains_wake('esperá'))
        self.assertTrue(voice.contains_wake('Espera un momento.'))
        self.assertTrue(voice.contains_wake('ey lux'))
        self.assertTrue(voice.contains_wake('Ey, Lux!'))
        self.assertTrue(voice.contains_wake('ei luz'))
        self.assertTrue(voice.contains_wake('eh lux'))
        self.assertFalse(voice.contains_wake('esperanza'))
        self.assertFalse(voice.contains_wake('desespera'))
        self.assertFalse(voice.contains_wake('ey'))
        self.assertFalse(voice.contains_wake('luz'))
        self.assertFalse(voice.contains_wake('jei lux'))

    def test_wake_sessions_and_pcm_transcription_stay_local(self):
        class Recognizer:
            def AcceptWaveform(self, pcm):
                return True

            def Result(self):
                return '{"text":"espera la pregunta"}'

            def PartialResult(self):
                return '{"partial":"espera"}'

            def FinalResult(self):
                return '{"text":""}'

        class Model:
            pass

        calls = []

        def make_recognizer(model, rate, *extra):
            calls.append((rate, extra))
            return Recognizer()

        fake = SimpleNamespace(
            Model=lambda path: Model(),
            KaldiRecognizer=make_recognizer,
            SetLogLevel=lambda level: None,
        )
        voice.load_model.cache_clear()
        self.addCleanup(voice.load_model.cache_clear)
        with patch.dict('sys.modules', {'vosk': fake}), \
             patch.object(voice, 'can_wake', return_value=True), \
             patch.object(voice, 'command', side_effect=AssertionError('FFmpeg no debe ejecutarse')):
            self.assertEqual(voice.transcribe_pcm(b'\0' * 3200), 'espera la pregunta')
            detected, text = voice.wake_feed('a' * 32, b'\0' * 3200)
            self.assertTrue(detected)
            self.assertIn('espera', text)
            self.assertIn('a' * 32, voice.wake_sessions)
            voice.wake_stop('a' * 32)
            self.assertNotIn('a' * 32, voice.wake_sessions)
        self.assertEqual(calls, [(16000, ()), (16000, (voice.WAKE_GRAMMAR,))])

    def test_wake_rejects_invalid_session_names(self):
        with patch.object(voice, 'can_wake', return_value=True):
            with self.assertRaises(ValueError):
                voice.wake_feed('not-a-session', b'\0' * 3200)

    def test_wake_requires_model_files_and_vosk_without_ffmpeg(self):
        with tempfile.TemporaryDirectory() as directory:
            model = Path(directory)
            with patch.object(voice, 'MODEL', model), \
                 patch.object(voice.importlib.util, 'find_spec', return_value=object()):
                self.assertFalse(voice.can_wake())
                (model / 'am').mkdir()
                (model / 'conf').mkdir()
                (model / 'am' / 'final.mdl').touch()
                (model / 'conf' / 'model.conf').touch()
                self.assertTrue(voice.can_wake())


class PiperTests(unittest.TestCase):
    def setUp(self):
        voice.load_piper.cache_clear()
        self.addCleanup(voice.load_piper.cache_clear)
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.model = directory / 'piper/voices/es_AR-daniela-high.onnx'
        self.config = self.model.with_suffix('.onnx.json')
        self.model.parent.mkdir(parents=True)
        self.model.touch()
        self.config.touch()
        self.enterContext(patch.dict(os.environ, {'XDG_DATA_HOME': str(directory)}))
        os.environ.pop('LECTOR_PIPER_MODEL', None)
        self.espeak = self.enterContext(patch.object(voice, 'command', return_value=b'espeak'))
        self.engine = Mock()
        self.loader = Mock(return_value=self.engine)
        piper = SimpleNamespace(PiperVoice=SimpleNamespace(load=self.loader))
        self.enterContext(patch.dict('sys.modules', {'piper': piper}))

    @staticmethod
    def synthesize(text, wav):
        wav.setparams((1, 2, 22050, 0, 'NONE', 'not compressed'))
        wav.writeframes(b'\1\0' * len(text))

    def test_speak_route_reuses_cpu_model_and_returns_wav(self):
        self.engine.synthesize_wav.side_effect = self.synthesize
        server = self.enterContext(HTTPServer(('127.0.0.1', 0), Handler))
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.02})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        port = server.server_port
        for text in ('Una frase del libro.', 'Una respuesta.'):
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
            try:
                conn.request('POST', '/speak', json.dumps({'text': text}),
                             {'Origin': f'http://127.0.0.1:{port}'})
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(response.getheader('Content-Type'), 'audio/wav')
                with wave.open(io.BytesIO(response.read()), 'rb') as wav:
                    self.assertEqual(wav.getframerate(), 22050)
                    self.assertEqual(wav.readframes(len(text)), b'\1\0' * len(text))
            finally:
                conn.close()
        self.loader.assert_called_once_with(str(self.model), config_path=str(self.config), use_cuda=False)
        self.assertEqual(self.engine.synthesize_wav.call_count, 2)
        self.espeak.assert_not_called()

    def test_busy_piper_falls_back_without_queuing_another_synthesis(self):
        self.engine.synthesize_wav.side_effect = self.synthesize
        completed = Event()

        def request_voice():
            try:
                voice.speak('Fragmento anterior.')
            finally:
                completed.set()

        with voice.piper_lock:
            worker = Thread(target=request_voice)
            worker.start()
            finished_while_busy = completed.wait(2)
        worker.join()
        self.assertTrue(finished_while_busy)
        self.loader.assert_not_called()
        self.espeak.assert_called_once()

    def test_unconfigured_uses_existing_espeak_settings(self):
        self.model.unlink()
        with (patch.object(voice, 'VOICE', 'es'),
              patch.object(voice, 'SPEED', '180')):
            self.assertEqual(voice.speak('á'), b'espeak')
        self.loader.assert_not_called()
        self.espeak.assert_called_once_with(
            ['espeak-ng', '-v', 'es', '-s', '180', '--stdout', '--stdin'], 'á'.encode(), timeout=12)

    def test_empty_override_uses_espeak_even_when_daniela_is_installed(self):
        with patch.dict(os.environ, {'LECTOR_PIPER_MODEL': ''}):
            self.assertEqual(voice.speak('Hola'), b'espeak')
        self.loader.assert_not_called()

    def test_explicit_model_overrides_daniela(self):
        self.engine.synthesize_wav.side_effect = self.synthesize
        other = self.model.with_name('other.onnx')
        other.touch()
        other.with_suffix('.onnx.json').touch()
        with patch.dict(os.environ, {'LECTOR_PIPER_MODEL': str(other)}):
            self.assertEqual(voice.speak('Hola')[:4], b'RIFF')
        self.loader.assert_called_once_with(str(other), config_path=str(other.with_suffix('.onnx.json')),
                                            use_cuda=False)

    def test_missing_sidecar_falls_back_without_loading_piper(self):
        self.config.unlink()
        with self.assertLogs('voice', 'WARNING'):
            self.assertEqual(voice.speak('Hola'), b'espeak')
        self.loader.assert_not_called()

    def test_missing_package_falls_back(self):
        with patch.dict('sys.modules', {'piper': None}), self.assertLogs('voice', 'WARNING'):
            self.assertEqual(voice.speak('Hola'), b'espeak')

    def test_model_load_failure_falls_back(self):
        self.loader.side_effect = RuntimeError('invalid model')
        with self.assertLogs('voice', 'WARNING'):
            self.assertEqual(voice.speak('Hola'), b'espeak')

    def test_synthesis_failure_discards_partial_wav_and_falls_back(self):
        def partial(text, wav):
            self.synthesize(text, wav)
            raise RuntimeError(text)

        self.engine.synthesize_wav.side_effect = partial
        with self.assertLogs('voice', 'WARNING') as logs:
            self.assertEqual(voice.speak('private book text'), b'espeak')
        self.assertNotIn('private book text', '\n'.join(logs.output))

    def test_background_call_raises_voice_busy_when_foreground_waiter_is_queued(self):
        self.engine.synthesize_wav.side_effect = self.synthesize
        with voice._piper_state_lock:
            voice._fg_waiters = 1
        try:
            for kwargs in ({'background': True}, {'priority': 'bg'}, {'is_prefetch': True}):
                with self.assertRaises(voice.VoiceBusy):
                    voice.speak('Prefetch.', **kwargs)
        finally:
            with voice._piper_state_lock:
                voice._fg_waiters = 0
        self.loader.assert_not_called()
        self.espeak.assert_not_called()

        fg_result = {}
        fg_done = Event()

        def run_fg():
            try:
                fg_result['audio'] = voice.speak('Play now.', priority='fg')
            finally:
                fg_done.set()

        with voice.piper_lock:
            fg_thread = Thread(target=run_fg)
            fg_thread.start()
            deadline_event = Event()
            while not fg_done.is_set():
                with voice._piper_state_lock:
                    if voice._fg_waiters > 0:
                        break
                deadline_event.wait(0.005)
            self.assertGreater(voice._fg_waiters, 0)
            with self.assertRaises(voice.VoiceBusy):
                voice.speak('Background.', is_prefetch=True)
        fg_thread.join(timeout=2)
        self.assertTrue(fg_done.is_set())
        self.assertEqual(voice._fg_waiters, 0)
        self.assertIn('audio', fg_result)

    def test_warmup_piper_handles_missing_busy_and_error_safely(self):
        self.model.unlink()
        self.assertIsNone(voice.warmup_piper())
        self.loader.assert_not_called()

        self.model.touch()
        with voice.piper_lock:
            thread = voice.warmup_piper()
            self.assertIsNotNone(thread)
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
        self.loader.assert_not_called()

        self.loader.side_effect = RuntimeError('missing runtime')
        with self.assertLogs('voice', 'WARNING'):
            thread = voice.warmup_piper()
            thread.join(timeout=2)
        self.assertFalse(voice.piper_lock.locked())

        self.loader.side_effect = None
        self.loader.reset_mock()
        thread = voice.warmup_piper()
        thread.join(timeout=2)
        self.loader.assert_called_once_with(str(self.model), config_path=str(self.config), use_cuda=False)
        self.assertFalse(voice.piper_lock.locked())

    def test_speak_rejects_invalid_priority(self):
        with self.assertRaises(ValueError):
            voice.speak('Hola', priority='urgent')
