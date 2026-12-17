"""Cliente mínimo de OpenRouter (API compatible con OpenAI) sobre `httpx`.

Permite elegir dos modelos independientes desde `.env`:
  * `OPENROUTER_MODEL` para interpretar instrucciones de texto (tool calling);
  * `OPENROUTER_VISION_MODEL` para escanear imágenes/capturas de Pago Móvil.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging

import httpx
from pydantic import SecretStr

from .gemini import LLMError

log = logging.getLogger(__name__)

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
_TRANSITORIOS = {429, 500, 502, 503, 504}


def to_openai_tools(tools: list[dict]) -> list[dict]:
    """Convierte las definiciones de TOOLS (formato Anthropic) al formato OpenAI/OpenRouter."""
    out: list[dict] = []
    for t in tools:
        out.append(
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t["description"],
                    "parameters": t["input_schema"],
                },
            }
        )
    return out


def parse_openai_tool_response(data: dict) -> tuple[str, dict | str]:
    """Extrae `("tool", {...})` o `("text", ...)` de una respuesta `/chat/completions`."""
    choices = data.get("choices") or []
    if not choices:
        return "text", "No pude procesar esa instrucción."
    msg = choices[0].get("message") or {}
    tool_calls = msg.get("tool_calls") or []
    if tool_calls:
        fn = tool_calls[0].get("function") or {}
        name = fn.get("name") or ""
        raw_args = fn.get("arguments")
        if isinstance(raw_args, str):
            try:
                args = json.loads(raw_args) if raw_args.strip() else {}
            except json.JSONDecodeError:
                args = {}
        elif isinstance(raw_args, dict):
            args = raw_args
        else:
            args = {}
        if name:
            return "tool", {"name": name, "input": args}

    content = msg.get("content")
    if isinstance(content, list):
        text = " ".join(p.get("text", "") for p in content if isinstance(p, dict)).strip()
    else:
        text = str(content or "").strip()
    return "text", text or "No entendí la instrucción."


class OpenRouterClient:
    def __init__(
        self,
        api_key: SecretStr,
        text_model: str,
        vision_model: str,
        timeout_s: float = 60.0,
        *,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._key = api_key
        self.text_model = text_model
        self.vision_model = vision_model
        self._http = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_s, connect=10.0),
            transport=http_transport,
        )

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._key.get_secret_value()}",
            "Content-Type": "application/json",
            "X-Title": "banesco-pago-movil-bot",
        }

    async def _post(self, body: dict) -> dict:
        model = body.get("model", "?")
        try:
            for intento in range(1, 4):
                try:
                    resp = await self._http.post(OPENROUTER_URL, json=body, headers=self._headers())
                    resp.raise_for_status()
                    data = resp.json()
                    if "error" in data and not data.get("choices"):
                        err = data["error"]
                        msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                        raise LLMError(f"OpenRouter ({model}): {msg}")
                    return data
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code not in _TRANSITORIOS or intento == 3:
                        raise
                    log.warning(
                        "OpenRouter %s en '%s' (intento %d/3); reintentando.",
                        exc.response.status_code,
                        model,
                        intento,
                    )
                    await asyncio.sleep(1.5 * intento)
                except httpx.TimeoutException:
                    if intento == 3:
                        raise
                    log.warning("OpenRouter timeout en '%s' (intento %d/3); reintentando.", model, intento)
                    await asyncio.sleep(1.5 * intento)
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            detalle = ""
            try:
                err = exc.response.json().get("error")
                if isinstance(err, dict) and err.get("message"):
                    detalle = f": {err['message'][:160]}"
            except Exception:
                pass
            raise LLMError(f"OpenRouter respondió {code}{detalle}") from None
        except httpx.TimeoutException:
            raise LLMError("OpenRouter tardó demasiado en responder; intenta de nuevo.") from None
        except httpx.HTTPError as exc:
            raise LLMError(f"No pude contactar a OpenRouter: {type(exc).__name__}") from None
        raise AssertionError("inalcanzable")

    async def interpretar_texto(self, system_prompt: str, texto: str, tools: list[dict]) -> tuple[str, dict | str]:
        body = {
            "model": self.text_model,
            "temperature": 0,
            "max_tokens": 1024,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": texto},
            ],
            "tools": to_openai_tools(tools),
            "tool_choice": "auto",
        }
        return parse_openai_tool_response(await self._post(body))

    async def analizar_imagen(
        self,
        system_prompt: str,
        user_prompt: str,
        imagen: bytes,
        mime_type: str = "image/jpeg",
    ) -> str:
        """Envía una imagen (en cualquier formato soportado) al modelo de visión y devuelve el texto."""
        b64 = base64.b64encode(imagen).decode("ascii")
        data_url = f"data:{mime_type};base64,{b64}"
        body = {
            "model": self.vision_model,
            "temperature": 0,
            "max_tokens": 1024,
            "messages": [
                {"role": "system", "content": system_prompt},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": user_prompt},
                        {"type": "image_url", "image_url": {"url": data_url}},
                    ],
                },
            ],
        }
        data = await self._post(body)
        choices = data.get("choices") or []
        if not choices:
            return ""
        content = (choices[0].get("message") or {}).get("content")
        if isinstance(content, list):
            return " ".join(p.get("text", "") for p in content if isinstance(p, dict)).strip()
        return str(content or "").strip()
