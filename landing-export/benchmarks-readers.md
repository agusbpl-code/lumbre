# Benchmark reproducible: Lux (`lumbre`) vs lectores de PDF reales

> Todos los números de este reporte fueron medidos directamente en esta máquina con [`tests/bench_readers.py`](../tests/bench_readers.py). No hay estimaciones ni valores copiados de internet.

## 1. Entorno exacto y PDFs de prueba

- **Fecha (UTC):** `2026-12-30T13:00:52.844862+00:00`
- **SO:** Omarchy
- **Kernel:** `7.3.10-6-omarchy`
- **CPU:** 11th Gen Intel(R) Core(TM) i5-1155G7 @ 2.50GHz (4 cores / 8 threads)
- **RAM total:** `15.26 GiB`
- **Repo `lumbre`:** rama `feat/agent-first-perf`, commit `c013edc`
- **Python / SQLite:** `3.14.10` / `3.54.1`
- **Harness gráfico:** `Xvfb :99 1280x900x24 (LIBGL_ALWAYS_SOFTWARE=1)`

### Versiones de lectores y herramientas

| Lector / Herramienta | Estado | Versión |
| --- | --- | --- |
| `lux` | Instalado y medido | `lumbre @c013edc (cpp-worker poppler-cpp)` |
| `zathura` | Instalado y medido | `zathura 2026.10.23 | girara 2026.07.18 (runtime: 2026.07.18) | (plugin) pdf-mupdf (2026.07.18) (/usr/lib/zathura/libpdf-mupdf.so)` |
| `evince` | Instalado y medido | `GNOME Document Viewer 48.5` |
| `papers` | Instalado y medido | `Papers Document Viewer 51.1` |
| `ebook-viewer` | Instalado y medido | `ebook-viewer (calibre 9.19)` |
| `koreader` | Instalado y medido | `koreader-bin 2026.07.1-2` |
| `mupdf` | Instalado y medido | `mupdf 1.28.7-1` |
| `mutool` | Instalado y medido | `mutool version 1.28.7` |
| `pdftoppm` | Instalado y medido | `pdftoppm version 26.11.0` |
| `pdftotext` | Instalado y medido | `pdftotext version 26.11.0` |
| `lux-blood` | Instalado y medido | `blood-v7-full @c013edc (Full Lux parity + lux-server HTTP, 447 KB)` |

### PDFs técnicos pesados usados

| Nombre | Páginas | Tamaño (MiB) | Tamaño (bytes) | Términos de búsqueda |
| --- | ---: | ---: | ---: | --- |
| `ISLP.pdf` | 613 | 19.12 | 20,053,984 | `regression` (frec.), `Bonferroni` (final) |
| `Introduction_to_Probability_2e.pdf` | 630 | 10.54 | 11,051,895 | `probability` (frec.), `Gibbs` (final) |

## 2. Tabla comparativa principal (lista para la landing) — `ISLP.pdf` (613 págs.)

> RAM medida sumando **el árbol completo de procesos** (`RSS` vía `/proc/<pid>/smaps_rollup`, incluyendo procesos hijos). Cold open: 5 corridas en frío (`p50` / `p95`). Render y búsqueda en motores CLI: 5 corridas en frío y 20 en caliente.

| Lector | Motor | Arranque / 1.ª pág. visible (`p50` / `p95`) | RAM pág. 2 `RSS` (`p50` / `p95`) | RAM +20 págs. `RSS` (`p50` / `p95`) | Render p.300 frío / p.2 caliente | Búsqueda texto completo | Modo E-Ink recortado |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **Lux (lumbre)** | Qt6 + Python app.py + C++ worker (poppler-cpp) | App ready: 930 ms (p95 948 ms)<br>Abrir ISLP: 1692 ms (p95 1699 ms) | 667.4 MB (p95 670.8 MB) (2 procs) | 702.9 MB (p95 711.1 MB) | 21.31 ms / 0.0019 ms LRU | FTS5: 1.353 ms (`regression`) / 0.226 ms (`Bonferroni`)<br>*(indexado inicial único: 3425 ms)* | **Sí** (72.3 KB vs 240.6 KB, **−70.0%**) |
| **Lux Blood (v7 Full)** | Blood 0.0.26 + MIT-SHM + Cairo + Wayland + 4t-FTS5 + libmupdf + HTTP | 235 ms (p95 374 ms) | 28.6 MB (p95 28.6 MB) | 49.6 MB (p95 49.6 MB) | MuPDF in-proc + prefetch diferido | FTS5 4-hilos: **0.212 ms** (`regression`) / **0.023 ms** (`Bonferroni`)<br>*(indexado inicial 4t: **572 ms**)* | Sí (visual `c` + `crop4`; sin PNG hub) |
| **Zathura** | GTK3 + MuPDF (pdf-mupdf) | 682 ms (p95 686 ms) | 197.8 MB (p95 198.0 MB) | 220.6 MB (p95 221.0 MB) | No instrumentable con precisión en GUI | No instrumentable con precisión en GUI | No |
| **Evince** | GTK3 + Poppler | 579 ms (p95 736 ms) | 158.1 MB (p95 158.8 MB) (7 procs) | 173.3 MB (p95 173.9 MB) | No instrumentable con precisión en GUI | No instrumentable con precisión en GUI | No |
| **GNOME Papers** | GTK4 + Poppler (sucesor de Evince) | 598 ms (p95 607 ms) | 221.4 MB (p95 221.5 MB) | 257.5 MB (p95 257.9 MB) | No instrumentable con precisión en GUI | No instrumentable con precisión en GUI | No |
| **MuPDF GUI** | X11 + MuPDF (C nativo) | 279 ms (p95 284 ms) | 26.4 MB (p95 26.5 MB) | 32.4 MB (p95 32.5 MB) | No instrumentable con precisión en GUI | No instrumentable con precisión en GUI | No |
| **KOReader** | LuaJIT + SDL2 + MuPDF | 650 ms (p95 658 ms) | 166.8 MB (p95 176.0 MB) (2 procs) | 223.5 MB (p95 244.1 MB) | No instrumentable con precisión en GUI | No instrumentable con precisión en GUI | Render local en dispositivo (sin pipeline PNG hub) |
| **Calibre (ebook-viewer)** | Python + QtWebEngine (Chromium) | Timeout / sin pintar (2 errores) | N/D (9 procs) | N/D | No instrumentable con precisión en GUI | No instrumentable con precisión en GUI | No |
| **`pdftoppm` / `pdftotext` (CLI)** | Poppler | N/A (CLI) | N/A | N/A | 276.23 ms (p95 285.40 ms) / N/A | 3429 ms (p95 3438 ms) (`regression`) / 3417 ms (p95 3466 ms) (`Bonferroni`) | No |
| **`mutool draw` (CLI)** | MuPDF | N/A (CLI) | N/A | N/A | 90.32 ms (p95 91.84 ms) / N/A | 1685 ms (p95 1714 ms) (`regression`) / 1695 ms (p95 1697 ms) (`Bonferroni`) | No |

## 3. Desglose del árbol de procesos y `PSS` (RAM en pág. 2 vs +20 págs.)

| Lector | Procesos | `RSS` pág. 2 (`p50`) | `PSS` pág. 2 (`p50`) | `RSS` +20 págs. (`p50`) | `PSS` +20 págs. (`p50`) | Delta `RSS` | Procesos incluidos (muestra) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| **Lux (lumbre)** | 2 | 667.4 MB | 585.6 MB | 702.9 MB | 620.6 MB | +35.4 MB | `python` 465MB, `lector_native` 242MB |
| **Lux Blood (v7 Full)** | 1 | 28.6 MB | 12.9 MB | 49.6 MB | 33.5 MB | +21.1 MB | `lux-blood` 49MB |
| **Zathura** | 1 | 197.8 MB | 138.3 MB | 220.6 MB | 160.6 MB | +22.8 MB | `zathura` 221MB |
| **Evince** | 7 | 158.1 MB | 88.0 MB | 173.3 MB | 102.4 MB | +15.2 MB | `evince` 141MB, `glycin-svg` 18MB, `glycin-image-rs` 8MB, `bwrap` 2MB, `bwrap` 2MB, +2 más |
| **GNOME Papers** | 1 | 221.4 MB | 165.8 MB | 257.5 MB | 201.7 MB | +36.1 MB | `papers` 249MB |
| **MuPDF GUI** | 1 | 26.4 MB | 16.1 MB | 32.4 MB | 21.9 MB | +6.0 MB | `mupdf` 33MB |
| **KOReader** | 2 | 166.8 MB | 132.8 MB | 223.5 MB | 189.7 MB | +56.7 MB | `reader.lua` 243MB, `koreader` 4MB |

## 4. Motores de renderizado, búsqueda FTS5 y transferencia E-Ink (ambos PDFs)

### ISLP.pdf — `ISLP.pdf` (613 págs., 19.12 MiB)

| Métrica | `p50` | `p95` | `n` | Notas |
| --- | ---: | ---: | ---: | --- |
| Render p.300 frío — Lux `cpp-worker` | 21.31 ms | 77.64 ms | 5 | Worker C++ persistente (`scale=1500`) |
| Render p.300 frío — `pdftoppm` | 276.23 ms | 285.40 ms | 5 | Proceso nuevo por página |
| Render p.300 frío — `mutool draw` | 90.32 ms | 91.84 ms | 5 | Proceso nuevo por página |
| Render p.2 caliente — Lux LRU | 0.0019 ms | 0.0050 ms | 20 | Hit en memoria RAM |
| Render p.3 caliente — Lux prefetch | 0.0015 ms | 0.0025 ms | 20 | Precarga especulativa |
| Indexado inicial único — extracción `pdftotext` | 3357.0 ms | 3399.8 ms | 5 | Se ejecuta 1 vez al importar |
| Indexado inicial único — SQLite FTS5 | 68.5 ms | 74.8 ms | 5 | 24275 fragmentos |
| **Indexado inicial total (extracción + FTS5)** | 3425.5 ms | 3470.6 ms | 5 | Costo único por libro |
| Búsqueda `regression` (término frecuente) — Lux FTS5 | 1.3534 ms | 2.1391 ms | 20 | limit=25 (25 devueltos) |
| Búsqueda `regression` (término frecuente) — `pdftotext` scan | 3428.9 ms | 3437.9 ms | 5 | 1281 ocurrencias en libro |
| Búsqueda `regression` (término frecuente) — `mutool` txt scan | 1684.7 ms | 1714.2 ms | 5 | 1243 ocurrencias en libro |
| Búsqueda `Bonferroni` (término final del libro) — Lux FTS5 | 0.2261 ms | 0.3627 ms | 20 | limit=25 (25 devueltos) |
| Búsqueda `Bonferroni` (término final del libro) — `pdftotext` scan | 3416.5 ms | 3465.7 ms | 5 | 54 ocurrencias en libro |
| Búsqueda `Bonferroni` (término final del libro) — `mutool` txt scan | 1695.3 ms | 1697.4 ms | 5 | 54 ocurrencias en libro |
| Transferencia E-Ink 4-bit + autocrop | `72.3 KB` | vs `240.6 KB` RGB | 5 | **−70.0%** promedio (págs. [1, 50, 150, 300, 450]) |

### Introduction to Probability (2nd ed.) — `Introduction_to_Probability_2e.pdf` (630 págs., 10.54 MiB)

| Métrica | `p50` | `p95` | `n` | Notas |
| --- | ---: | ---: | ---: | --- |
| Render p.300 frío — Lux `cpp-worker` | 23.34 ms | 28.29 ms | 5 | Worker C++ persistente (`scale=1500`) |
| Render p.300 frío — `pdftoppm` | 243.45 ms | 246.63 ms | 5 | Proceso nuevo por página |
| Render p.300 frío — `mutool draw` | 58.18 ms | 59.29 ms | 5 | Proceso nuevo por página |
| Render p.2 caliente — Lux LRU | 0.0013 ms | 0.0058 ms | 20 | Hit en memoria RAM |
| Render p.3 caliente — Lux prefetch | 0.0012 ms | 0.0026 ms | 20 | Precarga especulativa |
| Indexado inicial único — extracción `pdftotext` | 3288.3 ms | 3311.4 ms | 5 | Se ejecuta 1 vez al importar |
| Indexado inicial único — SQLite FTS5 | 82.3 ms | 89.7 ms | 5 | 25647 fragmentos |
| **Indexado inicial total (extracción + FTS5)** | 3364.7 ms | 3399.9 ms | 5 | Costo único por libro |
| Búsqueda `probability` (término frecuente) — Lux FTS5 | 1.6394 ms | 3.1604 ms | 20 | limit=25 (25 devueltos) |
| Búsqueda `probability` (término frecuente) — `pdftotext` scan | 3245.3 ms | 3259.2 ms | 5 | 1336 ocurrencias en libro |
| Búsqueda `probability` (término frecuente) — `mutool` txt scan | 1522.8 ms | 1527.1 ms | 5 | 1312 ocurrencias en libro |
| Búsqueda `Gibbs` (término final del libro) — Lux FTS5 | 0.1778 ms | 0.2210 ms | 20 | limit=25 (25 devueltos) |
| Búsqueda `Gibbs` (término final del libro) — `pdftotext` scan | 3253.6 ms | 3272.8 ms | 5 | 39 ocurrencias en libro |
| Búsqueda `Gibbs` (término final del libro) — `mutool` txt scan | 1503.1 ms | 1520.8 ms | 5 | 39 ocurrencias en libro |
| Transferencia E-Ink 4-bit + autocrop | `75.1 KB` | vs `238.1 KB` RGB | 5 | **−68.4%** promedio (págs. [1, 50, 150, 300, 450]) |

## 5. Notas metodológicas y limitaciones

- **Mismo entorno aislado:** todos los lectores GUI se ejecutaron en un servidor `Xvfb` limpio (`1280x900x24`, `LIBGL_ALWAYS_SOFTWARE=1`) con directorios temporales de configuración/caché/datos por cada corrida en frío.
- **Árbol completo de procesos:** en cada lector se recorrió `/proc/<pid>/stat` de forma recursiva para sumar `RSS` y `PSS` de todos los hijos (por ejemplo `lector_native` + `python` + `lumbre_pdf_worker` en Lux; `evince` + sandboxes `bwrap`/`glycin-image-rs` en Evince; `ebook-viewer` + `QtWebEngineProcess` en Calibre; `koreader` + `reader.lua` en KOReader).
- **Por qué algunos datos GUI se marcan como no instrumentables:** los lectores de escritorio no exponen un evento determinista de «fin de render de página 300» ni de «fin de búsqueda en GUI»; reportar heurísticas de píxeles para esos saltos introduciría sesgo artificial.
- **Lux (lumbre):** lector_native abre el libro 'demo' al iniciar y carga PDFs desde su biblioteca (no acepta ruta PDF por CLI). cold_open_ms mide el tiempo desde Ctrl+L/ISLP/Return hasta que ISLP está pintado; app_ready_ms mide el arranque de Qt6 + app.py + demo; end_to_end_ms incluye ambos.
- **Lux Blood (v7 Full):** Binario de 447 KB con paridad completa de Lux: Modo Focus, chrome Tokyo Night Cairo, panel lateral (Índice/Notas/Agente), Biblioteca (Ctrl+L), Spread (S), Ayuda (?), voz vía lux-server (p), FTS5 4 hilos (571 ms), anotaciones SQLite, autocrop crop4 y Wayland nativo.
- **GNOME Papers:** Ejecutado con GSK_RENDERER=cairo para renderizado determinista por software en Xvfb.
- **KOReader:** Versión de escritorio (koreader-bin AUR) corriendo bajo SDL_VIDEODRIVER=x11.
- **Calibre (ebook-viewer):** Calibre convierte el PDF a HTML internamente en cada apertura fría con directorio de caché limpio.
- **Calibre (ebook-viewer) (errores observados):** run 1: timeout waiting for page paint (title='Loading book… — E-book viewer'); run 2: timeout waiting for page paint (title='Loading book… — E-book viewer')

## 6. Resumen honesto: qué gana Lux y qué gana cada alternativa

- **Lectores instalados y medidos en esta máquina:** **Lux (lumbre)**, **Lux Blood (v7 Full)**, **Zathura**, **Evince**, **GNOME Papers**, **MuPDF GUI**, **KOReader**, **Calibre (ebook-viewer)**, además de `pdftoppm`/`pdftotext` y `mutool`.
- **Dónde ganan las alternativas:**
  - **MuPDF GUI / Zathura / Evince / Papers / KOReader** consumen **menos RAM** y tienen **apertura directa más rápida** que la pila completa de Lux (Qt6 + backend Python con SQLite/voz/agente + workers C++ de render), especialmente cuando solo se necesita visualizar un PDF sin biblioteca indexada, notas, agente ni TTS.
- **Dónde gana Lux (`lumbre`):**
  - **Renderizado persistente y caché:** `cpp-worker` evita relanzar procesos en cada página (frente a `pdftoppm` CLI) y la caché LRU/prefetch sirve páginas calientes en microsegundos.
  - **Búsqueda instantánea una vez indexado:** SQLite FTS5 responde en milisegundos (a costa del indexado inicial único documentado arriba).
  - **Pipeline E-Ink recortado:** reduce ~68–70% el peso PNG de cada página para transferir a dispositivos como Kindle 4.

## 7. Cómo reproducir

```bash
python3 tests/bench_readers.py
```
