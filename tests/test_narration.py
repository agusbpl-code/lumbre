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
