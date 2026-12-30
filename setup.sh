#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
voice=false
if [[ ${1:-} == --voz ]]; then
  voice=true
elif [[ $# -ne 0 ]]; then
  echo "Uso: ./setup.sh [--voz]" >&2
  exit 2
fi
for command in python3 pdftotext pdftoppm espeak-ng curl; do
  command -v "$command" >/dev/null || {
    echo "Falta $command. En Arch: sudo pacman -S --needed python poppler espeak-ng chromium curl" >&2
    exit 1
  }
done
if [[ ! -x .venv/bin/python ]]; then
  if command -v uv >/dev/null 2>&1; then
    uv venv --python 3.12 .venv || uv venv .venv
  else
    python3 -m venv .venv
  fi
fi
pip_install() {
  if command -v uv >/dev/null 2>&1; then
    uv pip install --python .venv/bin/python "$@"
  else
    .venv/bin/python -m pip install "$@"
  fi
}
pip_install 'PyJWT[crypto]>=2.10,<3'
if "$voice"; then
  for command in ffmpeg curl unzip; do
    command -v "$command" >/dev/null || {
      echo "Falta $command. En Arch: sudo pacman -S --needed ffmpeg curl unzip" >&2
      exit 1
    }
  done
  pip_install 'vosk==0.3.45'
  directory="${LECTOR_DATA:-$HOME/.local/share/lector-omarchy}"
  model="vosk-model-small-es-0.42"
  mkdir -p "$directory"
  if [[ ! -d "$directory/$model" ]]; then
    temporary="$(mktemp -d)"
    trap 'rm -rf -- "$temporary"' EXIT
    curl --fail --location --retry 2 "https://alphacephei.com/vosk/models/$model.zip" -o "$temporary/model.zip"
    unzip -q "$temporary/model.zip" -d "$temporary"
    mv -- "$temporary/$model" "$directory/$model"
  fi
  if [[ "${LECTOR_SKIP_TINYASR:-0}" != "1" ]] && ! command -v tinyasr >/dev/null 2>&1; then
    if command -v uv >/dev/null 2>&1; then
      uv tool install --python 3.12 --no-build tinyasr || echo "Aviso: no se pudo instalar tinyasr; se usará Vosk como motor STT." >&2
    else
      echo "Aviso: instalá uv y ejecutá 'uv tool install --python 3.12 --no-build tinyasr' para habilitar TinyASR (opcional; Vosk sigue disponible)." >&2
    fi
  fi
fi
echo 'Lector listo. Ejecutá ./lux-server y lux.'
