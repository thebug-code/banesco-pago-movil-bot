#!/usr/bin/env bash
# Instala el bot como servicio de usuario de systemd: arranca con el equipo y se reinicia si falla.
#
# Uso:
#   scripts/install_service.sh                  # instalar y arrancar
#   scripts/install_service.sh --ruta-banco     # además, mantener la ruta del banco fuera de la VPN (usa sudo)
#   scripts/install_service.sh --uninstall      # quitar el servicio (con --ruta-banco, también la ruta)
#   DRY_RUN=1 scripts/install_service.sh        # solo muestra lo que haría
#
# Antes: venv creado, `pip install -r requirements.txt` y `.env` relleno.
# Importante: detén cualquier instancia manual del bot; dos a la vez se pisan en Telegram.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
SERVICE=pagomovil-bot.service
LIB=/usr/local/lib/pagomovil
RUTA=0; UNINSTALL=0

for a in "$@"; do
  case "$a" in
    --ruta-banco) RUTA=1 ;;
    --uninstall)  UNINSTALL=1 ;;
    -h|--help)    sed -n '2,10p' "$0"; exit 0 ;;
    *) echo "Opción desconocida: $a" >&2; exit 2 ;;
  esac
done

run() { if [[ "${DRY_RUN:-0}" == 1 ]]; then echo "[dry-run] $*"; else "$@"; fi; }

if (( UNINSTALL )); then
  run systemctl --user disable --now "$SERVICE" 2>/dev/null || true
  run rm -f "$UNIT_DIR/$SERVICE"
  run systemctl --user daemon-reload
  if (( RUTA )); then
    run sudo systemctl disable --now banco-sin-vpn.timer 2>/dev/null || true
    run sudo "$LIB/banco_sin_vpn.sh" off || true
    run sudo rm -rf "$LIB" /etc/systemd/system/banco-sin-vpn.service /etc/systemd/system/banco-sin-vpn.timer
    run sudo systemctl daemon-reload
  fi
  echo "Servicio desinstalado."; exit 0
fi

# ---------- comprobaciones (no imprimen valores, solo nombres)
[[ -x "$ROOT/.venv/bin/python" ]] || { echo "Falta el entorno virtual: python -m venv .venv && .venv/bin/pip install -r requirements.txt" >&2; exit 1; }
[[ -f "$ROOT/.env" ]] || { echo "Falta .env (copia .env.example y rellénalo)." >&2; exit 1; }

var_set() { grep -qE "^$1=.+" "$ROOT/.env"; }
missing=()
for v in TELEGRAM_BOT_TOKEN TELEGRAM_ALLOWED_USER_ID BANESCO_USERNAME BANESCO_PASSWORD; do
  var_set "$v" || missing+=("$v")
done
if ! var_set ANTHROPIC_API_KEY && ! var_set GEMINI_API_KEY; then missing+=("ANTHROPIC_API_KEY o GEMINI_API_KEY"); fi
if (( ${#missing[@]} )); then echo "Faltan en .env: ${missing[*]}" >&2; exit 1; fi

# ---------- permisos de los archivos sensibles
run chmod 600 "$ROOT/.env"
[[ -f "$ROOT/contactos.json" ]] && run chmod 600 "$ROOT/contactos.json"

# ---------- navegador de Playwright
run "$ROOT/.venv/bin/playwright" install chromium

# ---------- servicio de usuario
run mkdir -p "$UNIT_DIR"
if [[ "${DRY_RUN:-0}" == 1 ]]; then
  echo "[dry-run] render deploy/pagomovil-bot.service -> $UNIT_DIR/$SERVICE (__PROJECT_DIR__=$ROOT)"
else
  sed "s|__PROJECT_DIR__|$ROOT|g" "$ROOT/deploy/pagomovil-bot.service" > "$UNIT_DIR/$SERVICE"
fi
run systemctl --user daemon-reload
run systemctl --user enable --now "$SERVICE"
# Sin "linger" los servicios de usuario se detienen al cerrar sesión
run loginctl enable-linger "$USER" || echo "Aviso: no pude activar linger; ejecuta: sudo loginctl enable-linger $USER" >&2

# ---------- ruta del banco fuera de la VPN (opcional, requiere sudo)
if (( RUTA )); then
  run sudo install -d -m 755 "$LIB"
  run sudo install -o root -g root -m 755 "$ROOT/scripts/banco_sin_vpn.sh" "$LIB/banco_sin_vpn.sh"
  run sudo install -o root -g root -m 644 "$ROOT/deploy/banco-sin-vpn.service" /etc/systemd/system/banco-sin-vpn.service
  run sudo install -o root -g root -m 644 "$ROOT/deploy/banco-sin-vpn.timer" /etc/systemd/system/banco-sin-vpn.timer
  run sudo systemctl daemon-reload
  run sudo systemctl enable --now banco-sin-vpn.timer
fi

cat <<MSG

Listo. Comandos útiles:
  systemctl --user status pagomovil-bot        # estado
  journalctl --user -u pagomovil-bot -f        # logs en vivo
  systemctl --user restart pagomovil-bot       # reiniciar (tras cambiar .env)
  scripts/install_service.sh --uninstall       # quitar
MSG
