"""EC-Tok — alertas, sonidos, lectura de chat y metas para tus lives de TikTok (gratis).

Servidor local (solo 127.0.0.1):
- «/»          la ventana de EC-Tok (conexión, alertas, sonidos, voz, metas).
- «/overlay»   las páginas transparentes para TikTok LIVE Studio u OBS:
               /overlay?w=alerts · /overlay?w=goal (meta de likes) · /overlay?w=goalcoins (diamantes) · /overlay?w=top
- «/api/stream» los eventos del live en tiempo real (Server-Sent Events).
"""

from __future__ import annotations

import concurrent.futures
import argparse
import contextlib
import copy
import ipaddress
import json
import mimetypes
import os
import queue
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

APP_VERSION = "7.3.0"
ALERT_ONE_OF = ("gift", "follow", "share", "like", "gift_special")  # 4.8.6: alerta O animación en todas (la animación trae su letrero)

try:  # lo genera windows/build.ps1
    from ectok_build import BUILD_DATE  # type: ignore[import-not-found]
except ImportError:
    BUILD_DATE = ""

ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
WEB_ROOT = ROOT / "web"
DEFAULT_PORT = 8795
LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}
# Nombres con dominio que apuntan a esta misma PC, para programas que no aceptan
# «localhost» ni «127.0.0.1» (TikTok LIVE Studio). Solo sirven los overlays.
OVERLAY_HOSTS = {"ectok.localhost", "localtest.me", "ectok.localtest.me", "127.0.0.1.nip.io"}
OVERLAY_PATHS = ("/overlay", "/overlay.html", "/overlay-worker.js", "/api/overlay", "/api/stream", "/fx.js")
OVERLAY_PREFIXES = ("/img/", "/anim/", "/sound/", "/metas/", "/mis-metas/", "/baile/", "/fonts/")
IS_WINDOWS = os.name == "nt"


def ectok_home() -> Path:
    override = os.environ.get("ECTOK_HOME")
    if override:
        return Path(override)
    if IS_WINDOWS:
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        return (Path(base) if base else Path.home() / "AppData" / "Local") / "EC-Tok"
    return Path.home() / ".local" / "state" / "ectok"


HOME = ectok_home()
SOUNDS_DIR = HOME / "sounds"
SOUND_BANK = WEB_ROOT / "sonidos"  # sonidos de fábrica (CC0), ver tools/make_sounds.py
ANIM_USER = HOME / "animaciones"     # las tuyas (GIF, WebP, APNG o WebM con transparencia)
ANIM_DEFAULT = WEB_ROOT / "anim"     # las que trae EC-Tok
ANIM_BANK = HOME / "banco"           # el banco completo que se descarga aparte (personajes y efectos)
ANIM_EXTS = {".gif": "image/gif", ".webp": "image/webp", ".png": "image/png", ".apng": "image/apng", ".webm": "video/webm",
             ".mp4": "video/mp4"}
VIDEO_EXTS = (".webm", ".mp4")
IMPORT_EXTS = {*ANIM_EXTS, ".mov", ".mkv", ".avi", ".m4v", ".jpg", ".jpeg"}  # al subir se convierten a algo que el overlay maneje bien
SPECIAL_MAX = 10


def _setup_logging() -> None:
    if sys.stdout is not None and not getattr(sys, "frozen", False):
        return
    log_dir = HOME / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "ectok.log"
    with contextlib.suppress(OSError):
        if log_path.exists() and log_path.stat().st_size > 2 * 1024 * 1024:
            log_path.replace(log_dir / "ectok.old.log")
    stream = open(log_path, "a", encoding="utf-8", buffering=1)  # noqa: SIM115
    sys.stdout = sys.stderr = stream


def _no_window_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if IS_WINDOWS else 0


_setup_logging()


def log(message: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), message, flush=True)


# ---------------------------------------------------------------------------
# Ajustes
# ---------------------------------------------------------------------------
CONFIG_PATH = HOME / "config.json"
CONFIG_LOCK = threading.Lock()
DEFAULT_CONFIG: dict = {
    "username": "",
    "euler_key": "",
    "autoconnect": False,
    # 5.8.0: instalación nueva = alertas y animaciones automáticas apagadas (se prenden una a una, ver «📘 Cómo empezar»)
    "fresh_off": False,
    "link_browser": "",  # 6.0.0: dónde abrir los enlaces (YouTube, TikTok…): "" = navegador predeterminado de Windows
    "alerts": {
        # banner = el cartelito de siempre; anim = además (o en su lugar) una animación del banco con el mismo texto
        "gift": {"on": False, "min_diamonds": 1, "text": "{user} envió {count}× {gift}", "seconds": 6,
                 "banner": True, "anim": False, "anim_file": "", "anim_size": 70},
        "follow": {"on": False, "text": "{user} te empezó a seguir", "seconds": 4,
                   "banner": True, "anim": False, "anim_file": "", "anim_size": 70},
        "share": {"on": False, "text": "{user} compartió el live", "seconds": 4,
                  "banner": True, "anim": False, "anim_file": "", "anim_size": 70},
        "like": {"on": False, "every": 1000, "text": "¡Ya llevamos {likes} likes!", "seconds": 4,
                 "banner": True, "anim": False, "anim_file": "", "anim_size": 70},
        # ⭐ un regalo en especial (ej. «Quiéreme»): su propia alerta y su animación; ese regalo ya no sale en la alerta general
        "gift_special": {"on": False, "gift": "Heart Me", "text": "¡Gracias por tu {gift}, {user}!", "seconds": 6,
                         "banner": True, "anim": False, "anim_file": "", "anim_size": 70},
    },
    # Consola de sonidos para tocar a mano durante el live (ventana flotante)
    "console": {"sounds": [], "ontop": True},
    "keys_for_all": False,
    # 🔈 Audio: por dónde suena EC-Tok (id del dispositivo en la ventana; "" = el predeterminado de Windows) y
    # si el sonido de las animaciones especiales sale por la fuente de LIVE Studio ("source") o por EC-Tok ("app")
    "audio": {"out": "", "out_label": "", "anim_sound": "source"},
    "console_seeded": False,
    "console_6x6": False,
    "style": {"color": "#FE2C55", "accent": "#25F4EE", "font_size": 34, "animation": "pop", "position": "top"},
    "sounds": [],  # [{id, on, trigger: any_gift|gift|min_diamonds|follow|share|likes, gift, min_diamonds, every, file, name, volume}]
    "sound_overlap": False,
    "tts": {"on": False, "comments": True, "gifts": True, "follows": False, "shares": False, "voice": "",
            "rate": 1.0, "volume": 1.0, "pitch": 1.0, "max_chars": 120, "skip_links": True, "prefix": "",
            "comment_text": "{user} dice: {text}", "gift_text": "{user} envió {count} {gift}. ¡Gracias!",
            "follow_text": "Gracias por seguirme, {user}", "share_text": "Gracias por compartir, {user}"},
    # 5.5.0: al llenarse, la barra brilla tipo neón, sale confeti y (si anim) una animación (vacío = FX Fireworks)
    # 7.0.0: dos metas fijas (siempre están, no se borran): likes (?w=goal, prendida) y diamantes (?w=goalcoins, apagada)
    "goals": [{"id": "likes", "on": True, "kind": "likes", "target": 10000, "title": "Meta de likes", "anim": True, "anim_file": ""},
              {"id": "diamonds", "on": False, "kind": "diamonds", "target": 1000, "title": "Meta de diamantes", "anim": True, "anim_file": ""}],
    "goals_bg": 72,
    # 5.7.0 🎵 canciones pedidas: en el chat «⭐ * Canción - Cantante» (el emoji lo eliges tú); su fuente w=songs
    "songs": {"on": True, "prefix": "⭐", "max": 10, "show": 5, "one_per_user": True, "title": "🎵 Canciones pedidas", "show_user": True,
              "bg": 60, "font": "system", "color": "#FFFFFF", "outline": False, "outline_color": "#000000", "size": 100,
              "motion": "static", "speed": 3, "how": True, "ontop": True,
              "karaoke": False,  # 6.9.0: 🎤 ▶ busca la versión karaoke en YouTube
              "title_color": "", "title_outline": "",  # 5.9.3: color del título ("" = el de siempre)
              "how_color": "", "how_outline": "", "fmt_color": "", "fmt_outline": ""},  # 5.9.4: «Pide tu canción:» y «⭐ * Canción - Cantante»  # how: abajo dice cómo pedir («⭐ * Canción - Cantante»)  # 5.4.1: fondo de las barras de metas (0 = transparente … 100 = oscuro sólido)
    "top": {"count": 5, "title": "Top donadores", "bg": 72},  # bg: fondo del cuadro, 0 = transparente … 100 = oscuro sólido (5.4.1)
    "likers": {"count": 5, "title": "Top likes", "bg": 72},
    # Metas de acción: lista fija (hasta 10) de imagen + texto, ej. «🌌 Baile con canto»
    "actions": {"title": "", "layout": "side", "cols": 4, "gap": 2, "bg": 0, "size": 100, "circle": False, "items": [],
                # 5.4.0 🎠 carrusel: las metas pasan solas en una fila (vertical u horizontal), con las orillas desvanecidas
                "carousel": False, "car_dir": "v", "car_show": 5, "car_speed": 3,
                # colores: vacío = el de siempre (título en el color de acento, texto blanco con sombra)
                "title_color": "", "title_outline": "", "text_color": "", "text_outline": ""},
    "likes_rule_added": True,
    "user_likes_migrated": True,
    # Cosas que se hacen una sola vez (tienen que estar aquí para que se guarden entre reinicios).
    "battle_defaults": False,
    "custom_bank_defaults": False,
    "bank_dismissed": 0,  # «Ahora no» en la invitación a bajar el banco: hasta qué versión ya no se avisa
    "anims": {
        # trigger: any_gift | gift | min_diamonds | follow | share | likes | subscribe | superfan | envelope |
        #          battle_start | battle_end | booster
        "rules": [
            {"id": "heartme", "on": False, "trigger": "gift", "gift": "Heart Me", "min_diamonds": 1, "every": 1000, "multiplier": 0,
             "file": "globo-corazon.webp", "seconds": 2, "name": True, "size": 80},
            {"id": "follow", "on": False, "trigger": "follow", "gift": "", "min_diamonds": 1, "every": 1000, "multiplier": 0,
             "file": "escena-chico.webp", "seconds": 5, "name": True, "size": 70, "text": ""},
            {"id": "big", "on": False, "trigger": "min_diamonds", "gift": "", "min_diamonds": 1000, "every": 1000, "multiplier": 0,
             "file": "fuegos-artificiales.webp", "seconds": 5, "name": True, "size": 90},
            {"id": "chest", "on": False, "trigger": "envelope", "gift": "", "min_diamonds": 1, "every": 1000, "multiplier": 0,
             "file": "confeti.webp", "seconds": 4, "name": True, "size": 90},
            {"id": "sub", "on": False, "trigger": "subscribe", "gift": "", "min_diamonds": 1, "every": 1000, "multiplier": 0,
             "file": "estrellas.webp", "seconds": 4, "name": True, "size": 80},
            {"id": "likes", "on": False, "trigger": "user_likes", "gift": "", "min_diamonds": 1, "every": 1000, "multiplier": 0,
             "file": "escena-chica.webp", "seconds": 5, "name": True, "size": 70, "text": ""},
            {"id": "x2", "on": False, "trigger": "booster", "gift": "", "min_diamonds": 1, "every": 1000, "multiplier": 2,
             "file": "x2.webp", "seconds": 4, "name": False, "size": 70},
            {"id": "x3", "on": False, "trigger": "booster", "gift": "", "min_diamonds": 1, "every": 1000, "multiplier": 3,
             "file": "x3.webp", "seconds": 4, "name": False, "size": 70},
        ],
        # Botones de acceso rápido con texto: el texto sale en el letrero del personaje (o como alerta si no hay personaje).
        "custom": [
            {"id": "c1", "text": "¡Gracias!", "file": "escena-chica.webp", "char": True, "key": "1"},
            {"id": "c2", "text": "¡Bienvenidos!", "file": "escena-chico.webp", "char": True, "key": "2"},
            {"id": "c3", "text": "¡Síganme!", "file": "escena-chica.webp", "char": True, "key": "3"},
            {"id": "c4", "text": "¡Compartan el live!", "file": "escena-chico.webp", "char": True, "key": "4"},
            {"id": "c5", "text": "¡Toquen la pantalla!", "file": "escena-chica.webp", "char": True, "key": "5"},
        ],
        # Botones de acceso rápido normales: solo la animación (efectos, sin letrero).
        "quick": [
            {"id": "q1", "label": "Corazones", "file": "corazones.webp", "key": "6"},
            {"id": "q4", "label": "x2", "file": "x2.webp", "key": "7"},
            {"id": "q5", "label": "x3", "file": "x3.webp", "key": "8"},
            {"id": "q6", "label": "Fuegos", "file": "fuegos-artificiales.webp", "key": "9"},
        ],
        "quick_seconds": 4,
        "quick_size": 70,
        "brb": {"id": "brb", "file": "cafe-ya-regreso.webp", "text": "Ya regresamos", "sub": "No te vayas 💖", "dim": True, "key": ""},
        # 5.3.0 🚀 «Ya casi iniciamos»: pantalla completa con reloj en reversa (su propia fuente w=soon)
        "soon": {"id": "soon", "file": "", "text": "Ya casi iniciamos", "sub": "Ponte cómodo, ya casi empezamos 💖", "minutes": 10, "seconds": 0,
                 "style": "digital", "color": "#ffffff", "accent": "#ff2d6f", "dim": True, "end_text": "¡Ya empezamos!", "auto_off": False,
                 "big10": True, "viewers": True, "guests": True, "key": ""},
        # Animaciones especiales: las del streamer (intro de batalla, etc.); solo se muestran cuando él las lanza.
        "special": [],
        # 6.1.0 👑 Donadores y MVPs: la animación propia de un usuario cuando manda su regalo (su propia fuente w=mvp)
        # trigger: min_diamonds (regalo de N 💎 o más) | gift (un regalo en específico)
        "mvp": [],
    },
    # 6.2.0 🎮 Juego 1 vs 1 «¿Quién gana?»: dos @ compiten por taps o monedas (todo propio, aparte del live de baile)
    "game": {"on": False, "a": "", "b": "", "a_color": "#FF3B8D", "b_color": "#2FA8FF", "metric": "likes", "gift": "",
             "mode": "time", "secs": 180, "goal": 1000, "effect": "thunder", "bar_style": "classic",
             "show_title": True, "title": "",
             "auto_hide": 0,
             # 🏆 animación del ganador: a pantalla completa en su propia fuente (w=gamewin); "" = la de fábrica
             "win_on": True, "win_file": "", "win_text": "",  # quitar la barra sola N segundos después de que alguien gana (0 = nunca)  # título opcional: vacío = el automático («¿Quién da más taps/monedas?»)
             "style": {"bg": 72, "size": 100, "font": "", "color": "", "outline": ""}, "ontop": True},
    "language": "es",  # idioma de tu live: lo que ve tu público (alertas, letreros, voz, fuentes)
    "ui_language": "",  # 5.1.0: idioma de la ventana de EC-Tok ("" = el mismo que el del live)
}


def _dancer_default(i: int) -> dict:
    colors = ["#FF3B8D", "#2EA8FF", "#FFB020", "#9B5CFF", "#FF4A3D", "#21D07A"]
    return {"id": f"d{i + 1}", "on": True, "user": "", "label": "", "gift": "", "gift2": "", "gift3": "", "battle_gift": "", "goal": 0,
            "color": colors[i % len(colors)], "circle": True, "photo": "", "side": "left" if i % 2 == 0 else "right",
            "fight": False, "label_auto": False, "solo_goal": 0}


def _dance_style_default(bg: int = 0) -> dict:
    return {"bg": bg, "size": 100, "font": "", "color": "", "outline": ""}


DANCE_KEYS = ("grid_show", "grid_ref", "total_show", "total_ref", "clock_run", "logo_show", "logo_ref",
              "vs_show", "vs_ref", "vs_alt", "bar_show", "bar_ref", "round_next", "solo_run", "solo_next")


def dance_default() -> dict:
    return {"on": False, "layout": "bar", "show_total": True, "show_vs": True, "show_top": True, "rows_mode": "auto", "auto_remove": False, "battle_add": True,
            "total_title": "Puntos de hoy", "dancers": [_dancer_default(i) for i in range(6)],
            "battle_secs": 120,  # ⏱ reloj propio de la batalla (0 = sin reloj)
            "clock_hold": 3,  # ⏱ segundos que se queda cada reloj en 0:00 antes de quitarse (1 a 5)
            # 🎤 turno sola: pasa una bailarina y TODO lo que se done en su turno le cuenta a ella
            "solo": {"seconds": 60, "goal_mode": "same", "goal": 1000, "add_live": True, "count_win": True},
            "total_style": "classic", "bar_style": "classic", "solo_style": "poster", "clock": {"seconds": 180, "attach": False, "rounds": False}, "logo": {"file": "", "size": 60, "opacity": 100, "float": True},
            "vs": {"effect": "rain", "opacity": 75, "auto": True},
            "styles": {"grid": _dance_style_default(0), "total": _dance_style_default(55), "clock": _dance_style_default(45),
                       "bar": _dance_style_default(0), "solo": _dance_style_default(0)},
            # teclas Ctrl+Alt+… ya puestas (letras, para no chocar con las de las animaciones: números y F1–F12)
            "keys": {"grid_show": "G", "grid_ref": "H", "total_show": "Y", "total_ref": "U", "clock_run": "R",
                     "logo_show": "L", "logo_ref": "K", "vs_show": "V", "vs_ref": "B", "vs_alt": "C", "bar_show": "N", "bar_ref": "M", "round_next": "J",
                     "solo_run": "P", "solo_next": "O"}}


def dance_fix_config(cfg: dict) -> None:
    """Que el live de baile siempre tenga sus 6 lugares completos."""
    base = dance_default()
    d = cfg.get("dance") if isinstance(cfg.get("dance"), dict) else base
    dancers = [x for x in d.get("dancers", []) if isinstance(x, dict)][:6]
    fixed = []
    for i in range(6):
        x = dancers[i] if i < len(dancers) else {}
        fixed.append({**_dancer_default(i), **{k: v for k, v in x.items() if k in _dancer_default(i)}})
    d["dancers"] = fixed
    cfg["dance"] = d


DEFAULT_CONFIG["dance"] = dance_default()

# 7.3.0 👻 Efectos de ambiente (lives de terror, historias y relatos): su propia fuente w=fx (o w=fx&fx=<id>, uno solo).
# (id, segundos, intensidad 0–100, tecla preferida). Lo mismo que LIST en web/fx.js.
FX_DEFAULTS = [("interferencia", 1.4, 70, "I"), ("estatica", 0.9, 75, "S"), ("distorsion", 1.2, 70, "D"), ("oscuridad", 1.4, 80, "O"),
               ("parpadeo", 2.2, 80, "L"), ("apagon", 1.8, 100, "A"), ("latido", 2.4, 70, "K"), ("nocturna", 8.0, 70, "N")]
FX_IDS = [f[0] for f in FX_DEFAULTS]
DEFAULT_CONFIG["fx"] = {"volume": 80, "items": [{"id": i, "seconds": sec, "power": pw, "sound": True, "key": ""} for i, sec, pw, _k in FX_DEFAULTS]}


def fix_fx(cfg: dict) -> None:
    """Los 8 efectos, siempre en el mismo orden y con datos válidos (lo guardado se respeta)."""
    def _num(v, d, lo, hi):  # (aquí todavía no existe el _num de más abajo: esto corre al cargar la configuración)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:
            return d
        return min(hi, max(lo, v))
    fx = cfg.get("fx") if isinstance(cfg.get("fx"), dict) else {}
    saved = {x.get("id"): x for x in fx.get("items", []) if isinstance(x, dict)} if isinstance(fx.get("items"), list) else {}
    items = []
    for i, sec, pw, _k in FX_DEFAULTS:
        x = saved.get(i) or {}
        items.append({"id": i, "seconds": round(_num(x.get("seconds"), sec, 0.3, 60), 1), "power": int(_num(x.get("power"), pw, 0, 100)),
                      "sound": x["sound"] if isinstance(x.get("sound"), bool) else True,
                      "key": x.get("key") if x.get("key") in HOTKEY_KEYS else ""})
    cfg["fx"] = {"volume": int(_num(fx.get("volume"), 80, 0, 100)), "items": items}


def _taken_keys(cfg: dict) -> set:
    a = cfg["anims"]
    used = {i.get("key") for i in [*a.get("custom", []), *a.get("quick", []), *a.get("special", []), a.get("brb") or {}, a.get("soon") or {}] if i.get("key")}
    return used | {v for v in (cfg.get("dance") or {}).get("keys", {}).values() if v}


def fx_fix_keys(cfg: dict) -> None:
    """Una tecla, un solo botón: un efecto no puede repetir la tecla de una animación o del live de baile."""
    used = _taken_keys(cfg)
    for x in cfg["fx"]["items"]:
        if x["key"] and (x["key"] in used or x["key"] not in HOTKEY_KEYS):
            x["key"] = ""
        elif x["key"]:
            used.add(x["key"])


def fx_seed_keys(cfg: dict, saved: dict) -> None:
    """7.3.0: los efectos traen su tecla (la letra de su nombre si está libre; si no, la siguiente libre), una sola vez."""
    if saved.get("fx_keys"):
        return
    cfg["fx_keys"] = True
    used = _taken_keys(cfg) | {x["key"] for x in cfg["fx"]["items"] if x["key"]}
    pref = {i: k for i, _s, _p, k in FX_DEFAULTS}
    for x in cfg["fx"]["items"]:
        if x["key"]:
            continue
        k = pref[x["id"]] if pref[x["id"]] not in used else next((k for k in HOTKEY_KEYS[::-1] if k not in used and len(k) == 1 and k.isalpha()), "")
        x["key"] = k
        if k:
            used.add(k)


def fx_event(fx_id: str, preview: bool = False) -> dict | None:
    x = next((i for i in CONFIG["fx"]["items"] if i["id"] == fx_id), None)
    if not x:
        return None
    au = CONFIG["audio"]
    return new_event("fx", fx={**x, "volume": CONFIG["fx"]["volume"], "seed": round(random.random(), 4)},
                     app=au.get("anim_sound") == "app", out=au.get("out", ""), preview=bool(preview))


def _merge(base: dict, saved: dict) -> dict:
    out = {}
    for key, value in base.items():
        if isinstance(value, dict) and isinstance(saved.get(key), dict):
            out[key] = _merge(value, saved[key])
        elif key in saved and (type(saved[key]) is type(value) or (isinstance(value, float) and isinstance(saved[key], int))):
            out[key] = saved[key]
        else:
            out[key] = json.loads(json.dumps(value))
    return out


HOTKEY_KEYS = [*"1234567890", *(f"F{n}" for n in range(1, 13)), *"ABCDEFGHIJKLMNOPRSTUVWXYZ"]  # se usan con Ctrl+Alt (4.0: también letras)


def _scene_files() -> set:
    """Las animaciones que son personajes con letrero (de fábrica y del banco)."""
    names: set = set()
    for folder in (ANIM_DEFAULT, ANIM_BANK):
        with contextlib.suppress(OSError, ValueError):
            data = json.loads((folder / "escenas.json").read_text(encoding="utf-8"))
            if isinstance(data, dict):
                names.update(data)
    return names


def assign_keys(a: dict) -> None:
    """Cada botón con una tecla distinta (Ctrl+Alt+tecla); los que no tienen, la siguiente libre."""
    used: set = set()
    items = [*a.get("custom", []), *a.get("quick", []), *a.get("special", []), *([a["brb"]] if isinstance(a.get("brb"), dict) else []),
             *([a["soon"]] if isinstance(a.get("soon"), dict) else [])]
    for item in items:
        key = item.get("key") or ""
        if key not in HOTKEY_KEYS or key in used:
            item["key"] = ""
        else:
            used.add(key)
    for item in items:
        if item.get("_auto") and not item.get("key"):
            free = next((k for k in HOTKEY_KEYS if k not in used), "")
            item["key"] = free
            if free:
                used.add(free)
        item.pop("_auto", None)


def _split_quick(cfg: dict, saved: dict) -> None:
    """2.3.0: los botones rápidos se separan en Personalizados (personaje con letrero) y normales. No se borra ninguno."""
    a = cfg["anims"]
    old_quick = (saved.get("anims") or {}).get("quick")
    if not isinstance(old_quick, list):
        return  # nunca guardó botones: se quedan los de fábrica
    scenes = _scene_files()
    custom, quick = [], []
    for q in old_quick:
        if not isinstance(q, dict):
            continue
        if q.get("file") in scenes:
            custom.append({"id": str(q.get("id") or uuid.uuid4().hex[:8])[:20], "text": str(q.get("label") or "")[:60],
                           "file": q["file"], "char": True, "_auto": True})
        else:
            quick.append({**q, "_auto": True})
    for d in DEFAULT_CONFIG["anims"]["custom"]:  # completar hasta 5 personalizados con los de fábrica
        if len(custom) >= 5:
            break
        texts = DEFAULT_LIST_TEXTS.get(("custom", d["id"], "text"), {})
        custom.append({**d, "id": d["id"] if all(c["id"] != d["id"] for c in custom) else uuid.uuid4().hex[:8],
                       "text": texts.get(cfg.get("language", "es"), d["text"]), "_auto": True})
    for item in [*custom, *quick]:
        item["key"] = ""
    a["custom"], a["quick"] = custom, quick
    assign_keys(a)


def load_config() -> dict:
    with contextlib.suppress(OSError, json.JSONDecodeError):
        saved = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if isinstance(saved, dict):
            cfg = _merge(DEFAULT_CONFIG, saved)
            for rule in cfg["anims"]["rules"]:  # 1.1.2: el Heart Me de fábrica ahora es el globo corazón
                if rule.get("id") == "heartme" and rule.get("file") == "corazones.webp":
                    rule.update(file="globo-corazon.webp", seconds=2, size=80)
            if not saved.get("likes_rule_added"):  # 1.5.3: animación de fábrica cada 1000 likes
                cfg["likes_rule_added"] = True
                if not any(r.get("trigger") in ("likes", "user_likes") for r in cfg["anims"]["rules"]):
                    cfg["anims"]["rules"].append({"id": "likes", "on": True, "trigger": "user_likes", "gift": "", "min_diamonds": 1,
                                                  "every": 1000, "multiplier": 0, "file": "escena-chica.webp", "seconds": 5,
                                                  "name": True, "size": 70, "text": ""})
            for rule in cfg["anims"]["rules"]:
                # 1.6.0: la regla de likes de fábrica (1.5.3) ahora cuenta los likes de cada persona
                if (rule.get("id") == "likes" and rule.get("trigger") == "likes" and not rule.get("text")
                        and rule.get("file") == "escena-chica.webp" and not saved.get("user_likes_migrated")):
                    rule.update(trigger="user_likes", name=True)
                if "name" not in rule:  # 1.3.0: mostrar el nombre de quien lo mandó
                    rule["name"] = rule.get("id") in ("heartme", "follow", "big", "chest", "sub")
            if "custom" not in (saved.get("anims") or {}):
                _split_quick(cfg, saved)
            _keys_for_all(cfg, saved)
            if not saved.get("soon_key"):  # 5.3.0: «Ya casi iniciamos» trae su tecla (la siguiente libre), una sola vez
                cfg["soon_key"] = True
                if not cfg["anims"]["soon"].get("key"):
                    cfg["anims"]["soon"]["_auto"] = True
                    assign_keys(cfg["anims"])
            _seed_console(cfg, saved)
            dance_fix_config(cfg)
            for k in ALERT_ONE_OF:  # 4.8.5: alerta O animación (la animación trae su letrero)
                al = cfg["alerts"].get(k) or {}
                if al.get("banner") and al.get("anim"):
                    al["banner"] = False
            fix_goals(cfg)
            fix_fx(cfg)
            fx_fix_keys(cfg)
            fx_seed_keys(cfg, saved)
            return cfg
    cfg = _merge(DEFAULT_CONFIG, {})
    cfg["fresh_off"] = True
    dance_fix_config(cfg)
    cfg["anims"]["soon"]["_auto"] = True
    cfg["soon_key"] = True
    _keys_for_all(cfg, {})
    _seed_console(cfg, {})
    fix_fx(cfg)
    fx_seed_keys(cfg, {})
    return cfg


def _seed_console(cfg: dict, saved: dict) -> None:
    """2.6.0: la consola de sonidos viene con los 36 recomendados (6×6) del banco (una sola vez; si luego los quitas, no regresan solos)."""
    if saved.get("console_seeded"):
        # 2.6.1: quien recibió en 2.6.0 los 63 sonidos y no los tocó, pasa a los 36 recomendados (6×6)
        if not saved.get("console_6x6"):
            cfg["console_6x6"] = True
            bank: list = []
            with contextlib.suppress(OSError, ValueError):
                bank = json.loads((SOUND_BANK / "sonidos.json").read_text(encoding="utf-8"))
            files = [x.get("file") for x in cfg["console"]["sounds"]]
            if bank and len(files) == len(bank) and set(files) == {b["file"] for b in bank}:
                cfg["console"]["sounds"] = bank_console_items(cfg.get("language", "es"))
        return
    cfg["console_6x6"] = True
    cfg["console_seeded"] = True
    if not cfg["console"]["sounds"]:
        cfg["console"]["sounds"] = bank_console_items(cfg.get("language", "es"))


# La consola recomendada: 6×6 = 36 sonidos del banco, por renglones (festejo, risas, efectos, voces).
CONSOLE_RECOMMENDED = [
    "aplausos.mp3", "ovacion.mp3", "redoble-platillo.mp3", "corneta.mp3", "ta-da.mp3", "fanfarria-orquesta.mp3",
    "victoria-piano.mp3", "guitarra-rockera.mp3", "fanfarria-8bit.mp3", "fuegos-artificiales.mp3", "cañon-confeti.mp3", "jingle-alegre.mp3",
    "risa-mujer.mp3", "risa-hombre.mp3", "risa-malvada.mp3", "eructo.mp3", "boing.mp3", "triste-trombon.mp3",
    "subir-nivel.mp3", "power-up.mp3", "monedas.mp3", "magia.mp3", "campanitas.mp3", "ding.mp3",
    "subida.mp3", "whoosh.mp3", "silbato.mp3", "tambor-militar.mp3", "platillo.mp3", "laser.mp3",
    "voz-congratulations.mp3", "voz-you-win.mp3", "voz-winner.mp3", "voz-level-up.mp3", "voz-fight.mp3", "voz-game-over.mp3",
]


def bank_console_items(lang: str, skip: set | None = None) -> list[dict]:
    colors = ["#FE2C55", "#25F4EE", "#FFB020", "#7C5CFF", "#2ECC71", "#FF7AB6", "#3DA5FF", "#FF6B3D"]
    order = {"fiesta": 0, "risas": 1, "efectos": 2, "voces": 3}
    bank: list = []
    with contextlib.suppress(OSError, ValueError):  # (se usa al cargar la configuración, antes de sound_bank())
        bank = json.loads((SOUND_BANK / "sonidos.json").read_text(encoding="utf-8"))
    by_file = {b["file"]: b for b in bank}
    bank = [by_file[f] for f in CONSOLE_RECOMMENDED if f in by_file]
    items = []
    for b in bank:
        if skip and b["file"] in skip:
            continue
        name = (b.get("name") or {}).get(lang) or (b.get("name") or {}).get("es") or Path(b["file"]).stem
        items.append({"id": uuid.uuid4().hex[:8], "name": name[:40], "file": b["file"], "volume": 100,
                      "color": colors[order.get(b.get("cat"), 0) * 2 % len(colors)]})
    return items


def my_sounds() -> list[dict]:
    """Los sonidos que tú agregaste (tu carpeta de sonidos)."""
    if not SOUNDS_DIR.is_dir():
        return []
    return [{"file": p.name, "name": re.sub(r"[_]+", " ", p.stem).strip(), "cat": "tuyos", "mine": True}
            for p in sorted(SOUNDS_DIR.iterdir(), key=lambda p: p.name.lower()) if p.is_file() and p.suffix.lower() in SOUND_EXTS]


def _keys_for_all(cfg: dict, saved: dict) -> None:
    """2.5.3: las animaciones especiales y «Ya regresamos» también traen tecla Ctrl+Alt (la siguiente libre), una sola vez."""
    if saved.get("keys_for_all"):
        return
    cfg["keys_for_all"] = True
    a = cfg["anims"]
    for item in [*a.get("special", []), a["brb"]]:
        if not item.get("key"):
            item["_auto"] = True
    assign_keys(a)


def save_config(config: dict) -> None:
    with CONFIG_LOCK:
        HOME.mkdir(parents=True, exist_ok=True)
        tmp = CONFIG_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(config, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(CONFIG_PATH)


# Textos que trae EC-Tok de fábrica, en cada idioma. Al cambiar de idioma se cambian solo los que
# no habías editado (si el texto sigue igual al de fábrica del idioma anterior).
DEFAULT_TEXTS: dict[tuple, dict[str, str]] = {
    ("alerts", "gift", "text"): {"es": "{user} envió {count}× {gift}", "en": "{user} sent {count}× {gift}", "pt": "{user} enviou {count}× {gift}", "zh": "{user} 送出了 {count}× {gift}"},
    ("alerts", "follow", "text"): {"es": "{user} te empezó a seguir", "en": "{user} followed you", "pt": "{user} começou a te seguir", "zh": "{user} 关注了你"},
    ("alerts", "share", "text"): {"es": "{user} compartió el live", "en": "{user} shared the LIVE", "pt": "{user} compartilhou a live", "zh": "{user} 分享了直播"},
    ("alerts", "like", "text"): {"es": "¡Ya llevamos {likes} likes!", "en": "We reached {likes} likes!", "pt": "Já temos {likes} curtidas!", "zh": "已经有 {likes} 个赞了！"},
    ("alerts", "gift_special", "text"): {"es": "¡Gracias por tu {gift}, {user}!", "en": "Thanks for your {gift}, {user}!", "pt": "Obrigado pelo seu {gift}, {user}!", "zh": "谢谢你的 {gift}，{user}！"},
    ("tts", "comment_text"): {"es": "{user} dice: {text}", "en": "{user} says: {text}", "pt": "{user} diz: {text}", "zh": "{user} 说：{text}"},
    ("tts", "gift_text"): {"es": "{user} envió {count} {gift}. ¡Gracias!", "en": "{user} sent {count} {gift}. Thank you!", "pt": "{user} enviou {count} {gift}. Obrigado!", "zh": "{user} 送出了 {count} 个 {gift}。谢谢！"},
    ("tts", "follow_text"): {"es": "Gracias por seguirme, {user}", "en": "Thanks for following, {user}", "pt": "Obrigado por me seguir, {user}", "zh": "谢谢关注，{user}"},
    ("tts", "share_text"): {"es": "Gracias por compartir, {user}", "en": "Thanks for sharing, {user}", "pt": "Obrigado por compartilhar, {user}", "zh": "谢谢分享，{user}"},
    ("top", "title"): {"es": "Top donadores", "en": "Top gifters", "pt": "Top doadores", "zh": "送礼榜"},
    ("songs", "title"): {"es": "🎵 Canciones pedidas", "en": "🎵 Song requests", "pt": "🎵 Músicas pedidas", "zh": "🎵 点歌列表"},
    ("likers", "title"): {"es": "Top likes", "en": "Top likers", "pt": "Top curtidas", "zh": "点赞榜"},
    ("anims", "brb", "text"): {"es": "Ya regresamos", "en": "Be right back", "pt": "Já voltamos", "zh": "马上回来"},
    ("anims", "soon", "text"): {"es": "Ya casi iniciamos", "en": "Starting soon", "pt": "Já vamos começar", "zh": "马上开始"},
    ("anims", "soon", "sub"): {"es": "Ponte cómodo, ya casi empezamos 💖", "en": "Get comfy, we're about to start 💖",
                               "pt": "Fique à vontade, já vamos começar 💖", "zh": "找个舒服的位置，我们马上开始 💖"},
    ("anims", "soon", "end_text"): {"es": "¡Ya empezamos!", "en": "Here we go!", "pt": "Começou!", "zh": "开始啦！"},
    ("anims", "brb", "sub"): {"es": "No te vayas 💖", "en": "Don't go anywhere 💖", "pt": "Não vá embora 💖", "zh": "别走开 💖"},
}
DEFAULT_LIST_TEXTS = {  # (lista, id, campo)
    ("goals", "likes", "title"): {"es": "Meta de likes", "en": "Likes goal", "pt": "Meta de curtidas", "zh": "点赞目标"},
    ("goals", "diamonds", "title"): {"es": "Meta de diamantes", "en": "Diamonds goal", "pt": "Meta de diamantes", "zh": "钻石目标"},
    ("quick", "q1", "label"): {"es": "Corazones", "en": "Hearts", "pt": "Corações", "zh": "爱心"},
    ("quick", "q2", "label"): {"es": "Confeti", "en": "Confetti", "pt": "Confete", "zh": "彩纸"},
    ("quick", "q3", "label"): {"es": "¡Gracias!", "en": "Thank you!", "pt": "Obrigado!", "zh": "谢谢！"},
    ("quick", "q6", "label"): {"es": "Fuegos", "en": "Fireworks", "pt": "Fogos", "zh": "烟花"},
    ("custom", "c1", "text"): {"es": "¡Gracias!", "en": "Thank you!", "pt": "Obrigado!", "zh": "谢谢！"},
    ("custom", "c2", "text"): {"es": "¡Bienvenidos!", "en": "Welcome!", "pt": "Bem-vindos!", "zh": "欢迎！"},
    ("custom", "c3", "text"): {"es": "¡Síganme!", "en": "Follow me!", "pt": "Me sigam!", "zh": "关注我！"},
    ("custom", "c4", "text"): {"es": "¡Compartan el live!", "en": "Share the LIVE!", "pt": "Compartilhem a live!", "zh": "分享直播吧！"},
    ("custom", "c5", "text"): {"es": "¡Toquen la pantalla!", "en": "Tap the screen!", "pt": "Toquem na tela!", "zh": "点点屏幕！"},
}


# 7.0.0: cada tipo de meta tiene SIEMPRE la misma fuente (?w=…), para que no cambie aunque borres y vuelvas a crear metas
GOAL_SOURCES = {"likes": "goal", "diamonds": "goalcoins", "follows": "goalfollow", "shares": "goalshare", "gifts": "goalgifts",
                "subs": "goalsusc", "gift": "goalonegift"}  # 7.1.0: ⭐ suscripciones y 🎁 un regalo específico
GOAL_FIXED = (("likes", "likes", True, 10000), ("diamonds", "diamonds", False, 1000))  # (id, tipo, prendida al crearla, meta)


def fix_goals(cfg: dict) -> None:
    """7.0.0: la meta de likes y la de diamantes siempre existen (no se borran ni cambian de tipo) y van primero.
    Si ya tenías una de ese tipo, esa se vuelve la fija (con lo que ya tenía: título, meta, prendida o no)."""
    goals = cfg.get("goals") or []
    lang = cfg.get("language", "es")
    fixed = []
    for gid, kind, on, target in GOAL_FIXED:
        g = next((x for x in goals if x.get("id") == gid), None)
        if g is None:
            g = next((x for x in goals if x.get("kind") == kind and x.get("id") not in ("likes", "diamonds")), None)
        if g is None:
            g = {"id": gid, "on": on, "kind": kind, "target": target, "title": DEFAULT_LIST_TEXTS[("goals", gid, "title")].get(lang, ""),
                 "anim": True, "anim_file": ""}
        g.update(id=gid, kind=kind)
        fixed.append(g)
    cfg["goals"] = fixed + [x for x in goals if all(x is not f for f in fixed)]


def _list_for(cfg: dict, name: str) -> list:
    return cfg["goals"] if name == "goals" else cfg["anims"][name]


LANGS = ("es", "en", "pt", "zh")
COMMUNITY_GIFT = "Community Gift"  # 5.2.0: el regalo de la comunidad (1 moneda; mismo nombre, imagen distinta en cada live)


def ui_lang() -> str:
    """5.1.0: idioma de la ventana de EC-Tok (botones, avisos, ventanas para elegir archivos)."""
    return CONFIG.get("ui_language") or CONFIG.get("language") or "es"


def set_language(cfg: dict, old: str, new: str) -> None:
    """Cambiar los textos de fábrica al nuevo idioma (los que editaste se quedan)."""
    for path, texts in DEFAULT_TEXTS.items():
        node = cfg
        for key in path[:-1]:
            node = node[key]
        if node.get(path[-1]) == texts.get(old):
            node[path[-1]] = texts[new]
    thanks = {"es": "gracias.webp", "en": "thank-you.webp", "pt": "obrigado.webp", "zh": "thank-you.webp"}  # la animación con texto
    for item in [*cfg["anims"]["rules"], *cfg["anims"]["quick"]]:
        if item.get("file") == thanks.get(old):
            item["file"] = thanks[new]
    for (name, item_id, field), texts in DEFAULT_LIST_TEXTS.items():
        for item in _list_for(cfg, name):
            if item.get("id") == item_id and item.get(field) == texts.get(old):
                item[field] = texts[new]
    cfg["language"] = new


def _first_language() -> None:
    """La primera vez: el idioma que elegiste en el instalador."""
    if CONFIG_PATH.exists():
        return
    with contextlib.suppress(OSError):
        lang = (HOME / "language.txt").read_text(encoding="utf-8").strip().lower()[:2]
        if lang in ("en", "pt", "zh"):
            set_language(CONFIG, "es", lang)
            save_config(CONFIG)


CONFIG = load_config()
_first_language()
HEX = re.compile(r"#[0-9a-fA-F]{6}")


def _text(value, default: str, limit: int = 200) -> str:
    return str(value)[:limit] if isinstance(value, str) else default


def _num(value, default, lo, hi):
    return min(hi, max(lo, value)) if isinstance(value, (int, float)) and not isinstance(value, bool) else default


def clean_config(data: dict) -> dict:
    """Validar lo que manda la ventana (solo se guardan datos conocidos y razonables)."""
    cfg = load_config()
    if "username" in data:
        cfg["username"] = _text(data["username"], "", 60).strip().lstrip("@")
    if "euler_key" in data:
        cfg["euler_key"] = _text(data["euler_key"], "", 200).strip()
    if isinstance(data.get("autoconnect"), bool):
        cfg["autoconnect"] = data["autoconnect"]
    if "link_browser" in data and (data["link_browser"] == "" or data["link_browser"] in {b[0] for b in BROWSERS}):
        cfg["link_browser"] = data["link_browser"]
    if data.get("ui_language") in LANGS:
        cfg["ui_language"] = data["ui_language"]
    if data.get("language") in LANGS and data["language"] != cfg["language"]:
        if not cfg.get("ui_language"):
            cfg["ui_language"] = cfg["language"]  # la ventana se queda en el idioma que ya tenías
        new_lang = data["language"]
        data = {k: v for k, v in data.items() if k not in ("alerts", "tts", "top", "anims", "goals")}  # se cambian abajo
        set_language(cfg, cfg["language"], new_lang)
    alerts = data.get("alerts")
    if isinstance(alerts, dict):
        for kind, current in cfg["alerts"].items():
            new = alerts.get(kind)
            if isinstance(new, dict):
                if isinstance(new.get("on"), bool):
                    current["on"] = new["on"]
                current["text"] = _text(new.get("text"), current["text"], 120)
                current["seconds"] = _num(new.get("seconds"), current["seconds"], 1, 30)
                if "min_diamonds" in current:
                    current["min_diamonds"] = int(_num(new.get("min_diamonds"), current["min_diamonds"], 0, 100000))
                if "every" in current:
                    current["every"] = int(_num(new.get("every"), current["every"], 10, 10_000_000))
                if "gift" in current and "gift" in new:
                    current["gift"] = _text(new.get("gift"), current["gift"], 60).strip()
                for flag in ("banner", "anim"):
                    if isinstance(new.get(flag), bool):
                        current[flag] = new[flag]
                if kind in ALERT_ONE_OF and current.get("banner") and current.get("anim"):
                    current["banner"] = False  # 4.8.5: la animación ya trae su letrero; si salen los dos se enciman
                if "anim_file" in new:
                    current["anim_file"] = Path(str(new.get("anim_file") or "")).name
                current["anim_size"] = int(_num(new.get("anim_size"), current.get("anim_size", 70), 10, 100))
    console = data.get("console")
    if isinstance(console, dict):
        c = cfg["console"]
        if isinstance(console.get("ontop"), bool):
            c["ontop"] = console["ontop"]
        if isinstance(console.get("sounds"), list):
            c["sounds"] = [{"id": _text(x.get("id"), uuid.uuid4().hex[:8], 20), "name": _text(x.get("name"), "Sonido", 40),
                            "file": Path(str(x.get("file") or "")).name, "volume": int(_num(x.get("volume"), 100, 0, 100)),
                            "color": x.get("color") if HEX.fullmatch(str(x.get("color") or "")) else ""}
                           for x in console["sounds"][:CONSOLE_MAX] if isinstance(x, dict) and x.get("file")]
    style = data.get("style")
    if isinstance(style, dict):
        s = cfg["style"]
        for key in ("color", "accent"):
            if HEX.fullmatch(str(style.get(key) or "")):
                s[key] = style[key]
        s["font_size"] = int(_num(style.get("font_size"), s["font_size"], 16, 90))
        if style.get("animation") in ("pop", "slide", "bounce", "fade"):
            s["animation"] = style["animation"]
        if style.get("position") in ("top", "center", "bottom"):
            s["position"] = style["position"]
    if isinstance(data.get("sounds"), list):
        rules = []
        for rule in data["sounds"][:100]:
            if not isinstance(rule, dict) or rule.get("trigger") not in ("any_gift", "gift", "community", "min_diamonds", "follow", "share", "likes"):
                continue
            file = Path(str(rule.get("file") or "")).name
            rules.append({"id": _text(rule.get("id"), uuid.uuid4().hex[:8], 20), "on": rule.get("on") is not False,
                          "trigger": rule["trigger"], "gift": _text(rule.get("gift"), "", 60).strip(),
                          "min_diamonds": int(_num(rule.get("min_diamonds"), 1, 0, 1_000_000)),
                          "every": int(_num(rule.get("every"), 500, 10, 10_000_000)),
                          "file": file, "name": _text(rule.get("name"), file, 120),
                          "volume": int(_num(rule.get("volume"), 80, 0, 100))})
        cfg["sounds"] = rules
    if isinstance(data.get("sound_overlap"), bool):
        cfg["sound_overlap"] = data["sound_overlap"]
    tts = data.get("tts")
    if isinstance(tts, dict):
        t = cfg["tts"]
        for key in ("on", "comments", "gifts", "follows", "shares", "skip_links"):
            if isinstance(tts.get(key), bool):
                t[key] = tts[key]
        t["voice"] = _text(tts.get("voice"), t["voice"], 120)
        t["prefix"] = _text(tts.get("prefix"), t["prefix"], 10)
        for key in ("comment_text", "gift_text", "follow_text", "share_text"):
            t[key] = _text(tts.get(key), t[key], 120)
        t["rate"] = float(_num(tts.get("rate"), t["rate"], 0.5, 2.0))
        t["pitch"] = float(_num(tts.get("pitch"), t["pitch"], 0.5, 2.0))
        t["volume"] = float(_num(tts.get("volume"), t["volume"], 0.0, 1.0))
        t["max_chars"] = int(_num(tts.get("max_chars"), t["max_chars"], 20, 300))
    if isinstance(data.get("goals"), list):
        goals = []
        for goal in data["goals"][:12]:
            if isinstance(goal, dict) and goal.get("kind") in GOAL_SOURCES:
                goals.append({"id": _text(goal.get("id"), uuid.uuid4().hex[:8], 20), "on": goal.get("on") is not False,
                              "kind": goal["kind"], "target": int(_num(goal.get("target"), 100, 1, 1_000_000_000)),
                              "title": _text(goal.get("title"), "Meta", 60), "gift": _text(goal.get("gift"), "", 60),
                              "anim": goal.get("anim") is not False, "anim_file": Path(str(goal.get("anim_file") or "")).name})
        cfg["goals"] = goals
        fix_goals(cfg)
    anims = data.get("anims")
    if isinstance(anims, dict):
        a = cfg["anims"]
        triggers = ("any_gift", "gift", "community", "min_diamonds", "follow", "share", "likes", "user_likes", "subscribe", "superfan", "envelope",
                    "battle_start", "battle_end", "booster")
        if isinstance(anims.get("rules"), list):
            rules = []
            for r in anims["rules"][:60]:
                if isinstance(r, dict) and r.get("trigger") in triggers:
                    rules.append({"id": _text(r.get("id"), uuid.uuid4().hex[:8], 20), "on": r.get("on") is not False,
                                  "trigger": r["trigger"], "gift": _text(r.get("gift"), "", 60).strip(),
                                  "min_diamonds": int(_num(r.get("min_diamonds"), 1, 0, 1_000_000)),
                                  "every": int(_num(r.get("every"), 1000, 10, 10_000_000)),
                                  "multiplier": int(_num(r.get("multiplier"), 0, 0, 5)),
                                  "file": Path(str(r.get("file") or "")).name, "seconds": float(_num(r.get("seconds"), 4, 1, 30)),
                                  "size": int(_num(r.get("size"), 70, 10, 100)), "name": bool(r.get("name")),
                                  "text": _text(r.get("text"), "", 120)})
            a["rules"] = rules
        if isinstance(anims.get("quick"), list):
            a["quick"] = [{"id": _text(q.get("id"), uuid.uuid4().hex[:8], 20), "label": _text(q.get("label"), "Animación", 30),
                           "file": Path(str(q.get("file") or "")).name, "key": _text(q.get("key"), "", 4)}
                          for q in anims["quick"][:12] if isinstance(q, dict)]
        if isinstance(anims.get("custom"), list):
            a["custom"] = [{"id": _text(q.get("id"), uuid.uuid4().hex[:8], 20), "text": _text(q.get("text"), "", 60),
                            "file": Path(str(q.get("file") or "")).name, "char": q.get("char") is not False,
                            "key": _text(q.get("key"), "", 4)} for q in anims["custom"][:12] if isinstance(q, dict)]
        a["quick_seconds"] = float(_num(anims.get("quick_seconds"), a["quick_seconds"], 1, 30))
        a["quick_size"] = int(_num(anims.get("quick_size"), a["quick_size"], 10, 100))
        if isinstance(anims.get("special"), list):
            # sound: "" = el sonido del video · "none" = sin sonido · un archivo de sonido (banco o tuyo) en lugar del del video
            a["special"] = [{"id": _text(q.get("id"), uuid.uuid4().hex[:8], 20), "label": _text(q.get("label"), "Especial", 40),
                             "file": Path(str(q.get("file") or "")).name, "size": int(_num(q.get("size"), 100, 10, 100)),
                             "volume": int(_num(q.get("volume"), 100, 0, 100)), "seconds": float(_num(q.get("seconds"), 0, 0, 120)),
                             "key": _text(q.get("key"), "", 4), "sound": Path(_text(q.get("sound"), "", 120)).name,
                             "_auto": "key" not in q}  # las de antes (sin tecla) toman la siguiente libre
                            for q in anims["special"][:SPECIAL_MAX] if isinstance(q, dict)]
        if isinstance(anims.get("mvp"), list):
            a["mvp"] = [{"id": _text(q.get("id"), uuid.uuid4().hex[:8], 20), "user": _text(q.get("user"), "", 40).strip().lstrip("@").strip(),
                         "trigger": q.get("trigger") if q.get("trigger") in ("min_diamonds", "gift") else "min_diamonds",
                         "min_diamonds": int(_num(q.get("min_diamonds"), 1000, 1, 10_000_000)),
                         "gift": _text(q.get("gift"), "", 60).strip(), "file": Path(str(q.get("file") or "")).name}
                        for q in anims["mvp"][:50] if isinstance(q, dict)]
        brb = anims.get("brb")
        if isinstance(brb, dict):
            a["brb"]["file"] = Path(str(brb.get("file") or a["brb"]["file"])).name
            a["brb"]["text"] = _text(brb.get("text"), a["brb"]["text"], 60)
            a["brb"]["sub"] = _text(brb.get("sub"), a["brb"]["sub"], 80)
            if isinstance(brb.get("dim"), bool):
                a["brb"]["dim"] = brb["dim"]
            a["brb"]["id"] = "brb"
            a["brb"]["key"] = _text(brb.get("key"), "", 4)
            if "key" not in brb:  # 2.5.3: «Ya regresamos» también trae su tecla; la siguiente libre
                a["brb"]["_auto"] = True
        soon = anims.get("soon")
        if isinstance(soon, dict):
            o = a["soon"]
            o["file"] = Path(str(soon.get("file", o["file"]) or "")).name
            for k, n in (("text", 60), ("sub", 120), ("end_text", 60)):
                o[k] = _text(soon.get(k), o[k], n)
            for k, lo, hi in (("minutes", 0, 60), ("seconds", 0, 59)):
                with contextlib.suppress(TypeError, ValueError):
                    o[k] = max(lo, min(hi, int(soon.get(k, o[k]))))
            if o["minutes"] == 0 and o["seconds"] < 5:
                o["seconds"] = 5
            if soon.get("style") in SOON_STYLES:
                o["style"] = soon["style"]
            for k in ("color", "accent"):
                if isinstance(soon.get(k), str) and re.fullmatch(r"#[0-9a-fA-F]{6}", soon[k]):
                    o[k] = soon[k]
            for k in ("dim", "auto_off", "big10", "viewers", "guests"):
                if isinstance(soon.get(k), bool):
                    o[k] = soon[k]
            o["id"] = "soon"
            if "key" in soon:
                o["key"] = _text(soon.get("key"), "", 4)
        assign_keys(a)
    top = data.get("top")
    if isinstance(top, dict):
        cfg["top"]["count"] = int(_num(top.get("count"), cfg["top"]["count"], 1, 10))
        cfg["top"]["title"] = _text(top.get("title"), cfg["top"]["title"], 60)
        cfg["top"]["bg"] = int(_num(top.get("bg"), cfg["top"].get("bg", 72), 0, 100))
    likers = data.get("likers")
    if isinstance(likers, dict):
        cfg["likers"]["count"] = int(_num(likers.get("count"), cfg["likers"]["count"], 1, 10))
        cfg["likers"]["title"] = _text(likers.get("title"), cfg["likers"]["title"], 60)
        cfg["likers"]["bg"] = int(_num(likers.get("bg"), cfg["likers"].get("bg", 72), 0, 100))
    songs = data.get("songs")
    if isinstance(songs, dict):
        o = cfg["songs"]
        for k in ("on", "one_per_user", "show_user", "outline", "how", "karaoke"):
            if isinstance(songs.get(k), bool):
                o[k] = songs[k]
        pre = str(songs.get("prefix", o["prefix"]) or "").strip()
        if 1 <= len(pre) <= 12 and "*" not in pre and " " not in pre:  # un emoji (algunos ocupan varios caracteres)
            o["prefix"] = pre
        o["title"] = _text(songs.get("title"), o["title"], 60)
        o["max"] = int(_num(songs.get("max"), o["max"], 1, 50))
        o["show"] = int(_num(songs.get("show"), o["show"], 1, 15))
        o["bg"] = int(_num(songs.get("bg"), o["bg"], 0, 100))
        o["size"] = int(_num(songs.get("size"), o["size"], 50, 250))
        o["speed"] = round(_num(songs.get("speed"), o["speed"], 1, 15), 1)
        if songs.get("font") in SONG_FONTS:
            o["font"] = songs["font"]
        if songs.get("motion") in ("static", "v", "h"):
            o["motion"] = songs["motion"]
        for k in ("color", "outline_color"):
            if isinstance(songs.get(k), str) and HEX.fullmatch(songs[k]):
                o[k] = songs[k].upper()
        for k in ("title_color", "title_outline", "how_color", "how_outline", "fmt_color", "fmt_outline"):
            if k in songs:
                v = str(songs.get(k) or "")
                o[k] = v.upper() if HEX.fullmatch(v) else ""
    gm = data.get("game")
    if isinstance(gm, dict):
        o = cfg["game"]
        if isinstance(gm.get("on"), bool):
            o["on"] = gm["on"]
        for k in ("a", "b"):
            if k in gm:
                o[k] = re.sub(r"[^\w.]", "", _text(gm.get(k), "", 40).strip().lstrip("@"))[:30]
        for k in ("a_color", "b_color"):
            if isinstance(gm.get(k), str) and HEX.fullmatch(gm[k]):
                o[k] = gm[k].upper()
        if gm.get("metric") in GAME_METRICS:
            o["metric"] = gm["metric"]
        if "gift" in gm:
            o["gift"] = _text(gm.get("gift"), "", 60).strip()
        if gm.get("mode") in ("time", "goal"):
            o["mode"] = gm["mode"]
        o["secs"] = int(_num(gm.get("secs"), o["secs"], 30, 300))
        o["goal"] = int(_num(gm.get("goal"), o["goal"], 1, 100_000_000))
        if gm.get("effect") in GAME_EFFECTS:
            o["effect"] = gm["effect"]
        if gm.get("bar_style") in DANCE_BAR_STYLES:
            o["bar_style"] = gm["bar_style"]
        if isinstance(gm.get("ontop"), bool):
            o["ontop"] = gm["ontop"]
        if isinstance(gm.get("show_title"), bool):
            o["show_title"] = gm["show_title"]
        if "title" in gm:
            o["title"] = _text(gm.get("title"), "", 60).strip()
        if isinstance(gm.get("win_on"), bool):
            o["win_on"] = gm["win_on"]
        if "win_file" in gm:
            o["win_file"] = Path(str(gm.get("win_file") or "")).name
        if "win_text" in gm:
            o["win_text"] = _text(gm.get("win_text"), "", 40).strip()
        if "auto_hide" in gm:
            with contextlib.suppress(TypeError, ValueError):
                if int(gm["auto_hide"]) in GAME_AUTO_HIDE:
                    o["auto_hide"] = int(gm["auto_hide"])
        st = gm.get("style")
        if isinstance(st, dict):
            so = o["style"]
            so["bg"] = int(_num(st.get("bg"), so["bg"], 0, 100))
            so["size"] = int(_num(st.get("size"), so["size"], 40, 250))
            so["font"] = _text(st.get("font"), so["font"], 40)
            for k in ("color", "outline"):
                if k in st:
                    v = str(st.get(k) or "")
                    so[k] = v.upper() if HEX.fullmatch(v) else ""
    if "goals_bg" in data:
        cfg["goals_bg"] = int(_num(data.get("goals_bg"), cfg.get("goals_bg", 72), 0, 100))
    audio = data.get("audio")
    if isinstance(audio, dict):
        au = cfg["audio"]
        au["out"] = _text(audio.get("out"), au["out"], 200)
        au["out_label"] = _text(audio.get("out_label"), au["out_label"], 200)
        if audio.get("anim_sound") in ("source", "app"):
            au["anim_sound"] = audio["anim_sound"]
    if isinstance(data.get("dance"), dict):
        cfg["dance"] = clean_dance(data["dance"], cfg["dance"])
    dance_fix_keys(cfg)
    if isinstance(data.get("fx"), dict):  # 👻 efectos
        cfg["fx"] = {"volume": data["fx"].get("volume", cfg["fx"]["volume"]),
                     "items": data["fx"].get("items") if isinstance(data["fx"].get("items"), list) else cfg["fx"]["items"]}
        fix_fx(cfg)
    fx_fix_keys(cfg)
    actions = data.get("actions")
    if isinstance(actions, dict):
        a = cfg["actions"]
        a["title"] = _text(actions.get("title"), a["title"], 60)
        if actions.get("layout") in ("side", "stack", "grid"):  # grid: cuadrícula de N columnas (recomendado hasta 6×6)
            a["layout"] = actions["layout"]
        a["cols"] = int(_num(actions.get("cols"), a.get("cols", 4), 1, 8))
        gap = actions.get("gap", a.get("gap", 2))  # separación entre metas: 1 (mínima, sin pegarse) a 5 (bien separadas)
        a["gap"] = int(_num(gap, 2, 1, 5)) if isinstance(gap, (int, float)) and 1 <= gap <= 5 else 2
        a["bg"] = int(_num(actions.get("bg"), a.get("bg", 0), 0, 100))       # fondo oscuro: 0 = transparente, 100 = sólido
        a["size"] = int(_num(actions.get("size"), a["size"], 40, 250))
        if isinstance(actions.get("circle"), bool):
            a["circle"] = actions["circle"]
        if isinstance(actions.get("carousel"), bool):
            a["carousel"] = actions["carousel"]
        if actions.get("car_dir") in ("v", "h"):
            a["car_dir"] = actions["car_dir"]
        a["car_show"] = int(_num(actions.get("car_show"), a.get("car_show", 5), 3, 9))
        a["car_speed"] = round(_num(actions.get("car_speed"), a.get("car_speed", 3), 1, 15), 1)
        for key in ("title_color", "title_outline", "text_color", "text_outline"):
            if key in actions:
                value = str(actions.get(key) or "")
                a[key] = value.upper() if HEX.fullmatch(value) else ""
        if isinstance(actions.get("items"), list):
            items = []
            for item in actions["items"][:ACTIONS_MAX]:
                if isinstance(item, dict):
                    image = str(item.get("image") or "")
                    items.append({"id": re.sub(r"[^\w-]", "", str(item.get("id") or uuid.uuid4().hex[:8]))[:12] or uuid.uuid4().hex[:8],
                                  "image": image if action_image_path(image) or gift_image_ok(image) else "",
                                  # hasta 4 renglones (Enter para cambiar de renglón)
                                  "text": "\n".join(_text(item.get("text"), "", 160).replace("\r", "").split("\n")[:4])})
            a["items"] = items
    return cfg


# ---------------------------------------------------------------------------
# Eventos en vivo para la ventana y los overlays (Server-Sent Events)
# ---------------------------------------------------------------------------
ACTIONS_MAX = 48  # metas de acción: hasta 48 (en cuadrícula se recomienda hasta 6×6 = 36)


def _peer_closed(sock) -> bool:
    """¿La otra punta cerró la conexión? (sin esperar a que falle un envío)."""
    import select

    with contextlib.suppress(OSError, ValueError):
        ready, _w, _x = select.select([sock], [], [], 0)
        if ready:
            import socket

            return sock.recv(1, socket.MSG_PEEK) == b""
        return False
    return True


class Bus:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.subs: dict[int, tuple[str, queue.Queue]] = {}
        self.next_id = 1

    def subscribe(self, who: str) -> tuple[int, queue.Queue]:
        with self.lock:
            sid = self.next_id
            self.next_id += 1
            q: queue.Queue = queue.Queue(maxsize=500)
            self.subs[sid] = (who, q)
            return sid, q

    def unsubscribe(self, sid: int) -> None:
        with self.lock:
            self.subs.pop(sid, None)

    def emit(self, event: dict) -> None:
        with self.lock:
            targets = list(self.subs.values())
        for _who, q in targets:
            with contextlib.suppress(queue.Full):
                q.put_nowait(event)

    def count(self, who: str | None = None) -> int:
        with self.lock:
            return sum(1 for w, _q in self.subs.values() if who is None or w == who)


BUS = Bus()

from ectok_live import Live, new_event, test_event  # noqa: E402

# ---------------------------------------------------------------------------
# Animaciones: banco (las de EC-Tok + las tuyas), reglas automáticas y «ya regresamos»
# ---------------------------------------------------------------------------
BRB = {"on": False}
USER_LIKE_MARKS: dict[tuple, int] = {}
LIKE_MARKS: dict[str, int] = {}
ALERT_LIKE_MARK = {"value": None}
CONSOLE_MAX = 100


def anim_label(stem: str) -> str:
    """«Girl-Dey-Sign-Up» → «Girl Dey Sign Up»; «x2» → «X2»; «fuegos-artificiales» → «Fuegos artificiales»."""
    text = re.sub(r"[-_]+", " ", stem).strip()
    return text[:1].upper() + text[1:] if text else stem


ANIM_NAMES_FILE = "nombres.json"    # en la carpeta de tus animaciones: el nombre con que tú las llamaste
ANIM_ORIGIN_FILE = "origenes.json"  # y de qué archivo de tu PC salió cada una


def _anim_map(name: str) -> dict:
    with contextlib.suppress(OSError, ValueError):
        data = json.loads((ANIM_USER / name).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items()}
    return {}


def anim_names() -> dict:
    return _anim_map(ANIM_NAMES_FILE)


def _set_anim_map(name: str, file: str, value: str) -> None:
    data = _anim_map(name)
    if value:
        data[file] = value
    else:
        data.pop(file, None)
    ANIM_USER.mkdir(parents=True, exist_ok=True)
    (ANIM_USER / name).write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def set_anim_name(file: str, name: str) -> None:
    _set_anim_map(ANIM_NAMES_FILE, file, re.sub(r"\s+", " ", name).strip()[:40])


def list_animations() -> list[dict]:
    found: dict[str, dict] = {}
    names, origins = anim_names(), _anim_map(ANIM_ORIGIN_FILE)
    for folder, source in ((ANIM_DEFAULT, "ec-tok"), (ANIM_BANK, "ec-tok"), (ANIM_USER, "tuya")):
        if folder.is_dir():
            for path in sorted(folder.iterdir()):
                if path.is_file() and path.suffix.lower() in ANIM_EXTS and "-parte-" not in path.name:
                    found[path.name] = {"file": path.name, "name": (names.get(path.name) if source == "tuya" else None) or anim_label(path.stem),
                                        "source": source, "video": path.suffix.lower() in VIDEO_EXTS,
                                        "scene": path.name in SCENES, "path": str(path),
                                        "from": origins.get(path.name, "") if source == "tuya" else ""}
    return sorted(found.values(), key=lambda a: _norm(a["name"]))


def _load_scenes() -> dict:
    """Escenas: un personaje con letrero (el texto lo pone EC-Tok) y partes que se mueven aparte."""
    scenes: dict = {}
    for folder in (ANIM_DEFAULT, ANIM_BANK):
        with contextlib.suppress(OSError, ValueError):
            data = json.loads((folder / "escenas.json").read_text(encoding="utf-8"))
            if isinstance(data, dict):
                scenes.update(data)
    return scenes


SCENES = _load_scenes()

# ---------------------------------------------------------------------------
# Banco completo de animaciones: se descarga aparte (un .zip en GitHub) para que el instalador siga ligero
# ---------------------------------------------------------------------------
# En GitHub cada banco es un release «banco-N» con un ectok-banco-N.zip; «Buscar actualización» busca el N más alto.
BANK_RELEASES = "https://api.github.com/repos/cesarmugica/EC-Tok/releases?per_page=40"
BANK = {"state": "idle", "percent": 0.0, "error": "", "latest": 0, "url": "", "size": 0, "checked": False, "checked_at": 0.0}


def bank_check() -> None:
    import urllib.request

    try:
        request = urllib.request.Request(BANK_RELEASES, headers={"User-Agent": f"EC-Tok/{APP_VERSION}", "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(request, timeout=20) as response:  # noqa: S310
            releases = json.loads(response.read())
        best = (0, "", 0)
        for rel in releases:
            tag = rel.get("tag_name") or ""
            if not tag.startswith("banco-") or rel.get("draft") or not tag[6:].isdigit():
                continue
            zipa = next((a for a in rel.get("assets", []) if a["name"].lower().endswith(".zip")), None)
            if zipa and int(tag[6:]) > best[0]:
                best = (int(tag[6:]), zipa["browser_download_url"], int(zipa.get("size") or 0))
        BANK.update(latest=best[0], url=best[1], size=best[2], checked=True, checked_at=time.time(), error="")
    except Exception as exc:  # noqa: BLE001
        BANK.update(checked=True, checked_at=time.time(), error="No se pudo buscar el banco (¿sin internet?).")
        log(f"Banco de animaciones (buscar): {exc}")


def bank_installed() -> int:
    with contextlib.suppress(OSError, ValueError):
        return int((ANIM_BANK / "version.txt").read_text(encoding="utf-8").strip())
    return 0


def bank_status() -> dict:
    count = sum(1 for p in ANIM_BANK.glob("*") if p.suffix.lower() in ANIM_EXTS) if ANIM_BANK.is_dir() else 0
    return {**BANK, "installed": bank_installed(), "count": count, "published": bool(BANK["url"]),
            "dismissed": int(CONFIG.get("bank_dismissed") or 0)}


def _bank_download() -> None:
    import urllib.request
    import zipfile

    global SCENES
    BANK.update(state="downloading", percent=0.0, error="")
    tmp = HOME / "banco-descarga.zip"
    try:
        HOME.mkdir(parents=True, exist_ok=True)
        if not BANK["url"]:
            bank_check()
        if not BANK["url"]:
            raise RuntimeError("todavía no hay banco publicado")
        version = BANK["latest"]
        request = urllib.request.Request(BANK["url"], headers={"User-Agent": f"EC-Tok/{APP_VERSION}"})
        with urllib.request.urlopen(request, timeout=60) as response, tmp.open("wb") as out:  # noqa: S310
            total = int(response.headers.get("Content-Length") or 0)
            got = 0
            while chunk := response.read(256 * 1024):
                out.write(chunk)
                got += len(chunk)
                BANK["percent"] = round(got * 100 / total, 1) if total else 0.0
        BANK.update(state="installing")
        new = HOME / "banco-nuevo"
        shutil.rmtree(new, ignore_errors=True)
        with zipfile.ZipFile(tmp) as zf:
            for info in zf.infolist():
                name = Path(info.filename).name  # sin carpetas (y sin «../»)
                if not name or info.is_dir() or (Path(name).suffix.lower() not in ANIM_EXTS and name not in ("escenas.json", "version.txt")):
                    continue
                new.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, (new / name).open("wb") as dst:
                    shutil.copyfileobj(src, dst)
        (new / "version.txt").write_text(str(version), encoding="utf-8")
        shutil.rmtree(ANIM_BANK, ignore_errors=True)
        new.replace(ANIM_BANK)
        SCENES = _load_scenes()
        bank_defaults()
        bank_custom_defaults()
        HOTKEYS.refresh()
        BANK.update(state="done", percent=100.0)
        log(f"Banco de animaciones {version} instalado")
    except Exception as exc:  # noqa: BLE001
        BANK.update(state="error", error="No se pudo descargar el banco (¿sin internet?)." if BANK["url"] else "")
        log(f"Banco de animaciones: {exc}")
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


def bank_defaults() -> None:
    """Con el banco instalado: una regla para cuando empieza una batalla y un botón rápido «⚔ Batalla» (una sola vez)."""
    duel = "Duel-Boy-Viking.webm"
    if CONFIG.get("battle_defaults") or not (ANIM_BANK / duel).is_file():
        return
    with CONFIG_LOCK:
        a = CONFIG["anims"]
        if not any(r.get("trigger") == "battle_start" for r in a["rules"]):
            a["rules"].append({"id": "battle", "on": not CONFIG.get("fresh_off"), "trigger": "battle_start", "gift": "", "min_diamonds": 1, "every": 1000,
                               "multiplier": 0, "file": duel, "seconds": 6, "size": 80, "name": False, "text": ""})
        if len(a["quick"]) < 12 and not any(q.get("file", "").startswith("Duel-") for q in a["quick"]):
            a["quick"].append({"id": "battle", "label": "⚔ Batalla", "file": duel, "key": "", "_auto": True})
            assign_keys(a)
        CONFIG["battle_defaults"] = True
    save_config(CONFIG)


BANK_CUSTOM_CHARS = {"c1": "Girl-Dey-Sign-Up.webm", "c2": "Boy-Mat-Jumping.webm", "c3": "Pet-Mon-Sign-Up.webm",
                     "c4": "Girl-Lau-Jumping.webm", "c5": "Pet-Cat-Jumping.webm"}


def bank_custom_defaults() -> None:
    """Con el banco instalado, los personalizados de fábrica usan personajes del banco (una sola vez; los que cambiaste se quedan)."""
    if CONFIG.get("custom_bank_defaults") or not all((ANIM_BANK / f).is_file() for f in BANK_CUSTOM_CHARS.values()):
        return
    with CONFIG_LOCK:
        for item in CONFIG["anims"].get("custom", []):
            new = BANK_CUSTOM_CHARS.get(item.get("id"))
            if new and item.get("file") in ("escena-chica.webp", "escena-chico.webp"):
                item["file"] = new
        CONFIG["custom_bank_defaults"] = True
    save_config(CONFIG)


def bank_remove() -> None:
    global SCENES
    shutil.rmtree(ANIM_BANK, ignore_errors=True)
    SCENES = _load_scenes()
    BANK.update(state="idle", percent=0.0, error="")

# Texto de fábrica del letrero, según lo que pasó (cada regla puede poner el suyo).
SIGN_DEFAULTS = {
    "gift": {"es": "¡Gracias por tu {gift}, {user}!", "en": "Thanks for the {gift}, {user}!", "pt": "Obrigado pelo {gift}, {user}!", "zh": "谢谢你的 {gift}，{user}！"},
    "follow": {"es": "¡Gracias por seguirme, {user}!", "en": "Thanks for following, {user}!", "pt": "Obrigado por me seguir, {user}!", "zh": "谢谢关注，{user}！"},
    "share": {"es": "¡Gracias por compartir, {user}!", "en": "Thanks for sharing, {user}!", "pt": "Obrigado por compartilhar, {user}!", "zh": "谢谢分享，{user}！"},
    "like": {"es": "¡Ya somos {likes} likes!", "en": "We hit {likes} likes!", "pt": "Já são {likes} curtidas!", "zh": "已经 {likes} 个赞了！"},
    "user_likes": {"es": "¡Gracias por tus {likes} likes, {user}!", "en": "Thanks for your {likes} likes, {user}!", "pt": "Obrigado pelas suas {likes} curtidas, {user}!", "zh": "谢谢你的 {likes} 个赞，{user}！"},
    "subscribe": {"es": "¡Gracias por suscribirte, {user}!", "en": "Thanks for subscribing, {user}!", "pt": "Obrigado por se inscrever, {user}!", "zh": "谢谢订阅，{user}！"},
    "superfan": {"es": "¡Gracias, súper fan {user}!", "en": "Thank you, super fan {user}!", "pt": "Obrigado, super fã {user}!", "zh": "谢谢你，超级粉丝 {user}！"},
    "envelope": {"es": "¡Gracias por el cofre, {user}!", "en": "Thanks for the treasure chest, {user}!", "pt": "Obrigado pelo baú, {user}!", "zh": "谢谢你的宝箱，{user}！"},
    "": {"es": "¡Gracias!", "en": "Thank you!", "pt": "Obrigado!", "zh": "谢谢！"},
}
GIFT_LABELS = {"community gift": {"es": "Regalo de la Comunidad", "pt": "Presente da Comunidade", "zh": "社区礼物"}}  # 5.2.1


def gift_label(name: str, lang: str | None = None) -> str:
    """El nombre del regalo como lo dice tu live (TikTok manda el nombre oficial en inglés)."""
    return GIFT_LABELS.get(_norm(name or ""), {}).get(lang or CONFIG["language"], name)


GIFT_NAMES_ES = {"heart me": "Quiéreme", "rose": "Rosa", "lion": "León", "universe": "Universo", "galaxy": "Galaxia",
                 "finger heart": "Corazón con los dedos", "ice cream cone": "Helado", "doughnut": "Dona", "perfume": "Perfume",
                 "money gun": "Pistola de dinero", "tiktok": "TikTok"}


def sign_text(template: str, ev: dict | None, show_name: bool = True) -> str:
    """El texto del letrero con los comodines llenos. {user} se deja para que el overlay lo resalte."""
    lang = CONFIG["language"]
    ev = ev or {}
    kind = ev.get("type", "")
    text = template.strip() or SIGN_DEFAULTS.get(kind if kind in SIGN_DEFAULTS else "", SIGN_DEFAULTS[""])[lang]
    gift = ev.get("gift") or {}
    gname = gift_label(gift.get("name", ""), lang)
    if lang == "es":
        gname = GIFT_NAMES_ES.get(_norm(gname), gname)
    likes = ev.get("milestone") or LIVE.stats.likes
    values = {"{gift}": gname, "{count}": str(gift.get("count") or ""), "{likes}": f"{likes:,}",
              "{diamonds}": str(gift.get("total") or "")}
    for key, value in values.items():
        text = text.replace(key, value)
    if not show_name or not (ev.get("user") or {}).get("name"):
        text = re.sub(r",?\s*\{user\}", "", text).replace("{user}", "")
    return text


def anim_path(name: str) -> Path | None:
    name = Path(name).name
    for folder in (ANIM_USER, ANIM_BANK, ANIM_DEFAULT):
        target = folder / name
        if target.is_file() and target.suffix.lower() in ANIM_EXTS:
            return target
    return None


def anim_event(file: str, seconds: float, size: int, label: str = "", manual: bool = False,
               who: dict | None = None, caption: str = "", sign: str = "") -> dict:
    scene = SCENES.get(file)
    if scene:  # en las escenas el nombre va en el letrero, no en la tarjeta de abajo
        return new_event("anim", file=file, video=False, seconds=seconds, size=size, label=label, manual=manual,
                         scene=scene, sign=sign, user=(who or {}).get("name", ""))
    return new_event("anim", file=file, video=file.lower().endswith(VIDEO_EXTS), seconds=seconds, size=size,
                     label=label, manual=manual, who=who, caption=caption)


def special_event(sp: dict, preview: bool = False) -> dict:
    sound = sp.get("sound") or ""
    return new_event("special", file=sp["file"], video=sp["file"].lower().endswith(VIDEO_EXTS), size=sp["size"],
                     volume=sp["volume"], seconds=sp["seconds"], label=sp["label"], preview=bool(preview),
                     mute=sound == "none", sound=sound if sound not in ("", "none") else "")


BRB_SEEN = {"t": 0.0}  # última vez que la fuente propia de «Ya regresamos» avisó que está abierta


def brb_own() -> bool:
    return BUS.count("overlay-brb") > 0 or time.time() - BRB_SEEN["t"] < 12


def brb_payload() -> dict:
    # own: hay una fuente ☕ «Ya regresamos» abierta en LIVE Studio/OBS; entonces ya no sale en la de animaciones
    return {**CONFIG["anims"]["brb"], **BRB, "own": brb_own()}


def _brb_watch() -> None:
    """Si la fuente de «Ya regresamos» aparece o desaparece, avisar a los overlays (para que no salga doble ni se pierda)."""
    last = None
    while True:
        time.sleep(2)
        now = brb_own()
        if now != last:
            if last is not None:
                BUS.emit(new_event("brb", brb=brb_payload()))
            last = now


threading.Thread(target=_brb_watch, daemon=True).start()


def set_brb(on: bool) -> None:
    BRB["on"] = bool(on)
    if on and SOON["on"]:
        set_soon(False)  # 5.3.0: «Ya regresamos» y «Ya casi iniciamos» nunca a la vez
    BUS.emit(new_event("brb", brb=brb_payload()))


# ---------- 🚀 «Ya casi iniciamos» (5.3.0) ----------
SOON_STYLES = ("digital", "neon", "flip", "ring", "minimal")
SOON = {"on": False, "ends": 0.0, "guests": [], "seen": set()}
SOON_SEEN = {"t": 0.0}


def soon_own() -> bool:
    return BUS.count("overlay-soon") > 0 or time.time() - SOON_SEEN["t"] < 12


def soon_payload() -> dict:
    """Lo que necesita la fuente: la configuración, cuándo llega a 0 y la sala de espera."""
    return {**CONFIG["anims"]["soon"], "on": SOON["on"], "ends": SOON["ends"], "now": time.time(), "own": soon_own(),
            "viewers_now": LIVE.stats.viewers, "guest_list": SOON["guests"][-40:]}


def set_soon(on: bool) -> None:
    o = CONFIG["anims"]["soon"]
    SOON["on"] = bool(on)
    if on:
        SOON["ends"] = time.time() + o["minutes"] * 60 + o["seconds"]
        SOON["guests"], SOON["seen"] = [], set()
        if BRB["on"]:
            BRB["on"] = False  # 5.3.0: nunca a la vez
            BUS.emit(new_event("brb", brb=brb_payload()))
    BUS.emit(new_event("soon", soon=soon_payload()))


def soon_guest(user: dict | None) -> None:
    """Alguien llegó (entró, dio like, comentó…): a la sala de espera, una sola vez."""
    if not SOON["on"] or not user or not CONFIG["anims"]["soon"].get("guests"):
        return
    key = user.get("id") or user.get("name")
    if not key or user.get("name") == "Alguien" or key in SOON["seen"]:
        return
    SOON["seen"].add(key)
    guest = {"name": user.get("name", ""), "avatar": user.get("avatar", "")}
    SOON["guests"].append(guest)
    del SOON["guests"][:-60]
    BUS.emit(new_event("soon_guest", guest=guest))


def _soon_watch() -> None:
    """Quitarla sola al llegar a 0 (si así se configuró) y avisar si su fuente aparece o desaparece."""
    last_own = None
    while True:
        time.sleep(1)
        o = CONFIG["anims"]["soon"]
        if SOON["on"] and o.get("auto_off") and time.time() > SOON["ends"] + 5:
            set_soon(False)
        own = soon_own()
        if own != last_own:
            if last_own is not None:
                BUS.emit(new_event("soon", soon=soon_payload()))
            last_own = own


threading.Thread(target=_soon_watch, daemon=True).start()


def fire_button(kind: str, item_id: str, preview: bool = False) -> str:
    """Lanzar un botón de acceso rápido (clic o Ctrl+Alt+tecla). Regresa el error, o "" si salió."""
    a = CONFIG["anims"]
    if kind == "brb":  # la tecla de «Ya regresamos» lo pone y lo quita
        set_brb(not BRB["on"])
        return ""
    if kind == "soon":  # 🚀 la tecla de «Ya casi iniciamos» la pone y la quita
        set_soon(not SOON["on"])
        return ""
    if kind == "fx":  # 👻 efecto de ambiente
        ev = fx_event(item_id, preview)
        if not ev:
            return "No encontré ese efecto."
        BUS.emit(ev)
        return ""
    if kind == "dance":  # 💃 live de baile
        err = dance_action(item_id)
        if err.startswith("ASK:"):  # con tecla: la pregunta sale en la ventana de EC-Tok
            BUS.emit(new_event("dance_ask", action=item_id, ask=err))
            return ""
        return err
    item = next((q for q in a.get(kind, []) if q.get("id") == item_id), None) if kind in ("custom", "quick", "special") else None
    if not item:
        return "No encontré ese botón."
    if kind == "special":
        if not anim_path(item.get("file") or ""):
            return "Esa animación especial no tiene archivo."
        BUS.emit(special_event(item, preview))
        return ""
    secs, size = a["quick_seconds"], a["quick_size"]
    if kind == "custom":
        text = (item.get("text") or "").strip()
        file = item.get("file") or ""
        if item.get("char") and file in SCENES and anim_path(file):  # el texto en el letrero del personaje
            ev = anim_event(file, secs, size, text, manual=True, sign=sign_text(text, {}, False))
        else:  # sin personaje: el texto sale como alerta
            if not text:
                return "Escribe el texto del botón."
            ev = new_event("custom", text=text, seconds=secs)
    else:
        file = item.get("file") or ""
        if not anim_path(file):
            return "Ese botón no tiene animación."
        ev = anim_event(file, secs, size, item.get("label", ""), manual=True)
    BUS.emit(ev | {"preview": bool(preview)})
    return ""


class Hotkeys:
    """Ctrl+Alt+tecla en cualquier ventana (Windows): lanza los botones de acceso rápido aunque estés en LIVE Studio."""
    MOD = 0x0002 | 0x0001 | 0x4000  # MOD_CONTROL | MOD_ALT | MOD_NOREPEAT
    WM_HOTKEY, WM_REFRESH = 0x0312, 0x8001

    def __init__(self) -> None:
        self.thread_id = 0
        self.ids: dict[int, tuple[str, str]] = {}
        self.problems: dict[str, str] = {}  # tecla -> «ocupada» o el carácter que escribe en este teclado
        self.active = False

    @staticmethod
    def vk(key: str) -> int:
        return 0x6F + int(key[1:]) if key.startswith("F") and len(key) > 1 else ord(key)

    def start(self) -> None:
        if IS_WINDOWS:
            threading.Thread(target=self._run, daemon=True, name="hotkeys").start()

    def refresh(self) -> None:
        if IS_WINDOWS and self.thread_id:
            import ctypes

            ctypes.windll.user32.PostThreadMessageW(self.thread_id, self.WM_REFRESH, 0, 0)  # type: ignore[attr-defined]

    def _typed_char(self, user32, vk: int) -> str:
        """Lo que escribe Ctrl+Alt+tecla en este teclado (AltGr = Ctrl+Alt: en algunos teclados Ctrl+Alt+2 es «@»)."""
        import ctypes

        from ctypes import wintypes

        user32.GetKeyboardLayout.restype = ctypes.c_void_p
        user32.GetKeyboardLayout.argtypes = [wintypes.DWORD]
        user32.ToUnicodeEx.restype = ctypes.c_int
        user32.ToUnicodeEx.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_ubyte), wintypes.LPWSTR,
                                       ctypes.c_int, wintypes.UINT, ctypes.c_void_p]
        state = (ctypes.c_ubyte * 256)()
        state[0x11] = state[0x12] = 0x80  # VK_CONTROL y VK_MENU presionadas
        buf = ctypes.create_unicode_buffer(8)
        try:
            hkl = user32.GetKeyboardLayout(0)
            n = user32.ToUnicodeEx(vk, user32.MapVirtualKeyW(vk, 0), state, buf, 8, 0x4, hkl)  # 0x4: no cambiar el estado del teclado
        except Exception:  # noqa: BLE001
            return ""
        return buf.value[:n].strip() if n > 0 else ""

    def _register(self, user32) -> None:
        for hid in list(self.ids):
            user32.UnregisterHotKey(None, hid)
        self.ids.clear()
        self.problems = {}
        a = CONFIG["anims"]
        hid = 1
        for kind in ("custom", "quick", "special", "brb", "soon"):
            for item in ([a[kind]] if kind in ("brb", "soon") else a.get(kind, [])):
                key = item.get("key") or ""
                if key not in HOTKEY_KEYS:
                    continue
                vk = self.vk(key)
                typed = self._typed_char(user32, vk) if not (key.startswith("F") and len(key) > 1) else ""
                if typed:  # registrarla te dejaría sin poder escribir ese carácter
                    self.problems[key] = typed
                    continue
                if user32.RegisterHotKey(None, hid, self.MOD, vk):
                    self.ids[hid] = (kind, item["id"])
                    hid += 1
                else:
                    self.problems[key] = "ocupada"
        if CONFIG["dance"]["on"]:  # 💃 live de baile: sus teclas solo cuando está prendido
            for action, key in CONFIG["dance"]["keys"].items():
                if key not in HOTKEY_KEYS:
                    continue
                vk = self.vk(key)
                typed = self._typed_char(user32, vk) if not (key.startswith("F") and len(key) > 1) else ""
                if typed:
                    self.problems[key] = typed
                    continue
                if user32.RegisterHotKey(None, hid, self.MOD, vk):
                    self.ids[hid] = ("dance", action)
                    hid += 1
                else:
                    self.problems[key] = "ocupada"
        for x in CONFIG["fx"]["items"]:  # 👻 efectos
            key = x.get("key") or ""
            if key not in HOTKEY_KEYS:
                continue
            vk = self.vk(key)
            typed = self._typed_char(user32, vk) if not (key.startswith("F") and len(key) > 1) else ""
            if typed:
                self.problems[key] = typed
                continue
            if user32.RegisterHotKey(None, hid, self.MOD, vk):
                self.ids[hid] = ("fx", x["id"])
                hid += 1
            else:
                self.problems[key] = "ocupada"
        self.active = True

    def _run(self) -> None:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
        user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        self.thread_id = ctypes.windll.kernel32.GetCurrentThreadId()  # type: ignore[attr-defined]
        try:
            self._register(user32)
            msg = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == self.WM_HOTKEY and msg.wParam in self.ids:
                    kind, item_id = self.ids[msg.wParam]
                    err = fire_button(kind, item_id)
                    if err:
                        log(f"Tecla rápida: {err}")
                elif msg.message == self.WM_REFRESH:
                    self._register(user32)
        except Exception as exc:  # noqa: BLE001
            log(f"Teclas rápidas: {exc}")
            self.active = False

    def status(self) -> dict:
        return {"global": self.active, "problems": self.problems}


HOTKEYS = Hotkeys()


def anim_caption(ev: dict) -> str:
    """Lo que va junto al nombre: «Heart Me ×5», etc."""
    if ev.get("type") == "gift":
        g = ev.get("gift") or {}
        count = g.get("count") or g.get("repeat") or 1
        return f"{g.get('name', '')}{f' ×{count}' if count and count > 1 else ''}"
    return ""


# Regalos que pueden llegar con su nombre en inglés o en español (según el idioma de TikTok).
GIFT_ALIASES = [
    {"heart me", "quiereme", "quiéreme"}, {"rose", "rosa"}, {"lion", "leon", "león"}, {"universe", "universo"},
    {"galaxy", "galaxia"}, {"finger heart", "corazon con los dedos", "corazón con los dedos", "corazon de dedos"},
    {"hand hearts", "corazones con las manos", "corazon con las manos"}, {"ice cream cone", "cono de helado", "helado"},
    {"doughnut", "dona", "donut"}, {"perfume"}, {"money gun", "pistola de dinero"}, {"corgi"},
    {"tiktok universe", "universo tiktok", "universo de tiktok"}, {"interstellar", "interestelar"},
]


def _norm(name: str) -> str:
    import unicodedata

    text = unicodedata.normalize("NFKD", name.strip().lower())
    return "".join(c for c in text if not unicodedata.combining(c))


def same_gift(a: str, b: str) -> bool:
    a, b = _norm(a), _norm(b)
    if a == b:
        return True
    return any(a in {_norm(x) for x in group} and b in {_norm(x) for x in group} for group in GIFT_ALIASES)


def anims_for(ev: dict) -> list[dict]:
    """Qué animación toca con este evento (la regla más específica gana)."""
    rules = [r for r in CONFIG["anims"]["rules"] if r["on"] and r["file"]]
    kind, chosen = ev.get("type"), []
    if kind == "gift":
        gift = ev["gift"]
        exact = [r for r in rules if r["trigger"] == "gift" and r["gift"] and same_gift(r["gift"], gift["name"])]
        by_min = sorted([r for r in rules if r["trigger"] == "min_diamonds" and gift["total"] >= r["min_diamonds"]],
                        key=lambda r: r["min_diamonds"], reverse=True)
        anyg = [r for r in rules if r["trigger"] == "any_gift"]
        comm = [r for r in rules if r["trigger"] == "community" and same_gift(COMMUNITY_GIFT, gift["name"])]
        chosen = (exact or comm or by_min or anyg)[:1]
    elif kind in ("follow", "share", "subscribe", "superfan", "envelope"):
        chosen = [r for r in rules if r["trigger"] == kind][:1]
    elif kind == "battle":
        chosen = [r for r in rules if r["trigger"] == "battle_" + ev.get("phase", "start")][:1]
    elif kind == "booster":
        mult = ev.get("multiplier") or 0
        exact = [r for r in rules if r["trigger"] == "booster" and r["multiplier"] == mult and mult]
        chosen = (exact or [r for r in rules if r["trigger"] == "booster" and not r["multiplier"]])[:1]
    elif kind == "like":
        likes = LIVE.stats.likes
        for r in rules:
            if r["trigger"] == "likes":
                mark = likes // r["every"] * r["every"]
                if r["id"] not in LIKE_MARKS:
                    LIKE_MARKS[r["id"]] = mark  # empezar a contar desde donde va el live
                elif mark > LIKE_MARKS[r["id"]]:
                    LIKE_MARKS[r["id"]] = mark
                    chosen.append(r)
        # Likes de cada persona: «¡Gracias por tus 1000 likes!», luego 2000, 3000…
        user = ev.get("user") or {}
        key = user.get("id") or user.get("name")
        liker = LIVE.stats.likers.get(key) if key else None
        if liker:
            out = []
            for r in rules:
                if r["trigger"] == "user_likes":
                    mark = liker["likes"] // r["every"] * r["every"]
                    seen = USER_LIKE_MARKS.get((r["id"], key), 0)
                    if seen > mark:  # se reinició la cuenta (nuevo live o «empezar de cero»)
                        seen = 0
                    if mark > seen and mark > 0:
                        USER_LIKE_MARKS[(r["id"], key)] = mark
                        out.append((r, {**ev, "type": "user_likes", "milestone": mark}))
            extra = [anim_event(r["file"], r["seconds"], r["size"], manual=False,
                                who={"name": user.get("name", ""), "avatar": user.get("avatar", "")} if r.get("name") else None,
                                caption=f"❤️ {e['milestone']:,} likes" if r.get("name") else "",
                                sign=sign_text(r.get("text", ""), e, bool(r.get("name"))) if r["file"] in SCENES else "")
                     for r, e in out]
            if extra:
                return [anim_event(r["file"], r["seconds"], r["size"], manual=False) for r in chosen] + extra
    user = ev.get("user") or {}
    who = {"name": user.get("name", ""), "avatar": user.get("avatar", "")} if user.get("name") else None
    return [anim_event(r["file"], r["seconds"], r["size"], manual=False,
                       who=who if r.get("name") else None, caption=anim_caption(ev) if r.get("name") else "",
                       sign=sign_text(r.get("text", ""), ev, bool(r.get("name"))) if r["file"] in SCENES else "")
            for r in chosen]


def _handle(text: str) -> str:
    return _norm(str(text or "")).lstrip("@").strip()


def mvp_rule(ev: dict) -> dict | None:
    """👑 La regla de Donadores y MVPs de quien mandó el regalo (el regalo exacto gana; luego la de más 💎 que cumpla)."""
    if ev.get("type") != "gift":
        return None
    user, gift = ev.get("user") or {}, ev.get("gift") or {}
    ids = {_handle(user.get("id"))} - {""} or {_handle(user.get("name"))} - {""}
    rules = [r for r in CONFIG["anims"].get("mvp", []) if r.get("file") and _handle(r.get("user")) in ids and anim_path(r["file"])]
    exact = [r for r in rules if r["trigger"] == "gift" and r["gift"] and same_gift(r["gift"], gift.get("name", ""))]
    by_min = sorted([r for r in rules if r["trigger"] == "min_diamonds" and gift.get("total", 0) >= r["min_diamonds"]],
                    key=lambda r: r["min_diamonds"], reverse=True)
    return (exact or by_min or [None])[0]


def mvp_event(rule: dict, ev: dict) -> dict:
    """La animación del donador: en su propia fuente (w=mvp), del tamaño de la fuente y, si es video, con su sonido."""
    file = rule["file"]
    user = ev.get("user") or {}
    sign = sign_text("", ev, True) if file in SCENES else ""
    seconds = 6.0 if file in SCENES or not file.lower().endswith(VIDEO_EXTS) else 1.0  # los videos se ven completos una vez
    return anim_event(file, seconds, 100, manual=False, sign=sign, who={"name": user.get("name", ""), "avatar": ""}) | {
        "mvp": True, "who": None, "caption": ""}


def alert_anims(ev: dict) -> list[dict]:
    """Alertas con «🎬 Animación» marcada: la animación elegida sale con el texto de la alerta en el letrero."""
    kind = ev.get("type")
    alerts = CONFIG["alerts"]
    conf, data = None, ev
    if kind == "gift" and ev.get("special"):
        conf = alerts["gift_special"]  # ⭐ su alerta propia (en vez de la general)
    elif kind == "gift" and (ev.get("gift") or {}).get("total", 0) >= alerts["gift"].get("min_diamonds", 1):
        conf = alerts["gift"]
    elif kind in ("follow", "share"):
        conf = alerts[kind]
    elif kind == "like":
        a = alerts["like"]
        if a.get("on") and a.get("anim") and a.get("every"):
            likes = LIVE.stats.likes
            mark = likes // a["every"] * a["every"]
            if ALERT_LIKE_MARK["value"] is None or mark < ALERT_LIKE_MARK["value"]:
                ALERT_LIKE_MARK["value"] = mark  # empezar a contar desde donde va el live
            elif mark > ALERT_LIKE_MARK["value"]:
                ALERT_LIKE_MARK["value"] = mark
                conf, data = a, {"type": "like", "milestone": mark}
    if not conf or not conf.get("on") or not conf.get("anim") or not conf.get("anim_file") or not anim_path(conf["anim_file"]):
        return []
    file = conf["anim_file"]
    user = data.get("user") or {}
    who = {"name": user.get("name", ""), "avatar": user.get("avatar", "")} if user.get("name") else None
    text = sign_text(conf.get("text", ""), data, True)
    if file in SCENES:
        return [anim_event(file, conf.get("seconds", 5), conf.get("anim_size", 70), who=who, sign=text)]
    caption = re.sub(r",?\s*\{user\}", "", text)  # el nombre ya sale arriba: «¡Gracias por tu X, {user}!» → «¡Gracias por tu X!»
    caption = re.sub(r"\s+([!?.,;:])", r"\1", caption).strip()
    return [anim_event(file, conf.get("seconds", 5), conf.get("anim_size", 70), who=who, caption=caption)]


def _is_special(event: dict) -> bool:
    sp = CONFIG["alerts"].get("gift_special") or {}
    return bool(event.get("type") == "gift" and sp.get("on") and sp.get("gift") and same_gift((event.get("gift") or {}).get("name", ""), sp["gift"]))


def live_emit(event: dict) -> None:
    kind = event.get("type")
    if kind == "join":  # 5.3.0: solo para la sala de espera de «Ya casi iniciamos»
        soon_guest(event.get("user"))
        return
    if kind == "viewers":
        if SOON["on"]:
            BUS.emit(new_event("soon_viewers", count=event.get("count", 0)))
        return
    if kind in ("gift", "follow", "share", "like", "comment") and SOON["on"]:
        soon_guest(event.get("user"))
    if event.get("type") == "gift" and isinstance(event.get("gift"), dict):
        event["gift"]["label"] = gift_label(event["gift"].get("name", ""))  # 🤝 «Community Gift» → «Regalo de la Comunidad»
    if _is_special(event):
        event["special"] = True  # ⭐ el overlay le pone su alerta propia
    if kind == "comment":
        with contextlib.suppress(Exception):
            song_from_comment(event)  # 🎵 «! * Canción - Cantante»
    BUS.emit(event)
    if kind in ("like", "gift"):
        with contextlib.suppress(Exception):
            gm_count(event)  # 🎮 juego 1 vs 1
    if event.get("type") == "gift":
        with contextlib.suppress(Exception):
            dance_gift(event)  # 💃 live de baile: el regalo de activación de cada bailarina
    if event.get("type") in ("gift", "follow", "share", "like", "subscribe", "superfan", "envelope", "battle", "booster"):
        mvp = mvp_rule(event)  # 👑 si es de un donador con su animación, sale la suya (en su fuente) en lugar de la automática
        for anim in ([mvp_event(mvp, event)] if mvp else anims_for(event)) + alert_anims(event):
            if event.get("sim"):
                anim["sim"] = True  # de la simulación: al detenerla se quitan las que estén esperando turno
            BUS.emit(anim)
        with contextlib.suppress(Exception):
            goals_check(bool(event.get("sim")))


# ---------- 🎮 Juego 1 vs 1 «¿Quién gana?» (6.2.0) ----------
# Todo propio (GAME, gm_*, fuente w=game, carpeta «juego»): no comparte nada con el live de baile.
GAME_METRICS = ("likes", "coins")
GAME_EFFECTS = ("thunder", "fire", "energy", "shake", "flash", "none")
GAME_COUNTDOWN = 10  # 10, 9… 1, ¡YA!
GAME_AUTO_HIDE = (0, 10, 20, 30, 60)
GAME_DIR = HOME / "juego"
GAME_LOCK = threading.RLock()
GAME = {"phase": "idle", "a": 0, "b": 0, "go": 0.0, "end": 0.0, "left": 0.0, "winner": "", "at": 0.0,
        "avatar": {}, "nick": {}, "photo": {}, "fetching": set(), "failed": {}}
GAME_EMIT = {"timer": None}


def gm_side(user: dict) -> str:
    """¿Este usuario es el de la izquierda (a) o el de la derecha (b)?"""
    g = CONFIG["game"]
    ids = {_handle(user.get("id"))} - {""}
    for k in ("a", "b"):
        if g[k] and _handle(g[k]) in ids:
            return k
    return ""


def gm_count(event: dict) -> None:
    """Suma al jugador lo que mande mientras corre el juego (solo desde el ¡YA!)."""
    g = CONFIG["game"]
    if not g.get("on") or GAME["phase"] != "run" or time.time() < GAME["go"]:
        return
    kind = event.get("type")
    if (g["metric"] == "likes" and kind != "like") or (g["metric"] == "coins" and kind != "gift"):
        return
    user = event.get("user") or {}
    side = gm_side(user)
    if not side:
        return
    if kind == "like":
        add = int(event.get("count") or 1)
    else:
        gift = event.get("gift") or {}
        if g["gift"] and not same_gift(g["gift"], gift.get("name", "")):
            return  # «Solo:» un regalo en específico
        add = int(gift.get("total") or 0)
    if add <= 0:
        return
    with GAME_LOCK:
        GAME[side] += add
        if user.get("avatar"):
            GAME["avatar"][side] = user["avatar"]
        if user.get("name") and _handle(user["name"]) != _handle(g[side]):
            GAME["nick"].setdefault(g[side].lower(), user["name"])
        if g["mode"] == "goal" and GAME[side] >= g["goal"]:
            gm_finish_locked()
    gm_emit()


GAME_WIN_FX = ("Guerrero-Campeon.webm", "FX-Fireworks.webm", "fuegos-artificiales.webp")  # la de fábrica: la primera que exista
GAME_WIN_TEXT = {"es": "¡CAMPEÓN!", "en": "CHAMPION!", "pt": "CAMPEÃO!", "zh": "冠军！"}


def gm_win_event(winner: dict, test: bool = False) -> dict | None:
    """🏆 la animación del ganador (su propia fuente, a pantalla completa, con su sonido)."""
    g = CONFIG["game"]
    file = g.get("win_file") or ""
    if not file or not anim_path(file):
        file = next((f for f in GAME_WIN_FX if anim_path(f)), "")
    if not file:
        return None
    return new_event("game_win", file=file, video=file.lower().endswith(VIDEO_EXTS), scene=SCENES.get(file),
                     text=g.get("win_text") or GAME_WIN_TEXT.get(CONFIG["language"], GAME_WIN_TEXT["es"]),
                     name=winner.get("name", ""), photo=winner.get("photo", ""), color=winner.get("color", ""), test=test)


def gm_finish_locked() -> None:
    if GAME["phase"] == "run":  # el reloj se queda congelado en lo que faltaba (por meta o «terminar ya»; por tiempo queda en 0:00)
        GAME["left"] = max(0.0, GAME["end"] - max(time.time(), GAME["go"])) if time.time() >= GAME["go"] else float(CONFIG["game"]["secs"])
    a, b = GAME["a"], GAME["b"]
    GAME["winner"] = "a" if a > b else "b" if b > a else "tie"
    GAME["phase"], GAME["at"] = "done", time.time()
    GAME["win_pending"] = GAME["winner"] != "tie" and bool(CONFIG["game"].get("win_on", True))  # 🏆 (se avisa al emitir)


def gm_photo_url(user: str) -> str:
    name = GAME["photo"].get(user.lower(), "")
    path = GAME_DIR / name if name else None
    if path and path.is_file():
        return f"/juego/foto/{_q(name)}?v={int(path.stat().st_mtime)}"
    return ""


def gm_fetch_photo(user: str) -> None:
    """La foto de perfil (y el nombre) del jugador, de su página pública de TikTok. Se guarda en la carpeta «juego»."""
    import urllib.request

    key = user.lower()
    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    try:
        req = urllib.request.Request(f"https://www.tiktok.com/@{user}", headers={"User-Agent": ua, "Accept-Language": "es-MX,es;q=0.9,en;q=0.8"})
        with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310
            page = resp.read(3_000_000).decode("utf-8", "replace")
        m = re.search(r'"avatarLarger":"([^"]+)"', page) or re.search(r'"avatarMedium":"([^"]+)"', page) or re.search(r'"avatarThumb":"([^"]+)"', page)
        if not m:
            raise ValueError("sin foto")
        nick = re.search(r'"uniqueId":"' + re.escape(user) + r'","nickname":"([^"]*)"', page, re.I)
        req = urllib.request.Request(json.loads(f'"{m.group(1)}"'), headers={"User-Agent": ua, "Referer": "https://www.tiktok.com/"})
        with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310
            data = resp.read(8_000_000)
        ext = ".png" if data[:4] == b"\x89PNG" else ".webp" if data[8:12] == b"WEBP" else ".gif" if data[:3] == b"GIF" else ".jpg"
        GAME_DIR.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^\w.-]", "_", key)[:40]
        for old in GAME_DIR.glob(f"gm-{safe}.*"):
            with contextlib.suppress(OSError):
                old.unlink()
        target = GAME_DIR / f"gm-{safe}{ext}"
        target.write_bytes(data)
        with GAME_LOCK:
            GAME["photo"][key] = target.name
            if nick:
                with contextlib.suppress(ValueError):
                    GAME["nick"][key] = json.loads(f'"{nick.group(1)}"')[:30]
        log(f"Juego: foto de @{user} lista")
    except Exception as exc:  # noqa: BLE001
        GAME["failed"][key] = time.time()  # no volver a intentar en un rato
        log(f"Juego: no se pudo traer la foto de @{user} ({exc})")
    finally:
        GAME["fetching"].discard(key)
    gm_emit()


def gm_photos() -> None:
    """Traer (una sola vez) la foto de los dos jugadores. Se pide al ▶ Comenzar: llega durante la cuenta de 10."""
    for k in ("a", "b"):
        user = CONFIG["game"][k]
        key = user.lower()
        if not re.fullmatch(r"[\w.]{2,30}", user) or key in GAME["fetching"] or time.time() - GAME["failed"].get(key, 0) < 300:
            continue
        if not GAME["photo"].get(key):
            old = next(iter(sorted(GAME_DIR.glob(f"gm-{re.sub(r'[^\w.-]', '_', key)[:40]}.*"))), None) if GAME_DIR.is_dir() else None
            if old:
                GAME["photo"][key] = old.name  # ya la teníamos de otra vez
                continue
            GAME["fetching"].add(key)
            threading.Thread(target=gm_fetch_photo, args=(user,), daemon=True).start()


def game_payload() -> dict:
    g = CONFIG["game"]
    with GAME_LOCK:
        st = {k: GAME[k] for k in ("phase", "a", "b", "winner")}
        go, end, left, at = GAME["go"], GAME["end"], GAME["left"], GAME["at"]
        av, nick = dict(GAME["avatar"]), dict(GAME["nick"])
    players = {}
    for k in ("a", "b"):
        user = g[k]
        players[k] = {"user": user, "name": nick.get(user.lower()) or (("@" + user) if user else ""), "color": g[k + "_color"],
                      "photo": gm_photo_url(user) or av.get(k, ""), "points": st[k]}
    return {"on": bool(g["on"]), "phase": st["phase"], "winner": st["winner"], "players": players, "metric": g["metric"], "gift": g["gift"],
            "gift_url": _gift_url(g["gift"]) if g["metric"] == "coins" and g["gift"] else "", "mode": g["mode"], "secs": g["secs"],
            "goal": g["goal"], "effect": g["effect"], "show_title": g.get("show_title", True), "title": g.get("title", ""), "auto_hide": g.get("auto_hide", 0), "bar_style": g["bar_style"], "style": g["style"], "countdown": GAME_COUNTDOWN,
            "go_ms": int(go * 1000), "end_ms": int(end * 1000), "left": left, "at_ms": int(at * 1000), "now_ms": int(time.time() * 1000)}


def gm_emit() -> None:
    """Avisar a la fuente y a las ventanas (a lo mucho ~6 veces por segundo, aunque lleguen muchos likes)."""
    if GAME_EMIT["timer"]:
        return

    def go() -> None:
        GAME_EMIT["timer"] = None
        pay = game_payload()
        BUS.emit(new_event("game", game=pay))
        if GAME.pop("win_pending", False) and pay["phase"] == "done" and pay["winner"] in ("a", "b"):
            ev = gm_win_event(pay["players"][pay["winner"]])
            if ev:
                BUS.emit(ev)
    GAME_EMIT["timer"] = threading.Timer(0.15, go)
    GAME_EMIT["timer"].daemon = True
    GAME_EMIT["timer"].start()


def gm_action(act: str) -> str:
    """▶ comenzar · ⏸ pausar / seguir · ⏹ terminar ya · ↺ quitar. Regresa un error (o "")."""
    g = CONFIG["game"]
    now = time.time()
    with GAME_LOCK:
        if act == "start":
            if not g["a"] or not g["b"]:
                return "Escribe el @usuario de los dos jugadores."
            if _handle(g["a"]) == _handle(g["b"]):
                return "Los dos jugadores tienen el mismo @usuario."
            GAME.update(phase="run", a=0, b=0, winner="", at=0.0, left=0.0, avatar={})
            GAME["go"] = now + GAME_COUNTDOWN
            GAME["end"] = GAME["go"] + g["secs"]
        elif act == "pause":
            if GAME["phase"] == "run" and now >= GAME["go"]:
                GAME["phase"], GAME["left"] = "paused", max(0.0, GAME["end"] - now)
            elif GAME["phase"] == "paused":
                GAME["phase"], GAME["end"] = "run", now + GAME["left"]
        elif act == "finish":
            if GAME["phase"] in ("run", "paused"):
                gm_finish_locked()
        elif act == "reset":
            GAME.update(phase="idle", a=0, b=0, winner="", at=0.0, left=0.0)
    if act == "start":
        gm_photos()
    gm_emit()
    return ""


def _gm_clock() -> None:
    while True:
        time.sleep(0.25)
        with contextlib.suppress(Exception):
            if GAME["phase"] == "run" and time.time() >= GAME["end"]:
                with GAME_LOCK:
                    if GAME["phase"] == "run" and time.time() >= GAME["end"]:
                        gm_finish_locked()
                        GAME["left"] = 0.0
                gm_emit()
            hide = CONFIG["game"].get("auto_hide") or 0
            if GAME["phase"] == "done" and hide and time.time() >= GAME["at"] + hide:  # ya se vio quién ganó: quitar la barra
                with GAME_LOCK:
                    if GAME["phase"] == "done" and time.time() >= GAME["at"] + hide:
                        GAME.update(phase="idle", a=0, b=0, winner="", at=0.0, left=0.0)
                gm_emit()


threading.Thread(target=_gm_clock, daemon=True).start()


# ---------- 🎵 canciones pedidas (5.7.0) ----------
SONG_FONTS = ("system", "rounded", "impact", "serif", "mono", "comic", "script")
SONGS_FILE = HOME / "canciones-pedidas.json"
SONGS: list = []
with contextlib.suppress(OSError, ValueError):
    SONGS[:] = [x for x in json.loads(SONGS_FILE.read_text(encoding="utf-8")) if isinstance(x, dict) and x.get("song")][:50]


def songs_save() -> None:
    with contextlib.suppress(OSError):
        SONGS_FILE.write_text(json.dumps(SONGS, ensure_ascii=False), encoding="utf-8")


def songs_emit(note: str = "") -> None:
    BUS.emit(new_event("songs", songs=SONGS, note=note, karaoke=bool(CONFIG["songs"].get("karaoke"))))


def song_parse(text: str) -> tuple[str, str] | None:
    """«⭐ * Canción - Cantante» (con o sin espacios) → (canción, cantante). El cantante es opcional.
    Los emojis a veces llegan con o sin su «variante» (⭐ / ⭐️) o con otro tono de piel: eso se ignora al comparar."""
    clean = lambda x: re.sub(r"[\ufe0e\ufe0f\U0001F3FB-\U0001F3FF]", "", x or "")
    pre = clean(CONFIG["songs"].get("prefix") or "⭐")
    m = re.match(rf"^\s*{re.escape(pre)}\s*\*\s*(.+)$", clean(text), re.S)
    if not m:
        return None
    return song_split(m.group(1))


def song_split(body: str) -> tuple[str, str] | None:
    """«Canción - Cantante» → (canción, cantante); el cantante es opcional."""
    body = re.sub(r"\s+", " ", body or "").strip()
    parts = re.split(r"\s+[-–—]\s+", body, maxsplit=1)
    if len(parts) == 1 and "-" in body:
        parts = body.rsplit("-", 1)
    song = parts[0].strip(" -–—")[:80]
    artist = parts[1].strip(" -–—")[:60] if len(parts) > 1 else ""
    return (song, artist) if song else None


def song_add(song: str, artist: str, user: dict | None, by_host: bool = False) -> str:
    """Agrega a la lista. Regresa "" si entró, o el motivo por el que no."""
    o = CONFIG["songs"]
    name = (user or {}).get("name", "") or ""
    key = (user or {}).get("id") or name
    if len(SONGS) >= o["max"]:
        return "full"
    same = (song.lower(), artist.lower())
    if any((x["song"].lower(), x.get("artist", "").lower()) == same for x in SONGS):
        return "dup"
    if o.get("one_per_user") and not by_host and key and any(x.get("key") == key for x in SONGS):
        return "user"
    SONGS.append({"id": uuid.uuid4().hex[:8], "song": song, "artist": artist, "user": name, "avatar": (user or {}).get("avatar", ""),
                  "key": key, "t": time.time()})
    songs_save()
    songs_emit()
    return ""


def song_from_comment(event: dict) -> None:
    if not CONFIG["songs"].get("on"):
        return
    got = song_parse(event.get("text", ""))
    if not got:
        return
    why = song_add(*got, event.get("user"))
    if why:  # avisar en la ventana por qué no entró (la lista llena, ya estaba, ya pidió una)
        songs_emit(f"{why}|{(event.get('user') or {}).get('name', '')}|{got[0]}")


GOAL_FX = "FX-Fireworks.webm"           # 🎆 la animación de fábrica al llenar una meta (del banco)
GOAL_FX_FALLBACK = "fuegos-artificiales.webp"  # si todavía no se descarga el banco
GOAL_DONE: set = set()


def goal_value(g: dict) -> int:
    """Cuánto lleva una meta (7.1.0: la de un regalo específico cuenta ese regalo, con sus otros nombres)."""
    st = LIVE.stats
    if g["kind"] == "gift":
        with st.lock:
            return sum(n for name, n in st.gift_count.items() if g.get("gift") and same_gift(name, g["gift"]))
    return int(getattr(st, g["kind"], 0) or 0)


def goal_gift_names(name: str) -> list[str]:
    """Los nombres de un regalo en otros idiomas (Heart Me = Corazón…), ya normalizados, para que el overlay los sume."""
    if not name:
        return []
    n = _norm(name)
    for group in GIFT_ALIASES:
        if n in {_norm(x) for x in group}:
            return sorted({_norm(x) for x in group})
    return [n]


def goals_check(sim: bool = False) -> None:
    """5.5.0: cuando una meta se llena (la primera vez), festejo: confeti en la barra y su animación. Si luego la
    subes o empiezas de cero, puede volver a festejarse."""
    for g in CONFIG["goals"]:
        if not g.get("on"):
            continue
        value = goal_value(g)
        if value < g["target"]:
            GOAL_DONE.discard(g["id"])
            continue
        if g["id"] in GOAL_DONE:
            continue
        GOAL_DONE.add(g["id"])
        BUS.emit(new_event("goal_reached", id=g["id"], title=g["title"]))
        if g.get("anim", True):
            file = g.get("anim_file") or GOAL_FX
            if not anim_path(file):
                file = GOAL_FX if anim_path(GOAL_FX) else GOAL_FX_FALLBACK
            if anim_path(file):
                ev = anim_event(file, 7, 90, caption="") | {"goalfx": True}  # 6.7.0: en su propia fuente (🎉 Animación de Metas)
                if sim:
                    ev["sim"] = True
                BUS.emit(ev)


LIVE = Live(emit=live_emit, log=log)

# 🗣 voz generada en la PC (para sacarla por la salida de audio elegida)
import ectok_tts  # noqa: E402

VOICE = ectok_tts.WinVoice(HOME / "voz", log)
with contextlib.suppress(OSError):
    for _w in (HOME / "voz").glob("*.wav"):  # lo que haya quedado de la vez pasada
        _w.unlink()
import ectok_live  # noqa: E402


# ---------------------------------------------------------------------------
# 🧪 Entorno de prueba: simular un live lleno (likes, follows, regalos…) para ver cómo se porta todo
# ---------------------------------------------------------------------------
SIM_KINDS = ("like", "follow", "share", "comment", "gift")
SIM_LIKER = {"id": "sim_likes", "name": "Fan de prueba", "avatar": ""}


class Simulator:
    """Manda eventos de prueba en su propio hilo, cada N segundos, por el mismo camino que los del live real
    (reglas, alertas, sonidos, metas y top). Al terminar puede dejar los números del live como estaban."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.dance: dict | None = None
        self.running = False
        self.items: list[dict] = []
        self.until = 0.0
        self.started = 0.0
        self.sent: dict[str, int] = {}
        self.snapshot: dict | None = None
        self.gen = 0

    @staticmethod
    def clean(raw) -> list[dict]:
        items = []
        for x in (raw or [])[:20]:
            if not isinstance(x, dict) or x.get("kind") not in SIM_KINDS:
                continue
            items.append({"kind": x["kind"], "count": int(_num(x.get("count"), 1, 1, 5000)),
                          "every": float(_num(x.get("every"), 10, 0.5, 3600)), "gift": _text(x.get("gift"), "", 60).strip(),
                          "min": int(_num(x.get("min"), 0, 0, 1_000_000))})
        return items

    def _snap(self) -> dict:
        st = LIVE.stats
        with st.lock:
            return copy.deepcopy({k: getattr(st, k) for k in ("started", "likes", "diamonds", "follows", "shares", "gifts",
                                                               "comments", "donors", "likers", "gift_names")})

    def start(self, items: list[dict], minutes: float, dance: dict | None = None) -> None:
        with self.lock:
            if not self.running:
                self.snapshot = self._snap()  # cómo estaban los números antes de la prueba
            self.dance = dance
            self.gen += 1
            self.items, self.running = items, True
            self.started = time.time()
            self.until = self.started + minutes * 60
            self.sent = {}
            gen = self.gen
        threading.Thread(target=self._run, args=(gen,), daemon=True).start()
        log(f"Entorno de prueba: simulación por {minutes:g} min ({len(items)} tipos de evento)")

    def stop(self, restore: bool, finish: bool = True) -> None:
        """finish=False: solo parar (se guarda la foto de los números para preguntar después si se regresan)."""
        with self.lock:
            was = self.running
            self.running = False
            self.gen += 1
        if was:  # que los overlays y la ventana suelten lo que quedó en fila de la simulación
            BUS.emit(new_event("sim_stop"))
        dance_sim_end(restore if finish else None)
        with self.lock:
            if not finish:
                return
            snap, self.snapshot = self.snapshot, None
        if restore and snap:
            st = LIVE.stats
            with st.lock:
                for k, v in snap.items():
                    setattr(st, k, v)
            USER_LIKE_MARKS.clear()
            LIKE_MARKS.clear()
            ALERT_LIKE_MARK["value"] = None
            BUS.emit(new_event("stats_reset"))  # los overlays de metas y top vuelven a leer los números

    def public(self) -> dict:
        with self.lock:
            return {"dance": {"dancers": int((self.dance or {}).get("dancers") or 0)} if self.dance else None, "running": self.running, "left": max(0, round(self.until - time.time())) if self.running else 0,
                    "sent": dict(self.sent), "changed": self.snapshot is not None}

    def _event(self, item: dict) -> list[dict]:
        kind, n = item["kind"], item["count"]
        if kind == "like":  # de un solo usuario: así también cuentan las reglas «cada N likes de una persona»
            return [new_event("like", user=dict(SIM_LIKER), count=n, total_likes=0, test=True, sim=True)]
        out = []
        for _ in range(min(n, 200)):
            if kind == "gift":
                ev = test_event("gift", item["gift"])
                gift = ev["gift"]
                if item["gift"] and gift["name"].lower() != item["gift"].lower():  # un regalo que no está en la lista de prueba
                    gift.update(name=item["gift"], diamonds=max(1, item["min"]), count=1)
                elif not item["gift"] and item["min"]:  # «un regalo de N 💎 o más»
                    known = sorted((g for g in ectok_live.TEST_GIFTS if g[1] >= item["min"]), key=lambda g: g[1])
                    name, each = known[0] if known else (f"Regalo {item['min']} 💎", item["min"])
                    gift.update(name=name, diamonds=each, count=1)
                gift["total"] = gift["diamonds"] * gift["count"]
            else:
                ev = test_event(kind)
            ev["sim"] = True
            out.append(ev)
        return out

    def _run(self, gen: int) -> None:
        due = [time.time() + 0.3 + i * 0.15 for i in range(len(self.items))]
        script = DanceScript(self.dance) if getattr(self, "dance", None) else None
        join_at, joined = time.time() + 1, 0  # 🚀 con «Ya casi iniciamos» puesto: gente que va llegando y espectadores
        while True:
            with self.lock:
                if gen != self.gen or not self.running:
                    return
                if time.time() >= self.until:
                    self.running = False
                    log("Entorno de prueba: terminó el tiempo de la simulación")
                    BUS.emit(new_event("sim_stop"))
                    BUS.emit(new_event("sim", running=False))
                    if script:
                        threading.Thread(target=dance_sim_end, args=(None,), daemon=True).start()
                    return
                items = list(self.items)
            now = time.time()
            for i, item in enumerate(items):
                if now >= due[i]:
                    due[i] = now + item["every"]
                    for ev in self._event(item):
                        LIVE.push(ev)
                    with self.lock:
                        self.sent[item["kind"]] = self.sent.get(item["kind"], 0) + item["count"]
            if SOON["on"] and now >= join_at:
                join_at, joined = now + random.uniform(1.2, 3.0), joined + 1
                name = f"{random.choice(ectok_live.TEST_USERS)} {joined}"
                LIVE.push(new_event("join", user={"id": f"sim{joined}", "name": name, "avatar": ""}, sim=True))
                LIVE.stats.viewers = joined + random.randint(0, 3)
                LIVE.push(new_event("viewers", count=LIVE.stats.viewers, sim=True))
            if script:
                n = script.step()
                if n:
                    with self.lock:
                        self.sent["dance"] = self.sent.get("dance", 0) + n
            time.sleep(0.1)


SIM = Simulator()


def dance_sim_begin(opts: dict) -> None:
    """Empieza la prueba del live de baile: foto de cómo estaba todo (para dejarlo igual al terminar)."""
    with DANCE_LOCK:
        if not DANCE_SIM["active"]:
            DANCE_SIM["snap"] = json.loads(json.dumps(DANCE))
        n = opts.get("dancers", 0)
        if n:  # bailarinas de prueba: no tocan las tuyas
            base = dance_default()["dancers"]
            DANCE_SIM["dancers"] = [{**base[i], "user": "", "label": SIM_DANCER_NAMES[i], "gift": SIM_DANCER_GIFTS[i], "on": True,
                                     "goal": 3000, "fight": i < 2, "side": "left" if i == 0 else "right"} for i in range(n)]
            DANCE.update(points={}, bpoints={}, wins={}, round=0)
            DANCE["roster"] = {"grid": None, "total": None}
        else:
            DANCE_SIM["dancers"] = None
        DANCE_SIM["active"] = True
        DANCE["show"].update(grid=True, total=True, logo=True)
    if opts.get("clock") and not DANCE["clock"]["running"]:
        dance_action("clock_run")
    dance_emit()


def dance_sim_end(restore: bool | None) -> None:
    """Termina la prueba del live de baile. restore=None: solo parar (todavía se va a preguntar)."""
    if not DANCE_SIM["active"]:
        if restore is not None:
            snap, DANCE_SIM["snap"] = DANCE_SIM["snap"], None
            if restore and snap:
                with DANCE_LOCK:
                    DANCE.update(snap)
                dance_save()
                dance_emit()
        return
    with DANCE_LOCK:
        if DANCE["battle"]:
            DANCE.update(battle=False, side="", bend=0.0)
            DANCE["show"]["bar"] = False
        DANCE["solo"].update(active=False, result="", until=0.0)
        DANCE["bres"] = {"winner": "", "until": 0.0, "a": "", "b": ""}
        test_dancers = DANCE_SIM["dancers"] is not None
        DANCE_SIM["active"] = False
        snap = DANCE_SIM["snap"]
        if test_dancers and snap:  # lo de las bailarinas de prueba nunca se queda
            DANCE.update(snap)
            DANCE_SIM["snap"] = None
        DANCE_SIM["dancers"] = None
        if restore and snap and not test_dancers:
            DANCE.update(snap)
            DANCE_SIM["snap"] = None
        elif restore is not None and not test_dancers:
            DANCE_SIM["snap"] = None
    dance_save()
    dance_emit()


class DanceScript:
    """El guion de la prueba: baile de todas → batalla → baile → turno sola → … (lo que elegiste)."""

    def __init__(self, opts: dict) -> None:
        self.o = opts
        self.phase, self.until, self.next_gift = "", 0.0, 0.0
        self.order = ["grid"] + (["battle"] if opts.get("battle") else []) + (["grid"] if opts.get("battle") and opts.get("solo") else []) \
            + (["solo"] if opts.get("solo") else [])
        self.i = -1
        dance_sim_begin(opts)
        self._next()

    def _next(self) -> None:
        self.i = (self.i + 1) % len(self.order)
        self.phase = self.order[self.i]
        now = time.time()
        self.res_at = 0.0
        d = CONFIG["dance"]
        if self.phase == "grid":
            self.until = now + 25
            with DANCE_LOCK:
                _results_clear_locked()
                DANCE["show"]["grid"] = True
            dance_emit()
            if self.o.get("clock") and not DANCE["clock"]["running"]:
                dance_action("clock_run", resolve="win")  # cada ronda de baile con su reloj (la batalla y el turno lo detienen)
        elif self.phase == "battle":
            pres = _present()
            for k, x in enumerate(pres):  # pelean las 2 primeras (las de prueba) o las que tú elegiste
                if DANCE_SIM["dancers"] is not None:
                    x["fight"], x["side"] = k < 2, "left" if k == 0 else "right"
            secs = int(d.get("battle_secs") or 0)
            span = min(secs, 60) if secs else 30
            self.until = now + COUNTDOWN + span + 0.5
            if dance_action("bar_show", resolve="win"):
                self.until = now  # no se pudo (faltan las 2): sigue con lo demás
            elif DANCE.get("bend"):
                with DANCE_LOCK:  # en la prueba la batalla dura máx. 1 min (y su reloj lo dice)
                    DANCE["bend"] = min(DANCE["bend"], now + COUNTDOWN + span)
                threading.Thread(target=_battle_watch, args=(DANCE["bend"],), daemon=True).start()
                dance_emit()
        elif self.phase == "solo":
            pres = _present()
            if pres:
                dance_action("solo_set", random.choice(pres)["id"])
                if not dance_action("solo_run", resolve="win"):
                    self.until = DANCE["solo"]["end"] + 8
                    return
            self.until = now

    def step(self) -> int:
        """Manda los regalos que tocan; regresa cuántos mandó."""
        now = time.time()
        if self.phase in ("battle", "solo") and not self.res_at and not (DANCE["battle"] if self.phase == "battle" else DANCE["solo"]["active"]):
            self.res_at, self.until = now, now + 7  # ya terminó: en la prueba el «¡GANÓ …!» se ve 7 s y sigue lo demás
        if now >= self.until:
            if self.phase == "battle" and DANCE["battle"]:
                dance_action("bar_show")  # termina la batalla y sale quién ganó
                self.until = now + 8
                return 0
            self._next()
            return 0
        if now < self.next_gift:
            return 0
        self.next_gift = now + float(self.o.get("every", 2))
        pres = _present()
        if not pres:
            return 0
        if self.phase == "battle" and DANCE["battle"]:
            left, right = _fighters()
            x = random.choice([y for y in (left, right) if y] or pres)
            name = x.get("battle_gift") or x.get("gift")
        elif self.phase == "solo" and DANCE["solo"]["active"]:
            name = random.choice(ectok_live.TEST_GIFTS[:9])[0]
        else:
            x = random.choice(pres)
            name = x.get("gift")
        if not name:
            return 0
        each = _gift_coins(name) or next((g[1] for g in ectok_live.TEST_GIFTS if g[0] == name), 1)
        count = random.choice([1, 1, 2, 5]) if each < 100 else 1
        fan = random.choice(ectok_live.TEST_USERS)
        LIVE.push(new_event("gift", user={"id": fan.replace(" ", "_").lower(), "name": fan, "avatar": ""}, test=True, sim=True,
                            gift={"name": name, "count": count, "diamonds": each, "total": each * count, "image": _gift_url(name)}))
        return 1

# ---------------------------------------------------------------------------
# 💃 Live de baile: cada bailarina con su regalo de activación (los regalos llegan al live del anfitrión; aquí solo se
# cuentan por dentro para ver quién va ganando), su meta, el reloj, el logotipo y las batallas 1 vs 1
# ---------------------------------------------------------------------------
DANCE_DIR = HOME / "baile"
DANCE_PHOTOS = DANCE_DIR / "fotos"
DANCE_FILE = HOME / "baile.json"
DANCE_LOCK = threading.Lock()
DANCE_IMG_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
DANCE_FONTS = ("", "Impact", "Arial Black", "Bahnschrift", "Segoe UI Black", "Trebuchet MS", "Georgia", "Comic Sans MS", "Segoe Script")
DANCE_EFFECTS = ("rain", "glass", "ice", "curtain", "fire", "snow", "smoke", "jail", "tv", "cracked", "hearts")
DANCE_THEMES = ("neon", "glass", "gold", "sport", "minimal", "comic", "retro", "pastel", "fire")  # 🎨 estilos que comparten todas las fuentes
DANCE_LAYOUTS = ("bar", "plates", "row", "rows2", "rows3", "col", "bubbles", "podium", *(f"t-{t}" for t in DANCE_THEMES))
# 💎 ⚔ 🎤 los estilos de las demás fuentes hacen juego con los de la barra de activación
DANCE_TOTAL_STYLES = ("classic", "dynasty", "row", "rows2", "rows3", "col", "bubbles", "podium", *DANCE_THEMES)
DANCE_BAR_STYLES = ("classic", "fighter", "plates", "row", "col", "bubbles", "podium", *DANCE_THEMES)
DANCE_SOLO_STYLES = ("poster", "ring", "plates", "row", "col", "bubbles", "podium", *DANCE_THEMES)
# 🧪 entorno de prueba del live de baile: bailarinas de prueba (no tocan las tuyas) y un guion que se repite
DANCE_SIM: dict = {"active": False, "dancers": None, "snap": None}
SIM_DANCER_NAMES = ["LUNA", "SOFI", "MIA", "ARI", "VALE", "NINA"]
SIM_DANCER_GIFTS = ["Rose", "Doughnut", "Finger Heart", "Hand Hearts", "Corgi", "Money Gun"]


def _dancers() -> list[dict]:
    return DANCE_SIM["dancers"] if DANCE_SIM["active"] and DANCE_SIM["dancers"] is not None else CONFIG["dance"]["dancers"]


def dance_on() -> bool:
    return bool(CONFIG["dance"]["on"] or DANCE_SIM["active"])


def _dance_state_default() -> dict:
    return {"points": {}, "bpoints": {}, "wins": {}, "round": 0, "battle": False,
            "solo": {"active": False, "id": "", "pts": 0, "goal": 0, "end": 0.0, "result": "", "until": 0.0},
            "bend": 0.0, "bres": {"winner": "", "until": 0.0, "a": "", "b": ""}, "roster": {"grid": None, "total": None},
            "show": {"grid": True, "total": True, "clock": False, "logo": True, "vs": False, "bar": False},
            "clock": {"left": float(CONFIG["dance"]["clock"]["seconds"]), "end": 0.0, "running": False, "done": 0.0},
            "side": "", "logo_v": 0}
def _dance_load() -> dict:
    state = _dance_state_default()
    with contextlib.suppress(OSError, ValueError, TypeError):
        saved = json.loads(DANCE_FILE.read_text(encoding="utf-8"))
        if isinstance(saved, dict):
            state["round"] = int(saved.get("round") or 0) if isinstance(saved.get("round"), (int, float)) else 0
            for key in ("points", "bpoints", "wins"):
                if isinstance(saved.get(key), dict):
                    state[key] = {str(k): int(v) for k, v in saved[key].items() if isinstance(v, (int, float))}
            if isinstance(saved.get("show"), dict):
                state["show"].update({k: bool(v) for k, v in saved["show"].items() if k in state["show"]})
            if isinstance(saved.get("roster"), dict):
                for k in ("grid", "total"):
                    r = saved["roster"].get(k)
                    state["roster"][k] = [str(x) for x in r] if isinstance(r, list) else None
            state["battle"] = False  # al abrir EC-Tok ninguna batalla queda corriendo
            solo = saved.get("solo") if isinstance(saved.get("solo"), dict) else {}
            state["solo"]["id"] = str(solo.get("id") or "")  # al abrir EC-Tok ningún turno queda corriendo
            state["side"] = saved.get("side") if saved.get("side") in ("left", "right") else ""
            clock = saved.get("clock") or {}
            if isinstance(clock.get("left"), (int, float)):
                state["clock"]["left"] = max(0.0, float(clock["left"]))  # al abrir EC-Tok el reloj queda en pausa
                if state["clock"]["left"] <= 0.05:  # el juego ya había terminado: listo para el siguiente
                    state["clock"]["left"] = float(CONFIG["dance"]["clock"]["seconds"])
    return state
DANCE = _dance_load()
_DANCE_SAVE = {"timer": None}
def _dance_save_now() -> None:
    with DANCE_LOCK:
        data = json.loads(json.dumps(DANCE))
    c = data["clock"]
    if c["running"]:
        c["left"], c["running"], c["end"] = min(float(CONFIG["dance"]["clock"]["seconds"]), max(0.0, c["end"] - time.time())), False, 0.0
    with contextlib.suppress(OSError):
        DANCE_FILE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
def dance_save() -> None:
    """Guardar los puntos (sin escribir el disco a cada regalo: junta los cambios de 2 segundos)."""
    t = _DANCE_SAVE["timer"]
    if t:
        t.cancel()
    t = threading.Timer(2.0, _dance_save_now)
    t.daemon = True
    _DANCE_SAVE["timer"] = t
    t.start()
def dance_photo_path(name: str) -> Path | None:
    name = Path(str(name or "")).name
    path = DANCE_PHOTOS / name if name else None
    return path if path and path.is_file() and path.suffix.lower() in DANCE_IMG_EXTS else None
def dance_logo_path(name: str) -> Path | None:
    name = Path(str(name or "")).name
    path = DANCE_DIR / name if name else None
    return path if path and path.is_file() and path.suffix.lower() in DANCE_IMG_EXTS else None
def _q(name: str) -> str:
    return name.replace("%", "%25").replace(" ", "%20").replace("#", "%23").replace("?", "%3F")
def _gift_url(name: str) -> str:
    if not name:
        return ""
    if name in GIFT_CATALOG:
        return GIFT_CATALOG[name].get("image", "")
    hit = next((g for n, g in GIFT_CATALOG.items() if same_gift(n, name)), None)
    return hit.get("image", "") if hit else ""
def _gift_coins(name: str) -> int:
    if not name:
        return 0
    hit = GIFT_CATALOG.get(name) or next((g for n, g in GIFT_CATALOG.items() if same_gift(n, name)), None)
    return int(hit.get("diamonds", 0)) if hit else 0
def _present() -> list[dict]:
    return [d for d in _dancers() if d.get("on") and (d.get("user") or d.get("label"))]
def _fighters() -> tuple[dict | None, dict | None]:
    """Las 2 de la batalla: una a la izquierda y otra a la derecha."""
    fight = [d for d in _present() if d.get("fight")]
    left = next((d for d in fight if d.get("side") == "left"), None)
    right = next((d for d in fight if d.get("side") == "right"), None)
    return left, right
def dance_side() -> str:
    """De qué lado va el «cristal» (la que va perdiendo)."""
    v = CONFIG["dance"]["vs"]
    if v.get("auto") and DANCE["battle"]:
        left, right = _fighters()
        if left and right:
            a, b = DANCE["bpoints"].get(left["id"], 0), DANCE["bpoints"].get(right["id"], 0)
            return "" if a == b else ("left" if a < b else "right")
    return DANCE["side"]
def dance_payload() -> dict:
    d = CONFIG["dance"]
    with DANCE_LOCK:
        pts, bpts, wins = dict(DANCE["points"]), dict(DANCE["bpoints"]), dict(DANCE["wins"])
        show, roster, clock = dict(DANCE["show"]), {k: v for k, v in DANCE["roster"].items()}, dict(DANCE["clock"])
    present = [x["id"] for x in _present()]
    dancers = []
    for x in _dancers():
        photo = dance_photo_path(x.get("photo"))
        dancers.append({"id": x["id"], "on": bool(x.get("on")), "user": x.get("user", ""),
                        "name": x.get("label") or x.get("user") or "", "color": x.get("color", "#FF3B8D"),
                        "circle": bool(x.get("circle")), "goal": int(x.get("goal") or 0), "gift": x.get("gift", ""),
                        "gift_url": _gift_url(x.get("gift", "")), "gift_urls": [u for u in (_gift_url(n) for n in _acts(x)) if u] or [""],
                        "top": {k: _donor_top(k, x["id"]) for k in ("grid", "battle", "solo")},
                        "battle_gift": x.get("battle_gift") or x.get("gift", ""),
                        "battle_gift_url": _gift_url(x.get("battle_gift") or x.get("gift", "")),
                        "photo": f"/baile/foto/{_q(photo.name)}?v={int(photo.stat().st_mtime)}" if photo else "",
                        "points": pts.get(x["id"], 0), "bpoints": bpts.get(x["id"], 0), "wins": wins.get(x["id"], 0)})
    left, right = _fighters()
    logo = dance_logo_path(d["logo"].get("file"))
    return {"on": dance_on(), "test": bool(DANCE_SIM["active"]), "layout": d["layout"], "dancers": dancers,
            "grid": [i for i in (roster["grid"] if roster["grid"] is not None else present)],
            "total": [i for i in (roster["total"] if roster["total"] is not None else present)],
            "show": show, "battle": bool(DANCE["battle"]), "left": left["id"] if left else "", "right": right["id"] if right else "",
            "side": dance_side(), "clock": {"total": d["clock"]["seconds"], "left": clock["left"], "running": clock["running"],
                                            "end_ms": int(clock["end"] * 1000), "done_ms": int(clock.get("done", 0.0) * 1000), "go_ms": int(clock.get("go", 0.0) * 1000) if clock["running"] else 0,
                                            "rounds": bool(d["clock"].get("rounds")), "round": DANCE["round"]},
            "total_style": d.get("total_style", "classic"), "bar_style": d.get("bar_style", "classic"), "clock_hold": int(_hold()), "show_top": bool(d.get("show_top", True)), "rows_mode": d.get("rows_mode", "auto"), "solo_style": d.get("solo_style", "poster"),
            "battle_secs": int(d.get("battle_secs") or 0),
            "battle_end_ms": int(DANCE.get("bend", 0) * 1000),
            "battle_go_ms": int(DANCE.get("bgo", 0) * 1000) if DANCE["battle"] else 0,
            "bres": {**DANCE.get("bres", {}), "until": 0, "show": DANCE.get("bres", {}).get("until", 0) > time.time()},
            "solo": {**{k: v for k, v in DANCE["solo"].items() if k not in ("end", "until")}, "end_ms": int(DANCE["solo"]["end"] * 1000),
                     "until_ms": int(DANCE["solo"]["until"] * 1000), "seconds": d["solo"]["seconds"],
                     "show_result": DANCE["solo"]["until"] > time.time()},
            "logo": {**d["logo"], "url": f"/baile/logo/{_q(logo.name)}?v={int(logo.stat().st_mtime)}-{DANCE['logo_v']}" if logo else ""},
            "vs": d["vs"], "styles": d["styles"],
            "total_title": {"en": "Today's points", "pt": "Pontos de hoje", "zh": "今日积分"}.get(CONFIG["language"], d["total_title"]) if d["total_title"] == "Puntos de hoy" else d["total_title"], "show_total": d["show_total"] or DANCE_SIM["active"],
            "show_vs": d["show_vs"] or DANCE_SIM["active"], "now_ms": int(time.time() * 1000)}
def dance_emit() -> None:
    BUS.emit(new_event("dance", dance=dance_payload()))
COUNTDOWN = 5.0  # ⏱ 5, 4, 3, 2, 1… ¡YA!: la cuenta antes de que arranque cada reloj


def _acts(x: dict) -> list[str]:
    """Los regalos de activación de una bailarina (hasta 3)."""
    out = []
    for k in ("gift", "gift2", "gift3"):
        n = (x.get(k) or "").strip()
        if n and n not in out:
            out.append(n)
    return out


def _donor_add(scope: str, did: str, user: dict, total: int) -> None:
    """👑 quién le ha donado más a cada bailarina (en el juego de activación, la batalla o el turno)."""
    u = user or {}
    uid = str(u.get("id") or u.get("name") or "")
    if not uid:
        return
    box = DANCE.setdefault("donors", {}).setdefault(scope, {}).setdefault(did, {})
    row = box.get(uid) or [0, "", ""]
    row[0] += total
    row[1], row[2] = str(u.get("name") or uid)[:40], str(u.get("avatar") or row[2])
    box[uid] = row


def _donor_top(scope: str, did: str) -> dict | None:
    box = ((DANCE.get("donors") or {}).get(scope) or {}).get(did) or {}
    if not box:
        return None
    coins, name, avatar = max(box.values(), key=lambda r: r[0])
    return {"name": name, "avatar": avatar, "coins": coins}


def _donors_reset(scope: str) -> None:
    DANCE.setdefault("donors", {})[scope] = {}


def dance_gift(ev: dict) -> None:
    """Un regalo: le suma a la bailarina que tiene ese regalo de activación (y en batalla, a la barra Vs.)."""
    d = CONFIG["dance"]
    if not dance_on() or ev.get("type") != "gift":
        return
    g = ev.get("gift") or {}
    name, total = str(g.get("name") or ""), int(g.get("total") or 0)
    if not name or total <= 0:
        return
    left, right = _fighters()
    now = time.time()
    user = ev.get("user") or {}
    # durante la cuenta 5…1 todavía no empieza: los regalos cuentan como en el juego de activación
    fighters = {x["id"] for x in (left, right) if x} if DANCE["battle"] and now >= DANCE.get("bgo", 0) else set()
    changed, reached = False, []
    solo = DANCE["solo"]
    if solo["active"] and now >= solo.get("go", 0):  # 🎤 turno sola: cualquier regalo le cuenta a ella
        x = next((y for y in _dancers() if y["id"] == solo["id"]), None)
        if x:
            with DANCE_LOCK:
                solo["pts"] += total
                _donor_add("solo", x["id"], user, total)
                if d["solo"]["add_live"]:  # también a sus puntos del live (meta diaria)
                    before = DANCE["points"].get(x["id"], 0)
                    DANCE["points"][x["id"]] = before + total
                    solo["added"] = solo.get("added", 0) + total  # por si se cancela el turno
                    goal = int(x.get("goal") or 0)
                    if goal and before < goal <= before + total:
                        BUS.emit(new_event("system", text=f"🎉 {x.get('label') or x.get('user') or x['id']}: {msg_goal(x)}"))
            dance_save()
            dance_emit()
        return
    with DANCE_LOCK:
        for x in _present():
            acts = _acts(x)
            bgift = x.get("battle_gift") or (acts[0] if acts else "")
            if x["id"] in fighters and bgift and same_gift(name, bgift):
                DANCE["bpoints"][x["id"]] = DANCE["bpoints"].get(x["id"], 0) + total
                _donor_add("battle", x["id"], user, total)
                changed = True
                if d["battle_add"]:  # «Sumar los regalos de las batallas a los puntos del live de baile»
                    DANCE["points"][x["id"]] = DANCE["points"].get(x["id"], 0) + total
                    DANCE.setdefault("badd", {})[x["id"]] = DANCE.get("badd", {}).get(x["id"], 0) + total  # por si se cancela
                continue
            if any(same_gift(name, a) for a in acts):
                before = DANCE["points"].get(x["id"], 0)
                DANCE["points"][x["id"]] = before + total
                _donor_add("grid", x["id"], user, total)
                changed = True
                goal = int(x.get("goal") or 0)
                if goal and before < goal <= before + total:
                    reached.append(x)
    if not changed:
        return
    for x in reached:
        who = x.get("label") or x.get("user") or x["id"]
        BUS.emit(new_event("system", text=f"🎉 {who}: {msg_goal(x)}"))
        if d["auto_remove"] and x["id"] not in fighters:  # se va a descansar: sale de la cuadrícula y de la lista
            x["on"] = False
            with DANCE_LOCK:
                for k in ("grid", "total"):
                    if DANCE["roster"][k] is not None:
                        DANCE["roster"][k] = [i for i in DANCE["roster"][k] if i != x["id"]]
            save_config(CONFIG)
            BUS.emit(new_event("config", overlay=overlay_payload()))
    dance_save()
    dance_emit()
def msg_goal(x: dict) -> str:
    goal = f"{int(x.get('goal') or 0):,}"
    return {"en": f"reached her goal ({goal})", "pt": f"chegou à meta ({goal})", "zh": f"达到了她的目标（{goal}）"}.get(CONFIG["language"], f"llegó a su meta ({goal})")
def dance_action(action: str, arg: str = "", resolve: str = "") -> str:
    """Las teclas y botones del live de baile. Regresa el error, o «» si salió.
    Si empezar algo termina una batalla o un turno sola en curso, primero se le pregunta al operador
    (regresa «ASK:<lo que va>:<lo que empieza>»); resolve = «win» (cuenta el triunfo) o «cancel» (sin puntos ni victoria)."""
    d = CONFIG["dance"]
    if not dance_on():
        return "Primero prende «Live de Baile» en 🔴 En vivo."
    now = time.time()
    with DANCE_LOCK:
        s, c = DANCE["show"], DANCE["clock"]
        starting = ("clock" if action == "clock_run" and not c["running"] else "battle" if action == "bar_show" and not DANCE["battle"]
                    else "solo" if action == "solo_run" and not DANCE["solo"]["active"]
                    else "grid" if action == "grid_show" and (DANCE["battle"] or DANCE["solo"]["active"]) else "")
        ongoing = "battle" if DANCE["battle"] else "solo" if DANCE["solo"]["active"] else ""
        if starting and ongoing and ongoing != starting and resolve not in ("win", "cancel"):
            return f"ASK:{ongoing}:{starting}"
        DANCE["_resolve"] = resolve or "win"
        if action == "grid_show" and (DANCE["battle"] or DANCE["solo"]["active"]):
            _only_one_clock_locked("grid")  # 👁 mostrar la barra de activación: la batalla o el turno en curso se termina (o se cancela)
            s["grid"] = True
        elif action == "grid_show" and (DANCE["bres"].get("until", 0) > now or DANCE["solo"]["until"] > now):
            _results_clear_locked()  # estaba el «¡GANÓ …!»: se quita y regresa la cuadrícula
            s["grid"] = True
        elif action in ("grid_show", "total_show", "clock_show", "logo_show", "vs_show"):
            key = action[:-5]
            s[key] = not s[key]
        elif action in ("grid_ref", "total_ref"):  # «Actualizar»: aplicar quién está (las casillas) al live
            DANCE["roster"][action[:-4]] = [x["id"] for x in _present()]
        elif action == "clock_run":  # empezar / pausar (si ya llegó a 0, empieza otra vez)
            if c["running"]:
                c["left"], c["running"], c["end"] = max(0.0, c["end"] - now), False, 0.0
            else:
                if c["left"] <= 0.05:
                    c["left"] = float(d["clock"]["seconds"])
                _only_one_clock_locked("clock")
                fresh = c["left"] >= float(d["clock"]["seconds"]) - 0.05
                go = now + COUNTDOWN if fresh else now  # juego nuevo: 5, 4, 3, 2, 1… ¡YA! (al reanudar una pausa, sigue directo)
                if fresh:
                    _donors_reset("grid")
                c["end"], c["running"], c["done"], c["go"] = go + c["left"], True, 0.0, go
                s["clock"] = True
                threading.Thread(target=_clock_watch, args=(c["end"],), daemon=True).start()
        elif action == "clock_reset":
            c["left"], c["running"], c["end"], c["done"] = float(d["clock"]["seconds"]), False, 0.0, 0.0
        elif action == "logo_ref":
            DANCE["logo_v"] += 1
        elif action == "vs_ref":
            DANCE["side"] = ""
        elif action == "vs_alt":  # cambiar el cristal al otro lado
            DANCE["side"] = "right" if dance_side() == "left" else "left"
            if d["vs"].get("auto"):
                d["vs"]["auto"] = False  # a mano: el automático se apaga (se vuelve a prender con su casilla)
                save_config(CONFIG)
            s["vs"] = True
        elif action == "bar_show":  # empezar / terminar la batalla
            if DANCE["battle"]:
                _battle_finish_locked()
            else:
                left, right = _fighters()
                if not (left and right):
                    return "Elige exactamente 2 bailarinas para la batalla: una a la izquierda y otra a la derecha."
                _only_one_clock_locked("battle")
                DANCE["battle"], s["bar"], DANCE["bpoints"], DANCE["side"], DANCE["badd"] = True, True, {}, "", {}  # la barra Vs. siempre empieza en 0
                DANCE["bres"] = {"winner": "", "until": 0.0, "a": left["id"], "b": right["id"]}
                secs = int(d.get("battle_secs") or 0)  # ⏱ el reloj propio de la batalla (0 = sin reloj)
                DANCE["bgo"] = now + COUNTDOWN  # 5, 4, 3, 2, 1… ¡YA!
                _donors_reset("battle")
                DANCE["bend"] = DANCE["bgo"] + secs if secs else 0.0
                if secs:
                    threading.Thread(target=_battle_watch, args=(DANCE["bend"],), daemon=True).start()
        elif action == "bar_ref":
            DANCE["bpoints"] = {}
            if not DANCE["battle"]:
                DANCE["bres"]["until"] = 0.0  # sin batalla: también quita el letrero del resultado
        elif action == "solo_set":  # 🎤 elegir quién pasa sola
            if DANCE["solo"]["active"]:
                return "Termina el turno antes de cambiar de bailarina."
            if any(x["id"] == arg for x in _dancers()):
                DANCE["solo"]["id"], DANCE["solo"]["result"] = arg, ""
        elif action == "solo_next":  # 🎤 la siguiente bailarina presente para el turno sola
            pres = [x["id"] for x in _present()]
            if not pres:
                return "Primero marca a las bailarinas que están presentes."
            if DANCE["solo"]["active"]:
                return "Termina el turno antes de cambiar de bailarina."
            cur = DANCE["solo"]["id"]
            DANCE["solo"]["id"] = pres[(pres.index(cur) + 1) % len(pres)] if cur in pres else pres[0]
            DANCE["solo"]["result"] = ""
        elif action == "solo_run":  # 🎤 empezar / terminar el turno sola
            if DANCE["solo"]["active"]:
                _solo_finish_locked()
                t = threading.Timer(7.3, dance_emit)  # se quita el letrero de ganó / perdió
                t.daemon = True
                t.start()
            else:
                x = next((y for y in _present() if y["id"] == DANCE["solo"]["id"]), None)
                if not x:
                    return "Elige a la bailarina que va a pasar sola (tiene que estar presente)."
                _only_one_clock_locked("solo")
                so = d["solo"]
                goal = int(x.get("solo_goal") or 0) if so["goal_mode"] == "each" else 0
                _donors_reset("solo")
                DANCE["solo"].update(active=True, pts=0, goal=goal or int(so["goal"]), go=now + COUNTDOWN, end=now + COUNTDOWN + so["seconds"], result="", until=0.0, added=0)
                threading.Thread(target=_solo_watch, args=(DANCE["solo"]["end"],), daemon=True).start()
        elif action == "round_next":  # la ronda (R1, R2…) que sale junto al reloj
            DANCE["round"] += 1
        elif action == "round_reset":
            DANCE["round"] = 0
        elif action == "reset_points":
            DANCE["points"], DANCE["bpoints"], DANCE["wins"], DANCE["round"] = {}, {}, {}, 0
            DANCE["solo"].update(pts=0, result="", until=0.0)
        else:
            return "No encontré ese botón."
    dance_save()
    dance_emit()
    return ""
def _hold() -> float:
    """⏱ cuánto se queda un reloj en 0:00 antes de quitarse (lo elige el operador: 1 a 5 s)."""
    return float(max(1, min(5, int(CONFIG["dance"].get("clock_hold", 3) or 3))))


def _emit_later(secs: float) -> None:
    t = threading.Timer(secs, dance_emit)
    t.daemon = True
    t.start()


RESULT_HOLD = 365 * 86400.0  # «¡GANÓ …!» se queda en pantalla hasta que empiece otra cosa (o lo quites)


def _results_clear_locked() -> None:
    DANCE["bres"]["until"] = 0.0
    DANCE["solo"]["until"] = 0.0


def _clock_stop_locked() -> None:
    """⏱ detener el reloj del juego de activación (detenido = a cero y no se ve; no se reanuda solo)."""
    c = DANCE["clock"]
    c["left"], c["running"], c["end"], c["done"] = float(CONFIG["dance"]["clock"]["seconds"]), False, 0.0, 0.0


def _battle_cancel_locked() -> None:
    """Cancelar la batalla: sin ganadora y sin sus puntos (también se quitan de los del live si se sumaron)."""
    for k, v in (DANCE.get("badd") or {}).items():
        DANCE["points"][k] = max(0, DANCE["points"].get(k, 0) - v)
    res = DANCE.get("bres") or {}
    DANCE["bres"] = {"winner": "", "until": 0.0, "a": res.get("a", ""), "b": res.get("b", "")}
    DANCE["battle"], DANCE["show"]["bar"], DANCE["side"], DANCE["bend"], DANCE["bpoints"], DANCE["badd"] = False, False, "", 0.0, {}, {}


def _solo_cancel_locked() -> None:
    """Cancelar el turno sola: sin resultado y sin sus puntos (también se quitan de los del live si se sumaron)."""
    so = DANCE["solo"]
    if so.get("added"):
        DANCE["points"][so["id"]] = max(0, DANCE["points"].get(so["id"], 0) - so["added"])
    so.update(active=False, pts=0, result="", until=0.0, added=0)


def _only_one_clock_locked(keep: str) -> None:
    """Un solo reloj a la vez: al empezar uno (activación, batalla o turno sola) los otros dos se detienen y se ocultan.
    Lo que iba a medias se termina contando el triunfo, o se cancela si así lo eligió el operador."""
    cancel = DANCE.get("_resolve") == "cancel"
    if keep != "clock":
        _clock_stop_locked()
    if keep != "battle" and DANCE["battle"]:
        _battle_cancel_locked() if cancel else _battle_finish_locked()
    if keep != "solo" and DANCE["solo"]["active"]:
        _solo_cancel_locked() if cancel else _solo_finish_locked()
    DANCE["bres"]["until"] = 0.0  # sin letreros de resultado encima de lo que empieza
    DANCE["solo"]["until"] = 0.0


def _battle_finish_locked() -> None:
    """Se acabó la batalla: la que tenga más puntos gana (🏆); si empatan, nadie. El resultado se ve unos segundos."""
    if not DANCE["battle"]:
        return
    res = DANCE.get("bres") or {}
    a, b = res.get("a", ""), res.get("b", "")
    pa, pb = DANCE["bpoints"].get(a, 0), DANCE["bpoints"].get(b, 0)
    win = "" if pa == pb else (a if pa > pb else b)
    if win:
        DANCE["wins"][win] = DANCE["wins"].get(win, 0) + 1
    DANCE["bres"] = {"winner": win, "until": time.time() + RESULT_HOLD, "a": a, "b": b, "at": time.time()}  # se queda hasta el siguiente evento
    _emit_later(_hold() + 0.2)  # su reloj se queda unos segundos en 0:00 y se quita
    DANCE["battle"], DANCE["show"]["bar"], DANCE["side"], DANCE["bend"] = False, False, "", 0.0
    t = threading.Timer(7.3, dance_emit)  # se quita el letrero del resultado
    t.daemon = True
    t.start()


def _battle_watch(end: float) -> None:
    while time.time() < end:
        time.sleep(0.2)
        if not DANCE["battle"] or DANCE.get("bend") != end:
            return
    with DANCE_LOCK:
        if DANCE["battle"] and DANCE.get("bend") == end:
            _battle_finish_locked()
    dance_save()
    dance_emit()


def _solo_finish_locked() -> None:
    """Se acabó el turno: ¿llegó a la meta? (con DANCE_LOCK tomado)"""
    so = DANCE["solo"]
    if not so["active"]:
        return
    win = so["pts"] >= so["goal"] > 0
    so.update(active=False, result="win" if win else "lose", until=time.time() + RESULT_HOLD, ended=time.time())  # se queda hasta el siguiente evento
    _emit_later(_hold() + 0.2)  # su reloj se queda unos segundos en 0:00 y se quita
    if win and CONFIG["dance"]["solo"]["count_win"]:  # cuenta como batalla ganada (🏆)
        DANCE["wins"][so["id"]] = DANCE["wins"].get(so["id"], 0) + 1


def _clock_watch(end: float) -> None:
    """⏱ el reloj del juego de activación: al llegar a 0 se para solo, parpadea 0:00 unos segundos y se quita."""
    c = DANCE["clock"]
    while time.time() < end:
        time.sleep(0.2)
        if not c["running"] or c["end"] != end:
            return  # lo pausaron o lo reiniciaron
    with DANCE_LOCK:
        if not (c["running"] and c["end"] == end):
            return
        c["left"], c["running"], c["end"], c["done"] = 0.0, False, 0.0, end
    dance_save()
    dance_emit()
    time.sleep(_hold() + 0.2)
    dance_emit()  # ya no se ve el reloj


def _solo_watch(end: float) -> None:
    while time.time() < end:
        time.sleep(0.2)
        if not DANCE["solo"]["active"] or DANCE["solo"]["end"] != end:
            return  # lo terminaron antes o empezó otro
    with DANCE_LOCK:
        if DANCE["solo"]["active"] and DANCE["solo"]["end"] == end:
            _solo_finish_locked()
    dance_save()
    dance_emit()
    time.sleep(7.2)
    dance_emit()  # se quita el letrero de ganó / perdió


def fetch_dancer_profile(dancer_id: str) -> None:
    """La foto de perfil (y el nombre) de la bailarina, de su página pública de TikTok. Se guarda en la PC."""
    import urllib.request

    x = next((d for d in CONFIG["dance"]["dancers"] if d["id"] == dancer_id), None)
    user = (x or {}).get("user", "").strip().lstrip("@")
    if not x or not re.fullmatch(r"[\w.]{2,30}", user):
        return
    ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
          "Chrome/124.0 Safari/537.36")
    try:
        req = urllib.request.Request(f"https://www.tiktok.com/@{user}", headers={"User-Agent": ua, "Accept-Language": "es-MX,es;q=0.9,en;q=0.8"})
        with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310
            page = resp.read(3_000_000).decode("utf-8", "replace")
        m = re.search(r'"avatarLarger":"([^"]+)"', page) or re.search(r'"avatarMedium":"([^"]+)"', page) or re.search(r'"avatarThumb":"([^"]+)"', page)
        if not m:
            raise ValueError("sin foto")
        url = json.loads(f'"{m.group(1)}"')
        nick = re.search(r'"uniqueId":"' + re.escape(user) + r'","nickname":"([^"]*)"', page, re.I) or re.search(r'"nickname":"([^"]*)"', page)
        req = urllib.request.Request(url, headers={"User-Agent": ua, "Referer": "https://www.tiktok.com/"})
        with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310
            data = resp.read(8_000_000)
        ext = ".png" if data[:4] == b"\x89PNG" else ".webp" if data[8:12] == b"WEBP" else ".gif" if data[:3] == b"GIF" else ".jpg"
        DANCE_PHOTOS.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^\w.-]", "_", user)[:40]
        for old in DANCE_PHOTOS.glob(f"tt-{safe}.*"):
            with contextlib.suppress(OSError):
                old.unlink()
        target = DANCE_PHOTOS / f"tt-{safe}{ext}"
        target.write_bytes(data)
        if x.get("user", "").strip().lstrip("@") != user:
            return  # mientras tanto le cambiaron el @
        x["photo"] = target.name
        if nick and not x.get("label"):
            with contextlib.suppress(ValueError):
                x["label"], x["label_auto"] = json.loads(f'"{nick.group(1)}"')[:30], True
        save_config(CONFIG)
        log(f"Live de baile: foto de @{user} lista")
    except Exception as exc:  # noqa: BLE001
        log(f"Live de baile: no se pudo traer la foto de @{user} ({exc})")
        BUS.emit(new_event("dance_msg", dancer=dancer_id, error=True,
                           text={"en": f"I couldn't get @{user}'s photo from TikTok. You can upload one with 📷.",
                                 "pt": f"Não consegui trazer a foto de @{user} do TikTok. Você pode enviar uma com 📷.", "zh": f"无法从 TikTok 获取 @{user} 的头像。你可以用 📷 上传一张。"}.get(
                                     ui_lang(), f"No pude traer la foto de @{user} desde TikTok. Puedes subir una con 📷.")))
    BUS.emit(new_event("config", overlay=overlay_payload()))
    dance_emit()
def clean_dance(new: dict, cur: dict) -> dict:
    """Validar lo que manda la ventana del live de baile. La foto la pone EC-Tok (no la ventana)."""
    out = json.loads(json.dumps(cur))
    for key in ("on", "show_total", "show_vs", "show_top", "auto_remove", "battle_add"):
        if isinstance(new.get(key), bool):
            out[key] = new[key]
    if new.get("layout") in DANCE_LAYOUTS:
        out["layout"] = new["layout"]
    out["total_title"] = _text(new.get("total_title"), out["total_title"], 40)
    old = {d["id"]: d for d in cur["dancers"]}
    if isinstance(new.get("dancers"), list):
        dancers = []
        for i, x in enumerate(new["dancers"][:6]):
            if not isinstance(x, dict):
                continue
            base = old.get(str(x.get("id"))) or _dancer_default(i)
            user = re.sub(r"[^\w.]", "", _text(x.get("user"), "", 40).strip().lstrip("@"))[:30]
            d = {"id": base["id"], "on": x.get("on") is not False, "user": user,
                 # sin nombre escrito: el que trajo EC-Tok de TikTok (mientras sea el mismo @)
                 "label": _text(x.get("label"), "", 30).strip() or (base.get("label", "") if user == base.get("user") else ""),
                 "gift": _text(x.get("gift"), "", 60).strip(),
                 "gift2": _text(x.get("gift2"), "", 60).strip(),
                 "gift3": _text(x.get("gift3"), "", 60).strip(),
                 "battle_gift": _text(x.get("battle_gift"), "", 60).strip(),
                 "goal": int(_num(x.get("goal"), 0, 0, 100_000_000)),
                 "color": str(x.get("color")).upper() if HEX.fullmatch(str(x.get("color") or "")) else base["color"],
                 "circle": x.get("circle") is not False, "photo": base.get("photo", ""),
                 "side": x.get("side") if x.get("side") in ("left", "right") else base.get("side", "left"),
                 "fight": bool(x.get("fight")), "label_auto": bool(x.get("label_auto")),
                 "solo_goal": int(_num(x.get("solo_goal"), 0, 0, 100_000_000))}
            if user != base.get("user") and base.get("label_auto") and d["label"] == base.get("label"):
                d["label"], d["label_auto"] = "", False  # otro @: el nombre que trajo de TikTok ya no es el suyo
            if user != base.get("user") and (base.get("photo") or "").startswith("tt-"):
                d["photo"] = ""  # otro @: su foto se vuelve a traer
            dancers.append(d)
        while len(dancers) < 6:
            dancers.append(_dancer_default(len(dancers)))
        out["dancers"] = dancers
    clock = new.get("clock")
    if isinstance(clock, dict):
        out["clock"]["seconds"] = int(_num(clock.get("seconds"), out["clock"]["seconds"], 5, 6 * 3600))
        for k in ("attach", "rounds"):
            if isinstance(clock.get(k), bool):
                out["clock"][k] = clock[k]
    solo = new.get("solo")
    if isinstance(solo, dict):
        so = out["solo"]
        so["seconds"] = int(_num(solo.get("seconds"), so["seconds"], 5, 3600))
        so["goal"] = int(_num(solo.get("goal"), so["goal"], 1, 100_000_000))
        if solo.get("goal_mode") in ("same", "each"):
            so["goal_mode"] = solo["goal_mode"]
        for k in ("add_live", "count_win"):
            if isinstance(solo.get(k), bool):
                so[k] = solo[k]
    if "clock_hold" in new:
        out["clock_hold"] = int(_num(new.get("clock_hold"), out.get("clock_hold", 3), 1, 5))
    if "battle_secs" in new:
        out["battle_secs"] = int(_num(new.get("battle_secs"), out.get("battle_secs", 120), 0, 3600))
    for key, allowed in (("rows_mode", ("auto", "one")), ("total_style", DANCE_TOTAL_STYLES), ("bar_style", DANCE_BAR_STYLES), ("solo_style", DANCE_SOLO_STYLES)):
        if new.get(key) in allowed:
            out[key] = new[key]
    logo = new.get("logo")
    if isinstance(logo, dict):
        out["logo"]["size"] = int(_num(logo.get("size"), out["logo"]["size"], 10, 100))
        out["logo"]["opacity"] = int(_num(logo.get("opacity"), out["logo"]["opacity"], 10, 100))
        if isinstance(logo.get("float"), bool):
            out["logo"]["float"] = logo["float"]
    vs = new.get("vs")
    if isinstance(vs, dict):
        if vs.get("effect") in DANCE_EFFECTS:
            out["vs"]["effect"] = vs["effect"]
        out["vs"]["opacity"] = int(_num(vs.get("opacity"), out["vs"]["opacity"], 10, 100))
        if isinstance(vs.get("auto"), bool):
            out["vs"]["auto"] = vs["auto"]
    styles = new.get("styles")
    if isinstance(styles, dict):
        for k, st in out["styles"].items():
            x = styles.get(k)
            if isinstance(x, dict):
                st["bg"] = int(_num(x.get("bg"), st["bg"], 0, 100))
                st["size"] = int(_num(x.get("size"), st["size"], 40, 250))
                st["font"] = x.get("font") if x.get("font") in DANCE_FONTS else st["font"]
                for c in ("color", "outline"):
                    if c in x:
                        v = str(x.get(c) or "")
                        st[c] = v.upper() if HEX.fullmatch(v) else ""
    keys = new.get("keys")
    if isinstance(keys, dict):
        for k in DANCE_KEYS:
            if k in keys:
                v = str(keys.get(k) or "")
                out["keys"][k] = v if v in HOTKEY_KEYS else ""
    return out
def dance_fix_keys(cfg: dict) -> None:
    """Una tecla, un solo botón: las del live de baile no pueden repetir las de las animaciones."""
    a = cfg["anims"]
    used = {i.get("key") for i in [*a.get("custom", []), *a.get("quick", []), *a.get("special", []), a.get("brb") or {}, a.get("soon") or {}]
            if i.get("key")}
    for k in DANCE_KEYS:
        v = cfg["dance"]["keys"].get(k, "")
        if v and (v in used or v not in HOTKEY_KEYS):
            cfg["dance"]["keys"][k] = ""
        elif v:
            used.add(v)

ectok_live.LANG["value"] = ui_lang()
ectok_live.LIVE_LANG["value"] = CONFIG["language"]


def overlay_actions() -> dict:
    a = CONFIG["actions"]
    return {**a, "items": [{**i, "url": action_image_url(i["image"])} for i in a["items"]]}


def overlay_payload() -> dict:
    """Lo que necesitan los overlays: estilos, alertas, metas y el estado del live."""
    goals = [g | ({"gift_url": _gift_url(g.get("gift", "")), "gift_names": goal_gift_names(g.get("gift", ""))} if g["kind"] == "gift" else {}) for g in CONFIG["goals"]]
    return {"style": CONFIG["style"], "alerts": CONFIG["alerts"], "goals": goals, "goals_bg": CONFIG.get("goals_bg", 72), "songs_cfg": CONFIG["songs"], "songs": SONGS, "top": CONFIG["top"], "likers": CONFIG["likers"],
            "actions": overlay_actions(), "stats": LIVE.stats.public(CONFIG["top"]["count"]), "brb": brb_payload(), "soon": soon_payload(),
            "audio": CONFIG["audio"], "lang": CONFIG["language"], "version": APP_VERSION, "dance": dance_payload(), "game": game_payload()}


def aliases_payload() -> list[list[str]]:
    return [sorted(group) for group in GIFT_ALIASES]


# ---------------------------------------------------------------------------
# Sonidos (se copian a %LOCALAPPDATA%\EC-Tok\sounds para que no se pierdan)
# ---------------------------------------------------------------------------
SOUND_EXTS = {".mp3", ".wav", ".ogg", ".m4a", ".aac", ".opus", ".flac", ".webm"}
PICK_LOCK = threading.Lock()


# ---------- imágenes de las metas de acción ----------
ACTION_BANK = WEB_ROOT / "metas"          # banco de fábrica (imágenes propias de EC-Tok, en HD)
ACTION_USER = HOME / "metas"              # las que sube cada quien
ACTION_EXTS = {".png", ".webp", ".jpg", ".jpeg", ".gif"}


# ---------- 🎁 catálogo de regalos de TikTok (nombre, monedas y dirección de su imagen oficial) ----------
# Las imágenes NO se bajan ni se redistribuyen: se guarda la dirección y se muestran desde los servidores de TikTok.
GIFT_CATALOG_FILE = HOME / "regalos_tiktok.json"
GIFT_CATALOG: dict[str, dict] = {}
GIFT_CATALOG_LOCK = threading.Lock()
TIKTOK_IMG = re.compile(r"^https://[a-z0-9.-]+\.(tiktokcdn(-[a-z]+)?\.com|tiktokcdn\.com|ibyteimg\.com|byteimg\.com|tiktokv\.com)/", re.I)


def _load_gift_catalog() -> None:
    with contextlib.suppress(OSError, ValueError):
        data = json.loads(GIFT_CATALOG_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            GIFT_CATALOG.update({str(k): v for k, v in data.items() if isinstance(v, dict) and TIKTOK_IMG.match(str(v.get("image") or ""))})


def _gifts_in_use() -> set[str]:
    """Los regalos que ya usas (bailarinas, metas de acción): no se pierden al cambiar de lista."""
    used = set()
    for x in CONFIG["dance"]["dancers"]:
        used.update(n for n in (x.get("gift"), x.get("gift2"), x.get("gift3"), x.get("battle_gift")) if n)
    for it in CONFIG.get("actions", {}).get("items", []):
        img = str(it.get("image") or "")
        if img.startswith("t/"):
            used.add(img[2:])
    return used


def gift_catalog_add(gifts: list[dict], replace: bool = False) -> None:
    """replace=True: es la lista que TikTok mandó para ESTE live: se quitan los regalos de lives anteriores
    (menos los que ya usas en tus bailarinas o metas)."""
    changed = False
    with GIFT_CATALOG_LOCK:
        if replace:
            fresh = {str(g.get("name") or "").strip()[:60] for g in gifts}
            keep = _gifts_in_use()
            for name in list(GIFT_CATALOG):
                if name not in fresh and not any(same_gift(name, u) for u in keep):
                    del GIFT_CATALOG[name]
                    changed = True
        for g in gifts:
            name, image = str(g.get("name") or "").strip()[:60], str(g.get("image") or "")
            if not name or not TIKTOK_IMG.match(image):
                continue
            new = {"diamonds": int(g.get("diamonds") or 0), "image": image}
            if GIFT_CATALOG.get(name) != new:
                GIFT_CATALOG[name] = new
                changed = True
        if changed:
            with contextlib.suppress(OSError):
                GIFT_CATALOG_FILE.write_text(json.dumps(GIFT_CATALOG, ensure_ascii=False, indent=0), encoding="utf-8")


def gift_image_ok(image_id: str) -> bool:
    kind, _, name = str(image_id).partition("/")
    return kind == "t" and name in GIFT_CATALOG


_load_gift_catalog()
LIVE.on_gifts = gift_catalog_add


# 2.9.6: ya no se guarda el catálogo completo para revisión; EC-Tok borra solo esos dos archivos que él mismo creó
for _old in ("regalos_tiktok_completo.json", "regalo_evento_ejemplo.json"):
    with contextlib.suppress(OSError):
        (HOME / _old).unlink()


def action_image_path(image_id: str) -> Path | None:
    kind, _, name = str(image_id).partition("/")
    if not name or "/" in name or "\\" in name or name.startswith("."):
        return None
    folder = {"b": ACTION_BANK, "u": ACTION_USER}.get(kind)
    path = folder / name if folder else None
    return path if path and path.is_file() and path.suffix.lower() in ACTION_EXTS else None


def action_image_url(image_id: str) -> str:
    kind, _, name = str(image_id).partition("/")
    if kind == "t":  # regalo de TikTok: su imagen oficial, directo de TikTok
        return GIFT_CATALOG.get(name, {}).get("image", "")
    if not action_image_path(image_id):
        return ""
    return ("/metas/" if kind == "b" else "/mis-metas/") + name.replace("%", "%25").replace(" ", "%20").replace("#", "%23")


def action_images() -> dict:
    names = {}
    with contextlib.suppress(OSError, ValueError):
        names = json.loads((ACTION_BANK / "metas.json").read_text(encoding="utf-8"))
    lang = CONFIG.get("language") or "es"
    bank = []
    if ACTION_BANK.is_dir():
        for p in sorted(ACTION_BANK.iterdir()):
            if p.suffix.lower() in ACTION_EXTS:
                n = names.get(p.stem) or {}
                bank.append({"id": f"b/{p.name}", "name": n.get(lang) or n.get("es") or anim_label(p.stem), "url": action_image_url(f"b/{p.name}")})
    mine = []
    if ACTION_USER.is_dir():
        for p in sorted(ACTION_USER.iterdir(), key=lambda x: x.name.lower()):
            if p.suffix.lower() in ACTION_EXTS:
                mine.append({"id": f"u/{p.name}", "name": p.stem, "url": action_image_url(f"u/{p.name}")})
    tiktok = [{"id": f"t/{n}", "name": n, "diamonds": g["diamonds"], "url": g["image"]}
              for n, g in sorted(GIFT_CATALOG.items(), key=lambda kv: (kv[1]["diamonds"], kv[0].lower()))]
    return {"bank": bank, "mine": mine, "tiktok": tiktok}


def import_action_image(path: Path) -> str:
    """Traer una imagen del streamer (se guarda en PNG de máximo 512 px; las GIF/WebP se quedan como vienen)."""
    ext = path.suffix.lower()
    if ext not in ACTION_EXTS:
        raise ValueError("Esa imagen no es compatible (PNG, WebP, JPG o GIF).")
    if path.stat().st_size > 30 * 1024 * 1024:
        raise ValueError("La imagen pesa más de 30 MB.")
    ACTION_USER.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^\w\-. ()]+", "_", path.stem)[:60].strip() or "imagen"
    keep = ext in (".gif", ".webp")
    out_ext = ext if keep else ".png"
    target = ACTION_USER / f"{safe}{out_ext}"
    n = 2
    while target.exists():
        target = ACTION_USER / f"{safe} ({n}){out_ext}"
        n += 1
    if keep or not FFMPEG:
        shutil.copy2(path, target)
    else:
        result = subprocess.run([FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "error", "-y", "-i", str(path), "-frames:v", "1",
                                 "-vf", "scale='min(512,iw)':'min(512,ih)':force_original_aspect_ratio=decrease", str(target)],
                                capture_output=True, creationflags=_no_window_flags())
        if result.returncode != 0 or not target.exists():
            shutil.copy2(path, target.with_suffix(ext))
            target = target.with_suffix(ext)
    return f"u/{target.name}"


def pick_sound() -> str | None:
    return (_pick_file({"en": "Choose the sound", "pt": "Escolha o som", "zh": "选择音效"}.get(ui_lang(), "Elige el sonido"),
                      {"en": "Sounds", "pt": "Sons", "zh": "音效"}.get(ui_lang(), "Sonidos"), SOUND_EXTS, Path.home() / "Music") or [None])[0]


def find_ffmpeg() -> str | None:
    """FFmpeg viene con el instalador (carpeta bin junto a ectok.exe)."""
    exe_dir = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
    name = "ffmpeg.exe" if IS_WINDOWS else "ffmpeg"
    for candidate in (exe_dir / "bin" / name, exe_dir / name):
        if candidate.is_file():
            return str(candidate)
    return shutil.which("ffmpeg")


FFMPEG = find_ffmpeg()


def _probe(path: Path) -> dict:
    """Lo básico del archivo (FFmpeg lo dice al abrirlo): tamaño, códec, si trae transparencia y audio."""
    info = {"w": 0, "h": 0, "codec": "", "alpha": False, "audio": False, "fps": 0.0}
    if not FFMPEG:
        return info
    out = subprocess.run([FFMPEG, "-hide_banner", "-i", str(path)], capture_output=True, text=True, encoding="utf-8",
                         errors="replace", creationflags=_no_window_flags(), timeout=60).stderr
    video = re.search(r"Stream #\S+.*?Video: (\w+)([^\n]*)", out)
    if video:
        info["codec"] = video.group(1)
        size = re.search(r", (\d{2,5})x(\d{2,5})", video.group(2))
        if size:
            info["w"], info["h"] = int(size.group(1)), int(size.group(2))
        fps = re.search(r"([\d.]+) fps", video.group(2))
        info["fps"] = float(fps.group(1)) if fps else 0.0
        info["alpha"] = "yuva" in video.group(2) or "rgba" in video.group(2) or "pal8" in video.group(2)
    info["alpha"] = info["alpha"] or bool(re.search(r"alpha_mode\s*:\s*1", out, re.I))
    info["audio"] = "Audio:" in out
    return info


def _fit(w: int, h: int, long_side: int = 1920, short_side: int = 1080) -> str:
    """Filtro de escala para que no pase de 1920×1080 (o 1080×1920 en vertical), sin agrandar."""
    if w >= h:
        return f"scale='min({long_side},iw)':'min({short_side},ih)':force_original_aspect_ratio=decrease:force_divisible_by=2"
    return f"scale='min({short_side},iw)':'min({long_side},ih)':force_original_aspect_ratio=decrease:force_divisible_by=2"


def convert_anim(src: Path, target_dir: Path, stem: str) -> Path:
    """Dejar la animación del streamer en el formato que ya usa EC-Tok:
    - video normal → MP4 H.264 (máx. 1920×1080 o 1080×1920, 30 fps), con su sonido;
    - video con transparencia → WebM VP9 con transparencia;
    - GIF/APNG → WebP animado (mismo look, mucho más ligero);
    - imagen fija grande → PNG/WebP más chica.
    Si ya viene bien (MP4 H.264 o WebM chico, WebP), se copia tal cual."""
    ext = src.suffix.lower()
    info = _probe(src)
    big = max(info["w"], info["h"]) > 1920 or min(info["w"], info["h"]) > 1080
    heavy = src.stat().st_size > 60 * 1024 * 1024
    if ext == ".webp" or not FFMPEG:
        return _copy_unique(src, target_dir, stem, ext)
    if ext == ".mp4" and info["codec"] == "h264" and not big and not heavy and info["fps"] <= 61:
        return _copy_unique(src, target_dir, stem, ext)
    if ext == ".webm" and not big and not heavy:
        return _copy_unique(src, target_dir, stem, ext)
    vf = _fit(info["w"] or 1080, info["h"] or 1920)
    if ext in (".gif", ".apng") or (ext == ".png" and info["codec"] == "apng"):
        out, args = ".webp", ["-vf", f"{vf},fps='min(25,source_fps)'", "-c:v", "libwebp_anim", "-lossless", "0", "-q:v", "82",
                              "-loop", "0", "-an"]
    elif ext in (".png", ".jpg", ".jpeg"):
        out, args = ".png", ["-vf", vf, "-frames:v", "1"]
    elif info["alpha"]:
        out, args = ".webm", ["-vf", f"{vf},fps='min(30,source_fps)'", "-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p", "-b:v", "0",
                              "-crf", "32", "-deadline", "realtime", "-cpu-used", "8", "-c:a", "libopus", "-b:a", "128k"]
    else:
        out, args = ".mp4", ["-vf", f"{vf},fps='min(30,source_fps)'", "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                             "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart"]
    target = _unique(target_dir, stem, out)
    tmp = target.with_name(target.stem + ".tmp" + out)
    dec = ["-c:v", "libvpx-vp9"] if ext == ".webm" and info["alpha"] and info["codec"] == "vp9" else \
          ["-c:v", "libvpx"] if ext == ".webm" and info["alpha"] else []
    cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *dec, "-i", str(src), *args, str(tmp)]
    result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                            creationflags=_no_window_flags(), timeout=1800)
    if result.returncode != 0 or not tmp.is_file() or tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        log(f"Convertir animación: {result.stderr.strip()[-400:]}")
        raise ValueError("No pude convertir esa animación. Prueba con otro archivo (MP4, WebM, GIF o WebP).")
    tmp.replace(target)
    return target


def _unique(folder: Path, stem: str, ext: str) -> Path:
    target, n = folder / f"{stem}{ext}", 2
    while target.exists():
        target = folder / f"{stem} ({n}){ext}"
        n += 1
    return target


def _copy_unique(src: Path, folder: Path, stem: str, ext: str) -> Path:
    same = folder / f"{stem}{ext}"
    if same.exists() and same.stat().st_size == src.stat().st_size:
        return same
    target = _unique(folder, stem, ext)
    shutil.copy2(src, target)
    return target


def pick_anim(multi: bool = False) -> list[str]:
    return _pick_file({"en": "Choose your animation", "pt": "Escolha sua animação", "zh": "选择你的动画"}.get(ui_lang(), "Elige tu animación"),
                      {"en": "Animations and videos", "pt": "Animações e vídeos", "zh": "动画和视频"}.get(ui_lang(), "Animaciones y videos"),
                      IMPORT_EXTS, Path.home() / "Videos", multi=multi) or []


def _pick_file(title: str, kind: str, exts, folder: Path, multi: bool = False) -> list[str]:
    if not IS_WINDOWS:
        return []
    patterns = ";".join("*" + ext for ext in sorted(exts))
    q = lambda text: str(text).replace(chr(39), chr(39) * 2)  # noqa: E731
    script = (
        "Add-Type -AssemblyName System.Windows.Forms;"
        "$owner = New-Object System.Windows.Forms.Form -Property @{TopMost=$true; ShowInTaskbar=$false; Opacity=0; StartPosition='CenterScreen'}; $owner.Show(); $owner.Activate();"
        "$d = New-Object System.Windows.Forms.OpenFileDialog;"
        f"$d.Title = '{q(title)}';"
        f"$d.Filter = '{q(kind)}|{patterns}|*.*|*.*';"
        f"$d.InitialDirectory = '{q(folder)}';"
        f"$d.Multiselect = ${'true' if multi else 'false'};"
        "if ($d.ShowDialog($owner) -eq 'OK') { [Console]::OutputEncoding = [Text.Encoding]::UTF8; $d.FileNames }"
    )
    with PICK_LOCK:
        result = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", script], capture_output=True, text=True,
                                encoding="utf-8", errors="replace", creationflags=_no_window_flags(), timeout=600)
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def import_anim(path: Path) -> str:
    """Traer una animación o video del streamer a su carpeta de animaciones, ya convertida."""
    ext = path.suffix.lower()
    if ext not in IMPORT_EXTS:
        raise ValueError("Ese archivo no es una animación compatible (GIF, WebP, PNG, WebM, MP4).")
    if path.stat().st_size > 500 * 1024 * 1024:
        raise ValueError("La animación pesa más de 500 MB; usa una más corta o más ligera.")
    ANIM_USER.mkdir(parents=True, exist_ok=True)
    if path.parent.resolve() == ANIM_USER.resolve() and ext in ANIM_EXTS:
        return path.name
    safe = re.sub(r"[^\w\-. ()]+", "_", path.stem)[:60].replace("-parte-", "-").strip() or "animacion"
    return convert_anim(path, ANIM_USER, safe).name


PICKED: dict[str, list[str]] = {}  # archivos elegidos en el explorador, esperando convertirse


def sound_bank() -> list[dict]:
    with contextlib.suppress(OSError, ValueError):
        return json.loads((SOUND_BANK / "sonidos.json").read_text(encoding="utf-8"))
    return []


def import_sound(path: Path) -> dict:
    if path.suffix.lower() not in SOUND_EXTS:
        raise ValueError("Ese archivo no es un sonido compatible (mp3, wav, ogg, m4a…).")
    if path.stat().st_size > 30 * 1024 * 1024:
        raise ValueError("El sonido pesa más de 30 MB; usa uno más corto.")
    SOUNDS_DIR.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^\w\-. ()]+", "_", path.stem)[:60] or "sonido"
    target = SOUNDS_DIR / f"{safe}{path.suffix.lower()}"
    n = 2
    while target.exists() and target.stat().st_size != path.stat().st_size:
        target = SOUNDS_DIR / f"{safe} ({n}){path.suffix.lower()}"
        n += 1
    if not target.exists():
        shutil.copy2(path, target)
    return {"file": target.name, "name": path.stem}


def open_in_explorer(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if IS_WINDOWS:
        os.startfile(str(path))  # type: ignore[attr-defined]
    elif shutil.which("xdg-open"):
        subprocess.Popen(["xdg-open", str(path)])


# ---------------------------------------------------------------------------
# Ventana
# ---------------------------------------------------------------------------
def _app_browser() -> str | None:
    if not IS_WINDOWS:
        return shutil.which("chromium") or shutil.which("google-chrome")
    bases = [os.environ.get(name) for name in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")]
    for rel in (Path("Microsoft/Edge/Application/msedge.exe"), Path("Google/Chrome/Application/chrome.exe")):
        for base in bases:
            if base and (Path(base) / rel).is_file():
                return str(Path(base) / rel)
    return None


# 6.0.0: navegadores instalados para «Abrir enlaces en:» (⚙ Ajustes)
BROWSERS = [  # (id, nombre, exe en «App Paths», rutas típicas relativas a ProgramFiles / ProgramFiles(x86) / LOCALAPPDATA)
    ("brave", "Brave", "brave.exe", ["BraveSoftware/Brave-Browser/Application/brave.exe"]),
    ("chrome", "Google Chrome", "chrome.exe", ["Google/Chrome/Application/chrome.exe"]),
    ("edge", "Microsoft Edge", "msedge.exe", ["Microsoft/Edge/Application/msedge.exe"]),
    ("firefox", "Mozilla Firefox", "firefox.exe", ["Mozilla Firefox/firefox.exe"]),
    ("opera", "Opera", "opera.exe", ["Programs/Opera/opera.exe", "Programs/Opera/launcher.exe"]),
    ("operagx", "Opera GX", "", ["Programs/Opera GX/opera.exe", "Programs/Opera GX/launcher.exe"]),
    ("vivaldi", "Vivaldi", "vivaldi.exe", ["Vivaldi/Application/vivaldi.exe"]),
]


def find_browsers() -> list[dict]:
    """Los navegadores que hay en esta computadora (solo Windows)."""
    if not IS_WINDOWS:
        return []
    bases = [os.environ.get(n) for n in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")]
    found = []
    for bid, name, exe, rels in BROWSERS:
        path = ""
        for rel in rels:
            for base in bases:
                if base and (Path(base) / rel).is_file():
                    path = str(Path(base) / rel)
                    break
            if path:
                break
        if not path and exe:
            with contextlib.suppress(Exception):
                import winreg
                for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                    with contextlib.suppress(OSError), winreg.OpenKey(root, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe}") as key:
                        val = winreg.QueryValue(key, None)
                        if val and Path(val.strip('"')).is_file():
                            path = val.strip('"')
                            break
        if path:
            found.append({"id": bid, "name": name, "path": path})
    return found


def open_link(url: str) -> None:
    """Abrir un enlace: en el navegador que eligió la persona, o en el predeterminado de Windows."""
    want = CONFIG.get("link_browser") or ""
    if want:
        b = next((x for x in find_browsers() if x["id"] == want), None)
        if b:
            with contextlib.suppress(OSError):
                subprocess.Popen([b["path"], url], close_fds=True)
                return
    if IS_WINDOWS:
        os.startfile(url)  # type: ignore[attr-defined]  # el navegador predeterminado de Windows
    else:
        webbrowser.open(url)


def _instance_alive(port: int, timeout: float = 4.0) -> bool:
    """¿El EC-Tok que ya está abierto responde? (Si se trabó, no contesta.)"""
    import urllib.request

    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=timeout) as r:  # noqa: S310
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def _close_stale_instances() -> int:
    """6.6.0: cerrar a la fuerza las copias de EC-Tok que quedaron abiertas por detrás (todas menos esta)."""
    if not IS_WINDOWS:
        return 0
    import csv
    import io
    import subprocess

    exe = Path(sys.executable).name if getattr(sys, "frozen", False) else "ectok.exe"
    me, flags = os.getpid(), getattr(subprocess, "CREATE_NO_WINDOW", 0)
    closed = 0
    try:
        out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {exe}", "/FO", "CSV", "/NH"], capture_output=True, text=True,
                             timeout=10, creationflags=flags).stdout
        for row in csv.reader(io.StringIO(out)):
            if len(row) > 1 and row[0].lower() == exe.lower() and row[1].isdigit() and int(row[1]) != me:
                r = subprocess.run(["taskkill", "/PID", row[1], "/T", "/F"], capture_output=True, timeout=10, creationflags=flags)
                closed += r.returncode == 0
    except Exception as exc:  # noqa: BLE001
        log(f"No pude cerrar las copias trabadas de EC-Tok: {exc}")
    return closed


def open_app_window(url: str, size: str = "1180,860") -> None:
    browser = _app_browser()
    if browser:
        with contextlib.suppress(OSError):
            # Sin «autoplay policy»: la ventana tiene que poder sonar alertas y leer el chat sin que des clic.
            subprocess.Popen([browser, f"--app={url}", f"--window-size={size}",
                              "--autoplay-policy=no-user-gesture-required"], close_fds=True)
            return
    webbrowser.open(url)


CONSOLE_TITLE = "🎛 EC-Tok"  # la consola siempre se titula así (en cualquier idioma)
SONGS_TITLE = "🎵 EC-Tok"
GAME_TITLE = "🎮 EC-Tok"  # 6.2.0: la ventanita del juego 1 vs 1  # 5.7.2: la ventanita de canciones pedidas (para ponerla «siempre encima»)


def set_topmost(title_prefix: str, on: bool) -> int:
    """Poner (o quitar) «siempre encima» a las ventanas cuyo título empieza así. Solo Windows."""
    if not IS_WINDOWS:
        return 0
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    # Tipos explícitos: sin ellos, en Windows de 64 bits HWND_TOPMOST (-1) y los HWND grandes no llegaban bien
    # y la ventana nunca quedaba «siempre encima».
    proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [proc, wintypes.LPARAM]
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
    user32.SetWindowPos.restype = wintypes.BOOL
    found: list = []

    @proc
    def each(hwnd, _lparam):
        length = user32.GetWindowTextLengthW(hwnd)
        if length and user32.IsWindowVisible(hwnd):
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value
            if title.startswith(title_prefix) or title.startswith(title_prefix.split(" ", 1)[-1] + " · "):
                found.append(hwnd)
        return True

    user32.EnumWindows(each, 0)
    insert = wintypes.HWND(-1 if on else -2)  # HWND_TOPMOST / HWND_NOTOPMOST
    done = 0
    for hwnd in found:  # SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE
        if user32.SetWindowPos(hwnd, insert, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010):
            done += 1
    return done


# ---------------------------------------------------------------------------
# Servidor HTTP
# ---------------------------------------------------------------------------
LAST_PING = time.time()
LAST_LOAD = 0.0  # última vez que una ventana cargó la página (al abrirse o recargarse)
IDLE_EXIT_SECONDS = 120


class Handler(BaseHTTPRequestHandler):
    port = DEFAULT_PORT
    server_version = "EC-Tok"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:  # noqa: ANN002
        text = fmt % args
        if any(x in text for x in ("/api/ping", "/api/stream", "/api/console/ontop", "/api/tts", "/sound/", "/img/", "/anim/", '"GET /overlay', "/api/state")):
            return
        log("HTTP " + text)

    def end_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        path = urlsplit(self.path).path
        # Los videos de animación se pueden guardar en caché: así arrancan al instante y no se traban.
        self.send_header("Cache-Control", "max-age=86400" if path.startswith("/anim/") and path.lower().endswith(".webm") else "no-store")
        super().end_headers()

    def _local_request(self, overlay_ok: bool = False) -> bool:
        try:
            if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                return False
        except ValueError:
            return False
        host = (urlsplit("//" + (self.headers.get("Host") or "")).hostname or "").lower()
        return host in LOCAL_HOSTS or (overlay_ok and host in OVERLAY_HOSTS)

    def _overlay_path(self) -> bool:
        path = urlsplit(self.path).path
        return path in OVERLAY_PATHS or path.startswith(OVERLAY_PREFIXES)

    def _same_origin_post(self) -> bool:
        if not self.headers.get("Content-Type", "").lower().startswith("application/json"):
            return False
        origin = self.headers.get("Origin")
        if not origin:
            return True
        parts = urlsplit(origin)
        return (parts.hostname or "").lower() in LOCAL_HOSTS and parts.port == self.port

    def send_json(self, data: object, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path: Path, data: bytes | None = None) -> None:
        data = path.read_bytes() if data is None else data
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        if path.suffix == ".html":
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; img-src 'self' https: data:; media-src 'self' blob:; "
                             "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; connect-src 'self'")
        self.end_headers()
        self.wfile.write(data)

    def read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length > 2 * 1024 * 1024:
            raise ValueError("demasiado grande")
        data = json.loads(self.rfile.read(length) or b"{}")
        if not isinstance(data, dict):
            raise ValueError("JSON inválido")
        return data

    # ---------- GET ----------
    def do_GET(self) -> None:  # noqa: N802
        global LAST_PING
        if not self._local_request(overlay_ok=self._overlay_path()):
            self.send_error(403)
            return
        parts = urlsplit(self.path)
        path, query = parts.path, parse_qs(parts.query)
        if path in ("/", "/index.html"):
            global LAST_LOAD
            LAST_LOAD = time.time()
            html = (WEB_ROOT / "index.html").read_text(encoding="utf-8").replace('<html lang="es">', f'<html lang="{ui_lang()}">', 1)
            self.send_file(WEB_ROOT / "index.html", html.encode("utf-8"))
        elif path in ("/overlay", "/overlay.html"):
            if query.get("w", [""])[0] == "fx":  # 👻 efectos: su propia página (WebGL)
                self.send_file(WEB_ROOT / "efectos.html")
            else:
                self.send_file(WEB_ROOT / "overlay.html")
        elif path == "/fx.js":
            self._send_bytes(WEB_ROOT / "fx.js", "text/javascript; charset=utf-8")
        elif path == "/historial.json":  # 📜 las últimas 4 versiones (tools/build_history.py)
            self._send_bytes(WEB_ROOT / "historial.json", "application/json; charset=utf-8")
        elif path == "/guia.js":  # 📘 Cómo empezar (los 4 idiomas)
            self._send_bytes(WEB_ROOT / "guia.js", "text/javascript; charset=utf-8")
        elif path == "/overlay-worker.js":
            self._send_bytes(WEB_ROOT / "overlay-worker.js", "text/javascript; charset=utf-8")
        elif path in ("/canciones", "/canciones.html"):  # 🎵 la lista de canciones pedidas en su ventanita flotante
            html = (WEB_ROOT / "canciones.html").read_text(encoding="utf-8").replace('<html lang="es">', f'<html lang="{ui_lang()}">', 1)
            self.send_file(WEB_ROOT / "canciones.html", html.encode("utf-8"))
        elif path == "/api/browsers":  # 🔗 navegadores instalados (para «Abrir enlaces en:»)
            self.send_json({"browsers": [{"id": b["id"], "name": b["name"]} for b in find_browsers()], "current": CONFIG.get("link_browser", "")})
        elif path == "/api/songs/state":
            self.send_json({"songs": SONGS, "cfg": CONFIG["songs"], "lang": ui_lang(), "version": APP_VERSION})
        elif path in ("/consola", "/consola.html"):
            html = (WEB_ROOT / "consola.html").read_text(encoding="utf-8").replace('<html lang="es">', f'<html lang="{ui_lang()}">', 1)
            self.send_file(WEB_ROOT / "consola.html", html.encode("utf-8"))
        elif path.startswith("/fonts/") and re.fullmatch(r"/fonts/[\w.-]+\.ttf", path):  # Cinzel (OFL): los títulos épicos
            target = WEB_ROOT / "fonts" / path.rsplit("/", 1)[-1]
            if target.is_file():
                self._send_bytes(target, "font/ttf")
            else:
                self.send_error(404)
        elif path.startswith("/img/") and re.fullmatch(r"/img/[\w.-]+", path):
            target = WEB_ROOT / "img" / path.rsplit("/", 1)[-1]
            if target.is_file():
                self.send_file(target)
            else:
                self.send_error(404)
        elif path.startswith(("/metas/", "/mis-metas/")):
            target = action_image_path(("b/" if path.startswith("/metas/") else "u/") + unquote(path.rsplit("/", 1)[-1]))
            if target:
                self._send_bytes(target, mimetypes.guess_type(target.name)[0] or "image/png")
            else:
                self.send_error(404)
        elif path == "/api/actions/images":
            self.send_json({"ok": True, **action_images()})
        elif path.startswith("/juego/foto/"):  # 🎮 fotos de los jugadores
            name = Path(unquote(path.rsplit("/", 1)[-1])).name
            target = GAME_DIR / name
            if name and target.is_file() and target.suffix.lower() in DANCE_IMG_EXTS:
                self._send_bytes(target, mimetypes.guess_type(target.name)[0] or "image/png")
            else:
                self.send_error(404)
        elif path in ("/juego", "/juego.html"):  # 🎮 la ventanita flotante del juego
            html = (WEB_ROOT / "juego.html").read_text(encoding="utf-8").replace('<html lang="es">', f'<html lang="{ui_lang()}">', 1)
            self.send_file(WEB_ROOT / "juego.html", html.encode("utf-8"))
        elif path == "/api/game/state":
            self.send_json({"game": game_payload(), "cfg": CONFIG["game"], "lang": ui_lang(), "version": APP_VERSION})
        elif path.startswith(("/baile/foto/", "/baile/logo/")):  # 💃 fotos de las bailarinas y el logotipo
            name = unquote(path.rsplit("/", 1)[-1])
            target = dance_photo_path(name) if path.startswith("/baile/foto/") else dance_logo_path(name)
            if target:
                self._send_bytes(target, mimetypes.guess_type(target.name)[0] or "image/png")
            else:
                self.send_error(404)
        elif path == "/api/dance":
            self.send_json({"ok": True, "dance": dance_payload(), "gifts": action_images()["tiktok"]})
        elif path.startswith("/anim/"):
            target = anim_path(unquote(path[len("/anim/"):]))
            if target:
                self._send_bytes(target, ANIM_EXTS[target.suffix.lower()])
            else:
                self.send_error(404)
        elif path == "/api/animations":
            self.send_json({"ok": True, "animations": list_animations()})
        elif path.startswith("/sound/"):
            self._send_sound(unquote(path[len("/sound/"):]))
        elif path == "/api/console":  # la consola flotante (no cuenta como «ventana abierta» para el actualizador)
            self.send_json({"console": CONFIG["console"], "audio": CONFIG["audio"], "lang": ui_lang(), "version": APP_VERSION})
        elif path == "/api/info":
            LAST_PING = time.time()
            self.send_json({"version": APP_VERSION, "build_date": BUILD_DATE, "config": CONFIG, "brb": BRB, "soon": soon_payload(), "songs": SONGS, "aliases": aliases_payload(),
                            "animations": list_animations(), "sound_bank": sound_bank(), "my_sounds": my_sounds(),
                            "live": LIVE.public(CONFIG["top"]["count"]), "port": self.port,
                            "recent": list(LIVE.recent)[-60:]})
        elif path == "/api/likers":  # 5.6.0: todos los que dieron likes (con búsqueda), solo para la ventana
            self.send_json(LIVE.stats.likers_list((query.get("q") or [""])[0][:60]))
        elif path == "/api/overlay":
            if query.get("here") == ["brb"]:  # la fuente propia de «Ya regresamos» avisa que está abierta
                BRB_SEEN["t"] = time.time()
                self.send_json({"ok": True})
                return
            if query.get("here") == ["soon"]:  # 🚀 la fuente de «Ya casi iniciamos» avisa que está abierta
                SOON_SEEN["t"] = time.time()
                self.send_json({"ok": True})
                return
            if query.get("ping") == ["1"]:  # 4.9.0: el vigilante de las fuentes solo pregunta la versión
                self.send_json({"version": APP_VERSION})
                return
            self.send_json(overlay_payload())
        elif path == "/api/state":
            LAST_PING = time.time()
            self.send_json(LIVE.public(CONFIG["top"]["count"]))
        elif path == "/api/ping":
            LAST_PING = time.time()
            self.send_json({"ok": True})
        elif path == "/api/stream":
            self._stream(query.get("who", ["panel"])[0][:20])
        elif path == "/api/update":
            UPDATER.check()  # si ya pasó una hora desde la última vez, vuelve a buscar (la ventana pregunta cada 10 min)
            self.send_json(UPDATER.public())
        else:
            self.send_json({"ok": False, "error": "No encontrado."}, 404)

    def _stream(self, who: str) -> None:
        """Eventos en tiempo real (la conexión se queda abierta)."""
        global LAST_PING
        sid, q = BUS.subscribe(who)
        if who == "overlay-brb":
            BUS.emit(new_event("brb", brb=brb_payload()))
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.close_connection = True
            self.wfile.write(b"retry: 2000\n\n")
            # La versión que está corriendo: si la ventana o un overlay traen otra (se actualizó EC-Tok), se recargan solos.
            self.wfile.write(f"data: {json.dumps(new_event('hello', version=APP_VERSION))}\n\n".encode("utf-8"))
            self.wfile.flush()
            # La fuente de «Ya regresamos» se revisa seguido: si la quitan de LIVE Studio, que vuelva a salir en la
            # de animaciones en segundos (no hasta que falle un envío).
            watch = who == "overlay-brb"
            last_write = time.time()
            while True:
                try:
                    event = q.get(timeout=3 if watch else 15)
                    payload = json.dumps(event, ensure_ascii=False)
                    self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                except queue.Empty:
                    if watch and _peer_closed(self.connection):
                        break
                    if watch and time.time() - last_write < 15:
                        continue
                    self.wfile.write(b": sigo aqui\n\n")
                self.wfile.flush()
                last_write = time.time()
                if who == "panel":  # solo la ventana de EC-Tok cuenta como «ventana abierta» (no los overlays de LIVE Studio)
                    LAST_PING = last_write
        except (ConnectionError, OSError):
            pass
        finally:
            BUS.unsubscribe(sid)
            if who == "overlay-brb":
                BUS.emit(new_event("brb", brb=brb_payload()))

    def _send_bytes(self, target: Path, ctype: str) -> None:
        size = target.stat().st_size
        start, end = 0, size - 1
        rng = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", "").strip())
        if rng and size and (rng.group(1) or rng.group(2)):  # los videos piden por pedazos
            if rng.group(1):
                start = int(rng.group(1))
                end = min(int(rng.group(2)), size - 1) if rng.group(2) else size - 1
            else:
                start = max(0, size - int(rng.group(2)))
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        with contextlib.suppress(ConnectionError, OSError), target.open("rb") as fh:
            fh.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = fh.read(min(256 * 1024, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    def _send_sound(self, name: str) -> None:
        target = SOUNDS_DIR / Path(name).name
        if not target.is_file():
            target = SOUND_BANK / Path(name).name  # los de fábrica
        if not target.is_file() or target.suffix.lower() not in SOUND_EXTS:
            self.send_error(404)
            return
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", mimetypes.guess_type(target.name)[0] or "audio/mpeg")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    # ---------- POST ----------
    def do_POST(self) -> None:  # noqa: N802
        global CONFIG
        if not self._local_request() or not self._same_origin_post():
            self.send_error(403)
            return
        try:
            data = self.read_json()
        except (ValueError, json.JSONDecodeError):
            self.send_json({"ok": False, "error": "Solicitud inválida."}, 400)
            return
        path = urlsplit(self.path).path
        if path == "/api/settings":
            old_users = {d["id"]: d.get("user") for d in CONFIG["dance"]["dancers"]}
            CONFIG = clean_config(data)
            save_config(CONFIG)
            for d in CONFIG["dance"]["dancers"]:  # 💃 @ nuevo: traer su foto de perfil
                if d.get("user") and (d["user"] != old_users.get(d["id"]) or not d.get("photo")) and not d.get("photo"):
                    threading.Thread(target=fetch_dancer_profile, args=(d["id"],), daemon=True).start()
            dance_emit()
            gm_emit()  # 🎮 la fuente del juego se viste con los cambios
            HOTKEYS.refresh()
            ectok_live.LANG["value"] = ui_lang()
            ectok_live.LIVE_LANG["value"] = CONFIG["language"]
            BUS.emit(new_event("config", overlay=overlay_payload()))
            self.send_json({"ok": True, "config": CONFIG})
        elif path == "/api/gifts/refresh":  # 🔄 actualizar la lista de regalos con la del live conectado
            try:
                n = LIVE.refresh_gifts()
            except (ValueError, TimeoutError, concurrent.futures.TimeoutError) as exc:
                self.send_json({"ok": False, "error": str(exc) or "TikTok no contestó. Intenta otra vez en un momento."}, 400)
                return
            except Exception:  # noqa: BLE001
                self.send_json({"ok": False, "error": "TikTok no mandó la lista de regalos. Intenta otra vez en un momento."}, 400)
                return
            self.send_json({"ok": True, "count": n})
        elif path == "/api/dance/action":  # 💃 botones del live de baile (lo mismo que sus teclas)
            err = dance_action(str(data.get("action") or ""), str(data.get("id") or ""), str(data.get("resolve") or ""))
            if err.startswith("ASK:"):  # hay una batalla o un turno a medias: que el operador decida
                self.send_json({"ok": True, "ask": err, "dance": dance_payload()})
                return
            self.send_json({"ok": not err, "error": err, "dance": dance_payload()}, 200 if not err else 400)
        elif path == "/api/dance/test":  # 🧪 mandar de prueba el regalo de una bailarina (pasa por el mismo camino que uno real)
            x = next((d for d in CONFIG["dance"]["dancers"] if d["id"] == data.get("id")), None)
            name = (x.get("battle_gift") or x.get("gift")) if x and data.get("battle") else (x or {}).get("gift")
            if not name:
                self.send_json({"ok": False, "error": "Esa bailarina todavía no tiene regalo."}, 400)
                return
            each = _gift_coins(name) or 1
            fan = random.choice(ectok_live.TEST_USERS)
            LIVE.push(new_event("gift", user={"id": fan.replace(" ", "_").lower(), "name": fan, "avatar": ""}, test=True,
                                gift={"name": name, "count": 1, "diamonds": each, "total": each, "image": _gift_url(name)}))
            self.send_json({"ok": True})
        elif path == "/api/dance/photo":  # 💃 la foto de una bailarina: subirla tú o volver a traerla de TikTok
            x = next((d for d in CONFIG["dance"]["dancers"] if d["id"] == data.get("id")), None)
            if not x:
                self.send_json({"ok": False, "error": "Solicitud inválida."}, 400)
                return
            if data.get("tiktok"):
                x["photo"] = ""
                threading.Thread(target=fetch_dancer_profile, args=(x["id"],), daemon=True).start()
                self.send_json({"ok": True, "config": CONFIG})
                return
            files = _pick_file({"en": "Choose her photo", "pt": "Escolha a foto dela", "zh": "选择她的照片"}.get(ui_lang(), "Elige su foto"),
                               {"en": "Images", "pt": "Imagens", "zh": "图片"}.get(ui_lang(), "Imágenes"), DANCE_IMG_EXTS, Path.home() / "Pictures")
            if files:
                src = Path(files[0])
                if src.suffix.lower() not in DANCE_IMG_EXTS or src.stat().st_size > 20 * 1024 * 1024:
                    self.send_json({"ok": False, "error": "Esa imagen no es compatible (PNG, WebP, JPG o GIF, menos de 20 MB)."}, 400)
                    return
                DANCE_PHOTOS.mkdir(parents=True, exist_ok=True)
                target = DANCE_PHOTOS / f"{x['id']}-{int(time.time())}{src.suffix.lower()}"
                shutil.copy2(src, target)
                x["photo"] = target.name
                save_config(CONFIG)
                BUS.emit(new_event("config", overlay=overlay_payload()))
                dance_emit()
            self.send_json({"ok": True, "config": CONFIG})
        elif path == "/api/dance/logo":  # 💃 el logotipo del live (se copia a la carpeta de EC-Tok)
            files = _pick_file({"en": "Choose your logo", "pt": "Escolha seu logotipo", "zh": "选择你的标志"}.get(ui_lang(), "Elige tu logotipo"),
                               {"en": "Images", "pt": "Imagens", "zh": "图片"}.get(ui_lang(), "Imágenes"), DANCE_IMG_EXTS, Path.home() / "Pictures")
            if files:
                src = Path(files[0])
                if src.suffix.lower() not in DANCE_IMG_EXTS or src.stat().st_size > 30 * 1024 * 1024:
                    self.send_json({"ok": False, "error": "Esa imagen no es compatible (PNG, WebP, JPG o GIF, menos de 30 MB)."}, 400)
                    return
                DANCE_DIR.mkdir(parents=True, exist_ok=True)
                old = dance_logo_path(CONFIG["dance"]["logo"].get("file"))
                target = DANCE_DIR / f"logo-{int(time.time())}{src.suffix.lower()}"
                shutil.copy2(src, target)
                CONFIG["dance"]["logo"]["file"] = target.name
                save_config(CONFIG)
                if old and old != target:
                    with contextlib.suppress(OSError):
                        old.unlink()  # el logotipo anterior era una copia de EC-Tok (tu archivo original no se toca)
                BUS.emit(new_event("config", overlay=overlay_payload()))
                dance_emit()
            self.send_json({"ok": True, "config": CONFIG})
        elif path == "/api/connect":
            username = _text(data.get("username"), CONFIG["username"], 60).strip().lstrip("@")
            try:
                CONFIG["username"] = username
                save_config(CONFIG)
                LIVE.connect(username, CONFIG.get("euler_key") or "")
                self.send_json({"ok": True, "live": LIVE.public(CONFIG["top"]["count"])})
            except ValueError as exc:
                self.send_json({"ok": False, "error": str(exc)}, 400)
        elif path == "/api/disconnect":
            threading.Thread(target=LIVE.disconnect, daemon=True).start()
            self.send_json({"ok": True})
        elif path == "/api/test":
            event = test_event(str(data.get("type") or "gift"), str(data.get("gift") or ""))
            if event.get("type") == "comment" and data.get("text"):
                event["text"] = _text(data.get("text"), "", 300)  # 🧪 un comentario con el texto que tú quieras (p. ej. pedir una canción)
            LIVE.push(event)
            self.send_json({"ok": True, "event": event})
        elif path == "/api/tts":  # la voz como WAV, para reproducirla por la salida elegida
            try:
                wav = VOICE.speak_to_file(_text(data.get("text"), "", 600), _text(data.get("voice"), "", 120),
                                          _text(data.get("lang"), "", 20), float(_num(data.get("rate"), 1, 0.1, 10)),
                                          float(_num(data.get("pitch"), 1, 0, 2)), float(_num(data.get("volume"), 1, 0, 1)))
            except Exception as exc:  # noqa: BLE001
                self.send_json({"ok": False, "error": str(exc)[:300]}, 500)
                return
            try:
                body = wav.read_bytes()
            finally:
                with contextlib.suppress(OSError):
                    wav.unlink()
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/tts/voices":
            try:
                self.send_json({"ok": True, "voices": VOICE.voices()})
            except Exception as exc:  # noqa: BLE001
                self.send_json({"ok": False, "error": str(exc)[:300]}, 500)
        elif path == "/api/sim/start":
            mode = data.get("mode") if data.get("mode") in ("live", "dance", "both") else "live"
            items = Simulator.clean(data.get("items")) if mode != "dance" else []
            dance = None
            if mode != "live":  # 💃 la prueba del live de baile
                raw = data.get("dance") if isinstance(data.get("dance"), dict) else {}
                n = int(_num(raw.get("dancers"), 4, 0, 6))
                if n == 1:
                    n = 2
                if not n and not [x for x in CONFIG["dance"]["dancers"] if x.get("on") and x.get("gift") and (x.get("user") or x.get("label"))]:
                    self.send_json({"ok": False, "error": "Tus bailarinas todavía no tienen regalo: elige «bailarinas de prueba» o configúralas en 🔴 En vivo."}, 400)
                    return
                dance = {"dancers": n, "battle": raw.get("battle") is not False, "solo": raw.get("solo") is not False,
                         "clock": raw.get("clock") is not False, "every": _num(raw.get("every"), 2, 0.5, 60)}
            if not items and not dance:
                self.send_json({"ok": False, "error": "Prende al menos una simulación."}, 400)
                return
            SIM.start(items, 5, dance)  # se detiene sola a los 5 minutos, por si se te olvida
            self.send_json({"ok": True, "sim": SIM.public()})
        elif path == "/api/sim/stop":
            SIM.stop(bool(data.get("restore")), data.get("finish") is not False)
            self.send_json({"ok": True, "sim": SIM.public(), "live": LIVE.public(CONFIG["top"]["count"])})
        elif path == "/api/sim/status":
            self.send_json({"ok": True, "sim": SIM.public(), "live_state": LIVE.state})
        elif path == "/api/reset-stats":
            LIVE.stats.reset()
            BUS.emit(new_event("stats_reset"))
            self.send_json({"ok": True, "live": LIVE.public(CONFIG["top"]["count"])})
        elif path == "/api/anim/play":
            file = Path(str(data.get("file") or "")).name
            if not anim_path(file):
                self.send_json({"ok": False, "error": "No encontré esa animación."}, 404)
                return
            a = CONFIG["anims"]
            sample = {"name": _text(data.get("who"), "", 40), "avatar": ""} if data.get("who") else None
            trig = _text(data.get("trigger"), "", 20)
            fake = {"type": {"any_gift": "gift", "min_diamonds": "gift", "likes": "like"}.get(trig, trig),
                    "milestone": int(_num(data.get("every"), 0, 0, 10_000_000)) if trig == "user_likes" else 0,
                    "user": sample or {}, "gift": {"name": _text(data.get("caption"), "", 40) or "Heart Me", "count": 1, "total": 1}}
            label = _text(data.get("label"), "", 30)
            sign = sign_text(_text(data.get("text"), "", 120) or (label if data.get("quick") else ""), fake, bool(sample))
            BUS.emit(anim_event(file, float(_num(data.get("seconds"), a["quick_seconds"], 1, 30)),
                                int(_num(data.get("size"), a["quick_size"], 10, 100)), label, manual=True,
                                who=sample, caption=_text(data.get("caption"), "", 40), sign=sign) | {"preview": bool(data.get("preview"))})
            self.send_json({"ok": True})
        elif path == "/api/mvp/test":  # 👑 ▶ cómo se ve la animación de ese donador
            rule = next((r for r in CONFIG["anims"].get("mvp", []) if r["id"] == data.get("id")), None)
            if not rule or not anim_path(rule.get("file") or ""):
                self.send_json({"ok": False, "error": "No encontré esa animación."}, 404)
                return
            handle = rule["user"].lstrip("@") or "usuario"
            gift = rule["gift"] if rule["trigger"] == "gift" and rule["gift"] else "Galaxy"
            fake = {"type": "gift", "user": {"id": handle, "name": "@" + handle, "avatar": ""},
                    "gift": {"name": gift, "label": gift_label(gift), "count": 1, "total": rule["min_diamonds"] if rule["trigger"] == "min_diamonds" else 1000}}
            BUS.emit(mvp_event(rule, fake) | {"preview": bool(data.get("preview"))})
            self.send_json({"ok": True})
        elif path == "/api/quick/fire":
            err = fire_button(_text(data.get("kind"), "", 10), _text(data.get("id"), "", 20), bool(data.get("preview")))
            self.send_json({"ok": not err, "error": err}, 404 if err else 200)
        elif path == "/api/hotkeys":
            self.send_json({"ok": True, **HOTKEYS.status()})
        elif path == "/api/brb":
            set_brb(bool(data.get("on")))
            self.send_json({"ok": True, "brb": BRB})
        elif path == "/api/songs/done":  # ✅ ya la tocó (o la está tocando): sale de la lista
            SONGS[:] = [x for x in SONGS if x["id"] != data.get("id")]
            songs_save(); songs_emit()
            self.send_json({"ok": True, "songs": SONGS})
        elif path == "/api/songs/clear":
            SONGS.clear(); songs_save(); songs_emit()
            self.send_json({"ok": True, "songs": SONGS})
        elif path == "/api/songs/move":  # ⬆ subir una canción en la fila
            i = next((n for n, x in enumerate(SONGS) if x["id"] == data.get("id")), -1)
            if i > 0:
                SONGS[i - 1], SONGS[i] = SONGS[i], SONGS[i - 1]
                songs_save(); songs_emit()
            self.send_json({"ok": True, "songs": SONGS})
        elif path == "/api/songs/add":  # ➕ la agrega el streamer (o 🧪 una de prueba)
            if data.get("test"):
                song, artist = random.choice([("Tití Me Preguntó", "Bad Bunny"), ("La Bachata", "Manuel Turizo"), ("Ella Baila Sola", "Eslabón Armado"),
                                              ("Flowers", "Miley Cyrus"), ("Despacito", "Luis Fonsi"), ("Shakira: Bzrp Music Sessions, Vol. 53", "Bizarrap"),
                                              ("Amorfoda", "Bad Bunny"), ("Monotonía", "Shakira"), ("Hey Mor", "Ozuna"), ("Provenza", "Karol G")])
                user = {"id": f"t{random.randint(1, 9999)}", "name": random.choice(ectok_live.TEST_USERS), "avatar": ""}
                why = song_add(song, artist, user)
            else:
                got = song_split(_text(data.get("text"), "", 160)) if data.get("text") else (_text(data.get("song"), "", 80).strip(), _text(data.get("artist"), "", 60).strip())
                song, artist = got or ("", "")
                why = song_add(song, artist, {"name": _text(data.get("user"), "", 40)}, by_host=True) if song else "empty"
            self.send_json({"ok": not why, "why": why, "songs": SONGS})
        elif path == "/api/goal/test":  # ▶ probar el festejo de una meta (sin cambiar los números del live)
            g = next((x for x in CONFIG["goals"] if x["id"] == data.get("id")), None)
            if g:
                BUS.emit(new_event("goal_test", id=g["id"]))
                if g.get("anim", True):
                    file = g.get("anim_file") or GOAL_FX
                    if not anim_path(file):
                        file = GOAL_FX if anim_path(GOAL_FX) else GOAL_FX_FALLBACK
                    if anim_path(file):
                        BUS.emit(anim_event(file, 7, 90) | {"goalfx": True})
            self.send_json({"ok": bool(g)})
        elif path == "/api/soon":
            set_soon(bool(data.get("on")))
            self.send_json({"ok": True, "soon": soon_payload()})
        elif path == "/api/anims/open":
            open_in_explorer(ANIM_USER)
            self.send_json({"ok": True})
        elif path == "/api/sound/delete":
            # Solo los tuyos (tu carpeta de sonidos); los del banco de EC-Tok no se borran.
            name = Path(str(data.get("file") or "")).name
            target = SOUNDS_DIR / name
            if not name or not target.is_file() or target.suffix.lower() not in SOUND_EXTS:
                self.send_json({"ok": False, "error": "No encontré ese sonido."}, 404)
                return
            target.unlink()
            with CONFIG_LOCK:
                CONFIG["console"]["sounds"] = [x for x in CONFIG["console"]["sounds"] if x.get("file") != name]
            save_config(CONFIG)
            self.send_json({"ok": True, "my_sounds": my_sounds(), "config": CONFIG})
        elif path == "/api/console/bank":
            # Volver a poner los 36 recomendados (6×6) que falten (no duplica ni quita los tuyos).
            with CONFIG_LOCK:
                c = CONFIG["console"]["sounds"]
                c += bank_console_items(CONFIG.get("language", "es"), {x.get("file") for x in c})
                del c[CONSOLE_MAX:]
            save_config(CONFIG)
            self.send_json({"ok": True, "config": CONFIG})
        elif path == "/api/sound/pick":
            if data.get("multi"):  # consola: varios a la vez
                chosen = _pick_file({"en": "Choose the sounds", "pt": "Escolha os sons", "zh": "选择音效"}.get(ui_lang(), "Elige los sonidos"),
                                    {"en": "Sounds", "pt": "Sons", "zh": "音效"}.get(ui_lang(), "Sonidos"), SOUND_EXTS,
                                    Path.home() / "Music", multi=True)[:CONSOLE_MAX]
                done, errors = [], []
                for item in chosen:
                    try:
                        done.append(import_sound(Path(item)))
                    except (ValueError, OSError) as exc:
                        errors.append(f"{Path(item).name}: {exc}")
                self.send_json({"ok": True, "sounds": done, "errors": errors})
                return
            chosen = pick_sound()
            if not chosen:
                self.send_json({"ok": True, "sound": None})
                return
            try:
                self.send_json({"ok": True, "sound": import_sound(Path(chosen))})
            except (ValueError, OSError) as exc:
                self.send_json({"ok": False, "error": str(exc)}, 400)
        elif path == "/api/actions/add-images":
            chosen = _pick_file({"en": "Choose your images", "pt": "Escolha suas imagens", "zh": "选择你的图片"}.get(ui_lang(), "Elige tus imágenes"),
                                {"en": "Images", "pt": "Imagens", "zh": "图片"}.get(ui_lang(), "Imágenes"), ACTION_EXTS, Path.home() / "Pictures", multi=True)
            added, errors = [], []
            for item in chosen:
                try:
                    added.append(import_action_image(Path(item)))
                except (ValueError, OSError) as exc:
                    errors.append(f"{Path(item).name}: {exc}")
            self.send_json({"ok": True, "added": added, "errors": errors, **action_images()})
        elif path == "/api/actions/remove-image":
            image = str(data.get("id") or "")
            target = action_image_path(image)
            if not target or target.parent != ACTION_USER:
                self.send_json({"ok": False, "error": "Esa imagen no es tuya (las de fábrica no se borran)."}, 400)
                return
            with contextlib.suppress(OSError):
                target.unlink()
            for item in CONFIG["actions"]["items"]:
                if item["image"] == image:
                    item["image"] = ""
            save_config(CONFIG)
            BUS.emit(new_event("config", overlay=overlay_payload()))
            self.send_json({"ok": True, "config": CONFIG, **action_images()})
        elif path == "/api/bank/status":
            busy = BANK["state"] in ("downloading", "installing")
            if not busy and (data.get("check") or not BANK["checked"] or time.time() - BANK["checked_at"] > 3600):
                bank_check()  # al abrir la ventana, con el botón, y cada hora mientras está abierta
            self.send_json({"ok": True, "bank": bank_status()})
        elif path == "/api/bank/dismiss":  # «Ahora no»: no volver a invitar hasta que salga un banco más nuevo
            CONFIG["bank_dismissed"] = int(BANK["latest"] or 0)
            save_config(CONFIG)
            self.send_json({"ok": True, "bank": bank_status()})
        elif path == "/api/bank/download":
            if BANK["state"] not in ("downloading", "installing"):
                threading.Thread(target=_bank_download, daemon=True).start()
                BANK.update(state="downloading", percent=0.0, error="")
            self.send_json({"ok": True, "bank": bank_status()})
        elif path == "/api/bank/remove":
            bank_remove()
            self.send_json({"ok": True, "bank": bank_status(), "animations": list_animations()})
        elif path == "/api/open":  # 5.9.6: abrir un enlace en el navegador PREDETERMINADO de la persona (Brave, Chrome, Firefox…)
            url = str(data.get("url") or "")
            ok = bool(re.match(r"^https?://[\w.-]+(:\d+)?(/[^\s]*)?$", url)) and len(url) < 2000
            if ok:
                with contextlib.suppress(Exception):
                    open_link(url)
            self.send_json({"ok": ok})
        elif path == "/api/game/act":  # 🎮 ▶ ⏸ ⏹ ↺
            err = gm_action(_text(data.get("act"), "", 10))
            self.send_json({"ok": not err, "error": err, "game": game_payload()}, 400 if err else 200)
        elif path == "/api/game/players":  # 🎮 los @ desde la ventanita flotante
            CONFIG = clean_config({"game": {k: data[k] for k in ("a", "b") if k in data}})
            save_config(CONFIG)
            gm_emit()
            self.send_json({"ok": True, "cfg": CONFIG["game"]})
        elif path == "/api/game/test":  # 🎮 🧪 sumarle al jugador (para probar sin estar en vivo)
            side = data.get("side") if data.get("side") in ("a", "b") else ""
            g = CONFIG["game"]
            if side and g[side]:
                add = random.choice([15, 30, 50, 80]) if g["metric"] == "likes" else random.choice([1, 5, 30, 99, 199])
                ev = {"type": "like", "count": add} if g["metric"] == "likes" else {"type": "gift", "gift": {"name": g["gift"] or "Rose", "total": add}}
                gm_count({**ev, "user": {"id": g[side], "name": "@" + g[side], "avatar": ""}})
            self.send_json({"ok": True, "game": game_payload()})
        elif path == "/api/game/wintest":  # 🏆 ▶ probar la animación del ganador
            g = CONFIG["game"]
            name = ("@" + g["a"]) if g["a"] else "@" + {"en": "username", "pt": "usuario", "zh": "用户名"}.get(ui_lang(), "usuario")
            ev = gm_win_event({"name": name, "photo": gm_photo_url(g["a"]) if g["a"] else "", "color": g["a_color"]}, test=True)
            if ev:
                BUS.emit(ev)
            self.send_json({"ok": bool(ev), "error": "" if ev else "No encontré esa animación."}, 200 if ev else 404)
        elif path == "/api/game/window":
            open_app_window(f"http://127.0.0.1:{self.port}/juego", "420,520")
            self.send_json({"ok": True})
        elif path == "/api/game/ontop":
            on = bool(data.get("on"))
            if not data.get("refresh"):
                with CONFIG_LOCK:
                    CONFIG["game"]["ontop"] = on
                save_config(CONFIG)
            self.send_json({"ok": True, "windows": set_topmost(GAME_TITLE, on)})
        elif path == "/api/songs/karaoke":  # 🎤 la casilla Karaoke (desde la ventana o la flotante; las dos se enteran)
            CONFIG = clean_config({"songs": {"karaoke": bool(data.get("on"))}})
            save_config(CONFIG)
            songs_emit()
            self.send_json({"ok": True, "karaoke": CONFIG["songs"]["karaoke"]})
        elif path == "/api/songs/window":  # 🎵 abrir la lista de canciones como ventanita flotante
            open_app_window(f"http://127.0.0.1:{self.port}/canciones", "380,470")  # compacta: que no tape YouTube
            self.send_json({"ok": True})
        elif path == "/api/songs/ontop":
            on = bool(data.get("on"))
            if not data.get("refresh"):
                with CONFIG_LOCK:
                    CONFIG["songs"]["ontop"] = on
                save_config(CONFIG)
            self.send_json({"ok": True, "windows": set_topmost(SONGS_TITLE, on)})
        elif path == "/api/console/open":
            open_app_window(f"http://127.0.0.1:{self.port}/consola", "760,600")
            self.send_json({"ok": True})
        elif path == "/api/console/ontop":
            on = bool(data.get("on"))
            if not data.get("refresh"):  # refresh: solo volver a subirla (la consola lo pide al perder el foco)
                with CONFIG_LOCK:
                    CONFIG["console"]["ontop"] = on
                save_config(CONFIG)
            n = set_topmost(CONSOLE_TITLE, on)
            if not data.get("refresh"):
                log(f"Consola: «siempre encima» {'sí' if on else 'no'} ({n} ventana(s))")
            self.send_json({"ok": True, "windows": n})
        elif path == "/api/anim/pick":
            # Paso 1: solo elegir (la ventana dice «elige el archivo»); paso 2: /api/anim/import convierte.
            chosen = pick_anim(multi=bool(data.get("multi")))[:20]
            ticket = uuid.uuid4().hex
            if chosen:
                PICKED[ticket] = chosen
            self.send_json({"ok": True, "ticket": ticket if chosen else None, "names": [Path(c).name for c in chosen]})
        elif path == "/api/anim/import":
            chosen = PICKED.pop(_text(data.get("ticket"), "", 40), [])  # solo lo que se eligió en el explorador
            files, errors = [], []
            for item in chosen:
                try:
                    files.append(import_anim(Path(item)))
                    with contextlib.suppress(OSError):
                        _set_anim_map(ANIM_ORIGIN_FILE, files[-1], str(item))
                    if data.get("name") and len(chosen) == 1:
                        set_anim_name(files[-1], _text(data.get("name"), "", 40))
                except (ValueError, OSError) as exc:
                    errors.append(f"{Path(item).name}: {exc}")
            if chosen and not files:
                self.send_json({"ok": False, "error": errors[0] if errors else "No se pudo."}, 400)
                return
            self.send_json({"ok": True, "file": files[0] if files else None, "files": files, "errors": errors,
                            "animations": list_animations()})
        elif path == "/api/anim/name":
            name = Path(str(data.get("file") or "")).name
            if not name or not (ANIM_USER / name).is_file():
                self.send_json({"ok": False, "error": "Solo puedes ponerle nombre a tus animaciones."}, 400)
                return
            set_anim_name(name, _text(data.get("name"), "", 40))
            label = anim_names().get(name) or anim_label(Path(name).stem)
            for sp in CONFIG["anims"]["special"]:  # los botones especiales con esa animación toman su nombre
                if sp.get("file") == name:
                    sp["label"] = label
            save_config(CONFIG)
            self.send_json({"ok": True, "animations": list_animations(), "config": CONFIG})
        elif path == "/api/anim/delete":
            # Solo las del streamer (su carpeta); las de EC-Tok no se borran.
            name = Path(str(data.get("file") or "")).name
            target = ANIM_USER / name
            if not name or not target.is_file() or target.suffix.lower() not in ANIM_EXTS:
                self.send_json({"ok": False, "error": "No encontré esa animación."}, 404)
                return
            target.unlink()
            with contextlib.suppress(OSError):
                _set_anim_map(ANIM_NAMES_FILE, name, "")
                _set_anim_map(ANIM_ORIGIN_FILE, name, "")
            self.send_json({"ok": True, "animations": list_animations()})
        elif path == "/api/special/play":
            specials = CONFIG["anims"]["special"]
            i = int(_num(data.get("i"), -1, -1, SPECIAL_MAX))
            sp = specials[i] if 0 <= i < len(specials) else None
            if not sp or not anim_path(sp["file"]):
                self.send_json({"ok": False, "error": "No encontré esa animación."}, 404)
                return
            BUS.emit(special_event(sp, bool(data.get("preview"))))
            self.send_json({"ok": True})
        elif path == "/api/special/stop":
            BUS.emit(new_event("special_stop"))
            self.send_json({"ok": True})
        elif path == "/api/fx/stop":  # 👻 quitar el efecto que está saliendo
            BUS.emit(new_event("fx_stop", preview=bool(data.get("preview"))))
            self.send_json({"ok": True})
        elif path == "/api/sounds/open":
            open_in_explorer(SOUNDS_DIR)
            self.send_json({"ok": True})
        elif path == "/api/update/check":
            UPDATER.check(force=True)
            self.send_json({"ok": True})
        elif path == "/api/update/install":
            try:
                if data.get("disconnect") and LIVE.state != "idle" and UPDATER.state == "available":
                    # 5.6.1: el usuario aceptó: desconectar del live, actualizar y, al abrir la versión nueva, volver a conectarse solo
                    with contextlib.suppress(OSError):
                        RECONNECT_FILE.write_text(json.dumps({"user": LIVE.username or CONFIG.get("username", ""), "t": time.time(),
                                                              "stats": LIVE.stats.snapshot() | {"room": LIVE.room}}), encoding="utf-8")  # 6.5.0: taps, 💎 y tops se quedan
                    LIVE.disconnect()
                UPDATER.install()
                self.send_json({"ok": True})
            except RuntimeError as exc:
                self.send_json({"ok": False, "error": str(exc)}, 400)
        else:
            self.send_json({"ok": False, "error": "No encontrado."}, 404)


from ectok_update import Updater  # noqa: E402

RECONNECT_FILE = HOME / "reconectar-tras-actualizar.json"  # 5.6.1: a qué live volver a conectarse después de actualizar

UPDATER = Updater(app="EC-Tok", repo="EC-Tok", tag_prefix="v", current=APP_VERSION, folder=HOME / "updates", log=log,
                  busy=lambda: "Estás conectado a un live: desconéctate primero." if LIVE.state == "live" else "",
                  extra_args=lambda: [f"/LANG={CONFIG['language']}"])

class AppServer(ThreadingHTTPServer):
    """En Windows, SO_REUSEADDR (lo que activa ThreadingHTTPServer) deja que OTRA copia de la app abra el mismo
    puerto mientras la primera sigue viva, y quedaban dos a la vez. Sin él, el segundo no puede abrirlo."""
    allow_reuse_address = os.name != "nt"

    def handle_error(self, request, client_address) -> None:
        if isinstance(sys.exc_info()[1], (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)):
            return  # la ventana cortó una petición (cerró, recargó o adelantó un audio): no es un error
        super().handle_error(request, client_address)


def _port_answers(port: int) -> bool:
    """¿Hay una copia viva de la app en ese puerto? (cualquier respuesta HTTP cuenta)."""
    import urllib.error
    import urllib.request

    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3):  # noqa: S310
            return True
    except urllib.error.HTTPError:
        return True
    except OSError:
        return False


def _open_server(port: int, handler):
    """Abre el puerto. Si está ocupado y nadie contesta (una copia que se está cerrando), reintenta unos segundos."""
    import time as _time

    for attempt in range(20):
        try:
            return AppServer(("127.0.0.1", port), handler)
        except OSError:
            if attempt == 0 and _port_answers(port):
                return None  # ya está abierta: solo mostrar su ventana
            _time.sleep(0.5)
    return None



def _idle_watch(server: ThreadingHTTPServer) -> None:
    """Cerrar si ya no hay ventana, overlays ni live conectado."""
    while True:
        time.sleep(20)
        if LIVE.want or BUS.count() > 0:
            continue
        if time.time() - LAST_PING > IDLE_EXIT_SECONDS:
            log("Sin ventana, overlays ni live: EC-Tok se cierra.")
            threading.Thread(target=server.shutdown, daemon=True).start()
            return


def main() -> int:
    parser = argparse.ArgumentParser(description=f"EC-Tok {APP_VERSION}")
    parser.add_argument("--port", type=int, help=f"puerto (por defecto {DEFAULT_PORT})")
    parser.add_argument("--no-browser", action="store_true", help="no abrir la ventana")
    parser.add_argument("--stay", action="store_true", help="no cerrarse al cerrar la ventana")
    parser.add_argument("--after-update", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--version", action="version", version=f"EC-Tok {APP_VERSION} {BUILD_DATE}".strip())
    args = parser.parse_args()

    port = args.port or DEFAULT_PORT
    url = f"http://127.0.0.1:{port}/"
    handler = type("EcTokHandler", (Handler,), {"port": port})
    try:
        server = AppServer(("127.0.0.1", port), handler)
    except OSError:
        # Ya hay un EC-Tok usando el puerto. Si responde, solo mostrar su ventana (como siempre).
        # 6.6.0: si NO responde (se quedó trabado por detrás), cerrarlo, junto con cualquier copia que quede, y arrancar limpio.
        server = None
        if not _instance_alive(port):
            n = _close_stale_instances()
            log(f"Había un EC-Tok trabado: cerré {n}. Arranco de nuevo.")
            for _ in range(20):
                time.sleep(0.5)
                try:
                    server = AppServer(("127.0.0.1", port), handler)
                    break
                except OSError:
                    continue
        if server is None:
            if not args.no_browser:
                open_app_window(url)  # ya estaba abierto (y responde): solo mostrar la ventana
            return 0
    server.daemon_threads = True
    with contextlib.suppress(Exception):
        bank_defaults()  # quien ya tenía el banco instalado también recibe la regla y el botón de batalla
        bank_custom_defaults()
    HOTKEYS.start()
    log(f"EC-Tok {APP_VERSION} ({BUILD_DATE or 'desarrollo'}) en {url}")
    with contextlib.suppress(OSError):
        ANIM_USER.mkdir(parents=True, exist_ok=True)
        readme = ANIM_USER / "LEEME.txt"
        if not readme.exists():
            readme.write_text(
                "Pon aquí tus animaciones y aparecerán en EC-Tok (pestaña Animaciones → «Actualizar lista»).\n\n"
                "Formatos: WebM con transparencia o WebP animado (se ven mejor), APNG o GIF.\n"
                "Ojo: el GIF solo tiene transparencia de «todo o nada», así que las orillas se ven serruchadas.\n"
                "Si una tuya se llama igual que una de EC-Tok, se usa la tuya.\n", encoding="utf-8")
    if not args.stay:
        threading.Thread(target=_idle_watch, args=(server,), daemon=True).start()
    if not args.no_browser and args.after_update:
        # Tras actualizar: si la ventana vieja no se pudo cerrar, se recarga sola con esta versión;
        # solo abrir una nueva si en unos segundos ninguna se reporta.
        started = time.time()
        # Antes bastaba con que la ventana vieja preguntara una vez; si luego se cerraba sola (o la cerrabas),
        # no quedaba ninguna. Ahora solo se omite si la vieja de verdad se recargó con esta versión.
        threading.Timer(10, lambda: None if LAST_LOAD > started else open_app_window(url)).start()
    elif not args.no_browser:
        threading.Timer(0.6, open_app_window, args=(url,)).start()
    again, keep = "", None
    with contextlib.suppress(OSError, ValueError, TypeError):  # 5.6.1: se actualizó estando en un live → volver a conectarse
        info = json.loads(RECONNECT_FILE.read_text(encoding="utf-8"))
        RECONNECT_FILE.unlink()
        if time.time() - float(info.get("t", 0)) < 1800:
            again = str(info.get("user") or "")
            keep = info.get("stats") if isinstance(info.get("stats"), dict) else None
    if again:
        log(f"Actualizado: vuelvo a conectarme a @{again}.")
        threading.Timer(1.5, lambda: LIVE.connect(again, CONFIG.get("euler_key") or "", restore=keep)).start()
    elif CONFIG.get("autoconnect") and CONFIG.get("username"):
        threading.Timer(1.5, lambda: LIVE.connect(CONFIG["username"], CONFIG.get("euler_key") or "")).start()
    threading.Timer(8, UPDATER.check).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        LIVE.want = False
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
