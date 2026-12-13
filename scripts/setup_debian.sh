#!/usr/bin/env bash
# Parte "Debian" de la instalación en Android. La llama scripts/setup_termux.sh; no hace falta
# ejecutarla a mano (aunque se puede: proot-distro login debian -- bash /root/pagomovil-bot/scripts/setup_debian.sh).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
export DEBIAN_FRONTEND=noninteractive

paso() { printf '\n\033[1;34m--> %s\033[0m\n' "$*"; }

paso "Paquetes del sistema"
apt-get update
apt-get install -y python3 python3-venv python3-pip ca-certificates tzdata

# Hora de Venezuela para que los logs y los nombres de comprobantes cuadren
ln -sf /usr/share/zoneinfo/America/Caracas /etc/localtime
echo "America/Caracas" > /etc/timezone

paso "Entorno virtual y dependencias de Python"
[[ -x .venv/bin/python ]] || python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt

paso "Chromium de Playwright"
if ! .venv/bin/playwright install --with-deps chromium; then
  # Si Playwright no reconoce esta versión de Debian, el paquete chromium de Debian trae
  # todas las librerías que necesita su Chromium; luego se descarga el de Playwright.
  echo "install --with-deps falló; instalo las librerías vía el paquete 'chromium' de Debian"
  apt-get install -y chromium fonts-liberation
  .venv/bin/playwright install chromium
fi

paso "Ajustes del proyecto"
# Sin pantalla: el navegador tiene que ir oculto (start_termux.sh también lo fuerza)
if grep -q '^BANESCO_HEADLESS=' .env; then
  sed -i 's/^BANESCO_HEADLESS=.*/BANESCO_HEADLESS=true/' .env
else
  echo 'BANESCO_HEADLESS=true' >> .env
fi
mkdir -p data/state data/comprobantes
chmod 700 data
chmod 600 .env contactos.json gmail_token.json gmail_credentials.json 2>/dev/null || true
[[ -f credentials.txt ]] && chmod 600 credentials.txt

paso "Prueba: configuración"
PYTHONPATH=src .venv/bin/python -c "from pagomovil.config import get_settings; get_settings(); print('config OK')"

paso "Prueba: Chromium oculto (igual que lo lanza el bot)"
.venv/bin/python - <<'PY'
import asyncio
from playwright.async_api import async_playwright

async def main():
    async with async_playwright() as p:
        b = await p.chromium.launch(headless=True, channel="chromium",
                                    args=["--disable-blink-features=AutomationControlled"])
        page = await b.new_page()
        await page.set_content("<title>chromium OK</title>")
        print(await page.title(), "-", b.version)
        await b.close()

asyncio.run(main())
PY
