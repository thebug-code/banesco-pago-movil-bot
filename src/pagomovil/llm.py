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

import asyncio
import logging
import re

import anthropic
import httpx

from .config import Settings

log = logging.getLogger(__name__)


class LLMError(Exception):
    """El proveedor de LLM falló (red, cuota, clave inválida…)."""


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
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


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


GEMINI_MODELS_URL = "https://generativelanguage.googleapis.com/v1beta/models"
_TRANSITORIOS = {500, 502, 503, 504}
_EXCLUIR = ("lite", "image", "tts", "live", "audio", "thinking", "embedding", "robotics")


def ordenar_modelos_flash(models: list[dict]) -> list[str]:
    """Modelos 'flash' aptos para generateContent, del mejor al peor.

    Estables antes que preview/experimentales; dentro de cada grupo, versión más alta primero.
    """
    candidatos = []
    for m in models:
        name = m.get("name", "").removeprefix("models/")
        if "flash" not in name or any(x in name for x in _EXCLUIR):
            continue
        if "generateContent" not in m.get("supportedGenerationMethods", []):
            continue
        ver = re.search(r"gemini-(\d+(?:\.\d+)?)", name)
        inestable = any(x in name for x in ("preview", "exp"))
        candidatos.append((not inestable, float(ver.group(1)) if ver else 0.0, name))
    return [name for _, _, name in sorted(candidatos, reverse=True)]


def elegir_modelo_flash(models: list[dict]) -> str | None:
    ordenados = ordenar_modelos_flash(models)
    return ordenados[0] if ordenados else None


# ---------------------------------------------------------------- fachada
class Interprete:
    def __init__(self, cfg: Settings):
        self._cfg = cfg
        if cfg.anthropic_api_key:
            self.proveedor = "anthropic"
            self._claude = anthropic.AsyncAnthropic(api_key=cfg.anthropic_api_key.get_secret_value())
        elif cfg.gemini_api_key:
            self.proveedor = "gemini"
            self._http = httpx.AsyncClient(
                timeout=httpx.Timeout(cfg.gemini_timeout_s, connect=10.0)
            )
            self._gemini_model = cfg.gemini_model
            self._modelos_flash: list[str] | None = None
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
        body = {
            "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
            "contents": [{"role": "user", "parts": [{"text": texto}]}],
            "tools": gemini_tools(),
            "toolConfig": {"functionCallingConfig": {"mode": "AUTO"}},
            "generationConfig": {"temperature": 0, "maxOutputTokens": 1024},
        }
        probados: list[str] = []
        modelo = self._gemini_model
        try:
            for _ in range(3):  # modelo actual + hasta 2 alternativas
                probados.append(modelo)
                try:
                    return parse_gemini(await self._gemini_post_con_reintentos(modelo, body))
                except httpx.HTTPStatusError as exc:
                    code = exc.response.status_code
                    if code != 404 and code not in _TRANSITORIOS:
                        raise
                    siguiente = await self._siguiente_modelo(probados)
                    if not siguiente:
                        raise
                    if code == 404:  # el modelo no existe: el cambio es definitivo
                        log.warning(
                            "El modelo '%s' no existe; usando '%s'. Fija GEMINI_MODEL=%s en .env.",
                            modelo, siguiente, siguiente,
                        )
                        self._gemini_model = siguiente
                    else:  # saturado: alternativa solo para esta petición
                        log.warning("'%s' sigue saturado (%s); probando '%s'.", modelo, code, siguiente)
                    modelo = siguiente
            raise LLMError("Gemini no está disponible ahora mismo; intenta en un minuto.")
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            hint = {
                400: "revisa la clave o el modelo",
                403: "clave sin permisos",
                404: "modelo inexistente: cambia GEMINI_MODEL",
                429: "límite del plan gratuito, espera un momento",
                503: "servicio saturado, intenta en un minuto",
            }.get(code, "")
            raise LLMError(f"Gemini respondió {code}" + (f" ({hint})" if hint else "")) from None
        except httpx.TimeoutException:
            raise LLMError("Gemini tardó demasiado en responder; intenta de nuevo.") from None
        except httpx.HTTPError as exc:
            raise LLMError(f"No pude contactar a Gemini: {type(exc).__name__}") from None

    def _gemini_headers(self) -> dict[str, str]:
        # La clave va en cabecera (no en la URL) para que no aparezca en logs
        return {"x-goog-api-key": self._cfg.gemini_api_key.get_secret_value()}  # type: ignore[union-attr]

    async def _gemini_post_con_reintentos(self, model: str, body: dict) -> dict:
        """POST con 3 intentos y espera creciente ante errores transitorios (500/502/503/504)."""
        for intento in range(1, 4):
            try:
                resp = await self._http.post(
                    GEMINI_URL.format(model=model), json=body, headers=self._gemini_headers()
                )
                resp.raise_for_status()
                return resp.json()
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in _TRANSITORIOS or intento == 3:
                    raise
                log.warning("Gemini %s en '%s' (intento %d/3); reintentando.",
                            exc.response.status_code, model, intento)
                await asyncio.sleep(1.5 * intento)
            except httpx.TimeoutException:
                if intento == 3:
                    raise
                log.warning("Gemini no respondió a tiempo en '%s' (intento %d/3); reintentando.",
                            model, intento)
                await asyncio.sleep(1.5 * intento)
        raise AssertionError("inalcanzable")

    async def _siguiente_modelo(self, probados: list[str]) -> str | None:
        """Mejor modelo flash disponible que aún no se haya probado."""
        if self._modelos_flash is None:
            try:
                resp = await self._http.get(
                    GEMINI_MODELS_URL, params={"pageSize": 200}, headers=self._gemini_headers()
                )
                resp.raise_for_status()
                self._modelos_flash = ordenar_modelos_flash(resp.json().get("models", []))
            except httpx.HTTPError:
                return None
        return next((m for m in self._modelos_flash if m not in probados), None)
