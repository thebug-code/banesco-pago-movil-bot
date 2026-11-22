import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import SecretStr

import pagomovil.main as m
from pagomovil.gemini import GeminiClient, LLMError, texto_de_respuesta
from pagomovil.voz import Transcriptor


def respuesta(texto):
    return {"candidates": [{"content": {"parts": [{"text": texto}]}}]}


def transcriptor(handler):
    g = GeminiClient(SecretStr("clave-secreta"), "gemini-test", 5)
    g._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return Transcriptor(g)


# ------------------------------------------------------------ Transcriptor
@pytest.mark.asyncio
async def test_transcribe_envia_audio_inline_y_limpia_el_texto():
    visto = {}

    def handler(request: httpx.Request) -> httpx.Response:
        visto["url"] = str(request.url)
        visto["clave_en_cabecera"] = request.headers.get("x-goog-api-key")
        visto["body"] = json.loads(request.content)
        return httpx.Response(200, json=respuesta(' «Paga 10 bolívares a Luis» '))

    texto = await transcriptor(handler).transcribir(b"AUDIO", "audio/ogg")
    assert texto == "Paga 10 bolívares a Luis"
    assert "clave-secreta" not in visto["url"] and visto["clave_en_cabecera"] == "clave-secreta"
    audio = visto["body"]["contents"][0]["parts"][1]["inlineData"]
    assert audio["mimeType"] == "audio/ogg" and base64.b64decode(audio["data"]) == b"AUDIO"


@pytest.mark.asyncio
@pytest.mark.parametrize("dicho", ["[ININTELIGIBLE]", "  ", "[ininteligible]"])
async def test_audio_sin_voz_devuelve_none(dicho):
    t = transcriptor(lambda r: httpx.Response(200, json=respuesta(dicho)))
    assert await t.transcribir(b"x") is None


@pytest.mark.asyncio
async def test_respuesta_bloqueada_sin_candidatos_devuelve_none():
    t = transcriptor(lambda r: httpx.Response(200, json={"promptFeedback": {"blockReason": "OTHER"}}))
    assert await t.transcribir(b"x") is None
    assert texto_de_respuesta({}) == ""


@pytest.mark.asyncio
async def test_error_de_gemini_se_propaga_como_llmerror():
    t = transcriptor(lambda r: httpx.Response(403, json={}))
    with pytest.raises(LLMError, match="403"):
        await t.transcribir(b"x")


# ------------------------------------------------------------ handler on_voice
def fake_update(*, voice=None, text=None):
    msg = SimpleNamespace(
        text=text, voice=voice, reply_text=AsyncMock(), delete=AsyncMock(),
        chat=SimpleNamespace(send_action=AsyncMock()),
    )
    return SimpleNamespace(message=msg)


def fake_ctx(**bot_data):
    cfg = SimpleNamespace(voice_max_seconds=60)
    return SimpleNamespace(application=SimpleNamespace(bot_data={"cfg": cfg, **bot_data}))


def fake_voice(duration=5, size=10_000):
    archivo = SimpleNamespace(download_as_bytearray=AsyncMock(return_value=bytearray(b"ogg")))
    return SimpleNamespace(duration=duration, file_size=size, mime_type="audio/ogg",
                           get_file=AsyncMock(return_value=archivo))


def respondido(update):
    return " | ".join(c.args[0] for c in update.message.reply_text.call_args_list)


@pytest.mark.asyncio
async def test_voz_mientras_se_espera_la_clave_dinamica_se_rechaza_y_se_borra():
    import asyncio

    fut = asyncio.get_running_loop().create_future()
    up, ctx = fake_update(voice=fake_voice()), fake_ctx(otp_future=fut, stt=AsyncMock())
    await m.on_voice(up, ctx)
    assert "escrita" in respondido(up)
    up.message.delete.assert_awaited()
    ctx.application.bot_data["stt"].transcribir.assert_not_called()  # el audio ni se envía a Gemini


@pytest.mark.asyncio
async def test_voz_sin_clave_de_gemini_avisa():
    up, ctx = fake_update(voice=fake_voice()), fake_ctx(stt=None)
    await m.on_voice(up, ctx)
    assert "GEMINI_API_KEY" in respondido(up)


@pytest.mark.asyncio
async def test_voz_muy_larga_se_rechaza_sin_transcribir():
    stt = AsyncMock()
    up, ctx = fake_update(voice=fake_voice(duration=300)), fake_ctx(stt=stt)
    await m.on_voice(up, ctx)
    assert "muy larga" in respondido(up)
    stt.transcribir.assert_not_called()


@pytest.mark.asyncio
async def test_voz_entendida_muestra_la_transcripcion_y_sigue_el_flujo(monkeypatch):
    stt = SimpleNamespace(transcribir=AsyncMock(return_value="paga 10 bolívares a Luis"))
    procesar = AsyncMock()
    monkeypatch.setattr(m, "_procesar_instruccion", procesar)
    up, ctx = fake_update(voice=fake_voice()), fake_ctx(stt=stt)
    await m.on_voice(up, ctx)
    assert "Entendí: «paga 10 bolívares a Luis»" in respondido(up)
    procesar.assert_awaited_once_with(up, ctx, "paga 10 bolívares a Luis")
    stt.transcribir.assert_awaited_once_with(b"ogg", "audio/ogg")


@pytest.mark.asyncio
async def test_voz_ininteligible_pide_repetir(monkeypatch):
    procesar = AsyncMock()
    monkeypatch.setattr(m, "_procesar_instruccion", procesar)
    up, ctx = fake_update(voice=fake_voice()), fake_ctx(stt=SimpleNamespace(transcribir=AsyncMock(return_value=None)))
    await m.on_voice(up, ctx)
    assert "No te entendí" in respondido(up)
    procesar.assert_not_called()


@pytest.mark.asyncio
async def test_voz_error_de_gemini_se_informa(monkeypatch):
    stt = SimpleNamespace(transcribir=AsyncMock(side_effect=LLMError("Gemini respondió 429")))
    up, ctx = fake_update(voice=fake_voice()), fake_ctx(stt=stt)
    await m.on_voice(up, ctx)
    assert "No pude transcribir" in respondido(up) and "429" in respondido(up)


# ------------------------------------------------------------ flujo de texto tras la extracción
@pytest.mark.asyncio
async def test_on_text_usa_el_interprete_y_responde_texto():
    llm = SimpleNamespace(proveedor="x", interpretar=AsyncMock(return_value=("text", "¿En qué moneda?")))
    up, ctx = fake_update(text="paga 10 a Luis"), fake_ctx(llm=llm)
    await m.on_text(up, ctx)
    assert "¿En qué moneda?" in respondido(up)


@pytest.mark.asyncio
async def test_on_text_herramienta_prepara_pago(monkeypatch):
    args = {"contacto": "Luis", "monto": 10, "moneda": "VES", "tasa": "no_aplica", "concepto": ""}
    llm = SimpleNamespace(proveedor="x", interpretar=AsyncMock(
        return_value=("tool", {"name": "preparar_pago_movil", "input": args})))
    preparar = AsyncMock()
    monkeypatch.setattr(m, "_preparar_pago", preparar)
    up, ctx = fake_update(text="paga 10 bolívares a Luis"), fake_ctx(llm=llm)
    await m.on_text(up, ctx)
    preparar.assert_awaited_once_with(up, ctx, args)
