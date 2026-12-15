"""Genera el ícono de EC-Tok (identidad 2026-12): «EC» con la campana dentro de la C y ondas de aviso.

- La E en blanco; sus puntas siguen la curva de la C, sin tocarla.
- La C en aguamarina (arriba) y rosa (abajo), con la campana sonando (badajo rosa) adentro.
- Dos ondas aguamarina arriba y dos rosas abajo.
- En 16, 24 y 32 px (barra de tareas) va simplificado: solo «EC» y una onda por lado.

Escribe src/web/img/ectok.svg (original), ectok.png (192 px) y ectok.ico (16–256 px).
Dibuja el SVG con Chromium (Playwright): python tools/make_icons.py
"""
import io
import math
from pathlib import Path

from PIL import Image

OUT = Path(__file__).resolve().parent.parent / "src" / "web" / "img"
BG, CY, PK, W = "#0d0d0f", "#25f4ee", "#fe2c55", "#ffffff"


def _pt(cx, cy, r, deg):
    a = math.radians(deg)
    return cx + r * math.cos(a), cy - r * math.sin(a)


def _arc(cx, cy, r, a0, a1, col, sw, cap="butt"):
    x0, y0 = _pt(cx, cy, r, a0)
    x1, y1 = _pt(cx, cy, r, a1)
    large = 1 if (a1 - a0) % 360 > 180 else 0
    return (f'<path d="M{x0:.2f} {y0:.2f} A{r} {r} 0 {large} 0 {x1:.2f} {y1:.2f}" fill="none" '
            f'stroke="{col}" stroke-width="{sw}" stroke-linecap="{cap}"/>')


def svg(simple: bool = False, rounded: bool = True) -> str:
    cx, cy, r, sw = 61, 50, 21, 11
    gap = r + sw / 2 + 2.6  # la E se corta con la curva de la C, dejando esta separación
    x, y, w, h, t = 12.5, 30, 40, 40, 8.5
    mask = (f'<mask id="e" maskUnits="userSpaceOnUse" x="0" y="0" width="100" height="100">'
            f'<rect width="100" height="100" fill="#fff"/><circle cx="{cx}" cy="{cy}" r="{gap}" fill="#000"/></mask>')
    e = (f'<g mask="url(#e)"><rect x="{x}" y="{y}" width="{t}" height="{h}" rx="3" fill="{W}"/>'
         f'<rect x="{x}" y="{y}" width="{w}" height="{t}" rx="3" fill="{W}"/>'
         f'<rect x="{x}" y="{y + h / 2 - t / 2}" width="{w}" height="{t}" rx="3" fill="{W}"/>'
         f'<rect x="{x}" y="{y + h - t}" width="{w}" height="{t}" rx="3" fill="{W}"/></g>')
    g = e + _arc(cx, cy, r, 38, 215, CY, sw) + _arc(cx, cy, r, 215, 322, PK, sw)
    if simple:
        g += _arc(cx, cy, r + 11, 24, 60, CY, 5.5, "round") + _arc(cx, cy, r + 11, -60, -24, PK, 5.5, "round")
        tf = "translate(50 50) scale(1.02) translate(-52 -50)"
    else:
        g += _arc(cx, cy, r + 10.5, 24, 60, CY, 4, "round") + _arc(cx, cy, r + 10.5, -60, -24, PK, 4, "round")
        g += _arc(cx, cy, r + 18, 28, 56, CY, 4, "round") + _arc(cx, cy, r + 18, -56, -28, PK, 4, "round")
        # campana sonando (inclinada) con el badajo rosa
        g += (f'<g transform="translate({cx + 1} {cy}) scale(0.29) translate(-50 -46)"><g transform="rotate(-12 50 46)">'
              f'<circle cx="50" cy="12.5" r="4.2" fill="{W}"/>'
              f'<path d="M50 15 C33 15 26 28 26 44 L26 58 L17 69 L83 69 L74 58 L74 44 C74 28 67 15 50 15 Z" fill="{W}"/></g>'
              f'<circle cx="57" cy="77" r="7" fill="{PK}"/></g>')
        tf = "translate(50.5 50) scale(0.93) translate(-52 -50)"
    back = f'<rect width="100" height="100" rx="22" fill="{BG}"/>' if rounded else f'<rect width="100" height="100" fill="{BG}"/>'
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><defs>{mask}</defs>'
            f'{back}<g transform="{tf}">{g}</g></svg>')


def render(markup: str, px: int) -> Image.Image:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": px, "height": px})
        page.set_content(f'<html><body style="margin:0;background:transparent">'
                         f'{markup.replace("<svg ", f"<svg width=\"{px}\" height=\"{px}\" ", 1)}</body></html>')
        png = page.screenshot(clip={"x": 0, "y": 0, "width": px, "height": px}, omit_background=True)
        browser.close()
    return Image.open(io.BytesIO(png)).convert("RGBA")


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "ectok.svg").write_text(svg(), encoding="utf-8")
    full, small = render(svg(), 512), render(svg(simple=True), 512)
    full.resize((192, 192), Image.LANCZOS).save(OUT / "ectok.png")
    sizes = [16, 24, 32, 48, 64, 128, 256]
    frames = [(small if s <= 32 else full).resize((s, s), Image.LANCZOS) for s in sizes]
    frames[-1].save(OUT / "ectok.ico", format="ICO", sizes=[(s, s) for s in sizes], append_images=frames[:-1])
    print("íconos en", OUT)
