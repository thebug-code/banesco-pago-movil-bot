from __future__ import annotations

import asyncio
import base64
import email.utils
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

import pagomovil.main as m
from pagomovil.banesco_bot import OtpTimeout
from pagomovil.config import GmailSettings, _otp_method
from pagomovil.gmail_otp import (
    GmailOtpError,
    GmailOtpReader,
    extraer_codigo_banesco,
    extraer_texto_mensaje,
)

BANESCO_HTML = (
    "<div>Hola, JUAN CARLOS PEREZ<br><br>"
    "Tu Clave de Operaciones Especiales es: 7654321.<br><br>"
    "Si no has realizado esta operación, comunícate con el Centro de Operaciones "
    'de Seguridad Banesco por el <a href="tel:+582125011029">+582125011029</a>.</div>'
)


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _gmail_msg(msg_id: str, internal_ts_s: float, html_body: str, *, charset: str = "utf-8") -> dict:
    return {
        "id": msg_id,
        "internalDate": str(int(internal_ts_s * 1000)),
        "snippet": "Hola...",
        "payload": {
            "mimeType": "multipart/alternative",
            "headers": [
                {"name": "From", "value": "Notificacion@banesco.com"},
                {"name": "Subject", "value": "Clave de Operaciones Especiales Banesco"},
            ],
            "parts": [
                {
                    "mimeType": "text/html",
                    "headers": [{"name": "Content-Type", "value": f"text/html; charset={charset}"}],
                    "body": {"data": _b64url(html_body.encode(charset))},
                }
            ],
        },
    }


def _write_token(path) -> None:
    path.write_text(
        json.dumps(
            {
                "refresh_token": "r-tok",
                "client_id": "cid",
                "client_secret": "csec",
                "token_uri": "https://oauth2.googleapis.com/token",
            }
        ),
        encoding="utf-8",
    )


def test_extrae_codigo_real_de_banesco_e_ignora_telefono():
    msg = _gmail_msg("m1", 1_700_000_000, BANESCO_HTML, charset="iso-8859-1")
    texto = extraer_texto_mensaje(msg)
    assert extraer_codigo_banesco(texto) == "7654321"


def test_flag_otp_method_acepta_valores_validos_y_rechaza_otros(monkeypatch):
    monkeypatch.setenv("BANESCO_OTP_METHOD", "email")
    assert _otp_method("BANESCO_OTP_METHOD") == "email"
    monkeypatch.setenv("BANESCO_OTP_METHOD", "dinamica")
    assert _otp_method("BANESCO_OTP_METHOD") == "dinamica"
    monkeypatch.setenv("BANESCO_OTP_METHOD", "invalido")
    with pytest.raises(RuntimeError, match="BANESCO_OTP_METHOD"):
        _otp_method("BANESCO_OTP_METHOD")


@pytest.mark.asyncio
async def test_esperar_codigo_ignora_correo_viejo_y_compensa_reloj_desfasado(tmp_path):
    token_file = tmp_path / "gmail_token.json"
    _write_token(token_file)

    # Simulamos que el reloj de Google está en T=1_000_000, pero el reloj local va +120 s adelantado.
    google_now = 1_000_000.0
    date_hdr = email.utils.format_datetime(datetime.fromtimestamp(google_now, tz=timezone.utc), usegmt=True)
    viejo = _gmail_msg("viejo", google_now - 60, BANESCO_HTML.replace("7654321", "1111111"))
    nuevo = _gmail_msg("nuevo", google_now + 1, BANESCO_HTML)
    llamadas_lista = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal llamadas_lista
        url = str(req.url)
        if "oauth2.googleapis.com/token" in url:
            return httpx.Response(200, json={"access_token": "acc-123", "expires_in": 3600})
        if url.endswith("/messages") or "/messages?" in url:
            llamadas_lista += 1
            # Primera consulta: solo está el correo viejo; segunda: ya llegó el nuevo
            items = [{"id": "viejo"}] if llamadas_lista == 1 else [{"id": "nuevo"}, {"id": "viejo"}]
            return httpx.Response(200, headers={"Date": date_hdr}, json={"messages": items})
        if "/messages/viejo" in url:
            return httpx.Response(200, json=viejo)
        if "/messages/nuevo" in url:
            return httpx.Response(200, json=nuevo)
        return httpx.Response(404)

    cfg = GmailSettings(token_file=token_file, poll_interval_s=0.05)
    reader = GmailOtpReader(cfg, http_transport=httpx.MockTransport(handler))

    import time as time_mod
    since_local = time_mod.time()  # muy distinto de google_now (1_000_000), prueba compensación Date
    codigo = await reader.esperar_codigo(since_ts=since_local, timeout_s=3.0)
    assert codigo == "7654321"
    assert llamadas_lista >= 2

    # El mismo message.id ("nuevo") nunca debe reutilizarse en un segundo pago
    with pytest.raises(OtpTimeout):
        await reader.esperar_codigo(since_ts=since_local, timeout_s=0.1)


@pytest.mark.asyncio
async def test_token_vencido_falla_rapido_con_error_claro(tmp_path):
    token_file = tmp_path / "gmail_token.json"
    _write_token(token_file)

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "invalid_grant"})

    reader = GmailOtpReader(
        GmailSettings(token_file=token_file),
        http_transport=httpx.MockTransport(handler),
    )
    with pytest.raises(GmailOtpError, match="invalid_grant"):
        await reader.esperar_codigo(since_ts=100.0, timeout_s=2.0)


@pytest.mark.asyncio
async def test_cmd_cancelar_aborta_espera_de_correo():
    async def espera_larga():
        await asyncio.sleep(30)

    task = asyncio.create_task(espera_larga())
    await asyncio.sleep(0)
    msg = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(message=msg)
    ctx = SimpleNamespace(application=SimpleNamespace(bot_data={"otp_future": None, "otp_task": task}))

    await m.cmd_cancelar(update, ctx)
    await asyncio.sleep(0)
    assert task.cancelled()
    msg.reply_text.assert_awaited_once_with("Cancelado.")
