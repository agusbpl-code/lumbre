# AGENTS.md — Guía técnica para agentes en **Lux**

Este documento resume la arquitectura real, los comandos de verificación y las **reglas duras / trampas ya resueltas** en este repositorio para que ningún agente futuro reintroduzca bugs ya corregidos.

## 1. Identidad, alcance y compatibilidad
- **Marca visible:** **Lux** (título de ventana, `lux.desktop`, `native/src/icons/lux.svg`).
- **Identificadores internos preservados (NO romper):**
  - Repo / directorio: `lux` (antes `lumbre`), binario nativo Qt6: `native/build/lector_native`.
  - Organización `QSettings` en `main.cpp`: `"Lumbre"` (`~/.config/Lumbre/lector-native.ini`).
  - Variables de entorno: `LECTOR_*` y `LUMBRE_*`.
- **Dispositivos reales soportados hoy:**
  - **Linux (Omarchy / Arch):** lector nativo **Lux** en Blood (`lux/`, binario `lux/build/lux`, `lux` en `~/.local/bin/`) + servidor opcional **`lux-server`** (`./lux-server` / `./lux-server --mcp`). Se preserva además la app Qt6 (`native/` + `native/src/pdf_worker.cpp`).
  - **Kindle 4 (`armv7l`, 256 MB RAM):** cliente C99 puro (`kindle/lumbre_kindle.c`, `kindle/lumbre_kindle_offline.c`).
  - **Tablet Android 11 (`SM-T330NU`):** cliente nativo (`android/src/ReaderActivity.java`).

## 2. Comandos obligatorios de verificación
Antes de commitear cambios en cada capa, correr:

```bash
# Python (cero ResourceWarnings)
python3 -W error::ResourceWarning -m unittest discover -s tests -v

# Lux oficial en Blood (0 warnings / 0 lint findings; también actualiza lux.desktop y ~/.local/bin/lux{,-server})
./lux/bin/build

# Nativo Qt6 (0 warnings de compilación y 0 warnings QML)
./native/bin/build && ./native/bin/test

# QA visual aislado (13 capturas PNG)
QT_QPA_PLATFORM=offscreen ./native/bin/look-qa /tmp/lux-qa

# Selftest Kindle 4 C99 (cuando se toque kindle/)
gcc -std=c99 -O2 -Wall -Wextra -Werror kindle/lumbre_kindle.c -o /tmp/lk && /tmp/lk --selftest
```

Otros scripts útiles:
- `./native/bin/setup-voice` — crea `.venv` (Python 3.12 + `piper-tts` + `onnxruntime`) y descarga `es_AR-daniela-high` en `~/.local/share/piper/voices/` para TTS neuronal offline.
- `./native/bin/install-desktop` — instala `~/.local/share/applications/lux.desktop` y `lux.svg` (se ejecuta solo desde `./native/bin/build`; omitir con `LUMBRE_SKIP_DESKTOP_INSTALL=1`).
- `./lux-server` / `./lux-server --mcp` — servidor headless (puerto `8788`) y MCP built-in (JSON-RPC 2.0 stdio).

## 3. Invariantes críticos de PDF y Autocrop
- **Autocrop (`lumbre:crop`):** cuando `autocrop=true`, el PNG renderizado se recorta (`native/src/pdf_worker.cpp` o `books.postprocess_png()` en Pillow) e incrusta el recorte normalizado `cx,cy,cw,ch` en el chunk PNG `tEXt` `"lumbre:crop"` antes de `IDAT`.
  - `books.png_crop_box(png)` lee ese chunk en Python puro deteniéndose en `IDAT`.
  - `app.py` soporta `?crop=1` en `/books/<id>/page/<n>/words` y `/locate` (con `ETag` separado) y devuelve `cropBox`.
  - En `Main.qml`, **siempre** se guardan anotaciones en coordenadas **canónicas sin recortar** (`uncropNormRect`) y se proyectan al vuelo con `cropNormRect` si `backend.autocrop && layout.cropBox`.
  - `Controller::toggleAutocrop()` limpia `m_pageWordsCache` y `m_inflightPageWords` y vuelve a pedir `/words` y `/locate`.
- **Offset vertical de `Image`:** `pageImage` y `pageImageRight` usan `verticalAlignment: Image.AlignTop` y `anchors.margins: 1`. Por lo tanto:
  - `padX = img.x + (img.width - pw) * 0.5`
  - `padY = img.y` (**NUNCA** `(img.height - ph) * 0.5`).
- **Selección lineal en PDF:** `computePdfWordSelection()` debe seleccionar el rango lineal `lo..hi` en orden de lectura (NO recorte rectangular por `dragDistY`).
- **Sin solapamiento vertical:** pasar siempre las tiras multilínea por `deoverlapLineStrips()` (en selección en vivo, `VISUAL` y anotaciones guardadas) para evitar franjas oscuras de doble transparencia.
- **Orden de lectura de palabras:** `books.page_words()` usa `pdftotext -bbox-layout` (fallback `-bbox` con clustering por solapamiento vertical), aplica `html.unescape()` y propaga `block` y `line`.
- **Reflow de PDF:** usar `_dehyphenate_text()` (preserva compuestos como `quantitatively-oriented` y une cortes silábicos) y `_strip_page_headers_footers()`.

## 4. Trampas conocidas de Qt6 / QML / Controller
- **Color QML:** usar siempre `.r/.g/.b`, **nunca** `.red/.green/.blue` (evalúan a `undefined` y pintan gris opaco).
- **Íconos en botones compactos:** no usar emojis tipo `"🗑"` en `ToolButton` de Material (Qt los elide a `"..."`). Usar SVGs de 24×24 en `native/src/icons/` registrados en `resources.qrc` con `display: AbstractButton.IconOnly` y `padding: 0`.
- **`Ctrl+L` (biblioteca):** llamar a `backend.openBook(targetId)` **antes** de `libraryDialog.close()` (cerrar primero destruye el delegate).
- **1 dedo selecciona / 2 dedos scrollean:** mantener `Flickable { id: view; interactive: false }`, `preventStealing: true` en `pdfDragArea`/`pdfDragAreaRight`, y `grabPermissions: PointerHandler.CanTakeOverFromAnything` en el `WheelHandler` principal (si no, `TextEdit` se traga el gesto táctil en EPUB).
- **Cero inyección de texto en `Controller::pageRichText()`:** **NO** inyectar `[nota]` ni ningún carácter extra en el HTML (rompe palabras y corrompe offsets). Los resaltados con nota se diferencian por tono más oscuro/saturado + `text-decoration:underline;` (EPUB) o borde inferior de 2 px (PDF).
- **Separador de párrafos Qt:** normalizar `\u2029` → `" "` al leer `fragment.selectedText`.
- **`editingText`:** los inputs del drawer lateral se habilitan en `editingText` bajo `(win.studyOpen || win.focusRightPeek)`; si no, escribir en el panel revelado en modo foco dispara atajos de lectura.
- **`Controller::executeActions()`:** cualquier acción que modifique o revierta anotaciones (`highlight`, `bookmark`, `undo_last_action`, `delete_annotation`, `update_annotation`) debe activar `needsAnnotationsRefresh = true`.
- **Orden en `toggleVisualMode()`:** asignar `win.visualMode = true` **antes** de llamar a `fragment.select(...)`, y en `fragment.onSelectedTextChanged` ignorar `selectionBarOpen` cuando `win.visualMode` es `true`.
- **Coordenada Y en `epubReadingRail`:** `reading.y` ya equivale a `view.pageMargin`; no sumar `view.pageMargin` dos veces.
- **IDs QML:** al usar `edit_file` sobre patrones repetidos (como `pageFrame` / `pageFrameRight`), verificar con `/usr/lib/qt6/bin/qmllint native/src/Main.qml` que no queden `id` duplicados.

## 5. Contratos de UX y proveedores
- **Guía de lectura vs resaltados:** la lectura en voz alta usa un lavado neutro muy sutil + **riel vertical de acento de 3 px** (`epubReadingRail` / `pdfReadingRail`, + línea guía inferior de 1.5 px en PDF). Los resaltados del usuario van en color semántico.
- **Modo Vim:** `NORMAL` / `VISUAL` / `:COMANDO` con indicador inferior (se oculta el pill `NORMAL`/`VISUAL` cuando el banner compacto de `VISUAL` está visible). `scrollWithPageTurn(deltaY)` aplica cooldown de `260 ms` y `pendingScrollToBottom` al retroceder.
- **Modo foco (`Z`):** barras superior/scrubber, inferior y panel derecho se ocultan y reaparecen por hover en sensores de borde (`14–16 px`) con delay de cierre de `350 ms`.
- **Voz online pasiva:** en `Controller::pumpNarration()`, no llamar a `setError(...)` en fallos `cloud` de prefetch si `m_mode != "reading"`.
- **Voz local / TinyASR / Wake word (`voice.py` y `setup.sh`):** TinyASR (`tinyasr` `0.2.0`, runtime `GPL-3.0+`) se usa **únicamente como subproceso CLI externo** (`tinyasr transcribe --json ...`) para preservar la licencia **MIT** de Lux; nunca se linkea en Blood ni se importa en Python. `LECTOR_STT_BACKEND=auto|tinyasr|vosk` (default `auto` con fallback a Vosk), `LECTOR_TINYASR_BIN`, `LECTOR_TINYASR_MODEL` (default `en-es-it-pt`), `LECTOR_TINYASR_LANGS` (default `es,en`), `LECTOR_TINYASR_THREADS`. `GET /config` expone `stt_backend`. `WAKE_GRAMMAR` solo se pasa a `KaldiRecognizer` dentro de `WakeSession` (nunca en `transcribe()` ni `transcribe_pcm()`), y únicamente debe incluir palabras presentes en el vocabulario de `vosk-model-small-es-0.42` (evitar voseo con tilde como `esperá`/`pará`). `setup.sh` debe preservar `.venv` existente (Python 3.12 creado por `uv` desde `./native/bin/setup-voice`) y usar `uv pip install` cuando `uv` esté disponible; la instalación de `tinyasr` con `uv tool install --python 3.12 --no-build tinyasr` es opcional (`LECTOR_SKIP_TINYASR=1`). Ver `docs/voz-y-wake-word.md`.
- **Modelos CLI locales (`app.py`):** `_detect_local_cli_models()` ejecuta `agy models`, limpia ANSI y frames `\r` de spinner y cachea con TTL de 60 s.
- **Agente:** respuestas y tarjetas con `source === "agent"` muestran `native/src/icons/robot.svg`.

## 6. Invariantes y trampas resueltas de Lux en Blood (`lux/`)
- **Sandbox de `package.blood`:** `blood` rechaza rutas absolutas en `include_dirs` y flags `-isystem` en `c_flags`. Usar siempre headers estándar en `/usr/include/` (`<cairo/cairo.h>`, `<mupdf/fitz.h>`, `<sqlite3.h>`, `<wayland-client.h>`, `<wayland-cursor.h>`, `<X11/Xlib.h>`) con `c_flags` vacíos.
- **Cálculo de dimensiones en `mupdf_shim.c`:** `compute_scaled_size()` DEBE usar exactamente `fz_round_rect(fz_transform_rect(bounds, ctm))` (idéntico a `render_page_with_ctx()`). Usar `(int32_t)(bw * scale + 0.5f)` genera un desfasaje de 1 px que hace que `render_page_with_ctx()` devuelva `-5` (`out_cap < need`), dejando el viewport en blanco durante resizes y evitando el primer `wl_surface_attach` / `commit` en Wayland.
- **Wayland nativo (`wayland_shim.c`) + fallback X11 (`x11_shim.c`):**
  - Se selecciona Wayland automáticamente cuando `WAYLAND_DISPLAY` está definido, salvo `LUX_BACKEND=x11`.
  - `main.blood` debe llamar a `X11Win.get_size` antes del primer `load_page_bgra` para que el frame 1 nazca ajustado y centrado al tamaño real asignado por el compositor (p. ej. Hyprland con `scale: 1.25`).
  - En `wayland_shim.c`: coalescer eventos consecutivos `ev == 2` para animaciones fluidas, mantener `xdg_toplevel_set_app_id("lux")` y `StartupWMClass=lux`, cargar cursor `left_ptr` vía `wayland-cursor` y mantener paridad total de atajos e histéresis de hover (`48 px` / `+20 px`).
  - En `x11_shim.c`: **nunca** mutar `x->win_w`/`x->win_h` silenciosamente en `MotionNotify` sin devolver `ev == 2` (si no, `ConfigureNotify` posterior se descarta y la página queda anclada arriba a la izquierda); verificar `XGetGeometry` también en `Expose`, y cerrar `present_focus` con `XSync(x->dpy, False)` en lugar de solo `XFlush` para evitar frames vacíos en XWayland.
  - En `x11_shim.c` (barra flotante de selección dual): limitar `tx` al ancho visible de la hoja (`dst_x + 8 .. dst_x + img_w - 8 - tb_w`) cuando `img_w >= tb_w + 16` para que `Subrayar`/`Copiar` no sobresalgan sobre el fondo afuera del papel.
  - En `main.blood` (`ev == 2`): actualizar `cur_idx` solo si `load_page_bgra` devuelve `>= 0`.
- **Bajo consumo de RAM y FTS5 en 4 hilos (`mupdf_shim.c`):** mantener límites de store de MuPDF (`8 MB` principal / `4 MB` worker), **NUNCA** llamar a `fz_empty_store(ctx)` por página dentro de `fts_index_worker` (vacía la caché de fuentes y degrada el indexado de `571 ms` a `~7 s` en `ISLP.pdf`), y silenciar warnings no críticos de MuPDF salvo `LUX_DEBUG=1`.
- **Audio temporal seguro en `http_shim.c`:** usar `mkstemp` (`0600`) bajo `${XDG_RUNTIME_DIR}` (fallback `/tmp`) en lugar de una ruta fija en `/tmp/`, borrar el archivo en `lux_http_stop_audio()` y ejecutar `ffplay`/`paplay`/`aplay` con `execlp` (sin shell).
- **Word-wrap UTF-8 en `x11_shim.c`:** usar siempre `utf8_char_len()` (nunca `len++` byte a byte) antes de `cairo_text_extents()`/`cairo_show_text()`. Un byte UTF-8 partido pone a Cairo en `CAIRO_STATUS_INVALID_STRING` y silencia todo el dibujo posterior (desaparecen el toast y la barra inferior).
- **Wayland `text_mode` (`wayland_shim.c`):** el *key-repeat* está habilitado únicamente dentro de `text_mode` (nunca en navegación de páginas para no encolar renders síncronos en MuPDF). `ptr_enter()`/`ptr_leave()` deben resetear `btn_down = 0`.
- **`Esc` vs `q`:** `Esc` (acción `29`) cierra modal → cancela grabación → cierra panel lateral → limpia toast y **nunca** cierra `lux`. Solo `q` (acción `9`) cierra la aplicación.
- **Dictado (`http_shim.c`):** en `lux_http_rec_start()`, priorizar `pw-record --raw` (fallback `arecord`/`parecord`) cerrando FDs `3..64` antes de `execlp` y verificando con `waitpid(WNOHANG)` que el proceso siga vivo tras 30 ms.
- **Contexto IA y reparación CID (`books.py`, `app.py`, `providers.py`, `mcp_server.py`):** `repair_shifted_cid_text()` corrige fuentes PDF con desplazamiento CID `-31`. `POST /ask` siempre prioriza `page_text` visible (incluso para libros en catálogo) y alinea el índice EPUB al fragmento con mayor solapamiento léxico. `mcp_server.py` expone `read_pages` y `get_toc` (documentado en `docs/agente-y-mcp.md`).
- **Release, CLI e higiene de privacidad:**
  - `lux` soporta `--version`/`-V`, `--help`/`-h` y `--bench`; `lux/bin/install-desktop` usa `Keywords=pdf;epub;libro;lector;estudio;` (sin warnings de `desktop-file-validate`).
  - `./packaging/make-release.sh` genera `dist/lux-vX.Y.Z-linux-x86_64.tar.gz` y `dist/SHA256SUMS`; sincronizar siempre `sha256sums` en `packaging/PKGBUILD`.
  - Antes de publicar reportes en `landing-export/`, sanitizar rutas locales (`/home/<user>/...`) y nombres crudos de archivos descargados. Mantener `dist/` y `lux/build/` ignorados en `.gitignore`.

## 7. Convenciones de Git y pruebas
- Commits atómicos en español con prefijo (`feat(...)`, `fix(...)`).
- No hacer `git push` salvo que el usuario lo pida explícitamente.
- No commitear capturas temporales (`scratch/`) ni `.venv/`.
