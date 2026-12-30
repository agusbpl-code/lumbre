#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

DATA_HOME="${XDG_DATA_HOME:-${HOME}/.local/share}"
LOCAL_BIN="${HOME}/.local/bin"
APPS_DIR="${DATA_HOME}/applications"
ICONS_DIR="${DATA_HOME}/icons/hicolor/scalable/apps"

BIN_DST="${LOCAL_BIN}/lux"
ICON_DST="${ICONS_DIR}/lux.svg"
DESKTOP_FILE="${APPS_DIR}/lux.desktop"

if [[ ! -f "${SCRIPT_DIR}/lux" ]]; then
    echo "Error: no se encontró '${SCRIPT_DIR}/lux'. Ejecutá este script desde el directorio extraído del tarball de Lux." >&2
    exit 1
fi

install -Dm755 "${SCRIPT_DIR}/lux" "${BIN_DST}"
install -Dm644 "${SCRIPT_DIR}/lux.svg" "${ICON_DST}"

mkdir -p "${APPS_DIR}"
cat > "${DESKTOP_FILE}" <<EOF
[Desktop Entry]
Type=Application
Name=Lux
GenericName=Lector PDF y EPUB
Comment=Lector de PDF y EPUB ultrarrápido (Blood + MuPDF + Cairo + FTS5 + Wayland/X11)
Exec=${BIN_DST} %f
Icon=lux
Terminal=false
Categories=Office;Viewer;
MimeType=application/pdf;application/epub+zip;
StartupWMClass=lux
Keywords=pdf;epub;libro;lector;estudio;
EOF

if command -v desktop-file-validate >/dev/null 2>&1; then
    desktop-file-validate "${DESKTOP_FILE}"
fi
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "${APPS_DIR}" >/dev/null 2>&1 || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -f -t "${DATA_HOME}/icons/hicolor" >/dev/null 2>&1 || true
fi

echo "Lux instalado correctamente:"
echo "  Binario: ${BIN_DST}"
echo "  Ícono:   ${ICON_DST}"
echo "  Entrada: ${DESKTOP_FILE}"

case ":${PATH}:" in
    *":${LOCAL_BIN}:"*) ;;
    *)
        echo ""
        echo "Sugerencia: '${LOCAL_BIN}' no está en tu \$PATH."
        echo "Agregá esta línea a tu shell (~/.bashrc, ~/.zshrc, etc.):"
        echo "  export PATH=\"\$HOME/.local/bin:\$PATH\""
        ;;
esac
