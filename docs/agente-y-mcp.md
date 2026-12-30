# Agente IA, contexto en 2 capas y servidor MCP en Lux

Lux está diseñado como un lector **agent-first** open-source: el agente entiende exactamente lo que estás leyendo en pantalla, puede consultar otras páginas, notas y libros bajo demanda, y mantiene memoria persistente en archivos Markdown abiertos.

---

## 1. Arquitectura de contexto en 2 capas

En lugar de enviar todo el libro en cada pregunta o depender de *roundtrips* para preguntas simples, Lux combina dos capas:

### Capa 1 — Contexto inmediato (0 ms extra)
En cada consulta desde la barra inferior **`LUX AI`** (`a`):
- El cliente nativo (`lux/src/main.blood`) extrae el texto visible de la página actual con MuPDF (hasta `8192` bytes) y lo envía junto con `id`, `position` y `title` a `POST /ask`.
- `books.repair_shifted_cid_text()` repara automáticamente líneas de PDF con fuentes CID desplazadas `-31` (sin `ToUnicode`) antes de enviarlas al modelo.
- En `app.py` / `providers.py`, el texto visible **siempre tiene prioridad** y se antepone bajo el encabezado:
  ```text
  --- Página visible actualmente en pantalla (Pág. N de «Título», book_id=<id>) ---
  ```
- En libros **EPUB** (donde el número de página renderizado por MuPDF no coincide con el índice de fragmentos almacenado en `book['parts']`), `app.py` alinea automáticamente `index` al fragmento con mayor solapamiento léxico contra el texto visible en pantalla.
- Los documentos abiertos por CLI fuera del catálogo también funcionan mediante un contexto efímero en memoria.

### Capa 2 — Herramientas MCP bajo demanda (`mcp_server.py`)
Lux incluye un servidor **MCP (`Model Context Protocol`)** built-in (JSON-RPC 2.0 sobre `stdio`, stdlib pura de Python) que se ejecuta con:

```sh
./lux-server --mcp
```

El agente puede decidir cuándo leer otras páginas, revisar el índice, buscar con SQLite FTS5, leer o guardar anotaciones, o consultar memoria persistente entre sesiones y libros.

---

## 2. Herramientas y recursos MCP disponibles

### Herramientas (`tools/list`)

| Categoría | Herramienta | Propósito |
| --- | --- | --- |
| **Lectura y navegación** | `read_pages` | Lee texto de un rango de páginas o secciones (`book_id`, `from_page`, `to_page`; máx. 10 entradas / 24 000 chars, con reparación CID) |
| **Lectura y navegación** | `get_toc` | Devuelve el índice / capítulos del libro (`book_id`) |
| **Búsqueda** | `search_text` | Búsqueda de texto completo (SQLite FTS5) en un libro o en toda la biblioteca |
| **Biblioteca** | `list_books`, `search_books` | Lista y busca libros en el catálogo |
| **Anotaciones** | `get_annotations`, `add_annotation`, `update_annotation`, `delete_annotation` | Consulta y gestiona subrayados, notas y marcadores |
| **Memoria persistente** | `memory_search`, `memory_add` | Busca y guarda hechos en archivos Markdown abiertos (`LECTOR_MEMORY`) |
| **Notebooks y estudio** | `list_notebooks`, `read_notebook`, `export_study_pack` | Consulta cuadernos compatibles con Obsidian y exporta packs de estudio |
| **Sincronización y estado** | `lumbre_status`, `reading_stats`, `get_reading_state`, `list_devices`, `send_to_device` | Estado del hub, estadísticas de lectura y envío a Kindle/tablet |

### Recursos (`resources/list`)
- `lumbre://catalog`
- `lumbre://memory/*`
- `lumbre://notebooks/<name>`
- `lumbre://annotations/<book_id>`

---

## 3. Conectar el MCP de Lux a agentes CLI

### `agy` (Antigravity CLI)

```sh
agy mcp add lux -- /ruta/a/lux/lux-server --mcp
agy mcp list
```

### Clientes MCP genéricos (`stdio`)

```json
{
  "mcpServers": {
    "lux": {
      "command": "/ruta/a/lux/lux-server",
      "args": ["--mcp"]
    }
  }
}
```

---

## 4. Proveedores IA y selector dinámico de modelos

Desde el modal **Configuración** (ícono de *sliders* en la barra inferior de `lux`), el usuario puede elegir el proveedor IA (`local_cli`, `gemini`, `openai`, `chatgpt`, `ollama`, `mock`).

- Al seleccionar un proveedor o tocar **`Modelo IA (<provider>) ›`**, `lux` consulta dinámicamente **`GET /models/<provider>`** en `lux-server` y abre el selector de modelos.
- La selección se persiste en `POST /config` (`settings`: `provider` y `provider_model`).
- Por defecto en una base de datos vacía, el proveedor inicial es `mock` (offline) para no requerir credenciales en el primer arranque.
- Para `local_cli`, `app.py` detecta ejecutables disponibles en `PATH` (`LECTOR_CLI_COMMAND`, `agy`, `gemini`, `claude`, `codex`) y, cuando `agy` está presente, lista también sus modelos (`agy:<modelo>`).

---

## 5. Barra `LUX AI` y dictado por voz

- **Atajos de edición en modo texto (`LUX AI`, `BUSCAR`, `IR A`):**
  - *Key-repeat* nativo en Wayland habilitado únicamente dentro de `text_mode` (no afecta el rendimiento del paso de páginas en PDF/EPUB).
  - `Ctrl+Backspace` / `Ctrl+W`: borrar palabra hacia la izquierda.
  - `Delete` / `Ctrl+Delete`: borrar carácter / palabra hacia la derecha.
  - `←` / `→`, `Ctrl+←` / `Ctrl+→`, `Home` / `Ctrl+A`, `End` / `Ctrl+E`: mover cursor con scroll horizontal automático.
  - `Ctrl+U`: limpiar toda la línea.
  - `Ctrl+V` / `Ctrl+C`: pegar (en la posición del cursor) y copiar vía `wl-paste` / `wl-copy`.
  - Entrada directa de caracteres UTF-8 (`áéíóúñ¿¡`).
- **Dictado por voz (micrófono):**
  - Captura PCM mono 16 kHz con `pw-record --raw` (fallback a `arecord` / `parecord`) y envía a `POST /transcribe/pcm`.
  - Transcribe con **TinyASR** (CLI externo opcional para mantener la licencia **MIT** de Lux) con fallback automático a Vosk. Ver [voz-y-wake-word.md](voz-y-wake-word.md).

---

## 6. Barra flotante de selección y diccionarios locales

Al seleccionar texto en la página, Lux distingue entre acciones locales determinísticas (respuesta instantánea, sin LLM) y *presets* enviados al agente IA (identificados con el ícono de robot):

| Tipo | Acciones | Comportamiento |
| --- | --- | --- |
| **Local (sin LLM)** | `Subrayar`, `Copiar`, `Definir`, `Wiki` | `Definir` consulta diccionarios locales vía `GET /lookup/define?q=...`; `Wiki` consulta resúmenes REST de Wikipedia vía `GET /lookup/wiki?q=...` (intenta `es` y luego `en`). |
| **Agente IA (`🤖`)** | `Traducir`, `En simple`, `Deep`, `Wiki` | Envían `preset` (`translate`, `simple`, `deep`, `wiki`) + `selection` a `POST /ask`, reutilizando la página visible y las herramientas MCP si hace falta. |

### Formato de diccionarios locales

`lookup.py` escanea los archivos `*.json` y `*.tsv` en `~/.local/share/lector-omarchy/dictionaries/` (o la ruta configurada en `LECTOR_DICTIONARIES`). La búsqueda ignora mayúsculas/tildes y prueba un fallback simple de plurales (`-es` / `-s` para términos de más de 4 letras).

- **JSON (mapa término → definición):**
  ```json
  {
    "Entropía": "Medida del desorden en un sistema.",
    "Heurística": "Atajo mental para resolver problemas."
  }
  ```
- **JSON (lista de objetos):**
  ```json
  [
    { "term": "Árbol", "definition": "Planta perenne de tallo leñoso." }
  ]
  ```
- **TSV (`término<TAB>definición`, ignorando líneas vacías o `#`):**
  ```tsv
  # Glosario personal
  Algoritmo	Secuencia finita de pasos.
  ```

---

## 7. Roadmap abierto

- **Tool-calling loop nativo para APIs directas:** reutilizar `mcp_server.call_tool()` desde un loop acotado en `app.py` para proveedores HTTP (`gemini`, `openai`, `ollama`) con las mismas herramientas y memoria persistente.
