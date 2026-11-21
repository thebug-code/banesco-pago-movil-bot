import pytest
from pydantic import SecretStr

from pagomovil.banesco_bot import BanescoSession
from pagomovil.config import BanescoSettings


@pytest.mark.asyncio
@pytest.mark.parametrize("headless", [True])
async def test_modo_oculto_no_se_anuncia_como_headless(tmp_path, headless):
    cfg = BanescoSettings(
        username=SecretStr("u"), password=SecretStr("p"),
        headless=headless, timeout_ms=3000, storage_state=tmp_path / "estado.json",
    )
    async with BanescoSession(cfg, tmp_path) as s:
        await s.page.set_content("<h1>hola</h1>")
        ua = await s.page.evaluate("navigator.userAgent")
        webdriver = await s.page.evaluate("navigator.webdriver")
        assert "Headless" not in ua and "Chrome/" in ua
        assert webdriver in (False, None)
        # la captura (que se envía como comprobante) funciona sin ventana
        await s.page.screenshot(path=str(tmp_path / "prueba.png"))
        assert (tmp_path / "prueba.png").stat().st_size > 1000
