from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import SecretStr

import pagomovil.main as m
from pagomovil.bancos import (
    BANCOS_POR_CODIGO,
    construir_contacto,
    normalizar_cedula,
    normalizar_telefono,
    resolver_banco,
)
from pagomovil.bcv_scraper import BCVRate
from pagomovil.contacts import load_contacts, save_contact
from pagomovil.escaner import EscanerImagen, parsear_monto_seguimiento, validar_extraccion
from pagomovil.llm import Interprete, gemini_tools
from pagomovil.openrouter import OpenRouterClient


# ------------------------------------------------------------ bancos y validadores
@pytest.mark.parametrize(
    "entrada, esperado",
    [
        ("25.123.456", "V25123456"),  # sin letra → asume V
        ("12345678", "V12345678"),
        ("v-12.345.678", "V12345678"),
        ("J-40123456-7", "J401234567"),
        ("RIF: J401234567", "J401234567"),
        ("C.I. 16.500.123", "V16500123"),
        ("E-82345678", "E82345678"),
    ],
)
def test_normalizar_cedula(entrada, esperado):
    assert normalizar_cedula(entrada) == esperado


@pytest.mark.parametrize("mala", ["", "123", "X12345678", "V123456789012"])
def test_normalizar_cedula_invalida(mala):
    with pytest.raises(ValueError):
        normalizar_cedula(mala)


@pytest.mark.parametrize(
    "entrada, esperado",
    [
        ("0414-123-4567", "04141234567"),
        ("+58 412 987 6543", "04129876543"),
        ("584241112233", "04241112233"),
        ("416-7778899", "04167778899"),
        ("04221234567", "04221234567"),
    ],
)
def test_normalizar_telefono(entrada, esperado):
    assert normalizar_telefono(entrada) == esperado


@pytest.mark.parametrize("malo", ["", "02121234567", "0414123", "04991234567"])
def test_normalizar_telefono_invalido(malo):
    with pytest.raises(ValueError):
        normalizar_telefono(malo)


@pytest.mark.parametrize(
    "entrada, codigo",
    [
        ("Banesco", "0134"),
        ("0134", "0134"),
        ("BDV", "0102"),
        ("Banco de Venezuela", "0102"),
        ("0102 - Banco de Venezuela", "0102"),
        ("Mercantil", "0105"),
        ("BBVA Provincial", "0108"),
        ("BNC", "0191"),
        ("BFC", "0151"),
        ("Bancamiga", "0172"),
        ("Bicentenario", "0007"),
        ("0175", "0007"),
        ("Banco Digital de los Trabajadores", "0007"),
        ("R4", "0169"),
        ("N58", "0178"),
    ],
)
def test_resolver_banco(entrada, codigo):
    cod, nom = resolver_banco(entrada)
    assert cod == codigo and nom == BANCOS_POR_CODIGO[codigo]


def test_resolver_banco_desconocido_falla():
    with pytest.raises(ValueError, match="no reconocido"):
        resolver_banco("Banco Inventado XYZ")


def test_construir_contacto_reporta_todos_los_faltantes():
    with pytest.raises(ValueError) as exc:
        construir_contacto(cedula="", telefono="123", banco="")
    msg = str(exc.value)
    assert "cédula" in msg and "teléfono" in msg and "banco" in msg


def test_save_contact_atomico_y_sin_duplicados(tmp_path):
    path = tmp_path / "contactos.json"
    c1 = construir_contacto(cedula="25123456", telefono="0414-1112233", banco="Mercantil", nombre="María")
    agregado, guardado = save_contact(path, c1)
    assert agregado is True and guardado.cedula == "V25123456" and guardado.banco_codigo == "0105"
    assert (path.stat().st_mode & 0o777) == 0o600

    # Mismo dato con otro nombre no se duplica
    c2 = construir_contacto(cedula="V25123456", telefono="04141112233", banco="0105", nombre="María 2")
    agregado2, existente = save_contact(path, c2)
    assert agregado2 is False and existente.nombre == "María"
    assert len(load_contacts(path)) == 1


# ------------------------------------------------------------ OpenRouter (dos modelos)
@pytest.mark.asyncio
async def test_openrouter_usa_modelos_separados_para_texto_y_vision():
    vistos: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers.get("authorization") == "Bearer sk-or-test"
        body = json.loads(req.content)
        vistos.append(body)
        if body["model"] == "modelo/texto":
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "tool_calls": [
                                    {
                                        "function": {
                                            "name": "preparar_pago_directo",
                                            "arguments": json.dumps(
                                                {
                                                    "cedula": "25123456",
                                                    "telefono": "04141234567",
                                                    "banco": "BDV",
                                                    "nombre": "",
                                                    "monto": 15,
                                                    "moneda": "USD",
                                                    "tasa": "bcv",
                                                    "concepto": "",
                                                    "guardar_contacto": False,
                                                }
                                            ),
                                        }
                                    }
                                ]
                            }
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": '```json\n{"intencion":"pagar","nombre":"Panadería Sol",'
                            '"cedula":"J-40123456-7","telefono":"+58 412-5556677","banco":"Bancamiga",'
                            '"monto":12.5,"moneda":"USD","tasa":"bcv","concepto":"pan","guardar_contacto":false}\n```'
                        }
                    }
                ]
            },
        )

    client = OpenRouterClient(
        SecretStr("sk-or-test"),
        text_model="modelo/texto",
        vision_model="modelo/vision-pro",
        http_transport=httpx.MockTransport(handler),
    )
    cfg = SimpleNamespace(
        openrouter_api_key=SecretStr("sk-or-test"),
        openrouter_model="modelo/texto",
        openrouter_vision_model="modelo/vision-pro",
        openrouter_timeout_s=30.0,
        anthropic_api_key=None,
        gemini_api_key=None,
    )

    it = Interprete(cfg, openrouter=client)
    assert it.proveedor == "openrouter"
    kind, tool = await it.interpretar("paga 15$ a 04141234567 25123456 BDV")
    assert kind == "tool" and tool["name"] == "preparar_pago_directo"

    esc = EscanerImagen(cfg, openrouter=client)
    assert esc.proveedor == "openrouter" and esc.modelo == "modelo/vision-pro"
    res = await esc.escanear(b"FAKEPNG", "image/png", caption="paga 12.5 dolares")
    assert res.contacto.cedula == "J401234567"
    assert res.contacto.telefono == "04125556677"
    assert res.contacto.banco_codigo == "0172"
    assert res.monto == Decimal("12.50") and res.moneda == "USD" and res.tasa == "bcv"

    assert [b["model"] for b in vistos] == ["modelo/texto", "modelo/vision-pro"]
    img_part = vistos[1]["messages"][1]["content"][1]["image_url"]["url"]
    assert img_part.startswith("data:image/png;base64,")


def test_gemini_tools_soporta_array_alias():
    decls = gemini_tools()[0]["functionDeclarations"]
    agregar = next(d for d in decls if d["name"] == "agregar_contacto")
    alias_schema = agregar["parameters"]["properties"]["alias"]
    assert alias_schema == {"type": "ARRAY", "items": {"type": "STRING"}, "description": alias_schema["description"]}


def test_parsear_monto_seguimiento():
    assert parsear_monto_seguimiento("15 dolares") == (Decimal("15.00"), "USD", "bcv", "")
    assert parsear_monto_seguimiento("paga 10 dolares a tasa bcv") == (Decimal("10.00"), "USD", "bcv", "")
    assert parsear_monto_seguimiento("250,50 bs almuerzo") == (Decimal("250.50"), "VES", "no_aplica", "almuerzo")
    assert parsear_monto_seguimiento("son $10.5") == (Decimal("10.50"), "USD", "bcv", "")
    assert parsear_monto_seguimiento("paga 10 bs a Luis") is None


def test_validar_extraccion_rechaza_imagen_sin_datos():
    with pytest.raises(ValueError, match="cédula"):
        validar_extraccion({"cedula": "", "telefono": "04141234567", "banco": "Banesco"})


# ------------------------------------------------------------ flujos Telegram
def _fake_update(*, text=None, photo=None, document=None, caption=None):
    msg = SimpleNamespace(
        text=text,
        photo=photo,
        document=document,
        caption=caption,
        reply_text=AsyncMock(),
        delete=AsyncMock(),
        chat=SimpleNamespace(send_action=AsyncMock()),
    )
    return SimpleNamespace(message=msg)


def _fake_photo(data=b"IMG", size=1024):
    archivo = SimpleNamespace(download_as_bytearray=AsyncMock(return_value=bytearray(data)))
    return [SimpleNamespace(file_size=size, get_file=AsyncMock(return_value=archivo))]


@pytest.mark.asyncio
async def test_on_photo_sin_monto_y_seguimiento_usd_convierte_bcv(tmp_path, monkeypatch):
    cfg = SimpleNamespace(
        contacts_file=tmp_path / "contactos.json",
        max_usd_per_payment=Decimal("200"),
        max_ves_per_payment=Decimal("20000"),
        bcv=SimpleNamespace(),
    )
    res_esc = validar_extraccion(
        {
            "intencion": "pagar",
            "nombre": "Bodega Central",
            "cedula": "25123456",
            "telefono": "0414-7654321",
            "banco": "Mercantil",
            "monto": None,
            "moneda": None,
        }
    )
    escaner = SimpleNamespace(proveedor="openrouter", escanear=AsyncMock(return_value=res_esc))
    app = SimpleNamespace(bot_data={"cfg": cfg, "escaner": escaner})
    ctx = SimpleNamespace(application=app)

    # 1) Foto sin monto → guarda borrador y pide monto
    up1 = _fake_update(photo=_fake_photo())
    await m.on_photo(up1, ctx)
    assert app.bot_data["borrador_contacto"] is not None
    assert "V25123456" in up1.message.reply_text.call_args.args[0]

    # 2) Usuario responde "10 dolares" → convierte con BCV y muestra confirmación con botón Guardar contacto
    monkeypatch.setattr(
        m,
        "get_bcv_rate",
        AsyncMock(return_value=BCVRate(usd=Decimal("50.00"), fetched_on=date(2026, 12, 16), source="live")),
    )
    up2 = _fake_update(text="10 dolares")
    await m.on_text(up2, ctx)
    assert app.bot_data["borrador_contacto"] is None
    texto_resumen = up2.message.reply_text.call_args.args[0]
    assert "500,00 Bs" in texto_resumen and "V25123456" in texto_resumen and "0105" in texto_resumen
    kb = up2.message.reply_text.call_args.kwargs["reply_markup"]
    botones = [btn.text for fila in kb.inline_keyboard for btn in fila]
    assert "✅ Confirmar Pago" in botones and "💾 Guardar contacto" in botones


@pytest.mark.asyncio
async def test_agregar_contacto_y_pago_directo_por_texto(tmp_path):
    cfg = SimpleNamespace(
        contacts_file=tmp_path / "contactos.json",
        max_usd_per_payment=Decimal("200"),
        max_ves_per_payment=Decimal("20000"),
        bcv=SimpleNamespace(),
    )
    app = SimpleNamespace(bot_data={"cfg": cfg})
    ctx = SimpleNamespace(application=app)

    up_add = _fake_update(text="agrega a Carlos")
    await m._agregar_contacto(
        up_add,
        ctx,
        {"nombre": "Carlos", "alias": ["carlitos"], "cedula": "18999888", "telefono": "0412-3334455", "banco": "BDV"},
    )
    guardados = load_contacts(cfg.contacts_file)
    assert len(guardados) == 1
    assert guardados[0].cedula == "V18999888" and guardados[0].banco_codigo == "0102"

    up_pay = _fake_update(text="paga directo")
    await m._preparar_pago_directo(
        up_pay,
        ctx,
        {
            "cedula": "J-40111222-3",
            "telefono": "0424-9998877",
            "banco": "0134",
            "nombre": "Farmacia",
            "monto": 300,
            "moneda": "VES",
            "tasa": "no_aplica",
            "concepto": "medicina",
            "guardar_contacto": False,
        },
    )
    texto = up_pay.message.reply_text.call_args.args[0]
    assert "J401112223" in texto and "300,00 Bs" in texto and "Banesco" in texto
