# Lux (`lumbre`) — Ficha técnica verificada para la landing oficial

> Relevamiento realizado directamente sobre el código fuente y documentación del repositorio `lumbre`.
> No incluye rutas personales ni datos privados. Todos los comandos, ejemplos de Markdown y salidas del parser fueron ejecutados y verificados en un entorno aislado.

---

## 1. Identidad y licencia

- **Marca visible:** **Lux** (título de ventana, `lux.desktop`, `native/src/icons/lux.svg`).
- **Repositorio / identificador interno preservado:** `lumbre`.
- **Licencia exacta (SPDX):** **`MIT`** — archivo `LICENSE` (`Copyright (c) 2026 Lector contributors`).
- **Versión / estado actual:** Desarrollo activo en rama `feat/agent-first-perf` (aún **sin git tags de release** publicados).
  - Servidor MCP integrado: **`0.3.0`** (`mcp_server.py`).
  - Manifest Android: **`0.1.0`** (`android/AndroidManifest.xml`).
  - Rondas de arquitectura documentadas: **1–26**.
- **Binarios compilados:**
  - App de escritorio Qt6: `native/build/lector_native`
  - Worker persistente C++ de renderizado PDF: `native/build/lumbre_pdf_worker`
  - Lanzador CLI / servidor / MCP: `./lector`
- **Logo / isotipo oficial en el repositorio:**
  - Ícono oficial de la app: `native/src/icons/lux.svg`
  - Ícono del agente (tarjetas/respuestas `source === "agent"`): `native/src/icons/robot.svg`
  - Colección completa de 28 íconos SVG (24×24): `native/src/icons/`

---

## 2. Instalación y comandos reales

### Comandos verificados en el repo

```bash
# 1. Compilar la app nativa Qt6 + worker C++ (Release, -Wall -Wextra)
#    También instala ~/.local/share/applications/lux.desktop y lux.svg
#    (omitir con LUMBRE_SKIP_DESKTOP_INSTALL=1)
./native/bin/build

# 2. Correr la suite de tests nativos Qt6 (offscreen)
./native/bin/test

# 3. Instalar la voz neuronal offline Piper es_AR (es_AR-daniela-high)
#    Crea .venv (Python 3.12 + piper-tts + pathvalidate) y descarga los archivos
#    .onnx / .onnx.json en ${XDG_DATA_HOME:-$HOME/.local/share}/piper/voices/
./native/bin/setup-voice

# 4. (Opcional) Instalar Vosk local para micrófono y detección de «esperá»
./setup.sh --voz

# 5. Ejecutar la app nativa Qt6 (inicia automáticamente el backend local)
./native/build/lector_native

# 6. Ejecutar en modo navegador / Chromium
./lector

# 7. Ejecutar el servidor hub multi-dispositivo headless (sin GUI)
./lector --hub --host 0.0.0.0 --port 8788

# 8. Ejecutar el servidor MCP integrado (JSON-RPC 2.0 sobre stdio, stdlib pura)
./lector --mcp
```

Otros comandos útiles verificados:

```bash
# Tests Python (0 ResourceWarnings)
python3 -W error::ResourceWarning -m unittest discover -s tests -v

# Tests Node (helpers/flujos web)
node --test tests/flow.test.mjs

# Selftest Kindle 4 C99
gcc -std=c99 -O2 -Wall -Wextra -Werror kindle/lumbre_kindle.c -o /tmp/lk && /tmp/lk --selftest
gcc -std=c99 -O2 -Wall -Wextra -Werror kindle/lumbre_kindle_offline.c -o /tmp/lk_off && /tmp/lk_off --selftest

# QA visual aislado (13 capturas PNG)
QT_QPA_PLATFORM=offscreen ./native/bin/look-qa /tmp/lux-qa
```

### Requisitos mínimos de sistema

- **Arch Linux / Omarchy:**
  - `cmake` (`>= 3.21`), compilador C++17, `qt6-base`, `qt6-declarative`, `qt6-multimedia` (`>= 6.5`), `poppler`, `libpng`, `python` (`>= 3.10`; `3.12` recomendado para `piper-tts`), `ffmpeg`, `curl`, `unzip`.
  - Opcionales: `libmupdf` (autodetectado por CMake para el worker C++ con `LUMBRE_HAVE_MUPDF=1`; fallback automático a `poppler-cpp`), `espeak-ng` (fallback de voz offline), `chromium` (modo web `./lector`).
- **Debian / Ubuntu:**
  - `cmake`, `g++`, `pkg-config`, `qt6-base-dev`, `qt6-declarative-dev`, `qt6-multimedia-dev`, `qml6-module-qtquick-controls`, `qml6-module-qtmultimedia`, `libpoppler-cpp-dev`, `poppler-utils`, `libpng-dev`, `python3`, `python3-venv`, `ffmpeg`, `curl`, `unzip`.
  - Opcionales: `libmupdf-dev`, `espeak-ng`, `chromium`.
- **Binarios / releases precompilados:** **No existen todavía.** No hay git tags ni binarios precompilados publicados; se compila localmente desde el código fuente.

---

## 3. Benchmarks verificables

- **Scripts de benchmark en el repositorio:**
  - `tests/bench_head_to_head.py` (comparativa contra `pdftoppm` y `pdftotext` en PDFs pesados)
  - `tests/bench_perf.py` (métricas internas: FTS5, `shelf.sync`, `/locate`, `cpp-worker`, narración y estrés HTTP)
- **Hardware y entorno de referencia (máquina de prueba actual):**
  - CPU: `11th Gen Intel(R) Core(TM) i5-1155G7 @ 2.50GHz` (4 cores / 8 threads)
  - RAM: `15 GiB`
  - SO: `Omarchy` (Arch Linux)

### Head-to-head: `ISLP.pdf` (19.1 MB, 613 páginas) — fuente: `README.md`

| Operación | Motor de sistema | Lux (`lumbre`) | Mejora / Ahorro |
| --- | --- | --- | --- |
| Render PDF (cold) | `pdftoppm` `268.07 ms` | `cpp-worker` **`50.15 ms`** | **5.35×** |
| Render PDF (LRU) | `pdftoppm` `268.07 ms` | **`0.0017 ms`** | **157,969×** |
| Render PDF (prefetch) | `pdftoppm` `268.07 ms` | **`0.0035 ms`** | **75,770×** |
| Peso E-Ink 4-bit + autocrop | `240.5 KB` | **`72.3 KB`** | **69.9% menos peso** |
| Búsqueda texto completo | `pdftotext` full scan `5,097.71 ms` | FTS5 **`1.03 ms`** | **4,956×** |
| `/locate` (warm) | `pdftotext -bbox` `47.98 ms` | **`0.697 ms`** | **68.8×** |

### Head-to-head: `Introduction to Probability` (10.5 MB, 630 páginas) — fuente: `README.md`

| Operación | Motor de sistema | Lux (`lumbre`) | Mejora / Ahorro |
| --- | --- | --- | --- |
| Render PDF (cold) | `pdftoppm` `432.45 ms` | `cpp-worker` **`70.23 ms`** | **6.16×** |
| Render PDF (LRU) | `pdftoppm` `432.45 ms` | **`0.0042 ms`** | **102,719×** |
| Peso E-Ink 4-bit + autocrop | `236.9 KB` | **`74.6 KB`** | **68.5% menos peso** |
| Búsqueda texto completo | `pdftotext` full scan `4,152.00 ms` | FTS5 **`2.70 ms`** | **1,539×** |

### Benchmarks internos (`python3 tests/bench_perf.py`) — fuente: `README.md`

| Operación | Resultado | Notas |
| --- | --- | --- |
| FTS5 (2000 frags, 200 queries) | `p50=0.53 ms` · `p99=0.71 ms` | SQLite FTS5 `unicode61` |
| `shelf.sync` | cold `54.9 ms` · warm `0.20 ms` | stat-cache + escaneo paralelo |
| `/locate` | cold `30.2 ms` · warm `0.020 ms` | zero-RAM |
| PDF render (`cpp-worker` pool) | cold `41.8 ms` · LRU `0.001 ms` | `poppler-cpp` (2 workers) + presupuesto en MB |
| Ahorro E-Ink 4-bit + autocrop | **66.1% menos peso** | `?format=eink&crop=1` |
| Narración prefetch hit | `0.009 ms` | RAM acotada por bytes + Piper priority + *warmup* |
| Estrés HTTP 16 clientes (256 reqs) | `p50=19.9 ms` · `err=0` | `peak_py=4.5 MB` · `RSS=40.7 MB` |

---

## 4. Accesibilidad real

### Voz neuronal local **Piper `es_AR`**
- Modelo por defecto: `es_AR-daniela-high.onnx` + `es_AR-daniela-high.onnx.json` en `${XDG_DATA_HOME:-$HOME/.local/share}/piper/voices/`.
- Ejecución 100% en CPU local dentro de `.venv` (`piper-tts`).
- Caché RAM acotada por bytes (`narration.py`) con prioridad a Piper, *warmup* e *inflight coalescing* para no sintetizar dos veces el mismo fragmento.
- Fallback automático a `espeak-ng` (`es-419`, 165 WPM) si Piper falla o no está instalado.
- Opción online independiente: Azure Speech (**Elena**), configurable vía `AZURE_SPEECH_KEY` y `AZURE_SPEECH_REGION`.

### Palabra de interrupción «esperá»
- Se activa con el botón **Conversación por voz** o `Ctrl+Shift+V`.
- Reconocimiento 100% local con Vosk (`vosk-model-small-es-0.42`). El audio permanece en memoria y solo circula por loopback (nunca se guarda en disco ni se envía a terceros).
- Al detectar «esperá» o «espera» (`voice.py`), Lux pausa la narración, escucha una pregunta breve, la envía en texto al proveedor seleccionado, lee la respuesta por `/speak` y retoma el mismo fragmento interrumpido.
- Nota honesta del repo: la cancelación de eco por hardware aún no ha sido validada en altavoces físicos.

### Detección y resumen automático de tablas
- En EPUB (`<table>`) y PDF (`_is_probable_pdf_table_block()` / encabezados `Table N` o `Tabla N`), `books.py` clasifica el bloque con `block_type='table'`.
- Al llegar narrando a un fragmento `table`, `Controller::startTableSummary()` (`native/src/controller.cpp`):
  1. Anuncia en voz alta *"El agente le resumirá la tabla."* y abre la tarjeta flotante no bloqueante `tableSummaryCard` (`native/src/Main.qml`).
  2. Consulta `POST /books/<id>/table-summary` usando `providers.summarize_table_prompt()` (2–4 frases en español sin leer barras `|`, bordes ni celdas vacías).
  3. Muestra el resumen en la tarjeta y lo narra con la voz activa (con fallback al texto original si el resumen falla o llega vacío).

### Modos tipo Vim y atajos principales (`native/src/Main.qml`)

- **Indicador de modo:** `NORMAL` / `VISUAL` / `:COMANDO` (`vimModeLabel()`).
- **Modo `NORMAL`:**
  - `Space`: play / pausa de narración
  - `Ctrl+PgUp` / `Ctrl+PgDn`: página o sección anterior / siguiente
  - `Ctrl+K`: Paleta de comandos (*Command Palette*)
  - `Ctrl+L`: Biblioteca visual (*cover grid*)
  - `Ctrl+G`: Ir a página / fragmento
  - `Ctrl+F`: Buscar en el libro (FTS5)
  - `Ctrl+Shift+F`: Búsqueda global en toda la biblioteca
  - `Ctrl+B`: Alternar barra lateral (Notas / Buscar / Sync)
  - `Ctrl+,`: Configuración y respaldo/restauración ZIP (`/api/backup`)
  - `Ctrl+J` / `Alt+←` / `Alt+→`: *Smart Jump v2* a referencias (`pág. N`, `Figura N`, `Tabla N`, `Ec. N`, `[N]`) con historial
  - `S`: Modo doble página (*spread mode*) en PDF
  - `M`: Agregar / quitar marcador
  - `Shift+H`: Resaltar fragmento actual
  - `Z` / `Esc`: Modo foco (oculta barras y las revela por hover en bordes) y salir
  - `Ctrl+Shift+V`: Conversación por voz («esperá»)
  - `Ctrl+M`: Minimizar a segundo plano y seguir escuchando desde la barra de Omarchy
  - `?`: Lista de atajos
- **Modo `VISUAL`:**
  - `V`: entrar/salir de selección visual
  - `J` / `K`: extender o retraer el rango de fragmentos
  - `Y`: confirmar y resaltar el rango seleccionado
- **Modo `:COMANDO`:**
  - `:w` (sincronizar con el hub), `:q` (cerrar diálogo/panel o salir), `:wq` / `:x` (sincronizar y salir), `:<número>` (ir a esa página).

### Propiedades `Accessible.*` implementadas en `native/src/Main.qml`

El QML expone etiquetas y roles explícitos para lectores de pantalla en los controles clave:
- Botones de navegación y estado: `Ir a página (Ctrl+G)`, `Guardando narración`, `Conversación por voz: <estado>` (`checkable`, `checked`, `description`), `Cerrar resumen de tabla`.
- Barra de selección y anotaciones: `Resaltar en <color>` (`Accessible.Role: Button`), `Cerrar barra de selección`, `Eliminar resaltado`, `Editar nota`, `Eliminar nota`, `Color de nota: <color>`, `Color: <color>`, `Limpiar búsqueda`.
- Voz y respuestas: `Resultado del comando de voz`, `Cerrar respuesta`, `Cerrar aviso`.
- Configuración: `Proveedor de respuestas`, `Modelo`, `Tema de lectura`, `Tamaño de letra`, `Interlineado`, `Fuente de lectura`, `Ancho de lectura`, `Alineación de lectura`, `Velocidad de lectura`, `Voz de lectura`, `Ruta de respaldo ZIP`.

---

## 5. Arquitectura agent-first y SSOT

### Ejemplo real de cuaderno Markdown generado por `notebooks.sync_annotations_to_notebook()`

```markdown
---
title: "RFC-LUX-01 — Arquitectura Offline-First"
book_id: "670cb7389c7f07f91163f1dff44d5c671c05733a36cf89c6187496237eacc587"
exported: 2026-12-29
annotations: 2
tags: [lumbre, lectura]
---

<!-- lumbre:annotations:start -->
# RFC-LUX-01 — Arquitectura Offline-First

## Página 2

> La caché en memoria RAM se gestiona mediante un presupuesto estricto en megabytes, nunca únicamente por cantidad de páginas.

**Nota:** Presupuesto estricto en MB para evitar desbordes de RAM en libros pesados.

*`#20` · Cian #cian · #agente*

> Para pantallas de tinta electrónica como Kindle 4, el worker recorta los márgenes blancos y cuantiza cada píxel a dieciséis niveles de gris (4-bit grayscale).

**Nota:** El chunk PNG tEXt lumbre:crop mantiene las coordenadas canónicas en SQLite.

*`#23` · Amarillo #amarillo*
<!-- lumbre:annotations:end -->
```

### Ejemplo real de memoria episódica generado por `memory.apply_delta()`

Archivo: `memoria/libros/rfc-lux-01-arquitectura.md`

```markdown
---
scope: libro
book_slug: rfc-lux-01-arquitectura
updated_at: 2026-12-29T20:00:00Z
tags: [lumbre, memoria]
---

En la página 2 se define el presupuesto estricto de la caché LRU en MB y la proyección de coordenadas canónicas mediante el chunk PNG `lumbre:crop`. La Tabla 1 resume 5.35x en render frío y -69.9% de peso E-Ink.
```

### 3 comandos compuestos reales verificados con `actions.parse_local_command()`

1. **Ir a página + subrayar por ordinal + color + nota:**
   - Input: `"andá a la página 2 y subrayá el cuarto párrafo en cian con nota: clave"`
   - Salida JSON: `[{"type": "go_to_page", "page": 2}, {"type": "highlight", "fragment_idx": 19, "page": 2, "quote": "Un pool persistente de dos workers en C++...", "note": "clave", "color": "cyan"}]`
   - Confirmación: `"Yendo a la página 2. Subrayado en cian (página 2)."`
2. **Ir a página + guardar marcador:**
   - Input: `"andá a la página 5 y guardá un marcador"`
   - Salida JSON: `[{"type": "go_to_page", "page": 5}, {"type": "bookmark", "fragment_idx": 69, "page": 5, "label": "Página 5"}]`
   - Confirmación: `"Yendo a la página 5. Marcador guardado en la página 5."`
3. **Ir a página + buscar FTS5:**
   - Input: `"andá a la página 2 y buscá FTS5"`
   - Salida JSON: `[{"type": "go_to_page", "page": 2}, {"type": "search", "query": "FTS5"}]`
   - Confirmación: `"Yendo a la página 2. Buscando «FTS5» en el documento."`
- Además funciona **`"deshacé la última acción"`** → `[{"type": "undo_last_action"}]` y apertura compuesta **`"abrí rfc-lux-01 y andá a la página 4"`**.

### Proveedores de IA soportados (`providers.py` / `app.py`)

Catálogo exacto:
1. `mock` — Modo de prueba local (sin red, cita el fragmento más relevante).
2. `ollama` — Ollama local (`LECTOR_OLLAMA_URL`, `LECTOR_OLLAMA_MODEL`).
3. `openai_compat` — Servidor OpenAI-compatible local o remoto (`OPENAI_COMPAT_URL`, `OPENAI_COMPAT_KEY`, `OPENAI_COMPAT_MODEL`).
4. `openai` (alias `api`) — OpenAI API (`OPENAI_API_KEY`, `OPENAI_MODEL`).
5. `chatgpt` — Plan de ChatGPT vía OAuth loopback + PKCE (gestionado en `chatgpt.py` y `app.py`).
6. `gemini` — Google Gemini API (`GEMINI_API_KEY`, `GEMINI_MODEL`).
7. `local_cli` — CLI local opcional (`LECTOR_CLI_COMMAND`, `LECTOR_CLI_MODE`; detecta modelos dinámicamente).

---

## 6. Dispositivos soportados y cómo contribuir un port

### Lo que funciona hoy
- **Linux (`x86_64`, Omarchy / Arch):** App nativa C++/Qt6 (`native/`) + worker C++ (`native/src/pdf_worker.cpp`, MuPDF opcional o `poppler-cpp` + `libpng`) + hub HTTP/OPDS 1.2 + MCP `0.3.0` + Piper `es_AR` / Vosk.
- **Kindle 4 (`armv7l`, Linux 2.6.31, 256 MB RAM):**
  - Cliente online C99 puro (`kindle/lumbre_kindle.c`, 0 warnings `-Wall -Wextra -Werror`, `--selftest` OK): `status`, `queue`, `sync`, `pull`, `ack`, `page <book_id> <page> [scale] [out_file]`.
  - Prototipo 100% offline C99 (`kindle/lumbre_kindle_offline.c`, 0 warnings, `--selftest` OK): `/dev/fb0`, `mxcfb_update_data`, cuantización E-Ink Pearl 4-bit (16 niveles), refrescos `GC16` / `DU` / `FULL` cada 10 páginas y persistencia atómica.
- **Tablet Android (`android/src/ReaderActivity.java`):** Cliente nativo Java sin dependencias externas con sincronización bidireccional offline-first, replay de cola local `dirty.<bookId>`, pull `/api/sync/state` con resolución LWW por `updated_at`, descarga desde la cola del dispositivo y sync de estadísticas (`stats.pending_events`).
  - *Nota técnica:* `android/AndroidManifest.xml` y `android/build.sh` compilan actualmente contra API 35 (`minSdkVersion="35"`), mientras que el dispositivo de referencia documentado es la tablet Android 11 (`SM-T330NU`, API 30).

### Qué hace falta para contribuir un port
- **macOS / Windows (escritorio):**
  - Reemplazar o proveer fallback no-D-Bus para `native/src/portalfilepicker.cpp` (usar `QFileDialog` nativo) y `native/src/mediacontrols.cpp` (controles MPRIS / barra de Omarchy).
  - Empaquetar Qt6 (`>= 6.5`) + `poppler-cpp` + `libpng` (y opcionalmente `libmupdf`) + Python 3.10+ para el backend local.
- **iOS / Android / otros e-readers:**
  - Cualquier cliente delgado puede consumir directamente la API del hub (`./lector --hub`):
    - Catálogo y descarga: `/opds`, `/opds/search`, `/download/<rel>`, `/cover/<rel>`
    - Páginas E-Ink recortadas 4-bit/8-bit: `/books/<id>/page/<n>?format=eink&crop=1&scale=800`
    - Sync offline-first LWW: `POST /api/sync/state`, `POST /api/sync/notebooks`, `POST /api/sync/memory`, `POST /api/sync/stats`
    - Cola de envíos: `GET /api/devices/<id>/queue?status=pending`

---

## 7. Metadata personalizable (placeholders)

Completar con tus datos reales antes de publicar la landing:

- **Nombre / handle en el footer:** `[TU_NOMBRE_O_HANDLE]`
- **GitHub del proyecto:** `[URL_DEL_REPOSITORIO]`
- **Cafecito:** `[https://cafecito.app/TU_USUARIO]`
- **Alias Mercado Pago:** `[TU.ALIAS.MP]`
- **GitHub Sponsors:** `[https://github.com/sponsors/TU_USUARIO]`
- **Ko-fi:** `[https://ko-fi.com/TU_USUARIO]`
- **Crypto (BTC):** `[DIRECCION_BTC]`
- **Crypto (ETH / ERC-20):** `[DIRECCION_ETH]`
- **Crypto (USDT TRC-20 / red preferida):** `[DIRECCION_USDT]`
