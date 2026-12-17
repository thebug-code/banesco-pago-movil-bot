"""Catálogo oficial de bancos aceptados por BanescoOnline (Pago Móvil P2P) y validadores.

Los códigos provienen directamente del selector `#banco` de BanescoOnline (`data/recon`).
"""

from __future__ import annotations

import re
import unicodedata

from .models import PREFIJOS_VALIDOS, Contacto

# (codigo_4_digitos, nombre_corto, alias_normalizados...)
BANCOS_BANESCO: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("0134", "Banesco", ("banesco", "banesco banco universal")),
    ("0102", "Banco de Venezuela", ("banco de venezuela", "venezuela", "bdv", "bco venezuela", "bco de venezuela")),
    ("0105", "Mercantil", ("mercantil", "banco mercantil", "bm")),
    ("0108", "Provincial", ("provincial", "banco provincial", "bbva", "bbva provincial")),
    ("0172", "Bancamiga", ("bancamiga", "banco bancamiga")),
    ("0191", "BNC", ("bnc", "banco nacional de credito", "nacional de credito")),
    ("0114", "Bancaribe", ("bancaribe", "banco del caribe")),
    ("0151", "BFC", ("bfc", "fondo comun", "banco fondo comun")),
    ("0163", "Banco del Tesoro", ("tesoro", "banco del tesoro", "bdt tesoro")),
    ("0115", "Exterior", ("exterior", "banco exterior")),
    ("0174", "Banplus", ("banplus", "banco banplus")),
    ("0138", "Banco Plaza", ("plaza", "banco plaza")),
    ("0128", "Banco Caroní", ("caroni", "banco caroni")),
    ("0137", "Sofitasa", ("sofitasa", "banco sofitasa")),
    ("0104", "Venezolano de Crédito", ("venezolano de credito", "bvc", "banco venezolano de credito")),
    ("0156", "100% Banco", ("100% banco", "100 banco", "cien por ciento banco", "100%")),
    ("0157", "DelSur", ("delsur", "del sur", "banco del sur")),
    ("0171", "Banco Activo", ("activo", "banco activo")),
    ("0168", "Bancrecer", ("bancrecer",)),
    ("0146", "Bangente", ("bangente", "banco de la gente emprendedora", "gente emprendedora")),
    ("0177", "BANFANB", ("banfanb", "fanb", "banco de la fanb", "fuerza armada")),
    ("0178", "N58", ("n58", "banco digital n58", "n58 banco digital")),
    ("0169", "R4 (Mi Banco)", ("r4", "mi banco", "mibanco", "r4 banco microfinanciero")),
    ("0601", "IMCP", ("imcp", "instituto municipal de credito popular", "credito popular")),
    (
        "0007",
        "Banco Digital de los Trabajadores",
        ("bdt", "banco digital de los trabajadores", "digital de los trabajadores", "bicentenario", "banco bicentenario"),
    ),
)

# Códigos heredados que en BanescoOnline corresponden a otro código en `#banco`
_CODIGOS_EQUIVALENTES: dict[str, str] = {
    "0175": "0007",  # Antiguo Banco Bicentenario → Banco Digital de los Trabajadores
}

BANCOS_POR_CODIGO: dict[str, str] = {cod: nombre for cod, nombre, _ in BANCOS_BANESCO}


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c)).casefold()
    s = re.sub(r"[^a-z0-9%]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


_ALIAS_INDEX: dict[str, tuple[str, str]] = {}
for _cod, _nom, _aliases in BANCOS_BANESCO:
    _ALIAS_INDEX[_cod] = (_cod, _nom)
    _ALIAS_INDEX[_norm(_nom)] = (_cod, _nom)
    for _al in _aliases:
        _ALIAS_INDEX[_norm(_al)] = (_cod, _nom)


def normalizar_cedula(raw: str) -> str:
    """Normaliza una cédula o RIF venezolano. Si no trae letra inicial, asume 'V'."""
    s = (raw or "").strip().upper()
    s = re.sub(r"^(?:C\.?\s*I\.?|C[EÉ]DULA|RIF|DOC(?:UMENTO)?)\s*:?\s*", "", s, flags=re.I)
    s = re.sub(r"[\s.\-_/]", "", s)
    if not s:
        raise ValueError("falta la cédula o RIF")
    if s[0].isdigit():
        s = "V" + s
    if not re.fullmatch(r"[VEJGR]\d{5,10}", s):
        raise ValueError(f"cédula/RIF inválido ({raw!r}); se espera V/E/J/G/R + 5 a 10 dígitos")
    return s


def normalizar_telefono(raw: str) -> str:
    """Normaliza un teléfono móvil venezolano a 11 dígitos (p. ej. 04141234567)."""
    digitos = re.sub(r"\D", "", raw or "")
    if len(digitos) == 12 and digitos.startswith("58"):
        digitos = "0" + digitos[2:]
    elif len(digitos) == 13 and digitos.startswith("058"):
        digitos = "0" + digitos[3:]
    elif len(digitos) == 10 and digitos.startswith("4"):
        digitos = "0" + digitos
    if not re.fullmatch(r"\d{11}", digitos) or digitos[:4] not in PREFIJOS_VALIDOS:
        raise ValueError(
            f"teléfono inválido ({raw!r}); debe ser un celular venezolano ({', '.join(sorted(PREFIJOS_VALIDOS))})"
        )
    return digitos


def resolver_banco(raw: str) -> tuple[str, str]:
    """Devuelve `(codigo_4_digitos, nombre_banco)` válido en BanescoOnline."""
    texto = (raw or "").strip()
    if not texto:
        raise ValueError("falta el banco")

    # 1) Buscar código de 4 dígitos explícito (p. ej. "0102", "0105 - Mercantil", "(0134)")
    for cod in re.findall(r"\b\d{4}\b", texto):
        cod_real = _CODIGOS_EQUIVALENTES.get(cod, cod)
        if cod_real in BANCOS_POR_CODIGO:
            return cod_real, BANCOS_POR_CODIGO[cod_real]

    # 2) Coincidencia exacta contra alias normalizados
    q = _norm(texto)
    if q in _ALIAS_INDEX:
        return _ALIAS_INDEX[q]

    # 3) Coincidencia por inclusión no ambigua (p. ej. "Banco Mercantil C.A.")
    sin_prefijo = re.sub(r"^(?:banco|bco)\s+", "", q).strip()
    if sin_prefijo and sin_prefijo in _ALIAS_INDEX:
        return _ALIAS_INDEX[sin_prefijo]

    candidatos: dict[str, str] = {}
    for cod, nom, aliases in BANCOS_BANESCO:
        claves = {_norm(nom), *(_norm(a) for a in aliases)}
        if any(len(k) >= 3 and (k in q or (sin_prefijo and sin_prefijo in k)) for k in claves):
            candidatos[cod] = nom
    if len(candidatos) == 1:
        cod, nom = next(iter(candidatos.items()))
        return cod, nom
    if len(candidatos) > 1:
        nombres = ", ".join(candidatos.values())
        raise ValueError(f"banco ambiguo ({raw!r}): podría ser {nombres}")

    raise ValueError(f"banco no reconocido ({raw!r}); indica el nombre o código de 4 dígitos (ej. 0102, 0105, 0134)")


def construir_contacto(
    *,
    cedula: str,
    telefono: str,
    banco: str,
    nombre: str = "",
    alias: list[str] | None = None,
) -> Contacto:
    """Valida y normaliza cédula, teléfono y banco y construye un `Contacto` listo para pagar/guardar."""
    errores: list[str] = []
    ced_ok = tel_ok = cod_ok = nom_banco = ""

    try:
        ced_ok = normalizar_cedula(cedula)
    except ValueError as exc:
        errores.append(str(exc))

    try:
        tel_ok = normalizar_telefono(telefono)
    except ValueError as exc:
        errores.append(str(exc))

    try:
        cod_ok, nom_banco = resolver_banco(banco)
    except ValueError as exc:
        errores.append(str(exc))

    if errores:
        raise ValueError("; ".join(errores))

    nombre_limpio = re.sub(r"\s+", " ", (nombre or "")).strip()[:60] or f"Pago móvil {ced_ok}"
    aliases_limpios = [re.sub(r"\s+", " ", a).strip() for a in (alias or []) if a and a.strip()]
    return Contacto(
        nombre=nombre_limpio,
        alias=aliases_limpios,
        cedula=ced_ok,
        banco_codigo=cod_ok,
        banco_nombre=nom_banco,
        telefono=tel_ok,
    )
