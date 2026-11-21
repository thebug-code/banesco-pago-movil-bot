"""Modelos de dominio (validados con pydantic)."""

from __future__ import annotations

import re
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, Field, field_validator

# Prefijos que acepta el selector de teléfono de BanescoOnline
PREFIJOS_VALIDOS = {"0412", "0414", "0416", "0422", "0424", "0426"}


class Contacto(BaseModel):
    nombre: str
    alias: list[str] = Field(default_factory=list)
    cedula: str  # "V12345678" (nacionalidad + dígitos)
    banco_codigo: str  # "0134"
    banco_nombre: str
    telefono: str  # "04141234567"

    @field_validator("cedula")
    @classmethod
    def _cedula(cls, v: str) -> str:
        v = v.strip().upper().replace("-", "").replace(".", "")
        if not re.fullmatch(r"[VEJGR]\d{5,10}", v):
            raise ValueError("cédula debe ser letra (V/E/J/G/R) + 5-10 dígitos, p. ej. V12345678")
        return v

    @field_validator("banco_codigo")
    @classmethod
    def _banco(cls, v: str) -> str:
        if not re.fullmatch(r"\d{4}", v.strip()):
            raise ValueError("banco_codigo debe tener 4 dígitos, p. ej. 0134")
        return v.strip()

    @field_validator("telefono")
    @classmethod
    def _telefono(cls, v: str) -> str:
        v = re.sub(r"[\s\-]", "", v)
        if not re.fullmatch(r"\d{11}", v) or v[:4] not in PREFIJOS_VALIDOS:
            raise ValueError(f"teléfono inválido (11 dígitos con prefijo {sorted(PREFIJOS_VALIDOS)})")
        return v

    # Piezas tal como las pide el formulario del banco
    @property
    def nacionalidad(self) -> str:
        return self.cedula[0]

    @property
    def cedula_numero(self) -> str:
        return self.cedula[1:]

    @property
    def telefono_prefijo(self) -> str:
        return self.telefono[:4]

    @property
    def telefono_local(self) -> str:
        return self.telefono[4:]


class PagoMovil(BaseModel):
    """Pago ya calculado y listo para confirmar/ejecutar."""

    contacto: Contacto
    # None cuando el monto se indicó directamente en bolívares (no hay conversión)
    monto_usd: Decimal | None = Field(default=None, gt=0)
    tasa_bcv: Decimal | None = Field(default=None, gt=0)
    monto_ves: Decimal = Field(gt=0)
    concepto: str = Field(default="pago", max_length=30)  # el banco limita a 30

    @property
    def monto_ves_banco(self) -> str:
        """Formato que usa el banco en pantalla: coma decimal, sin separador de miles."""
        return f"{self.monto_ves:.2f}".replace(".", ",")


class PagoResultado(BaseModel):
    exito: bool
    numero_recibo: str | None = None
    comprobante: Path | None = None
    mensaje: str = ""
