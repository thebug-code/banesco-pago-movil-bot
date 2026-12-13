#!/data/data/com.termux/files/usr/bin/bash
# Controla el bot en Termux. setup_termux.sh lo instala como el comando `pagomovil`.
#
#   pagomovil start | stop | restart | status | logs | attach
#
# Corre en una sesión de tmux con wake-lock y se reinicia si falla
# (como el servicio de systemd: si falla 5 veces en 5 min, deja de reintentar).
set -euo pipefail

DISTRO="${PAGOMOVIL_DISTRO:-debian}"
SESSION=pagomovil
DIR=/root/pagomovil-bot
LOG="$HOME/pagomovil-bot.log"
SELF="$(readlink -f "$0")"


running() { tmux has-session -t "$SESSION" 2>/dev/null; }

loop() {
  local fails=() now code
  while true; do
    echo "[$(date '+%F %T')] arrancando bot" >> "$LOG"
    set +e
    proot-distro login "$DISTRO" -- bash "$DIR/scripts/run_debian.sh" 2>&1 | tee -a "$LOG"
    code=${PIPESTATUS[0]}
    set -e
    echo "[$(date '+%F %T')] el bot terminó (código $code)" >> "$LOG"
    (( code == 0 )) && break

    now=$(date +%s)
    fails+=("$now")
    local recientes=()
    for t in "${fails[@]}"; do (( now - t < 300 )) && recientes+=("$t"); done
    fails=("${recientes[@]}")
    if (( ${#fails[@]} >= 5 )); then
      echo "[$(date '+%F %T')] 5 fallos en 5 min; no reintento. Revisa el log y usa 'pagomovil start'." >> "$LOG"
      break
    fi
    sleep 10
  done
  termux-wake-unlock || true
}

case "${1:-}" in
  start)
    if running; then echo "Ya está corriendo. 'pagomovil logs' para verlo."; exit 0; fi
    touch "$LOG"; chmod 600 "$LOG"
    termux-wake-lock || true
    tmux new-session -d -s "$SESSION" "bash '$SELF' _loop"
    echo "Bot arrancado. Log: pagomovil logs"
    ;;
  stop)
    if running; then tmux kill-session -t "$SESSION"; fi
    sleep 2
    pkill -f "pagomovil.main" 2>/dev/null || true
    termux-wake-unlock || true
    echo "Bot detenido."
    ;;
  restart) "$SELF" stop; "$SELF" start ;;
  status)  if running; then echo "Corriendo."; else echo "Detenido."; fi ;;
  logs)    tail -n 50 -f "$LOG" ;;
  attach)  tmux attach -t "$SESSION" ;;   # salir sin detenerlo: Ctrl+B y luego D
  _loop)   loop ;;
  *) sed -n '2,8p' "$SELF"; exit 2 ;;
esac
