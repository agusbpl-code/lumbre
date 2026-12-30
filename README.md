# Lux

Sitio oficial y benchmarks: [lux-reader.cloud.run](https://lux-reader.cloud.run)

**Lux** (repositorio `lux`) es un lector nativo de PDF y EPUB para Linux/Omarchy escrito en **Blood** con **MuPDF**, **Cairo**, **SQLite FTS5** y **Wayland nativo** (con fallback automático a **X11**). Arranca en modo foco en milisegundos con un binario liviano y puede conectarse de forma opcional a **`lux-server`** (`./lux-server` (puerto `8788` por defecto) y `./lux-server --mcp` (servidor MCP por `stdio`)) para agente de IA y narración TTS local u online.

El proyecto conserva además el cliente **Qt6** (`native/`), la interfaz web en Chromium (`web/`), el widget de barra de Omarchy y los clientes para Kindle 4 y Android. Los identificadores internos (`lumbre`, `LUMBRE_*`, `LECTOR_*`, `lector_native`) se preservan por compatibilidad.

## Instalación rápida

### 1. Release binario

```sh
tar -xzf lux-v0.1.0-linux-x86_64.tar.gz && cd lux-v0.1.0-linux-x86_64 && ./install.sh
```

### 2. Arch / Omarchy (`PKGBUILD`)

```sh
cd packaging && makepkg -si
```

### 3. Desde fuente con Blood

```sh
./lux/bin/build
```

`./lux/bin/build` compila el binario oficial en `lux/build/lux`, actualiza `lux.desktop` e instala `lux` y `lux-server` en `~/.local/bin/`.

## Benchmarks verificados

Medidos directamente en esta máquina con `python3 tests/bench_readers.py` sobre **`ISLP.pdf`** (613 págs., 19.12 MiB). Hardware: `11th Gen Intel(R) Core(TM) i5-1155G7 @ 2.50GHz (4 cores / 8 threads)`, `15.26 GiB` RAM, Omarchy (`7.3.10-6-omarchy`), harness `Xvfb :99 1280x900x24 (LIBGL_ALWAYS_SOFTWARE=1)`, commit `c013edc`. Reporte completo y notas metodológicas en [landing-export/benchmarks-readers.md](landing-export/benchmarks-readers.md).

| Lector | Motor | Arranque / 1.ª pág. (`p50` / `p95`) | RAM pág. 2 `RSS` (`p50` / `p95`) | RAM +20 págs. `RSS` (`p50` / `p95`) | Búsqueda texto completo | Modo E-Ink recortado |
| --- | --- | --- | --- | --- | --- | --- |
| **Lux Blood (v7 Full)** | Blood 0.0.26 + MIT-SHM + Cairo + Wayland + 4t-FTS5 + libmupdf + HTTP | 235 ms (p95 374 ms) | 28.6 MB (p95 28.6 MB) | 49.6 MB (p95 49.6 MB) | FTS5 4-hilos: **0.212 ms** (`regression`) / **0.023 ms** (`Bonferroni`) *(indexado inicial 4t: **572 ms**)* | Sí (visual `c` + `crop4`; sin PNG hub) |
| **MuPDF GUI** | X11 + MuPDF (C nativo) | 279 ms (p95 284 ms) | 26.4 MB (p95 26.5 MB) | 32.4 MB (p95 32.5 MB) | No instrumentable con precisión en GUI | No |
| **Evince** | GTK3 + Poppler | 579 ms (p95 736 ms) | 158.1 MB (p95 158.8 MB) (7 procs) | 173.3 MB (p95 173.9 MB) | No instrumentable con precisión en GUI | No |
| **GNOME Papers** | GTK4 + Poppler (sucesor de Evince) | 598 ms (p95 607 ms) | 221.4 MB (p95 221.5 MB) | 257.5 MB (p95 257.9 MB) | No instrumentable con precisión en GUI | No |
| **KOReader** | LuaJIT + SDL2 + MuPDF | 650 ms (p95 658 ms) | 166.8 MB (p95 176.0 MB) (2 procs) | 223.5 MB (p95 244.1 MB) | No instrumentable con precisión en GUI | Render local en dispositivo (sin pipeline PNG hub) |
| **Zathura** | GTK3 + MuPDF (pdf-mupdf) | 682 ms (p95 686 ms) | 197.8 MB (p95 198.0 MB) | 220.6 MB (p95 221.0 MB) | No instrumentable con precisión en GUI | No |
| **Lux (lumbre)** *(Qt6)* | Qt6 + Python `app.py` + C++ worker (`poppler-cpp`) | App ready: 930 ms (p95 948 ms)<br>Abrir ISLP: 1692 ms (p95 1699 ms) | 667.4 MB (p95 670.8 MB) (2 procs) | 702.9 MB (p95 711.1 MB) | FTS5: 1.353 ms (`regression`) / 0.226 ms (`Bonferroni`) *(indexado inicial único: 3425 ms)* | **Sí** (72.3 KB vs 240.6 KB, **−70.0%**) |
| **Calibre (`ebook-viewer`)** | Python + QtWebEngine (Chromium) | Timeout / sin pintar (2 errores) | N/D (9 procs) | N/D | No instrumentable con precisión en GUI | No |
| **`pdftoppm` / `pdftotext` (CLI)** | Poppler | N/A (CLI) | N/A | N/A | 3429 ms (p95 3438 ms) (`regression`) / 3417 ms (p95 3466 ms) (`Bonferroni`) | No |
| **`mutool draw` (CLI)** | MuPDF | N/A (CLI) | N/A | N/A | 1685 ms (p95 1714 ms) (`regression`) / 1695 ms (p95 1697 ms) (`Bonferroni`) | No |

## Atajos de teclado de Lux

Atajos activos en el cliente nativo **Lux** (`lux/src/main.blood`):

| Tecla | Acción |
| --- | --- |
| `j` / `k` / `←` / `→` | Avanzar o retroceder página (de a 2 en modo doble página; también `↓`/`↑`/`PgDn`/`PgUp`/`Espacio`) |
| `/` | Buscar texto completo en el libro (SQLite FTS5, 4 hilos) |
| `n` / `N` | Ir a la siguiente / anterior coincidencia de búsqueda |
| `:` | Ir a un número de página (también clic directo en el contador `1/2` de la barra superior → pill `Ir a:` inline) |
| `c` | Alternar recorte automático de márgenes (*autocrop*) |
| `t` | Cambiar tema (`Oscuro`, `Sepia`, `Noche`) |
| `S` | Alternar modo doble página (*spread mode*) |
| `Ctrl+B` | Abrir o cerrar el panel lateral (Índice / Notas / Agente) |
| `Ctrl+L` | Abrir o cerrar la biblioteca |
| `a` | Consultar al agente Lux vía `lux-server` |
| `p` | Reproducir o pausar lectura en voz alta vía `lux-server` |
| `Z` | Alternar barras fijas / modo foco |
| `+` / `-` / `0` | Acercar (`+15%`), alejar (`-15%`) o restablecer zoom (`100%`) |
| `?` | Mostrar u ocultar la ayuda de atajos |
| `Esc` | Cerrar modal → cancelar grabación → cerrar panel lateral → limpiar aviso (nunca cierra la app) |
| `q` | Cerrar modal abierto o salir de Lux |

Dentro de la caja de texto (`LUX AI`, `BUSCAR`, `IR A`) hay *key-repeat* en Wayland, soporte UTF-8 y atajos de edición estándar: `Ctrl+Backspace`/`Ctrl+W` (borrar palabra), `Delete`/`Ctrl+Delete`, `←`/`→`, `Ctrl+←`/`→`, `Home`/`Ctrl+A`, `End`/`Ctrl+E`, `Ctrl+U` (limpiar línea), `Ctrl+V` (`wl-paste`) y `Ctrl+C` (`wl-copy`).

## Visión del proyecto

Lux es un lector de PDF **agent-first**. La lectura en voz alta y la integración con agentes forman parte del flujo de lectura desde el inicio. El estudio es el uso principal previsto. El mismo flujo sirve para leer una novela, un ensayo o cualquier otro documento.

El agente responde sobre el contenido y ejecuta acciones dentro del lector cuando se lo pedís: por ejemplo, «Andá a la página 5 y subrayá el segundo párrafo en cian con nota: clave», «Abrí el PDF de la clase pasada», «Mandale este libro a la tablet» o «Deshacé la última acción». La conversación con el documento, las acciones compuestas y las anotaciones forman parte integrada del lector.

La biblioteca es una carpeta dedicada que podés abrir desde tu gestor de archivos. Tanto **Importar** (o arrastrar y soltar PDF/EPUB en la ventana) como copiar archivos a esa carpeta incorporan el documento al mismo catálogo, detectan los archivos nuevos y reutilizan la narración guardada para la misma configuración de voz.

Lux combina lectura cómoda (`dark`/`sepia`/`paper`, tipografía ajustable, paleta de comandos, búsqueda, marcadores, modo foco y *Smart Jump*) con integración agent-first y sincronización multi-dispositivo.

## Instalar y abrir en Omarchy / Arch Linux (servidor `lux-server` y fallback Chromium/Qt6)

Descomprimí el archivo y abrí una terminal en la carpeta `lector-omarchy`.

```sh
sudo pacman -S --needed python poppler espeak-ng chromium ffmpeg curl unzip
./setup.sh --voz
./lector
```

`--voz` descarga un modelo local de español de alrededor de 40 MB. Si solo querés preguntas por escrito, ejecutá `./setup.sh` sin esa opción. Si querés empezar sin instalar dependencias de Python, podés ejecutar directamente `./lector` con los paquetes de Arch instalados. Eso habilita el modo de prueba y las preguntas escritas.

`./lector` abre Chromium en modo aplicación. Prefiere `http://127.0.0.1:8765`; si ese puerto está ocupado, abre automáticamente un puerto local libre. Si el puerto cambia, Chromium lo considera otro origen: puede solicitar nuevamente permiso para el micrófono y no comparte los datos de `localStorage` con el puerto anterior. La biblioteca y el progreso guardados en SQLite se conservan mientras se use el mismo directorio de datos.

Para ver todas las opciones del lanzador, ejecutá `./lector --help`. Para fijar el puerto de la ventana, ejecutá `LECTOR_PORT=8766 ./lector` (el lanzador valida que `LECTOR_PORT` sea un puerto numérico válido en `1–65535`). Para iniciar solo el servidor, ejecutá `./lector --servidor` (puerto 8765 por defecto), `./lector --servidor --port 8766` o `./lector --hub --host 0.0.0.0 --port 8788`, y abrí la dirección indicada en la terminal. Si el puerto está ocupado, estos modos no cambian de puerto automáticamente. Pulsá `Ctrl+C` en la terminal para cerrar el servidor.

## Escuchar desde la barra de Omarchy

En la ventana nativa, usá el botón de auriculares junto al campo de preguntas o `Ctrl+M` para ocultar la ventana y seguir escuchando. Volver a abrir Lux desde el lanzador devuelve la ventana a la misma sesión.

El widget de Lux aparece en la barra mientras el lector está abierto. El botón de reproducción alterna play y pausa. La flecha abre un panel con el libro, el fragmento actual, los controles anterior y siguiente y **Volver al documento**. El clic derecho en play también abre el panel.

Para agregar el widget en otra instalación de Omarchy, desde la carpeta de Lux:

```bash
./omarchy/instalar-plugin.sh
```

## Voz offline y online

En **Configuración → Voz de lectura**, elegí **Offline · Voz local** o **Online · Elena (voz de IA)**. Lux recuerda la elección y conserva el audio preparado por separado para cada voz.

Para Elena, creá un recurso de Azure Speech y pasá su clave y región al proceso de Lux. Podés abrirlo desde una terminal:

```bash
read -rsp 'Clave de Azure Speech: ' AZURE_SPEECH_KEY; echo
read -rp 'Región de Azure Speech: ' AZURE_SPEECH_REGION
AZURE_SPEECH_KEY="$AZURE_SPEECH_KEY" AZURE_SPEECH_REGION="$AZURE_SPEECH_REGION" ./native/build/lector_native
unset AZURE_SPEECH_KEY AZURE_SPEECH_REGION
```

La voz online es independiente del proveedor de preguntas. Azure recibe el texto de la narración y de las respuestas leídas en voz alta. Preparar el resto del libro puede generar cargos incluso mientras la reproducción está pausada.

Para **dictado por voz (STT)** en `LUX AI`, `lux` graba con `pw-record --raw` (fallback `arecord`/`parecord`) y `lux-server` transcribe con **TinyASR** como subproceso CLI externo opcional (preservando la licencia **MIT** de Lux), con fallback automático a Vosk. Ver [docs/voz-y-wake-word.md](docs/voz-y-wake-word.md).

## Usar el lector

En la ventana nativa, Lux prepara en disco los fragmentos desde la posición actual hasta el final del PDF o EPUB, incluso en pausa. Con la voz online, la preparación empieza al pulsar Reproducir. El botón **Guardar narración** permite generar y conservar el audio de todo el PDF o EPUB en la biblioteca local. Durante el guardado, el botón cambia a **Cancelar** y se muestra una barra de progreso. Podés retomar el guardado y reutilizar los fragmentos ya generados. La narración se reutiliza cuando volvés a abrir el documento con la misma configuración de voz y velocidad.

La biblioteca es una carpeta dedicada dentro del directorio de datos. **Abrir biblioteca** la muestra en el gestor de archivos; también podés copiar allí PDF o EPUB. Lux los incorpora al catálogo al actualizarlo. La importación desde la aplicación sigue disponible.

Con una transcripción de voz, podés decir «Abrí el PDF de Cálculo I» o «Abrime Física del Sonido». Si hay más de un resultado, Lux informa los títulos para que elijas; si no coincide ninguno, conserva el libro abierto. Las preguntas y el dictado común siguen yendo al campo de consulta.

En PDF, **Seguir lector** pide localizar el fragmento actual, lo resalta sobre la página y lo centra al avanzar. El seguimiento respeta el zoom; podés desplazar la página manualmente y desactivarlo con el mismo botón. Si el texto no se puede localizar, Lux deja el resaltado oculto.

En la ventana nativa **Conversación por voz** es opcional y se activa con su botón (o `Ctrl+Shift+V`). Mientras narrás, Vosk local en modo gramática detecta «ey lux» (rioplatense, `ey/ei/eh` + `lux/luz`) o «esperá»; Lux pausa, escucha una pregunta breve, pronuncia la respuesta y retoma el mismo fragmento. La escucha requiere Vosk, el modelo local y un micrófono compatible. El audio queda en memoria y solo llega al servicio loopback; no se guarda ni se envía a servicios externos. Para interrumpir usando parlantes, se recomienda habilitar cancelación de eco en PipeWire (`libpipewire-module-echo-cancel` con WebRTC AEC); ver [`docs/voz-y-wake-word.md`](docs/voz-y-wake-word.md) para configuración, detalles de `.venv` y el roadmap de *wake word* ONNX (`openWakeWord`).

1. Probá el libro de muestra o importá un PDF con texto seleccionable o un EPUB sin DRM.
2. Elegí **Reproducir**. Para ver el texto resaltado de un PDF, elegí **Ver texto**. **Ver página** vuelve a la página original.
3. Pulsá **Q** o **Preguntar** para detener la narración. Con el modelo de voz instalado, Chromium pide usar el micrófono. Hablá y elegí **Terminar grabación**. Podés corregir la transcripción antes de enviarla. También podés escribir.
4. Escuchá la respuesta con la misma voz y hacé otra pregunta si querés. **Retomar lectura** vuelve al comienzo de la frase interrumpida. El diálogo queda disponible mientras el libro está abierto.

### Visión futura: editar desde una selección

Durante la lectura, una selección de texto podría aceptar una instrucción por voz o un comentario al agente para reemplazar palabras o cambiar tipografía, estilo o color. Lux debería mostrar una vista previa que se pueda revisar y deshacer. Si existe una fuente editable, aplicaría allí el cambio; para un PDF sin fuente, guardaría una anotación o propuesta asociada a la página. Las acciones acotadas podrían exponerse también por MCP. Este flujo es trabajo futuro y no forma parte de la versión actual.

Los libros y el progreso se guardan en `~/.local/share/lector-omarchy/`. `LECTOR_DATA` cambia esa ubicación. `LECTOR_VOICE` y `LECTOR_SPEED` cambian la voz de eSpeak NG y la velocidad en palabras por minuto para narración y respuestas. Los valores predeterminados son `es-419` y `165`.

### Narración opcional con Piper

Si instala Piper y la voz **Daniela** (español de Argentina), `./lector` la usa automáticamente para narrar y leer las respuestas en la CPU. Sin el modelo, el lector usa eSpeak NG. `./setup.sh --voz` instala Vosk para el micrófono, no Piper.

1. En el entorno virtual que usa `./lector`, instale el paquete oficial [`piper-tts`](https://pypi.org/project/piper-tts/) y sus dependencias compatibles con su versión de Python. Si ya dispone de los paquetes en una carpeta local, instálelos sin consultar índices remotos:

   ```sh
   .venv/bin/python -m pip install --no-index --find-links /ruta/a/paquetes piper-tts
   ```

2. Guarde `es_AR-daniela-high.onnx` y `es_AR-daniela-high.onnx.json` de [Piper Voices](https://huggingface.co/rhasspy/piper-voices) en `${XDG_DATA_HOME:-$HOME/.local/share}/piper/voices/`, fuera de la biblioteca del lector. Consulte la ficha de la voz y su licencia antes de instalarla.
3. Cierre el lector si está abierto, vuelva a iniciar `./lector` y pulse **Reproducir** en la muestra.

El lector no descarga paquetes ni modelos. Para usar otro modelo o ubicación, inicie `LECTOR_PIPER_MODEL=/ruta/voz.onnx ./lector` con el archivo `voz.onnx.json` al lado. Para usar eSpeak NG aunque Daniela esté instalada, inicie `LECTOR_PIPER_MODEL= ./lector`. Si Piper falla al cargar o sintetizar, el servidor avisa en la terminal, usa eSpeak NG para esa solicitud y vuelve a intentar Piper en la siguiente. `LECTOR_VOICE` y `LECTOR_SPEED` solo afectan a eSpeak NG.

## Proveedores

| Opción | Configuración y alcance |
| --- | --- |
| Modo de prueba | Predeterminado. Busca una cita relacionada en el texto y la reproduce sin llamar a un modelo remoto. |
| Plan de ChatGPT | En Ajustes, elegí **Continuar con ChatGPT**, autorizá el uso de tu plan y seleccioná **Plan de ChatGPT**. Sujeto a elegibilidad y permisos de tu cuenta. El flujo remoto requiere verificación con una cuenta real. |
| API de OpenAI | Configurá `OPENAI_API_KEY` en el entorno del proceso local y seleccioná **API de OpenAI** en Ajustes. `OPENAI_MODEL` permite cambiar el modelo. El consumo corresponde a la cuenta de API. |

En la ventana nativa, abrí **Configuración** junto al campo de preguntas o con `Ctrl+,`. Elegí el proveedor y después el **Modelo**. **Automático** usa el primer modelo de tu cuenta de ChatGPT o el valor de `OPENAI_MODEL` para la API, cuyo valor predeterminado es `gpt-4.1-mini`. Para el Plan de ChatGPT, pulsá **Cargar modelos** después de autorizar la cuenta. El proveedor y el modelo de cada proveedor se recuerdan al volver a abrir Lux. El modelo seleccionado se aplica a las preguntas por escrito y por voz.

Cuando seleccionás un proveedor remoto y enviás una pregunta, se envían el texto de la pregunta, fragmentos cercanos y coincidencias del libro, y hasta cuatro turnos de conversación. El audio se transcribe localmente. La clave de API y las credenciales OAuth permanecen del lado del servicio local.

La integración de suscripción usa el flujo oficial para código abierto. Registra al cliente OAuth, usa callback loopback con PKCE, valida el ID token y usa el catálogo autorizado y Responses API. Los tokens se guardan con permisos de propietario y se eliminan al desvincular la cuenta. La ventana de Chromium nunca recibe tokens. Referencias oficiales [Omarchy](https://omarchy.org/manual/), [OpenAI Sign in with ChatGPT](https://developers.openai.com/siwc/quickstart), [OpenAI Models and inference](https://developers.openai.com/siwc/token-sharing-open-source/models-and-inference) y [Vosk](https://alphacephei.com/vosk/models).

## Lectura y atajos

Tanto la ventana nativa Qt6 como la versión web incluyen herramientas de lectura diseñadas para sesiones largas:

- **Temas y tipografía**: temas `dark`, `sepia` y `paper`; tamaño de fuente ajustable (`18–36 px`) e interlineado (`1.15–1.85`).
- **Importación directa**: arrastrar y soltar archivos PDF/EPUB sobre la ventana o usar **Importar** / copiar a la carpeta de la biblioteca.
- **Atajos clave**:
  - `Ctrl+K`: Paleta de comandos (*Command Palette*)
  - `Ctrl+L`: Biblioteca visual (*cover grid*)
  - `Ctrl+G`: Ir a página / fragmento (más barra interactiva de capítulos / *scrubber*)
  - `Ctrl+PgUp` / `Ctrl+PgDn`: Cambiar de página o capítulo
  - `Ctrl+F`: Buscar en el libro (FTS5)
  - `Ctrl+Shift+F`: Búsqueda global en toda la biblioteca (multi-libro)
  - `Ctrl+B`: Alternar barra lateral
  - `Ctrl+,`: Configuración y respaldo/restauración ZIP (`/api/backup`)
  - `S`: Modo doble página (*spread mode*) en PDF
  - `M`: Agregar / quitar marcador
  - `Shift+H`: Resaltar fragmento actual (colores incl. `orange`, edición `PATCH`)
  - `V` / `J` / `K` / `Y`: Modo selección visual para resaltar rangos de fragmentos
  - `Ctrl+J` / `Alt+←` / `Alt+→`: *Smart Jump v2* a referencias (`pág. N`, `Figura N`, `Tabla N`, `Ec. N`, `[N]`) con historial atrás/adelante
  - `Z` / `Esc`: Modo foco (ocultar controles) y salir

## Pruebas

```sh
python3 -W error::ResourceWarning -m unittest discover -s tests -v  # 176 passed, 4 skipped, 0 ResourceWarnings
node --test tests/flow.test.mjs                                     # 20/20 passed
./native/bin/build && ./native/bin/test                             # Qt6: 70 passed, 1 skipped, 0 warnings
cc -std=c99 -O2 -Wall -Wextra -Werror kindle/lumbre_kindle.c -o /tmp/lumbre_kindle && /tmp/lumbre_kindle --selftest
cc -std=c99 -O2 -Wall -Wextra -Werror kindle/lumbre_kindle_offline.c -o /tmp/lumbre_kindle_offline && /tmp/lumbre_kindle_offline --selftest
python3 tests/bench_head_to_head.py                                 # Head-to-head en PDFs pesados
npm install --no-save playwright
PYTHON=.venv/bin/python node tests/browser.cjs
```

Para incluir una captura de micrófono virtual en la prueba de Chromium, instalá con `--voz` y ejecutá:

```sh
espeak-ng -v es-419 -w /tmp/lector-pregunta.wav 'Hola buenos días. Una pregunta sobre el libro.'
PYTHON=.venv/bin/python LECTOR_TEST_MIC=/tmp/lector-pregunta.wav node tests/browser.cjs
```

`CHROMIUM` puede apuntar a otro binario en las pruebas.

En una sesión Wayland, `node tests/desktop.cjs` comprueba que el lanzador abre una ventana de Chromium, carga la muestra e inicia la narración. Usa un perfil y una biblioteca temporales. Con `LECTOR_TEST_RELAY=1`, también verifica que el servidor sigue activo si Chromium delega la apertura en una instancia ya iniciada con ese perfil temporal.
Con Daniela disponible, `LECTOR_TEST_PIPER=1 node tests/desktop.cjs` también compara el audio reproducido con la salida de eSpeak NG para el mismo texto.

---

## Arquitectura unificada multi-dispositivo (v2)

Lux absorbe y reemplaza a `biblioteca-sync` dentro de una sola plataforma sin daemons separados ni plugins de KOReader. Ver el diseño completo en [docs/arquitectura-unificada.md](docs/arquitectura-unificada.md) y el prototipo de Kindle 4 en [docs/port-kindle4.md](docs/port-kindle4.md).

### Modos de ejecución

| Modo | Comando | Uso |
| --- | --- | --- |
| `hub-gui` | `./lector` o `./native/build/lector_native` | App de escritorio Qt6/Omarchy + hub local |
| `headless` | `./lector --hub --host 0.0.0.0 --port 8788` | Servidor puro sin GUI (`systemd --user`, VPS, Raspberry Pi) |
| `device` | `LUMBRE_HUB_URL=http://<hub>:8788 ./lector` | Cliente offline-first con sincronización de deltas |
| `mcp` | `./lux-server --mcp` | Servidor MCP built-in (JSON-RPC 2.0 sobre `stdio`, stdlib pura) |

### Capacidades built-in (Rondas 1–26)
- **Memoria Persistente SSOT (`memory.py`)**: archivos abiertos Markdown + YAML frontmatter en `LECTOR_MEMORY` (`perfil.md`, `dudas.md`, `conexiones.md`, `libros/<slug>.md`), escrituras atómicas con `mkstemp`, consistencia SSOT reforzada e indexado en SQLite FTS5 (`<1 ms`) con deltas idempotentes (`/api/sync/memory`).
- **Notebooks Markdown (`notebooks.py`, `annotations.py`)**: merge idempotente compatible con Obsidian en `LECTOR_NOTEBOOKS` con bloques gestionados (`<!-- lumbre:annotations:start -->` / `<!-- lumbre:annotations:end -->`), slugs libres de colisiones (*collision-safe*), escrituras atómicas (`mkstemp`), validación YAML, edición `PATCH` con color `orange` y marcas `annotations.updated_at` sincronizadas bidireccionalmente con SQLite.
- **Sync nativo, respaldo + OPDS 1.2 (`stats.py`, `opds.py`, `app.py`)**: `/api/status` (con caché TTL), `/api/sync/state` (batch + LWW multi-dispositivo por `updated_at`), cursores de delta persistentes con `_sync_with_hub()` completo, `/api/sync/notebooks`, `/api/sync/memory`, `/api/sync/stats` (timestamps ISO LWW, racha de 14/7 días y upsert de duración), respaldo/restauración ZIP (`/api/backup`) con rollback atómico, `/api/devices`, `/api/devices/<id>/queue`, `/opds` con paridad de 8 extensiones (`.epub`, `.pdf`, `.azw3`, `.mobi`, `.fb2`, `.djvu`, `.cbz`, `.cbr`) y caché LRU en RAM, `/opds/opensearch.xml`, `/opds/search`, `/download/<rel>` (streaming en bloques de 64 KB), `/cover/<rel>` (caché en disco + `ETag`/`304`), compresión `gzip` y `ETag`/`304` para estáticos.
- **Servidor MCP `0.3.0` (`mcp_server.py`) y contexto agéntico en 2 capas**: JSON-RPC 2.0 sobre `stdio` (stdlib pura) con `ping`, `resources/list` y `resources/read` (`lumbre://catalog`, `lumbre://memory/*`, `lumbre://notebooks/<name>`, `lumbre://annotations/<book_id>`), más herramientas como `read_pages`, `get_toc`, `get_reading_state`, `add_annotation`, `update_annotation`, `delete_annotation`, `export_study_pack`, búsqueda FTS5, memoria SSOT y envío a dispositivos. `POST /ask` prioriza siempre el texto visible de la página (con reparación CID `-31`) y alinea fragmentos EPUB; se registra en `agy` con `agy mcp add lux -- /ruta/a/lux/lux-server --mcp`. Guía completa en [docs/agente-y-mcp.md](docs/agente-y-mcp.md).
- **Clientes multi-dispositivo**:
  - **Android (`android/src/ReaderActivity.java`)**: sincronización bidireccional offline-first con parseo `org.json`, replay de cola local `dirty.<bookId>`, pull desde `/api/sync/state` con resolución LWW por `updated_at`, descarga interactiva desde la cola del dispositivo y sincronización de estadísticas (`stats.pending_events`).
  - **Kindle 4 online (`kindle/lumbre_kindle.c`)**: cliente C nativo C99 (`0` warnings con `-Wall -Wextra -Werror`, `--selftest` OK) con `TCP_NODELAY`, validación de `Content-Length` y escrituras atómicas `.tmp`, subcomandos `status`, `queue`, `sync` (con `updated_at`), `pull`, `ack`, `page <book_id> <page> [scale] [out_file]`.
  - **Kindle 4 100% offline (`kindle/lumbre_kindle_offline.c`)**: prototipo C99 sin dependencias (`0` warnings con `-Wall -Wextra -Werror`, `--selftest` OK) con framebuffer `/dev/fb0`, `mxcfb_update_data`, cuantización E-Ink Pearl de 16 niveles (4-bit) y persistencia de estado atómica (`.tmp` + `rename`).
- **Agente omnipotente (`actions.py`, `providers.py`)**: comandos compuestos en español rioplatense con ordinales (*"andá a la página 5 y subrayá el segundo párrafo en cian con nota: clave"*), `send_to_device`, `sync_devices`, `undo_last_action`, proveedor local `OllamaProvider`, lecturas HTTP JSON acotadas y validación de URLs.
- **Renderizado C++, narración y lectura (`native/src/pdf_worker.cpp`, `books.py`, `narration.py`, `db.py`, `shelf.py`, `voice.py`)**: pool persistente de 2 workers con backend opcional `libmupdf` (`LUMBRE_HAVE_MUPDF=1`, autodetectado por CMake; `sudo pacman -S libmupdf` en Arch/Omarchy) y fallback automático a `poppler-cpp` + `libpng`, autocrop de márgenes y cuantización E-Ink 4-bit/8-bit (`?format=eink&crop=1`), `/locate` zero-RAM, `shelf.sync` en paralelo, caché RAM de narración acotada por bytes con prioridad a Piper, *warmup* e *inflight coalescing*, recolección de conexiones SQLite de hilos terminados, aborto seguro en `shelf.py` y validación PCM en `voice.py`.
- **Calidad y QA (Rondas 24–26)**: slugs de notebooks sin colisiones, modo doble página en Web (*Web Spread Mode*, `S`), `0` `ResourceWarning`s (verificado con `-W error::ResourceWarning`), `Content-Length` + `.tmp` atómico en Kindle, corrección LWW multi-dispositivo, rollback atómico en backup, consistencia SSOT de memoria y `native/bin/look-qa` aislado (`13/13` capturas).

### Benchmarks head-to-head en PDFs pesados (`python3 tests/bench_head_to_head.py`)

#### `ISLP.pdf` (19.1 MB, 613 páginas)

| Operación | Motor de sistema | Lux | Mejora / Ahorro |
| --- | --- | --- | --- |
| Render PDF (cold) | `pdftoppm` `268.07 ms` | `cpp-worker` **`50.15 ms`** | **5.35×** |
| Render PDF (LRU) | `pdftoppm` `268.07 ms` | **`0.0017 ms`** | **157,969×** |
| Render PDF (prefetch) | `pdftoppm` `268.07 ms` | **`0.0035 ms`** | **75,770×** |
| Peso E-Ink 4-bit + autocrop | `240.5 KB` | **`72.3 KB`** | **69.9% menos peso** |
| Búsqueda texto completo | `pdftotext` full scan `5,097.71 ms` | FTS5 **`1.03 ms`** | **4,956×** |
| `/locate` (warm) | `pdftotext -bbox` `47.98 ms` | **`0.697 ms`** | **68.8×** |

#### `Introduction to Probability` (10.5 MB, 630 páginas)

| Operación | Motor de sistema | Lux | Mejora / Ahorro |
| --- | --- | --- | --- |
| Render PDF (cold) | `pdftoppm` `432.45 ms` | `cpp-worker` **`70.23 ms`** | **6.16×** |
| Render PDF (LRU) | `pdftoppm` `432.45 ms` | **`0.0042 ms`** | **102,719×** |
| Peso E-Ink 4-bit + autocrop | `236.9 KB` | **`74.6 KB`** | **68.5% menos peso** |
| Búsqueda texto completo | `pdftotext` full scan `4,152.00 ms` | FTS5 **`2.70 ms`** | **1,539×** |

### Benchmarks internos (`python3 tests/bench_perf.py`)

| Operación | Resultado | Notas |
| --- | --- | --- |
| FTS5 (2000 frags, 200 queries) | `p50=0.53 ms` · `p99=0.71 ms` | SQLite FTS5 `unicode61` |
| `shelf.sync` | cold `54.9 ms` · warm `0.20 ms` | stat-cache + escaneo paralelo |
| `/locate` | cold `30.2 ms` · warm `0.020 ms` | zero-RAM |
| PDF render (`cpp-worker` pool) | cold `41.8 ms` · LRU `0.001 ms` | `poppler-cpp` (2 workers) + presupuesto en MB |
| Ahorro E-Ink 4-bit + autocrop | **66.1% menos peso** | `?format=eink&crop=1` |
| Narración prefetch hit | `0.009 ms` | RAM acotada por bytes + Piper priority + *warmup* |
| Estrés HTTP 16 clientes (256 reqs) | `p50=19.9 ms` · `err=0` | `peak_py=4.5 MB` · `RSS=40.7 MB` |
