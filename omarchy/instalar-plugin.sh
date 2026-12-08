#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
destination="${XDG_CONFIG_HOME:-$HOME/.config}/omarchy/plugins/lumbre.player"
omarchy plugin validate "$PWD/lumbre.player"
install -Dm644 lumbre.player/manifest.json "$destination/manifest.json"
install -Dm644 lumbre.player/BarWidget.qml "$destination/BarWidget.qml"
install -Dm644 lumbre.player/i18n/en.json "$destination/i18n/en.json"
install -Dm644 lumbre.player/i18n/es.json "$destination/i18n/es.json"
omarchy-shell shell reloadPlugins
omarchy bar put lumbre.player --section right
