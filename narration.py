"""Bounded per-session audio and explicitly saved document narration."""
import hashlib
import json
import os
import tempfile
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from threading import Event, Lock

from voice import CLOUD_VOICE, SPEED, VOICE, cloud_speech, configured_piper_model, speak


class NarrationCache:
    PROFILE_TTL = 1.0

    def __init__(self, directory, max_recent=24, prefetch_workers=2, max_recent_bytes=32 * 1024 * 1024):
        self.directory = directory
        self.max_recent = max(1, int(max_recent))
        self.max_recent_bytes = max(0, int(max_recent_bytes))
        self.recent = OrderedDict()
        self._recent_bytes = 0
        self._profile_key_cache = {}
        self.lock = Lock()
        self.cloud_lock = Lock()
        self._inflight = {}
        self._executor = ThreadPoolExecutor(
            max_workers=max(1, int(prefetch_workers)),
            thread_name_prefix='lumbre-narr',
        )

    def _profile_key(self):
        model = configured_piper_model()
        cache_key = (VOICE, SPEED, model)
        now = time.monotonic()
        with self.lock:
            cached = self._profile_key_cache.get(cache_key)
            if cached is not None and now < cached[0]:
                return cached[1]
        profile = [VOICE, SPEED, model]
        if model:
            for name in (model, model + '.json'):
                try:
                    stat = Path(name).stat()
                    profile.append((stat.st_size, stat.st_mtime_ns))
                except OSError:
                    profile.append(None)
        key = hashlib.sha256(json.dumps(profile).encode()).hexdigest()
        with self.lock:
            self._profile_key_cache[cache_key] = (now + self.PROFILE_TTL, key)
            if len(self._profile_key_cache) > 16:
                expired = [k for k, (exp, _) in self._profile_key_cache.items() if now >= exp]
                for k in expired:
                    self._profile_key_cache.pop(k, None)
                while len(self._profile_key_cache) > 16:
                    self._profile_key_cache.pop(next(iter(self._profile_key_cache)))
        return key

    def folder(self, identifier, voice_mode='local'):
        if voice_mode == 'cloud':
            return self.directory / identifier / ('azure-' + CLOUD_VOICE)
        if voice_mode != 'local':
            return self.directory / identifier / str(voice_mode)

        return self.directory / identifier / self._profile_key()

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
        size = len(audio)
        with self.lock:
            old = self.recent.pop(path, None)
            if old is not None:
                self._recent_bytes -= len(old)
            if size > self.max_recent_bytes:
                return
            self.recent[path] = audio
            self._recent_bytes += size
            while len(self.recent) > self.max_recent or self._recent_bytes > self.max_recent_bytes:
                _, evicted = self.recent.popitem(last=False)
                self._recent_bytes -= len(evicted)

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
                    lock_ctx = self.cloud_lock if mode == 'cloud' else nullcontext()
                    with lock_ctx:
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

            try:
                self._executor.submit(_job)
            except Exception:
                with self.lock:
                    if self._inflight.get(path) is done_event:
                        self._inflight.pop(path, None)
                done_event.set()
                continue
            scheduled.append(idx)
        return scheduled

    def clear(self):
        """Clear in-memory audio LRU and wake any pending in-flight waiters."""
        with self.lock:
            self.recent.clear()
            self._recent_bytes = 0
            events = list(self._inflight.values())
            self._inflight.clear()
        for event in events:
            event.set()

    def shutdown(self, wait=False):
        self._executor.shutdown(wait=wait)

    def clip(self, identifier, index, text, mode, total, voice_mode='local'):
        if voice_mode == 'cloud':
            folder = self.folder(identifier, voice_mode)
            path = folder / f'{index}.wav'
            with self.lock:
                inflight = self._inflight.get(path) if path not in self.recent else None
            if inflight is not None:
                inflight.wait(timeout=30.0)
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
                inflight = None
                with self.lock:
                    audio = self.recent.pop(path, None)
                    if audio is not None:
                        self.recent[path] = audio
                    else:
                        inflight = self._inflight.get(path)
                if inflight is not None:
                    inflight.wait(timeout=30.0)
                    audio = self._get_recent(path)
                    if audio is None:
                        try:
                            audio = path.read_bytes()
                            from_disk = True
                        except FileNotFoundError:
                            pass
                elif audio is None:
                    try:
                        audio = path.read_bytes()
                        from_disk = True
                    except FileNotFoundError:
                        pass
                if audio is None:
                    audio = cloud_speech(text) if voice_mode == 'cloud' else speak(text, background=mode != 'play')

        if not from_disk:
            if mode == 'prefetch' or (mode == 'play' and voice_mode != 'cloud'):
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
