from decimal import Decimal

import pytest
from pydantic import ValidationError

from pagomovil.contacts import ContactoAmbiguo, ContactoNoEncontrado, find_contact
from pagomovil.models import Contacto, PagoMovil


def mk(nombre, alias=(), cedula="V12345678", tel="04141234567"):
    return Contacto(
        nombre=nombre, alias=list(alias), cedula=cedula, banco_codigo="0134",
        banco_nombre="Banesco", telefono=tel,
    )


CONTACTOS = [
    mk("Anthony Central Park", ["anthony", "anthony cp"]),
    mk("María Pérez", ["mari"], cedula="V87654321", tel="04247654321"),
    mk("Maria Gonzalez", cedula="V11111111", tel="04121111111"),
]


def test_exact_and_alias():
    assert find_contact("Anthony Central Park", CONTACTOS).nombre == "Anthony Central Park"
    assert find_contact("anthony", CONTACTOS).nombre == "Anthony Central Park"


def test_accents_and_case():
    assert find_contact("MARÍA PEREZ", CONTACTOS).nombre == "María Pérez"


def test_ambiguous_never_guesses():
    with pytest.raises(ContactoAmbiguo):
        find_contact("maria", CONTACTOS)


def test_not_found():
    with pytest.raises(ContactoNoEncontrado):
        find_contact("zzzz", CONTACTOS)


def test_contact_pieces():
    c = CONTACTOS[0]
    assert (c.nacionalidad, c.cedula_numero) == ("V", "12345678")
    assert (c.telefono_prefijo, c.telefono_local) == ("0414", "1234567")


def test_validation():
    with pytest.raises(ValidationError):
        mk("x", tel="04001234567")  # prefijo no soportado por el banco
    with pytest.raises(ValidationError):
        mk("x", cedula="12345678")


def test_monto_formato_banco():
    p = PagoMovil(contacto=CONTACTOS[0], monto_usd=Decimal("30"), tasa_bcv=Decimal("36.1"),
                  monto_ves=Decimal("1083.70"))
    assert p.monto_ves_banco == "1083,70"


def test_nombre_con_banco_encuentra_contacto():
    c = mk("Luis Ramirez")
    assert find_contact("Luis Ramirez Bancamiga", [c]).nombre == "Luis Ramirez"


def test_contactos_desde_filas_banesco():
    from pagomovil.contacts import contactos_desde_filas

    filas = [
        ["LUISR BANCAMIGA", "V", "12345678", "04141234567", "0172", "BANCAMIGA BANCO UNIVERSAL, C.A."],
        ["LUISR BANCAMIGA", "V", "12345678", "04141234567", "0172", "BANCAMIGA BANCO UNIVERSAL, C.A."],  # duplicado
        ["TIENDA EJEMPLO", "J", "000123456", "04141112233", "0171", "BANCO ACTIVO"],
        ["TELEFONO FIJO", "V", "12345678", "02125551234", "0134", "BANESCO"],  # inválido: se omite
        ["No hay datos disponibles"],  # fila vacía de DataTables
    ]
    out = contactos_desde_filas(filas)
    assert [c.nombre for c in out] == ["LUISR BANCAMIGA", "TIENDA EJEMPLO"]
    assert (out[0].cedula, out[0].banco_codigo, out[0].telefono_local) == ("V12345678", "0172", "1234567")
    assert out[1].cedula == "J000123456"


def test_frecuentes_cache_roundtrip(tmp_path):
    from pagomovil.contacts import load_frecuentes, save_frecuentes

    path = tmp_path / "state" / "frecuentes.json"
    assert load_frecuentes(path) == []  # sin caché todavía
    save_frecuentes(path, CONTACTOS[:2])
    assert [c.nombre for c in load_frecuentes(path)] == [c.nombre for c in CONTACTOS[:2]]
    assert oct(path.stat().st_mode)[-3:] == "600"


def test_busqueda_con_nombre_del_banco():
    # El banco guarda "LUISR BANCAMIGA"; la instrucción dice "Luis Bancamiga"
    from pagomovil.contacts import contactos_desde_filas

    lista = contactos_desde_filas(
        [["LUISR BANCAMIGA", "V", "12345678", "04141234567", "0172", "BANCAMIGA"]])
    assert find_contact("luis bancamiga", lista).cedula == "V12345678"
