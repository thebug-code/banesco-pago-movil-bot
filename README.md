# banesco-pago-movil-bot

Asistente **personal** que hace Pago Móvil en BanescoOnline (Venezuela) a partir de una instrucción
en Telegram, con confirmación humana en cada pago.

> ⚠️ Proyecto de uso personal, sin relación con Banesco. Automatiza tu **propia** cuenta bajo tu
> responsabilidad: revisa los términos de tu banco, empieza con montos mínimos y no lo expongas a terceros.

## Cómo funciona

1. Escribes, **dices por voz** o **mandas una foto/captura** al bot:
   - Contacto guardado: *«Haz un pago móvil a Luis de 30 dólares a tasa BCV»* o *«paga 10 bolívares a Luis»*.
   - Datos directos: *«Paga 15$ a 0414-1234567 25.123.456 Mercantil»* (si la cédula no trae letra, asume `V`; admite `V/E/J/G/R`).
   - Foto o captura en cualquier formato (cartel de comercio, WhatsApp, factura): con el monto en la foto, en el pie de foto o en un mensaje siguiente.
   - Agregar persona: *«Agrega a María: 0412-1234567, V25123456, Banesco»* o con el botón **💾 Guardar contacto**.
2. Un LLM (OpenRouter —con modelo independiente para texto e imagen—, Claude o Gemini) interpreta la instrucción o extrae los datos; cédula, teléfono y banco se validan localmente contra el catálogo oficial de BanescoOnline.
3. El contacto se busca en `contactos.json`, luego en tus **Pagos Frecuentes** de Banesco; la tasa sale de bcv.org.ve.
4. El bot te muestra el resumen (beneficiario, cédula, banco, tasa, USD y total en Bs) y un botón **Confirmar Pago**.
5. Al confirmar, Playwright inicia sesión, llena (o selecciona de frecuentes) el formulario y obtiene la clave:
   - **`BANESCO_OTP_METHOD=dinamica`** *(por defecto)*: el bot te pide la Clave Dinámica por Telegram, la escribe y borra tu mensaje.
   - **`BANESCO_OTP_METHOD=email`**: el bot espera el correo de Banesco (*Clave de Operaciones Especiales*) vía Gmail API y completa el pago sin intervención extra (si no llega a tiempo, aborta).
6. Te envía el comprobante (captura del recibo).

## Seguridad

- Las credenciales del banco solo las lee `banesco_bot.py`; **nunca** llegan al LLM, que solo ve tu frase.
- El bot ignora a cualquier usuario distinto de `TELEGRAM_ALLOWED_USER_ID`.
- Cada confirmación es de un solo uso y caduca a los 5 min; hay tope por pago (`MAX_USD_PER_PAYMENT`, `MAX_VES_PER_PAYMENT`).
- Antes de pagar se compara lo que muestra el banco (cédula, teléfono, monto) con lo confirmado.
- `.env`, `contactos.json`, `credentials.txt` y `data/` están en `.gitignore`. **No los subas.**

## Instalación

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium
cp .env.example .env              # rellénalo (ver comentarios dentro)
cp contactos.example.json contactos.json
PYTHONPATH=src python -m pagomovil.main
```

Necesitas: token de bot de Telegram (@BotFather), tu ID de usuario (@userinfobot) y una clave de
Anthropic **o** de Gemini (AI Studio, plan gratuito). Con `BANESCO_HEADLESS=true` el navegador no se muestra.

## Comandos del bot

`/tasa` tasa BCV · `/contactos` contactos guardados · `/sincronizar` actualizar Pagos Frecuentes · `/cancelar` abortar espera actual.

## Notas de voz

Manda una nota de voz de Telegram (máx. `VOICE_MAX_SECONDS`, 60 s por defecto). El bot la transcribe con
Gemini, te muestra **«🎙 Entendí: …»** para que detectes cualquier error y sigue el flujo normal con
el resumen y el botón de confirmación.

- Requiere `GEMINI_API_KEY`, aunque el intérprete sea Claude (Anthropic no transcribe audio).
- **Privacidad:** el audio viaja a Google para transcribirse (en memoria; no se guarda en disco). Con el plan
  gratuito, Google puede usar el contenido para mejorar sus productos. Si prefieres no enviar tu voz, usa texto.
- **La clave dinámica solo se acepta escrita:** si mandas una nota de voz mientras el bot la espera, la
  rechaza y la borra del chat.

## Clave por correo automático (Gmail)

Si configuraste Banesco para enviarte la **Clave de Operaciones Especiales** por correo (`Notificacion@banesco.com`):

1. Coloca tu archivo OAuth de Google Cloud (`Desktop app`) en `gmail_credentials.json` y autoriza una vez en tu PC:
   ```bash
   PYTHONPATH=src .venv/bin/python scripts/auth_gmail.py
   ```
   *(Consejo: en Google Cloud Console → **OAuth consent screen**, pasa la app de "Testing" a **"In production"** para que el `refresh_token` no caduque a los 7 días).*
2. Activa el modo correo en `.env`:
   ```env
   BANESCO_OTP_METHOD=email
   ```
3. Si despliegas en Termux, empaqueta el proyecto después de generar `gmail_token.json`: el archivo viajará incluido con permisos `600`.

## Despliegue en casa (24/7 con systemd)

Pensado para un equipo siempre encendido en tu casa (PC, mini PC, Raspberry Pi): así el bot sale al banco
con tu IP venezolana, sin túneles, y las credenciales no salen de tu red. *No lo despliegues en un VPS
extranjero (Oracle, AWS…): Banesco bloquea pagos desde IP no local.*

```bash
scripts/install_service.sh                 # servicio de usuario: arranca con el equipo y se reinicia si falla
scripts/install_service.sh --ruta-banco    # + mantiene la ruta del banco fuera de la VPN (pide sudo)
journalctl --user -u pagomovil-bot -f      # logs
systemctl --user restart pagomovil-bot     # tras cambiar .env
scripts/install_service.sh --uninstall     # quitarlo
```

- El servicio fuerza `BANESCO_HEADLESS=true` (no hay pantalla) y crea los archivos con permisos `600`.
- Detén cualquier instancia manual antes: dos bots con el mismo token se pisan en Telegram.
- `--ruta-banco` solo hace falta si el equipo usa una VPN; instala una copia del script propiedad de root
  y reaplica la ruta cada minuto, para que sobreviva a las reconexiones.
- El equipo debe tener la hora correcta y la sesión de usuario con `linger` (el instalador lo activa).

## Despliegue en un teléfono Android (Termux)

Playwright no corre nativo en Android, así que el bot va dentro de Debian con `proot-distro`.
Requisitos: teléfono ARM64, ~3 GB libres, 4 GB de RAM recomendados, Termux **de F-Droid** (no Play Store).

```bash
# En la PC: empaquetar (incluye .env y contactos.json; pásalo por cable, no por chat/nube)
cd .. && tar czf ~/pagomovil-bot.tgz --exclude=pagomovil-bot/{.venv,.git,.pytest_cache,.vscode,data} \
    --exclude=__pycache__ pagomovil-bot

# En Termux (con el .tgz copiado a Descargas)
termux-setup-storage
tar xzf ~/storage/downloads/pagomovil-bot.tgz -C ~ && rm ~/storage/downloads/pagomovil-bot.tgz
cd ~/pagomovil-bot && bash scripts/setup_termux.sh          # --boot para arrancar al encender (Termux:Boot)
pagomovil start | logs | stop | restart | status
```

- Quita la optimización de batería a Termux y no uses VPN para él (Banesco exige IP venezolana).
- `install_service.sh` y `banco_sin_vpn.sh` no aplican en Android (no hay systemd ni root).

## Notas

- **VPN:** Banesco bloquea pagos desde IP no local. `scripts/banco_sin_vpn.sh` enruta solo el tráfico
  del banco fuera de la VPN (Linux, requiere `sudo`).
- **Selectores:** `scripts/recon_banesco.py` vuelca la estructura de cada pantalla (sin valores de campos)
  para adaptar el bot si el banco cambia su web. Sus salidas incluyen datos de cuenta: no las compartas.
- **Pruebas:** `pytest` (las de UI usan una maqueta local; no tocan el banco).

## Estructura

```
src/pagomovil/  config · models · bcv_scraper · contacts · banesco_bot · gemini · gmail_otp · llm · voz · main
scripts/        recon_banesco.py · auth_gmail.py · banco_sin_vpn.sh · install_service.sh · setup_termux.sh
deploy/         unidades de systemd
tests/
```

## Legal

- [Política de Privacidad](https://github.com/thebug-code/banesco-pago-movil-bot/blob/main/PRIVACY.md) (`PRIVACY.md`)
- [Condiciones del Servicio](https://github.com/thebug-code/banesco-pago-movil-bot/blob/main/TERMS.md) (`TERMS.md`)

