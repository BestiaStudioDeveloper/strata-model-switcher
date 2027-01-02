#!/usr/bin/env bash
set -euo pipefail

MODELS_ROOT="${MODELS_ROOT:-$HOME/ai/models}"
ENGINE_DIR="${ENGINE_DIR:-$HOME/ai/engine/Scream-P100}"
HOST="${HOST:-0.0.0.0}"
PORT="${PORT:-8080}"
STATE_DIR="${MODELCTL_STATE_DIR:-$ENGINE_DIR/.modelctl}"
PID_FILE="$STATE_DIR/active.pid"
ACTIVE_FILE="$STATE_DIR/active.name"
mkdir -p "$STATE_DIR"

meta_field() {  # <dir> <campo> del model.json ("" si no existe o es inválido)
  python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get(sys.argv[2], "") or "")' "$1/model.json" "$2" 2>/dev/null || true
}

resolve_dir() {  # <id> -> carpeta del modelo en ~/ai/models ("" si no existe)
  local want="$1" d id
  for d in "$MODELS_ROOT"/*/; do
    [ -f "$d/model.json" ] || continue
    id="$(meta_field "$d" id)"
    [ -z "$id" ] && id="$(basename "$d")"
    [ "$id" = "$want" ] && echo "${d%/}" && return 0
  done
  # sin model.json: carpeta con profile.json que se llame igual que el id
  d="$MODELS_ROOT/$want"
  [ -f "$d/profile.json" ] && echo "$d" && return 0
  return 1
}

start_cmd() {
  local name="${MODEL_NAME:-$1}" dir engine
  dir="$(resolve_dir "$name" || true)"
  if [ -z "$dir" ]; then
    echo "Modelo desconocido: $name" >&2
    exit 1
  fi
  engine="$(meta_field "$dir" engine)"
  cd "$ENGINE_DIR"
  case "$engine" in
    ink2)
      # ink2's run.sh takes DATA [CTX] [PORT] positionally; it passes --host 0.0.0.0
      # to ink2_server.py itself (its default is 127.0.0.1), so no --host here
      exec bash engine-inkling2/run.sh "$dir" "${CTX:-256k}" "$PORT"
      ;;
    m5n)
      # m5n: servidor propio (OpenAI-compatible): run_server.sh arranca el motor
      # (m5n --serve) y el tokenizer (m5n_tok); los expertos se anclan en RAM (~52 GB).
      exec env PY="$dir/venv/bin/python" \
        bash engine-m5n/serve/run_server.sh \
        --model "$dir/models/NemoChonk-Nano-95B-A7B-Preview-MXFP4.gguf" \
        --mmproj "$dir/models/mmproj-NemoChonk-Nano-95B-A7B-Preview-Q8_0.gguf" \
        --alias mistral5-nano --host "$HOST" --port "$PORT" -c "${M5N_CTX:-131072}"
      ;;
    mg)
      # mg: servidor propio; el modelo entero vive en VRAM (hasta 1M de ctx cabe en las tarjetas).
      exec env PY="$dir/venv/bin/python" \
        bash engine-mg/serve/run_server.sh \
        --model "$dir/models/Muse-Glimmer-1.5-30B-INT4-Q4_K.gguf" \
        --alias muse-glimmer-1.5 --host "$HOST" --port "$PORT" -c "${MG_CTX:-262144}"
      ;;
    ds4)
      # ds4: DeepSeek V4.1 Flash 552B (el motor sirve también V4 Flash 284B) (AtomicChat, sin censura). ds4_server.py + motor ds41;
      # la tabla Engram (103 GB) viene embebida en el shard 00003 (DS4_ENGRAM la señala) y el
      # drafter DSpark se convierte a dspark.gguf (DS4_MTP). Los expertos viven en RAM (~115 GB).
      exec env PY="$dir/venv/bin/python" \
        DS4_ENGRAM="$dir/models/DeepSeek-V4.1-Flash-1214-GSQ-RCO-IQ1_M-00003-of-00007.gguf" \
        DS4_MTP="$dir/models/dspark.gguf" DS4_SPEC=2 \
        bash engine-ds4/serve/run_server.sh \
        --model "$dir/models/DeepSeek-V4.1-Flash-1214-GSQ-RCO-IQ1_M-00001-of-00007.gguf" \
        --alias deepseek-v41 --host "$HOST" --port "$PORT" -c "${DS41_CTX:-64k}"
      ;;
    e404)
      # 404 Engine: Q4E de Scream con la escritura reescrita para la P100. Mismo
      # fichero de modelo que qwen4-ablit; sirve con el strata server del checkout
      # del modelo y profile-404.json (exe/cwd/vocab apuntan al repo 404-engine).
      exec bash /home/david/ai/engine/404-engine/run.sh /home/david/ai/models/qwen4-ablit \
        --config /home/david/ai/models/qwen4-ablit/profile-404.json \
        --host "$HOST" --port "$PORT"
      ;;
    mag)
      # Magnitude: servicio persistente en :10100 (Vulkan en las P100; su backend
      # CUDA exige sm_80+). Arranca el servicio si falta (setsid: sobrevive al stop
      # de esta tarjeta), carga el modelo y mantiene el subshell vivo mientras
      # esté activo (así modelctl status/stop funcionan como con los demás).
      MAG=/home/david/.magnitude/bin/magnitude
      MID="hf:SC117/Qwen4-35B-A3B-abliterated-UD-GGUF/UD-Q4_K_XL/Qwen4-35B-A3B-abliterated-UD-Q4_K_XL-00001-of-00002.gguf"
      if ! curl -sf "http://127.0.0.1:10100/inference/v1/models" >/dev/null 2>&1; then
        setsid "$MAG" serve >> "$STATE_DIR/mag-serve.log" 2>&1 < /dev/null &
      fi
      for _ in $(seq 1 60); do
        curl -sf "http://127.0.0.1:10100/inference/v1/models" >/dev/null 2>&1 && break
        sleep 5
      done
      "$MAG" models load "$MID" || exit 1
      for _ in $(seq 1 120); do
        s=$("$MAG" status 2>/dev/null | awk '/Active model/{print}')
        case "$s" in *Loading*|*None*) sleep 10 ;; *) break ;; esac
      done
      while "$MAG" status 2>/dev/null | awk '/Active model/{print}' | grep -q "abliterated UD"; do
        sleep 30
      done
      ;;
    fle)
      # FLE: llama.cpp de FLE Link (build Vulkan en engine-fle/). Los motores CUDA de FLE
      # (2.x y 1.5.x) son CUDA 13.4 = sm_75+, y las P100 son Pascal (sm_60): aquí el
      # stack FLE arranca por Vulkan. llama-server sirve el GGUF de la tarjeta;
      # -ngl 99 lo deja entero en VRAM (el modelo de prueba de FLE Link: Llama 3.2 1B).
      exec engine-fle/llama-server \
        --model "$dir/models/Llama-3.2-1B-Instruct-Q4_K_M.gguf" \
        --host "$HOST" --port "$PORT" -c "${FLE32_CTX:-32768}" -ngl 99
      ;;
    *)
      exec bash run.sh "$dir" --host "$HOST" --port "$PORT"
      ;;
  esac
}

stop_current() {
  if [ -f "$PID_FILE" ]; then
    local old_pid
    old_pid="$(cat "$PID_FILE")"
    if kill -0 "$old_pid" 2>/dev/null; then
      kill -TERM -- -"$old_pid" 2>/dev/null || kill -TERM "$old_pid" 2>/dev/null || true
      for _ in $(seq 1 20); do
        kill -0 "$old_pid" 2>/dev/null || break
        sleep 0.5
      done
      kill -9 -- -"$old_pid" 2>/dev/null || kill -9 "$old_pid" 2>/dev/null || true
    fi
    if [ "$(cat "$ACTIVE_FILE" 2>/dev/null)" = "qwen4-mag" ]; then
      /home/david/.magnitude/bin/magnitude models stop >/dev/null 2>&1 || true
    fi
    rm -f "$PID_FILE" "$ACTIVE_FILE"
  fi
}

status_cmd() {
  if [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
    echo "ACTIVE $(cat "$ACTIVE_FILE" 2>/dev/null || echo unknown) PID=$(cat "$PID_FILE") PORT=$PORT"
  else
    echo "STOPPED"
  fi
}

case "${1:-status}" in
  list)
    for d in "$MODELS_ROOT"/*/; do
      [ -f "$d/model.json" ] || [ -f "$d/profile.json" ] || continue
      id="$(meta_field "$d" id)"
      [ -z "$id" ] && id="$(basename "$d")"
      echo "$id"
    done
    ;;
  status)
    status_cmd
    ;;
  stop)
    stop_current
    echo "STOPPED"
    ;;
  start|switch)
    name="${2:?Uso: $0 start <flash-next|edge0|ink2|qwen4|qwen4-ablit|m5n|muse-glimmer|ds41-ablit|qwen4-404|qwen4-mag|fle-llama32>}"
    # El nombre va a rutas y a un subshell: rechazar slashes y comillas, y
    # exigir que exista el modelo ANTES de tocar el sistema de archivos.
    case "$name" in
      */*|*\'*) echo "Nombre de modelo inválido: $name" >&2; exit 1 ;;
    esac
    resolve_dir "$name" >/dev/null || { echo "Modelo desconocido: $name" >&2; exit 1; }
    stop_current
    LOG_FILE="$STATE_DIR/${name}.log"
    : > "$LOG_FILE"
    # name NO se interpola en el texto del script: va por entorno y el
    # subshell lo expande como variable, nunca como código.
    env MODELS_ROOT="$MODELS_ROOT" ENGINE_DIR="$ENGINE_DIR" \
        HOST="$HOST" PORT="$PORT" CTX="${CTX:-256k}" MODEL_NAME="$name" \
        setsid bash -c "$(declare -f meta_field resolve_dir start_cmd); start_cmd" >> "$LOG_FILE" 2>&1 < /dev/null &
    NEW_PID=$!
    echo "$NEW_PID" > "$PID_FILE"
    echo "$name" > "$ACTIVE_FILE"
    echo "STARTED $name PID=$NEW_PID PORT=$PORT"
    ;;
  *)
    echo "Uso: $0 {list|status|start|switch|stop} [modelo]" >&2
    exit 1
    ;;
esac
