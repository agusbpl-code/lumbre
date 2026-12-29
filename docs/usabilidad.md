# Rediseño de Usabilidad — Lumbre (Diagnóstico y Propuesta)

Fecha: 2026-12-29 · Base: `feat/agent-first-perf` @ `9a18af0`

Este documento resume la investigación sobre lectores de referencia reales, el diagnóstico concreto de los problemas de usabilidad reportados en **Lumbre** y una propuesta de rediseño para validar antes de tocar la UX grande.

> **Lo que se mantiene intacto:** la estética visual actual (paleta Omarchy, temas `dark`/`sepia`/`paper`, limpieza minimalista) y la paleta de comandos **`Ctrl+K`**.

---

## 1. Hallazgos de lectores reales de referencia

| Lector | Formato fuerte | Navegación por defecto | Selección y subrayado | Paginado / Reflow |
| --- | --- | --- | --- | --- |
| **Papers 51.1** *(instalado en `/usr/bin/papers`, sucesor de Evince en Omarchy)* | PDF | `←`/`→`, `PgUp`/`PgDn`, scroll continuo = **página/viewport**; `D` doble página, `C` continuo, `F` ajustar página, `W` ajustar ancho | Arrastrar mouse sobre texto real (Poppler) → copiar o resaltar exactamente el rango seleccionado; modo *Annotate* en headerbar + panel lateral (`F9`) | Página completa nítida con texto seleccionable real vía `poppler` |
| **PDFCraft 0.23.2** *(instalado en `/usr/bin/pdfcraft`)* | PDF | Scroll/flechas = página | Selección directa de texto y anotaciones sobre la página | Página completa de PDF |
| **Foliate** *(referencia EPUB)* | EPUB | `←`/`→`, `Space`/`Shift+Space`, clic en bordes = **página reflowed**; `Ctrl+L` ir a posición/ETA, `F9` sidebar | Selección libre con mouse → popover flotante (*Resaltar / Nota / Diccionario / Traducir*) | **Multi-columna CSS (`paginated`)** o scroll continuo; páginas completas con márgenes, tipografía, interlineado y alineación |
| **KOReader** *(referencia E-Ink)* | PDF + EPUB | Tap en bordes izquierdo/derecho o flechas = **página**; barra de progreso con capítulos | Pulsación larga y arrastre sobre palabras exactas → menú de resaltado/nota/diccionario | EPUB paginado real por pantalla; PDF con autocrop y *reflow* opcional |
| **Sioyek** *(referencia papers/académico)* | PDF | Scroll/flechas = viewport/página; *Smart Jump* a figuras/ecuaciones/citas con pila atrás/adelante | Selección directa de texto con mouse o teclado (`v`) → resaltar y enlazar *portals* | Doble página, marcadores y búsqueda ultrarrápida |
| **Zathura** *(referencia teclado vim)* | PDF | `J`/`K`/`H`/`L` scroll, `Shift+J`/`Shift+K` o `PgDn`/`PgUp` = **página**, `Ctrl+D`/`U` media página | Selección de texto con mouse arrastrando directo (copy/highlight) | Ultra-liviano, cero distracción |
| **Okular** *(referencia anotación)* | PDF + EPUB | Flechas / scroll / `Space` = página | Herramienta de selección de texto real + toolbar de resaltado por colores | Vistas página única, doble y continua |
| **Kindle / Apple Books** | EPUB | Tap/clic en bordes o flechas = **página completa** | Arrastrar sobre palabras exactas → popup de colores + nota | Siempre páginas llenas de libro real, nunca una oración suelta |

**Patrón universal:** en **todos** los lectores exitosos, las teclas principales (`←`/`→`, `PgUp`/`PgDn`, clic en bordes, rueda del mouse) mueven **páginas**. Nunca avanzan oración por oración.

---

## 2. Diagnóstico concreto en Lumbre

### 2.1 Pasar de página es contraintuitivo
- En `native/src/Main.qml:585-588`, `Right`/`Down` llaman `backend.nextPart()` y `Left`/`Up` llaman `backend.previousPart()`, avanzando **una oración/fragmento a la vez**.
- En un libro denso (*Introduction to Probability*, 630 págs, 19.858 fragmentos), pasar una sola página exige decenas de pulsaciones.
- **Solución propuesta:**
  - `←` / `→` / `PgUp` / `PgDn` / clic en bordes de página / scroll en bordes = **página anterior / siguiente**.
  - Navegación por fragmento/oración solo secundaria: `Shift+←` / `Shift+→` (o cuando el usuario está dentro del modo lectura en voz alta / haciendo `Space`).
  - Los botones de la toolbar muestran claramente `<` / `>` de página (y controles de voz agrupados o contextuales al reproducir).

### 2.2 EPUB *Hijacking Bitcoin* muestra una sola oración gigante
- Verificado con `books.extract()` sobre `/home/spogus/Downloads/Roger Ver with Steve Patterson - Hijacking Bitcoin_ The Hidden History of BTC (2024, Roger Ver) - libgen.li.epub`:
  - `kind: epub`, `pages: 37` (un número por archivo XHTML del spine), `parts: 3424` (oraciones individuales).
  - Ejemplo real en `part[12]` (pág. 6): `'Foreword By Jeffrey Tucker The story you will read here is of tragedy...'`.
- Como `Main.qml` en modo texto renderiza **solo `backend.text` (el fragmento activo)**, toda la pantalla queda vacía salvo una sola oración gigante.
- **Solución propuesta:**
  - Renderizar el **capítulo / página completa paginada** (múltiples párrafos con encabezados, cursivas y márgenes de libro real), nunca una única oración aislada.
  - Dos opciones técnicas en Qt6:
    - **A (recomendada para máxima velocidad y fidelidad tipográfica):** vista paginada nativa en QML (`Flickable`/páginas medidas en Qt6 con texto rico/bloques de párrafos del capítulo actual, `TextEdit`/`Text` seleccionable nativo, cero Chromium/WebEngine).
    - **B:** `Qt WebEngine` con motor estilo `foliate-js` (paginado CSS multi-columna casi idéntico a Foliate/Apple Books, pero suma ~200–300 MB de RAM y peso de dependencia).

### 2.3 Subrayado libre con el mouse (PDF y EPUB)
- Hoy solo se puede subrayar el fragmento entero actual (o un rango de fragmentos con `V`/`J`/`K`/`Y`).
- **Solución propuesta:**
  - **En PDF (Qt6):** exponer las cajas de palabras (`pdftotext -bbox` / `poppler-cpp text_list()`) desde el backend o directamente vía `poppler-qt6` *(ya instalado en el sistema!)* en C++. Arrastrar con el mouse selecciona palabras exactas sobre la página renderizada con precisión de píxel → popover flotante con los 5 colores + Nota + *"Preguntar al agente"*.
  - **En EPUB (Qt6):** vista de página completa con texto nativo seleccionable (`TextEdit` read-only con `selectByMouse: true`) → seleccionar cualquier frase y resaltar exactamente el substring con los 5 colores + Nota + *"Preguntar al agente"*.

### 2.4 Marcador de lectura en voz alta (read-aloud) impreciso
- En PDF, `locate_fragment()` intenta coincidir palabras con `pdftotext -bbox` usando subcadenas normalizadas; en PDFs de dos columnas, con fórmulas o guiones de fin de línea, resalta la región equivocada o demasiado grande.
- En EPUB no hay contexto visual porque solo se ve 1 oración.
- **Solución propuesta:**
  - **Sincronización real de audio:**
    - Para **Piper / eSpeak NG**: emitir marcas de oración/palabra (o dividir el audio por oración exacta con duración real medida del WAV en bytes `samples / sample_rate` antes de reproducir, y opcionalmente usar `word_timestamps` / alineación proporcional por sílaba dentro de cada oración).
    - Para **PDF**: extraer los `word boxes` exactos con `poppler-cpp`/`poppler-qt6` respetando el orden de lectura por bloques/columnas, de modo que el resaltado siga exactamente la línea/oración que está sonando (sin saltar a otra columna ni marcar media página).
    - Para **EPUB**: al mostrar el capítulo/página completa, pintar un fondo suave *exactamente* sobre el rango de caracteres (`[start, end]`) de la oración que está sonando y auto-scrollear/pasar de página suavemente cuando avanza.

### 2.5 Detección y resumen de tablas en voz alta
- Cuando el texto actual corresponde a una tabla (detectable en EPUB por `<table>` real en el XHTML, y en PDF por heurística de columnas/alineación de `pdftotext -bbox` o marcadores `Table N`/`Tabla N`), leer celdas crudas es horrible.
- **Solución propuesta:**
  - Al llegar a un bloque marcado como `type: "table"`:
    1. Pausar la lectura del libro.
    2. Leer en voz alta el aviso corto: *"El agente le resumirá la tabla."*
    3. Enviar la tabla (texto estructurado + título/contexto cercano, **y si está disponible en PDF, recorte de imagen**) al proveedor IA activo (Gemini Pro / Ollama).
    4. Leer el resumen devuelto en voz alta y mostrarlo en pantalla (con botón para repetir o ver la tabla original).
    5. Continuar automáticamente con el párrafo siguiente a la tabla.

### 2.6 Proveedor IA: Gemini Pro (suscripción Google AI Pro)
Verificación real en este equipo:
| Opción | Instalada | ¿Usa la suscripción **Google AI Pro**? | Costo extra | Latencia / Pros / Contras |
| --- | --- | --- | --- | --- |
| **`agy` CLI (`/usr/bin/agy 1.6.4`)** | **Sí** | **Sí** (usa la sesión de Antigravity/Google ya logueada en `~/.gemini/antigravity-cli`) | **$0 extra** | Soporta `--print --output-format json --model ... --no-server --json-schema`. Funciona directo hoy como subproceso local. Contra: arranque de CLI (~1–3 s) por turno salvo que se use `--input-format stream-json` persistente (¡clave para baja latencia!). |
| **Gemini CLI (`@google/gemini-cli`)** | No | Parcial/según plan (login Google OAuth con cuota gratuita/Pro separada de AI Studio) | $0 (requiere instalar npm) | Similar a `agy`, pero hay que instalarlo y autenticar aparte. |
| **Google AI Studio API Key** (`generativelanguage.googleapis.com`) | — | **No** (facturación/cuota de API separada de la suscripción consumidor Google AI Pro) | Free tier limitado o pago por token | La más rápida (~300–800 ms), sin subproceso, ideal si alguna vez se quiere API directa. |
| **Ollama local** *(ya implementado)* | Opcional | N/A (100% local) | $0 | Excelente fallback offline / privacidad total. |

**Recomendación:** agregar `GeminiAgyProvider` en `providers.py` usando **`/usr/bin/agy`** (con soporte opcional de **proceso persistente `stream-json`** para respuesta rápida), y dejar `GeminiApiProvider` (API key AI Studio) como opción avanzada + `Ollama` como fallback offline. Reemplazar/ocultar ChatGPT como opción por defecto en la UI de Ajustes.

### 2.7 Estrategia multi-dispositivo: Nativo vs Web
- **PC (Omarchy):** **Qt6 / C++** como cliente principal único (ya compila con 0 warnings, usa `poppler-cpp`/`poppler-qt6`, y tiene acceso a `image://lumbrepage/`, caché `QImage` y `Ctrl+K`).
- **Hub / Servidor headless:** **Python** (`./lector --hub`) + MCP `0.3.0` + Sync/OPDS/Memoria SSOT. Cero GUI.
- **Kindle 4 (`armv7l`, Linux 2.6.31):** **C99 nativo** (`lumbre_kindle.c` online + `lumbre_kindle_offline.c` framebuffer E-Ink).
- **Tablet Android:** hoy existe `android/src/ReaderActivity.java` (Android nativo puro, liviano, sin navegador). Evaluar **mantener Android Java/Kotlin nativo** (más liviano y fácil de compilar en SDK estándar) vs **Qt6 para Android** (comparte C++/QML con PC pero requiere toolchain NDK + Qt for Android ~1 GB y APK más pesado ~40–60 MB).
- **Web (`web/`):** **congelar como cliente secundario / de respaldo** (sin borrarla aún hasta confirmar que Qt6 cubre todo lo que necesitás en PC y tablet).

---

## 3. Decisiones confirmadas (Ronda 30)
1. **Motor EPUB en Qt6:** Qt6 paginado nativo (`TextEdit` seleccionable, múltiples párrafos llenando la página, 0 dependencias de WebEngine).
2. **Navegación:** Flechas (`←`/`→`), `PgUp`/`PgDn`, clic en bordes y scroll = **página**; `Shift+←`/`Shift+→` (y controles del modo voz) = oración/fragmento.
3. **Proveedores IA (enfoque open source):** arquitectura pluggable multi-provider (`Gemini API`, `OpenAI-compatible` para LM Studio/vLLM/OpenRouter/Groq/DeepSeek, `Ollama` local, `OpenAI API`, `Mock`, y adaptador opcional `LocalCliProvider` para CLIs locales del usuario como `agy`, sin depender de un parche cerrado).
4. **Estrategia nativa por dispositivo:** PC → C++/Qt6 multi-core (`poppler-cpp`/`poppler-qt6` + `libmupdf` opcional); Android → Kotlin/Java nativo + NDK C++ opcional (APK ~3–8 MB vs ~50 MB en Qt6 Android, arranque ~150 ms); Kindle 4 → C99 nativo puro + `/dev/fb0` E-Ink; Hub → Python WAL + C++ worker; Web → congelada sin borrar como respaldo/demo.
5. **Tablas en voz alta:** pausa → *"El agente le resumirá la tabla."* → resumen vía proveedor activo → lectura → continuar.
6. **Preservar intacto:** estética actual y paleta `Ctrl+K`.
