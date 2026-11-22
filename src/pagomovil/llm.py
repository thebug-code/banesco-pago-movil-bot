"""Intérprete de instrucciones: convierte texto libre en una llamada a herramienta.

Proveedores (se elige según las claves del `.env`):
  1. Anthropic (Claude) si hay ANTHROPIC_API_KEY.
  2. Google Gemini (plan gratuito de AI Studio) si no hay clave de Anthropic pero sí GEMINI_API_KEY.

Seguridad: el modelo solo recibe el TEXTO de tu instrucción. Nunca ve credenciales, contactos,
cédulas, teléfonos ni la clave dinámica.
Nota de privacidad: con el plan gratuito de Gemini, Google puede usar los prompts para mejorar sus
productos; aquí solo viajan frases como «paga 10 bolívares a Luis».
"""

from __future__ import annotations

import logging

import anthropic

from .config import Settings
from .gemini import (  # noqa: F401  (se reexportan para el resto del paquete y las pruebas)
    GeminiClient,
    LLMError,
    elegir_modelo_flash,
    ordenar_modelos_flash,
)

log = logging.getLogger(__name__)


# ---------------------------------------------------------------- LLM (tool use)
SYSTEM_PROMPT = """\
Eres el intérprete de instrucciones de un asistente personal de pagos. Tu única tarea es \
convertir la instrucción del usuario en una llamada a herramienta.

Reglas:
- Si pide un pago móvil con contacto y monto, llama a `preparar_pago_movil`.
- `moneda` es "USD" si el monto está en dólares ($, dólares, usd) y "VES" si está en bolívares \
(Bs, bolívares, bs). Si no se indica la moneda, NO llames herramientas y pregúntala.
- `tasa`: "bcv" si moneda es USD y pide tasa BCV u oficial; "no_aplica" si moneda es VES; \
"otra" si menciona otra tasa (paralelo, Binance, etc.). Con USD sin tasa indicada, usa "bcv".
- Si solo pregunta por la tasa del dólar, llama a `consultar_tasa_bcv`.
- No inventes nombres ni montos. Si falta el contacto o el monto, NO llames herramientas: \
responde en una frase pidiendo el dato que falta.
- `contacto` es el nombre tal cual lo dijo el usuario, sin la palabra "pago" ni "a".
- Responde siempre en español."""

TOOLS = [
    {
        "name": "preparar_pago_movil",
        "description": (
            "Prepara un Pago Móvil (siempre se paga en bolívares) a un contacto. El monto puede "
            "venir en USD (se convierte con la tasa BCV) o directamente en VES."
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "contacto": {"type": "string", "description": "Nombre del beneficiario."},
                "monto": {"type": "number", "description": "Monto en la moneda indicada."},
                "moneda": {"type": "string", "enum": ["USD", "VES"]},
                "tasa": {"type": "string", "enum": ["bcv", "otra", "no_aplica"]},
                "concepto": {
                    "type": "string",
                    "description": "Concepto del pago; cadena vacía si el usuario no lo indicó.",
                },
            },
            "required": ["contacto", "monto", "moneda", "tasa", "concepto"],
            "additionalProperties": False,
        },
    },
    {
        "name": "consultar_tasa_bcv",
        "description": "Consulta la tasa oficial del dólar del BCV.",
        "strict": True,
        "input_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
    },
]


# ---------------------------------------------------------------- Gemini (REST)

def to_gemini_schema(schema: dict) -> dict:
    """JSON Schema (formato Anthropic) → subconjunto de OpenAPI que acepta Gemini.

    Gemini usa tipos en mayúsculas y rechaza `additionalProperties`.
    """
    out: dict = {}
    for key, value in schema.items():
        if key in ("additionalProperties", "required") and not value:
            continue
        if key == "additionalProperties":
            continue
        if key == "type":
            out["type"] = str(value).upper()
        elif key == "properties":
            out["properties"] = {k: to_gemini_schema(v) for k, v in value.items()}
        else:
            out[key] = value
    return out


def gemini_tools() -> list[dict]:
    decls = []
    for t in TOOLS:
        decl = {"name": t["name"], "description": t["description"]}
        if t["input_schema"]["properties"]:  # Gemini no admite objetos de parámetros vacíos
            decl["parameters"] = to_gemini_schema(t["input_schema"])
        decls.append(decl)
    return [{"functionDeclarations": decls}]


def parse_gemini(data: dict) -> tuple[str, dict | str]:
    """Extrae ("tool", {...}) o ("text", ...) de una respuesta generateContent."""
    candidates = data.get("candidates") or []
    if not candidates:
        return "text", "No pude procesar esa instrucción."
    parts = (candidates[0].get("content") or {}).get("parts") or []
    for part in parts:
        if "functionCall" in part:
            call = part["functionCall"]
            return "tool", {"name": call["name"], "input": call.get("args") or {}}
    text = " ".join(p["text"] for p in parts if "text" in p).strip()
    return "text", text or "No entendí la instrucción."


# ---------------------------------------------------------------- fachada
class Interprete:
    def __init__(self, cfg: Settings, gemini: GeminiClient | None = None):
        self._cfg = cfg
        self._gemini: GeminiClient | None = None
        if cfg.anthropic_api_key:
            self.proveedor = "anthropic"
            self._claude = anthropic.AsyncAnthropic(api_key=cfg.anthropic_api_key.get_secret_value())
        elif cfg.gemini_api_key:
            self.proveedor = "gemini"
            self._gemini = gemini or GeminiClient(
                cfg.gemini_api_key, cfg.gemini_model, cfg.gemini_timeout_s
            )
        else:
            raise RuntimeError("Configura ANTHROPIC_API_KEY o GEMINI_API_KEY en .env")

    async def interpretar(self, texto: str) -> tuple[str, dict | str]:
        """Devuelve ("tool", {"name":..., "input":...}) o ("text", respuesta)."""
        if self.proveedor == "anthropic":
            return await self._con_claude(texto)
        return await self._con_gemini(texto)

    async def _con_claude(self, texto: str) -> tuple[str, dict | str]:
        try:
            resp = await self._claude.messages.create(
                model=self._cfg.anthropic_model,
                max_tokens=1024,
                system=SYSTEM_PROMPT,
                tools=TOOLS,
                output_config={"effort": "low"},
                messages=[{"role": "user", "content": texto}],
            )
        except anthropic.APIError as exc:
            raise LLMError(f"API de Anthropic: {exc}") from exc
        if resp.stop_reason == "refusal":
            return "text", "No pude procesar esa instrucción."
        for block in resp.content:
            if block.type == "tool_use":
                return "tool", {"name": block.name, "input": block.input}
        text = next((b.text for b in resp.content if b.type == "text"), "")
        return "text", text or "No entendí la instrucción."

    async def _con_gemini(self, texto: str) -> tuple[str, dict | str]:
        assert self._gemini is not None
        body = {
            "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
            "contents": [{"role": "user", "parts": [{"text": texto}]}],
            "tools": gemini_tools(),
            "toolConfig": {"functionCallingConfig": {"mode": "AUTO"}},
            "generationConfig": {"temperature": 0, "maxOutputTokens": 1024},
        }
        return parse_gemini(await self._gemini.generar(body))
