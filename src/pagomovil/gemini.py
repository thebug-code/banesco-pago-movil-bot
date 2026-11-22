"""Cliente mínimo de la API REST de Gemini, compartido por el intérprete de texto y la transcripción.

Resiliencia (el plan gratuito y los modelos nuevos fallan a ratos):
  * reintentos con espera creciente ante 500/502/503/504 y timeouts;
  * si el modelo no existe (404) o sigue saturado, prueba el siguiente modelo 'flash' disponible;
  * la clave viaja en cabecera, nunca en la URL (no aparece en logs).
"""

from __future__ import annotations

import asyncio
import logging
import re

import httpx
from pydantic import SecretStr

log = logging.getLogger(__name__)

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
GEMINI_MODELS_URL = "https://generativelanguage.googleapis.com/v1beta/models"
_TRANSITORIOS = {500, 502, 503, 504}
_EXCLUIR = ("lite", "image", "tts", "live", "audio", "thinking", "embedding", "robotics")


class LLMError(Exception):
    """El proveedor de LLM falló (red, cuota, clave inválida…)."""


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


def texto_de_respuesta(data: dict) -> str:
    """Texto concatenado de la primera respuesta (vacío si no hay candidatos, p. ej. bloqueada)."""
    candidatos = data.get("candidates") or []
    if not candidatos:
        return ""
    partes = (candidatos[0].get("content") or {}).get("parts") or []
    return " ".join(p["text"] for p in partes if "text" in p).strip()


class GeminiClient:
    def __init__(self, api_key: SecretStr, model: str, timeout_s: float = 60.0):
        self._key = api_key
        self.model = model
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(timeout_s, connect=10.0))
        self._modelos_flash: list[str] | None = None

    async def generar(self, body: dict) -> dict:
        """POST a generateContent con reintentos y modelo alternativo. Lanza LLMError si falla."""
        probados: list[str] = []
        modelo = self.model
        try:
            for _ in range(3):  # modelo actual + hasta 2 alternativas
                probados.append(modelo)
                try:
                    return await self._post_con_reintentos(modelo, body)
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
                        self.model = siguiente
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

    def _headers(self) -> dict[str, str]:
        return {"x-goog-api-key": self._key.get_secret_value()}

    async def _post_con_reintentos(self, model: str, body: dict) -> dict:
        """3 intentos con espera creciente ante errores transitorios y timeouts."""
        for intento in range(1, 4):
            try:
                resp = await self._http.post(
                    GEMINI_URL.format(model=model), json=body, headers=self._headers()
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
                    GEMINI_MODELS_URL, params={"pageSize": 200}, headers=self._headers()
                )
                resp.raise_for_status()
                self._modelos_flash = ordenar_modelos_flash(resp.json().get("models", []))
            except httpx.HTTPError:
                return None
        return next((m for m in self._modelos_flash if m not in probados), None)
