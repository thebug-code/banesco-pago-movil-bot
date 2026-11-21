from decimal import Decimal

from pagomovil.models import Contacto, PagoMovil


CONTACTO = Contacto(nombre="Anthony Central Park", cedula="V12345678", banco_codigo="0134",
                    banco_nombre="Banesco", telefono="04141234567")


def test_pago_directo_en_bolivares_sin_tasa():
    from pagomovil.main import resumen

    p = PagoMovil(contacto=CONTACTO, monto_ves=Decimal("10.00"))
    assert p.monto_usd is None and p.tasa_bcv is None
    assert p.monto_ves_banco == "10,00"
    txt = resumen(p, "", "")
    assert "10,00 Bs" in txt and "Tasa BCV" not in txt
