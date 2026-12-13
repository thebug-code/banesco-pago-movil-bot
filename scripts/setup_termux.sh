#!/data/data/com.termux/files/usr/bin/bash
# Prepara el bot en Android: Termux -> Debian (proot-distro) -> venv + Playwright + Chromium.
#
# Uso (desde Termux, dentro de la carpeta del proyecto):
#   bash scripts/setup_termux.sh            # instalar / actualizar
#   bash scripts/setup_termux.sh --boot     # además, arrancar el bot al encender el teléfono (Termux:Boot)
#
# Se puede repetir sin miedo: actualiza el código en Debian y conserva data/ (sesión, caché, comprobantes).
# Después: `pagomovil start` | `pagomovil logs` | `pagomovil stop` | `pagomovil status`
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DISTRO="${PAGOMOVIL_DISTRO:-debian}"
DEST=/root/pagomovil-bot
BOOT=0

for a in "$@"; do
  case "$a" in
    --boot)    BOOT=1 ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    *) echo "Opción desconocida: $a" >&2; exit 2 ;;
  esac
done

paso() { printf '\n\033[1;32m==> %s\033[0m\n' "$*"; }
die()  { printf '\033[1;31mError:\033[0m %s\n' "$*" >&2; exit 1; }

# --- Comprobaciones ---
[[ -n "${PREFIX:-}" && -d /data/data/com.termux ]] \
  || die "ejecuta este script en Termux (no en tu PC ni dentro de Debian)."
[[ "$(uname -m)" == "aarch64" ]] \
  || die "se necesita un teléfono ARM64 (aarch64); este es $(uname -m). Playwright no tiene Chromium para él."
[[ -f "$SRC/.env" ]]            || die "falta $SRC/.env (cópialo desde tu PC o desde .env.example y rellénalo)."
[[ -f "$SRC/contactos.json" ]]  || die "falta $SRC/contactos.json (cp contactos.example.json contactos.json)."
grep -qE '^TELEGRAM_BOT_TOKEN=.+' "$SRC/.env" || die "TELEGRAM_BOT_TOKEN está vacío en .env."
if grep -qiE '^BANESCO_OTP_METHOD=(email|correo|gmail)\s*$' "$SRC/.env"; then
  TOKEN_REL="$(grep -E '^GMAIL_TOKEN_FILE=' "$SRC/.env" | tail -1 | cut -d= -f2- | tr -d '[:space:]')"
  TOKEN_REL="${TOKEN_REL:-gmail_token.json}"
  [[ -f "$SRC/$TOKEN_REL" ]] \
    || die "BANESCO_OTP_METHOD=email pero falta $SRC/$TOKEN_REL (genéralo en tu PC con scripts/auth_gmail.py)."
fi

# --- Paquetes de Termux ---
paso "Actualizando Termux e instalando proot-distro y tmux"
pkg update -y
apt-get -y -o Dpkg::Options::=--force-confnew full-upgrade
pkg install -y proot-distro tmux

# --- Debian ---
if proot-distro login "$DISTRO" -- true >/dev/null 2>&1; then
  paso "$DISTRO ya está instalado"
else
  paso "Instalando $DISTRO (descarga ~100 MB)"
  proot-distro install "$DISTRO"
fi

# --- Copiar el proyecto (sin venv de la PC, sin git, sin data/) ---
# Se manda por la entrada estándar a un `tar` que corre DENTRO de Debian: así no dependemos de
# dónde guarda proot-distro el sistema (cambió en la v5). Todos los argumentos son de una palabra
# porque proot-distro no siempre respeta las comillas al pasar el comando.
paso "Copiando el proyecto a $DISTRO:$DEST"
tar -C "$SRC" \
    --exclude=./.venv --exclude=./.git --exclude=./.pytest_cache --exclude=./.vscode \
    --exclude=./data --exclude='__pycache__' --exclude='*.tgz' \
    --transform='s,^\.,pagomovil-bot,' \
    -cf - . | proot-distro login "$DISTRO" -- tar -x -f - -C /root
proot-distro login "$DISTRO" -- test -f "$DEST/scripts/setup_debian.sh" \
  || die "no se pudo copiar el proyecto a $DISTRO."

# --- Instalación dentro de Debian ---
paso "Instalando Python, dependencias y Chromium dentro de $DISTRO (tarda varios minutos)"
proot-distro login "$DISTRO" -- bash "$DEST/scripts/setup_debian.sh"

# --- Comando `pagomovil` ---
paso "Instalando el comando 'pagomovil'"
install -m 755 "$SRC/scripts/start_termux.sh" "$PREFIX/bin/pagomovil"

if (( BOOT )); then
  paso "Configurando arranque automático (Termux:Boot)"
  mkdir -p "$HOME/.termux/boot"
  cat > "$HOME/.termux/boot/pagomovil-bot" <<EOF
#!/data/data/com.termux/files/usr/bin/sh
termux-wake-lock
"$PREFIX/bin/pagomovil" start
EOF
  chmod 700 "$HOME/.termux/boot/pagomovil-bot"
  echo "Recuerda instalar la app Termux:Boot (F-Droid) y abrirla UNA vez."
fi

cat <<EOF

$(printf '\033[1;32m')Listo.$(printf '\033[0m')
  pagomovil start    # arranca el bot en segundo plano (tmux + wake-lock)
  pagomovil logs     # ver el log en vivo (Ctrl+C para salir)
  pagomovil stop     # detenerlo

Antes de arrancar:
  - Detén el bot de tu PC (dos instancias con el mismo token se pisan).
  - Quita la optimización de batería a Termux (Ajustes > Apps > Termux > Batería > Sin restricciones).
  - Sin VPN para Termux: Banesco exige IP venezolana.
  - Ya puedes borrar el .tgz de Descargas: contiene tus credenciales.
Para cambiar el .env o actualizar el código: edítalo aquí ($SRC) y vuelve a correr este
script; luego  pagomovil restart
EOF
