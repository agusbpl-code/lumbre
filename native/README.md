# Native window (Qt6 / C++)

The native Qt Quick/C++ desktop application for Lumbre. It reuses the local
Python service and library lock, runs in `hub-gui` or `device` mode, and pairs
with the Chromium launcher (`./lector`).

## Build, test, run

```sh
native/bin/build
native/bin/test
./native/build/lector_native
```

`bin/test` runs the Qt test suite offscreen (`69 passed, 1 skipped`, `0` compiler warnings).
The binary starts the service itself: `.venv/bin/python app.py --desktop` from
the project root, falling back to `python3` when the virtual environment is
absent. Readiness is the first stdout line, accepted only when it is exactly
`http://127.0.0.1:<port>`.

## What this slice does

- Loads the shared `/books` catalog, lets the reader select a book, and shows
  one text fragment at a time. PDF books can switch between extracted text and
  rendered page views; EPUB books are read in spine order as text.
- Imports PDF and EPUB files via drag-and-drop onto the window or through the
  desktop's xdg-desktop-portal file chooser, then stores them through the local
  service.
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
  (`WakeSession` using a restricted `WAKE_GRAMMAR` over 100 ms PCM chunks)
  detects Rioplatense «ey lux» (`ey/ei/eh` + `lux/luz`) or «esperá/espera»; the
  reader pauses, transcribes a bounded spoken question locally with the full
  vocabulary, sends only its text through the selected provider, speaks the
  answer through `/speak` and resumes at the interrupted fragment. Capture is
  closed when the mode is disabled, the book changes, the service stops or
  capture fails; it remains closed while the answer plays. This mode requires a
  valid local Vosk model and a compatible default input device (see
  `docs/voz-y-wake-word.md` for PipeWire WebRTC echo cancellation and the
  `openWakeWord` roadmap).
- Follows the Omarchy palette (plus built-in `dark`, `sepia`, and `paper`
  reading themes), typography controls (`18–36 px` font size, `1.15–1.85` line
  height), and Hyprland's window rounding.
- Keyboard-first reading craft:
  - `Space`: play or pause narration; arrow keys move one fragment
  - `Ctrl+K`: Command Palette
  - `Ctrl+L`: visual library cover grid
  - `Ctrl+G`: jump to page / fragment (plus interactive chapter scrubber)
  - `Ctrl+PgUp` / `Ctrl+PgDn`: previous / next page or section
  - `S`: dual-page PDF spread mode
  - `M`: toggle bookmark; `Shift+H`: highlight current fragment (including `orange` and `PATCH` editing)
  - `V` / `J` / `K` / `Y`: visual selection mode to highlight fragment ranges
  - `Ctrl+J` / `Alt+←` / `Alt+→`: Smart Jump v2 to references (`pág. N`, `Figura N`, `Tabla N`, `Ec. N`, `[N]`) with back/forward jump stack
  - `Ctrl+F`: in-book search; `Ctrl+Shift+F`: global multi-book search; `Ctrl+B`: toggle sidebar
  - `Ctrl+,`: Settings and ZIP backup/restore (`/api/backup`)
  - `Z` / `Esc`: focus mode toggle and exit
  - `Ctrl+Shift+V`: toggle voice conversation; `?`: shortcuts; `Q`: quit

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

`OMARCHY_LOOK_*` headless QA flags (`OMARCHY_LOOK_SCREENSHOT`,
`OMARCHY_LOOK_KEYS`, and related look controls) are honoured for automated
screenshots and `omarchy agent look app` verification. Run `native/bin/look-qa`
to capture all 13 isolated QA screenshots (including cover grid, spread mode,
visual mode, settings/backup, and global search).

## Performance and unified capabilities (Rondas 3–23)

- **`lumbre_pdf_worker`** (`src/pdf_worker.cpp`): persistent 2-worker C++ pool over `poppler-cpp` + `libpng` (built automatically by CMake when both are present) with input/bounds safety, margin autocrop, zero-RAM `/locate`, and E-Ink 4-bit/8-bit quantization.
- **`PageImageCache` + `PageImageProvider`** (`src/pageimageprovider.h/.cpp`): thread-safe `QImage` LRU cache strictly bounded in bytes (rejects single images > 50% of budget) with async `page±2` prefetching and dual-page spread mode (`S`).
- **Smart Jump v2**: `Ctrl+J` jumps to explicit references (`pág. N`, `Figura N`, `Tabla N`, `Ec. N`, `[N]`); `Alt+←` / `Alt+→` navigate back and forward through the jump stack.
- **Visual library, search & editing**: `Ctrl+L` cover grid, `Ctrl+Shift+F` global multi-book FTS5 search, `V`/`J`/`K`/`Y` visual highlight mode, interactive chapter scrubber, `PATCH` annotation editing (incl. `orange`), and ZIP backup/restore in Settings (`Ctrl+,`).
- **`Sync` sidebar tab**: `E-Ink` and `Recorte` toggles, direct `→ Tablet` / `→ Kindle` send, hub sync trigger (persistent delta cursors + batch `/api/sync/state` + full `_sync_with_hub()`), reading stats summary (14-day/7-day streak/today/books), managed notebook markers (`<!-- lumbre:annotations:start/end -->`), MCP `0.3.0`, and SSOT memory search.
