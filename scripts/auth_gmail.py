#!/usr/bin/env python3
"""Autoriza la lectura de Gmail (solo lectura) y genera `gmail_token.json`.

No requiere `google-auth-oauthlib`: usa solo la librería estándar + `httpx`.
Ejecútalo UNA vez en tu PC (abre el navegador) y luego, si usas Termux, el archivo
`gmail_token.json` se copia junto con el proyecto al empaquetarlo.

Uso:
    PYTHONPATH=src .venv/bin/python scripts/auth_gmail.py
    PYTHONPATH=src .venv/bin/python scripts/auth_gmail.py --credentials /ruta/a/credentials.json
    PYTHONPATH=src .venv/bin/python scripts/auth_gmail.py --check
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import base64
import json
import os
import secrets
import sys
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx
from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parents[1]
SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]
DEFAULT_AUTH_URI = "https://accounts.google.com/o/oauth2/auth"
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"


def _resolve_path(raw: str) -> Path:
    p = Path(raw)
    return p if p.is_absolute() else ROOT_DIR / p


def _load_client_config(creds_path: Path) -> dict:
    if not creds_path.exists():
        sys.exit(
            f"Error: no existe {creds_path}.\n"
            "Descarga tu OAuth Client JSON (Desktop app) de Google Cloud Console y guárdalo ahí,\n"
            "o pásalo con: --credentials /ruta/a/credentials.json"
        )
    raw = json.loads(creds_path.read_text(encoding="utf-8"))
    info = raw.get("installed") or raw.get("web")
    if not info or not info.get("client_id") or not info.get("client_secret"):
        sys.exit(f"Error: {creds_path} no parece un archivo OAuth credentials.json válido de Google.")
    return info


def _pick_redirect(info: dict, port_override: int | None) -> tuple[str, int, str]:
    """Elige (bind_host, port, redirect_uri) respetando `redirect_uris` del credentials.json."""
    uris = info.get("redirect_uris") or ["http://localhost"]
    chosen = next((u for u in uris if u.startswith(("http://localhost", "http://127.0.0.1"))), uris[0])
    parsed = urllib.parse.urlsplit(chosen)
    host = parsed.hostname or "localhost"
    port = port_override if port_override is not None else (parsed.port or 8080)
    path = parsed.path or "/"
    redirect_uri = f"http://{host}:{port}{path}"
    return host, port, redirect_uri


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _save_json_600(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    tmp.replace(path)


def _check_existing(token_path: Path, sender: str) -> None:
    from pagomovil.config import GmailSettings
    from pagomovil.gmail_otp import GMAIL_API_BASE, GmailOtpReader, _header, extraer_codigo_banesco, extraer_texto_mensaje

    cfg = GmailSettings(token_file=token_path, sender=sender)
    reader = GmailOtpReader(cfg)

    async def _run() -> None:
        async with httpx.AsyncClient(timeout=15.0) as client:
            token = await reader._get_access_token(client)
            headers = {"Authorization": f"Bearer {token}"}
            prof = await client.get(f"{GMAIL_API_BASE}/profile", headers=headers)
            prof.raise_for_status()
            email_addr = prof.json().get("emailAddress", "?")
            print(f"✅ Token válido para: {email_addr}")

            lst = await client.get(
                f"{GMAIL_API_BASE}/messages",
                params={"q": f"from:{sender}", "maxResults": 1},
                headers=headers,
            )
            lst.raise_for_status()
            msgs = lst.json().get("messages") or []
            if not msgs:
                print(f"ℹ️ No hay correos previos de '{sender}' en esa bandeja todavía.")
                return
            m = await client.get(
                f"{GMAIL_API_BASE}/messages/{msgs[0]['id']}",
                params={"format": "full"},
                headers=headers,
            )
            m.raise_for_status()
            msg = m.json()
            subj = _header(msg, "Subject")
            code = extraer_codigo_banesco(f"{subj}\n{extraer_texto_mensaje(msg)}")
            masked = f"{code[:2]}{'*' * (len(code) - 2)}" if code else "(sin clave en este correo)"
            print(f"📨 Último correo de {sender}: asunto={subj!r}, clave detectada={masked}")

    asyncio.run(_run())


def main() -> None:
    load_dotenv(ROOT_DIR / ".env")
    ap = argparse.ArgumentParser(description="Autoriza Gmail OAuth2 (solo lectura) para pagomovil-bot.")
    ap.add_argument(
        "--credentials",
        default=os.getenv("GMAIL_CREDENTIALS_FILE", "gmail_credentials.json"),
        help="Ruta al credentials.json de Google Cloud (por defecto: gmail_credentials.json).",
    )
    ap.add_argument(
        "--token",
        default=os.getenv("GMAIL_TOKEN_FILE", "gmail_token.json"),
        help="Ruta donde guardar el token autorizado (por defecto: gmail_token.json).",
    )
    ap.add_argument("--port", type=int, default=None, help="Puerto local para el callback OAuth.")
    ap.add_argument("--no-browser", action="store_true", help="Solo muestra la URL sin abrir el navegador.")
    ap.add_argument("--check", action="store_true", help="Comprueba que gmail_token.json funciona.")
    args = ap.parse_args()

    token_path = _resolve_path(args.token)
    sender = os.getenv("GMAIL_SENDER", "Notificacion@banesco.com").strip() or "Notificacion@banesco.com"

    if args.check:
        _check_existing(token_path, sender)
        return

    creds_path = _resolve_path(args.credentials)
    info = _load_client_config(creds_path)
    host, port, redirect_uri = _pick_redirect(info, args.port)
    state = secrets.token_urlsafe(24)
    verifier, challenge = _pkce_pair()
    result: dict[str, str] = {}

    class CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            result["state"] = (qs.get("state") or [""])[0]
            result["code"] = (qs.get("code") or [""])[0]
            result["error"] = (qs.get("error") or [""])[0]
            ok = bool(result["code"]) and result["state"] == state
            body = (
                "<h2>Autorizacion completada. Ya puedes cerrar esta pestana y volver a la terminal.</h2>"
                if ok
                else f"<h2>Error en la autorizacion: {result['error'] or 'estado invalido'}</h2>"
            ).encode("utf-8")
            self.send_response(200 if ok else 400)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args) -> None:
            return

    try:
        server = HTTPServer(("127.0.0.1" if host == "127.0.0.1" else "localhost", port), CallbackHandler)
    except OSError as exc:
        sys.exit(f"No pude abrir {host}:{port} ({exc}). Si el puerto está ocupado, libéralo o usa --port.")

    auth_uri = info.get("auth_uri") or DEFAULT_AUTH_URI
    token_uri = info.get("token_uri") or DEFAULT_TOKEN_URI
    params = {
        "client_id": info["client_id"],
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    auth_url = f"{auth_uri}?{urllib.parse.urlencode(params)}"

    print("\nAbre este enlace para autorizar la lectura de correos de Banesco:\n")
    print(f"  {auth_url}\n")
    if not args.no_browser:
        webbrowser.open(auth_url)
    print(f"Esperando confirmación en {redirect_uri} …")

    try:
        server.handle_request()
    finally:
        server.server_close()

    if result.get("error"):
        sys.exit(f"Autorización cancelada o rechazada: {result['error']}")
    if result.get("state") != state or not result.get("code"):
        sys.exit("No se recibió un código OAuth válido.")

    resp = httpx.post(
        token_uri,
        data={
            "code": result["code"],
            "client_id": info["client_id"],
            "client_secret": info["client_secret"],
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
            "code_verifier": verifier,
        },
        timeout=20.0,
    )
    if resp.status_code != 200:
        sys.exit(f"Error canjeando el código OAuth (HTTP {resp.status_code}): {resp.text}")

    tok = resp.json()
    refresh_token = tok.get("refresh_token")
    if not refresh_token:
        sys.exit("Google no devolvió refresh_token. Intenta de nuevo aceptando el consentimiento.")

    token_doc = {
        "token": tok.get("access_token", ""),
        "refresh_token": refresh_token,
        "token_uri": token_uri,
        "client_id": info["client_id"],
        "client_secret": info["client_secret"],
        "scopes": SCOPES,
    }
    _save_json_600(token_path, token_doc)
    print(f"\n🔒 Token guardado en {token_path} (permisos 600).")
    _check_existing(token_path, sender)
    print("\nRecuerda poner BANESCO_OTP_METHOD=email en tu .env para activar la lectura automática.")


if __name__ == "__main__":
    main()
