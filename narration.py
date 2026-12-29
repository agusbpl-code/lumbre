"""Bounded per-session audio and explicitly saved document narration."""
import hashlib
import json
import os
import tempfile
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, Lock

from voice import CLOUD_VOICE, SPEED, VOICE, cloud_speech, configured_piper_model, speak


class NarrationCache:
    def __init__(self, directory, max_recent=24, prefetch_workers=2):
        self.directory = directory
        self.max_recent = max(1, int(max_recent))
        self.recent = OrderedDict()
        self.lock = Lock()
        self.cloud_lock = Lock()
        self._inflight = {}
        self._executor = ThreadPoolExecutor(
            max_workers=max(1, int(prefetch_workers)),
            thread_name_prefix='lumbre-narr',
        )

    def folder(self, identifier, voice_mode='local'):
        if voice_mode == 'cloud':
            return self.directory / identifier / ('azure-' + CLOUD_VOICE)
        if voice_mode != 'local':
            return self.directory / identifier / str(voice_mode)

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

    def _get_recent(self, path):
        with self.lock:
            audio = self.recent.pop(path, None)
            if audio is not None:
                self.recent[path] = audio
            return audio

    def cached_audio(self, identifier, index, voice_mode='local'):
        """Return cached WAV bytes from memory LRU or disk without synthesizing."""
        path = self.folder(identifier, voice_mode) / f'{index}.wav'
        audio = self._get_recent(path)
        if audio is not None:
            return audio
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return None

    def _store_recent(self, path, audio):
        with self.lock:
            self.recent.pop(path, None)
            self.recent[path] = audio
            while len(self.recent) > self.max_recent:
                self.recent.popitem(last=False)

    def prefetch(self, book_id, voice_key, positions, synth_fn):
        """Schedule deduplicated background audio synthesis for upcoming fragments.

        `positions` is an iterable of `(index, text)` tuples (or `index` ints
        if `synth_fn(index)` expects only the index).
        """
        folder = self.folder(book_id, voice_key)
        scheduled = []
        for entry in positions or ():
            if isinstance(entry, tuple) and len(entry) == 2:
                index, text = entry
            else:
                index, text = entry, None
            try:
                idx = int(index)
            except (TypeError, ValueError):
                continue
            if idx < 0:
                continue
            path = folder / f'{idx}.wav'
            if path.is_file():
                continue
            with self.lock:
                if path in self.recent or path in self._inflight:
                    continue
                done_event = Event()
                self._inflight[path] = done_event

            def _job(target_path=path, frag_idx=idx, frag_text=text, mode=voice_key, fn=synth_fn, event=done_event):
                try:
                    if target_path.is_file():
                        return
                    with self.lock:
                        if target_path in self.recent:
                            return
                    if frag_text is None:
                        audio = fn(frag_idx)
                    else:
                        audio = fn(frag_text)
                    if audio is not None:
                        self._store_recent(target_path, audio)
                        if mode == 'cloud':
                            self.write(target_path, audio)
                except Exception:
                    pass
                finally:
                    with self.lock:
                        if self._inflight.get(target_path) is event:
                            self._inflight.pop(target_path, None)
                    event.set()

            self._executor.submit(_job)
            scheduled.append(idx)
        return scheduled

    def shutdown(self, wait=False):
        self._executor.shutdown(wait=wait)

    def clip(self, identifier, index, text, mode, total, voice_mode='local'):
        if voice_mode == 'cloud':
            with self.cloud_lock:
                return self._clip(identifier, index, text, mode, total, voice_mode)
        return self._clip(identifier, index, text, mode, total, voice_mode)

    def _clip(self, identifier, index, text, mode, total, voice_mode):
        folder = self.folder(identifier, voice_mode)
        path = folder / f'{index}.wav'
        audio = self._get_recent(path)
        from_disk = False
        if audio is None:
            try:
                audio = path.read_bytes()
                from_disk = True
            except FileNotFoundError:
                with self.lock:
                    inflight = self._inflight.get(path)
                if inflight is not None:
                    inflight.wait()
                    audio = self._get_recent(path)
                    if audio is None:
                        try:
                            audio = path.read_bytes()
                            from_disk = True
                        except FileNotFoundError:
                            pass
                if audio is None:
                    audio = cloud_speech(text) if voice_mode == 'cloud' else speak(text, background=mode != 'play')

        if not from_disk:
            if mode == 'prefetch':
                self._store_recent(path, audio)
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
