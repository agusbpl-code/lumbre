"""Bounded per-session audio and explicitly saved document narration."""
import hashlib
import json
import os
import tempfile
from collections import OrderedDict
from pathlib import Path
from threading import Lock

from voice import CLOUD_VOICE, SPEED, VOICE, cloud_speech, configured_piper_model, speak


class NarrationCache:
    def __init__(self, directory):
        self.directory = directory
        self.recent = OrderedDict()
        self.lock = Lock()
        self.cloud_lock = Lock()

    def folder(self, identifier, voice_mode='local'):
        if voice_mode == 'cloud':
            return self.directory / identifier / ('azure-' + CLOUD_VOICE)

        model = configured_piper_model()
        profile = [VOICE, SPEED, model]
        if model:
            for name in (model, model + '.json'):
                try:
                    stat = Path(name).stat()
                    profile.append((stat.st_size, stat.st_mtime_ns))
                except OSError:
                    profile.append(None)
        key = hashlib.sha256(json.dumps(profile).encode()).hexdigest()
        return self.directory / identifier / key

    def saved(self, identifier, voice_mode='local'):
        return (self.folder(identifier, voice_mode) / 'complete').is_file()

    def clip(self, identifier, index, text, mode, total, voice_mode='local'):
        if voice_mode == 'cloud':
            with self.cloud_lock:
                return self._clip(identifier, index, text, mode, total, voice_mode)
        return self._clip(identifier, index, text, mode, total, voice_mode)

    def _clip(self, identifier, index, text, mode, total, voice_mode):
        folder = self.folder(identifier, voice_mode)
        path = folder / f'{index}.wav'
        try:
            audio = path.read_bytes()
        except FileNotFoundError:
            with self.lock:
                audio = self.recent.pop(path, None)
                if audio is not None:
                    self.recent[path] = audio
            if audio is None:
                audio = cloud_speech(text) if voice_mode == 'cloud' else speak(text, background=mode != 'play')
            if mode == 'prefetch':
                with self.lock:
                    self.recent[path] = audio
                    if len(self.recent) > 12:
                        self.recent.popitem(last=False)
            elif mode in ('save', 'prepare') or voice_mode == 'cloud':
                self.write(path, audio)

        if mode == 'save' and index == total - 1:
            if not all((folder / f'{part}.wav').is_file() for part in range(total)):
                raise ValueError('Quedaron fragmentos sin guardar.')
            self.write(folder / 'complete', b'')
        return audio

    @staticmethod
    def write(path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        output = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
        temporary = Path(output.name)
        try:
            with output:
                output.write(data)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
