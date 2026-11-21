"""Obtiene la tasa oficial USD→VES publicada en https://www.bcv.org.ve.

Puntos de robustez:
* El sitio del BCV suele servir una cadena de certificados incompleta/caducada.
  Se intenta primero con verificación SSL normal; si falla y está permitido
  (`BCV_ALLOW_INSECURE_FALLBACK`), se reintenta sin verificar. Es aceptable porque
  solo se lee un dato público y se valida su rango; nunca se envían credenciales.
* Reintentos con backoff ante errores de red.
* Se parsea con BeautifulSoup (contenedor `#dolar`) y respaldo por regex.
* Se usa `Decimal` (nunca float) para dinero.
* Caché diaria en disco como último recurso si el BCV está caído.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import httpx
from bs4 import BeautifulSoup

from .config import BCVSettings, load_bcv_settings

log = logging.getLogger(__name__)

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
    ),
    "Accept-Language": "es-VE,es;q=0.9",
}
_MAX_ATTEMPTS = 3
# Número venezolano: "36,12345678" o "1.234,5678"
_NUM_RE = re.compile(r"\d{1,3}(?:\.\d{3})*,\d+|\d+,\d+|\d+\.\d+")


class BCVError(Exception):
    """No se pudo obtener una tasa válida del BCV."""


@dataclass(frozen=True, slots=True)
class BCVRate:
    usd: Decimal  # Bs por 1 USD
    fetched_on: date
    source: str  # "bcv" | "bcv-insecure-ssl" | "cache"


# ---------------------------------------------------------------- parsing
def parse_ve_number(text: str) -> Decimal:
    """'1.234,5678' → Decimal('1234.5678'); '36,1234' → Decimal('36.1234')."""
    text = text.strip()
    if "," in text:
        text = text.replace(".", "").replace(",", ".")
    try:
        return Decimal(text)
    except InvalidOperation as exc:
        raise BCVError(f"Número no interpretable: {text!r}") from exc


def extract_usd_rate(html: str) -> Decimal:
    """Extrae la tasa del dólar desde el HTML de la portada del BCV."""
    soup = BeautifulSoup(html, "html.parser")

    # Estructura habitual: <div id="dolar"> … <strong> 36,12345678 </strong> </div>
    node = soup.select_one("#dolar strong") or soup.select_one("#dolar")
    if node is not None:
        if m := _NUM_RE.search(node.get_text(" ", strip=True)):
            return parse_ve_number(m.group())

    # Respaldo: primer número tras "USD" en cualquier parte de la página
    if m := re.search(r"USD\D{0,200}?(" + _NUM_RE.pattern + ")", soup.get_text(" ", strip=True)):
        return parse_ve_number(m.group(1))

    raise BCVError("No se encontró la tasa USD en el HTML (¿cambió el diseño del BCV?)")


# ---------------------------------------------------------------- red
async def _get(url: str, *, verify: bool, timeout: float) -> str:
    async with httpx.AsyncClient(
        verify=verify, headers=_HEADERS, timeout=timeout, follow_redirects=True
    ) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        return resp.text


def _is_ssl_error(exc: Exception) -> bool:
    msg = str(exc).upper()
    return isinstance(exc, httpx.ConnectError) and ("CERTIFICATE" in msg or "SSL" in msg)


async def _download(cfg: BCVSettings) -> tuple[str, str]:
    """Devuelve (html, source). Lanza BCVError si agota los intentos."""
    last_exc: Exception | None = None
    verify = True
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        try:
            html = await _get(cfg.url, verify=verify, timeout=cfg.timeout_s)
            return html, ("bcv" if verify else "bcv-insecure-ssl")
        except (httpx.HTTPError, OSError) as exc:
            last_exc = exc
            if verify and cfg.allow_insecure_fallback and _is_ssl_error(exc):
                log.warning("Fallo SSL con el BCV (%s); reintentando sin verificar.", exc)
                verify = False
                continue  # reintento inmediato, no cuenta como espera
            log.warning("Intento %d/%d falló: %s", attempt, _MAX_ATTEMPTS, exc)
            await asyncio.sleep(2 ** (attempt - 1))
    raise BCVError(f"No se pudo contactar al BCV: {last_exc}") from last_exc


# ---------------------------------------------------------------- caché
def _save_cache(cfg: BCVSettings, rate: Decimal) -> None:
    try:
        cfg.cache_file.parent.mkdir(parents=True, exist_ok=True)
        cfg.cache_file.write_text(
            json.dumps({"date": date.today().isoformat(), "usd": str(rate)}), encoding="utf-8"
        )
    except OSError as exc:
        log.warning("No se pudo guardar la caché de la tasa: %s", exc)


def _load_cache(cfg: BCVSettings) -> BCVRate | None:
    try:
        data = json.loads(cfg.cache_file.read_text(encoding="utf-8"))
        cached_on = datetime.strptime(data["date"], "%Y-%m-%d").date()
        if cached_on == date.today():  # solo se acepta caché del mismo día
            return BCVRate(Decimal(data["usd"]), cached_on, "cache")
    except (OSError, ValueError, KeyError, InvalidOperation):
        pass
    return None


# ---------------------------------------------------------------- API pública
async def get_bcv_rate(cfg: BCVSettings | None = None) -> BCVRate:
    """Tasa oficial USD→VES. Lanza BCVError si no hay forma de obtener una válida."""
    cfg = cfg or load_bcv_settings()
    try:
        html, source = await _download(cfg)
        rate = extract_usd_rate(html)
        if not (cfg.rate_min <= rate <= cfg.rate_max):
            raise BCVError(f"Tasa fuera de rango ({rate}); descartada por seguridad.")
        _save_cache(cfg, rate)
        return BCVRate(rate, date.today(), source)
    except BCVError as exc:
        if cached := _load_cache(cfg):
            log.warning("BCV no disponible (%s); usando tasa en caché de hoy.", exc)
            return cached
        raise


def usd_to_ves(amount_usd: Decimal, rate: Decimal) -> Decimal:
    """Convierte USD→VES con redondeo bancario-friendly a 2 decimales (half-up)."""
    return (amount_usd * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


if __name__ == "__main__":  # prueba rápida: python -m pagomovil.bcv_scraper
    logging.basicConfig(level=logging.INFO)
    r = asyncio.run(get_bcv_rate())
    print(f"Tasa BCV: {r.usd} Bs/USD ({r.source}, {r.fetched_on})")
    print(f"30 USD = {usd_to_ves(Decimal('30'), r.usd)} Bs")
