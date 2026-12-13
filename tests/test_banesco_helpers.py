import pytest
from playwright.async_api import async_playwright
from pydantic import SecretStr

from pagomovil.banesco_bot import BanescoSession, _marcar_si_visible
from pagomovil.config import BanescoSettings

HTML_NUEVO = '<input id="txtClave" type="password"><label><input id="CBMachine" type="checkbox"> equipo</label>'
HTML_RECONOCIDO = '<input id="txtClave" type="password">'  # sin casilla: dispositivo ya de confianza

HTML_OTP_DINAMICA = """
<form onsubmit="document.body.innerHTML='<input id=print_btn type=button value=Imprimir><p>Operación Exitosa N° DE RECIBO: 987654</p>'; return false;">
  <label>Ingrese su Clave Dinámica:</label>
  <input id="otp" name="otp" type="password" maxlength="8">
  <button type="reset">Regresar</button>
  <button id="acceptar" type="submit">Aceptar</button>
</form>
"""

HTML_OTP_CONTINGENCIA = """
<div id="vista">
  <h4>CLAVE DE OPERACIONES ESPECIALES</h4>
  <p>Consulte en su correo electrónico el mensajes de Banesco con la Clave de Operaciones Especiales que necesita para completar esta operación.</p>
  <button type="button">Regresar</button>
  <button type="button" onclick="mostrarCampo()">Aceptar</button>
</div>
<script>
function mostrarCampo() {
  document.getElementById('vista').innerHTML = `
    <form onsubmit="mostrarRecibo(); return false;">
      <label>Ingrese su Clave de Operaciones Especiales:</label>
      <input id="claveOperaciones" name="claveOperaciones" maxlength="8">
      <button type="reset">Regresar</button>
      <button type="button" onclick="mostrarRecibo()">Aceptar</button>
    </form>`;
}
function mostrarRecibo() {
  document.body.innerHTML = '<input id=print_btn type=button value=Imprimir><p>Operación Exitosa N° DE RECIBO: 123456</p>';
}
</script>
"""


@pytest.mark.asyncio
@pytest.mark.parametrize("html, esperado", [(HTML_NUEVO, True), (HTML_RECONOCIDO, None)])
async def test_casilla_equipo_frecuente(html, esperado):
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()
        page.set_default_timeout(2000)  # si bloqueara, el test fallaría rápido
        await page.set_content(html)
        await _marcar_si_visible(page.locator("#CBMachine"))  # no debe lanzar ni esperar
        if esperado:
            assert await page.locator("#CBMachine").is_checked()
        await browser.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "iframe_html, recibo_esperado",
    [(HTML_OTP_DINAMICA, "987654"), (HTML_OTP_CONTINGENCIA, "123456")],
)
async def test_ingresar_otp_soporta_clave_dinamica_y_contingencia(tmp_path, iframe_html, recibo_esperado):
    cfg = BanescoSettings(
        username=SecretStr("u"),
        password=SecretStr("p"),
        headless=True,
        timeout_ms=4000,
        storage_state=tmp_path / "state.json",
    )
    async with BanescoSession(cfg, tmp_path / "recibos") as s:
        await s.page.set_content('<iframe name="embedded"></iframe>')
        frame = s.page.frame(name="embedded")
        assert frame is not None
        await frame.set_content(iframe_html)

        async def fake_ask_otp(attempt: int, _since_ts: float) -> str:
            assert attempt == 1
            return "7654321"

        res = await s.ingresar_otp_y_recibo(fake_ask_otp)
        assert res.exito is True
        assert res.numero_recibo == recibo_esperado
        assert res.comprobante and res.comprobante.exists()
