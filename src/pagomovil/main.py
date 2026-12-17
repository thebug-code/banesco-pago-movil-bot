"""Bot de Telegram: interpreta la instrucción con Claude, pide confirmación y ejecuta el pago.

Arquitectura de seguridad:
* Claude solo recibe el TEXTO de tu instrucción. Nunca ve credenciales, contactos,
  cédulas, teléfonos ni la clave dinámica: solo devuelve {contacto, monto_usd, concepto}.
* El contacto se resuelve localmente (contactos.json) y la tasa viene del BCV.
* Nada se ejecuta sin que pulses [Confirmar Pago] en Telegram (token de un solo uso, caduca).
* El bot ignora a cualquier usuario distinto de TELEGRAM_ALLOWED_USER_ID.
* Un tope (MAX_USD_PER_PAYMENT) frena montos absurdos por mala interpretación.

Ejecutar:  PYTHONPATH=src python -m pagomovil.main
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
import secrets
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import NetworkError, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from .bancos import construir_contacto
from .banesco_bot import BanescoError, OtpTimeout, ejecutar_pago_movil, leer_pagos_frecuentes
from .bcv_scraper import BCVError, get_bcv_rate, usd_to_ves
from .config import Settings, get_settings
from .contacts import (
    ContactoAmbiguo,
    ContactoNoEncontrado,
    contact_exists,
    find_contact,
    load_contacts,
    load_frecuentes,
    save_contact,
    save_frecuentes,
)
from .escaner import EscanerImagen, parsear_monto_seguimiento
from .gemini import GeminiClient
from .gmail_otp import GmailOtpReader
from .llm import Interprete, LLMError
from .models import Contacto, PagoMovil
from .openrouter import OpenRouterClient
from .voz import Transcriptor

log = logging.getLogger("pagomovil")

CONFIRM_TTL_S = 300  # la confirmación caduca (la tasa podría cambiar)

# ---------------------------------------------------------------- formato
def fmt_num(x: Decimal, places: int = 2) -> str:
    """1234.5 → '1.234,50' (formato venezolano)."""
    s = f"{x:,.{places}f}"
    return s.replace(",", "X").replace(".", ",").replace("X", ".")


def resumen(pago: PagoMovil, tasa_fecha: str, fuente: str) -> str:
    c = pago.contacto
    e = html.escape
    nota = "\n⚠️ <i>Tasa tomada de la caché de hoy (el BCV no respondió).</i>" if fuente == "cache" else ""
    conversion = (
        f"📈 <b>Tasa BCV:</b> {fmt_num(pago.tasa_bcv, 4)} Bs/USD ({tasa_fecha})\n"
        f"💵 <b>Monto USD:</b> {fmt_num(pago.monto_usd)}\n"
        if pago.monto_usd is not None and pago.tasa_bcv is not None
        else ""
    )
    return (
        "<b>Resumen del Pago Móvil</b>\n\n"
        f"👤 <b>Beneficiario:</b> {e(c.nombre)}\n"
        f"🪪 <b>Cédula:</b> {e(c.cedula)}\n"
        f"🏦 <b>Banco:</b> {e(c.banco_nombre)} ({c.banco_codigo})\n"
        f"📱 <b>Teléfono:</b> {c.telefono_prefijo}-{c.telefono_local}\n"
        f"{conversion}"
        f"💰 <b>Total a pagar:</b> {fmt_num(pago.monto_ves)} Bs\n"
        f"📝 <b>Concepto:</b> {e(pago.concepto)}"
        f"{nota}"
    )


# ---------------------------------------------------------------- estado
@dataclass
class Pendiente:
    pago: PagoMovil
    expira: float


def _state(app: Application) -> dict:
    d = app.bot_data
    d.setdefault("pendientes", {})  # token → Pendiente
    d.setdefault("guardables", {})  # token → (Contacto, nombre_explicito, expira)
    d.setdefault("borrador_contacto", None)  # (Contacto, nombre_explicito, guardar, expira)
    d.setdefault("pendiente_nombre", None)  # (Contacto, expira)
    d.setdefault("otp_future", None)
    d.setdefault("otp_task", None)
    d.setdefault("lock", asyncio.Lock())
    d.setdefault("tareas", set())
    return d


def _cfg(app: Application) -> Settings:
    return app.bot_data["cfg"]


# ---------------------------------------------------------------- handlers
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    metodo = (
        "📧 Clave por correo (automático)"
        if _cfg(ctx.application).banesco.otp_method == "email"
        else "🔐 Clave Dinámica por Telegram"
    )
    await update.message.reply_text(
        "Hola. Puedes:\n"
        "• Escribir o mandar nota de voz: «Haz un pago móvil a Anthony de 30 dólares a tasa BCV»\n"
        "• Pagar a datos directos: «Paga 15$ a 0414-1234567 V25123456 Mercantil»\n"
        "• Enviar una foto/captura con los datos de Pago Móvil (con el monto en la foto, en el pie o en el siguiente mensaje)\n"
        "• Agregar una persona: «Agrega a María: 0412-1234567, 25123456, Banesco»\n\n"
        f"Método activo: {metodo}\n\n"
        "/tasa – ver la tasa del BCV\n"
        "/contactos – ver tus contactos guardados\n"
        "/sincronizar – actualizar tus pagos frecuentes de Banesco\n"
        "/cancelar – cancelar la espera actual"
    )


async def cmd_tasa(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await _responder_tasa(update)


async def cmd_contactos(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    cfg = _cfg(ctx.application)
    lista = load_contacts(cfg.contacts_file)
    if not lista:
        await update.message.reply_text(
            "No tienes contactos guardados aún.\n"
            "Escríbeme algo como «Agrega a María: 0414-1234567, V25123456, Mercantil» o manda una foto con sus datos."
        )
        return
    lineas = ["<b>Contactos guardados:</b>\n"]
    for c in lista:
        apodos = f" <i>({', '.join(html.escape(a) for a in c.alias)})</i>" if c.alias else ""
        lineas.append(f"• <b>{html.escape(c.nombre)}</b>{apodos} — {html.escape(c.banco_nombre)} ({c.banco_codigo})")
    await update.message.reply_text("\n".join(lineas), parse_mode="HTML")


async def cmd_cancelar(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    st = _state(ctx.application)
    fut = st["otp_future"]
    task: asyncio.Task | None = st["otp_task"]
    if fut and not fut.done():
        fut.set_exception(OtpTimeout("Cancelado por el usuario."))
        await update.message.reply_text("Cancelado.")
    elif task and not task.done():
        task.cancel()
        await update.message.reply_text("Cancelado.")
    elif st["borrador_contacto"] is not None or st["pendiente_nombre"] is not None:
        st["borrador_contacto"] = None
        st["pendiente_nombre"] = None
        await update.message.reply_text("Cancelado.")
    else:
        await update.message.reply_text("No hay nada que cancelar.")


async def _responder_tasa(update: Update) -> None:
    try:
        r = await get_bcv_rate()
    except BCVError as exc:
        await update.message.reply_text(f"No pude obtener la tasa del BCV: {exc}")
        return
    await update.message.reply_text(f"Tasa BCV: {fmt_num(r.usd, 4)} Bs/USD ({r.fetched_on:%d/%m/%Y})")


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    app, st = ctx.application, _state(ctx.application)
    cfg = _cfg(app)
    msg = update.message
    texto = (msg.text or "").strip()

    # 1) ¿Es la clave dinámica que el bot está esperando?
    fut = st["otp_future"]
    if fut and not fut.done() and re.fullmatch(r"\d{4,8}", texto):
        fut.set_result(texto)
        try:
            await msg.delete()  # no dejar la clave en el historial del chat
        except Exception:
            pass
        return

    if st["lock"].locked():
        await msg.reply_text("Hay un pago en curso. Espera a que termine (o usa /cancelar).")
        return

    await _procesar_instruccion(update, ctx, texto)


async def _procesar_instruccion(update: Update, ctx: ContextTypes.DEFAULT_TYPE, texto: str) -> None:
    """Interpreta una instrucción (escrita, o transcrita de una nota de voz) y prepara el pago."""
    app, st, cfg = ctx.application, _state(ctx.application), _cfg(ctx.application)
    msg = update.message
    ahora = time.monotonic()

    # 1) ¿Está respondiendo con el nombre para guardar un contacto recién escaneado?
    pend_nom = st["pendiente_nombre"]
    if pend_nom is not None:
        contacto_pend, expira = pend_nom
        st["pendiente_nombre"] = None
        if ahora <= expira:
            nombre_limpio = re.sub(r"\s+", " ", texto).strip()[:60]
            if nombre_limpio and not re.search(r"\b(paga|pago|dolar|bs|bolivar|tasa)\b", nombre_limpio, re.I):
                contacto_nom = contacto_pend.model_copy(update={"nombre": nombre_limpio})
                agregado, guardado = save_contact(cfg.contacts_file, contacto_nom)
                if agregado:
                    await msg.reply_text(
                        f"💾 Contacto guardado: <b>{html.escape(guardado.nombre)}</b> "
                        f"({html.escape(guardado.cedula)} · {html.escape(guardado.banco_nombre)} · "
                        f"{guardado.telefono_prefijo}-{guardado.telefono_local})",
                        parse_mode="HTML",
                    )
                else:
                    await msg.reply_text(
                        f"ℹ️ Esos datos ya estaban guardados como <b>{html.escape(guardado.nombre)}</b>.",
                        parse_mode="HTML",
                    )
                return

    # 2) ¿Mandó antes una imagen con datos sin monto y ahora indica el monto?
    borrador = st["borrador_contacto"]
    if borrador is not None:
        contacto_b, nombre_exp, guardar_b, expira = borrador
        if ahora > expira:
            st["borrador_contacto"] = None
        elif parsed := parsear_monto_seguimiento(texto):
            st["borrador_contacto"] = None
            monto_b, moneda_b, tasa_b, concepto_b = parsed
            await _crear_y_mostrar_resumen(
                app,
                msg,
                contacto_b,
                monto=monto_b,
                moneda=moneda_b,
                tasa=tasa_b,
                concepto=concepto_b,
                nombre_explicito=nombre_exp,
                guardar_contacto=guardar_b,
            )
            return

    # 3) Interpretar con el LLM
    await msg.chat.send_action("typing")
    try:
        interprete: Interprete = app.bot_data["llm"]
        kind, data = await interprete.interpretar(texto)
    except LLMError as exc:
        log.error("Error del intérprete (%s): %s", interprete.proveedor, exc)
        await msg.reply_text(f"No pude consultar al intérprete: {exc}")
        return

    if kind == "text":
        await msg.reply_text(str(data))
        return

    name, args = data["name"], data["input"]  # type: ignore[index]
    if name == "consultar_tasa_bcv":
        await _responder_tasa(update)
        return
    if name == "preparar_pago_directo":
        await _preparar_pago_directo(update, ctx, args)
        return
    if name == "agregar_contacto":
        await _agregar_contacto(update, ctx, args)
        return

    await _preparar_pago(update, ctx, args)


async def on_voice(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Nota de voz → transcripción → mismo flujo que el texto (con el 'Entendí: …' a la vista)."""
    app, st, cfg = ctx.application, _state(ctx.application), _cfg(ctx.application)
    msg = update.message

    # La clave dinámica se acepta SOLO por texto: una nota de voz con dígitos queda en el chat
    fut = st["otp_future"]
    if fut and not fut.done():
        await msg.reply_text("La clave dinámica envíala escrita, no por voz.")
        try:
            await msg.delete()
        except Exception:
            pass
        return

    if st["lock"].locked():
        await msg.reply_text("Hay un pago en curso. Espera a que termine (o usa /cancelar).")
        return

    stt: Transcriptor | None = app.bot_data.get("stt")
    if stt is None:
        await msg.reply_text("Para entender notas de voz necesito GEMINI_API_KEY en el .env.")
        return

    voz = msg.voice
    if voz.duration and voz.duration > cfg.voice_max_seconds:
        await msg.reply_text(f"Esa nota es muy larga (máximo {cfg.voice_max_seconds} s). Hazla más corta.")
        return
    if voz.file_size and voz.file_size > 2_000_000:
        await msg.reply_text("Ese audio pesa demasiado.")
        return

    await msg.chat.send_action("typing")
    try:
        archivo = await voz.get_file()
        audio = bytes(await archivo.download_as_bytearray())
        texto = await stt.transcribir(audio, voz.mime_type or "audio/ogg")
    except LLMError as exc:
        log.error("Error transcribiendo audio: %s", exc)
        await msg.reply_text(f"No pude transcribir el audio: {exc}")
        return
    except TelegramError as exc:
        log.error("Error descargando el audio: %s", type(exc).__name__)
        await msg.reply_text("No pude descargar el audio. Intenta de nuevo.")
        return

    if not texto:
        await msg.reply_text("No te entendí. Repítelo o escríbelo.")
        return

    await msg.reply_text(f"🎙 Entendí: «{texto}»")  # así detectas un error de transcripción
    await _procesar_instruccion(update, ctx, texto)


async def on_photo(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Escanea una foto/captura en cualquier formato (JPG, PNG, WebP…) para pagar o guardar contacto."""
    app, st, cfg = ctx.application, _state(ctx.application), _cfg(ctx.application)
    msg = update.message

    fut = st["otp_future"]
    if fut and not fut.done():
        await msg.reply_text("La clave dinámica envíala escrita, no como imagen.")
        return
    if st["lock"].locked():
        await msg.reply_text("Hay un pago en curso. Espera a que termine (o usa /cancelar).")
        return

    escaner: EscanerImagen | None = app.bot_data.get("escaner")
    if escaner is None:
        await msg.reply_text("No tengo ningún modelo de visión configurado para leer imágenes.")
        return

    if msg.photo:
        foto = msg.photo[-1]
        mime = "image/jpeg"
        size = foto.file_size
        getter = foto.get_file
    elif msg.document and (msg.document.mime_type or "").startswith("image/"):
        mime = msg.document.mime_type or "image/jpeg"
        size = msg.document.file_size
        getter = msg.document.get_file
    else:
        await msg.reply_text("Solo puedo escanear archivos de imagen (JPG, PNG, WebP…).")
        return

    if size and size > 10_000_000:
        await msg.reply_text("Esa imagen pesa demasiado (máximo 10 MB).")
        return

    await msg.chat.send_action("typing")
    try:
        archivo = await getter()
        imagen = bytes(await archivo.download_as_bytearray())
    except TelegramError as exc:
        log.error("Error descargando la imagen: %s", type(exc).__name__)
        await msg.reply_text("No pude descargar la imagen. Intenta de nuevo.")
        return

    caption = (msg.caption or "").strip()
    try:
        res = await escaner.escanear(imagen, mime, caption)
    except ValueError as exc:
        await msg.reply_text(
            f"⚠️ No pude validar todos los datos de Pago Móvil en la imagen:\n{exc}\n\n"
            "Asegúrate de que se vean claramente cédula/RIF, teléfono y banco (o indícamelo por texto)."
        )
        return
    except LLMError as exc:
        log.error("Error escaneando imagen (%s): %s", escaner.proveedor, exc)
        await msg.reply_text(f"No pude analizar la imagen: {exc}")
        return

    c = res.contacto
    if res.intencion == "agregar_contacto":
        if res.nombre_explicito:
            agregado, guardado = save_contact(cfg.contacts_file, c)
            if agregado:
                await msg.reply_text(
                    f"💾 Contacto guardado: <b>{html.escape(guardado.nombre)}</b>\n"
                    f"🪪 {html.escape(guardado.cedula)} · 🏦 {html.escape(guardado.banco_nombre)} ({guardado.banco_codigo}) · "
                    f"📱 {guardado.telefono_prefijo}-{guardado.telefono_local}",
                    parse_mode="HTML",
                )
            else:
                await msg.reply_text(
                    f"ℹ️ Esos datos ya estaban guardados como <b>{html.escape(guardado.nombre)}</b>.",
                    parse_mode="HTML",
                )
        else:
            st["pendiente_nombre"] = (c, time.monotonic() + CONFIRM_TTL_S)
            await msg.reply_text(
                "📷 <b>Datos detectados:</b>\n"
                f"🪪 <b>Cédula:</b> {html.escape(c.cedula)}\n"
                f"🏦 <b>Banco:</b> {html.escape(c.banco_nombre)} ({c.banco_codigo})\n"
                f"📱 <b>Teléfono:</b> {c.telefono_prefijo}-{c.telefono_local}\n\n"
                "¿Con qué nombre quieres guardarlo? Escríbelo ahora (o /cancelar).",
                parse_mode="HTML",
            )
        return

    # Intención de pago: si ya viene monto + moneda, muestra el resumen directo; si no, pide el monto
    if res.monto is not None and res.moneda is not None:
        await _crear_y_mostrar_resumen(
            app,
            msg,
            c,
            monto=res.monto,
            moneda=res.moneda,
            tasa=res.tasa or ("bcv" if res.moneda == "USD" else "no_aplica"),
            concepto=res.concepto,
            nombre_explicito=res.nombre_explicito,
            guardar_contacto=res.guardar_contacto,
        )
        return

    st["borrador_contacto"] = (c, res.nombre_explicito, res.guardar_contacto, time.monotonic() + CONFIRM_TTL_S)
    kb = None
    if contact_exists(c, load_contacts(cfg.contacts_file)) is None:
        save_tok = secrets.token_hex(6)
        st["guardables"][save_tok] = (c, res.nombre_explicito, time.monotonic() + CONFIRM_TTL_S)
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("💾 Solo guardar contacto", callback_data=f"save:{save_tok}")]]
        )

    nota_monto = (
        f"\nDetecté el monto <b>{fmt_num(res.monto)}</b>, pero no pude confirmar si es en dólares o bolívares."
        if res.monto is not None
        else ""
    )
    await msg.reply_text(
        "📷 <b>Datos de Pago Móvil validados:</b>\n\n"
        f"👤 <b>Beneficiario:</b> {html.escape(c.nombre)}\n"
        f"🪪 <b>Cédula:</b> {html.escape(c.cedula)}\n"
        f"🏦 <b>Banco:</b> {html.escape(c.banco_nombre)} ({c.banco_codigo})\n"
        f"📱 <b>Teléfono:</b> {c.telefono_prefijo}-{c.telefono_local}"
        f"{nota_monto}\n\n"
        "Indícame el monto por texto o nota de voz (ej. «15 dólares» o «500 bs»), o usa /cancelar.",
        parse_mode="HTML",
        reply_markup=kb,
    )


async def _sincronizar_frecuentes(app: Application) -> list[Contacto]:
    """Lee los pagos frecuentes de BanescoOnline y actualiza la caché local."""
    st, cfg = _state(app), _cfg(app)
    if st["lock"].locked():
        raise BanescoError("Hay otra operación con el banco en curso; intenta en un momento.")
    async with st["lock"]:
        lista = await leer_pagos_frecuentes(cfg.banesco, cfg.receipts_dir)
    save_frecuentes(cfg.frecuentes_file, lista)
    return lista


async def _resolver_contacto(app: Application, msg, nombre: str) -> Contacto:
    """Busca primero en contactos.json; luego en la caché de pagos frecuentes de Banesco;
    si tampoco está, sincroniza esa lista desde el banco una vez y vuelve a buscar."""
    cfg = _cfg(app)
    try:
        return find_contact(nombre, load_contacts(cfg.contacts_file))
    except ContactoNoEncontrado:
        pass
    try:
        return find_contact(nombre, load_frecuentes(cfg.frecuentes_file))
    except ContactoNoEncontrado:
        pass

    await msg.reply_text("No está en contactos.json. Reviso tus pagos frecuentes en Banesco…")
    lista = await _sincronizar_frecuentes(app)
    try:
        return find_contact(nombre, lista)
    except ContactoNoEncontrado:
        raise ContactoNoEncontrado(
            f"No encontré a '{nombre}' ni en contactos.json ni en tus pagos frecuentes de Banesco."
        ) from None


async def cmd_sincronizar(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text("Leyendo tus pagos frecuentes en Banesco…")
    try:
        lista = await _sincronizar_frecuentes(ctx.application)
    except BanescoError as exc:
        await update.message.reply_text(f"❌ {exc}")
        return
    await update.message.reply_text(f"✅ {len(lista)} pagos frecuentes guardados.")


async def _crear_y_mostrar_resumen(
    app: Application,
    msg,
    contacto: Contacto,
    *,
    monto: Decimal,
    moneda: str,
    tasa: str,
    concepto: str,
    nombre_explicito: bool = True,
    guardar_contacto: bool = False,
) -> None:
    """Valida monto/moneda/tasa, calcula BCV si aplica y muestra la tarjeta de confirmación."""
    st, cfg = _state(app), _cfg(app)

    if moneda not in ("USD", "VES"):
        await msg.reply_text("¿El monto es en dólares o en bolívares?")
        return
    if moneda == "USD" and tasa != "bcv":
        await msg.reply_text("Por ahora solo manejo la tasa oficial del BCV.")
        return

    tope = cfg.max_usd_per_payment if moneda == "USD" else cfg.max_ves_per_payment
    if monto <= 0 or monto > tope:
        await msg.reply_text(f"Monto fuera de rango (máximo {fmt_num(tope)} {moneda} por pago).")
        return

    rate = None
    if moneda == "USD":
        try:
            rate = await get_bcv_rate(cfg.bcv)
        except BCVError as exc:
            await msg.reply_text(f"No pude obtener la tasa del BCV, no continúo: {exc}")
            return

    concepto_limpio = re.sub(r"\s+", " ", concepto).strip()[:30] or "pago"
    pago = PagoMovil(
        contacto=contacto,
        monto_usd=monto if rate else None,
        tasa_bcv=rate.usd if rate else None,
        monto_ves=usd_to_ves(monto, rate.usd) if rate else monto,
        concepto=concepto_limpio,
    )

    nota_guardado = ""
    ya_existe = contact_exists(contacto, load_contacts(cfg.contacts_file))
    if guardar_contacto and nombre_explicito and ya_existe is None:
        agregado, guardado = save_contact(cfg.contacts_file, contacto)
        if agregado:
            ya_existe = guardado
            nota_guardado = f"\n\n💾 <i>Guardado en contactos como {html.escape(guardado.nombre)}.</i>"

    token = secrets.token_hex(6)
    st["pendientes"][token] = Pendiente(pago, time.monotonic() + CONFIRM_TTL_S)
    filas_kb = [
        [
            InlineKeyboardButton("✅ Confirmar Pago", callback_data=f"ok:{token}"),
            InlineKeyboardButton("✖️ Cancelar", callback_data=f"no:{token}"),
        ]
    ]
    if ya_existe is None:
        save_tok = secrets.token_hex(6)
        st["guardables"][save_tok] = (contacto, nombre_explicito, time.monotonic() + CONFIRM_TTL_S)
        filas_kb.append([InlineKeyboardButton("💾 Guardar contacto", callback_data=f"save:{save_tok}")])

    fecha, fuente = (f"{rate.fetched_on:%d/%m/%Y}", rate.source) if rate else ("", "")
    await msg.reply_text(
        resumen(pago, fecha, fuente) + nota_guardado,
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(filas_kb),
    )


async def _preparar_pago(update: Update, ctx: ContextTypes.DEFAULT_TYPE, args: dict) -> None:
    app = ctx.application
    msg = update.message

    moneda = args.get("moneda")
    if moneda not in ("USD", "VES"):
        await msg.reply_text("¿El monto es en dólares o en bolívares?")
        return
    try:
        monto = Decimal(str(args["monto"])).quantize(Decimal("0.01"))
    except (InvalidOperation, KeyError):
        await msg.reply_text("No entendí el monto.")
        return

    try:
        contacto = await _resolver_contacto(app, msg, args["contacto"])
    except ContactoAmbiguo as exc:
        await msg.reply_text(f"{exc}. Sé más específico.")
        return
    except ContactoNoEncontrado as exc:
        await msg.reply_text(str(exc))
        return
    except BanescoError as exc:
        await msg.reply_text(f"No pude revisar tus pagos frecuentes en Banesco: {exc}")
        return

    await _crear_y_mostrar_resumen(
        app,
        msg,
        contacto,
        monto=monto,
        moneda=moneda,
        tasa=str(args.get("tasa") or ("bcv" if moneda == "USD" else "no_aplica")),
        concepto=str(args.get("concepto") or ""),
    )


async def _preparar_pago_directo(update: Update, ctx: ContextTypes.DEFAULT_TYPE, args: dict) -> None:
    msg = update.message
    nombre_raw = str(args.get("nombre") or "").strip()
    try:
        contacto = construir_contacto(
            cedula=str(args.get("cedula") or ""),
            telefono=str(args.get("telefono") or ""),
            banco=str(args.get("banco") or ""),
            nombre=nombre_raw,
        )
    except ValueError as exc:
        await msg.reply_text(f"⚠️ Faltan datos o hay un error en los datos del Pago Móvil:\n{exc}")
        return

    try:
        monto = Decimal(str(args["monto"])).quantize(Decimal("0.01"))
    except (InvalidOperation, KeyError):
        await msg.reply_text("No entendí el monto.")
        return

    moneda = str(args.get("moneda") or "")
    await _crear_y_mostrar_resumen(
        ctx.application,
        msg,
        contacto,
        monto=monto,
        moneda=moneda,
        tasa=str(args.get("tasa") or ("bcv" if moneda == "USD" else "no_aplica")),
        concepto=str(args.get("concepto") or ""),
        nombre_explicito=bool(nombre_raw),
        guardar_contacto=bool(args.get("guardar_contacto", False)),
    )


async def _agregar_contacto(update: Update, ctx: ContextTypes.DEFAULT_TYPE, args: dict) -> None:
    cfg = _cfg(ctx.application)
    msg = update.message
    nombre = str(args.get("nombre") or "").strip()
    if not nombre:
        await msg.reply_text("Indícame con qué nombre quieres guardar a esa persona.")
        return
    raw_alias = args.get("alias") or []
    alias = [str(a) for a in raw_alias] if isinstance(raw_alias, list) else []
    try:
        contacto = construir_contacto(
            cedula=str(args.get("cedula") or ""),
            telefono=str(args.get("telefono") or ""),
            banco=str(args.get("banco") or ""),
            nombre=nombre,
            alias=alias,
        )
    except ValueError as exc:
        await msg.reply_text(f"⚠️ No pude guardar el contacto porque faltan o hay datos inválidos:\n{exc}")
        return

    agregado, guardado = save_contact(cfg.contacts_file, contacto)
    if agregado:
        await msg.reply_text(
            f"💾 Contacto guardado: <b>{html.escape(guardado.nombre)}</b>\n"
            f"🪪 <b>Cédula:</b> {html.escape(guardado.cedula)}\n"
            f"🏦 <b>Banco:</b> {html.escape(guardado.banco_nombre)} ({guardado.banco_codigo})\n"
            f"📱 <b>Teléfono:</b> {guardado.telefono_prefijo}-{guardado.telefono_local}",
            parse_mode="HTML",
        )
    else:
        await msg.reply_text(
            f"ℹ️ Esos datos ya estaban guardados en contactos como <b>{html.escape(guardado.nombre)}</b>.",
            parse_mode="HTML",
        )


async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    app, st, cfg = ctx.application, _state(ctx.application), _cfg(ctx.application)
    if q.from_user.id != cfg.telegram_allowed_user_id:
        return
    await q.answer()

    accion, _, token = (q.data or "").partition(":")
    if accion == "save":
        item = st["guardables"].pop(token, None)
        if item is None or time.monotonic() > item[2]:
            await q.message.reply_text("Esa opción para guardar ya caducó.")
            return
        contacto, nombre_explicito, _ = item
        if nombre_explicito:
            agregado, guardado = save_contact(cfg.contacts_file, contacto)
            if agregado:
                await q.message.reply_text(
                    f"💾 Contacto guardado: <b>{html.escape(guardado.nombre)}</b>",
                    parse_mode="HTML",
                )
            else:
                await q.message.reply_text(
                    f"ℹ️ Ya estaba guardado como <b>{html.escape(guardado.nombre)}</b>.",
                    parse_mode="HTML",
                )
        else:
            st["pendiente_nombre"] = (contacto, time.monotonic() + CONFIRM_TTL_S)
            await q.message.reply_text(
                "¿Con qué nombre quieres guardar a esta persona? Escríbelo ahora (o /cancelar)."
            )
        return

    pend: Pendiente | None = st["pendientes"].pop(token, None)  # un solo uso
    if pend is None:
        await q.edit_message_reply_markup(None)
        await q.message.reply_text("Esa confirmación ya no es válida.")
        return
    if accion != "ok":
        await q.edit_message_reply_markup(None)
        await q.message.reply_text("Pago cancelado.")
        return
    if time.monotonic() > pend.expira:
        await q.edit_message_reply_markup(None)
        await q.message.reply_text("La confirmación caducó (la tasa pudo cambiar). Pídeme el pago de nuevo.")
        return
    if st["lock"].locked():
        await q.message.reply_text("Ya hay un pago en curso.")
        return

    await q.edit_message_reply_markup(None)
    await q.message.reply_text("Confirmado. Iniciando el pago…")
    # En segundo plano: el handler debe terminar para poder recibir tu mensaje con la clave dinámica
    task = asyncio.create_task(_run_payment(app, q.message.chat_id, pend.pago))
    st["tareas"].add(task)
    task.add_done_callback(st["tareas"].discard)


async def _enviar(fn, *args, **kwargs):
    """Envía a Telegram reintentando ante cortes de red (p. ej. la VPN reconectándose)."""
    for intento in range(1, 5):
        try:
            return await fn(*args, **kwargs)
        except NetworkError as exc:
            if intento == 4:
                raise
            log.warning("Telegram no respondió (%s); reintento %d/3.", type(exc).__name__, intento)
            await asyncio.sleep(2 * intento)


async def _run_payment(app: Application, chat_id: int, pago: PagoMovil) -> None:
    st, cfg = _state(app), _cfg(app)

    async def notify(text: str) -> None:
        await _enviar(app.bot.send_message, chat_id, text)

    async def ask_otp_telegram(attempt: int, _since_ts: float) -> str:
        fut = asyncio.get_running_loop().create_future()
        st["otp_future"] = fut
        if attempt == 1:
            text = (
                "🔐 Estoy en la pantalla de la <b>Clave Dinámica</b>.\n"
                "Genérala en tu app de Banesco y envíamela aquí (solo los dígitos). "
                f"Tienes {cfg.banesco.otp_timeout_s} s. Borraré tu mensaje al leerlo.\n"
                "/cancelar para abortar."
            )
        else:
            text = "⚠️ El banco rechazó esa clave. Genera una <b>nueva</b> y envíala (último intento)."
        await _enviar(app.bot.send_message, chat_id, text, parse_mode="HTML")
        try:
            return await asyncio.wait_for(fut, cfg.banesco.otp_timeout_s)
        except asyncio.TimeoutError:
            raise OtpTimeout("No recibí la clave dinámica a tiempo.") from None
        finally:
            st["otp_future"] = None

    async def ask_otp_email(attempt: int, since_ts: float) -> str:
        if attempt > 1:
            raise BanescoError("El banco rechazó la clave leída del correo; se aborta por seguridad.")
        gmail_reader: GmailOtpReader = app.bot_data["gmail_otp"]
        await _enviar(
            app.bot.send_message,
            chat_id,
            f"📧 Esperando la <b>Clave de Operaciones Especiales</b> en tu correo "
            f"(máx. {cfg.banesco.otp_timeout_s} s)…\n/cancelar para abortar.",
            parse_mode="HTML",
        )
        task = asyncio.create_task(
            gmail_reader.esperar_codigo(since_ts=since_ts, timeout_s=cfg.banesco.otp_timeout_s)
        )
        st["otp_task"] = task
        try:
            codigo = await task
        except asyncio.CancelledError:
            raise OtpTimeout("Cancelado por el usuario.") from None
        finally:
            st["otp_task"] = None
        await notify("📨 Clave recibida por correo. Completando el pago…")
        return codigo

    ask_otp = ask_otp_email if cfg.banesco.otp_method == "email" else ask_otp_telegram

    async with st["lock"]:
        try:
            res = await ejecutar_pago_movil(
                pago, cfg.banesco, cfg.receipts_dir, ask_otp=ask_otp, notify=notify
            )
        except OtpTimeout as exc:
            await notify(f"⏹ {exc} El pago NO se realizó.")
        except BanescoError as exc:
            extra = (
                "\n\n⚠️ La clave ya se había enviado: <b>verifica en BanescoOnline o en tu app si el "
                "pago se realizó</b> antes de repetirlo."
                if exc.maybe_paid
                else "\nEl pago NO se realizó."
            )
            await _enviar(
                app.bot.send_message, chat_id, f"❌ {html.escape(str(exc))}{extra}", parse_mode="HTML"
            )
        except Exception:
            log.exception("Error inesperado ejecutando el pago")
            await notify(
                "❌ Error inesperado. Verifica en BanescoOnline si el pago se realizó antes de repetirlo."
            )
        else:
            caption = (
                f"✅ Pago realizado. Recibo N° {res.numero_recibo or 's/n'}"
                if res.exito
                else f"⚠️ {res.mensaje} Revisa el comprobante."
            )
            if res.comprobante and res.comprobante.exists():
                with res.comprobante.open("rb") as fh:
                    await _enviar(app.bot.send_photo, chat_id, fh, caption=caption)
            else:
                await notify(caption)


# ---------------------------------------------------------------- arranque
async def on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Los cortes de red son transitorios: se anotan sin ruido y el polling continúa."""
    if isinstance(ctx.error, NetworkError):
        log.warning("Red inestable con Telegram: %s", type(ctx.error).__name__)
        return
    log.error("Error no controlado", exc_info=ctx.error)


def main() -> None:
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
    # Las URLs de la API de Telegram contienen el token del bot: no registrarlas.
    for noisy in ("httpx", "httpx2", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    cfg = get_settings()
    app = (
        Application.builder()
        .token(cfg.telegram_token.get_secret_value())
        .connect_timeout(20).read_timeout(20).write_timeout(20).pool_timeout(20)
        .get_updates_connect_timeout(20).get_updates_read_timeout(40)
        .build()
    )
    app.add_error_handler(on_error)
    app.bot_data["cfg"] = cfg
    openrouter = (
        OpenRouterClient(
            cfg.openrouter_api_key,
            cfg.openrouter_model,
            cfg.openrouter_vision_model,
            cfg.openrouter_timeout_s,
        )
        if cfg.openrouter_api_key else None
    )
    gemini = (
        GeminiClient(cfg.gemini_api_key, cfg.gemini_model, cfg.gemini_timeout_s)
        if cfg.gemini_api_key else None
    )
    interprete = Interprete(cfg, gemini=gemini, openrouter=openrouter)
    escaner = EscanerImagen(cfg, openrouter=openrouter, gemini=gemini)
    app.bot_data["llm"] = interprete
    app.bot_data["escaner"] = escaner
    app.bot_data["stt"] = Transcriptor(gemini) if gemini else None
    if cfg.banesco.otp_method == "email":
        gmail_reader = GmailOtpReader(cfg.gmail)
        gmail_reader.validar_archivo_token()
        app.bot_data["gmail_otp"] = gmail_reader
    log.info(
        "Intérprete: %s | Visión: %s (%s) | Método OTP: %s",
        interprete.proveedor, escaner.proveedor, escaner.modelo, cfg.banesco.otp_method,
    )
    _state(app)

    only_me = filters.User(user_id=cfg.telegram_allowed_user_id)
    app.add_handler(CommandHandler("start", cmd_start, filters=only_me))
    app.add_handler(CommandHandler("tasa", cmd_tasa, filters=only_me))
    app.add_handler(CommandHandler("contactos", cmd_contactos, filters=only_me))
    app.add_handler(CommandHandler("cancelar", cmd_cancelar, filters=only_me))
    app.add_handler(CommandHandler("sincronizar", cmd_sincronizar, filters=only_me))
    app.add_handler(MessageHandler(only_me & filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(MessageHandler(only_me & filters.VOICE, on_voice))
    app.add_handler(MessageHandler(only_me & (filters.PHOTO | filters.Document.IMAGE), on_photo))
    app.add_handler(CallbackQueryHandler(on_button))

    log.info("Bot iniciado. Esperando mensajes de %s.", cfg.telegram_allowed_user_id)
    # bootstrap_retries=-1: si Telegram no responde al arrancar (VPN conectándose), reintenta
    app.run_polling(allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY], bootstrap_retries=-1)


if __name__ == "__main__":
    main()
