# Estado y handoff de sesión — Lux

Resumen conciso para retomar el trabajo en una sesión nueva sin perder contexto.

## 1. Rama y últimos commits clave
- **Rama activa:** `feat/agent-first-perf` (sincronizada con `origin/feat/agent-first-perf`, licencia **MIT**).
- **Commits recientes:**
  - `10e9a00` — `chore(landing): actualizar capturas y demo con binario Blood y quitar mockup de Obsidian`
  - `57df725` — `fix(x11): ajustar barra flotante de selección al ancho de la hoja`
  - `916b70d` — `perf(x11): mapear ventana recién al presentar el primer frame (sin flash en blanco)`
  - `cc3d8de` — `chore: eliminar interfaz web legacy (web/) y simplificar servidor en app.py`
  - `944f7b2` — `chore: unificar entrypoint en lux-server y eliminar lanzador web lector`
  - `e2246fa` / `a57e073` — `fix(voz)`: lectura en voz alta con `pw-play` nativo y síntesis Piper por bloques (~260 chars) con *prefetch* (~2–3 s de arranque).
  - `1bcc8cf` — `fix(lux)`: salto de búsqueda `/` en EPUB (`mupdf:<book_id>` FTS5 + `ORDER BY CAST(page AS INTEGER)`).
  - `ff5d99b` — `feat(seleccion)`: barra flotante dual (bloque determinístico + bloque agente con ícono de robot) y `lookup.py`.
  - `96098c6` / `74f7335` — TinyASR como CLI externo (MIT intacta), contexto visible prioritario, reparación CID `-31` y tools MCP `read_pages`/`get_toc`.

## 2. Qué está verificado hoy
- **Build nativo Blood (`./lux/bin/build`):** verde (`ok: check`, `ok: 0 lint findings`, binario `lux/build/lux` de **543 KB**, instalado en `~/.local/bin/lux` y `~/.local/bin/lux-server`).
- **Tests Python:** `python3 -W error::ResourceWarning -m unittest discover -s tests -q` → `245` tests OK (`skipped=2`).
- **Benchmarks reales sobre *ISLP* (613 págs., `Xvfb`, 5 corridas en frío):**
  - `window_mapped_ms` (sin flash blanco): **p50 `98,0 ms`**
  - `cold_open_ms` (primera página pintada): **p50 `311,5 ms`** (~1,9×–2,2× más rápido que Evince `579 ms`, Papers `598 ms`, KOReader `650 ms` y Zathura `682 ms`).
  - `render_cold_p50_ms` (`lux --bench`): **`21,2 ms`**
  - RAM real: **`16,4 MB PSS`** (`29,1 MB RSS`; `51,4 MB RSS` tras 20 págs.).
  - FTS5 (`lux --bench`): `regression` (256 hits) **`0,272 ms`**, `Bonferroni` (12 hits) **`0,026 ms`**.
- **Voz offline:** TinyASR `0,736 s` vs Vosk `0,849 s` en español rioplatense; Piper TTS (`es_AR-daniela-high`) por bloques con prefetch.

## 3. Assets actualizados para la landing (`https://lux-reader.cloud.run/`)
Todos en `landing-export/` son capturas y video reales del binario en **Blood** (`1280×820`, sin cursor `X`, sin mockup sintético de Obsidian):
- `landing-export/screenshots/lux-hero-dark.png` (tema oscuro + panel lateral + barra dual)
- `landing-export/screenshots/lux-dual-toolbar.png` (vista enfocada en la barra flotante dual)
- `landing-export/screenshots/lux-hero-paper.png` (tema papel cálido + barra superior + panel lateral)
- `landing-export/screenshots/lux-hero-sepia.png` (tema sepia cálido + barra inferior `LUX AI` + micrófono)
- `landing-export/screenshots/lux-focus-mode.png` (modo foco puro)
- `landing-export/videos/demo-speed-agent.mp4` (`14,6 s`, H.264, `30 fps`, `743 KB`)

*(Se eliminó `landing-export/screenshots/lux-obsidian-note.png` porque era un mockup sintético con glifos rotos y números viejos.)*

## 4. Pendientes claros para la próxima sesión
1. **Landing (`https://lux-reader.cloud.run/`):**
   - Sacar `Donar` del Hero y poner **`Instalar Lux`** (con comando real de instalación en Linux) + `Ver en GitHub`.
   - Reemplazar capturas Qt6 / `lux-obsidian-note.png` por los assets nuevos de `landing-export/`.
   - Eliminar la tabla comparativa duplicada (dejar una sola + la nota de honestidad técnica sobre `PSS`).
   - Reordenar secciones: Velocidad/Blood → Barra dual/MCP → Voz/teclado → Instalación/Dispositivos → Contribuir/Apoyar.
   - Corregir 3 detalles: typo `ayudaame` → `ayudame`, botón duplicado de copiar en Mercado Pago y URLs `github.com/agusbpl-code/lumbre` → `github.com/agusbpl-code/lux`.
2. **Benchmarks exportados:** regenerar `landing-export/benchmarks-readers.{md,json}` con `python3 tests/bench_readers.py --cold-runs 5 --warm-runs 20` para reflejar los números post-`916b70d` (y sanitizar rutas locales antes de publicar).
3. **Pulido de producto (nicho Linux / estudio técnico):**
   - Auto-arranque transparente de `lux-server` desde `lux` cuando haga falta voz/IA/diccionario.
   - Revisar en `ISLP` pág. 26 un detalle menor de MuPDF: dos palabras en el margen derecho (`error term` / `systematic`) aparecen apenas por fuera del borde de la página.
   - Revisar el archivo sin trackear `landing-export/videos/demo-speed-agent.mp4.zip` (creado fuera del flujo de git) y decidir si borrarlo o ignorarlo.
