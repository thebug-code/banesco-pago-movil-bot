"""Lectura automática de la Clave de Operaciones Especiales de Banesco vía Gmail API (REST).

Diseño:
* Usa `httpx` directo contra OAuth2 y Gmail REST v1 (sin `google-api-python-client`),
  manteniendo liviano el entorno tanto en PC como en Termux/Debian.
* Solo acepta correos recibidos DESPUÉS de pulsar «Pagar» (`since_ts`), ajustando cualquier
  desfase del reloj local con la cabecera `Date` de Google, y nunca reutiliza un `message.id`.
* Nunca registra tokens, secretos ni la clave extraída en los logs.
"""

from __future__ import annotations

import asyncio
import base64
import email.utils
import json
import logging
import os
import re
import time
from pathlib import Path

import httpx
from bs4 import BeautifulSoup

from .banesco_bot import BanescoError, OtpTimeout
from .config import GmailSettings

log = logging.getLogger(__name__)

GMAIL_API_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"

# Formato del correo de Banesco (Notificacion@banesco.com):
#   "Asunto: Clave de Operaciones Especiales Banesco"
#   "Tu Clave de Operaciones Especiales es: 1234567."
_OTP_PATTERNS = (
    re.compile(r"Clave\s+de\s+Operaciones\s+Especiales(?:\s+es)?\s*:?\s*(\d{4,8})\b", re.I),
    re.compile(r"Clave\s+Din[aá]mica(?:\s+es)?\s*:?\s*(\d{4,8})\b", re.I),
)
_CHARSET_RE = re.compile(r"charset=([\w-]+)", re.I)


class GmailOtpError(BanescoError):
    """Fallo de autenticación o consulta contra la API de Gmail (antes de enviar el pago)."""


def extraer_codigo_banesco(texto: str) -> str | None:
    """Extrae el código numérico de 4 a 8 dígitos del cuerpo del correo de Banesco."""
    limpio = re.sub(r"\s+", " ", texto)
    for pat in _OTP_PATTERNS:
        m = pat.search(limpio)
        if m:
            return m.group(1)
    return None


def _decode_b64url(data: str, charset: str = "utf-8") -> str:
    padded = data + "=" * (-len(data) % 4)
    raw = base64.urlsafe_b64decode(padded)
    for enc in (charset, "utf-8", "latin-1"):
        try:
            return raw.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", errors="replace")


def _part_charset(headers: list[dict]) -> str:
    for h in headers:
        if h.get("name", "").lower() == "content-type":
            m = _CHARSET_RE.search(h.get("value", ""))
            if m:
                return m.group(1)
    return "utf-8"


def extraer_texto_mensaje(msg: dict) -> str:
    """Reconstruye el texto legible de un recurso `users.messages` (`format=full`)."""
    trozos: list[str] = []

    def _walk(part: dict) -> None:
        mime = (part.get("mimeType") or "").lower()
        body_data = (part.get("body") or {}).get("data")
        charset = _part_charset(part.get("headers") or [])
        if body_data and mime == "text/plain":
            trozos.append(_decode_b64url(body_data, charset))
        elif body_data and mime == "text/html":
            html_str = _decode_b64url(body_data, charset)
            trozos.append(BeautifulSoup(html_str, "html.parser").get_text(" ", strip=True))
        for sub in part.get("parts") or []:
            _walk(sub)

    payload = msg.get("payload") or {}
    _walk(payload)
    if snippet := msg.get("snippet"):
        trozos.append(snippet)
    return "\n".join(trozos)


def _header(msg: dict, name: str) -> str:
    headers = (msg.get("payload") or {}).get("headers") or []
    target = name.lower()
    for h in headers:
        if (h.get("name") or "").lower() == target:
            return h.get("value") or ""
    return ""


def _google_server_ts(resp: httpx.Response) -> float | None:
    raw = resp.headers.get("Date")
    if not raw:
        return None
    try:
        return email.utils.parsedate_to_datetime(raw).timestamp()
    except (TypeError, ValueError):
        return None


class GmailOtpReader:
    """Consulta Gmail buscando la clave enviada por Banesco tras iniciar el pago."""

    def __init__(self, cfg: GmailSettings, *, http_transport: httpx.AsyncBaseTransport | None = None):
        self.cfg = cfg
        self._transport = http_transport
        self._access_token: str | None = None
        self._expires_at: float = 0.0
        self._used_ids: set[str] = set()

    def validar_archivo_token(self) -> dict:
        """Verifica que `gmail_token.json` exista y tenga los campos OAuth necesarios."""
        path = self.cfg.token_file
        if not path.exists():
            raise GmailOtpError(
                f"No existe {path.name}. Ejecuta `PYTHONPATH=src .venv/bin/python scripts/auth_gmail.py` "
                "para autorizar la lectura de Gmail (o cambia BANESCO_OTP_METHOD=dinamica)."
            )
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise GmailOtpError(f"Archivo de token Gmail inválido ({path.name}): {exc}") from None

        faltan = [k for k in ("refresh_token", "client_id", "client_secret") if not data.get(k)]
        if faltan:
            raise GmailOtpError(
                f"A {path.name} le faltan campos ({', '.join(faltan)}). "
                "Reautoriza con `scripts/auth_gmail.py`."
            )
        return data

    async def _get_access_token(self, client: httpx.AsyncClient) -> str:
        now = time.monotonic()
        if self._access_token and now < self._expires_at - 60:
            return self._access_token

        data = self.validar_archivo_token()
        token_uri = data.get("token_uri") or DEFAULT_TOKEN_URI
        try:
            resp = await client.post(
                token_uri,
                data={
                    "client_id": data["client_id"],
                    "client_secret": data["client_secret"],
                    "refresh_token": data["refresh_token"],
                    "grant_type": "refresh_token",
                },
            )
        except httpx.HTTPError as exc:
            raise GmailOtpError(f"No pude conectar con Google OAuth: {type(exc).__name__}") from None

        if resp.status_code != 200:
            detalle = ""
            try:
                err = resp.json().get("error", "")
                if err:
                    detalle = f" ({err})"
            except Exception:
                pass
            raise GmailOtpError(
                f"Google rechazó el token de Gmail{detalle}. "
                "Renúevalo ejecutando `PYTHONPATH=src .venv/bin/python scripts/auth_gmail.py`."
            )

        payload = resp.json()
        access_token = payload.get("access_token")
        if not access_token:
            raise GmailOtpError("Google OAuth no devolvió access_token.")

        self._access_token = access_token
        self._expires_at = now + float(payload.get("expires_in", 3600))

        # Si Google rota el refresh_token, lo persistimos con permisos 600
        new_refresh = payload.get("refresh_token")
        if new_refresh and new_refresh != data.get("refresh_token"):
            data["refresh_token"] = new_refresh
            self._guardar_token(data)

        return access_token

    def _guardar_token(self, data: dict) -> None:
        path = self.cfg.token_file
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        tmp.replace(path)

    async def _buscar_codigo_reciente(
        self, client: httpx.AsyncClient, *, since_ts: float
    ) -> str | None:
        token = await self._get_access_token(client)
        headers = {"Authorization": f"Bearer {token}"}
        query = f"from:{self.cfg.sender} newer_than:1d"

        resp = await client.get(
            f"{GMAIL_API_BASE}/messages",
            params={"q": query, "maxResults": 5},
            headers=headers,
        )
        if resp.status_code == 401:
            # Forzar refresco en el próximo ciclo
            self._access_token = None
            return None
        if resp.status_code != 200:
            raise GmailOtpError(f"Error listando correos en Gmail (HTTP {resp.status_code}).")

        # Ajustar desfase entre el reloj local y el de Google usando la cabecera Date
        local_now = time.time()
        server_now = _google_server_ts(resp)
        offset = (server_now - local_now) if server_now is not None else 0.0
        min_email_ts = (since_ts + offset) - 4.0  # 4 s de margen por resolución de 1 s en Date

        messages = resp.json().get("messages") or []
        for item in messages:
            msg_id = item.get("id")
            if not msg_id or msg_id in self._used_ids:
                continue

            m_resp = await client.get(
                f"{GMAIL_API_BASE}/messages/{msg_id}",
                params={"format": "full"},
                headers=headers,
            )
            if m_resp.status_code != 200:
                continue
            msg = m_resp.json()

            try:
                internal_ts = int(msg["internalDate"]) / 1000.0
            except (KeyError, TypeError, ValueError):
                continue

            if internal_ts < min_email_ts:
                continue

            texto = f"{_header(msg, 'Subject')}\n{extraer_texto_mensaje(msg)}"
            codigo = extraer_codigo_banesco(texto)
            if codigo:
                self._used_ids.add(msg_id)
                log.info("Clave de Operaciones Especiales extraída de Gmail (msg_id=%s).", msg_id)
                return codigo

        return None

    async def esperar_codigo(self, *, since_ts: float, timeout_s: float) -> str:
        """Espera hasta `timeout_s` a que llegue un correo nuevo de Banesco con la clave."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        intervalo = max(1.5, self.cfg.poll_interval_s)

        async with httpx.AsyncClient(timeout=15.0, transport=self._transport) as client:
            # Validar/refrescar el token de inmediato para fallar rápido si está vencido
            await self._get_access_token(client)

            while True:
                try:
                    codigo = await self._buscar_codigo_reciente(client, since_ts=since_ts)
                    if codigo:
                        return codigo
                except httpx.HTTPError as exc:
                    log.warning("Corte temporal consultando Gmail (%s); reintentando…", type(exc).__name__)

                restante = deadline - loop.time()
                if restante <= 0:
                    raise OtpTimeout("No llegó el correo con la clave de Banesco a tiempo.")
                await asyncio.sleep(min(intervalo, restante))
