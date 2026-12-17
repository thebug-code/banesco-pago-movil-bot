"""Escaneo de imágenes de Pago Móvil (cualquier formato) con validación estricta local.

Soporta:
  1. OpenRouter (usando `OPENROUTER_VISION_MODEL`, independiente del modelo de texto).
  2. Anthropic (Claude visión) si hay `ANTHROPIC_API_KEY`.
  3. Gemini (visión multimodal) si hay `GEMINI_API_KEY`.

La IA solo extrae texto/campos candidatos; los valores finales de cédula, teléfono y banco
se validan localmente contra `bancos.py` antes de mostrar la confirmación al usuario.
"""

from __future__ import annotations

import base64
import json
import logging
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

import anthropic

from .bancos import construir_contacto
from .config import Settings
from .gemini import GeminiClient, LLMError, texto_de_respuesta
from .models import Contacto
from .openrouter import OpenRouterClient

log = logging.getLogger(__name__)

VISION_SYSTEM_PROMPT = """\
Eres un extractor preciso de datos de Pago Móvil venezolano a partir de imágenes (fotos de \
carteles, capturas de WhatsApp, facturas, transferencias o tarjetas en cualquier formato) y \
un posible comentario (caption) del usuario.

Devuelve ÚNICAMENTE un objeto JSON válido (sin texto adicional ni explicaciones) con esta forma exacta:
{
  "intencion": "pagar" o "agregar_contacto",
  "nombre": "nombre del beneficiario o comercio si aparece, o cadena vacía",
  "cedula": "cédula o RIF encontrado tal cual (ej. V12345678, J401234567 o solo dígitos), o cadena vacía si no está",
  "telefono": "teléfono móvil venezolano encontrado (ej. 04141234567), o cadena vacía si no está",
  "banco": "nombre o código de 4 dígitos del banco encontrado (ej. Banesco, 0102, Mercantil, BDV), o cadena vacía si no está",
  "monto": número decimal o null si no se indica ningún monto ni en la imagen ni en el comentario,
  "moneda": "USD", "VES" o null si no se sabe la moneda,
  "tasa": "bcv", "otra", "no_aplica" o null,
  "concepto": "concepto si el usuario lo indicó, o cadena vacía",
  "guardar_contacto": true o false
}

Reglas críticas:
- NUNCA inventes ni completes dígitos borrosos o faltantes. Si un dato no está claramente visible, deja "" o null.
- Si el comentario del usuario pide guardar/agregar el contacto sin mencionar un pago, usa `"intencion": "agregar_contacto"`.
- Si el comentario da un monto, tiene prioridad sobre cualquier número suelto de la imagen.
- Si hay un monto en dólares ($, USD, dólares) sin tasa específica, usa `"moneda": "USD"` y `"tasa": "bcv"`.
- Si hay un monto en bolívares (Bs, Bs.S, VES, bolívares), usa `"moneda": "VES"` y `"tasa": "no_aplica"`.
- Si el monto aparece en formato venezolano (ej. "1.250,50"), conviértelo a número JSON estándar (1250.50)."""


@dataclass(frozen=True)
class EscaneoResultado:
    intencion: str  # "pagar" | "agregar_contacto"
    contacto: Contacto
    nombre_explicito: bool  # False si el nombre fue autogenerado ("Pago móvil V...")
    monto: Decimal | None
    moneda: str | None  # "USD" | "VES" | None
    tasa: str | None  # "bcv" | "otra" | "no_aplica" | None
    concepto: str
    guardar_contacto: bool


def _extraer_json(raw: str) -> dict:
    """Extrae el primer objeto JSON de una respuesta (aunque venga envuelto en ```json ... ```)."""
    s = (raw or "").strip()
    if not s:
        raise LLMError("El modelo de visión devolvió una respuesta vacía.")
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", s, re.S | re.I)
    candidato = fence.group(1) if fence else s
    if not candidato.startswith("{"):
        inicio, fin = candidato.find("{"), candidato.rfind("}")
        if inicio >= 0 and fin > inicio:
            candidato = candidato[inicio : fin + 1]
    try:
        data = json.loads(candidato)
    except json.JSONDecodeError:
        raise LLMError("No pude interpretar la respuesta estructurada de la imagen.") from None
    if not isinstance(data, dict):
        raise LLMError("La respuesta del escáner no es un objeto JSON válido.")
    return data


def _parse_decimal_opt(val: object) -> Decimal | None:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        return Decimal(str(val)).quantize(Decimal("0.01"))
    s = str(val).strip().replace("$", "").replace("Bs", "").replace("bs", "").strip()
    if not s:
        return None
    # Formato venezolano "1.234,56" vs inglés "1234.56"
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".") if s.rfind(",") > s.rfind(".") else s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return Decimal(s).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None


def validar_extraccion(data: dict) -> EscaneoResultado:
    """Valida localmente los campos obligatorios (cédula, teléfono, banco) y opcionales (monto)."""
    nombre_raw = str(data.get("nombre") or "").strip()
    contacto = construir_contacto(
        cedula=str(data.get("cedula") or ""),
        telefono=str(data.get("telefono") or ""),
        banco=str(data.get("banco") or ""),
        nombre=nombre_raw,
    )

    intencion = "agregar_contacto" if str(data.get("intencion") or "").strip().lower() == "agregar_contacto" else "pagar"
    monto = _parse_decimal_opt(data.get("monto"))
    moneda_raw = str(data.get("moneda") or "").strip().upper()
    moneda = moneda_raw if moneda_raw in ("USD", "VES") else None
    tasa_raw = str(data.get("tasa") or "").strip().lower()
    if moneda == "USD":
        tasa = tasa_raw if tasa_raw in ("bcv", "otra") else "bcv"
    elif moneda == "VES":
        tasa = "no_aplica"
    else:
        tasa = None

    concepto = re.sub(r"\s+", " ", str(data.get("concepto") or "")).strip()[:30]
    guardar = bool(data.get("guardar_contacto", False))
    return EscaneoResultado(
        intencion=intencion,
        contacto=contacto,
        nombre_explicito=bool(nombre_raw),
        monto=monto,
        moneda=moneda,
        tasa=tasa,
        concepto=concepto,
        guardar_contacto=guardar,
    )


def parsear_monto_seguimiento(texto: str) -> tuple[Decimal, str, str, str] | None:
    """Interpreta respuestas cortas de monto tras una foto (ej. '15 dolares', '250 bs almuerzo').

    Devuelve `(monto, moneda, tasa, concepto)` o `None` si el mensaje no parece solo un monto.
    """
    s = texto.strip()
    if not s or len(s) > 120:
        return None
    # Si menciona otro beneficiario ("paga 10 bs a Luis", "agrega a María"), dejarlo al LLM normal
    if re.search(r"\b(?:agrega|guarda|transfier)\b", s, re.I) or re.search(
        r"\b(?:pagale|paga|envia|haz\s+un\s+pago)\b.*\b(?:para|a)\s+(?!tasa\b|bcv\b)[a-záéíóúñ]",
        s,
        re.I,
    ):
        return None

    m = re.search(
        r"(?P<sym>\$|usd|us\$)?\s*(?P<num>\d+(?:[.,]\d{1,2})?)\s*"
        r"(?P<unit>\$|usd|d[oó]lar(?:es)?|bs\.?s?|ves|bol[ií]var(?:es)?)?\b",
        s,
        re.I,
    )
    if not m:
        return None

    sym = (m.group("sym") or "").strip().lower()
    unit = (m.group("unit") or "").strip().lower()
    marker = unit or sym
    if not marker:
        return None

    monto = _parse_decimal_opt(m.group("num"))
    if monto is None or monto <= 0:
        return None

    if marker in {"$", "usd", "us$"} or marker.startswith(("dolar", "dólar")):
        moneda = "USD"
        tasa = "otra" if re.search(r"\b(paralelo|binance|monitor|promedio)\b", s, re.I) else "bcv"
    else:
        moneda = "VES"
        tasa = "no_aplica"

    resto = (s[: m.start()] + " " + s[m.end() :]).strip()
    resto = re.sub(
        r"\b(son|paga|pagale|enviar|envia|a\s+tasa\s+bcv|tasa\s+bcv|bcv|por|concepto|de)\b",
        " ",
        resto,
        flags=re.I,
    )
    concepto = re.sub(r"\s+", " ", resto).strip(" .,:;-")[:30]
    return monto, moneda, tasa, concepto


class EscanerImagen:
    """Escanea imágenes en cualquier formato y valida los datos de Pago Móvil."""

    def __init__(
        self,
        cfg: Settings,
        *,
        openrouter: OpenRouterClient | None = None,
        gemini: GeminiClient | None = None,
    ):
        self._cfg = cfg
        self._openrouter = openrouter
        self._gemini = gemini
        self._claude: anthropic.AsyncAnthropic | None = None

        or_key = getattr(cfg, "openrouter_api_key", None)
        if self._openrouter is not None or or_key:
            self.proveedor = "openrouter"
            self._openrouter = self._openrouter or OpenRouterClient(
                or_key,
                getattr(cfg, "openrouter_model", "google/gemini-2.5-flash"),
                getattr(cfg, "openrouter_vision_model", "openai/gpt-4o"),
                getattr(cfg, "openrouter_timeout_s", 60.0),
            )
            self.modelo = self._openrouter.vision_model
        elif cfg.anthropic_api_key:
            self.proveedor = "anthropic"
            self._claude = anthropic.AsyncAnthropic(api_key=cfg.anthropic_api_key.get_secret_value())
            self.modelo = cfg.anthropic_model
        elif self._gemini is not None or cfg.gemini_api_key:
            self.proveedor = "gemini"
            self._gemini = self._gemini or GeminiClient(
                cfg.gemini_api_key, cfg.gemini_model, cfg.gemini_timeout_s  # type: ignore[arg-type]
            )
            self.modelo = self._gemini.model
        else:
            raise RuntimeError("No hay ningún proveedor de visión configurado.")

    async def escanear(self, imagen: bytes, mime_type: str = "image/jpeg", caption: str = "") -> EscaneoResultado:
        """Envía la imagen al modelo de visión y devuelve los datos validados."""
        user_prompt = (
            f"Comentario del usuario: {caption.strip()}\n\nExtrae los datos de Pago Móvil de la imagen."
            if caption.strip()
            else "Extrae los datos de Pago Móvil de esta imagen."
        )
        if self.proveedor == "openrouter":
            assert self._openrouter is not None
            raw = await self._openrouter.analizar_imagen(VISION_SYSTEM_PROMPT, user_prompt, imagen, mime_type)
        elif self.proveedor == "anthropic":
            raw = await self._con_claude(user_prompt, imagen, mime_type)
        else:
            raw = await self._con_gemini(user_prompt, imagen, mime_type)

        data = _extraer_json(raw)
        return validar_extraccion(data)

    async def _con_claude(self, user_prompt: str, imagen: bytes, mime_type: str) -> str:
        assert self._claude is not None
        media = mime_type if mime_type in ("image/jpeg", "image/png", "image/gif", "image/webp") else "image/jpeg"
        try:
            resp = await self._claude.messages.create(
                model=self._cfg.anthropic_model,
                max_tokens=1024,
                system=VISION_SYSTEM_PROMPT,
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": media,
                                    "data": base64.b64encode(imagen).decode("ascii"),
                                },
                            },
                            {"type": "text", "text": user_prompt},
                        ],
                    }
                ],
            )
        except anthropic.APIError as exc:
            raise LLMError(f"API de Anthropic (visión): {exc}") from exc
        return next((b.text for b in resp.content if b.type == "text"), "")

    async def _con_gemini(self, user_prompt: str, imagen: bytes, mime_type: str) -> str:
        assert self._gemini is not None
        body = {
            "systemInstruction": {"parts": [{"text": VISION_SYSTEM_PROMPT}]},
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": user_prompt},
                        {"inlineData": {"mimeType": mime_type, "data": base64.b64encode(imagen).decode("ascii")}},
                    ],
                }
            ],
            "generationConfig": {"temperature": 0, "maxOutputTokens": 1024},
        }
        return texto_de_respuesta(await self._gemini.generar(body))
