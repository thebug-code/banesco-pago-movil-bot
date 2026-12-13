"""Automatización de BanescoOnline (Pago Móvil P2P) con Playwright.

Flujo (selectores tomados del reconocimiento real de las pantallas):

  Login.aspx → iframe #ctl00_cp_frmAplicacion
     1. #txtUsuario                         → #bAceptar
     2. #txtPrimeraR / #txtSegundaR (preguntas de seguridad) → #bAceptar
        (se omite si el dispositivo ya es "de uso frecuente")
     3. #txtClave + #CBMachine              → #bAceptar
  Default.aspx (menú) → "Pago Móvil" ▸ "Enviar Pago"
  aplicacion.aspx → iframe[name=embedded] (P2PWEB)
     formulario: #pref #tel #NacCli #ced #banco #monto #concepto → #Duplicidad
     ConfirPago: #butonPago
     validar:    #otp → #acceptar          ← aquí se pausa y se pide la clave por Telegram
     recibo:     texto "Operación Exitosa" + captura

Seguridad:
* Las credenciales solo se leen aquí (desde `BanescoSettings`) y nunca se registran en logs.
* Antes de pulsar "Pagar" en la pantalla de confirmación se comprueba que cédula, teléfono
  y monto mostrados por el banco coinciden con lo que se confirmó en Telegram.
* Si el banco no avanza de un paso (credenciales erróneas, pantalla nueva) se aborta sin reintentar,
  para no provocar bloqueos de la cuenta.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
import time
import unicodedata
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from playwright.async_api import (
    BrowserContext,
    Dialog,
    Locator,
    Page,
    Playwright,
    async_playwright,
)
from playwright.async_api import TimeoutError as PWTimeout

from .config import BanescoSettings
from .contacts import contactos_desde_filas
from .models import Contacto, PagoMovil, PagoResultado

log = logging.getLogger(__name__)

LOGIN_URL = "https://www.banesconline.com/mantis/Website/Login.aspx"
LOGIN_FRAME = "#ctl00_cp_frmAplicacion"
P2P_FRAME_NAME = "embedded"
P2P_FRAME = f"iframe[name='{P2P_FRAME_NAME}']"
# En Clave Dinámica tras pulsar Pagar sale directo #otp + #acceptar.
# En Contingencia (Clave de Operaciones Especiales por correo) Banesco muestra PRIMERO una pantalla
# informativa ("Consulte en su correo electrónico…") sin inputs y con botón "Aceptar", y tras pulsarlo
# pasa a la pantalla con el campo de clave ("Ingrese su Clave de Operaciones Especiales:").
OTP_INPUT_SEL = (
    "#otp, input:not([type='hidden']):not([type='submit']):not([type='button'])"
    ":not([type='reset']):not([type='checkbox']):not([type='radio']):not([type='image']):not([readonly])"
)
OTP_SUBMIT_SEL = (
    "#acceptar, #aceptar, button:has-text('Aceptar'), input[value='Aceptar'], "
    "a:has-text('Aceptar'), button[type='submit'], input[type='submit']"
)
MAX_OTP_ATTEMPTS = 2  # un reintento por si te equivocas al teclear; más arriesga bloqueo

AskOtp = Callable[[int, float], Awaitable[str]]  # (nº intento, epoch al pulsar Pagar) → clave
Notify = Callable[[str], Awaitable[None]]


class BanescoError(Exception):
    """Fallo en la automatización. `maybe_paid` = ya se envió la clave dinámica."""

    def __init__(self, message: str, *, maybe_paid: bool = False):
        super().__init__(message)
        self.maybe_paid = maybe_paid


class _SinFrecuente(Exception):
    """El beneficiario no se pudo usar desde Pagos Frecuentes (control de flujo interno)."""


class OtpTimeout(BanescoError):
    """El usuario no envió la clave dinámica a tiempo (o canceló)."""


# ---------------------------------------------------------------- utilidades
def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s)
    return "".join(c for c in s if not unicodedata.combining(c)).casefold()


def _ascii(s: str) -> str:
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s)


async def _pause(lo: float = 0.4, hi: float = 1.1) -> None:
    await asyncio.sleep(random.uniform(lo, hi))


async def _type(loc: Locator, text: str) -> None:
    """Escribe tecla a tecla con ritmo humano (evita detección anti-bot básica)."""
    await loc.wait_for(state="visible")
    await loc.click()
    await loc.fill("")
    for ch in text:
        await loc.press_sequentially(ch, delay=0)
        await asyncio.sleep(random.uniform(0.05, 0.19))
    await _pause(0.2, 0.5)


async def _marcar_si_visible(checkbox: Locator) -> None:
    """Marca la casilla solo si el banco la muestra.

    Con un dispositivo ya reconocido (cookies guardadas) BanescoOnline oculta la casilla
    "equipo de uso frecuente"; esperarla bloquearía el login.
    """
    if await checkbox.is_visible():
        await checkbox.check()


async def _click(loc: Locator) -> None:
    await loc.wait_for(state="visible")
    await _pause(0.3, 0.8)
    await loc.click()


# ---------------------------------------------------------------- sesión
class BanescoSession:
    """Context manager: abre el navegador, restaura cookies y las guarda al cerrar."""

    def __init__(self, cfg: BanescoSettings, receipts_dir: Path):
        self.cfg = cfg
        self.receipts_dir = receipts_dir
        self.debug_dir = cfg.storage_state.parent / "debug"
        self._pw: Playwright | None = None
        self._context: BrowserContext | None = None
        self.page: Page
        self.logged_in = False
        self.otp_submitted = False
        self.otp_requested_at: float = 0.0
        self.last_dialog: str | None = None

    # -- ciclo de vida
    async def __aenter__(self) -> BanescoSession:
        self._pw = await async_playwright().start()
        launch_opts: dict = {"headless": self.cfg.headless,
                             "args": ["--disable-blink-features=AutomationControlled"]}
        if self.cfg.headless:
            # Modo oculto "nuevo": usa el Chromium completo (no el headless-shell reducido),
            # que se comporta como un navegador normal.
            launch_opts["channel"] = "chromium"
        browser = await self._pw.chromium.launch(**launch_opts)
        kwargs: dict = dict(
            locale="es-VE",
            timezone_id="America/Caracas",
            viewport={"width": 1366, "height": 1100},
        )
        if self.cfg.headless:
            # Sin esto el navegador se identifica como "HeadlessChrome".
            kwargs["user_agent"] = (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
                f"Chrome/{browser.version} Safari/537.36"
            )
        state = self.cfg.storage_state
        try:
            self._context = await browser.new_context(
                **kwargs, storage_state=str(state) if state.exists() else None
            )
        except Exception:  # estado corrupto: se empieza limpio
            log.warning("storage_state ilegible; se inicia sesión de navegador nueva.")
            self._context = await browser.new_context(**kwargs)
        self._context.set_default_timeout(self.cfg.timeout_ms)
        self.page = await self._context.new_page()
        self.page.on("dialog", self._on_dialog)
        return self

    async def __aexit__(self, *exc) -> None:
        try:
            if self.logged_in:
                await self._save_state()
                try:  # cerrar sesión en el banco (best-effort)
                    await self.page.locator("#ctl00_btnSalir").click(timeout=3000)
                except Exception:
                    pass
        finally:
            if self._context:
                await self._context.browser.close()  # type: ignore[union-attr]
            if self._pw:
                await self._pw.stop()

    async def _on_dialog(self, dialog: Dialog) -> None:
        self.last_dialog = dialog.message
        log.warning("Diálogo del banco (%s) descartado.", dialog.type)
        await dialog.accept()

    async def _save_state(self) -> None:
        assert self._context
        path = self.cfg.storage_state
        path.parent.mkdir(parents=True, exist_ok=True)
        await self._context.storage_state(path=str(path))
        path.chmod(0o600)  # contiene cookies de sesión/dispositivo

    async def _debug_shot(self, name: str) -> None:
        """Captura local para depurar (puede mostrar datos de cuenta: no se envía a ningún lado)."""
        try:
            self.debug_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            slug = re.sub(r"\W+", "_", _ascii(name))
            await self.page.screenshot(
                path=str(self.debug_dir / f"{stamp}_{slug}.png"), full_page=True
            )
        except Exception:
            pass

    @asynccontextmanager
    async def _step(self, name: str) -> AsyncIterator[None]:
        try:
            yield
        except PWTimeout as exc:
            await self._debug_shot(name)
            raise BanescoError(f"Tiempo de espera agotado en: {name}") from exc

    # -- helpers de frames
    @property
    def _login(self):
        return self.page.frame_locator(LOGIN_FRAME)

    @property
    def _p2p(self):
        return self.page.frame_locator(P2P_FRAME)

    async def _p2p_text(self) -> str:
        """Texto visible + valores de inputs del iframe del Pago Móvil."""
        return await self._p2p.locator("body").evaluate(
            "b => b.innerText + ' ' + [...b.querySelectorAll('input,textarea,select')]"
            ".map(e => e.value).join(' ')"
        )

    async def _wait_p2p_url(self, fragment: str, timeout_ms: int) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_ms / 1000
        while loop.time() < deadline:
            fr = self.page.frame(name=P2P_FRAME_NAME)
            if fr and fragment.lower() in fr.url.lower():
                return True
            await asyncio.sleep(0.4)
        return False

    # ------------------------------------------------------------ 1. login
    async def _login_step(self) -> str:
        """Detecta en qué paso del login está la pantalla."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.cfg.timeout_ms / 1000
        while loop.time() < deadline:
            if "/website/default.aspx" in self.page.url.lower():
                return "dashboard"
            for step, sel in (
                ("clave", "#txtClave"),
                ("preguntas", "#txtPrimeraR"),
                ("usuario", "#txtUsuario"),
            ):
                try:
                    if await self._login.locator(sel).is_visible():
                        return step
                except PWTimeout:
                    pass
            await asyncio.sleep(0.5)
        raise BanescoError("No se reconoció ninguna pantalla de login")

    async def login(self) -> None:
        page, fl, cfg = self.page, self._login, self.cfg
        await page.goto(LOGIN_URL, wait_until="domcontentloaded")

        for _ in range(6):
            async with self._step("login"):
                step = await self._login_step()
                log.info("Login: paso '%s'", step)

                if step == "dashboard":
                    break

                if step == "usuario":
                    await _type(fl.locator("#txtUsuario"), cfg.username.get_secret_value())
                    await _click(fl.locator("#bAceptar"))
                    await fl.locator("#txtUsuario").wait_for(state="hidden")

                elif step == "preguntas":
                    await self._answer_security_questions()
                    await _click(fl.locator("#bAceptar"))
                    await fl.locator("#txtPrimeraR").wait_for(state="hidden")

                elif step == "clave":
                    await _type(fl.locator("#txtClave"), cfg.password.get_secret_value())
                    if cfg.trust_device:
                        await _marcar_si_visible(fl.locator("#CBMachine"))
                    await _click(fl.locator("#bAceptar"))
                    await page.wait_for_url(re.compile(r"/website/default\.aspx", re.I))
        else:
            raise BanescoError("El login no terminó tras varios pasos")

        # Menú principal cargado
        async with self._step("menú principal"):
            await page.get_by_text("Pago Móvil", exact=True).first.wait_for(state="attached")
        self.logged_in = True
        await self._save_state()
        await self._close_notices()

    async def _answer_security_questions(self) -> None:
        """Asocia cada respuesta con su campo según el orden en que aparece la pregunta."""
        body = _norm(await self._login.locator("body").inner_text())
        found = sorted(
            (idx, ans)
            for key, ans in self.cfg.security_answers.items()
            if (idx := body.find(_norm(key))) >= 0
        )
        if len(found) < 2:
            await self._debug_shot("preguntas_no_reconocidas")
            raise BanescoError(
                "No reconocí las preguntas de seguridad en pantalla. "
                "Revisa las palabras clave en BANESCO_SECURITY_ANSWERS."
            )
        for sel, (_, answer) in zip(("#txtPrimeraR", "#txtSegundaR"), found[:2], strict=True):
            await _type(self._login.locator(sel), answer.get_secret_value())

    async def _close_notices(self) -> None:
        """Cierra avisos modales del dashboard si los hay (best-effort)."""
        try:
            btn = self.page.locator(".modal.show .close, .modal.in .close, button.close").first
            if await btn.is_visible():
                await btn.click(timeout=2000)
        except Exception:
            pass

    # ------------------------------------------------------ 2. navegación
    async def abrir_pago_movil(self) -> None:
        page = self.page
        async with self._step("menú Pago Móvil ▸ Enviar Pago"):
            menu = page.get_by_text("Pago Móvil", exact=True).first
            try:
                await menu.hover(timeout=5000)
            except PWTimeout:
                pass
            link = page.get_by_role("link", name="Enviar Pago", exact=True).first
            try:
                await link.click(timeout=5000)
            except PWTimeout:  # submenú oculto: se dispara el clic directamente
                await link.dispatch_event("click")

        async with self._step("formulario de Pago Móvil"):
            await self._p2p.locator("#monto").wait_for(state="visible")

    # ------------------------------------------------------ 3. formulario
    async def llenar_formulario(self, pago: PagoMovil) -> None:
        f, c = self._p2p, pago.contacto
        async with self._step("llenar formulario"):
            # Si está en Pagos Frecuentes, el banco llena los datos del beneficiario;
            # si no, o si algo no cuadra, se escriben a mano.
            if not await self._seleccionar_frecuente(c):
                await f.locator("#pref").select_option(value=c.telefono_prefijo)
                await _type(f.locator("#tel"), c.telefono_local)
                await f.locator("#NacCli").select_option(value=c.nacionalidad)
                await _type(f.locator("#ced"), c.cedula_numero)
                await f.locator("#banco").select_option(value=c.banco_codigo)
            await _type(f.locator("#monto"), pago.monto_ves_banco)
            await _type(f.locator("#concepto"), _ascii(pago.concepto)[:30] or "pago")

            # Verificación: lo escrito en el formulario debe coincidir con lo confirmado
            checks = {
                "teléfono": (await f.locator("#tel").input_value(), c.telefono_local),
                "cédula": (await f.locator("#ced").input_value(), c.cedula_numero),
                "monto": (await f.locator("#monto").input_value(), pago.monto_ves_banco),
            }
            for nombre, (got, want) in checks.items():
                if _digits(got) != _digits(want):
                    await self._debug_shot(f"mismatch_{nombre}")
                    raise BanescoError(
                        f"El campo '{nombre}' quedó distinto de lo confirmado; se aborta sin pagar."
                    )
            if await f.locator("#banco").input_value() != c.banco_codigo:
                raise BanescoError("El banco seleccionado no coincide; se aborta sin pagar.")

            await _click(f.locator("#Duplicidad"))  # botón "Pagar" del formulario

    async def _seleccionar_frecuente(self, c: Contacto) -> bool:
        """Selecciona al beneficiario en la tabla 'Pagos Frecuentes' (el banco autollena el form).

        Devuelve True solo si lo encontró (cédula + teléfono + banco) y el formulario quedó con
        exactamente sus datos. Ante cualquier duda devuelve False y deja el formulario limpio.
        """
        f = self._p2p
        try:
            await _click(f.locator("#buttonId"))  # abre la tabla de pagos frecuentes
            await f.locator("#usu_frecuentes").wait_for(state="visible")
            await f.locator("input[type='search']").first.fill(c.cedula_numero.lstrip("0"))
            await _pause(0.4, 0.8)

            filas = f.locator("#usu_frecuentes tbody tr:visible")
            datos = await filas.evaluate_all(
                "rows => rows.map(r => [...r.querySelectorAll('td')].map(td => td.innerText.trim()))"
            )
            for i, celdas in enumerate(datos):
                if (
                    len(celdas) >= 5
                    and _digits(celdas[3]) == c.telefono
                    and celdas[4] == c.banco_codigo
                    and _digits(celdas[2]).lstrip("0") == c.cedula_numero.lstrip("0")
                ):
                    await _pause(0.3, 0.7)
                    await filas.nth(i).locator("button").first.click()
                    break
            else:
                raise _SinFrecuente("no está en la lista")

            await asyncio.sleep(0.5)  # el banco rellena los campos
            if not await self._formulario_coincide(c):
                raise _SinFrecuente("el banco llenó datos distintos")
            log.info("Beneficiario seleccionado desde Pagos Frecuentes.")
            return True
        except Exception as exc:  # no usar el atajo nunca debe impedir el pago
            log.info("Pago frecuente no usado (%s); se llena a mano.", type(exc).__name__)
            await self._limpiar_formulario()
            return False

    async def _formulario_coincide(self, c: Contacto) -> bool:
        f = self._p2p
        return (
            await f.locator("#pref").input_value() == c.telefono_prefijo
            and _digits(await f.locator("#tel").input_value()) == c.telefono_local
            and await f.locator("#NacCli").input_value() == c.nacionalidad
            and _digits(await f.locator("#ced").input_value()).lstrip("0") == c.cedula_numero.lstrip("0")
            and await f.locator("#banco").input_value() == c.banco_codigo
        )

    async def _limpiar_formulario(self) -> None:
        """Cierra la tabla de frecuentes y reinicia el formulario ('Borrar'), best-effort."""
        f = self._p2p
        try:
            cerrar = f.locator("button:has-text('×')").first
            if await cerrar.is_visible():
                await cerrar.click(timeout=2000)
            else:
                await self.page.keyboard.press("Escape")
            borrar = f.locator("#habilitar")  # botón "Borrar": reinicia y habilita los campos
            if await borrar.is_visible():
                await borrar.click(timeout=2000)
        except Exception:
            pass

    # --------------------------------------------- 4. confirmación del banco
    async def confirmar_datos(self, pago: PagoMovil) -> None:
        f, c = self._p2p, pago.contacto
        async with self._step("pantalla de confirmación"):
            reached = False
            clicked_modal = False
            loop = asyncio.get_running_loop()
            deadline = loop.time() + self.cfg.timeout_ms / 1000
            while loop.time() < deadline:
                if await self._wait_p2p_url("ConfirPago", 800):
                    reached = True
                    break
                # Posible ventana intermedia con botón "Aceptar" (#enviar)
                if not clicked_modal and await f.locator("#enviar").is_visible():
                    clicked_modal = True
                    log.info("Ventana intermedia detectada: pulsando 'Aceptar'.")
                    await _click(f.locator("#enviar"))
            if not reached:
                await self._debug_shot("sin_confirmacion")
                detail = f" Mensaje del banco: {self.last_dialog}" if self.last_dialog else ""
                raise BanescoError("El banco no mostró la pantalla de confirmación." + detail)

            await f.locator("#butonPago").wait_for(state="visible")
            text_digits = _digits(await self._p2p_text())

            esperado = {
                "cédula": c.cedula_numero.lstrip("0"),
                "teléfono": c.telefono_local,
                "monto": _digits(pago.monto_ves_banco),
            }
            for nombre, valor in esperado.items():
                if valor not in text_digits:
                    await self._debug_shot(f"confirmacion_{nombre}")
                    raise BanescoError(
                        f"La confirmación del banco no muestra el {nombre} esperado; "
                        "se aborta antes de pagar."
                    )
            self.otp_requested_at = time.time()
            await _click(f.locator("#butonPago"))

    # ------------------------------------------- pagos frecuentes (solo lectura)
    async def leer_frecuentes(self) -> list[list[str]]:
        """Lee la tabla 'Pagos Frecuentes' del formulario (no envía ni modifica nada)."""
        f = self._p2p
        filas: list[list[str]] = []
        async with self._step("pagos frecuentes"):
            await _click(f.locator("#buttonId"))  # botón "Pago Frecuente": abre la tabla
            await f.locator("#usu_frecuentes").wait_for(state="visible")
            try:  # 100 filas por página
                await f.locator("select[name='usu_frecuentes_length']").select_option("100")
            except PWTimeout:
                pass
            for _ in range(30):  # tope de páginas
                filas += await f.locator("#usu_frecuentes tbody tr").evaluate_all(
                    "rows => rows.map(r => [...r.querySelectorAll('td')].map(td => td.innerText.trim()))"
                )
                nxt = f.locator("#usu_frecuentes_next")
                clases = (await nxt.get_attribute("class") or "") + (
                    await nxt.locator("xpath=..").get_attribute("class") or ""
                )
                if "disabled" in clases:
                    break
                await nxt.click()
                await _pause(0.3, 0.6)
        return filas

    async def _wait_recibo(self, timeout_ms: int) -> bool:
        f = self._p2p
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_ms / 1000
        while loop.time() < deadline:
            fr = self.page.frame(name=P2P_FRAME_NAME)
            if fr and "recibo" in fr.url.lower():
                return True
            try:
                if await f.locator("#print_btn").is_visible():
                    return True
            except PWTimeout:
                pass
            await asyncio.sleep(0.4)
        return False

    async def _esperar_pantalla_clave(self, otp_box: Locator, submit_btn: Locator) -> None:
        """Llega al campo de clave, pasando antes por el aviso 'Consulte en su correo…' si aparece."""
        f = self._p2p
        await f.locator("#butonPago").wait_for(state="hidden")

        clicked_aviso = False
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.cfg.timeout_ms / 1000
        while loop.time() < deadline:
            if await otp_box.is_visible():
                return
            if not clicked_aviso:
                texto = _norm(await self._p2p_text())
                if (
                    ("consulte en su correo" in texto or "clave de operaciones especiales" in texto)
                    and not await otp_box.is_visible()
                    and await submit_btn.is_visible()
                ):
                    clicked_aviso = True
                    log.info("Aviso de Clave de Operaciones Especiales detectado: pulsando 'Aceptar'.")
                    await _click(submit_btn)
                    await asyncio.sleep(0.6)
                    continue
            await asyncio.sleep(0.4)
        raise PWTimeout("No apareció el campo para ingresar la clave.")

    # --------------------------------------------- 5. clave dinámica / contingencia + recibo
    async def ingresar_otp_y_recibo(self, ask_otp: AskOtp) -> PagoResultado:
        f = self._p2p
        otp_box = f.locator(OTP_INPUT_SEL).first
        submit_btn = f.locator(OTP_SUBMIT_SEL).first
        async with self._step("pantalla de clave dinámica / operaciones especiales"):
            await self._esperar_pantalla_clave(otp_box, submit_btn)

        since_ts = self.otp_requested_at or time.time()
        for attempt in range(1, MAX_OTP_ATTEMPTS + 1):
            raw = await ask_otp(attempt, since_ts)  # ← pausa: Telegram o lectura automática de Gmail
            otp = _digits(raw)
            if not 4 <= len(otp) <= 8:
                if attempt == MAX_OTP_ATTEMPTS:
                    raise BanescoError("La clave recibida no tiene un formato válido.")
                continue

            async with self._step("enviar clave"):
                await _type(otp_box, otp)
                self.otp_submitted = True  # desde aquí el pago podría haberse ejecutado
                await _click(submit_btn)

            if await self._wait_recibo(max(self.cfg.timeout_ms, 30_000)):
                break
            # Si seguimos en la pantalla de la clave, fue rechazada
            if await otp_box.is_visible() and attempt < MAX_OTP_ATTEMPTS:
                self.otp_submitted = False
                log.warning("Clave rechazada; reintento %d.", attempt + 1)
                continue
            await self._debug_shot("otp_sin_recibo")
            raise BanescoError(
                "El banco no mostró el recibo tras enviar la clave.",
                maybe_paid=self.otp_submitted and not await otp_box.is_visible(),
            )

        return await self._leer_recibo()

    async def _leer_recibo(self) -> PagoResultado:
        async with self._step("recibo"):
            await self._p2p.locator("#print_btn").wait_for(state="visible")
            await asyncio.sleep(0.8)  # deja terminar de pintar

        text = await self._p2p_text()
        m = re.search(r"N°\s*DE\s*RECIBO:\s*(\d+)", text, re.I)
        exito = "operacion exitosa" in _norm(text)

        self.receipts_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = self.receipts_dir / f"comprobante_{stamp}.png"
        try:
            await self.page.locator(P2P_FRAME).screenshot(path=str(path))
        except Exception:
            await self.page.screenshot(path=str(path), full_page=True)

        return PagoResultado(
            exito=exito,
            numero_recibo=m.group(1) if m else None,
            comprobante=path,
            mensaje="Operación exitosa." if exito else "El recibo no indica operación exitosa.",
        )


# ---------------------------------------------------------------- API pública
async def ejecutar_pago_movil(
    pago: PagoMovil,
    cfg: BanescoSettings,
    receipts_dir: Path,
    *,
    ask_otp: AskOtp,
    notify: Notify,
) -> PagoResultado:
    """Ejecuta el pago completo. `ask_otp` se invoca solo al llegar a la pantalla de la clave."""
    async with BanescoSession(cfg, receipts_dir) as s:
        try:
            await notify("🔑 Iniciando sesión en BanescoOnline…")
            await s.login()
            await notify("📝 Sesión iniciada. Llenando el formulario de Pago Móvil…")
            await s.abrir_pago_movil()
            await s.llenar_formulario(pago)
            await s.confirmar_datos(pago)
            return await s.ingresar_otp_y_recibo(ask_otp)
        except BanescoError as exc:
            if s.otp_submitted:
                exc.maybe_paid = True
            raise
        except PWTimeout as exc:
            await s._debug_shot("timeout")
            raise BanescoError("Tiempo de espera agotado", maybe_paid=s.otp_submitted) from exc


async def leer_pagos_frecuentes(cfg: BanescoSettings, receipts_dir: Path) -> list[Contacto]:
    """Inicia sesión y devuelve los pagos frecuentes registrados en Banesco. No requiere clave dinámica."""
    async with BanescoSession(cfg, receipts_dir) as s:
        await s.login()
        await s.abrir_pago_movil()
        return contactos_desde_filas(await s.leer_frecuentes())
