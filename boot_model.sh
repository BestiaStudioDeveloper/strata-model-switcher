#!/usr/bin/env bash
# Arranca el modelo elegido para el boot del servicio strata-switcher.
#
# Fuente de verdad: STATE_DIR/boot_model (lo escribe el selector "arranque" de
# la web). Si el fichero no existe o está vacío, se usa BOOT_MODEL del entorno
# y si no, "edge0". Si el valor configurado no es un modelo conocido, se hace
# fallback a edge0 para que el servicio nunca quede sin motor.
#
# Idempotente: si el modelo elegido YA está ACTIVE, no se relanza. Sin esto,
# reiniciar el servicio de la web sustituiría siempre al motor en servicio
# (cortando chats en curso). Combinado con el drop-in kill-mode.conf
# (KillMode=process: al parar la unidad solo se señala al proceso principal),
# `systemctl restart strata-switcher` es no disruptivo: la web reinicia y el
# motor sigue sirviendo. Para forzar una recarga del mismo modelo usa «Activar»
# en la web (o modelctl.sh start <id>).
#
#   boot_model.sh            # lo que ejecuta el ExecStartPost del servicio
#   boot_model.sh --dry-run  # imprime la decisión sin actuar
set -euo pipefail

ENGINE_DIR="${ENGINE_DIR:-$HOME/ai/engine/Scream-P100}"
STATE_DIR="${MODELCTL_STATE_DIR:-$ENGINE_DIR/.modelctl}"
DEFAULT_BOOT="${BOOT_MODEL:-edge0}"
DRY=0
[ "${1:-}" = "--dry-run" ] && DRY=1

# Leer el id elegido (primera línea, sin saltos).
CHOSEN="$(tr -d '\r\n' < "$STATE_DIR/boot_model" 2>/dev/null || true)"
CHOSEN="${CHOSEN:-$DEFAULT_BOOT}"

# Validar contra los modelos descubiertos; si no existe, fallback.
# grep con here-string, NO en tubería: con `set -o pipefail`, el `grep -q`
# que sale al primer match manda SIGPIPE a `modelctl.sh list` y la tubería
# puede fallar como si el modelo no existiera (race observada al testear;
# en producción cargaría otro modelo tras un reboot).
LIST="$("$ENGINE_DIR/modelctl.sh" list 2>/dev/null || true)"
if ! grep -qxF "$CHOSEN" <<< "$LIST"; then
  echo "boot_model.sh: modelo de arranque '$CHOSEN' no existe -> usando '$DEFAULT_BOOT'" >&2
  CHOSEN="$DEFAULT_BOOT"
fi

# Idempotencia: modelo elegido ya activo -> dejarlo estar (no reiniciarlo).
# El status tiene el formato "ACTIVE <id> PID=<n> PORT=<p>" o "STOPPED".
ACTIVE="$("$ENGINE_DIR/modelctl.sh" status 2>/dev/null || true)"
if [[ "$ACTIVE" == "ACTIVE $CHOSEN "* ]]; then
  if [ "$DRY" = 1 ]; then
    echo "boot_model.sh: '$CHOSEN' ya está activo -> lo dejaría estar"
  else
    echo "boot_model.sh: '$CHOSEN' ya está activo -> lo dejo estar" >&2
  fi
  exit 0
fi

if [ "$DRY" = 1 ]; then
  echo "boot_model.sh: arrancaría '$CHOSEN' (status: ${ACTIVE:-STOPPED})"
  exit 0
fi
echo "boot_model.sh: arrancando '$CHOSEN'" >&2
exec "$ENGINE_DIR/modelctl.sh" start "$CHOSEN"
