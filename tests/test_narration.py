import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import narration


class NarrationCacheTests(TestCase):
    def test_prefetch_save_and_reopen_with_same_voice(self):
        with TemporaryDirectory() as directory, patch.object(
                narration, 'configured_piper_model', return_value=None), patch.object(
                narration, 'speak', side_effect=lambda text, **_: b'RIFF' + text.encode()) as synthesize:
            root = Path(directory) / 'narration'
            cache = narration.NarrationCache(root)

            cache.clip('book', 0, 'Primero.', 'prefetch', 2)
            self.assertFalse(root.exists())
            self.assertEqual(cache.clip('book', 0, 'Primero.', 'play', 2), b'RIFFPrimero.')
            cache.clip('book', 0, 'Primero.', 'save', 2)
            self.assertFalse(cache.saved('book'))
            cache.clip('book', 1, 'Segundo.', 'save', 2)

            reopened = narration.NarrationCache(root)
            self.assertTrue(reopened.saved('book'))
            self.assertEqual(reopened.clip('book', 1, 'Segundo.', 'play', 2), b'RIFFSegundo.')
            self.assertEqual(synthesize.call_count, 2)
            with patch.object(narration, 'SPEED', '205'):
                self.assertFalse(reopened.saved('book'))
                reopened.clip('book', 1, 'Segundo.', 'play', 2)
            self.assertEqual(synthesize.call_count, 3)

    def test_prepared_cloud_audio_survives_reopen_and_is_separate(self):
        with TemporaryDirectory() as directory, patch.object(
                narration, 'cloud_speech', return_value=b'RIFFcloud') as cloud, patch.object(
                narration, 'speak', return_value=b'RIFFlocal'):
            root = Path(directory)
            cache = narration.NarrationCache(root)
            cache.clip('book', 0, 'Hola.', 'prepare', 1, 'cloud')
            reopened = narration.NarrationCache(root)
            self.assertEqual(reopened.clip('book', 0, 'Hola.', 'play', 1, 'cloud'), b'RIFFcloud')
            self.assertEqual(reopened.clip('book', 0, 'Hola.', 'play', 1), b'RIFFlocal')
            reopened.clip('book', 0, 'Hola.', 'save', 1, 'cloud')
            self.assertTrue(reopened.saved('book', 'cloud'))
            self.assertFalse(reopened.saved('book'))
            cloud.assert_called_once_with('Hola.')

    def test_ram_hit_avoids_disk_read_bytes(self):
        with TemporaryDirectory() as directory, patch.object(
                narration, 'configured_piper_model', return_value=None), patch.object(
                narration, 'speak', return_value=b'RIFFram'):
            root = Path(directory) / 'narration'
            cache = narration.NarrationCache(root)
            self.assertEqual(cache.clip('book', 0, 'Hola.', 'prefetch', 1), b'RIFFram')
            with patch.object(Path, 'read_bytes', side_effect=AssertionError('should not read disk')):
                self.assertEqual(cache.cached_audio('book', 0), b'RIFFram')
                self.assertEqual(cache.clip('book', 0, 'Hola.', 'play', 1), b'RIFFram')
            cache.shutdown(wait=True)

    def test_clip_waits_for_inflight_prefetch_and_coalesces_synthesis(self):
        started = threading.Event()
        release = threading.Event()
        calls = 0
        calls_lock = threading.Lock()

        def synth(text, **_kwargs):
            nonlocal calls
            with calls_lock:
                calls += 1
            started.set()
            release.wait(timeout=5)
            return b'RIFF' + text.encode()

        with TemporaryDirectory() as directory, patch.object(
                narration, 'configured_piper_model', return_value=None), patch.object(
                narration, 'speak', side_effect=synth):
            root = Path(directory) / 'narration'
            cache = narration.NarrationCache(root)
            try:
                scheduled = cache.prefetch('book', 'local', [(0, 'Coalesce.')], synth)
                self.assertEqual(scheduled, [0])
                self.assertTrue(started.wait(timeout=5))

                result = {}

                def run_clip():
                    result['audio'] = cache.clip('book', 0, 'Coalesce.', 'play', 1)

                waiter = threading.Thread(target=run_clip)
                waiter.start()
                self.assertTrue(waiter.is_alive())
                release.set()
                waiter.join(timeout=5)
                self.assertFalse(waiter.is_alive())
                self.assertEqual(result['audio'], b'RIFFCoalesce.')
                self.assertEqual(calls, 1)
            finally:
                release.set()
                cache.shutdown(wait=True)

    def test_clip_unblocks_and_synthesizes_when_prefetch_fails(self):
        started = threading.Event()
        release = threading.Event()

        def failing_synth(_text):
            started.set()
            release.wait(timeout=5)
            raise RuntimeError('boom')

        with TemporaryDirectory() as directory, patch.object(
                narration, 'configured_piper_model', return_value=None), patch.object(
                narration, 'speak', return_value=b'RIFFfallback') as fallback:
            root = Path(directory) / 'narration'
            cache = narration.NarrationCache(root)
            try:
                cache.prefetch('book', 'local', [(0, 'Retry.')], failing_synth)
                self.assertTrue(started.wait(timeout=5))

                result = {}

                def run_clip():
                    result['audio'] = cache.clip('book', 0, 'Retry.', 'play', 1)

                waiter = threading.Thread(target=run_clip)
                waiter.start()
                release.set()
                waiter.join(timeout=5)
                self.assertFalse(waiter.is_alive())
                self.assertEqual(result['audio'], b'RIFFfallback')
                fallback.assert_called_once()
                self.assertEqual(cache._inflight, {})
            finally:
                release.set()
                cache.shutdown(wait=True)
