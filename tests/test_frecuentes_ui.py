"""Prueba el llenado con y sin Pagos Frecuentes contra una maqueta local del formulario del banco."""

import html
from decimal import Decimal

import pytest
from playwright.async_api import async_playwright

import pagomovil.banesco_bot as bb
from pagomovil.banesco_bot import BanescoSession
from pagomovil.models import Contacto, PagoMovil

FORM = """
<select id="pref"><option>0416</option><option>0414</option></select>
<input id="tel" maxlength="7">
<select id="NacCli"><option>V</option><option>J</option></select>
<input id="ced">
<select id="banco"><option value="">Seleccione</option><option value="0172">Bancamiga</option>
  <option value="0134">Banesco</option></select>
<input id="monto"><input id="concepto">
<button id="buttonId" type="button" onclick="m.style.display='block'">Pago Frecuente</button>
<button id="habilitar" type="reset">Borrar</button>
<button id="Duplicidad" type="button">Pagar</button>
<div id="m" style="display:none">
  <button type="button" onclick="m.style.display='none'">×</button>
  <div id="usu_frecuentes_filter"><input type="search"></div>
  <table id="usu_frecuentes"><tbody>
    <tr><td>LUISR BANCAMIGA</td><td>V</td><td>12345678</td><td>04141234567</td><td>0172</td><td>BANCAMIGA</td>
        <td><button id="buttonx" type="button" onclick="pick(this)"></button></td></tr>
    <tr><td>OTRO CON MISMA CEDULA</td><td>V</td><td>12345678</td><td>04120000000</td><td>0134</td><td>BANESCO</td>
        <td><button id="buttonx" type="button" onclick="pick(this)"></button></td></tr>
  </tbody></table>
</div>
<script>
  window.usedPick = false;
  function pick(b) {
    const t = [...b.closest('tr').children].map(x => x.innerText);
    window.usedPick = true;
    pref.value = t[3].slice(0, 4); tel.value = t[3].slice(4); NacCli.value = t[1];
    ced.value = t[2]; banco.value = t[4]; m.style.display = 'none';
  }
  document.querySelector('input[type=search]').addEventListener('input', e => {
    document.querySelectorAll('#usu_frecuentes tbody tr').forEach(r => {
      r.style.display = r.innerText.includes(e.target.value) ? '' : 'none';
    });
  });
</script>
"""


def contacto(cedula="V12345678", tel="04141234567", banco="0172"):
    return Contacto(nombre="X", cedula=cedula, telefono=tel, banco_codigo=banco, banco_nombre="B")


async def abrir(p):
    browser = await p.chromium.launch(headless=True)
    page = await browser.new_page()
    page.set_default_timeout(3000)
    await page.set_content(f'<iframe name="embedded" srcdoc="{html.escape(FORM, quote=True)}"></iframe>')
    s = BanescoSession.__new__(BanescoSession)  # sin lanzar otro navegador
    s.page = page
    return browser, page, s


async def valores(page):
    fr = page.frame(name="embedded")
    return await fr.evaluate(
        "() => ({pref: pref.value, tel: tel.value, nac: NacCli.value, ced: ced.value,"
        " banco: banco.value, monto: monto.value, usedPick: window.usedPick})"
    )


@pytest.fixture(autouse=True)
def rapido(monkeypatch):
    async def nada(*a, **k):
        pass
    monkeypatch.setattr(bb, "_pause", nada)


@pytest.mark.asyncio
async def test_usa_pago_frecuente_cuando_existe():
    async with async_playwright() as p:
        browser, page, s = await abrir(p)
        pago = PagoMovil(contacto=contacto(), monto_ves=Decimal("10.00"))
        await s.llenar_formulario(pago)
        v = await valores(page)
        assert v["usedPick"] is True  # lo seleccionó el banco, no se escribió a mano
        assert (v["pref"], v["tel"], v["ced"], v["banco"], v["monto"]) == (
            "0414", "1234567", "12345678", "0172", "10,00")
        await browser.close()


@pytest.mark.asyncio
async def test_misma_cedula_otra_cuenta_no_se_confunde():
    """Con la misma cédula pero otro teléfono/banco, no debe tomar el frecuente equivocado."""
    async with async_playwright() as p:
        browser, page, s = await abrir(p)
        pago = PagoMovil(contacto=contacto(tel="04169998877", banco="0134"), monto_ves=Decimal("10"))
        await s.llenar_formulario(pago)
        v = await valores(page)
        assert v["usedPick"] is False  # ninguna fila coincide: relleno manual
        assert (v["pref"], v["tel"], v["banco"]) == ("0416", "9998877", "0134")
        await browser.close()


@pytest.mark.asyncio
async def test_contacto_no_frecuente_se_llena_a_mano():
    async with async_playwright() as p:
        browser, page, s = await abrir(p)
        pago = PagoMovil(contacto=contacto(cedula="V11111111", tel="04141111111"), monto_ves=Decimal("5"))
        await s.llenar_formulario(pago)
        v = await valores(page)
        assert v["usedPick"] is False
        assert (v["ced"], v["tel"], v["monto"]) == ("11111111", "1111111", "5,00")
        await browser.close()
