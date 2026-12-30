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
        with patch.dict(os.environ, {'LECTOR_STT_BACKEND': 'vosk'}), \
             patch.dict('sys.modules', {'vosk': fake}), \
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

    def test_speak_punctuation_only_returns_silent_wav_without_warning_or_espeak(self):
        with self.assertNoLogs('voice', 'WARNING'):
            audio = voice.speak('...')
        with wave.open(io.BytesIO(audio), 'rb') as wav:
            self.assertEqual(wav.getnchannels(), 1)
            self.assertEqual(wav.getsampwidth(), 2)
            self.assertEqual(wav.getframerate(), 22050)
            self.assertEqual(wav.getnframes(), 2205)
            self.assertEqual(wav.readframes(2205), b'\x00\x00' * 2205)
        self.espeak.assert_not_called()

        def empty_synth(_text, wav):
            wav.setparams((1, 2, 22050, 0, 'NONE', 'not compressed'))

        self.engine.synthesize_wav.side_effect = empty_synth
        with self.assertNoLogs('voice', 'WARNING'):
            audio_empty = voice.speak('Hola')
        with wave.open(io.BytesIO(audio_empty), 'rb') as wav:
            self.assertEqual(wav.getnchannels(), 1)
            self.assertEqual(wav.getsampwidth(), 2)
            self.assertEqual(wav.getframerate(), 22050)
            self.assertEqual(wav.getnframes(), 2205)
            self.assertEqual(wav.readframes(2205), b'\x00\x00' * 2205)
        self.espeak.assert_not_called()


class CidRepairTests(unittest.TestCase):
    def test_repair_shifted_cid_text_repairs_islp_and_preserves_normal_lines(self):
        import books

        raw = (
            '(BSFUI\x01+BNFT\x01t\x01%BOJFMB\x018JUUFO\x01t\x015SFWPS\x01)BTUJF\n'
            '3PCFSU 5JCTIJSBOJ t +POBUIBO 5BZMPS\n'
            '\n'
            '"O *OUSPEVDUJPO\n'
            'UP 4UBUJTUJDBM -FBSOJOH\n'
            'XJUI "QQMJDBUJPOT JO 1ZUIPO\n'
            '\n'
            'CHAPTER 1\n'
            'FIGURE 1.3\n'
            'TABLE 2.1\n'
            'First Printing: July 5, 2023\n'
        )
        expected = (
            'Gareth James • Daniela Witten • Trevor Hastie\n'
            'Robert Tibshirani • Jonathan Taylor\n'
            '\n'
            'An Introduction\n'
            'to Statistical Learning\n'
            'with Applications in Python\n'
            '\n'
            'CHAPTER 1\n'
            'FIGURE 1.3\n'
            'TABLE 2.1\n'
            'First Printing: July 5, 2023\n'
        )
        self.assertEqual(books.repair_shifted_cid_text(raw), expected)


class TinyASRTests(unittest.TestCase):
    def _fake_vosk_module(self, calls, result_text='hola desde vosk'):
        class Recognizer:
            def AcceptWaveform(self, pcm):
                return True

            def Result(self):
                return json.dumps({'text': result_text})

            def PartialResult(self):
                return '{"partial":"espera"}'

            def FinalResult(self):
                return '{"text":""}'

        class Model:
            pass

        def make_recognizer(model, rate, *extra):
            calls.append((rate, extra))
            return Recognizer()

        return SimpleNamespace(
            Model=lambda path: Model(),
            KaldiRecognizer=make_recognizer,
            SetLogLevel=lambda level: None,
        )

    def test_tinyasr_transcribe_pcm_uses_json_cli_runtime_dir_and_cleans_temp_file(self):
        with tempfile.TemporaryDirectory() as runtime_dir:
            seen = {}

            def fake_command(args, data=None, timeout=40):
                seen['args'] = args
                seen['timeout'] = timeout
                wav_path = args[-1]
                seen['wav_path'] = wav_path
                seen['existed'] = os.path.exists(wav_path)
                seen['in_runtime'] = Path(wav_path).parent == Path(runtime_dir)
                with wave.open(wav_path, 'rb') as wav:
                    seen['params'] = (wav.getnchannels(), wav.getsampwidth(), wav.getframerate())
                return json.dumps({'text': '  Hola, ¿cómo andás?  '}).encode('utf-8')

            env = {
                'LECTOR_STT_BACKEND': 'auto',
                'LECTOR_TINYASR_MODEL': 'en-es-it-pt',
                'LECTOR_TINYASR_LANGS': 'es,en',
                'LECTOR_TINYASR_THREADS': '2',
                'XDG_RUNTIME_DIR': runtime_dir,
            }
            with patch.dict(os.environ, env, clear=False), \
                 patch.object(voice, 'tinyasr_bin', return_value='/usr/bin/tinyasr'), \
                 patch.object(voice, 'command', side_effect=fake_command):
                self.assertEqual(voice.active_stt_backend(), 'tinyasr')
                self.assertEqual(voice.transcribe_pcm(b'\0' * 3200), 'Hola, ¿cómo andás?')

            self.assertEqual(seen['args'][:-1], [
                '/usr/bin/tinyasr', 'transcribe', '--json',
                '--model', 'en-es-it-pt',
                '--language', 'es', '--language', 'en',
                '--threads', '2',
            ])
            self.assertEqual(seen['timeout'], 30)
            self.assertTrue(seen['existed'])
            self.assertTrue(seen['in_runtime'])
            self.assertEqual(seen['params'], (1, 2, 16000))
            self.assertFalse(os.path.exists(seen['wav_path']))

    def test_tinyasr_transcribe_webm_uses_ffmpeg_then_tinyasr_and_cleans_on_error(self):
        with tempfile.TemporaryDirectory() as runtime_dir:
            wav_paths = []

            def fake_command(args, data=None, timeout=40):
                if args[0] == 'ffmpeg':
                    return b'\0' * 3200
                wav_paths.append(args[-1])
                raise ValueError('tinyasr no pudo procesar el archivo o el audio.')

            env = {'LECTOR_STT_BACKEND': 'tinyasr', 'XDG_RUNTIME_DIR': runtime_dir}
            with patch.dict(os.environ, env, clear=False), \
                 patch.object(voice, 'tinyasr_bin', return_value='/usr/bin/tinyasr'), \
                 patch.object(voice.shutil, 'which', side_effect=lambda name: '/usr/bin/ffmpeg' if name == 'ffmpeg' else None), \
                 patch.object(voice, '_can_vosk', return_value=False), \
                 patch.object(voice, 'command', side_effect=fake_command):
                self.assertTrue(voice.can_listen())
                with self.assertRaises(ValueError):
                    voice.transcribe(b'webm-bytes')
            self.assertEqual(len(wav_paths), 1)
            self.assertFalse(os.path.exists(wav_paths[0]))

    def test_auto_falls_back_to_vosk_when_tinyasr_missing(self):
        calls = []
        fake_vosk = self._fake_vosk_module(calls)
        voice.load_model.cache_clear()
        self.addCleanup(voice.load_model.cache_clear)
        with patch.dict(os.environ, {'LECTOR_STT_BACKEND': 'auto'}, clear=False), \
             patch.dict('sys.modules', {'vosk': fake_vosk}), \
             patch.object(voice, 'tinyasr_bin', return_value=None), \
             patch.object(voice, '_can_vosk', return_value=True), \
             patch.object(voice, 'can_wake', return_value=True):
            self.assertEqual(voice.active_stt_backend(), 'vosk')
            self.assertEqual(voice.transcribe_pcm(b'\0' * 3200), 'hola desde vosk')
        self.assertEqual(calls, [(16000, ())])

    def test_auto_falls_back_to_vosk_when_tinyasr_fails_or_returns_bad_json(self):
        calls = []
        fake_vosk = self._fake_vosk_module(calls)
        voice.load_model.cache_clear()
        self.addCleanup(voice.load_model.cache_clear)
        for side_effect in (ValueError('fallo tinyasr'), b'not-json', b'{"text": 123}'):
            calls.clear()
            with self.subTest(side_effect=side_effect), \
                 patch.dict(os.environ, {'LECTOR_STT_BACKEND': 'auto'}, clear=False), \
                 patch.dict('sys.modules', {'vosk': fake_vosk}), \
                 patch.object(voice, 'tinyasr_bin', return_value='/usr/bin/tinyasr'), \
                 patch.object(voice, 'can_wake', return_value=True), \
                 patch.object(voice, 'command', side_effect=side_effect if isinstance(side_effect, Exception) else None,
                              return_value=None if isinstance(side_effect, Exception) else side_effect), \
                 self.assertLogs('voice', 'WARNING'):
                self.assertEqual(voice.transcribe_pcm(b'\0' * 3200), 'hola desde vosk')
            self.assertEqual(calls, [(16000, ())])

    def test_explicit_backend_overrides(self):
        calls = []
        fake_vosk = self._fake_vosk_module(calls)
        voice.load_model.cache_clear()
        self.addCleanup(voice.load_model.cache_clear)
        with patch.dict(os.environ, {'LECTOR_STT_BACKEND': 'vosk'}, clear=False), \
             patch.dict('sys.modules', {'vosk': fake_vosk}), \
             patch.object(voice, 'tinyasr_bin', return_value='/usr/bin/tinyasr'), \
             patch.object(voice, '_can_vosk', return_value=True), \
             patch.object(voice, 'can_wake', return_value=True), \
             patch.object(voice, 'command', side_effect=AssertionError('tinyasr no debe ejecutarse')):
            self.assertEqual(voice.active_stt_backend(), 'vosk')
            self.assertEqual(voice.transcribe_pcm(b'\0' * 3200), 'hola desde vosk')

        with patch.dict(os.environ, {'LECTOR_STT_BACKEND': 'tinyasr'}, clear=False), \
             patch.dict('sys.modules', {'vosk': fake_vosk}), \
             patch.object(voice, 'tinyasr_bin', return_value='/usr/bin/tinyasr'), \
             patch.object(voice, 'can_wake', return_value=True), \
             patch.object(voice, 'command', side_effect=ValueError('boom')):
            self.assertEqual(voice.active_stt_backend(), 'tinyasr')
            with self.assertRaises(ValueError):
                voice.transcribe_pcm(b'\0' * 3200)

    def test_wake_session_still_uses_vosk_grammar_when_tinyasr_forced(self):
        calls = []
        fake_vosk = self._fake_vosk_module(calls, result_text='ey lux')
        voice.wake_sessions.clear()
        self.addCleanup(voice.wake_sessions.clear)
        voice.load_model.cache_clear()
        self.addCleanup(voice.load_model.cache_clear)
        with patch.dict(os.environ, {'LECTOR_STT_BACKEND': 'tinyasr'}, clear=False), \
             patch.dict('sys.modules', {'vosk': fake_vosk}), \
             patch.object(voice, 'can_wake', return_value=True), \
             patch.object(voice, 'command', side_effect=AssertionError('tinyasr no debe usarse para wake')):
            detected, text = voice.wake_feed('b' * 32, b'\0' * 3200)
            self.assertTrue(detected)
            self.assertEqual(text, 'ey lux')
            voice.wake_stop('b' * 32)
        self.assertEqual(calls, [(16000, (voice.WAKE_GRAMMAR,))])

    def test_config_endpoint_exposes_stt_backend(self):
        server = self.enterContext(HTTPServer(('127.0.0.1', 0), Handler))
        server.auth = SimpleNamespace(status=lambda: {'connected': False})
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.02})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        port = server.server_port
        with patch('app.active_stt_backend', return_value='tinyasr'):
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
            try:
                conn.request('GET', '/config', headers={'Origin': f'http://127.0.0.1:{port}'})
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                payload = json.loads(response.read().decode('utf-8'))
            finally:
                conn.close()
        self.assertEqual(payload['stt_backend'], 'tinyasr')

    def test_ask_supports_ephemeral_page_text_and_respects_saved_provider(self):
        import app as app_mod
        import db as db_mod
        server = self.enterContext(HTTPServer(('127.0.0.1', 0), Handler))
        server.auth = SimpleNamespace(status=lambda: {'connected': False})
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.02})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        port = server.server_port

        seen = {}

        class FakeProvider:
            def answer(self, question, excerpts, history, model=None):
                seen['question'] = question
                seen['excerpts'] = excerpts
                seen['model'] = model
                return 'Respuesta desde proveedor guardado.'

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / 'test.db'
            db_mod.initialize(db_path)
            try:
                with patch.object(app_mod, 'DB_PATH', db_path), \
                     patch.object(app_mod, 'provider', side_effect=lambda name, auth=None: seen.setdefault('provider', name) and FakeProvider()):
                    with app_mod.database() as conn:
                        app_mod._set_provider_settings(conn, provider_name='gemini', model='gemini-2.5-flash')
                    conn_http = http.client.HTTPConnection('127.0.0.1', port, timeout=3)
                    try:
                        body = json.dumps({
                            'id': 'comprobante-cli.pdf',
                            'position': 0,
                            'question': 'resumen',
                            'page_text': 'Comprobante de pago por $15000.',
                            'title': 'comprobante.pdf',
                        })
                        conn_http.request('POST', '/ask', body, {
                            'Origin': f'http://127.0.0.1:{port}',
                            'Content-Type': 'application/json',
                        })
                        response = conn_http.getresponse()
                        self.assertEqual(response.status, 200)
                        payload = json.loads(response.read().decode('utf-8'))
                    finally:
                        conn_http.close()
            finally:
                db_mod.close_all(db_path)

        self.assertEqual(payload['answer'], 'Respuesta desde proveedor guardado.')
        self.assertEqual(seen['provider'], 'gemini')
        self.assertEqual(seen['model'], 'gemini-2.5-flash')
        self.assertEqual(seen['question'], 'resumen')
        self.assertIn('15000', str(seen['excerpts']))

    def test_visible_page_text_has_priority_and_aligns_epub_context(self):
        import providers as providers_mod
        epub = {
            'id': 'hijacking-btc',
            'title': 'Hijacking Bitcoin',
            'kind': 'epub',
            'parts': [
                {'page': 1, 'text': 'Table of contents'},
                {'page': 2, 'text': 'Introduction The past thirteen years of my life trying to make Bitcoin money.'},
                {'page': 6, 'text': "It's a painful read, to be sure."},
            ],
        }
        visible = 'Introduction\nThe past thirteen years of my life have been spent trying to make Bitcoin.'
        excerpts = providers_mod.context(
            epub,
            1,
            'que dice la primera palabra de esta pagina',
            visible_page_text=visible,
            visible_page_num=16,
            book_meta={'id': 'hijacking-btc', 'title': 'Hijacking Bitcoin', 'kind': 'epub'},
        )
        self.assertTrue(excerpts.startswith('--- Página visible actualmente en pantalla (Pág. 16 de «Hijacking Bitcoin»'))
        self.assertIn('Introduction\nThe past thirteen years', excerpts)
        self.assertIn('--- Contexto adicional del libro ---', excerpts)

    def test_mcp_read_pages_and_get_toc(self):
        import db as db_mod
        import mcp_server
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            db_path = base / 'library.sqlite3'
            mem_dir = base / 'memory'
            nbs_dir = base / 'notebooks'
            mem_dir.mkdir()
            nbs_dir.mkdir()
            db_mod.initialize(db_path)
            try:
                book = {
                    'title': 'Demo Book',
                    'kind': 'pdf',
                    'pages': 2,
                    'parts': [
                        {'page': 1, 'text': 'Page one hello world'},
                        {'page': 2, 'text': 'Page two chapter end'},
                    ],
                    'toc': [{'title': 'Chapter 1', 'page': 1}],
                }
                with db_mod.connection(db_path) as conn:
                    conn.execute(
                        'INSERT INTO books (id, book, position) VALUES (?, ?, ?)',
                        ('demo1234', json.dumps(book), 0),
                    )
                    conn.commit()
                res_pages = mcp_server.call_tool(
                    'read_pages',
                    {'book_id': 'demo1234', 'from_page': 1, 'to_page': 2},
                    data_dir=base, memory_dir=mem_dir, notebooks_dir=nbs_dir,
                )
                self.assertFalse(res_pages.get('isError'))
                payload_pages = json.loads(res_pages['content'][0]['text'])
                self.assertEqual(len(payload_pages['pages']), 2)
                self.assertIn('Page one', payload_pages['pages'][0]['text'])

                res_toc = mcp_server.call_tool(
                    'get_toc',
                    {'book_id': 'demo1234'},
                    data_dir=base, memory_dir=mem_dir, notebooks_dir=nbs_dir,
                )
                self.assertFalse(res_toc.get('isError'))
                payload_toc = json.loads(res_toc['content'][0]['text'])
                self.assertEqual(payload_toc['toc'], [{'title': 'Chapter 1', 'page': 1}])
            finally:
                db_mod.close_all(db_path)
