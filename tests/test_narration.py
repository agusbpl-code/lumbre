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

    def test_recent_cache_evicts_oldest_when_byte_cap_exceeded(self):
        with TemporaryDirectory() as directory:
            cache = narration.NarrationCache(Path(directory) / 'narration', max_recent=10, max_recent_bytes=10)
            try:
                p0, p1, p2 = Path('0.wav'), Path('1.wav'), Path('2.wav')
                cache._store_recent(p0, b'0123')
                cache._store_recent(p1, b'4567')
                self.assertEqual(cache._recent_bytes, 8)
                self.assertEqual(cache._get_recent(p0), b'0123')
                cache._store_recent(p2, b'89ab')
                self.assertNotIn(p1, cache.recent)
                self.assertEqual(list(cache.recent.keys()), [p0, p2])
                self.assertEqual(cache._recent_bytes, 8)
                cache._store_recent(p0, b'xyz')
                self.assertEqual(cache._recent_bytes, 7)
            finally:
                cache.shutdown(wait=True)

    def test_recent_cache_skips_oversized_entry_without_retaining(self):
        with TemporaryDirectory() as directory, patch.object(
                narration, 'configured_piper_model', return_value=None), patch.object(
                narration, 'speak', return_value=b'x' * 9):
            cache = narration.NarrationCache(Path(directory) / 'narration', max_recent=10, max_recent_bytes=8)
            try:
                p0, p1 = Path('0.wav'), Path('1.wav')
                cache._store_recent(p0, b'abcd')
                cache._store_recent(p1, b'123456789')
                self.assertIn(p0, cache.recent)
                self.assertNotIn(p1, cache.recent)
                self.assertEqual(cache._recent_bytes, 4)
                cache._store_recent(p0, b'123456789')
                self.assertEqual(cache.recent, {})
                self.assertEqual(cache._recent_bytes, 0)
                audio = cache.clip('book', 0, 'Big.', 'prefetch', 1)
                self.assertEqual(audio, b'x' * 9)
                self.assertEqual(cache.recent, {})
                self.assertEqual(cache._recent_bytes, 0)
            finally:
                cache.shutdown(wait=True)

    def test_folder_memoizes_with_ttl_and_invalidates_on_profile_change(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            model_a = root / 'a.onnx'
            model_b = root / 'b.onnx'
            for model in (model_a, model_b):
                model.write_bytes(b'm')
                model.with_name(model.name + '.json').write_bytes(b'{}')
            cache = narration.NarrationCache(root / 'narration')
            clock = [100.0]
            real_stat = Path.stat
            try:
                with patch.object(narration.time, 'monotonic', side_effect=lambda: clock[0]), \
                     patch.object(narration, 'configured_piper_model', return_value=str(model_a)) as get_model, \
                     patch.object(Path, 'stat', autospec=True, side_effect=real_stat) as stat_spy:
                    f1 = cache.folder('book')
                    f2 = cache.folder('book')
                    self.assertEqual(f1, f2)
                    self.assertEqual(stat_spy.call_count, 2)

                    with patch.object(narration, 'SPEED', '210'):
                        f_speed = cache.folder('book')
                    self.assertNotEqual(f1, f_speed)
                    self.assertEqual(stat_spy.call_count, 4)

                    get_model.return_value = str(model_b)
                    f_model = cache.folder('book')
                    self.assertNotEqual(f1, f_model)
                    self.assertEqual(stat_spy.call_count, 6)

                    get_model.return_value = str(model_a)
                    clock[0] += cache.PROFILE_TTL + 0.1
                    f_after_ttl = cache.folder('book')
                    self.assertEqual(f1, f_after_ttl)
                    self.assertEqual(stat_spy.call_count, 8)
            finally:
                cache.shutdown(wait=True)

    def test_prefetch_submit_failure_cleans_inflight_and_unblocks_clip(self):
        with TemporaryDirectory() as directory, patch.object(
                narration, 'configured_piper_model', return_value=None), patch.object(
                narration, 'speak', return_value=b'RIFFrecovered') as speak_mock:
            root = Path(directory) / 'narration'
            cache = narration.NarrationCache(root)
            try:
                with patch.object(cache._executor, 'submit', side_effect=RuntimeError('pool down')):
                    scheduled = cache.prefetch('book', 'local', [(0, 'Hola.')], lambda t: b'RIFF' + t.encode())
                self.assertEqual(scheduled, [])
                self.assertEqual(cache._inflight, {})
                audio = cache.clip('book', 0, 'Hola.', 'play', 1)
                self.assertEqual(audio, b'RIFFrecovered')
                speak_mock.assert_called_once()
            finally:
                cache.shutdown(wait=True)

    def test_play_mode_local_audio_is_cached_in_ram_lru(self):
        with TemporaryDirectory() as directory, patch.object(
                narration, 'configured_piper_model', return_value=None), patch.object(
                narration, 'speak', side_effect=lambda text, **_: b'RIFF' + text.encode()) as speak_mock:
            root = Path(directory) / 'narration'
            cache = narration.NarrationCache(root)
            try:
                first = cache.clip('book', 0, 'Replay.', 'play', 1)
                second = cache.clip('book', 0, 'Replay.', 'play', 1)
                self.assertEqual(first, b'RIFFReplay.')
                self.assertEqual(second, b'RIFFReplay.')
                self.assertEqual(speak_mock.call_count, 1)
                self.assertFalse(root.exists())
                with patch.object(Path, 'read_bytes', side_effect=AssertionError('should hit RAM LRU')):
                    self.assertEqual(cache.cached_audio('book', 0), b'RIFFReplay.')
            finally:
                cache.shutdown(wait=True)

    def test_clear_empties_recent_and_wakes_inflight_waiters(self):
        with TemporaryDirectory() as directory:
            cache = narration.NarrationCache(Path(directory) / 'narration')
            try:
                p0 = Path('0.wav')
                cache._store_recent(p0, b'RIFF1234')
                ev = threading.Event()
                cache._inflight[Path('1.wav')] = ev
                self.assertEqual(cache._recent_bytes, 8)
                cache.clear()
                self.assertEqual(cache.recent, {})
                self.assertEqual(cache._recent_bytes, 0)
                self.assertEqual(cache._inflight, {})
                self.assertTrue(ev.is_set())
            finally:
                cache.shutdown(wait=True)

    def test_cloud_prefetch_serializes_and_coalesces_with_clip_without_deadlock(self):
        started = threading.Event()
        release = threading.Event()
        active = 0
        max_active = 0
        calls = 0
        counter_lock = threading.Lock()

        def cloud_synth(text):
            nonlocal active, max_active, calls
            with counter_lock:
                calls += 1
                active += 1
                max_active = max(max_active, active)
            if text == 'Primero.':
                started.set()
                release.wait(timeout=5)
            with counter_lock:
                active -= 1
            return b'RIFFcloud-' + text.encode()

        with TemporaryDirectory() as directory, patch.object(
                narration, 'cloud_speech', side_effect=cloud_synth):
            root = Path(directory) / 'narration'
            cache = narration.NarrationCache(root, prefetch_workers=2)
            try:
                scheduled = cache.prefetch(
                    'book', 'cloud', [(0, 'Primero.'), (1, 'Segundo.')], cloud_synth
                )
                self.assertEqual(scheduled, [0, 1])
                self.assertTrue(started.wait(timeout=5))

                result = {}

                def run_clip():
                    result['audio'] = cache.clip('book', 0, 'Primero.', 'play', 2, 'cloud')

                waiter = threading.Thread(target=run_clip)
                waiter.start()
                release.set()
                waiter.join(timeout=5)
                self.assertFalse(waiter.is_alive())
                self.assertEqual(result['audio'], b'RIFFcloud-Primero.')
                cache.shutdown(wait=True)
                self.assertEqual(max_active, 1)
                self.assertEqual(calls, 2)
            finally:
                release.set()
                cache.shutdown(wait=True)
