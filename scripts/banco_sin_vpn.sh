#!/usr/bin/env bash
# Hace que el tráfico hacia BanescoOnline salga por tu conexión real (fuera de la VPN).
#
# Cómo funciona: añade una ruta de host (/32) hacia la IP del banco por el router/interfaz
# físicos. Una ruta /32 es más específica que las rutas 0.0.0.0/1 y 128.0.0.0/1 de la VPN,
# así que gana. El resto del tráfico (Telegram, Gemini, navegación) sigue por la VPN.
#
# Uso:
#   sudo scripts/banco_sin_vpn.sh on       # activar (antes de un pago)
#   sudo scripts/banco_sin_vpn.sh off      # quitar las rutas
#   scripts/banco_sin_vpn.sh status        # ver por dónde sale el tráfico (no requiere sudo)
#   DRY_RUN=1 scripts/banco_sin_vpn.sh on  # solo muestra lo que haría
#
# Las rutas se pierden al reiniciar o al caer la interfaz de red; basta volver a ejecutar "on".
set -euo pipefail

HOSTS=(www.banesconline.com banesconline.com)
accion="${1:-status}"

# Puerta de enlace física: la ruta por defecto que NO es de una VPN
linea=$(ip -4 route show default | grep -vE 'dev (tun|tap|wg|proton|ppp|ipv6leak)' | head -1 || true)
[[ -n "$linea" ]] || { echo "No encontré la ruta por defecto física." >&2; exit 1; }
gw=$(awk '{for(i=1;i<=NF;i++) if($i=="via") print $(i+1)}' <<<"$linea")
dev=$(awk '{for(i=1;i<=NF;i++) if($i=="dev") print $(i+1)}' <<<"$linea")

# IPs del banco, resueltas ahora (con el DNS del sistema y, si hay dig, también con el del router)
mapfile -t ips < <(
  { for h in "${HOSTS[@]}"; do getent ahostsv4 "$h" | awk '{print $1}'; done
    if command -v dig >/dev/null; then
      for h in "${HOSTS[@]}"; do dig +short +time=3 +tries=1 "@$gw" "$h" A | grep -E '^[0-9.]+$'; done
    fi; } | sort -u)
[[ ${#ips[@]} -gt 0 ]] || { echo "No pude resolver las IP del banco." >&2; exit 1; }

run() { if [[ "${DRY_RUN:-0}" == 1 ]]; then echo "[dry-run] $*"; else "$@"; fi; }
need_root() { [[ "${DRY_RUN:-0}" == 1 || $EUID -eq 0 ]] || { echo "Ejecuta con sudo." >&2; exit 1; }; }

case "$accion" in
  on)
    need_root
    for ip in "${ips[@]}"; do run ip route replace "$ip/32" via "$gw" dev "$dev"; done
    echo "OK: ${ips[*]} sale por $dev ($gw), fuera de la VPN."
    ;;
  off)
    need_root
    for ip in "${ips[@]}"; do run ip route del "$ip/32" via "$gw" dev "$dev" 2>/dev/null || true; done
    echo "Rutas del banco eliminadas: vuelve a salir por la VPN."
    ;;
  status)
    for ip in "${ips[@]}"; do ip route get "$ip" | head -1; done
    ;;
  *) echo "Uso: $0 {on|off|status}" >&2; exit 2 ;;
esac
