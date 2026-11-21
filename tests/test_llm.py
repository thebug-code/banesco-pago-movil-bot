from types import SimpleNamespace

import pytest
from pydantic import SecretStr

from pagomovil.llm import Interprete, gemini_tools, parse_gemini, to_gemini_schema


def test_schema_conversion_for_gemini():
    decls = gemini_tools()[0]["functionDeclarations"]
    pago = next(d for d in decls if d["name"] == "preparar_pago_movil")
    params = pago["parameters"]
    assert params["type"] == "OBJECT"
    assert params["properties"]["monto"]["type"] == "NUMBER"
    assert params["properties"]["moneda"]["enum"] == ["USD", "VES"]
    assert "additionalProperties" not in str(params)
    # herramienta sin parámetros: Gemini no admite objeto vacío
    tasa = next(d for d in decls if d["name"] == "consultar_tasa_bcv")
    assert "parameters" not in tasa


def test_to_gemini_schema_drops_unsupported_keys():
    out = to_gemini_schema({"type": "object", "additionalProperties": False, "required": [],
                            "properties": {"x": {"type": "string"}}})
    assert out == {"type": "OBJECT", "properties": {"x": {"type": "STRING"}}}


def test_parse_function_call():
    data = {"candidates": [{"content": {"parts": [{"functionCall": {
        "name": "preparar_pago_movil",
        "args": {"contacto": "Luis", "monto": 10, "moneda": "VES"}}}]}}]}
    kind, payload = parse_gemini(data)
    assert kind == "tool" and payload["name"] == "preparar_pago_movil"
    assert payload["input"]["moneda"] == "VES"


def test_parse_text_and_empty():
    assert parse_gemini({"candidates": [{"content": {"parts": [{"text": "¿En qué moneda?"}]}}]}) == (
        "text", "¿En qué moneda?")
    assert parse_gemini({})[0] == "text"  # respuesta bloqueada / sin candidatos


def _cfg(anthropic=None, gemini=None):
    return SimpleNamespace(
        anthropic_api_key=SecretStr(anthropic) if anthropic else None,
        gemini_api_key=SecretStr(gemini) if gemini else None,
        anthropic_model="claude-haiku-5-5", gemini_model="gemini-2.5-flash", gemini_timeout_s=60.0,
    )


def test_provider_selection():
    assert Interprete(_cfg(anthropic="sk-ant-x", gemini="g")).proveedor == "anthropic"
    assert Interprete(_cfg(gemini="g")).proveedor == "gemini"
    with pytest.raises(RuntimeError):
        Interprete(_cfg())


def test_elegir_modelo_flash():
    from pagomovil.llm import elegir_modelo_flash

    gc = ["generateContent"]
    models = [
        {"name": "models/gemini-2.0-flash", "supportedGenerationMethods": gc},
        {"name": "models/gemini-2.5-flash", "supportedGenerationMethods": gc},
        {"name": "models/gemini-2.5-flash-lite", "supportedGenerationMethods": gc},
        {"name": "models/gemini-3-flash-preview", "supportedGenerationMethods": gc},
        {"name": "models/gemini-2.5-pro", "supportedGenerationMethods": gc},
        {"name": "models/gemini-2.5-flash-image", "supportedGenerationMethods": gc},
        {"name": "models/gemini-9-flash", "supportedGenerationMethods": ["embedContent"]},
    ]
    assert elegir_modelo_flash(models) == "gemini-2.5-flash"  # estable gana al preview
    assert elegir_modelo_flash(models[3:4]) == "gemini-3-flash-preview"  # solo hay preview
    assert elegir_modelo_flash([]) is None


@pytest.mark.asyncio
async def test_gemini_404_se_resuelve_solo():
    import httpx

    llamadas = []

    def handler(request: httpx.Request) -> httpx.Response:
        llamadas.append(request.url.path)
        assert "key=" not in str(request.url)  # la clave no va en la URL
        if request.url.path.endswith("gemini-2.5-flash:generateContent"):
            return httpx.Response(404, json={"error": {"message": "not found"}})
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"models": [
                {"name": "models/gemini-3-flash", "supportedGenerationMethods": ["generateContent"]}]})
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"functionCall": {
            "name": "consultar_tasa_bcv", "args": {}}}]}}]})

    it = Interprete(_cfg(gemini="g"))
    it._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    kind, data = await it.interpretar("tasa")
    assert (kind, data["name"]) == ("tool", "consultar_tasa_bcv")
    assert it._gemini_model == "gemini-3-flash"
    assert llamadas[-1].endswith("gemini-3-flash:generateContent")
    # segunda llamada: ya no vuelve a listar modelos
    await it.interpretar("tasa")
    assert sum(p.endswith("/models") for p in llamadas) == 1


@pytest.mark.asyncio
async def test_gemini_503_reintenta_y_luego_usa_alternativa(monkeypatch):
    import httpx

    import pagomovil.llm as llm

    async def sin_espera(_):
        pass

    monkeypatch.setattr(llm.asyncio, "sleep", sin_espera)
    posts = []

    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p.endswith("/models"):
            return httpx.Response(200, json={"models": [
                {"name": "models/gemini-3.8-flash", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemini-2.5-flash", "supportedGenerationMethods": ["generateContent"]}]})
        posts.append(p.split("/")[-1])
        if "gemini-3.8-flash" in p:
            return httpx.Response(503, json={"error": {"message": "overloaded"}})
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "ok"}]}}]})

    it = Interprete(_cfg(gemini="g"))
    it._gemini_model = "gemini-3.8-flash"
    it._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert await it.interpretar("hola") == ("text", "ok")
    assert posts == ["gemini-3.8-flash:generateContent"] * 3 + ["gemini-2.5-flash:generateContent"]
    assert it._gemini_model == "gemini-3.8-flash"  # la alternativa fue solo para esta petición


@pytest.mark.asyncio
async def test_gemini_503_persistente_da_error_claro(monkeypatch):
    import httpx

    import pagomovil.llm as llm
    from pagomovil.llm import LLMError

    async def sin_espera(_):
        pass

    monkeypatch.setattr(llm.asyncio, "sleep", sin_espera)
    it = Interprete(_cfg(gemini="g"))
    it._http = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"models": []}) if r.url.path.endswith("/models")
        else httpx.Response(503, json={})))
    with pytest.raises(LLMError, match="503.*saturado"):
        await it.interpretar("hola")


@pytest.mark.asyncio
async def test_gemini_timeout_se_reintenta(monkeypatch):
    import httpx

    import pagomovil.llm as llm
    from pagomovil.llm import LLMError

    async def sin_espera(_):
        pass

    monkeypatch.setattr(llm.asyncio, "sleep", sin_espera)
    intentos = []

    def handler(request: httpx.Request) -> httpx.Response:
        intentos.append(1)
        if len(intentos) < 3:
            raise httpx.ReadTimeout("lento", request=request)
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "ok"}]}}]})

    it = Interprete(_cfg(gemini="g"))
    it._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert await it.interpretar("hola") == ("text", "ok")  # 2 timeouts y luego responde
    assert len(intentos) == 3

    # si siempre se agota el tiempo: mensaje claro, sin colgarse
    it2 = Interprete(_cfg(gemini="g"))
    def siempre_lento(request):
        raise httpx.ReadTimeout("lento", request=request)
    it2._http = httpx.AsyncClient(transport=httpx.MockTransport(siempre_lento))
    with pytest.raises(LLMError, match="tardó demasiado"):
        await it2.interpretar("hola")
