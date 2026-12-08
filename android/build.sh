#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
: "${ANDROID_HOME:?Indicá la ubicación del SDK Android con ANDROID_HOME}"
tools="$ANDROID_HOME/build-tools/35.0.0"
platform="$ANDROID_HOME/platforms/android-35/android.jar"
if [[ -n "${JAVA_HOME:-}" ]]; then export PATH="$JAVA_HOME/bin:$PATH"; fi
export TMPDIR="${TMPDIR:-/tmp}"
build=$(mktemp -d "$TMPDIR/lumbre-android.XXXXXXXX")
trap 'rm -rf -- "$build"' EXIT
mkdir -p "$build/classes" "$build/dex" dist
"$tools/aapt2" compile --dir res -o "$build/resources.zip"
"$tools/aapt2" link -I "$platform" --manifest AndroidManifest.xml -o "$build/base.apk" "$build/resources.zip"
javac -encoding UTF-8 --release 17 -classpath "$platform" -d "$build/classes" src/*.java
jar cf "$build/classes.jar" -C "$build/classes" .
"$tools/d8" --min-api 35 --lib "$platform" --output "$build/dex" "$build/classes.jar"
jar uf "$build/base.apk" -C "$build/dex" classes.dex
"$tools/zipalign" -f 4 "$build/base.apk" "$build/aligned.apk"
keystore="${LUMBRE_DEBUG_KEYSTORE:-$PWD/.debug.keystore}"
if [[ ! -f "$keystore" ]]; then
    keytool -genkeypair -keystore "$keystore" -storepass android -keypass android -alias androiddebugkey \
        -keyalg RSA -keysize 2048 -validity 10000 -dname 'CN=Lumbre Debug'
fi
"$tools/apksigner" sign --ks "$keystore" --ks-pass pass:android --out "$build/Lumbre.apk" "$build/aligned.apk"
"$tools/apksigner" verify "$build/Lumbre.apk"
mv -- "$build/Lumbre.apk" dist/Lumbre.apk
