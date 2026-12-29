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
