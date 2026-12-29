# Lumbre en Kindle 4 (`armv7l`, Linux 2.6.31, 256 MB RAM)

Diseño y prototipo para correr **Lumbre nativo** en un **Kindle 4** (2011) comunicándose directamente con el hub de Lumbre (`./lector --hub`), **sin KOReader ni plugins**.

## Restricciones de hardware

| Recurso | Kindle 4 | Presupuesto de Lumbre |
| --- | --- | --- |
| CPU | Freescale i.MX508 ARM Cortex-A8 (`armv7l`, 800 MHz) | Sin parseo pesado de PDF en el dispositivo |
| Kernel | Linux 2.6.31 | Solo POSIX sockets + `libc` + `/dev/fb0` |
| RAM | 256 MB totales (~90–120 MB libres) | **< 16 MB RSS** para el cliente C |
| Pantalla | E-Ink Pearl 600×800, 16 niveles de gris (4-bit) | Páginas PNG 4-bit con autocrop (`~13 KB/pág`) |
| Controles | Botones físicos D-pad + page turn (`evdev`) | Navegación directa sin compositor gráfico |

## Arquitectura cliente delgado + hub Lumbre

```text
Kindle 4 (lumbre_kindle, C99 < 16 MB RAM)
   │
   ├── GET  /api/status
   ├── GET  /api/devices/kindle/queue?status=pending
   ├── GET  /download/<rel>                      (descarga libros encolados)
   ├── GET  /books/<id>/page/<n>?format=eink&crop=1&scale=800
   ├── POST /api/sync/state                      (progreso de lectura LWW)
   ├── POST /api/sync/notebooks                  (merge idempotente .md)
   └── POST /api/sync/memory                     (deltas SSOT idempotentes)
```

### Flujo de renderizado E-Ink
1. El cliente solicita `/books/<id>/page/<n>?format=eink&crop=1&scale=800`.
2. El worker C++ `lumbre_pdf_worker` (`poppler-cpp` + `libpng`) en el hub recorta márgenes blancos y cuantiza a **4-bit grayscale (16 niveles)** (`PNG_COLOR_TYPE_GRAY`, ~66% menos peso que RGB).
3. El cliente decodifica únicamente la página activa + prefetch de `page+1` en un buffer plano de `600 × 800` bytes (`480 KB`).
4. Escribe en `/dev/fb0` y dispara `ioctl(fb_fd, MXCFB_SEND_UPDATE, &upd)`:
   - **Parcial (`UPDATE_MODE_PARTIAL`)** en cambios de página normales.
   - **Completo (`UPDATE_MODE_FULL`)** cada 10 páginas para limpiar *ghosting*.
   - Fallback portable para pruebas: comando `eips` del firmware Kindle.

### Offline-first
- Cola local de eventos en `/mnt/us/lumbre/queue.jsonl`.
- Al recuperar Wi-Fi, envía `POST /api/sync/state`, `POST /api/sync/memory` y `POST /api/sync/stats`, y descarga cualquier libro pendiente de `GET /api/devices/kindle/queue?status=pending`.

## Compilación cruzada estática

```bash
arm-linux-gnueabi-gcc -std=c99 -O2 -Os -Wall -Wextra -Werror -static \
  kindle/lumbre_kindle.c -o lumbre_kindle
```

Para validar el prototipo en Linux de escritorio sin hardware Kindle:

```bash
gcc -std=c99 -O2 -Wall -Wextra -Werror kindle/lumbre_kindle.c -o /tmp/lumbre_kindle
/tmp/lumbre_kindle --selftest
```

### Ejemplos de uso CLI

```bash
# Estado del hub y cola pendiente de Kindle
./lumbre_kindle http://192.168.1.10:8788 status
./lumbre_kindle http://192.168.1.10:8788 queue

# Confirmar un ítem de la cola (delivered | downloaded | failed | cancelled)
./lumbre_kindle http://192.168.1.10:8788 ack 0123456789abcdef0123456789abcdef downloaded

# Consultar y sincronizar progreso de lectura (LWW con timestamp UTC RFC3339)
./lumbre_kindle http://192.168.1.10:8788 pull <book_id>
./lumbre_kindle http://192.168.1.10:8788 sync <book_id> <page> [position]

# Descargar una página E-Ink 4-bit recortada
./lumbre_kindle http://192.168.1.10:8788 page <book_id> 5 800 /tmp/p5.png
```

## Modo 100% offline (sin Wi-Fi)

El prototipo [`kindle/lumbre_kindle_offline.c`](../kindle/lumbre_kindle_offline.c) permite leer en Kindle 4 **sin conexión ni servidor hub**, con cero dependencias externas (solo `libc` + ioctl Linux opcional).

### Qué incluye
- **Framebuffer `/dev/fb0` 8-bit grayscale**: mapeo directo con `mmap` y actualización EPDC mediante `ioctl(fd, MXCFB_SEND_UPDATE, &upd)` (`struct lumbre_mxcfb_update_data` protegido bajo `#ifdef __linux__`, alineado al ABI Freescale i.MX508 Linux 2.6.31; para un firmware específico se recomienda contrastar contra `mxcfb.h` del kernel OSS de Lab126). En escritorio `x86_64`, `--selftest` y el destino `sim` usan un buffer en software de `600×800`.
- **Carga y escalado de páginas PGM (`P5`) / raw grayscale**: centrado preservando relación de aspecto (`fb_blit_gray_fit`), con márgenes blancos limpios y validación estricta de dimensiones/header.
- **Cuantización E-Ink Pearl 4-bit (16 niveles)**: fórmula `((p + 8) / 17) * 17` idéntica al formato `eink4` del hub Lumbre (`0, 17, …, 255`).
- **Selección de modo de refresco E-Ink**:
  - `GC16` + `UPDATE_MODE_PARTIAL` para cambios de página con texto/gráficos.
  - `DU` + `UPDATE_MODE_PARTIAL` (`fast_du=1`) para navegación rápida.
  - `GC16` + `UPDATE_MODE_FULL` cada **10 cambios de página** (`FULL_REFRESH_INTERVAL`) para eliminar *ghosting*.
- **Persistencia local atómica**: guarda libro, página, total y contador de refrescos en `~/.lumbre_kindle_state` (o `$LUMBRE_KINDLE_STATE`) escribiendo a `<ruta>.tmp`, `fflush()` + `fsync()` + `rename()`.

### Validación en escritorio (`x86_64`)

```bash
gcc -std=c99 -O2 -Wall -Wextra -Werror kindle/lumbre_kindle_offline.c -o /tmp/lk_off
/tmp/lk_off --selftest
# Salida esperada:
# lumbre_kindle_offline selftest: OK (fb=600x800, 16-level E-Ink, GC16/DU/FULL, atomic state)

# Prueba simulada sin /dev/fb0 y estado local
/tmp/lk_off show pagina.pgm sim islp-2023.pdf 50 0
/tmp/lk_off state-get
rm -f /tmp/lk_off
```

### Compilación cruzada ARM (`armv7l`, Linux 2.6.31)

El Kindle 4 usa ARMv7-A soft-float (`armv7l`, kernel `2.6.31-rt11-lab126`, ABI `arm-linux-gnueabi`, **no** `gnueabihf`). Para máxima portabilidad sin depender de la `glibc` vieja del dispositivo se enlaza **estáticamente**:

```bash
# Opción A: toolchain GNU EABI soft-float (Debian/Ubuntu: gcc-arm-linux-gnueabi)
arm-linux-gnueabi-gcc -std=c99 -O2 -Os -march=armv7-a -mtune=cortex-a8 -mfloat-abi=soft \
  -Wall -Wextra -Werror -static \
  kindle/lumbre_kindle_offline.c -o lumbre_kindle_offline

# Opción B: toolchain musl (binario más pequeño y seguro para Linux 2.6.31)
# Con musl-cross-make (target arm-linux-musleabi):
arm-linux-musleabi-gcc -std=c99 -Os -march=armv7-a -mfloat-abi=soft \
  -Wall -Wextra -Werror -static \
  kindle/lumbre_kindle_offline.c -o lumbre_kindle_offline

# Copiar al almacenamiento USB del Kindle 4
cp lumbre_kindle_offline /mnt/kindle/lumbre/
```

> **Rasterizado PDF 100% en el dispositivo (opcional):** `lumbre_kindle_offline.c` consume páginas PGM (`P5`) o raw grayscale pre-renderizadas (p. ej. generadas una vez desde PC con `pdftoppm -gray` o `lumbre_pdf_worker`). Para abrir PDFs arbitrarios sin PC, se puede enlazar MuPDF estático compilado con el mismo toolchain (`arm-linux-musleabi-gcc`, `USE_SYSTEM_LIBS=no`, deshabilitando X11/OpenGL/curl) y volcar el pixmap grayscale `600×800` al buffer de `fb_blit_gray_fit()`.

## Benchmark real head-to-head (PDFs pesados)

Medido con `python3 tests/bench_head_to_head.py` en Linux `x86_64`, Python `3.14.10`, SQLite `3.54.1`, Poppler `26.11.0`, worker C++ `lumbre_pdf_worker` (`poppler-cpp`) activo (`mutool` no instalado, omitido). Páginas muestreadas: `[1, 50, 150, 300, 450]`, escala `1500 px`.

### `ISLP.pdf` (19.1 MB, 613 páginas)

| Métrica | p50 (ms) | p95 (ms) | vs baseline |
| --- | ---: | ---: | ---: |
| `pdftoppm` frío (proceso nuevo) | 268.07 | 330.97 | 1.00× |
| Lumbre frío (`cpp-worker`) | 50.15 | 53.66 | **5.35×** |
| Lumbre caliente (LRU hit) | 0.0017 | 0.0033 | **157,969×** |
| Lumbre caliente (prefetch hit) | 0.0035 | 0.0111 | **75,770×** |
| E-Ink 4-bit + autocrop PNG | 240.5 KB → 72.3 KB | — | **69.9% menos** |
| `pdftotext` scan completo (proceso nuevo) | 5,097.71 | 5,177.76 | 1.00× |
| Lumbre SQLite FTS5 caliente (`16,955` frags, idx `101 ms`) | 1.03 | 3.53 | **4,956×** |
| `pdftotext -bbox` (proceso nuevo, 1 pág.) | 47.98 | 53.12 | 1.00× |
| Lumbre `/locate` frío (palabras + `render_size`) | 130.04 | 143.64 | 0.37× |
| Lumbre `/locate` caliente (cache palabras + tamaño) | 0.70 | 1.33 | **68.8×** |

### `Introduction to Probability` (10.5 MB, 630 páginas)

| Métrica | p50 (ms) | p95 (ms) | vs baseline |
| --- | ---: | ---: | ---: |
| `pdftoppm` frío (proceso nuevo) | 432.45 | 519.11 | 1.00× |
| Lumbre frío (`cpp-worker`) | 70.23 | 108.36 | **6.16×** |
| Lumbre caliente (LRU hit) | 0.0042 | 0.0053 | **102,719×** |
| Lumbre caliente (prefetch hit) | 0.0045 | 0.0056 | **95,463×** |
| E-Ink 4-bit + autocrop PNG | 236.9 KB → 74.6 KB | — | **68.5% menos** |
| `pdftotext` scan completo (proceso nuevo) | 4,152.00 | 4,841.31 | 1.00× |
| Lumbre SQLite FTS5 caliente (`19,858` frags, idx `104 ms`) | 2.70 | 4.43 | **1,539×** |
| `pdftotext -bbox` (proceso nuevo, 1 pág.) | 26.48 | 31.05 | 1.00× |
| Lumbre `/locate` frío (palabras + `render_size`) | 105.24 | 117.31 | 0.25× |
| Lumbre `/locate` caliente (cache palabras + tamaño) | 0.57 | 0.86 | **46.7×** |

> `/locate` frío es más lento que un `pdftotext -bbox` aislado porque en cache miss extrae palabras **y** ejecuta `render_size()` para devolver coordenadas escaladas en píxeles; en consultas posteriores (caliente) resuelve en `< 0.7 ms`.
