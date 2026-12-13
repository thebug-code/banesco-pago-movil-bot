"""Reconocimiento de BanescoOnline: vuelca la estructura de cada pantalla.

Corre en TU máquina. Tú inicias sesión a mano en el navegador que se abre; el
script solo lee la estructura de la página (ids, names, tipos, textos de botones
y opciones de listas), nunca el valor de los campos, y la guarda en data/recon/.

Uso:
    PYTHONPATH=src .venv/bin/python scripts/recon_banesco.py

Flujo: inicia sesión → ve a la pantalla que quieras mapear → vuelve a la terminal
y pulsa Enter (se vuelca esa pantalla) → escribe un nombre opcional (p. ej.
"pago_movil_form") → repite. Escribe "q" para salir.

Revisa los .json antes de compartirlos: no deberían tener datos personales, pero
los textos visibles podrían incluir tu nombre o saldos. Los .png sí los muestran,
así que NO los compartas; son solo para tu consulta.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

from playwright.sync_api import Frame, Page, sync_playwright

OUT = Path(__file__).resolve().parents[1] / "data" / "recon"
LOGIN_URL = "https://www.banesconline.com/mantis/Website/Login.aspx"

# Se ejecuta dentro de cada frame. NO devuelve .value de los inputs.
JS_DUMP = """
() => {
  const q = (s) => [...document.querySelectorAll(s)];
  return {
    title: document.title,
    inputs: q('input:not([type=hidden]), textarea').map(e => ({
      id: e.id, name: e.name, type: e.type, maxlength: e.maxLength > 0 ? e.maxLength : null,
      placeholder: e.placeholder, visible: !!(e.offsetWidth || e.offsetHeight),
    })),
    selects: q('select').map(e => ({
      id: e.id, name: e.name,
      options: [...e.options].map(o => ({value: o.value, text: o.text.trim()})),
    })),
    buttons: q('button, input[type=submit], input[type=button], input[type=image]').map(e => ({
      id: e.id, name: e.name, type: e.type, text: (e.innerText || e.value || e.alt || '').trim(),
    })),
    links: q('a').map(e => ({id: e.id, text: (e.innerText || '').trim().slice(0, 60),
      href: (e.getAttribute('href') || '').split('?')[0]})).filter(l => l.text || l.id),
    labels: q('label, .label, td, span').map(e => (e.innerText || '').trim())
      .filter(t => t && t.length < 80).slice(0, 80),
  };
}
"""


def dump_frame(frame: Frame) -> dict:
    try:
        data = frame.evaluate(JS_DUMP)
    except Exception as exc:  # frame navegando / cross-origin
        data = {"error": str(exc)}
    data["frame_name"] = frame.name
    data["frame_url"] = frame.url.split("?")[0]  # sin query string
    return data


def dump_page(page: Page, label: str) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    # Drena eventos CDP pendientes (iframes adjuntados/navegados mientras `input()` bloqueaba)
    page.wait_for_timeout(400)
    stamp = datetime.now().strftime("%H%M%S")
    slug = re.sub(r"\W+", "_", label).strip("_") or "pantalla"
    base = OUT / f"{stamp}_{slug}"
    frames = [dump_frame(f) for f in page.frames]
    base.with_suffix(".json").write_text(
        json.dumps(frames, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    page.screenshot(path=str(base.with_suffix(".png")), full_page=True)
    print(f"  → {base.with_suffix('.json').name} ({len(frames)} frames)")


def main() -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        page = browser.new_context().new_page()
        page.goto(LOGIN_URL)
        print("Inicia sesión tú mismo en el navegador. Luego usa esta terminal.")
        while True:
            label = input("\nEnter = volcar pantalla actual (o escribe nombre; 'q' sale): ").strip()
            if label.lower() == "q":
                break
            dump_page(page, label)
        browser.close()


if __name__ == "__main__":
    main()
