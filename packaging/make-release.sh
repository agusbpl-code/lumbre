#!/usr/bin/env bash
set -euo pipefail

VER="${1:-0.1.0}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
DIST_DIR="${REPO_DIR}/dist"
TARBALL_NAME="lux-v${VER}-linux-x86_64"
TARBALL_PATH="${DIST_DIR}/${TARBALL_NAME}.tar.gz"

LUMBRE_SKIP_DESKTOP_INSTALL=1 "${REPO_DIR}/lux/bin/build"

STAGE_ROOT="$(mktemp -d)"
trap 'rm -rf "${STAGE_ROOT}"' EXIT

STAGE_DIR="${STAGE_ROOT}/${TARBALL_NAME}"
mkdir -p "${STAGE_DIR}" "${DIST_DIR}"

install -Dm755 "${REPO_DIR}/lux/build/lux" "${STAGE_DIR}/lux"
install -Dm644 "${REPO_DIR}/native/src/icons/lux.svg" "${STAGE_DIR}/lux.svg"
install -Dm644 "${REPO_DIR}/LICENSE" "${STAGE_DIR}/LICENSE"
install -Dm644 "${REPO_DIR}/README.md" "${STAGE_DIR}/README.md"
install -Dm755 "${SCRIPT_DIR}/install.sh" "${STAGE_DIR}/install.sh"

cat > "${STAGE_DIR}/lux.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=Lux
GenericName=Lector PDF y EPUB
Comment=Lector de PDF y EPUB ultrarrápido (Blood + MuPDF + Cairo + FTS5 + Wayland/X11)
Exec=/usr/bin/lux %f
Icon=lux
Terminal=false
Categories=Office;Viewer;
MimeType=application/pdf;application/epub+zip;
StartupWMClass=lux
Keywords=pdf;epub;libro;lector;estudio;
EOF

tar -C "${STAGE_ROOT}" -czf "${TARBALL_PATH}" "${TARBALL_NAME}"

(
    cd "${DIST_DIR}"
    sha256sum "${TARBALL_NAME}.tar.gz" > SHA256SUMS
)

echo "Release generado:"
echo "  ${TARBALL_PATH}"
echo "  ${DIST_DIR}/SHA256SUMS"
cat "${DIST_DIR}/SHA256SUMS"
