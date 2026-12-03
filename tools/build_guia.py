"""Arma src/web/guia.js con la página «📘 Cómo empezar» en los 4 idiomas (tools/guia_*.py)."""
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
data = {}
for lang in ("es", "en", "pt", "zh"):
    spec = importlib.util.spec_from_file_location(f"guia_{lang}", ROOT / f"guia_{lang}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    data[lang] = mod.G
keys = set(data["es"])
for lang, g in data.items():
    assert set(g) == keys, f"{lang}: faltan {keys - set(g)}"
    for k in ("what", "warn", "rec", "steps", "staff_list", "staff_after"):
        assert len(g[k]) == len(data["es"][k]), f"{lang}.{k}: {len(g[k])} ≠ {len(data['es'][k])}"
# 💜 el Staff (en orden alfabético) y de dónde es cada quien: mx México, co Colombia, br Brasil
STAFF = [("admeeli", "mx"), ("deysyzoneu.u", "co"), ("imuxoficial", "mx"), ("laurely_blog", "co"), ("soumariaac", "br")]
for g in data.values():
    g["staff"] = [list(x) for x in sorted(STAFF, key=lambda x: x[0].lower())]
out = ROOT.parent / "src" / "web" / "guia.js"
out.write_text("// Generado por tools/build_guia.py — no editar a mano.\nwindow.EC_GUIDE = " + json.dumps(data, ensure_ascii=False) + ";\n", encoding="utf-8")
print("guia.js listo:", ", ".join(data))
