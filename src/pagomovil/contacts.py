"""Carga de `contactos.json` y búsqueda tolerante por nombre/alias."""

from __future__ import annotations

import difflib
import json
import logging
import os
import unicodedata
from pathlib import Path

from pydantic import ValidationError

from .models import Contacto

log = logging.getLogger(__name__)


class ContactoNoEncontrado(LookupError):
    pass


class ContactoAmbiguo(LookupError):
    def __init__(self, query: str, candidatos: list[Contacto]):
        self.candidatos = candidatos
        nombres = ", ".join(c.nombre for c in candidatos)
        super().__init__(f"'{query}' coincide con varios contactos: {nombres}")


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s)
    return "".join(c for c in s if not unicodedata.combining(c)).casefold().strip()


def load_contacts(path: Path) -> list[Contacto]:
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    return [Contacto.model_validate(c) for c in data.get("contactos", [])]


def contact_exists(contacto: Contacto, contacts: list[Contacto]) -> Contacto | None:
    """Devuelve el contacto ya guardado si coincide cédula, teléfono y banco."""
    clave = (contacto.cedula, contacto.telefono, contacto.banco_codigo)
    for c in contacts:
        if (c.cedula, c.telefono, c.banco_codigo) == clave:
            return c
    return None


def save_contact(path: Path, nuevo: Contacto) -> tuple[bool, Contacto]:
    """Agrega `nuevo` a `contactos.json` de forma atómica (permisos 600).

    Devuelve `(agregado, contacto)`: si ya existía la misma combinación cédula+teléfono+banco,
    devuelve `(False, existente)` sin duplicarlo.
    """
    actuales = load_contacts(path)
    if existente := contact_exists(nuevo, actuales):
        return False, existente

    actuales.append(nuevo)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(
            {"contactos": [c.model_dump() for c in actuales]},
            fh,
            ensure_ascii=False,
            indent=2,
        )
    tmp.replace(path)
    return True, nuevo


def find_contact(query: str, contacts: list[Contacto]) -> Contacto:
    """Coincidencia exacta (nombre/alias) → contiene → aproximada. Nunca adivina si hay duda."""
    q = _norm(query)
    if not q:
        raise ContactoNoEncontrado("Nombre de contacto vacío")

    def names(c: Contacto) -> list[str]:
        return [_norm(c.nombre), *map(_norm, c.alias)]

    exact = [c for c in contacts if q in names(c)]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        raise ContactoAmbiguo(query, exact)

    partial = [c for c in contacts if any(q in n or n in q for n in names(c))]
    if len(partial) == 1:
        return partial[0]
    if len(partial) > 1:
        raise ContactoAmbiguo(query, partial)

    pool = {n: c for c in contacts for n in names(c)}
    close = difflib.get_close_matches(q, pool, n=3, cutoff=0.75)
    uniq = list({id(pool[n]): pool[n] for n in close}.values())
    if len(uniq) == 1:
        return uniq[0]
    if len(uniq) > 1:
        raise ContactoAmbiguo(query, uniq)
    raise ContactoNoEncontrado(f"No hay ningún contacto parecido a '{query}'")


# ---------------------------------------------------------------- pagos frecuentes del banco
def contactos_desde_filas(filas: list[list[str]]) -> list[Contacto]:
    """Convierte las filas de la tabla 'Pagos Frecuentes' de Banesco en contactos.

    Cada fila: [nombre, nacionalidad, cédula, teléfono, código banco, nombre banco].
    Las filas con datos que no validan (p. ej. teléfono fijo) se omiten; se quitan duplicados.
    """
    vistos: set[tuple[str, str, str]] = set()
    out: list[Contacto] = []
    for fila in filas:
        celdas = [c.strip() for c in fila]
        if len(celdas) < 6:  # fila vacía o "No hay datos"
            continue
        nombre, nac, ced, tel, cod, banco = celdas[:6]
        try:
            c = Contacto(
                nombre=nombre, cedula=f"{nac}{ced}", telefono=tel,
                banco_codigo=cod, banco_nombre=banco,
            )
        except ValidationError:
            log.warning("Pago frecuente omitido (datos no válidos): %s", nombre)
            continue
        clave = (c.cedula, c.telefono, c.banco_codigo)
        if clave not in vistos:
            vistos.add(clave)
            out.append(c)
    return out


def load_frecuentes(path: Path) -> list[Contacto]:
    """Caché local de pagos frecuentes (vacía si aún no se ha sincronizado)."""
    try:
        return [Contacto.model_validate(c) for c in json.loads(path.read_text("utf-8"))]
    except (OSError, ValueError, ValidationError):
        return []


def save_frecuentes(path: Path, contactos: list[Contacto]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps([c.model_dump() for c in contactos], ensure_ascii=False, indent=2), "utf-8"
    )
    path.chmod(0o600)  # datos personales de terceros
