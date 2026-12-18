"""📜 Historial de versión: saca las últimas 4 versiones de CHANGELOG.md (y sus traducciones de CHANGELOG.i18n.json)
y las guarda en src/web/historial.json, que la pestaña «📜 Historial de versión» muestra.

Cada versión del CHANGELOG se divide con dos renglones:
    **✨ Lo nuevo**        (lo que trae)
    **🛠 Arreglos**        (los problemas que resuelve)
En las traducciones: **✨ What's new** / **🛠 Fixes**, **✨ Novidades** / **🛠 Correções**, **✨ 新功能** / **🛠 修复**.

Se corre en cada versión nueva (también lo corre el CI antes de compilar): python tools/build_history.py
"""
import datetime
import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "src" / "web" / "historial.json"
KEEP = 4


def sections(md: str) -> list[tuple[str, str]]:
    found = []
    for m in re.finditer(r"(?ms)^## (\d+\.\d+\.\d+)[^\n]*\n(.*?)(?=^## |\Z)", md):
        found.append((m.group(1), m.group(2).strip()))
    return found


def release_date(version: str, old: dict) -> str:
    """El día en que APP_VERSION pasó a esta versión (git); si no se puede saber, el que ya tenía o hoy."""
    try:
        out = subprocess.run(["git", "log", "--reverse", "--format=%cs", "-S", f'APP_VERSION = "{version}"', "--", "src/ectok_server.py"],
                             cwd=ROOT, capture_output=True, text=True, timeout=30).stdout.split()
        if out:
            return out[0]
    except (OSError, subprocess.SubprocessError):
        pass
    return old.get(version) or datetime.date.today().isoformat()


def main() -> None:
    md = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    tr = {}
    path = ROOT / "CHANGELOG.i18n.json"
    if path.is_file():
        tr = json.loads(path.read_text(encoding="utf-8"))
    old = {}
    if OUT.is_file():
        try:
            old = {r["version"]: r.get("date", "") for r in json.loads(OUT.read_text(encoding="utf-8"))}
        except (ValueError, KeyError, TypeError):
            old = {}
    data = []
    for version, body in sections(md)[:KEEP]:
        notes = {"es": body, **{k: v for k, v in (tr.get(version) or {}).items() if k in ("en", "pt", "zh") and v}}
        data.append({"version": version, "date": release_date(version, old), "notes": notes})
    OUT.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print("historial:", ", ".join(r["version"] for r in data))


if __name__ == "__main__":
    main()
