# Native window (experimental)

An optional Qt Quick/C++ window for Lector. It reuses the local Python service
and library lock, but it does not replace the Chromium launcher: `./lector`
still opens Chromium. Native account controls and microphone capture are
experimental.

## Build, test, run

```sh
native/bin/build
native/bin/test
./native/build/lector_native
```

`bin/test` runs the Qt tests offscreen. The binary starts the service itself:
`.venv/bin/python app.py --desktop` from the project root, falling back to
`python3` when the virtual environment is absent. Readiness is the first stdout
line, accepted only when it is exactly `http://127.0.0.1:<port>`.

## What this slice does

- Loads the shared `/books` catalog, lets the reader select a book, and shows
  one text fragment at a time. PDF books can switch between extracted text and
  rendered page views; EPUB books are read in spine order as text.
- Imports PDF and EPUB files through the desktop's xdg-desktop-portal file
  chooser, then stores them through the existing local service.
- Plays and pauses narration through `POST /speak`, with the service's own
  loopback address as `Origin`, and advances when the audio ends.
- Discards narration replies that belong to a pause, a seek, or an older
  request, and shows startup, service, and playback failures in the window.
- Saves the current fragment through `/progress` and submits written questions
  to the explicitly selected mock, ChatGPT plan, or OpenAI API provider;
  answers are narrated through `/speak`. Opening a book
  resumes at the position stored by the service.
- Provides explicit ChatGPT connect/disconnect actions. Connect requests the
  official authorization URL from the local service and opens only its
  validated `auth.openai.com` URL in the system browser. Credentials and ID
  token hints remain in Python and are never properties or diagnostics exposed
  to QML.
- Captures a user-started, mono 16 kHz microphone sample for at most 20 seconds,
  encodes it asynchronously as WebM/Opus, and sends it to `/transcribe`. The
  editable transcript is placed in the question field and is never submitted
  automatically; written questions remain available.
- Offers an explicit **Conversación por voz** mode while reading. Local Vosk
  detects «esperá/espera»; the reader pauses, transcribes a bounded spoken
  question locally, sends only its text through the selected provider, speaks
  the answer through `/speak` and resumes at the interrupted fragment. Capture
  is closed when the mode is disabled, the book changes, the service stops or
  capture fails; it remains closed while the answer plays. This mode requires a
  valid local Vosk model and a compatible default input device.
- Follows the Omarchy palette, light or dark, and Hyprland's window rounding.
- Space plays or pauses, the arrow keys move one fragment, `Ctrl+Shift+V`
  toggles voice conversation, `?` lists shortcuts, and `Q` quits.

The native portal interaction and end-to-end import/open/resume workflow still
need a headed verification with the desktop portal. Capture requires a
compatible default input device and FFmpeg. No real account is authenticated;
because it uses the same lock, a second reader
on the same library reports "Ya hay un lector usando esta biblioteca." instead
of opening.

Conversation capture uses local recognition and does not save or send raw audio
to an external service. Tests use synthetic PCM and do not establish behavior on
physical microphones or speaker echo cancellation.

## Measuring a headed run

`--smoke <file>` opens the window, loads the sample, plays it once, writes the
milestones it reached, and quits:

```sh
./native/build/lector_native --smoke /tmp/lector-native-smoke.json
```

The file holds `window_exposed_ms`, `ready_ms`, `book_loaded_ms`,
`audio_requested_ms`, `playback_started_ms`, and `finished_ms`, all relative to
the same start. One run is one measurement, not a speed comparison.

`OMARCHY_LOOK_SCREENSHOT` and `OMARCHY_LOOK_KEYS` are honoured for
`omarchy agent look app` screenshots.

## Rendimiento y funciones unificadas (Rondas 3–4)

- **`lumbre_pdf_worker`** (`src/pdf_worker.cpp`): worker persistente opcional sobre `poppler-cpp` + `libpng` (compilado automáticamente por CMake cuando ambos están presentes). Soporta autocrop de márgenes y cuantización E-Ink 4-bit/8-bit.
- **`PageImageCache` + `PageImageProvider`** (`src/pageimageprovider.h/.cpp`): caché LRU thread-safe de `QImage` acotada estrictamente por bytes (rechaza imágenes > 50% del budget) y prefetch asíncrono de `page±2`.
- **Smart Jump**: `Ctrl+J` salta a referencias explícitas (`pág. N`, `Figura N`, `Tabla N`, `Ec. N`, `[N]`); `Alt+Left` vuelve por el stack de saltos.
- **Pestaña `Sync` en el panel lateral**: toggles `E-Ink` y `Recorte`, envío directo `→ Tablet` / `→ Kindle`, sincronización con hub, resumen de estadísticas (racha/hoy/libros) y buscador de memoria SSOT.
