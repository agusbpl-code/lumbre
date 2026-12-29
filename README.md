# Lumbre

Lumbre es un lector de PDF y EPUB para Omarchy. Corre en tu computadora y ofrece una ventana nativa y una versión de escritorio en Chromium. El modo de prueba funciona sin cuenta y sin enviar el libro a un servicio externo.

## Visión del proyecto

Lumbre es un lector de PDF **agent-first**. La lectura en voz alta y la integración con agentes forman parte del flujo de lectura desde el inicio. El estudio es el uso principal previsto. El mismo flujo sirve para leer una novela, un ensayo o cualquier otro documento.

El agente debe poder responder sobre el contenido y también actuar dentro del lector cuando se lo pidas. Por ejemplo, «Andá a la página 12» debería abrir esa página en Lumbre. El objetivo es poder manejar la lectura y las anotaciones con la voz. Por ejemplo, «Subrayá el segundo párrafo» o «Resaltá la definición de esta página» deberían hacer que el agente aplique la anotación en el documento. La conversación con el documento ya forma parte del lector. La ejecución de acciones y las anotaciones son capacidades a incorporar.

Otro ejemplo es «Abrí el PDF de la clase pasada». La biblioteca prevista es una carpeta dedicada que podés abrir desde tu gestor de archivos. Tanto **Importar** en Lumbre como copiar un PDF o EPUB a esa carpeta incorporarían el documento a la misma biblioteca. Lumbre detectaría los archivos nuevos y actualizaría el catálogo.

El agente buscaría dentro de esa carpeta, abriría el documento elegido y reutilizaría la narración guardada cuando exista para esa voz. Si el documento todavía está en otro directorio, Lumbre podría abrir el selector de archivos para que lo elijas e importes. La biblioteca actual ya conserva los documentos importados y su progreso. La carpeta navegable, la detección de archivos nuevos y la apertura por voz son capacidades previstas.

A medida que evolucione, Lumbre irá sumando las capacidades habituales de un lector de PDF para que el mismo programa sirva tanto para estudiar con un agente como para leer y consultar documentos por cuenta propia.

## Instalar y abrir en Omarchy / Arch Linux

Descomprimí el archivo y abrí una terminal en la carpeta `lector-omarchy`.

```sh
sudo pacman -S --needed python poppler espeak-ng chromium ffmpeg curl unzip
./setup.sh --voz
./lector
```

`--voz` descarga un modelo local de español de alrededor de 40 MB. Si solo querés preguntas por escrito, ejecutá `./setup.sh` sin esa opción. Si querés empezar sin instalar dependencias de Python, podés ejecutar directamente `./lector` con los paquetes de Arch instalados. Eso habilita el modo de prueba y las preguntas escritas.

`./lector` abre Chromium en modo aplicación. Prefiere `http://127.0.0.1:8765`; si ese puerto está ocupado, abre automáticamente un puerto local libre. Si el puerto cambia, Chromium lo considera otro origen: puede solicitar nuevamente permiso para el micrófono y no comparte los datos de `localStorage` con el puerto anterior. La biblioteca y el progreso guardados en SQLite se conservan mientras se use el mismo directorio de datos.

Para fijar el puerto de la ventana, ejecute `LECTOR_PORT=8766 ./lector`. Para iniciar solo el servidor, ejecute `./lector --servidor` (puerto 8765 por defecto) o `./lector --servidor --port 8766` y abra la dirección indicada en la terminal. Si el puerto está ocupado, estos modos no cambian de puerto automáticamente. Pulse Ctrl+C en la terminal para cerrar el servidor.

## Escuchar desde la barra de Omarchy

En la ventana nativa, usá el botón de auriculares junto al campo de preguntas o `Ctrl+M` para ocultar la ventana y seguir escuchando. Volver a abrir Lumbre desde el lanzador devuelve la ventana a la misma sesión.

El widget de Lumbre aparece en la barra mientras el lector está abierto. El botón de reproducción alterna play y pausa. La flecha abre un panel con el libro, el fragmento actual, los controles anterior y siguiente y **Volver al documento**. El clic derecho en play también abre el panel.

Para agregar el widget en otra instalación de Omarchy, desde la carpeta de Lumbre:

```bash
./omarchy/instalar-plugin.sh
```

## Voz offline y online

En **Configuración → Voz de lectura**, elegí **Offline · Voz local** o **Online · Elena (voz de IA)**. Lumbre recuerda la elección y conserva el audio preparado por separado para cada voz.

Para Elena, creá un recurso de Azure Speech y pasá su clave y región al proceso de Lumbre. Podés abrirlo desde una terminal:

```bash
read -rsp 'Clave de Azure Speech: ' AZURE_SPEECH_KEY; echo
read -rp 'Región de Azure Speech: ' AZURE_SPEECH_REGION
AZURE_SPEECH_KEY="$AZURE_SPEECH_KEY" AZURE_SPEECH_REGION="$AZURE_SPEECH_REGION" ./native/build/lector_native
unset AZURE_SPEECH_KEY AZURE_SPEECH_REGION
```

La voz online es independiente del proveedor de preguntas. Azure recibe el texto de la narración y de las respuestas leídas en voz alta. Preparar el resto del libro puede generar cargos incluso mientras la reproducción está pausada.

## Usar el lector

En la ventana nativa, Lumbre prepara en disco los fragmentos desde la posición actual hasta el final del PDF o EPUB, incluso en pausa. Con la voz online, la preparación empieza al pulsar Reproducir. El botón **Guardar narración** permite generar y conservar el audio de todo el PDF o EPUB en la biblioteca local. Durante el guardado, el botón cambia a **Cancelar** y se muestra una barra de progreso. Podés retomar el guardado y reutilizar los fragmentos ya generados. La narración se reutiliza cuando volvés a abrir el documento con la misma configuración de voz y velocidad.

La biblioteca es una carpeta dedicada dentro del directorio de datos. **Abrir biblioteca** la muestra en el gestor de archivos; también podés copiar allí PDF o EPUB. Lumbre los incorpora al catálogo al actualizarlo. La importación desde la aplicación sigue disponible.

Con una transcripción de voz, podés decir «Abrí el PDF de Cálculo I» o «Abrime Física del Sonido». Si hay más de un resultado, Lumbre informa los títulos para que elijas; si no coincide ninguno, conserva el libro abierto. Las preguntas y el dictado común siguen yendo al campo de consulta.

En PDF, **Seguir lector** pide localizar el fragmento actual, lo resalta sobre la página y lo centra al avanzar. El seguimiento respeta el zoom; podés desplazar la página manualmente y desactivarlo con el mismo botón. Si el texto no se puede localizar, Lumbre deja el resaltado oculto.

En la ventana nativa **Conversación por voz** es opcional y se activa con su botón (o `Ctrl+Shift+V`). Mientras narrás, Vosk local detecta «esperá»; Lumbre pausa, escucha una pregunta breve, pronuncia la respuesta y retoma el mismo fragmento. La escucha requiere Vosk, el modelo local y un micrófono compatible. El audio queda en memoria y solo llega al servicio loopback; no se guarda ni se envía a servicios externos. No se ha validado cancelación de eco en hardware.

1. Probá el libro de muestra o importá un PDF con texto seleccionable o un EPUB sin DRM.
2. Elegí **Reproducir**. Para ver el texto resaltado de un PDF, elegí **Ver texto**. **Ver página** vuelve a la página original.
3. Pulsá **Q** o **Preguntar** para detener la narración. Con el modelo de voz instalado, Chromium pide usar el micrófono. Hablá y elegí **Terminar grabación**. Podés corregir la transcripción antes de enviarla. También podés escribir.
4. Escuchá la respuesta con la misma voz y hacé otra pregunta si querés. **Retomar lectura** vuelve al comienzo de la frase interrumpida. El diálogo queda disponible mientras el libro está abierto.

### Visión futura: editar desde una selección

Durante la lectura, una selección de texto podría aceptar una instrucción por voz o un comentario al agente para reemplazar palabras o cambiar tipografía, estilo o color. Lumbre debería mostrar una vista previa que se pueda revisar y deshacer. Si existe una fuente editable, aplicaría allí el cambio; para un PDF sin fuente, guardaría una anotación o propuesta asociada a la página. Las acciones acotadas podrían exponerse también por MCP. Este flujo es trabajo futuro y no forma parte de la versión actual.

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

En la ventana nativa, abrí **Configuración** junto al campo de preguntas o con `Ctrl+,`. Elegí el proveedor y después el **Modelo**. **Automático** usa el primer modelo de tu cuenta de ChatGPT o el valor de `OPENAI_MODEL` para la API, cuyo valor predeterminado es `gpt-4.1-mini`. Para el Plan de ChatGPT, pulsá **Cargar modelos** después de autorizar la cuenta. El proveedor y el modelo de cada proveedor se recuerdan al volver a abrir Lumbre. El modelo seleccionado se aplica a las preguntas por escrito y por voz.

Cuando seleccionás un proveedor remoto y enviás una pregunta, se envían el texto de la pregunta, fragmentos cercanos y coincidencias del libro, y hasta cuatro turnos de conversación. El audio se transcribe localmente. La clave de API y las credenciales OAuth permanecen del lado del servicio local.

La integración de suscripción usa el flujo oficial para código abierto. Registra al cliente OAuth, usa callback loopback con PKCE, valida el ID token y usa el catálogo autorizado y Responses API. Los tokens se guardan con permisos de propietario y se eliminan al desvincular la cuenta. La ventana de Chromium nunca recibe tokens. Referencias oficiales [Omarchy](https://omarchy.org/manual/), [OpenAI Sign in with ChatGPT](https://developers.openai.com/siwc/quickstart), [OpenAI Models and inference](https://developers.openai.com/siwc/token-sharing-open-source/models-and-inference) y [Vosk](https://alphacephei.com/vosk/models).

## Pruebas

```sh
.venv/bin/python -m unittest discover -s tests -v
node --test tests/flow.test.mjs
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

Lumbre absorbe y reemplaza a `biblioteca-sync` dentro de una sola plataforma sin daemons separados ni plugins de KOReader. Ver el diseño completo en [docs/arquitectura-unificada.md](docs/arquitectura-unificada.md) y el prototipo de Kindle 4 en [docs/port-kindle4.md](docs/port-kindle4.md).

### Modos de ejecución

| Modo | Comando | Uso |
| --- | --- | --- |
| `hub-gui` | `./lector` o `./native/build/lector_native` | App de escritorio Qt6/Omarchy + hub local |
| `headless` | `./lector --hub --host 0.0.0.0 --port 8788` | Servidor puro sin GUI (`systemd --user`, VPS, Raspberry Pi) |
| `device` | `LUMBRE_HUB_URL=http://<hub>:8788 ./lector` | Cliente offline-first con sincronización de deltas |
| `mcp` | `./lector --mcp` | Servidor MCP built-in (JSON-RPC 2.0 sobre `stdio`, stdlib pura) |

### Capacidades built-in
- **Memoria Persistente SSOT (`memory.py`)**: archivos abiertos Markdown + YAML frontmatter en `LECTOR_MEMORY` (`perfil.md`, `dudas.md`, `conexiones.md`, `libros/<slug>.md`), indexados en SQLite FTS5 (`<1 ms`) con deltas idempotentes (`/api/sync/memory`).
- **Notebooks Markdown (`notebooks.py`)**: merge idempotente compatible con Obsidian en `LECTOR_NOTEBOOKS`, sincronizados automáticamente con las anotaciones SQLite.
- **Sync nativo + OPDS 1.2 (`stats.py`, `opds.py`)**: `/api/status`, `/api/sync/state`, `/api/sync/notebooks`, `/api/sync/memory`, `/api/sync/stats`, `/api/devices`, `/api/devices/<id>/queue`, `/opds`, `/opds/opensearch.xml`, `/opds/search`, `/download/<rel>`, `/cover/<rel>`.
- **Agente omnipotente (`actions.py`, `providers.py`)**: comandos compuestos en español rioplatense con ordinales (*"andá a la página 5 y subrayá el segundo párrafo en cian con nota: clave"*), `send_to_device`, `sync_devices`, `undo_last_action` y proveedor local `OllamaProvider`.
- **Renderizado C++ (`native/src/pdf_worker.cpp`)**: worker persistente sobre `poppler-cpp` + `libpng` con caché LRU de documentos abiertos, autocrop de márgenes y salida E-Ink 4-bit / 8-bit (`?format=eink&crop=1`).

### Benchmarks medidos (`python3 tests/bench_perf.py`)

| Operación | p50 | p95 | p99 | Notas |
| --- | --- | --- | --- | --- |
| FTS5 (2000 frags, 200 queries) | `0.496 ms` | `0.764 ms` | `0.945 ms` | índice `5.9 ms` |
| `shelf.sync` warm (sin cambios) | `0.186 ms` | `0.312 ms` | `0.387 ms` | stat-cache |
| PDF render cold (`cpp-worker`) | `24.062 ms` | `37.851 ms` | `37.851 ms` | `poppler-cpp` |
| PDF render warm (LRU hit) | `0.001 ms` | `0.001 ms` | `0.002 ms` | presupuesto en MB |
| Ahorro E-Ink 4-bit + autocrop | — | — | — | `39,797 B → 13,487 B` (**66.1% menos peso**) |
| Estrés HTTP 16 clientes (256 reqs) | `41.877 ms` | `45.966 ms` | `56.566 ms` | `0` errores, `peak_py=4.5 MB`, `RSS=40.3 MB` |
