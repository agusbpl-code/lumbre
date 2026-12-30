# Biblioteca de Lumbre

La biblioteca es una carpeta dedicada donde viven los PDF y EPUB que Lumbre
muestra. Importar desde la app y copiar un archivo con el gestor de archivos
producen el mismo resultado: el documento entra al catálogo `/books`.

## Ubicación

| Ajuste | Valor |
| --- | --- |
| Directorio de datos | `LECTOR_DATA` (por defecto `~/.local/share/lector-omarchy`) |
| Biblioteca por defecto | `<directorio de datos>/library` |
| Sobreescritura | `LECTOR_LIBRARY` con una ruta propia |

El servicio crea la carpeta al iniciar. `GET /config` publica la ruta efectiva
en la clave `library`, para que la interfaz pueda abrirla o mostrarla.
`LECTOR_LIBRARY` conviene que apunte a una carpeta dedicada: todo PDF/EPUB que
haya dentro, hasta cuatro niveles, se incorpora al catálogo.

## Contrato HTTP

- `GET /books` sigue devolviendo un array de objetos con `id`, `title` y `kind`.
  No cambia de forma. Antes de responder revisa la carpeta e incorpora los
  documentos nuevos.
- `POST /import` recibe el documento en el cuerpo y el nombre en
  `X-Book-Name` (URL-encoded). Responde `{"id": "<sha256>"}` y copia el archivo
  a la biblioteca.
- `GET /config` agrega `library` junto a `voice`, `openai` y `chatgpt`.
- `GET /books/<id>/page/<n>` renderiza un PDF aunque provenga de la carpeta:
  cuando no hay BLOB en SQLite se lee el archivo de la biblioteca mediante el
  pool de 2 workers C++ (`poppler-cpp`) con soporte para `?format=eink&crop=1`.
- `GET /download/<rel>` transmite el archivo en bloques de 64 KB (streaming sin
  cargar el PDF/EPUB completo en RAM) y valida estrictamente la ruta contra
  *path traversal*.
- `GET /cover/<rel>` sirve portadas desde caché en disco con encabezados
  `ETag` y `304 Not Modified`.

## Garantías de seguridad

- El recorrido se limita a la carpeta de la biblioteca, hasta cuatro niveles y
  dos mil archivos por revisión. No sigue enlaces simbólicos y descarta
  archivos ocultos.
- Antes de leer, se verifica que la ruta real siga dentro de la biblioteca.
- Las copias usan un archivo temporal oculto con permisos `0600`, `fsync` y un
  enlace final que falla si el nombre ya existe. Nunca se sobrescribe un
  archivo distinto; los duplicados usan `nombre (1).ext`.
- Un archivo modificado en los últimos 2 segundos se posterga: probablemente
  sea una copia en curso.
- Un archivo inválido o ilegible no se incorpora y no rompe el catálogo. Si la
  lectura falla o la ruta es insegura, `shelf.py` aborta de forma segura y
  reintenta cuando cambian tamaño, fecha o permisos.
- Las escrituras en `memory.py` y `notebooks.py` son atómicas mediante
  `mkstemp` + `fsync` + reemplazo atómico, evitando archivos truncados ante
  cortes o accesos concurrentes.
- Un libro que desaparece de la carpeta no se borra del catálogo: se conservan
  el progreso y la narración guardada.

## Compatibilidad

La tabla `books` conserva su esquema. Solo se agrega la columna nullable
`source` con `ALTER TABLE` si falta, sin migrar ni borrar filas. Las filas
anteriores siguen listándose y su `position` y narración no se tocan.

## Límites

- Tamaño máximo por archivo: 50 MB, igual que la importación existente.
- El documento se extrae completo en memoria al incorporarse.
- La detección ocurre en `GET /books`, sin watcher de sistema de archivos: el
  refresco depende de que la aplicación consulte el catálogo.
- Si la carpeta no se puede crear o escribir, el servicio informa por `stderr`
  y la importación sigue guardando el documento en SQLite.

## Pruebas

```sh
python3 -m unittest discover -s tests -p 'test_library.py' -v
python3 -m unittest discover -s tests -v     # 117 passed, 4 skipped
```

## Sincronización, Notebooks y Memoria SSOT

Además de los PDF/EPUB de `LECTOR_LIBRARY`, Lumbre mantiene junto a la biblioteca (o en rutas configurables) archivos abiertos legibles en Obsidian o git:

- **`LECTOR_NOTEBOOKS`** (por defecto `<biblioteca>/../notebooks/`): un archivo `<slug>.md` por libro con YAML frontmatter, escrituras atómicas (`mkstemp`) y merge idempotente sincronizado automáticamente con los resaltados SQLite (con validación YAML en `annotations.py`).
- **`LECTOR_MEMORY`** (por defecto `<biblioteca>/../memoria/`): memoria persistente del agente (`perfil.md`, `dudas.md`, `conexiones.md`, `libros/<slug>.md`) con escrituras atómicas (`mkstemp`), indexada en SQLite FTS5 (`p50=0.51 ms / p99=0.70 ms`) y sincronizada entre dispositivos mediante deltas idempotentes (`/api/sync/memory`).
- **Stat-cache en `shelf.sync`**: escaneo frío `176 ms`, verificación warm sin cambios `0.19 ms`.
