# banesco-pago-movil-bot

Asistente **personal** que hace Pago Móvil en BanescoOnline (Venezuela) a partir de una instrucción
en Telegram, con confirmación humana en cada pago.

> ⚠️ Proyecto de uso personal, sin relación con Banesco. Automatiza tu **propia** cuenta bajo tu
> responsabilidad: revisa los términos de tu banco, empieza con montos mínimos y no lo expongas a terceros.

## Cómo funciona

1. Escribes al bot: *«Haz un pago móvil a Luis de 30 dólares a tasa BCV»* o *«paga 10 bolívares a Luis»*.
2. Un LLM (Claude o Gemini) solo **interpreta el texto** y devuelve `{contacto, monto, moneda}`.
3. El contacto se busca en `contactos.json`, luego en tus **Pagos Frecuentes** de Banesco; la tasa sale de bcv.org.ve.
4. El bot te muestra el resumen (beneficiario, cédula, banco, tasa, USD y total en Bs) y un botón **Confirmar Pago**.
5. Al confirmar, Playwright inicia sesión, llena (o selecciona de frecuentes) el formulario y se detiene en la
   **clave dinámica**: el bot te la pide por Telegram, la escribe y borra tu mensaje.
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

`/tasa` tasa BCV · `/sincronizar` actualizar Pagos Frecuentes · `/cancelar` abortar la espera de la clave.

## Notas

- **VPN:** Banesco bloquea pagos desde IP no local. `scripts/banco_sin_vpn.sh` enruta solo el tráfico
  del banco fuera de la VPN (Linux, requiere `sudo`).
- **Selectores:** `scripts/recon_banesco.py` vuelca la estructura de cada pantalla (sin valores de campos)
  para adaptar el bot si el banco cambia su web. Sus salidas incluyen datos de cuenta: no las compartas.
- **Pruebas:** `pytest` (las de UI usan una maqueta local; no tocan el banco).

## Estructura

```
src/pagomovil/  config · models · bcv_scraper · contacts · banesco_bot · llm · main
scripts/        recon_banesco.py · banco_sin_vpn.sh
tests/
```
