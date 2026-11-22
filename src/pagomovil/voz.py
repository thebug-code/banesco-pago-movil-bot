"""Transcripción de notas de voz de Telegram con Gemini.

Privacidad: el audio se descarga a memoria, se envía a la API de Gemini para transcribirlo y se descarta;
nunca se guarda en disco. Con el plan gratuito, Google puede usar el contenido para mejorar sus productos.
Seguridad: la transcripción entra al mismo flujo que el texto escrito (intérprete → resumen → botón de
confirmación), y el bot siempre te muestra lo que entendió antes de preparar el pago.
"""

from __future__ import annotations

import base64

from .gemini import GeminiClient, texto_de_respuesta

MARCA_INTELIGIBLE = "[ININTELIGIBLE]"
MAX_CARACTERES = 500

PROMPT = f"""\
Transcribe literalmente este mensaje de voz en español (acento venezolano). Es una instrucción \
corta para un asistente de pagos: normalmente un nombre de persona, un monto, una moneda \
(dólares o bolívares) y a veces «tasa BCV».

Reglas:
- Devuelve ÚNICAMENTE lo dicho, sin comentarios, comillas ni explicaciones.
- Escribe los números como cifras (30, no «treinta»; 10,50, no «diez con cincuenta») y \
«$» o «Bs» solo si se dijo la moneda.
- Respeta los nombres propios tal como suenan, sin traducirlos.
- Si no hay voz o no se entiende nada, responde exactamente: {MARCA_INTELIGIBLE}"""


class Transcriptor:
    def __init__(self, gemini: GeminiClient):
        self._gemini = gemini

    async def transcribir(self, audio: bytes, mime: str = "audio/ogg") -> str | None:
        """Devuelve el texto dicho, o None si no se entendió. Lanza LLMError si Gemini falla."""
        body = {
            "contents": [{
                "role": "user",
                "parts": [
                    {"text": PROMPT},
                    {"inlineData": {"mimeType": mime, "data": base64.b64encode(audio).decode()}},
                ],
            }],
            "generationConfig": {"temperature": 0, "maxOutputTokens": 512},
        }
        texto = texto_de_respuesta(await self._gemini.generar(body)).strip().strip('"«»').strip()
        if not texto or MARCA_INTELIGIBLE in texto.upper():
            return None
        return texto[:MAX_CARACTERES]
