"""Configuración centralizada, cargada desde variables de entorno / `.env`.

Las credenciales bancarias viven aquí pero SOLO las consume `banesco_bot.py`.
Ningún otro módulo (ni el prompt al LLM) debe leerlas.
"""

from __future__ import annotations

import json
import os
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from pydantic import BaseModel, Field, SecretStr

# Raíz del proyecto (…/pagomovil-bot)
ROOT_DIR = Path(__file__).resolve().parents[2]


def _env_bool(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "si", "sí"}


def _path(name: str, default: str) -> Path:
    p = Path(os.getenv(name, default))
    return p if p.is_absolute() else ROOT_DIR / p


class BCVSettings(BaseModel):
    url: str = "https://www.bcv.org.ve/"
    allow_insecure_fallback: bool = True
    rate_min: Decimal = Decimal("1")
    rate_max: Decimal = Decimal("100000")
    cache_file: Path
    timeout_s: float = 15.0


OtpMethod = Literal["dinamica", "email"]


def _otp_method(name: str, default: str = "dinamica") -> OtpMethod:
    raw = os.getenv(name, default).strip().lower()
    if raw in {"dinamica", "clave_dinamica", "telegram"}:
        return "dinamica"
    if raw in {"email", "correo", "gmail"}:
        return "email"
    raise RuntimeError(f"{name} inválido ({raw!r}): usa 'dinamica' o 'email'.")


class GmailSettings(BaseModel):
    credentials_file: Path = ROOT_DIR / "gmail_credentials.json"
    token_file: Path = ROOT_DIR / "gmail_token.json"
    sender: str = "Notificacion@banesco.com"
    poll_interval_s: float = 3.0


class BanescoSettings(BaseModel):
    username: SecretStr
    password: SecretStr
    # {"palabra clave de la pregunta": "respuesta"}; ver .env.example
    security_answers: dict[str, SecretStr] = Field(default_factory=dict)
    headless: bool = False
    timeout_ms: int = 30_000
    storage_state: Path
    # Marca "equipo de uso frecuente" en el login (así el banco recuerda el dispositivo)
    trust_device: bool = True
    # "dinamica" = te pide la clave por Telegram | "email" = la lee de Gmail automáticamente
    otp_method: OtpMethod = "dinamica"
    # Segundos máximos de espera por la clave (en Telegram o en Gmail)
    otp_timeout_s: int = 180


class Settings(BaseModel):
    telegram_token: SecretStr
    telegram_allowed_user_id: int
    # Al menos una clave de LLM es obligatoria; prioridad: OpenRouter → Anthropic → Gemini
    openrouter_api_key: SecretStr | None = None
    openrouter_model: str = "google/gemini-2.5-flash"
    openrouter_vision_model: str = "openai/gpt-4o"
    openrouter_timeout_s: float = 60.0
    anthropic_api_key: SecretStr | None = None
    anthropic_model: str = "claude-haiku-5-5"
    gemini_api_key: SecretStr | None = None
    gemini_model: str = "gemini-2.5-flash"
    gemini_timeout_s: float = 60.0
    # Notas de voz: duración máxima aceptada (las instrucciones son cortas)
    voice_max_seconds: int = 60
    contacts_file: Path
    # Caché de los pagos frecuentes leídos de BanescoOnline
    frecuentes_file: Path
    receipts_dir: Path
    # Tope por operación en USD: protege ante un error de interpretación del LLM
    max_usd_per_payment: Decimal = Decimal("200")
    max_ves_per_payment: Decimal = Decimal("20000")
    bcv: BCVSettings
    gmail: GmailSettings = Field(default_factory=GmailSettings)
    banesco: BanescoSettings = Field(repr=False)


def _require(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Falta la variable de entorno obligatoria: {name}")
    return value


def _optional_secret(name: str) -> SecretStr | None:
    value = os.getenv(name, "").strip()
    return SecretStr(value) if value else None


def load_bcv_settings() -> BCVSettings:
    """Ajustes del BCV por separado: el scraper no necesita ningún secreto."""
    load_dotenv(ROOT_DIR / ".env")
    return BCVSettings(
        url=os.getenv("BCV_URL", "https://www.bcv.org.ve/"),
        allow_insecure_fallback=_env_bool("BCV_ALLOW_INSECURE_FALLBACK", True),
        rate_min=Decimal(os.getenv("BCV_RATE_MIN", "1")),
        rate_max=Decimal(os.getenv("BCV_RATE_MAX", "100000")),
        cache_file=_path("BCV_CACHE_FILE", "data/state/bcv_cache.json"),
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    load_dotenv(ROOT_DIR / ".env")
    return Settings(
        telegram_token=SecretStr(_require("TELEGRAM_BOT_TOKEN")),
        telegram_allowed_user_id=int(_require("TELEGRAM_ALLOWED_USER_ID")),
        openrouter_api_key=_optional_secret("OPENROUTER_API_KEY"),
        openrouter_model=os.getenv("OPENROUTER_MODEL", "google/gemini-2.5-flash").strip() or "google/gemini-2.5-flash",
        openrouter_vision_model=(
            os.getenv("OPENROUTER_VISION_MODEL", "openai/gpt-4o").strip() or "openai/gpt-4o"
        ),
        openrouter_timeout_s=float(os.getenv("OPENROUTER_TIMEOUT_S", "60")),
        anthropic_api_key=_optional_secret("ANTHROPIC_API_KEY"),
        anthropic_model=os.getenv("ANTHROPIC_MODEL", "claude-haiku-5-5"),
        gemini_api_key=_optional_secret("GEMINI_API_KEY"),
        gemini_model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash"),
        gemini_timeout_s=float(os.getenv("GEMINI_TIMEOUT_S", "60")),
        voice_max_seconds=int(os.getenv("VOICE_MAX_SECONDS", "60")),
        contacts_file=_path("CONTACTS_FILE", "contactos.json"),
        frecuentes_file=_path("FRECUENTES_FILE", "data/state/frecuentes.json"),
        receipts_dir=_path("RECEIPTS_DIR", "data/comprobantes"),
        max_usd_per_payment=Decimal(os.getenv("MAX_USD_PER_PAYMENT", "200")),
        max_ves_per_payment=Decimal(os.getenv("MAX_VES_PER_PAYMENT", "20000")),
        bcv=load_bcv_settings(),
        gmail=GmailSettings(
            credentials_file=_path("GMAIL_CREDENTIALS_FILE", "gmail_credentials.json"),
            token_file=_path("GMAIL_TOKEN_FILE", "gmail_token.json"),
            sender=os.getenv("GMAIL_SENDER", "Notificacion@banesco.com").strip() or "Notificacion@banesco.com",
            poll_interval_s=float(os.getenv("GMAIL_POLL_INTERVAL_S", "3")),
        ),
        banesco=BanescoSettings(
            username=SecretStr(_require("BANESCO_USERNAME")),
            password=SecretStr(_require("BANESCO_PASSWORD")),
            security_answers=json.loads(os.getenv("BANESCO_SECURITY_ANSWERS", "{}")),
            headless=_env_bool("BANESCO_HEADLESS", False),
            timeout_ms=int(os.getenv("BANESCO_TIMEOUT_MS", "30000")),
            storage_state=_path("BANESCO_STORAGE_STATE", "data/state/banesco_state.json"),
            trust_device=_env_bool("BANESCO_TRUST_DEVICE", True),
            otp_method=_otp_method("BANESCO_OTP_METHOD", "dinamica"),
            otp_timeout_s=int(os.getenv("OTP_TIMEOUT_S", "180")),
        ),
    )
