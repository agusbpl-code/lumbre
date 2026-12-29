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
| E-Reader (Kindle 4) | KOReader + `bibliotecasync.koplugin` (Lua) | Cliente C nativo mínimo portable (`docs/port-kindle4.md`) + OPDS/E-Ink fallback |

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

Un mismo binario/entrypoint (`./lector` / `app.py`) soporta tres modos:

| Modo | Invocación | Bind por defecto | Rol |
| --- | --- | --- | --- |
| `hub-gui` | `./lector` o `./native/bin/lector_native` | `127.0.0.1:8765` (opcional LAN) | App de escritorio Qt6/Omarchy + hub local + voz/agente |
| `headless` | `./lector --hub --host 0.0.0.0 --port 8788` | Configurable (`0.0.0.0:8788`) | Servidor puro sin GUI ni dependencias gráficas (`systemd --user`, VPS, Raspberry Pi) |
| `device` | `LUMBRE_HUB_URL=http://<hub>:8788` | Local/cliente | Modo offline-first: lee y anota en SQLite/MD local y sincroniza deltas al reconectar |
| `mcp` | `./lector --mcp` | stdio (JSON-RPC 2.0) | Servidor MCP built-in para agentes externos |

### Matriz de plataformas objetivo

| Plataforma | Perfil de hardware | Cliente | Render / Sync |
| --- | --- | --- | --- |
| PC Omarchy | x86_64, RAM abundante, GPU | Nativo C++/Qt6 (`native/`) | Worker `poppler-cpp`, caché RAM en MB, 60fps, Smart Jump, voz local |
| Servidor Headless | VPS / Raspberry Pi / PC | `./lector --hub` | Sin GUI, OPDS 1.2 + API sync + MCP + Ollama/API remota |
| Tablet Android (M740) | ARM, RAM limitada | `android/src/ReaderActivity.java` | `?format=eink&crop=1`, sync nativo `/api/sync/*`, offline-first |
| Kindle 4 | `armv7l`, Linux 2.6.31, 256 MB RAM | Cliente C mínimo (prototipo Ronda 5) | Framebuffer E-Ink 4-bit/8-bit, `?format=eink&crop=1`, mínimo peso |
| Netbook Atom | x86_32/64, CPU modesta | Web (`web/`) o nativo liviano | Caché LRU en disco, HTTP `ETag`/`304`, Keep-Alive |

---

## 3. Hallazgos de reverse-engineering (código propio limpio)

Se clonaron (shallow `--depth 1` en `/tmp/ref-readers/`, fuera del repo) cuatro lectores open-source para estudiar sus **decisiones de arquitectura**, sin copiar código GPL/AGPL:

| Lector | Mecanismo estudiado | Parámetros / detalles observados | Decisión de diseño propia en Lumbre |
| --- | --- | --- | --- |
| **KOReader** (`frontend/cache.lua`, `cacheitem.lua`, `document/pdfdocument.lua`, `koptinterface.lua`) | Caché LRU con presupuesto en **bytes** (`size`, `avg_itemsize`, `slots = ceil(size/avg_itemsize)`), callback `onFree` para liberar memoria nativa al instante y `disk_cache` con índice en memoria. `getUsedBBox` + `autobbox` cacheados por hash de página/documento. | Evita que una sola página gigante desborde la caché (`willAccept(object.size)`). | Caché `QImage` / bytes en `native/` y caché de disco en `books.py` acotadas estrictamente por **MB totales**, nunca solo por cantidad de páginas, con evicción LRU inmediata y rechazo de ítems mayores al budget. |
| **Zathura** (`zathura/render.c`, `zathura/config.c`, `zathura/zathura.h`) | Caché LRU de páginas con tamaño por defecto `ZATHURA_PAGE_CACHE_DEFAULT_SIZE = 16` y tamaño máximo de miniaturas separado. Cola de renderizado en background que prioriza el viewport visible y delega el resto al worker. | Señales `cache-added` / `cache-invalidated`; invalida por timestamp `lru_view_time`. | Worker de renderizado persistente y cola de prefetch `page±2` cancelable al cambiar de página o libro; el viewport actual siempre previene y desplaza al prefetch. |
| **Sioyek** (`pdf_viewer/pdf_renderer.h`, `pdf_renderer.cpp`, `document_view.cpp`, `utils.cpp`) | Múltiples hilos worker con contextos independientes por hilo (`fz_context` clonado en el hilo worker), caché con `last_access_time`, `pending_render_requests` con descarte LIFO/prioridad (`pop_back`), e indexación de referencias `[n]`, figuras y ecuaciones (`SmartViewCandidate` + `Portal` + historial). | `num_cached_pages = 5` (con slices H/V para zoom alto) y búsqueda en hilo separado para nunca bloquear UI. | **Smart Jump** propio en C++/Python: detecta referencias (`[12]`, `Fig. 3`, `Tabla 2`, `Eq. (4)`), salta al destino y apila la posición previa en un stack de saltos (`back`/`forward`). Renderizado y búsqueda FTS5 completamente desacoplados del hilo UI. |
| **Plato** (`crates/core/src/document/pdf.rs`, `framebuffer/mod.rs`, `framebuffer/image.rs`, `framebuffer/transform.rs`) | Renderizado directo en escala de grises (`fz_device_gray`), ajuste de contraste gamma configurable alrededor de un punto medio `gray`, y dithering ordenado **blue noise 128×128** para **G16 (4-bit, 16 niveles de gris: `17 * i`)** y **G2 (1-bit)**. | G16 mapea `{0..255}` con `drift ∈ {-8..8}`; framebuffer en memoria plana `u8` por píxel. | Endpoint `?format=eink&crop=1` (8-bit grayscale y 4-bit 16-niveles cuantizado + autocrop de márgenes con detección de bounding box por luminancia) para reducir drásticamente el peso de transferencia y la RAM en Kindle 4 y Tablet M740. |

### Motor de renderizado y memoria (Ronda 3)
Librerías nativas ya disponibles en este entorno (verificadas vía `pkg-config`):
- `poppler-cpp`, `poppler`, `poppler-qt6`
- `libpng16`, `libjpeg`, `libturbojpeg`
- `sqlite3`, `Qt6Quick`, `Qt6PdfQuick`

**Estrategia:**
1. Eliminar copias redundantes de PDFs completos en RAM (lectura streaming / caché acotada con path en disco cuando el archivo viene de `shelf`).
2. Worker persistente sobre `poppler-cpp` (eliminando el overhead de `fork+exec` de `pdftoppm`/`pdftotext` por cada página) con fallback limpio a `pdftoppm`/`pdftotext` si el binario no está compilado.
3. Caché persistente en disco con evicción LRU acotada en MB (configurable vía env).
4. HTTP/1.1 óptimo: `ETag`, `304 Not Modified`, `Keep-Alive`, respuestas acotadas y FTS5 incremental sin bloquear requests concurrentes.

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
- Formato Markdown + YAML frontmatter, compatible con Obsidian.
- Merge idempotente (algoritmo heredado de `biblioteca-sync/server/notebook_merge.py`).
- Sincronización automática bidireccional entre `annotations` en SQLite y el archivo `<slug>.md` del libro.

### API de sincronización nativa y OPDS 1.2

| Endpoint | Método | Función |
| --- | --- | --- |
| `/api/status` | `GET` | Estado del hub, conteos de libros/notebooks/memoria/dispositivos y modo |
| `/api/sync/state` | `GET`/`POST` | Sincroniza posición de lectura y estado por `book_id` + `device_id` |
| `/api/sync/notebooks` | `GET`/`POST` | Lista/descarga y merge idempotente de notebooks Markdown |
| `/api/sync/memory` | `GET`/`POST` | Pull incremental (`?since=`) y push de deltas idempotentes SSOT |
| `/api/sync/stats` | `GET`/`POST` | Estadísticas unificadas (racha, tiempo diario, progreso multi-dispositivo) |
| `/api/devices` | `GET`/`POST` | Registro de dispositivos, heartbeat y estado de cola |
| `/api/devices/<id>/queue` | `GET`/`POST`/`DELETE` | Cola de envío de libros por dispositivo (`send_to_device`) |
| `/opds` | `GET` | Feed OPDS 1.2 Atom XML raíz y por categoría |
| `/opds/opensearch.xml` | `GET` | Descriptor OpenSearch |
| `/opds/search?q=...` | `GET` | Búsqueda en catálogo OPDS |
| `/download/<rel>` | `GET` | Descarga segura de PDF/EPUB (anti path-traversal) |
| `/cover/<rel>` | `GET` | Portada extraída de EPUB o primera página PDF |

### Servidor MCP built-in (`mcp_server.py` / `./lector --mcp`)
- JSON-RPC 2.0 sobre `stdio`, sin dependencias externas.
- Tools expuestas: `lumbre_status`, `list_books`, `search_books`, `search_text` (FTS5), `get_annotations`, `list_notebooks`, `read_notebook`, `memory_search`, `memory_add`, `reading_stats`, `list_devices`, `send_to_device`.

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

## 7. Plan de rendimiento y benchmarks

| Métrica | Objetivo | Cómo se mide |
| --- | --- | --- |
| Búsqueda FTS5 (2000 fragmentos) | `p95 < 2 ms` | `tests/bench_perf.py` |
| Búsqueda Memoria SSOT FTS5 | `p95 < 1 ms` | `tests/bench_perf.py` |
| Router local de acciones | `p95 < 1 ms` | `tests/test_actions.py` |
| Render PDF cache hit (RAM/disco) | `p95 < 5 ms` | `tests/bench_perf.py` |
| Render E-Ink 4-bit + autocrop | Menor peso PNG vs RGB original (>50% ahorro típico) | `tests/bench_perf.py` |
| Estrés HTTP concurrente (16 clientes) | 0 errores, p50/p95/p99 acotados, RSS estable | `tests/bench_perf.py` |
| Cliente nativo Qt6 | 0 warnings `-Wall -Wextra`, 60fps en scroll/navegación | `./native/bin/build && ./native/bin/test` + `omarchy agent look app` |

### Hoja de ruta de rondas
- **Ronda 1 (actual):** Baseline verde, reverse-engineering (KOReader, Sioyek, Plato, Zathura + `biblioteca-sync`), y `docs/arquitectura-unificada.md`.
- **Ronda 2:** Modos `hub-gui`/`headless`/`device`, `memory.py` (SSOT + FTS5 + deltas), `notebooks.py`, `stats.py`, `opds.py`, `/api/sync/*`, `/api/devices`, `mcp_server.py`, comandos compuestos + `OllamaProvider` en `actions.py`/`providers.py`.
- **Ronda 3:** Worker persistente C++ sobre `poppler-cpp`, eliminación de copias PDF en RAM, caché LRU en disco acotada por MB, `?format=eink&crop=1` (8-bit/4-bit + autocrop), HTTP `ETag`/`304`/Keep-Alive, `bench_perf.py` con 16 clientes y RSS.
- **Ronda 4:** Cliente Qt6 (`native/src/`) con caché `QImage` por MB, prefetch `page±2`, toggles E-Ink/autocrop, *Smart Jump* con stack de navegación, panel Dispositivos/Sync/Memoria, QA visual con `omarchy agent look app`.
- **Ronda 5+:** Prototipo y diseño Kindle 4 (`docs/port-kindle4.md`), paridad `web/` y `android/src/ReaderActivity.java`, auditoría de seguridad (`tests/test_security.py`), perfilado `cProfile`, docs finales y ciclo continuo de optimización.
