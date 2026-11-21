import pytest
from playwright.async_api import async_playwright

from pagomovil.banesco_bot import _marcar_si_visible

HTML_NUEVO = '<input id="txtClave" type="password"><label><input id="CBMachine" type="checkbox"> equipo</label>'
HTML_RECONOCIDO = '<input id="txtClave" type="password">'  # sin casilla: dispositivo ya de confianza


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
