import pytest


@pytest.mark.asyncio
async def test_enviar_reintenta_ante_corte_de_red(monkeypatch):
    from telegram.error import NetworkError, TimedOut

    import pagomovil.main as m

    async def sin_espera(_):
        pass

    monkeypatch.setattr(m.asyncio, "sleep", sin_espera)
    llamadas = []

    async def envio(*a, **k):
        llamadas.append(1)
        if len(llamadas) < 3:
            raise TimedOut("Timed out")
        return "enviado"

    assert await m._enviar(envio, 1, x=2) == "enviado"
    assert len(llamadas) == 3

    async def siempre_falla(*a, **k):
        raise NetworkError("sin red")

    with pytest.raises(NetworkError):
        await m._enviar(siempre_falla)
