# Lumbre — Arquitectura Unificada Multi-Dispositivo

> Diseño maestro para absorber y reemplazar por completo a `biblioteca-sync` dentro de **Lumbre**, convirtiéndolo en una única plataforma de lectura PDF/EPUB **agent-first**, offline-first, con memoria persistente SSOT y rendimiento superior a KOReader.

---

## 1. Visión y absorción de `biblioteca-sync`

**Principio rector:** cero daemons separados, cero plugins de KOReader obligatorios. Una sola base de código unificada (`Lumbre`) corre como escritorio Qt6/Omarchy, como servidor headless (`systemd --user` / VPS / Raspberry Pi), o como cliente liviano en Tablet Android, Kindle 4 y Netbook Atom, hablándose de forma nativa por HTTP/JSON.

| Capacidad | Antes (`biblioteca-sync` + KOReader plugin) | Ahora (Lumbre unificado built-in) |
| --- | --- | --- |
| Catálogo y descarga | Daemon separado `server/server.py` (OPDS 1.2) | Built-in en `app.py` / `opds.py` (`/opds`, `/opds/opensearch.xml`, `/opds/search`, `/download/`, `/cover/`) |
| Notebooks Markdown | `server/notebook_merge.py` + `bibliotecasync.koplugin` | Built-in en `notebooks.py` (`LECTOR_NOTEBOOKS`, merge idempotente + sync bidireccional con tabla SQLite `annotations`) |
| Estadísticas de lectura | `server/reading_stats.py` (`statistics.sqlite3` de KOReader) | Built-in en `stats.py` / `db.py` (tablas `books`, `page_events`, `devices`, deduplicación por `(book_key, page, start_time)` y racha diaria) |
| Servidor MCP | Proceso externo `mcp/biblioteca_mcp.py` | Built-in `./lector --mcp` (`mcp_server.py`, JSON-RPC 2.0 sobre stdio, stdlib pura) |
| Memoria del agente | Dispersa en notebooks y sesiones | SSOT única `memory.py` (`LECTOR_MEMORY`, Markdown + YAML frontmatter + índice SQLite FTS5 `<1 ms` + deltas idempotentes) |
| Envío a dispositivos | Manual / scripts externos | Built-in `/api/devices` con cola nativa por dispositivo + fallback LocalSend HTTP/LAN o `adb push` |
| Voz y LLM | Piezas externas (`stt.py`, `agent_runtime.py`) | Built-in en `voice.py` + `providers.py` (`Mock`, `Ollama`, `ChatGPT`, `OpenAI`) + `actions.py` |
| App de escritorio | Dos apps separadas (`app/` Qt6 + `lumbre/native/`) | Una sola app nativa C++/Qt6 (`native/`) con panel de Dispositivos, Sync, Memoria y Smart Jump |
| E-Reader (Kindle 4) | KOReader + `bibliotecasync.koplugin` (Lua) | Cliente C nativo portable (`kindle/lumbre_kindle.c`, `docs/port-kindle4.md`) + OPDS/E-Ink fallback |

### Esquema de datos heredado y migrado desde `biblioteca-sync`
*(Referencia auditada en solo lectura desde `ssh dell:~/Projects/biblioteca-sync`: `VISION.md`, `README.md`, `server/notebook_merge.py`, `server/reading_stats.py`, `mcp/biblioteca_mcp.py` y rutas de `server/server.py`.)*

- **Merge idempotente de notebooks (`notebook_merge.py`):**
  - Preserva YAML frontmatter delimitado por `---\n...\n---`.
  - Divide el cuerpo por separador `\n---\n`.
  - Deduplica entradas por SHA-256 de líneas con `rstrip()`, preservando el orden y ediciones locales, anexando solo entradas remotas nuevas.
  - Devuelve estado explícito: `"added" | "updated" | "unchanged"`.
- **Estadísticas multi-dispositivo (`reading_stats.py`):**
  - Tablas: `books (book_key PRIMARY KEY, ...)`, `study_activities (id AUTOINCREMENT, ...)`, `page_events (PRIMARY KEY (book_key, page, start_time))`, `devices (device PRIMARY KEY, last_sync, books_count, events_count)`.
  - Identificador `book_key`: MD5/SHA en minúsculas si existe, o `title:<titulo>|<autor>`.
  - Sanitización estricta de `device_id`: solo `[A-Za-z0-9._-]`, máximo 48 caracteres.
  - Agregación de `daily`, `today_seconds`, `last_7_days_seconds`, `last_30_days_seconds` y `streak_days`.
- **Herramientas MCP absorbidas (`biblioteca_mcp.py`):**
  - Protocolo `2024-11-05` sobre stdio con stdlib pura (`biblioteca_status`, `list_books`, `search_books`, `list_notebooks`, `read_notebook`, `reading_stats`, `book_progress`, `list_tracks`, `upsert_track`, `list_tracked_books`, `manage_tracked_books`, `delete_track`, `log_activity`, `garden_sync_status`, `sync_to_garden`, `sync_library_to_garden`), extendidas en Lumbre con herramientas de **memoria SSOT**, **subrayados** y **envío a dispositivos**.
- **Rutas HTTP absorbidas (`server/server.py`):**
  - `GET /opds`, `/opds/opensearch.xml`, `/opds/search`, `/download/<rel>`, `/cover/<rel>`.
  - `GET /api/notebooks`, `GET /api/notebooks/<name>`, `GET /api/stats`, `GET /api/status`.
  - `POST /api/stats/sync`, `/api/stats/books/manage`, `/api/agent/chat`.

---

## 2. Modos de ejecución unificados

Un mismo binario/entrypoint (`./lector` / `app.py`) soporta los cuatro modos (ver `./lector --help`; `LECTOR_PORT` se valida estrictamente en el rango `1–65535`):

| Modo | Invocación | Bind por defecto | Rol |
| --- | --- | --- | --- |
| `hub-gui` | `./lector` o `./native/build/lector_native` | `127.0.0.1:8765` (opcional LAN) | App de escritorio Qt6/Omarchy + hub local + voz/agente |
| `headless` | `./lector --hub --host 0.0.0.0 --port 8788` | Configurable (`0.0.0.0:8788`) | Servidor puro sin GUI ni dependencias gráficas (`systemd --user`, VPS, Raspberry Pi) |
| `device` | `LUMBRE_HUB_URL=http://<hub>:8788 ./lector` | Local/cliente | Modo offline-first: lee y anota en SQLite/MD local y sincroniza deltas al reconectar |
| `mcp` | `./lector --mcp` | stdio (JSON-RPC 2.0) | Servidor MCP `0.3.0` built-in para agentes externos |

### Matriz de plataformas implementadas

| Plataforma | Perfil de hardware | Cliente | Render / Sync |
| --- | --- | --- | --- |
| PC Omarchy | x86_64, RAM abundante, GPU | Nativo C++/Qt6 (`native/`) | Pool 2 workers `poppler-cpp`, caché RAM en MB, temas `dark`/`sepia`/`paper`, `Ctrl+K`, `Ctrl+L` cover grid, `Ctrl+Shift+F` búsqueda global, `S` doble página, `V`/`J`/`K`/`Y` selección visual, *Smart Jump v2* (`Alt+←`/`Alt+→`), scrubber interactivo, respaldo ZIP, drag-and-drop, voz local |
| Servidor Headless | VPS / Raspberry Pi / PC | `./lector --hub` | Sin GUI, OPDS 1.2 (8 ext. + LRU RAM) + API sync batch/cursores + `/api/backup` + MCP `0.3.0` + Ollama/API remota |
| Tablet Android (M740) | ARM, RAM limitada | `android/src/ReaderActivity.java` | Sync bidireccional offline-first: parseo `org.json`, replay `dirty.<bookId>`, pull `/api/sync/state` con LWW por `updated_at`, descarga interactiva de cola y sync de estadísticas |
| Kindle 4 | `armv7l`, Linux 2.6.31, 256 MB RAM | `kindle/lumbre_kindle.c` + `kindle/lumbre_kindle_offline.c` (C99) | Online: `TCP_NODELAY`, `Content-Length`, `.tmp` atómico, `status`, `queue`, `sync`, `pull`, `ack`, `page`. Offline 100%: `/dev/fb0`, `mxcfb_update_data`, E-Ink Pearl 16 niveles, estado atómico. Ambos `0` warnings `-Wall -Wextra -Werror` / `--selftest` OK |
| Netbook Atom | x86_32/64, CPU modesta | Web (`web/`) o nativo liviano | Caché LRU en disco, `gzip`, `ETag`/`304`, Keep-Alive, `/download/` streaming 64 KB |

---

## 3. Hallazgos de reverse-engineering (código propio limpio)

Se clonaron (shallow `--depth 1` en `/tmp/ref-readers/`, fuera del repo) cuatro lectores open-source para estudiar sus **decisiones de arquitectura**, sin copiar código GPL/AGPL:

| Lector | Mecanismo estudiado | Parámetros / detalles observados | Decisión de diseño propia en Lumbre |
| --- | --- | --- | --- |
| **KOReader** (`frontend/cache.lua`, `cacheitem.lua`, `document/pdfdocument.lua`, `koptinterface.lua`) | Caché LRU con presupuesto en **bytes** (`size`, `avg_itemsize`, `slots = ceil(size/avg_itemsize)`), callback `onFree` para liberar memoria nativa al instante y `disk_cache` con índice en memoria. `getUsedBBox` + `autobbox` cacheados por hash de página/documento. | Evita que una sola página gigante desborde la caché (`willAccept(object.size)`). | Caché `QImage` / bytes en `native/` y caché de disco en `books.py` acotadas estrictamente por **MB totales**, nunca solo por cantidad de páginas, con evicción LRU inmediata y rechazo de ítems mayores al budget. |
| **Zathura** (`zathura/render.c`, `zathura/config.c`, `zathura/zathura.h`) | Caché LRU de páginas con tamaño por defecto `ZATHURA_PAGE_CACHE_DEFAULT_SIZE = 16` y tamaño máximo de miniaturas separado. Cola de renderizado en background que prioriza el viewport visible y delega el resto al worker. | Señales `cache-added` / `cache-invalidated`; invalida por timestamp `lru_view_time`. | Worker de renderizado persistente y cola de prefetch `page±2` cancelable al cambiar de página o libro; el viewport actual siempre previene y desplaza al prefetch. |
| **Sioyek** (`pdf_viewer/pdf_renderer.h`, `pdf_renderer.cpp`, `document_view.cpp`, `utils.cpp`) | Múltiples hilos worker con contextos independientes por hilo (`fz_context` clonado en el hilo worker), caché con `last_access_time`, `pending_render_requests` con descarte LIFO/prioridad (`pop_back`), e indexación de referencias `[n]`, figuras y ecuaciones (`SmartViewCandidate` + `Portal` + historial). | `num_cached_pages = 5` (con slices H/V para zoom alto) y búsqueda en hilo separado para nunca bloquear UI. | **Smart Jump** propio en C++/Python: detecta referencias (`[12]`, `Fig. 3`, `Tabla 2`, `Eq. (4)`), salta al destino y apila la posición previa en un stack de saltos (`back`/`forward`). Renderizado y búsqueda FTS5 completamente desacoplados del hilo UI. |
| **Plato** (`crates/core/src/document/pdf.rs`, `framebuffer/mod.rs`, `framebuffer/image.rs`, `framebuffer/transform.rs`) | Renderizado directo en escala de grises (`fz_device_gray`), ajuste de contraste gamma configurable alrededor de un punto medio `gray`, y dithering ordenado **blue noise 128×128** para **G16 (4-bit, 16 niveles de gris: `17 * i`)** y **G2 (1-bit)**. | G16 mapea `{0..255}` con `drift ∈ {-8..8}`; framebuffer en memoria plana `u8` por píxel. | Endpoint `?format=eink&crop=1` (8-bit grayscale y 4-bit 16-niveles cuantizado + autocrop de márgenes con detección de bounding box por luminancia) para reducir drásticamente el peso de transferencia y la RAM en Kindle 4 y Tablet M740. |

### Motor de renderizado, rendimiento y endurecimiento (Rondas 3–26)
Librerías nativas disponibles y verificadas vía `pkg-config`:
- `poppler-cpp`, `poppler`, `poppler-qt6`
- `libmupdf` (**opcional**, `LUMBRE_HAVE_MUPDF=1`, autodetectado por CMake vía `pkg-config` o `mupdf/fitz.h` + `libmupdf`; instalar en Arch/Omarchy con `sudo pacman -S libmupdf`, con fallback automático a `poppler-cpp`)
- `libpng16`, `libjpeg`, `libturbojpeg`
- `sqlite3`, `Qt6Quick`, `Qt6PdfQuick`

**Arquitectura implementada:**
1. **Pool persistente de 2 workers C++ (`native/src/pdf_worker.cpp`)**: backend opcional `libmupdf` (`LUMBRE_HAVE_MUPDF=1`, autodetectado por CMake) con fallback automático a `poppler-cpp` + `libpng` (y CLI `pdftoppm`/`pdftotext`), protección de límites/entrada, eliminando el overhead de `fork+exec`, autocrop de márgenes, `/locate` zero-RAM (`warm 0.020 ms` interno / `0.697 ms` en `ISLP.pdf`) y salida E-Ink 4-bit/8-bit (`?format=eink&crop=1`).
2. **Streaming, OPDS y cachés HTTP**: `/download/<rel>` transmite en bloques de 64 KB sin cargar el libro completo en RAM; `/cover/<rel>` usa caché en disco con `ETag`/`304`; OPDS 1.2 soporta 8 extensiones (`.epub`, `.pdf`, `.azw3`, `.mobi`, `.fb2`, `.djvu`, `.cbz`, `.cbr`) con caché LRU en RAM; activos estáticos con `gzip` + `ETag`/`304`; `/api/status` protegido con caché TTL; `shelf.sync` paralelo.
3. **Narración RAM acotada por bytes (`narration.py`)**: caché en RAM acotada por bytes con prioridad a Piper, *warmup* e *inflight coalescing* para evitar sintetizar el mismo fragmento en paralelo (`0.009 ms` en prefetch hit).
4. **Concurrencia, atomicidad y validación**: recolección automática de conexiones SQLite de hilos terminados (`db.py`); cursores de delta persistentes y `_sync_with_hub()` completo (`app.py`); escrituras atómicas con `mkstemp` en `memory.py` y `notebooks.py`; aborto seguro en `shelf.py`; timestamps ISO LWW, racha de 14/7 días y upsert de duración en `stats.py`; lecturas HTTP JSON acotadas y validación de URLs en `providers.py`; validación estricta de YAML y PCM en `annotations.py` y `voice.py`.
5. **Endurecimiento Rondas 24–26**: slugs de notebooks libres de colisiones (*collision-safe*), Web Spread Mode (`S`), `0` `ResourceWarning`s (`-W error::ResourceWarning`), `Content-Length` + `.tmp` atómico en `kindle/lumbre_kindle.c`, modo 100% offline en `kindle/lumbre_kindle_offline.c` (`/dev/fb0` + `mxcfb_update_data` + 16 niveles E-Ink Pearl + estado atómico), corrección LWW multi-dispositivo, rollback atómico en restauración de backup, consistencia SSOT de memoria y `native/bin/look-qa` aislado (`13/13` capturas).

---

## 4. Memoria Persistente SSOT del Agente (`memory.py`)

Ubicación configurable por `LECTOR_MEMORY` (por defecto `<biblioteca>/memoria/`). Todos los archivos son **Markdown + YAML frontmatter** abiertos, legibles por humanos y compatibles con Obsidian/git.

```text
<LECTOR_MEMORY>/
├── perfil.md          # Preferencias, nivel, ritmo y estilo de lectura del usuario
├── dudas.md           # Conceptos y dudas abiertas con estado (abierta/resuelta)
├── conexiones.md      # Conexiones entre libros e ideas cruzadas
└── libros/
    └── <slug>.md      # Memoria episódica por libro (resumen vivo, hitos, debates)
```

### Índice SQLite FTS5 (`<1 ms`)
- Tabla virtual `memory_fts` (`unicode61 remove_diacritics 2`) indexando `entry_id`, `scope`, `book_slug`, `title`, `tags`, `body`.
- Permite recuperación selectiva de contexto para el agente (solo los fragmentos relevantes al prompt actual, sin inflar tokens).

### Protocolo de deltas idempotentes (`/api/sync/memory`)
Cada cambio desde cualquier dispositivo es un delta JSON inmutable:
```json
{
  "id": "uuid-o-hash-estable",
  "device_id": "tablet-m740",
  "timestamp": "2026-12-29T04:00:00Z",
  "scope": "libro|perfil|dudas|conexiones",
  "book_slug": "opcional",
  "op": "upsert|append|resolve",
  "content": "Texto en Markdown",
  "hash": "sha256(contenido normalizado)"
}
```
- La aplicación es **idempotente**: reenviar el mismo `hash` o `id` no duplica entradas.
- La tabla de log de deltas en SQLite permite sincronización incremental (`?since=<cursor>`) entre múltiples dispositivos y propagación inmediata al servidor MCP built-in.

---

## 5. Notebooks Markdown, Sync Nativo, OPDS 1.2 y MCP Built-in

### Notebooks (`notebooks.py`)
- Carpeta configurable por `LECTOR_NOTEBOOKS` (por defecto `<biblioteca>/notebooks/`).
- Formato Markdown + YAML frontmatter, compatible con Obsidian, con bloque gestionado (`<!-- lumbre:annotations:start -->` / `<!-- lumbre:annotations:end -->`).
- Merge idempotente (algoritmo heredado de `biblioteca-sync/server/notebook_merge.py`).
- Sincronización automática bidireccional entre `annotations` en SQLite (con edición `PATCH`, color `orange` y columna `updated_at`) y el archivo `<slug>.md` del libro.

### API de sincronización nativa y OPDS 1.2

| Endpoint | Método | Función |
| --- | --- | --- |
| `/api/status` | `GET` | Estado del hub, conteos de libros/notebooks/memoria/dispositivos y modo |
| `/api/backup` | `GET`/`POST` | Exportación y restauración completa de respaldo ZIP |
| `/api/sync/state` | `GET`/`POST` | Sincroniza posición de lectura y estado (soporta batch + cursores de delta) por `book_id` + `device_id` |
| `/api/sync/notebooks` | `GET`/`POST` | Lista/descarga y merge idempotente de notebooks Markdown |
| `/api/sync/memory` | `GET`/`POST` | Pull incremental (`?since=`) y push de deltas idempotentes SSOT |
| `/api/sync/stats` | `GET`/`POST` | Estadísticas unificadas (racha 14/7 días, tiempo diario, progreso multi-dispositivo) |
| `/api/devices` | `GET`/`POST` | Registro de dispositivos, heartbeat y estado de cola |
| `/api/devices/<id>/queue` | `GET`/`POST`/`DELETE` | Cola de envío de libros por dispositivo (`send_to_device`) |
| `/opds` | `GET` | Feed OPDS 1.2 Atom XML raíz y por categoría (8 extensiones + LRU en RAM) |
| `/opds/opensearch.xml` | `GET` | Descriptor OpenSearch |
| `/opds/search?q=...` | `GET` | Búsqueda en catálogo OPDS |
| `/download/<rel>` | `GET` | Descarga segura de libros (anti path-traversal, streaming 64 KB) |
| `/cover/<rel>` | `GET` | Portada extraída de EPUB o primera página PDF |

### Servidor MCP `0.3.0` built-in (`mcp_server.py` / `./lector --mcp`)
- JSON-RPC 2.0 sobre `stdio`, sin dependencias externas.
- Métodos de protocolo: `initialize`, `ping`, `tools/list`, `tools/call`, `resources/list` y `resources/read`.
- Recursos expuestos (`resources/read`):
  - `lumbre://catalog`
  - `lumbre://memory/*` (por alcance y `lumbre://memory/libro/<slug>`)
  - `lumbre://notebooks/<name>`
  - `lumbre://annotations/<book_id>`
- Tools expuestas: `lumbre_status`, `list_books`, `search_books`, `search_text` (FTS5), `get_reading_state`, `get_annotations`, `add_annotation`, `update_annotation`, `delete_annotation`, `export_study_pack`, `list_notebooks`, `read_notebook`, `memory_search`, `memory_add`, `reading_stats`, `list_devices`, `send_to_device`.

---

## 6. Agente Omnipotente (`actions.py` + `providers.py`)

### Comandos compuestos en español rioplatense
El router local determinístico (`<1 ms`) soporta cadenas compuestas separadas por conectores (`"y"`, `"después"`, `"luego"`, `";"`), ejecutando cada paso en orden y con rollback:
- *"andá a la página 5 y subrayá el segundo párrafo en cian con nota: clave para el parcial"*
- *"traé mis subrayados de X y armame un debate difícil"* (inyecta subrayados + memoria relevante en el prompt del LLM)
- *"mandale este libro a la tablet"* / *"sincronizá los dispositivos"* / *"deshacé la última acción"*

### Nuevas acciones multi-dispositivo
- `send_to_device(book, target)`: encola en la cola nativa `/api/devices/<target>/queue` y ofrece fallback automático por LocalSend HTTP/LAN o `adb push` si el dispositivo está conectado localmente.
- `sync_devices()`: dispara sincronización de estado, notebooks, memoria y estadísticas.
- `undo_last_action()`: revierte la última mutación reversible registrada (p. ej. anotación/marcador/velocidad/posición).

### Proveedores LLM (`providers.py`)
1. `MockProvider` (determinístico para tests y modo offline sin modelo).
2. `OllamaProvider` (local opcional, `LECTOR_OLLAMA_URL`, default `http://127.0.0.1:11434`, `LECTOR_OLLAMA_MODEL`).
3. `ChatGPTProvider` (plan ChatGPT OAuth local).
4. `OpenAIProvider` (`OPENAI_API_KEY`).

---

## 7. Suites de pruebas y benchmarks verificados (Rondas 24–26)

### Suites de verificación
- **Python (`python3 -W error::ResourceWarning -m unittest discover -s tests -v`)**: `176 passed, 4 skipped`, `0` `ResourceWarning`s
- **Node (`node --test tests/flow.test.mjs`)**: `20/20 passed`
- **Nativo Qt6 (`./native/bin/build && ./native/bin/test`)**: `70 passed, 1 skipped`, `0` warnings (`-Wall -Wextra`), QA headless aislado con `native/bin/look-qa` (`13/13` capturas vía `OMARCHY_LOOK_*`)
- **Kindle 4 C (`kindle/lumbre_kindle.c` + `kindle/lumbre_kindle_offline.c`)**: `0` warnings con `-std=c99 -O2 -Wall -Wextra -Werror`, `--selftest` OK en ambos modos (online y 100% offline)

### Benchmarks head-to-head en PDFs pesados (`python3 tests/bench_head_to_head.py`)

#### `ISLP.pdf` (19.1 MB, 613 páginas)

| Operación | Motor de sistema | Lumbre | Mejora / Ahorro |
| --- | --- | --- | --- |
| Render PDF (cold) | `pdftoppm` `268.07 ms` | `cpp-worker` **`50.15 ms`** | **5.35×** |
| Render PDF (LRU) | `pdftoppm` `268.07 ms` | **`0.0017 ms`** | **157,969×** |
| Render PDF (prefetch) | `pdftoppm` `268.07 ms` | **`0.0035 ms`** | **75,770×** |
| Peso E-Ink 4-bit + autocrop | `240.5 KB` | **`72.3 KB`** | **69.9% menos peso** |
| Búsqueda texto completo | `pdftotext` full scan `5,097.71 ms` | FTS5 **`1.03 ms`** | **4,956×** |
| `/locate` (warm) | `pdftotext -bbox` `47.98 ms` | **`0.697 ms`** | **68.8×** |

#### `Introduction to Probability` (10.5 MB, 630 páginas)

| Operación | Motor de sistema | Lumbre | Mejora / Ahorro |
| --- | --- | --- | --- |
| Render PDF (cold) | `pdftoppm` `432.45 ms` | `cpp-worker` **`70.23 ms`** | **6.16×** |
| Render PDF (LRU) | `pdftoppm` `432.45 ms` | **`0.0042 ms`** | **102,719×** |
| Peso E-Ink 4-bit + autocrop | `236.9 KB` | **`74.6 KB`** | **68.5% menos peso** |
| Búsqueda texto completo | `pdftotext` full scan `4,152.00 ms` | FTS5 **`2.70 ms`** | **1,539×** |

### Benchmarks internos (`python3 tests/bench_perf.py`)

| Métrica | Resultado verificado | Notas |
| --- | --- | --- |
| Búsqueda FTS5 (2000 fragmentos) | `p50=0.53 ms` · `p99=0.71 ms` | SQLite FTS5 `unicode61` |
| `shelf.sync` | cold `54.9 ms` · warm `0.20 ms` | stat-cache + escaneo paralelo |
| `/locate` | cold `30.2 ms` · warm `0.020 ms` | zero-RAM |
| Render PDF (`cpp-worker` pool) | cold `41.8 ms` · LRU `0.001 ms` | Pool de 2 workers `poppler-cpp` (o `libmupdf` opcional) |
| Render E-Ink 4-bit + autocrop | **66.1% menos peso** | `?format=eink&crop=1` |
| Narración prefetch hit | `0.009 ms` | RAM acotada por bytes + Piper priority + *warmup* |
| Estrés HTTP concurrente (16 clientes, 256 reqs) | `p50=19.9 ms` · `err=0` | `peak_py=4.5 MB` · `RSS=40.7 MB` |

### Resumen de rondas completadas (Rondas 1–26)
- **Rondas 1–2:** Baseline verde, arquitectura unificada, modos `hub-gui`/`headless`/`device`/`--mcp`, `memory.py` (SSOT + FTS5 + deltas), `notebooks.py`, `stats.py`, `opds.py`, `/api/sync/*`, `/api/devices`, `mcp_server.py`, comandos compuestos y `OllamaProvider`.
- **Rondas 3–4:** Pool persistente C++ `poppler-cpp`, caché LRU acotada por MB, `?format=eink&crop=1`, HTTP `ETag`/`304`/Keep-Alive, cliente Qt6 con `PageImageCache`, prefetch `page±2`, *Smart Jump*, panel `Sync` y QA `OMARCHY_LOOK_*`.
- **Rondas 5–17:** Cliente nativo Kindle 4 en C99 (`kindle/lumbre_kindle.c`), sync bidireccional offline-first en Android (`android/src/ReaderActivity.java`), lectura (`dark`/`sepia`/`paper`, tipografía `18–36 px`, `Ctrl+K`, `Ctrl+G`, `Ctrl+PgUp/Dn`, `M`, `Shift+H`, `Ctrl+F`, `Ctrl+B`, `Z`/`Esc`, drag-and-drop), endurecimiento de seguridad y concurrencia (`mkstemp`, streaming 64 KB, gzip, TTL `/api/status`, reaping SQLite, validación YAML/PCM/URL/JSON, coalescing RAM-first en narración).
- **Rondas 18–23:** Biblioteca visual (`Ctrl+L`), búsqueda global multi-libro (`Ctrl+Shift+F`), modo doble página PDF (`S`), modo selección visual (`V`/`J`/`K`/`Y`), *Smart Jump v2* (`Alt+←`/`Alt+→`), *scrubber* interactivo de capítulos, edición `PATCH` de anotaciones + color `orange`, respaldo/restauración ZIP (`/api/backup`), racha de 14/7 días, bloques gestionados en notebooks (`<!-- lumbre:annotations:start/end -->`) + `annotations.updated_at`, MCP `0.3.0` (`update_annotation`, `delete_annotation`, `export_study_pack`, `lumbre://memory/*`), cursores persistentes de delta + `/api/sync/state` batch + `_sync_with_hub()` completo, OPDS con 8 extensiones + LRU en RAM, caché RAM de narración acotada por bytes + prioridad Piper + *warmup*, `/locate` zero-RAM + `shelf.sync` paralelo, descarga interactiva de cola + sync de estadísticas en Android, Kindle 4 con `TCP_NODELAY`/`pull`/`ack`/`updated_at`, y matriz `native/bin/look-qa` ampliada a 13 capturas.
- **Rondas 24–26:** Benchmarks reales head-to-head (`tests/bench_head_to_head.py`) sobre `ISLP.pdf` (5.35× render, 157,969× LRU, 75,770× prefetch, 69.9% ahorro E-Ink4+crop, 4,956× FTS5, 68.8× `/locate`) e `Introduction to Probability` (6.16× render, 102,719× LRU, 68.5% ahorro E-Ink4+crop, 1,539× FTS5); backend opcional `libmupdf` (`LUMBRE_HAVE_MUPDF=1`, autodetectado por CMake, fallback automático a `poppler-cpp`); modo Kindle 4 100% offline (`kindle/lumbre_kindle_offline.c`: `/dev/fb0` + `mxcfb_update_data` + E-Ink Pearl 16 niveles + estado atómico); slugs de notebooks sin colisiones; Web Spread Mode (`S`); `0` `ResourceWarning`s (`-W error::ResourceWarning`); `Content-Length` + `.tmp` atómico en Kindle online; fix LWW multi-dispositivo; rollback atómico en backup; consistencia SSOT de memoria; y `native/bin/look-qa` aislado (`13/13` capturas). Suites verdes: Python `176 passed, 4 skipped`, Node `20/20`, Qt6 `70 passed, 1 skipped, 0 warnings`, Kindle C99 online + offline `0 warnings / --selftest OK`.
