#!/usr/bin/env bash
# Arranca el modelo elegido para el boot del servicio strata-switcher.
#
# Fuente de verdad: STATE_DIR/boot_model (lo escribe el selector "arranque" de
# la web). Si el fichero no existe o está vacío, se usa BOOT_MODEL del entorno
# y si no, "edge0". Si el valor configurado no es un modelo conocido, se hace
# fallback a edge0 para que el servicio nunca quede sin motor.
set -euo pipefail

ENGINE_DIR="${ENGINE_DIR:-$HOME/ai/engine/Scream-P100}"
STATE_DIR="${MODELCTL_STATE_DIR:-$ENGINE_DIR/.modelctl}"
DEFAULT_BOOT="${BOOT_MODEL:-edge0}"

# Leer el id elegido (primera línea, sin saltos).
CHOSEN="$(tr -d '\r\n' < "$STATE_DIR/boot_model" 2>/dev/null || true)"
CHOSEN="${CHOSEN:-$DEFAULT_BOOT}"

# Validar contra los modelos descubiertos; si no existe, fallback.
if ! "$ENGINE_DIR/modelctl.sh" list 2>/dev/null | grep -qxF "$CHOSEN"; then
  echo "boot_model.sh: modelo de arranque '$CHOSEN' no existe -> usando '$DEFAULT_BOOT'" >&2
  CHOSEN="$DEFAULT_BOOT"
fi

echo "boot_model.sh: arrancando '$CHOSEN'" >&2
exec "$ENGINE_DIR/modelctl.sh" start "$CHOSEN"
