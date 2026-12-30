# Voz, dictado y *wake word* en Lux

Esta guía documenta la arquitectura actual de reconocimiento de voz local (STT), la detección de palabra de activación (*wake word*), la cancelación de eco en Linux/Omarchy (PipeWire) y el roadmap hacia un detector ONNX dedicado para `«ey lux»` rioplatense.

## 1. Instalación y convivencia de `.venv`

En Lux conviven dos piezas de voz dentro del mismo entorno virtual `.venv`:

- **TTS neuronal offline (Piper):** `./native/bin/setup-voice` crea `.venv` con Python 3.12 usando `uv`, instala `piper-tts` / `onnxruntime` y descarga `es_AR-daniela-high` en `~/.local/share/piper/voices/`.
- **STT offline (Vosk):** `./setup.sh --voz` instala `vosk==0.3.45` y descarga `vosk-model-small-es-0.42` en `~/.local/share/lector-omarchy/vosk-model-small-es-0.42`.

`setup.sh` respeta cualquier `.venv` existente (no lo recrea con el Python del sistema si ya existe `.venv/bin/python`) y usa `uv pip install --python .venv/bin/python` cuando `uv` está disponible, evitando errores por falta de `pip` en entornos creados por `uv`.

```sh
# Verificación rápida del entorno
.venv/bin/python -c "import piper, voice; print(voice.can_listen(), voice.can_wake())"
```

## 2. Dictado (`/transcribe`)

- `Controller::stopRecording()` en `native/src/controller.cpp` captura audio mono a 16 kHz (PCM `s16le`, hasta 20 s), lo codifica de forma asíncrona a WebM/Opus con `ffmpeg` y lo envía a `POST /transcribe`.
- `voice.transcribe()` (y `voice.transcribe_pcm()` para preguntas de conversación por voz) decodifican con **vocabulario completo** de Vosk (`_recognizer()` sin gramática).
- Si `/transcribe` devuelve un error JSON (`{"error": "..."}`), `Controller::stopRecording()` muestra ese detalle real en la barra de error (con fallback a `"No se pudo transcribir el audio."`).

## 3. *Wake word* v1 (Vosk *Grammar Mode*)

### Frases activas

- **`«ey lux»` rioplatense** (sin `"jei"`/`"hey"`): `ey lux`, `ey luz`, `ei lux`, `ei luz`, `eh lux`, `eh luz`.
- **`«esperá»`**: `espera`, `esperame`, `esperen`.

La expresión regular `WAKE_WORDS` en `voice.py` normaliza acentos y respeta límites de palabra (acepta `«Ey, Lux!»` o `«esperá»`, rechaza `«esperanza»`, `«desespera»`, `«jei lux»` y palabras sueltas como `«ey»` o `«luz»`).

### Diseño en `voice.py`

- `WAKE_GRAMMAR` restringe el reconocedor únicamente a las frases de activación más `[unk]` (todo lo demás), reduciendo uso de CPU y latencia de `PartialResult()`.
- **Solo `WakeSession.__init__()`** llama a `_recognizer(WAKE_GRAMMAR)`. `transcribe()` y `transcribe_pcm()` siguen usando el diccionario completo.
- **Invariante del vocabulario:** todas las palabras incluidas en `WAKE_GRAMMAR` deben existir en el vocabulario de `vosk-model-small-es-0.42`. Kaldi ignora silenciosamente entradas inexistentes (por ejemplo formas voseo con tilde como `esperá`, `pará`, o `lus`), emitiendo un warning `Ignoring word missing in vocabulary`. Por eso la gramática usa `espera` / `esperame` / `esperen` y `lux` / `luz`.

### Latencia de *streaming* en el cliente nativo

En `native/src/controller.cpp`, `onVoiceChunk()` envía bloques PCM de **100 ms** (`wakeChunkBytes = 3200`, mono 16 kHz `s16le`) con una cola de hasta **5 s** (`wakeQueueLimit = 50`). Antes se enviaban bloques de 200 ms (`6400` bytes, límite `25`).

## 4. Cancelación de eco en Linux / Omarchy (PipeWire WebRTC AEC)

Cuando se escucha la narración por **parlantes**, el micrófono capta la propia voz de Lux y dificulta el *barge-in*. La solución a nivel sistema es el módulo `libpipewire-module-echo-cancel` con WebRTC AEC (`aec/libspa-aec-webrtc`).

Archivo de configuración de usuario: `~/.config/pipewire/pipewire.conf.d/10-echo-cancel.conf`

```text
context.modules = [
    {   name = libpipewire-module-echo-cancel
        args = {
            library.name = aec/libspa-aec-webrtc
            monitor.mode = true
            capture.props = {
                node.name = "echo_cancel_capture"
                node.passive = true
            }
            source.props = {
                node.name = "echo_cancel_source"
                node.description = "Micrófono con cancelación de eco"
            }
        }
    }
]
```

Con `monitor.mode = true`, PipeWire resta la salida de audio sin crear un *sink* virtual ni alterar el cambio entre parlantes y auriculares.

### Activar y verificar

```sh
systemctl --user restart pipewire pipewire-pulse wireplumber
sleep 2
pactl set-default-source echo_cancel_source
pactl info | grep -E 'Default Sink|Default Source'
pactl list short sources | grep echo_cancel_source
```

`Default Source` debe quedar en `echo_cancel_source` y `Default Sink` debe seguir apuntando a los parlantes o auriculares habituales. Para revisar errores:

```sh
journalctl --user -u pipewire --since "2 minutes ago" --no-pager
```

### Revertir

```sh
rm -f ~/.config/pipewire/pipewire.conf.d/10-echo-cancel.conf
systemctl --user restart pipewire pipewire-pulse wireplumber
```

## 5. Roadmap — *Wake word* v2 (`openWakeWord` ONNX)

El `TODO(wake-v2)` en `voice.py` deja previsto reemplazar o complementar el modo gramática de Vosk por un modelo dedicado de *keyword spotting*:

- **Objetivo:** detección casi instantánea (~80 ms) de **`«ey lux»` rioplatense** (no `"jei"`), con mínimo consumo de CPU y menos falsos positivos que un reconocedor ASR general.
- **Runtime:** reutilizar `onnxruntime`, que ya está instalado en `.venv` para Piper.
- **Entrenamiento previsto:** usar los *embeddings* congelados de **openWakeWord** y entrenar únicamente un clasificador liviano (cientos de KB) combinando:
  - Dataset sintético generado con Piper (`es_AR-daniela-high` + variaciones de velocidad, ruido de fondo y reverberación).
  - ~30–50 grabaciones reales del usuario diciendo `«ey lux»` con tono y acento rioplatense.
- **Fallback:** mantener `WAKE_GRAMMAR` en Vosk cuando el modelo ONNX no esté presente.
