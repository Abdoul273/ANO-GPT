#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
computer_control.py — JARVIS Computer Control, version réparée et renforcée.
Optimisé pour Arch Linux / Hyprland (Wayland), avec replis X11/macOS/Windows.

Corrections par rapport à l'ancienne version :
    - `_screen_find` appelait `_take_screenshot()`, qui n'existait pas
      (la vraie fonction est `take_screenshot`) : NameError sur chaque
      clic par vision ;
    - `_brightness_set` n'était définie nulle part : l'action brightness_set
      crashait systématiquement → implémentée avec brightnessctl + repli
      sysfs (+ nouvelle action brightness_get) ;
    - le presse-papiers était lu sur la sélection PRIMAIRE
      (`wl-paste --primary`) au lieu du vrai presse-papiers ;
    - les combos clavier étaient envoyés tels quels à wtype (« ctrl+v »),
      ce qui est invalide : wtype exige -M ctrl -k v -m ctrl ;
    - `ydotool click left` est invalide (ydotool attend un masque hex de
      bouton, ex. 0xC0) : mapping ajouté, mousemove passé en absolu ;
    - le repli du switch de workspace dispatchait la chaîne Lua comme nom
      de dispatcher (forcément muet) : Lua via window_instances d'abord,
      repli legacy correct ensuite ;
    - aucun environnement Hyprland restauré : HYPRLAND_INSTANCE_SIGNATURE,
      XDG_RUNTIME_DIR et WAYLAND_DISPLAY le sont désormais pour hyprctl,
      grim et slurp ;
    - les bureaux acceptent les ordinaux (« deuxième bureau », « bureau 3 ») ;
    - le focus rejoint le bureau de la fenêtre sans la déplacer.
"""
import json
import math
import os
import platform
import random
import re
import string
import tempfile
import threading
import unicodedata
from core import action_kit as kit
import sys
import time
from pathlib import Path
from typing import Optional, Tuple, Dict, Any, List
from core.live_model_policy import FAST_MODEL

try:
    from actions.window_instances import (
        focus_window as _hypr_focus_window,
        move_window_to_workspace as _hypr_move_window_to_workspace,
        dispatch_hyprland as _hypr_dispatch_hyprland,
        close_window as _hypr_close_window,
    )
    _HAS_WINDOW_INSTANCES = True
except ImportError:
    _HAS_WINDOW_INSTANCES = False


# ════════════════════════════════════════════════════════════════════════════
# Configuration & helpers
# ════════════════════════════════════════════════════════════════════════════

def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


_BASE = _base_dir()
_CONFIG_PATH = _BASE / "config" / "api_keys.json"
_MEMORY_PATH = _BASE / "memory" / "long_term.json"


def _load_config() -> dict:
    try:
        return json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


_OS = _load_config().get("os_system", platform.system().lower())
_WAYLAND = bool(os.environ.get("WAYLAND_DISPLAY"))
_X11 = bool(os.environ.get("DISPLAY") and not _WAYLAND)


def _get_api_key() -> str:
    return _load_config().get("gemini_api_key", "")


_TOOLS: Dict[str, Optional[str]] = {}
_MAX_VOLUME_PERCENT = 100


def _which(cmd: str) -> Optional[str]:
    return kit.which(cmd)


def _have(cmd: str) -> bool:
    return kit.have(cmd)


def _run(cmd: list, timeout: float = 5.0, check: bool = False,
         env: Optional[dict] = None) -> kit.ProcResult:
    """Appel externe borné : le groupe de processus est tué au délai, rien ne
    lève sauf `check=True` (comportement `subprocess.run` conservé)."""
    res = kit.run(cmd, timeout=timeout, env=env)
    if check and not res.ok:
        raise RuntimeError(res.reason())
    return res


# ════════════════════════════════════════════════════════════════════════════
# Environnement Wayland/Hyprland restauré
# ════════════════════════════════════════════════════════════════════════════

def _restore_display_env(env: dict) -> None:
    """Si l'assistant n'a ni DISPLAY ni WAYLAND_DISPLAY (service systemd,
    ssh…), on les récupère depuis un processus de la session graphique."""
    if env.get("DISPLAY") and env.get("WAYLAND_DISPLAY"):
        return
    try:
        uid = os.getuid()
    except AttributeError:
        return
    for pid_dir in Path("/proc").glob("[0-9]*"):
        try:
            if pid_dir.stat().st_uid != uid:
                continue
            env_file = pid_dir / "environ"
            if not env_file.exists():
                continue
            proc_env = {}
            for line in env_file.read_text(errors="ignore").split("\x00"):
                if "=" in line:
                    k, v = line.split("=", 1)
                    proc_env[k] = v
            if "WAYLAND_DISPLAY" in proc_env or "DISPLAY" in proc_env:
                for var in ("WAYLAND_DISPLAY", "DISPLAY", "XAUTHORITY",
                            "XDG_RUNTIME_DIR"):
                    if var in proc_env and not env.get(var):
                        env[var] = proc_env[var]
                break
        except Exception:
            continue


def _hypr_env() -> dict:
    """Environnement complet pour hyprctl/grim/slurp : sans
    HYPRLAND_INSTANCE_SIGNATURE hyprctl répond « no running instance »."""
    env = {**os.environ}
    _restore_display_env(env)
    if not env.get("XDG_RUNTIME_DIR"):
        try:
            cand = Path(f"/run/user/{os.getuid()}")
            if cand.exists():
                env["XDG_RUNTIME_DIR"] = str(cand)
        except Exception:
            pass
    if not env.get("HYPRLAND_INSTANCE_SIGNATURE"):
        try:
            rd = Path(env.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
            hypr_dir = rd / "hypr"
            if hypr_dir.exists():
                inst = sorted((d for d in hypr_dir.iterdir() if d.is_dir()),
                              key=lambda d: d.stat().st_mtime, reverse=True)
                if inst:
                    env["HYPRLAND_INSTANCE_SIGNATURE"] = inst[0].name
        except Exception:
            pass
    return env


def _hyprctl_json(*args: str):
    """Lecture Hyprland partagée (socle : délai, reprise, cache court).

    La copie locale relançait un processus par question ; le cache du socle
    fusionne les appels d'un même tour de parole entre toutes les actions.
    """
    return kit.hypr_json(*args, default=None)


def _lua_for_legacy_dispatch(dispatcher: str, arg: str = "") -> Optional[str]:
    """Traduit un dispatcher Hyprland legacy en syntaxe Lua (Hyprland >= 0.55)."""
    d = (dispatcher or "").strip()
    a = (arg or "").strip()
    if not d or d.startswith("hl."):
        return None
    low = d.lower()

    def _esc(val: str) -> str:
        return val.replace("\\", "\\\\").replace('"', '\\"')

    if low == "workspace" and a:
        return f'hl.dsp.focus({{ workspace = "{_esc(a)}" }})'
    if low == "focuswindow" and a:
        return f'hl.dsp.focus({{ window = "{_esc(a)}" }})'
    if low in ("movetoworkspacesilent", "movetoworkspace") and "," in a:
        ws_part, win_part = a.split(",", 1)
        follow = "true" if low == "movetoworkspace" else "false"
        return (
            f'hl.dsp.window.move({{ workspace = "{_esc(ws_part.strip())}", '
            f'window = "{_esc(win_part.strip())}", follow = {follow} }})'
        )
    if low == "movecursor":
        parts = a.split()
        if len(parts) == 2 and all(p.lstrip("-").isdigit() for p in parts):
            return f"hl.dsp.cursor.move({{ x = {parts[0]}, y = {parts[1]} }})"
    if low == "fullscreen":
        return "hl.dsp.window.fullscreen()"
    if low == "togglefloating":
        return "hl.dsp.window.float()"
    if low == "centerwindow":
        return "hl.dsp.window.center()"
    if low == "killactive":
        return "hl.dsp.window.kill()"
    if low == "closewindow" and a:
        return f'hl.dsp.window.kill({{ window = "{_esc(a)}" }})'
    return None


def _hypr_dispatch(dispatcher: str, arg: str = "") -> bool:
    """Hyprland répond 0 même pour un dispatcher inconnu : on lit la sortie.
    Sur Hyprland >= 0.55 (Lua), traduit d'abord les dispatchers legacy en hl.dsp.*
    puis retombe sur la syntaxe historique si besoin."""
    lua_cmd = _lua_for_legacy_dispatch(dispatcher, arg)
    if lua_cmd:
        res_lua = kit.hypr("dispatch", lua_cmd)
        if res_lua.ok:
            out_lua = (res_lua.out or "").lower()
            err_lua = (res_lua.err or "").lower()
            if not any(bad in out_lua or bad in err_lua for bad in ("error", "unknown", "invalid")):
                return True
    res = kit.hypr("dispatch", dispatcher, *([arg] if arg else []))
    if not res.ok:
        return False
    out = (res.out or "").lower()
    err = (res.err or "").lower()
    return not any(bad in out or bad in err for bad in ("error", "unknown", "invalid"))


def _active_workspace_id() -> str:
    """Lit l'identifiant du bureau réellement affiché par Hyprland."""
    data = _hyprctl_json("activeworkspace")
    if not isinstance(data, dict):
        return ""
    return str(data.get("id") or data.get("name") or "").strip()


def _confirm_workspace(workspace: str, previous: str = "") -> bool:
    """Un succès de dispatcher n'est pas une preuve que le focus a changé."""
    kit.hypr_invalidate()
    target = str(workspace)
    relative = bool(re.fullmatch(r"e[+-]\d+", target))
    return kit.wait_until(
        lambda: (_active_workspace_id() != previous if relative and previous else
                 _active_workspace_id() == target),
        timeout=0.65, interval=0.04, max_interval=0.12,
    )


def _confirm_window_workspace(address: str, workspace: str) -> bool:
    """Vérifie la fenêtre ciblée, plutôt que d'annoncer un déplacement."""
    kit.hypr_invalidate()

    def moved() -> bool:
        for client in (_hyprctl_json("clients") or []):
            if str(client.get("address") or "") != address:
                continue
            current = client.get("workspace") or {}
            return str(current.get("id") or current.get("name") or "") == str(workspace)
        return False

    return kit.wait_until(moved, timeout=0.65, interval=0.04, max_interval=0.12)


# ════════════════════════════════════════════════════════════════════════════
# Extraction workspace — chiffres ET ordinaux français
# ════════════════════════════════════════════════════════════════════════════

_WS = r"(?:bureau|workspace|ws|espace\s+de\s+travail|desktop)"
_PREP = r"(?:dans\s+(?:le|la)?|au|sur\s+(?:le|la)?|du|de\s+|le|la)?\s*"
_ORD_FR = (
    r"premi(?:er|ère|ere|re)|deuxi[èe]me|second[e]?|troisi[èe]me|quatri[èe]me|"
    r"cinqui[èe]me|sixi[èe]me|septi[èe]me|huiti[èe]me|neuvi[èe]me|dixi[èe]me"
)


def _ordinal_to_int(word: str) -> Optional[int]:
    import unicodedata
    w = unicodedata.normalize("NFKD", (word or "").lower().replace("-", " "))
    w = "".join(c for c in w if not unicodedata.combining(c))
    checks = [
        (r"premi", 1), (r"deux|second", 2), (r"trois", 3), (r"quatr", 4),
        (r"cinqu", 5), (r"six", 6), (r"sept", 7), (r"huit", 8), (r"neuv", 9),
        (r"dix", 10),
    ]
    for rx, val in checks:
        if re.search(rx, w):
            return val
    return None


def _parse_workspace_value(value) -> Optional[str]:
    """« 4 », « e+1 », « bureau 4 », « deuxième bureau » → cible Hyprland.
    None si incompréhensible."""
    if value is None:
        return None
    v = str(value).strip()
    if not v:
        return None
    if re.fullmatch(r"[+-]?\d+", v) or re.fullmatch(r"e[+-]\d+", v):
        return v
    m = re.search(rf"{_PREP}{_WS}\s*(?:n[°o]?\s*|num[ée]ro\s+)?(\d+)", v, re.I) \
        or re.search(rf"{_PREP}(\d+)\s*(?:er|ère|ere|[èe]me|eme|e)?\s*{_WS}", v, re.I)
    if m:
        return m.group(1)
    m = re.search(rf"{_PREP}({_ORD_FR})\s*{_WS}", v, re.I) \
        or re.search(rf"{_PREP}{_WS}\s*(?:n[°o]?\s*|num[ée]ro\s+)?({_ORD_FR})", v, re.I)
    if m:
        n = _ordinal_to_int(m.group(1))
        if n:
            return str(n)
    return None


# ════════════════════════════════════════════════════════════════════════════
# État système : presse-papiers, fenêtre active, écran
# ════════════════════════════════════════════════════════════════════════════

def _clipboard_current_content() -> str:
    """Contenu actuel du VRAI presse-papiers (pas la sélection primaire)."""
    if _WAYLAND and _have("wl-paste"):
        try:
            res = _run(["wl-paste"], timeout=1)
            return res.stdout.strip() if res.returncode == 0 else ""
        except Exception:
            pass
    if _X11 and _have("xclip"):
        try:
            res = _run(["xclip", "-selection", "c", "-o"], timeout=1)
            return res.stdout.strip() if res.returncode == 0 else ""
        except Exception:
            pass
    try:
        import pyperclip
        return pyperclip.paste().strip()
    except ImportError:
        return ""


def _active_window_title() -> str:
    if _WAYLAND and _have("hyprctl"):
        win = _hyprctl_json("activewindow")
        if isinstance(win, dict):
            return win.get("title", "") or ""
    if _X11 and _have("xdotool"):
        try:
            res = _run(["xdotool", "getactivewindow", "getwindowname"], timeout=1)
            return res.stdout.strip()
        except Exception:
            pass
    return ""


def _monitors_info() -> List[Dict[str, Any]]:
    """Liste des moniteurs Hyprland avec coordonnées logiques (échelle comprise)."""
    if _WAYLAND and _have("hyprctl"):
        monitors = _hyprctl_json("monitors")
        if isinstance(monitors, list) and monitors:
            result = []
            for m in monitors:
                scale = float(m.get("scale") or 1.0)
                if scale <= 0:
                    scale = 1.0
                phys_w = int(m.get("width", 1920))
                phys_h = int(m.get("height", 1080))
                transform = int(m.get("transform", 0) or 0)
                if transform % 2 == 1:
                    phys_w, phys_h = phys_h, phys_w
                result.append({
                    "name": str(m.get("name") or ""),
                    "x": int(m.get("x", 0)),
                    "y": int(m.get("y", 0)),
                    "width": int(round(phys_w / scale)),
                    "height": int(round(phys_h / scale)),
                    "phys_width": phys_w,
                    "phys_height": phys_h,
                    "scale": scale,
                    "focused": bool(m.get("focused", False)),
                })
            return result
    w, h = _screen_size()
    return [{"name": "default", "x": 0, "y": 0, "width": w, "height": h,
             "phys_width": w, "phys_height": h, "scale": 1.0, "focused": True}]


def _focused_monitor() -> Dict[str, Any]:
    monitors = _monitors_info()
    return next((m for m in monitors if m.get("focused")), monitors[0])


def _clamp_to_desktop(x: int, y: int) -> Tuple[int, int]:
    """Borne (x, y) à l'enveloppe globale des moniteurs connectés."""
    monitors = _monitors_info()
    min_x = min(m["x"] for m in monitors)
    min_y = min(m["y"] for m in monitors)
    max_x = max(m["x"] + m["width"] - 1 for m in monitors)
    max_y = max(m["y"] + m["height"] - 1 for m in monitors)
    return max(min_x, min(max_x, int(x))), max(min_y, min(max_y, int(y)))


_LAYOUT_CACHE: Tuple[float, str] = (0.0, "us")


def _active_keyboard_layout() -> str:
    """Layout XKB actif sous Hyprland ('us', 'fr', …), mis en cache 5 s."""
    global _LAYOUT_CACHE
    now = time.monotonic()
    if now - _LAYOUT_CACHE[0] < 5.0:
        return _LAYOUT_CACHE[1]
    layout = "us"
    if _WAYLAND and _have("hyprctl"):
        try:
            devices = _hyprctl_json("devices")
            if isinstance(devices, dict):
                kbs = devices.get("keyboards") or []
                main_kb = next((k for k in kbs if k.get("main")), kbs[0] if kbs else None)
                if isinstance(main_kb, dict):
                    keymap = str(main_kb.get("active_keymap") or "").casefold()
                    raw_layout = str(main_kb.get("layout") or "").casefold()
                    idx = int(main_kb.get("active_layout_index") or 0)
                    parts = [p.strip() for p in raw_layout.split(",") if p.strip()]
                    if 0 <= idx < len(parts):
                        layout = parts[idx]
                    elif "french" in keymap or "azerty" in keymap:
                        layout = "fr"
                    elif parts:
                        layout = parts[0]
        except Exception:
            pass
    _LAYOUT_CACHE = (now, layout)
    return layout


def _screen_size() -> Tuple[int, int]:
    if _WAYLAND and _have("hyprctl"):
        monitors = _hyprctl_json("monitors")
        if isinstance(monitors, list) and monitors:
            m = next((mon for mon in monitors if mon.get("focused")), monitors[0])
            scale = float(m.get("scale") or 1.0) or 1.0
            return int(round(int(m.get("width", 1920)) / scale)), int(round(int(m.get("height", 1080)) / scale))
    if _X11 and _have("xrandr"):
        try:
            out = _run(["xrandr"], timeout=2).stdout
            match = re.search(r"current\s+(\d+)\s*x\s*(\d+)", out)
            if match:
                return int(match.group(1)), int(match.group(2))
        except Exception:
            pass
    try:
        import pyautogui
        size = pyautogui.size()
        return size.width, size.height
    except ImportError:
        return (1920, 1080)


# ════════════════════════════════════════════════════════════════════════════
# Capture d'écran robuste
# ════════════════════════════════════════════════════════════════════════════

def take_screenshot(save_path: Optional[str] = None) -> Path:
    """Capture d'écran native (grim sous Wayland), sauvegardée dans un
    fichier temporaire ou donné."""
    if save_path:
        out = Path(save_path).expanduser().resolve()
    else:
        out = Path.home() / "Desktop" / f"jarvis_screenshot_{int(time.time())}.png"
    out.parent.mkdir(parents=True, exist_ok=True)

    if _WAYLAND and _have("grim"):
        try:
            _run(["grim", str(out)], timeout=4)
            if out.exists():
                return out
        except Exception as e:
            print(f"[ComputerControl] grim failed: {e}")
    if _X11:
        for cmd in (["maim", str(out)], ["import", "-window", "root", str(out)],
                    ["scrot", str(out)], ["gnome-screenshot", "-f", str(out)]):
            if _have(cmd[0]):
                try:
                    _run(cmd, timeout=4)
                    if out.exists():
                        return out
                except Exception:
                    continue
    try:
        import pyautogui
        img = pyautogui.screenshot()
        img.save(str(out))
        return out
    except ImportError:
        raise RuntimeError("Aucun outil de capture disponible. Installez grim, maim ou pyautogui.")


# ════════════════════════════════════════════════════════════════════════════
# Presse-papiers (copie exacte UTF-8, collage adapté terminal/app, restauration)
# ════════════════════════════════════════════════════════════════════════════

_CLIPBOARD_RESTORE_GEN = 0
_CLIPBOARD_RESTORE_LOCK = threading.Lock()


def _clipboard_read_raw() -> Optional[str]:
    """Lit le presse-papiers sans supprimer les retours à la ligne utiles."""
    if _WAYLAND and _have("wl-paste"):
        try:
            res = _run(["wl-paste", "--no-newline"], timeout=1.0, env=_hypr_env())
            if res.returncode == 0:
                return res.stdout
        except Exception:
            pass
    if _X11 and _have("xclip"):
        try:
            res = _run(["xclip", "-selection", "c", "-o"], timeout=1.0)
            if res.returncode == 0:
                return res.stdout
        except Exception:
            pass
    return None


def _clipboard_copy(text: str, *, preserve_newlines: bool = False) -> bool:
    if _WAYLAND and _have("wl-copy"):
        try:
            # wl-copy se démonise en gardant ses tubes : ne pas attendre sa sortie.
            cmd = ["wl-copy"] if preserve_newlines else ["wl-copy", "--trim-newline"]
            if kit.run(cmd, stdin=text, timeout=2,
                       env=_hypr_env(), capture=False):
                return True
        except Exception:
            pass
    if _X11 and _have("xclip"):
        try:
            if kit.run(["xclip", "-selection", "c"], stdin=text, timeout=2,
                       capture=False):
                return True
        except Exception:
            pass
    try:
        import pyperclip
        pyperclip.copy(text)
        return True
    except ImportError:
        pass
    return False


def _clipboard_paste(terminal: Optional[bool] = None) -> str:
    """Colle le presse-papiers : Ctrl+Shift+V dans un terminal, Ctrl+V ailleurs."""
    if terminal is None:
        try:
            terminal = _is_terminal(_active_window_info().get("class", ""))
        except Exception:
            terminal = False
    if terminal:
        res = _hotkey("ctrl", "shift", "v")
        if res.startswith("Combinaison envoyée"):
            return "Collé (terminal Ctrl+Shift+V)"
    if _WAYLAND:
        # Préférer ydotool quand le layout est US (traverse Electron & XWayland)
        # sinon wtype ; repli mutuel automatique.
        if _have("ydotool") and _active_keyboard_layout().startswith("us"):
            res = _hotkey("ctrl", "v")
            if res.startswith("Combinaison envoyée"):
                return "Collé (ydotool)"
        if _have("wtype"):
            if _run(["wtype", "-M", "ctrl", "-k", "v", "-m", "ctrl"],
                    timeout=1.5, env=_hypr_env()):
                return "Collé (wtype)"
        if _have("ydotool"):
            res = _hotkey("ctrl", "v")
            if res.startswith("Combinaison envoyée"):
                return "Collé (ydotool)"
    if _X11 and _have("xdotool"):
        if _run(["xdotool", "key", "ctrl+v"], timeout=1.5):
            return "Collé (xdotool)"
    try:
        import pyautogui
        pyautogui.hotkey("ctrl", "shift", "v") if terminal else pyautogui.hotkey("ctrl", "v")
        return "Collé (pyautogui)"
    except ImportError:
        return "Impossible de coller : installez wtype, ydotool, xdotool ou pyautogui."


def _schedule_clipboard_restore(previous: Optional[str], delay_s: float = 0.45) -> None:
    """Restaure l'ancien presse-papiers après livraison Wayland sans race."""
    if previous is None or len(previous) > 200_000:
        return
    global _CLIPBOARD_RESTORE_GEN
    with _CLIPBOARD_RESTORE_LOCK:
        _CLIPBOARD_RESTORE_GEN += 1
        gen = _CLIPBOARD_RESTORE_GEN

    def _restore() -> None:
        time.sleep(delay_s)
        with _CLIPBOARD_RESTORE_LOCK:
            if gen != _CLIPBOARD_RESTORE_GEN:
                return
        try:
            _clipboard_copy(previous, preserve_newlines=True)
        except Exception:
            pass

    threading.Thread(target=_restore, daemon=True, name="ano-clipboard-restore").start()


def _paste_text_atomically(text: str) -> Optional[str]:
    """Insère un texte UTF-8 complet (accents, emojis, multi-lignes) via
    presse-papiers atomique, en restaurant ensuite le presse-papiers initial."""
    previous = _clipboard_read_raw()
    copied = _clipboard_copy(text, preserve_newlines=True) if "\n" in text else _clipboard_copy(text)
    if not copied:
        return None
    time.sleep(0.04)
    pasted = _clipboard_paste()
    if not pasted.startswith("Collé"):
        return None
    _schedule_clipboard_restore(previous)
    return f"Texte tapé : «{text[:60]}{'…' if len(text) > 60 else ''}»"


# ════════════════════════════════════════════════════════════════════════════
# Saisie texte / touches (Unicode 100 % fidèle + keycodes complets Wayland)
# ════════════════════════════════════════════════════════════════════════════

_LINUX_KEYCODES: Dict[str, int] = {
    "esc": 1, "escape": 1,
    "1": 2, "2": 3, "3": 4, "4": 5, "5": 6, "6": 7, "7": 8, "8": 9, "9": 10, "0": 11,
    "minus": 12, "-": 12, "equal": 13, "=": 13,
    "backspace": 14,
    "tab": 15,
    "q": 16, "w": 17, "e": 18, "r": 19, "t": 20, "y": 21, "u": 22, "i": 23, "o": 24, "p": 25,
    "leftbrace": 26, "[": 26, "rightbrace": 27, "]": 27,
    "enter": 28, "return": 28,
    "ctrl": 29, "control": 29, "leftctrl": 29,
    "a": 30, "s": 31, "d": 32, "f": 33, "g": 34, "h": 35, "j": 36, "k": 37, "l": 38,
    "semicolon": 39, ";": 39, "apostrophe": 40, "'": 40, "grave": 41, "`": 41,
    "shift": 42, "leftshift": 42, "backslash": 43, "\\": 43,
    "z": 44, "x": 45, "c": 46, "v": 47, "b": 48, "n": 49, "m": 50,
    "comma": 51, ",": 51, "dot": 52, ".": 52, "slash": 53, "/": 53,
    "rightshift": 54,
    "alt": 56, "leftalt": 56,
    "space": 57, "spacebar": 57,
    "capslock": 58,
    "f1": 59, "f2": 60, "f3": 61, "f4": 62, "f5": 63, "f6": 64,
    "f7": 65, "f8": 66, "f9": 67, "f10": 68, "f11": 87, "f12": 88,
    "home": 102,
    "up": 103,
    "pageup": 104, "prior": 104,
    "left": 105,
    "right": 106,
    "end": 107,
    "down": 108,
    "pagedown": 109, "next": 109,
    "insert": 110,
    "delete": 111, "del": 111,
    "super": 125, "meta": 125, "win": 125, "logo": 125,
    "menu": 139,
}

_KEY_ALIASES: Dict[str, str] = {
    "entree": "enter", "entrée": "enter", "valider": "enter",
    "echap": "esc", "échap": "esc", "echappe": "esc", "échappe": "esc",
    "suppr": "delete", "supprimer": "delete", "effacer": "backspace",
    "retour": "backspace", "retour_arriere": "backspace", "retourarrière": "backspace",
    "espace": "space",
    "haut": "up", "bas": "down", "gauche": "left", "droite": "right",
    "debut": "home", "début": "home", "fin": "end",
    "page_haut": "pageup", "pagehaut": "pageup", "pgup": "pageup",
    "page_bas": "pagedown", "pagebas": "pagedown", "pgdn": "pagedown",
    "maj": "shift", "majuscule": "shift",
    "controle": "ctrl", "contrôle": "ctrl",
    "cmd": "super", "command": "super", "windows": "super",
}

_WTYPE_MODS = {"ctrl": "ctrl", "control": "ctrl", "shift": "shift",
               "alt": "alt", "meta": "alt", "super": "super",
               "logo": "super", "hyper": "hyper", "win": "super"}

_WTYPE_KEYNAMES: Dict[str, str] = {
    "enter": "Return", "return": "Return",
    "esc": "Escape", "escape": "Escape",
    "backspace": "BackSpace",
    "delete": "Delete", "del": "Delete",
    "tab": "Tab",
    "space": "space", "spacebar": "space",
    "up": "Up", "down": "Down", "left": "Left", "right": "Right",
    "home": "Home", "end": "End",
    "pageup": "Prior", "prior": "Prior",
    "pagedown": "Next", "next": "Next",
    "insert": "Insert",
    "f1": "F1", "f2": "F2", "f3": "F3", "f4": "F4", "f5": "F5", "f6": "F6",
    "f7": "F7", "f8": "F8", "f9": "F9", "f10": "F10", "f11": "F11", "f12": "F12",
}


def _normalize_key_name(key: str) -> str:
    k = str(key or "").strip().lower()
    return _KEY_ALIASES.get(k, k)


def _has_non_ascii_or_multiline(text: str) -> bool:
    """Vrai si `ydotool type` risque de perdre ou corrompre le texte."""
    if "\n" in text or "\r" in text or "\t" in text:
        return True
    return any(ord(ch) < 32 or ord(ch) > 126 for ch in text)


def _wtype_text(text: str) -> bool:
    """Saisie Unicode native via wtype (gère les accents, retours à la ligne et tirets)."""
    if not _have("wtype"):
        return False
    env = _hypr_env()
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if len(lines) == 1:
        r = _run(["wtype", "--", lines[0]], timeout=max(2.0, len(lines[0]) // 15 + 2.0), env=env)
        return r.returncode == 0
    for idx, line in enumerate(lines):
        if line:
            r = _run(["wtype", "--", line], timeout=max(2.0, len(line) // 15 + 2.0), env=env)
            if r.returncode != 0:
                return False
        if idx < len(lines) - 1:
            # Shift+Return dans un champ de chat évite d'envoyer le message prématurément ;
            # Return simple dans un éditeur/terminal.
            r = _run(["wtype", "-k", "Return"], timeout=1.5, env=env)
            if r.returncode != 0:
                return False
    return True


def _type_text(text: str, interval: float = 0.03, *, mode: str = "auto") -> str:
    """Saisie de texte robuste et 100 % fidèle en Unicode / français.

    - Texte avec accents/Unicode, multi-lignes ou long (> 48 car.) :
      1. Presse-papiers atomique préservé (wl-copy + Ctrl(+Shift)+V + restauration)
         — instantané, zéro caractère perdu, fonctionne dans Electron/Antigravity/Chrome/Kitty.
      2. Repli wtype (protocole Wayland virtual-keyboard Unicode natif).
      3. Ultime repli ydotool (ASCII uniquement).
    - Texte court pur ASCII :
      - Si layout US : ydotool type (traverse XWayland et champs bloquant Ctrl+V) puis wtype puis collage.
      - Si layout non-US (ex. AZERTY) : wtype d'abord pour respecter la disposition clavier.
    """
    if not text:
        return "Aucun texte à taper."
    mode = (mode or "auto").strip().lower()
    if _WAYLAND:
        needs_unicode = _has_non_ascii_or_multiline(text)
        long_text = len(text) > 48
        non_us_layout = not _active_keyboard_layout().startswith("us")

        # 1. Mode collage explicite ou texte Unicode / multi-lignes / long
        if mode == "paste" or (mode == "auto" and (needs_unicode or long_text)):
            if _have("wl-copy") and (_have("ydotool") or _have("wtype")):
                pasted = _paste_text_atomically(text)
                if pasted:
                    return pasted
            if _have("wtype"):
                try:
                    if _wtype_text(text):
                        return f"Texte tapé : «{text[:60]}{'…' if len(text) > 60 else ''}»"
                except Exception:
                    pass

        # 2. Layout non-US : wtype respecte la carte XKB, ydotool suppose US
        if non_us_layout and _have("wtype"):
            try:
                if _wtype_text(text):
                    return f"Texte tapé : «{text[:60]}{'…' if len(text) > 60 else ''}»"
            except Exception:
                pass

        # 3. Frappe directe ASCII (courte) via ydotool (compatible XWayland & prompts sudo)
        if _have("ydotool") and (not needs_unicode or not _have("wtype")):
            try:
                delay_ms = max(5, int(interval * 1000))
                r = _run(["ydotool", "type", "-d", str(delay_ms), "--", text],
                         timeout=max(3.0, len(text) * 0.05 + 2.0))
                if r.returncode == 0:
                    return f"Texte tapé : «{text[:60]}{'…' if len(text) > 60 else ''}»"
            except Exception:
                pass

        # 4. Repli wtype
        if _have("wtype"):
            try:
                if _wtype_text(text):
                    return f"Texte tapé : «{text[:60]}{'…' if len(text) > 60 else ''}»"
            except Exception:
                pass

        # 5. Repli presse-papiers sous Wayland
        try:
            copied = _clipboard_copy(text, preserve_newlines=True) if "\n" in text else _clipboard_copy(text)
            if copied:
                pasted = _clipboard_paste()
                if not pasted.startswith("Collé"):
                    return f"Échec de saisie : {pasted}"
                return f"Texte tapé : «{text[:60]}{'…' if len(text) > 60 else ''}»"
        except Exception:
            pass

    if _X11 and _have("xdotool"):
        try:
            if _run(["xdotool", "type", "--clearmodifiers", "--delay",
                     str(int(interval * 1000)), "--", text],
                    timeout=max(2.0, len(text) // 10 + 2.0)):
                return f"Texte tapé : «{text[:60]}{'…' if len(text) > 60 else ''}»"
        except Exception:
            pass
    try:
        import pyautogui
        pyautogui.typewrite(text, interval=interval)
        return f"Texte tapé : «{text[:60]}{'…' if len(text) > 60 else ''}»"
    except (ImportError, Exception):
        return "Aucun outil de saisie disponible (ydotool, wtype, xdotool ou pyautogui)."


def _terminal_command_from_voice_text(text: str) -> str:
    """Extrait une commande si le modèle a recopié toute la consigne vocale."""
    raw = str(text or "").strip()
    match = re.search(
        r"\b(?:tu\s+)?(?:tape(?:s|r)?|écri(?:s|re)|saisi(?:s|r)|entre(?:s|r))\s+"
        r"(?:(?:la|une)\s+)?commande\s+(?P<command>.+)$",
        raw,
        flags=re.IGNORECASE,
    )
    if not match:
        return raw
    command = match.group("command").strip().strip("'\"«» ")
    # L'indication « dans Kitty sur le bureau 3 » vise la fenêtre, jamais la
    # commande à taper. On ne retire que les noms de terminaux connus.
    command = re.sub(
        r"\s+(?:dans|sur)\s+(?:kitty|le\s+terminal|terminal|konsole|alacritty|foot)\b.*$",
        "",
        command,
        flags=re.IGNORECASE,
    ).strip().rstrip(".?!")
    return command or raw


def _press_key(key: str) -> str:
    key = (key or "").strip()
    if not key:
        return "Aucune touche fournie."
    if "+" in key:
        return _hotkey(*[k for k in key.replace("-", "+").split("+") if k.strip()])
    k_clean = _normalize_key_name(key)
    wtype_key = _WTYPE_KEYNAMES.get(k_clean, k_clean)
    if _WAYLAND:
        non_us = not _active_keyboard_layout().startswith("us")
        if non_us and len(k_clean) == 1 and k_clean.isalpha() and _have("wtype"):
            try:
                r = _run(["wtype", "-k", wtype_key], timeout=1.5, env=_hypr_env())
                if r.returncode == 0:
                    return f"Touche pressée : {key}"
            except Exception:
                pass
        if _have("ydotool") and k_clean in _LINUX_KEYCODES:
            code = _LINUX_KEYCODES[k_clean]
            try:
                r = _run(["ydotool", "key", f"{code}:1", f"{code}:0"], timeout=2)
                if r.returncode == 0:
                    return f"Touche pressée : {key}"
            except Exception:
                pass
        if _have("wtype"):
            try:
                r = _run(["wtype", "-k", wtype_key], timeout=1.5, env=_hypr_env())
                if r.returncode == 0:
                    return f"Touche pressée : {key}"
            except Exception:
                pass
    if _X11 and _have("xdotool"):
        try:
            r = _run(["xdotool", "key", wtype_key], timeout=1.5)
            if r.returncode == 0:
                return f"Touche pressée : {key}"
        except Exception:
            pass
    try:
        import pyautogui
        pyautogui.press(k_clean)
        return f"Touche pressée : {key}"
    except (ImportError, Exception):
        return "Aucun outil de clavier (ydotool, wtype, xdotool ou pyautogui)."


def _hotkey(*keys: str) -> str:
    """Combinaison de touches. Sous Wayland, choisit ydotool ou wtype selon le
    layout XKB actif, avec repli automatique mutuel."""
    norm_keys = [_normalize_key_name(k) for k in keys if k and str(k).strip()]
    if not norm_keys:
        return "Aucune combinaison de touches fournie."
    combo = "+".join(norm_keys)
    if _WAYLAND:
        has_alpha = any(len(k) == 1 and k.isalpha() for k in norm_keys)
        non_us = not _active_keyboard_layout().startswith("us")

        def _try_wtype() -> bool:
            if not _have("wtype"):
                return False
            mods = [k for k in norm_keys if k in _WTYPE_MODS]
            nonmods = [k for k in norm_keys if k not in _WTYPE_MODS]
            cmd = ["wtype"]
            for m in mods:
                cmd += ["-M", _WTYPE_MODS[m]]
            for k in nonmods or ["space"]:
                cmd += ["-k", _WTYPE_KEYNAMES.get(k, k)]
            for m in reversed(mods):
                cmd += ["-m", _WTYPE_MODS[m]]
            try:
                r = _run(cmd, timeout=2, env=_hypr_env())
                return r.returncode == 0
            except Exception:
                return False

        def _try_ydotool() -> bool:
            if not (_have("ydotool") and all(k in _LINUX_KEYCODES for k in norm_keys)):
                return False
            events = (
                [f"{_LINUX_KEYCODES[k]}:1" for k in norm_keys]
                + [f"{_LINUX_KEYCODES[k]}:0" for k in reversed(norm_keys)]
            )
            try:
                r = _run(["ydotool", "key", *events], timeout=2)
                return r.returncode == 0
            except Exception:
                return False

        if non_us and has_alpha:
            if _try_wtype() or _try_ydotool():
                return f"Combinaison envoyée : {combo}"
        else:
            if _try_ydotool() or _try_wtype():
                return f"Combinaison envoyée : {combo}"
    if _X11 and _have("xdotool"):
        try:
            r = _run(["xdotool", "key", combo], timeout=2)
            if r.returncode == 0:
                return f"Combinaison envoyée : {combo}"
        except Exception:
            pass
    try:
        import pyautogui
        pyautogui.hotkey(*norm_keys)
        return f"Combinaison envoyée : {combo}"
    except (ImportError, Exception):
        return "Aucun outil de clavier (ydotool, wtype, xdotool ou pyautogui)."


# ════════════════════════════════════════════════════════════════════════════
# Effacement
# ════════════════════════════════════════════════════════════════════════════

# Dernier texte tapé par ANO : « efface » retire exactement ces caractères, à
# coups de Retour arrière — seule méthode qui marche partout (terminal,
# navigateur, éditeur) sans toucher au reste de la ligne.
_last_typed: Dict[str, Any] = {}
_LAST_TYPED_TTL_S = 600.0
_MAX_ERASE = 500

# Dans un terminal, Ctrl+A ramène en début de ligne au lieu de tout
# sélectionner : Ctrl+A puis Suppr effaçait la première lettre (« salut »
# devenait « alut »). Readline : Ctrl+E fin de ligne, Ctrl+U efface avant,
# Ctrl+W efface le mot précédent.
_TERMINAL_CLASSES = (
    "kitty", "foot", "alacritty", "wezterm", "konsole", "terminal", "xterm",
    "ghostty", "terminator", "tilix", "urxvt", "st-256color",
)


def _active_window_info() -> Dict[str, str]:
    win = _hyprctl_json("activewindow") if (_WAYLAND and _have("hyprctl")) else None
    if isinstance(win, dict):
        return {"address": str(win.get("address") or ""),
                "class": str(win.get("class") or win.get("initialClass") or "")}
    return {"address": "", "class": ""}


def _is_terminal(window_class: str) -> bool:
    cls = (window_class or "").casefold()
    return any(name in cls for name in _TERMINAL_CLASSES)


def _remember_typed(text: str, submitted: bool) -> None:
    kit.hypr_invalidate()
    _last_typed.clear()
    _last_typed.update(text=text, submitted=submitted, at=time.monotonic(),
                       **_active_window_info())


def _press_repeat(key: str, count: int) -> bool:
    """Une touche répétée en un seul processus (et non N lancements)."""
    count = max(0, min(int(count), _MAX_ERASE))
    if not count:
        return True
    k = key.lower()
    if _WAYLAND:
        if _have("ydotool") and k in _LINUX_KEYCODES:
            code = _LINUX_KEYCODES[k]
            events = [f"{code}:{state}" for _ in range(count) for state in (1, 0)]
            try:
                if _run(["ydotool", "key", *events], timeout=2 + count * 0.02).returncode == 0:
                    return True
            except Exception:
                pass
        if _have("wtype"):
            name = {"backspace": "BackSpace", "delete": "Delete"}.get(k, key)
            cmd = ["wtype"] + ["-k", name] * count
            try:
                if _run(cmd, timeout=2 + count * 0.02, env=_hypr_env()).returncode == 0:
                    return True
            except Exception:
                pass
    return all(_press_key(key).startswith("Touche pressée") for _ in range(count))


def _clear_line(terminal: bool) -> str:
    if terminal:
        _hotkey("ctrl", "e")
        return _hotkey("ctrl", "u")
    _hotkey("ctrl", "a")
    return _press_key("backspace")


def _erase(scope: str = "last", count: Any = None) -> str:
    scope = (scope or "last").strip().casefold()
    info = _active_window_info()
    terminal = _is_terminal(info["class"])

    if count not in (None, "", 0, "0"):
        try:
            n = int(count)
        except (TypeError, ValueError):
            return f"Nombre de caractères invalide : {count!r}."
        if n <= 0:
            return "Rien à effacer."
        n = min(n, _MAX_ERASE)
        if not _press_repeat("backspace", n):
            return "Effacement impossible : aucun outil de clavier n'a répondu."
        return f"{n} caractère(s) effacé(s)."

    if scope in ("all", "tout", "field", "champ", "line", "ligne"):
        res = _clear_line(terminal)
        _last_typed.clear()
        if res.startswith(("Touche pressée", "Combinaison envoyée")):
            return "Ligne effacée." if terminal else "Champ effacé."
        return f"Effacement impossible : {res}"

    if scope in ("word", "mot"):
        res = _hotkey("ctrl", "w") if terminal else _hotkey("ctrl", "backspace")
        if res.startswith("Combinaison envoyée"):
            return "Dernier mot effacé."
        return f"Effacement impossible : {res}"

    # « efface » : ce qu'ANO vient de taper, rien de plus.
    last = dict(_last_typed)
    if not last or time.monotonic() - float(last.get("at", 0)) > _LAST_TYPED_TTL_S:
        return ("Je n'ai rien tapé récemment. Si c'est l'utilisateur qui a écrit, "
                "rappelle erase avec scope 'all' (toute la ligne) ou 'word' (dernier "
                "mot) selon sa demande ; sinon demande-lui quoi effacer.")
    if last.get("submitted"):
        return ("Le texte a déjà été validé par Entrée : je ne peux plus l'effacer "
                "au clavier.")
    if last.get("address") and info["address"] and last["address"] != info["address"]:
        return ("La fenêtre active n'est plus celle où j'ai tapé : je n'efface rien "
                "pour ne pas toucher à un autre texte. Reviens sur cette fenêtre ou "
                "dis-moi quoi effacer.")
    text = str(last.get("text") or "")
    if not _press_repeat("backspace", len(text)):
        return "Effacement impossible : aucun outil de clavier n'a répondu."
    _last_typed.clear()
    return f"Texte effacé : «{text[:60]}{'…' if len(text) > 60 else ''}»"


# ════════════════════════════════════════════════════════════════════════════
# Souris & curseur (Hyprland + ydotool 1.x — précision au pixel près)
# ════════════════════════════════════════════════════════════════════════════

_YDOTOOL_BTN = {
    "left": "0xC0",
    "right": "0xC1",
    "middle": "0xC2",
    "forward": "0xC5",
    "back": "0xC6",
}
_YDOTOOL_DOWN = {"left": "0x40", "right": "0x41", "middle": "0x42"}
_YDOTOOL_UP = {"left": "0x80", "right": "0x81", "middle": "0x82"}


def _read_cursor_pos() -> Optional[Tuple[float, float]]:
    """Position réelle du curseur dans le bureau virtuel Hyprland."""
    if _WAYLAND and _have("hyprctl"):
        cursor = _run(["hyprctl", "cursorpos", "-j"], timeout=2, env=_hypr_env())
        try:
            position = json.loads(cursor.stdout) if cursor and cursor.returncode == 0 else {}
            return float(position["x"]), float(position["y"])
        except (TypeError, ValueError, KeyError, json.JSONDecodeError):
            return None
    try:
        import pyautogui
        pos = pyautogui.position()
        return float(pos.x), float(pos.y)
    except Exception:
        return None


def _cursor_pos() -> str:
    """Retourne la position du curseur et la fenêtre active."""
    pos = _read_cursor_pos()
    if pos is None:
        return "Position du curseur indisponible."
    x, y = int(round(pos[0])), int(round(pos[1]))
    win = _active_window_info()
    title = _active_window_title()
    cls = win.get("class") or ""
    extra = f" · fenêtre active : {cls or title}" if (cls or title) else ""
    return f"Curseur à ({x},{y}){extra}."


def _raw_move_point(ix: int, iy: int) -> bool:
    """Envoie un seul déplacement curseur au compositeur Wayland/Hyprland."""
    if _WAYLAND:
        if _have("hyprctl"):
            lua = f"hl.dsp.cursor.move({{ x = {ix}, y = {iy} }})"
            if _HAS_WINDOW_INSTANCES:
                try:
                    if _hypr_dispatch_hyprland(legacy_cmd="movecursor", legacy_args=f"{ix} {iy}", lua_cmd=lua):
                        return True
                except Exception:
                    pass
            elif _hypr_dispatch(lua) or _hypr_dispatch("movecursor", f"{ix} {iy}"):
                return True
        if _have("ydotool"):
            try:
                r = _run(["ydotool", "mousemove", "-a", "-x", str(ix), "-y", str(iy)], timeout=2)
                if r.returncode == 0:
                    return True
            except Exception:
                pass
    return False


def _move(x: int, y: int, *, smooth: bool = False, steps: int = 10, duration: float = 0.16) -> str:
    ix, iy = _clamp_to_desktop(int(x), int(y))
    if _WAYLAND:
        if smooth and _have("hyprctl"):
            start = _read_cursor_pos()
            if start is not None and math.hypot(ix - start[0], iy - start[1]) > 12:
                sx, sy = start
                n = max(4, min(24, int(steps)))
                dt = max(0.008, min(0.04, float(duration) / n))
                for i in range(1, n):
                    t = i / n
                    # Courbe cubique douce ease-in-out : déclenche correctement :hover
                    ease = t * t * (3.0 - 2.0 * t)
                    px = int(round(sx + (ix - sx) * ease))
                    py = int(round(sy + (iy - sy) * ease))
                    _raw_move_point(px, py)
                    time.sleep(dt)
        if _have("hyprctl"):
            lua = f"hl.dsp.cursor.move({{ x = {ix}, y = {iy} }})"
            if _HAS_WINDOW_INSTANCES:
                try:
                    if _hypr_dispatch_hyprland(legacy_cmd="movecursor", legacy_args=f"{ix} {iy}", lua_cmd=lua):
                        return f"Souris → ({ix},{iy})"
                except Exception:
                    pass
            elif _hypr_dispatch(lua) or _hypr_dispatch("movecursor", f"{ix} {iy}"):
                return f"Souris → ({ix},{iy})"
        if _have("ydotool"):
            try:
                r = _run(["ydotool", "mousemove", "-a", str(ix), str(iy)], timeout=2)
                if r.returncode == 0:
                    return f"Souris → ({ix},{iy})"
            except Exception as e:
                return f"Échec du mouvement (ydotool) : {e}"
    try:
        import pyautogui
        pyautogui.moveTo(ix, iy, duration=0.2 if smooth else 0.05)
        return f"Souris → ({ix},{iy})"
    except (ImportError, Exception):
        return "Mouvement souris impossible (hyprctl, ydotool ou pyautogui requis)."


def _click(x=None, y=None, button="left", clicks=1, *, smooth: bool = False) -> str:
    button = (button or "left").lower()
    clicks = max(1, min(4, int(clicks or 1)))
    if _WAYLAND and _have("ydotool"):
        try:
            if x is not None and y is not None:
                ix, iy = int(x), int(y)
                # ydotool en absolu dépend de l'accélération du pointeur :
                # Hyprland connaît les coordonnées réelles du bureau.
                moved = _move(ix, iy, smooth=smooth) if smooth else _move(ix, iy)
                if not moved.startswith("Souris →"):
                    return f"Clic annulé : {moved}"
                cursor = _run(["hyprctl", "cursorpos", "-j"], timeout=2,
                              env=_hypr_env()) if _have("hyprctl") else None
                try:
                    position = json.loads(cursor.stdout) if cursor and cursor.returncode == 0 else {}
                    actual_x, actual_y = float(position["x"]), float(position["y"])
                except (TypeError, ValueError, KeyError, json.JSONDecodeError):
                    return "Clic annulé : position du curseur invérifiable."
                if abs(actual_x - ix) > 4 or abs(actual_y - iy) > 4:
                    return (f"Clic annulé : curseur à ({actual_x:.0f},{actual_y:.0f}) "
                            f"au lieu de ({ix},{iy}).")
                # Courte pause pour que les apps Wayland/Electron enregistrent le survol
                time.sleep(0.03)
            mask = _YDOTOOL_BTN.get(button, "0xC0")
            if clicks > 1:
                # Multi-clic atomique en un seul appel (-r N -D 30 ms) : garantit
                # qu'un double/triple clic reste bien sous le seuil système (~250 ms).
                ck = _run(["ydotool", "click", "-r", str(clicks), "-D", "30", mask], timeout=2)
                if not ck:
                    raise RuntimeError(ck.reason())
            else:
                ck = _run(["ydotool", "click", mask], timeout=2)
                if not ck:
                    raise RuntimeError(ck.reason())
            return (f"Clic {button} à ({x},{y})" if x is not None
                    else f"Clic {button} à la position actuelle")
        except Exception as e:
            return f"Échec du clic (ydotool) : {e}"
    try:
        import pyautogui
        if x is not None and y is not None:
            pyautogui.click(x, y, button=button, clicks=clicks)
            return f"Clic {button} à ({x},{y})"
        pyautogui.click(button=button, clicks=clicks)
        return f"Clic {button} à la position actuelle"
    except ImportError:
        return "Aucun outil de souris (ydotool ou pyautogui)."


def _hover(x=None, y=None, description: str = "") -> str:
    """Survole un élément ou des coordonnées (menus déroulants, infobulles)."""
    if description and (x is None or y is None):
        coords = _screen_find(description)
        if coords is None:
            return f"Je n'ai pas trouvé «{description}» à l'écran ; survol annulé."
        x, y = coords
    if x is None or y is None:
        return "Coordonnées x/y ou description requises pour survoler."
    res = _move(int(x), int(y), smooth=True)
    if res.startswith("Souris →"):
        label = f" sur «{description}»" if description else ""
        return f"Curseur positionné{label} à ({int(x)},{int(y)})."
    return res


def _drag(
    x1: Optional[int] = None,
    y1: Optional[int] = None,
    x2: Optional[int] = None,
    y2: Optional[int] = None,
    *,
    from_description: str = "",
    to_description: str = "",
    button: str = "left",
    steps: int = 14,
    duration: float = 0.35,
) -> str:
    """Glisser-déposer fluide et vérifié (bouton maintenu, interpolation, relâchement)."""
    if from_description and (x1 is None or y1 is None):
        coords = _screen_find(from_description)
        if coords is None:
            return f"Glisser-déposer annulé : source «{from_description}» introuvable."
        x1, y1 = coords
    if to_description and (x2 is None or y2 is None):
        coords = _screen_find(to_description)
        if coords is None:
            return f"Glisser-déposer annulé : destination «{to_description}» introuvable."
        x2, y2 = coords
    if None in (x1, y1, x2, y2):
        return "Glisser-déposer impossible : coordonnées départ et arrivée requises."

    sx, sy = _clamp_to_desktop(int(x1), int(y1))
    ex, ey = _clamp_to_desktop(int(x2), int(y2))
    btn = (button or "left").lower()

    if _WAYLAND and _have("ydotool"):
        moved = _move(sx, sy)
        if not moved.startswith("Souris →"):
            return f"Glisser-déposer annulé : {moved}"
        time.sleep(0.04)
        down_mask = _YDOTOOL_DOWN.get(btn, "0x40")
        up_mask = _YDOTOOL_UP.get(btn, "0x80")
        down = _run(["ydotool", "click", down_mask], timeout=2)
        if not down:
            return f"Échec bouton enfoncé (ydotool) : {down.reason()}"
        try:
            n = max(6, min(32, int(steps)))
            dt = max(0.01, min(0.05, float(duration) / n))
            for i in range(1, n + 1):
                t = i / n
                ease = t * t * (3.0 - 2.0 * t)
                px = int(round(sx + (ex - sx) * ease))
                py = int(round(sy + (ey - sy) * ease))
                _raw_move_point(px, py)
                time.sleep(dt)
            time.sleep(0.04)
        finally:
            _run(["ydotool", "click", up_mask], timeout=2)
        return f"Glisser-déposer ({btn}) de ({sx},{sy}) vers ({ex},{ey}) effectué."

    try:
        import pyautogui
        pyautogui.moveTo(sx, sy, duration=0.1)
        pyautogui.dragTo(ex, ey, duration=max(0.15, float(duration)), button=btn)
        return f"Glisser-déposer ({btn}) de ({sx},{sy}) vers ({ex},{ey}) effectué."
    except (ImportError, Exception):
        return "Glisser-déposer impossible (ydotool ou pyautogui requis)."


def _scroll(direction: str, amount: int = 3, x=None, y=None, description: str = "") -> str:
    direction = (direction or "down").lower()
    amount = max(1, min(50, int(amount or 3)))
    if description and (x is None or y is None):
        coords = _screen_find(description)
        if coords is not None:
            x, y = coords
    if x is not None and y is not None:
        _move(int(x), int(y))
        time.sleep(0.03)
    if _WAYLAND and _have("ydotool"):
        dy = amount if direction == "up" else -amount if direction == "down" else 0
        dx = amount if direction == "right" else -amount if direction == "left" else 0
        try:
            # ydotool 1.x : la molette passe par `mousemove -w -- <dx> <dy>`
            # (la sous-commande `ydotool scroll` n'existe pas sur Arch/ydotool >= 1.0).
            r = _run(["ydotool", "mousemove", "-w", "--", str(dx), str(dy)], timeout=2)
            if r.returncode == 0:
                return f"Défilement {direction} x{amount}"
        except Exception:
            pass
    try:
        import pyautogui
        if direction in ("up", "down"):
            pyautogui.scroll(amount if direction == "up" else -amount)
        else:
            pyautogui.hscroll(amount if direction == "right" else -amount)
        return f"Défilement {direction} x{amount}"
    except ImportError:
        return "Défilement impossible (ydotool ou pyautogui requis)."


# ════════════════════════════════════════════════════════════════════════════
# Fenêtres : focus, liste, bureaux
# ════════════════════════════════════════════════════════════════════════════

def _terminal_agent_windows(clients: list, agent_name: str) -> list:
    """Retrouve le terminal d'un agent même si son titre est simplement Kitty."""
    if agent_name not in {"codex", "claude", "agy", "antigravity"}:
        return []
    import psutil
    from actions.agent_process_monitor import _agents

    terminal_pids = set()
    for agent in _agents("agy" if agent_name == "antigravity" else agent_name):
        try:
            terminal_pids.update(p.pid for p in psutil.Process(agent["pid"]).parents())
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return [c for c in clients
            if c.get("pid") in terminal_pids
            and _is_terminal(str(c.get("class") or c.get("initialClass") or ""))]


def _focus_window(title: str) -> str:
    if _WAYLAND and _have("hyprctl"):
        try:
            clients = _hyprctl_json("clients") or []
            needle = (title or "").lower().strip()
            target = None

            # Support des sélecteurs préfixés address:0x... et adresses hexadécimales brutes 0x...
            query_addr = None
            if needle.startswith("address:"):
                query_addr = needle[8:].strip()
            elif needle.startswith("0x"):
                query_addr = needle

            matches = []
            norm_needle = re.sub(r"[\s_\-]+", " ", needle).strip()
            wants_ag_ide = norm_needle in ("antigravity ide",) or "antigravity-ide" in needle
            wants_ag_app = norm_needle in ("antigravity", "antigravity app") or "antigravity-app" in needle
            for c in clients:
                c_addr = str(c.get("address") or "").lower().strip()
                if query_addr and (c_addr == query_addr or c_addr.lstrip("0x") == query_addr.lstrip("0x")):
                    target = c
                    break
                cls_low = str(c.get("class") or c.get("initialClass") or "").lower()
                blob = f"{(c.get('title') or '')} {cls_low}".lower()
                norm_blob = re.sub(r"[\s_\-]+", " ", blob)
                if wants_ag_ide:
                    if "antigravity-ide" in cls_low or "antigravity ide" in norm_blob:
                        matches.append(c)
                elif wants_ag_app:
                    if cls_low in ("antigravity-app", "antigravity") or "antigravity app" in norm_blob:
                        matches.append(c)
                elif needle and (needle in blob or (norm_needle and norm_needle in norm_blob)):
                    matches.append(c)
            # Repli si l'utilisateur a dit « antigravity » et seul antigravity-ide est ouvert
            if not query_addr and not matches and norm_needle == "antigravity":
                for c in clients:
                    cls_low = str(c.get("class") or c.get("initialClass") or "").lower()
                    if "antigravity" in cls_low:
                        matches.append(c)
            if not query_addr:
                if needle in ("terminal", "le terminal", "un terminal"):
                    # Le titre peut devenir « codex » après le lancement.
                    matches = [c for c in clients if _is_terminal(
                        str(c.get("class") or c.get("initialClass") or ""))]
                if not matches:
                    matches = _terminal_agent_windows(clients, needle)
                    if len(matches) > 1:
                        return (f"Plusieurs fenêtres terminal hébergent {needle} : "
                                "précise le bureau ou l'adresse de la fenêtre avant de saisir du texte.")
                if matches:
                    target = matches[0]
                    # Hyprland ne garantit pas l'ordre des clients. L'adresse
                    # du journal identifie la dernière instance lancée.
                    try:
                        from actions import launch_tracker
                        for entry in launch_tracker.live_entries(max_age=600):
                            candidate = next((c for c in matches
                                              if c.get("address") == entry.get("address")), None)
                            if candidate:
                                target = candidate
                                break
                    except Exception:
                        pass
            if not target:
                open_titles = ", ".join(
                    f"«{c.get('title') or c.get('class')}»" for c in clients[:10]
                ) or "aucune"
                return (f"Aucune fenêtre correspondant à «{title}» trouvée. "
                        f"Fenêtres ouvertes : {open_titles}")
            addr = target.get("address")
            # Rejoindre son bureau : déplacer une fenêtre pour y taper une
            # commande détruit le contexte spatial choisi par l'utilisateur.
            switched_ws = False
            try:
                active_ws = _hyprctl_json("activeworkspace") or {}
                current = active_ws.get("id")
                win_ws = (target.get("workspace") or {}).get("id")
                if (current is not None and win_ws is not None
                        and win_ws != current and addr):
                    if not _hypr_dispatch("workspace", str(win_ws)):
                        return f"Impossible de rejoindre le bureau {win_ws} de la fenêtre."
                    switched_ws = True
                    kit.hypr_invalidate()
                    time.sleep(0.08)
            except Exception:
                pass
            focused = False
            if _HAS_WINDOW_INSTANCES and addr:
                focused = bool(_hypr_focus_window(f"address:{addr}"))
            elif addr:
                focused = _hypr_dispatch("focuswindow", f"address:{addr}")
            if not focused:
                return f"Impossible de focaliser la fenêtre «{target.get('title') or target.get('class')}»."
            time.sleep(0.2)
            kit.hypr_invalidate()
            active = _hyprctl_json("activewindow") or {}
            if (isinstance(active, dict) and active.get("address")
                    and active["address"] != addr and switched_ws and addr):
                # Après une transition de bureau, une fenêtre XWayland peut
                # réclamer un second focus une fois le bureau stabilisé.
                if _HAS_WINDOW_INSTANCES:
                    _hypr_focus_window(f"address:{addr}")
                else:
                    _hypr_dispatch("focuswindow", f"address:{addr}")
                time.sleep(0.18)
                kit.hypr_invalidate()
                active = _hyprctl_json("activewindow") or {}
            if isinstance(active, dict) and active.get("address") and active["address"] != addr:
                return "Impossible de confirmer le focus de la fenêtre demandée."
            return f"Fenêtre focalisée : «{target.get('title') or target.get('class')}»"
        except Exception as e:
            return f"Erreur hyprctl lors du focus : {e}"
    if _have("wmctrl"):
        r = _run(["wmctrl", "-a", title], timeout=2)
        if r.returncode == 0:
            return f"Fenêtre focalisée : «{title}»"
        return f"Aucune fenêtre correspondant à «{title}» (wmctrl)."
    if _have("xdotool"):
        r = _run(["xdotool", "search", "--name", title, "windowactivate"],
                 timeout=2)
        if r.returncode == 0:
            return f"Fenêtre focalisée : «{title}»"
        return f"Aucune fenêtre correspondant à «{title}» (xdotool)."
    return "Aucun outil de focus disponible (hyprctl, wmctrl ou xdotool)."


def _list_windows() -> str:
    if _WAYLAND and _have("hyprctl"):
        try:
            clients = _hyprctl_json("clients") or []
            if not clients:
                return "Aucune fenêtre ouverte."
            lines = [
                f"  - [bureau {(c.get('workspace') or {}).get('id', '?')}] "
                f"{c.get('title') or c.get('class') or 'sans titre'}"
                for c in clients
            ]
            return "Fenêtres ouvertes :\n" + "\n".join(lines)
        except Exception as e:
            return f"Impossible de lister les fenêtres : {e}"
    if _have("wmctrl"):
        r = _run(["wmctrl", "-l"], timeout=2)
        return ("Fenêtres ouvertes :\n" + r.stdout.strip()) \
            if r.returncode == 0 and r.stdout.strip() \
            else "Impossible de lister les fenêtres (wmctrl)."
    return "Aucun outil de liste de fenêtres disponible (hyprctl ou wmctrl)."


def _move_to_workspace(title: str, workspace) -> str:
    ws = _parse_workspace_value(workspace)
    if ws is None:
        return f"Numéro de bureau invalide : '{workspace}'."
    if _WAYLAND and _have("hyprctl"):
        try:
            target = None
            title = str(title or "").strip()
            if title.lower() in ("cette fenêtre", "cette fenetre", "la fenêtre", "la fenetre",
                                 "fenêtre", "fenetre", "active", "actuelle"):
                title = ""
            if title:
                needle = title.lower().strip()
                for c in (_hyprctl_json("clients") or []):
                    blob = f"{(c.get('title') or '')} {(c.get('class') or '')}".lower()
                    if needle and needle in blob:
                        target = c
                        break
                if not target:
                    open_titles = ", ".join(
                        f"«{c.get('title') or c.get('class')}»"
                        for c in (_hyprctl_json("clients") or [])[:10]
                    ) or "aucune"
                    return (f"Aucune fenêtre correspondant à «{title}» trouvée. "
                            f"Fenêtres ouvertes : {open_titles}")
            else:
                active = _hyprctl_json("activewindow")
                target = active if isinstance(active, dict) and active.get("address") else None
            if not target:
                return "Aucune fenêtre active à déplacer."
            addr = target.get("address")
            if _HAS_WINDOW_INSTANCES:
                dispatched = _hypr_move_window_to_workspace(f"address:{addr}", ws, follow=False)
            else:
                dispatched = _hypr_dispatch("movetoworkspacesilent", f"{ws},address:{addr}")
            label = target.get("title") or target.get("class") or "active"
            if not dispatched:
                return f"Échec de la commande Hyprland pour «{label}» vers le bureau {ws}."
            if _confirm_window_workspace(str(addr), ws):
                return f"Déplacement confirmé : fenêtre «{label}» sur le bureau {ws}."
            return (f"Déplacement envoyé pour «{label}» vers le bureau {ws}, "
                    "mais Hyprland ne l'a pas confirmé.")
        except Exception as e:
            return f"Échec du déplacement vers le bureau {ws} : {e}"
    if _have("wmctrl"):
        try:
            ws_int = int(ws)
            _run(["wmctrl", "-r", title or ":ACTIVE:", "-t",
                  str(ws_int - 1)], timeout=2, check=True)
            return f"Fenêtre déplacée vers le bureau {ws} (wmctrl)."
        except Exception as e:
            return f"Échec du déplacement : {e}"
    return "Déplacement de fenêtre non supporté sur ce système (hyprctl ou wmctrl requis)."


def _switch_workspace(workspace) -> str:
    ws = _parse_workspace_value(workspace)
    if ws is None:
        return f"Numéro de bureau invalide : '{workspace}'."
    if _WAYLAND and _have("hyprctl"):
        previous = _active_workspace_id()
        dispatched = False
        if _HAS_WINDOW_INSTANCES:
            try:
                dispatched = bool(_hypr_dispatch_hyprland(
                    legacy_cmd="workspace",
                    legacy_args=ws,
                    lua_cmd=f'hl.dsp.focus({{ workspace = "{ws}" }})',
                ))
            except Exception:
                pass
        if not dispatched:
            dispatched = _hypr_dispatch("workspace", ws)
        if dispatched and _confirm_workspace(ws, previous=previous):
            return f"Navigation confirmée : bureau {_active_workspace_id()}. Aucune fenêtre n'a été déplacée."
        if dispatched:
            return (f"Navigation envoyée vers le bureau {ws}, mais Hyprland "
                    "ne l'a pas confirmée. Aucune fenêtre n'a été déplacée.")
        return f"Échec du basculement vers le bureau {ws}."
    if _have("wmctrl"):
        try:
            ws_int = int(ws)
            if _run(["wmctrl", "-s", str(ws_int - 1)], timeout=2):
                return f"Basculé vers le bureau {ws}."
        except ValueError:
            pass
    return "Changement de bureau non supporté sur ce système (hyprctl ou wmctrl requis)."


def _toggle_fullscreen() -> str:
    if _WAYLAND and _have("hyprctl"):
        ok = False
        if _HAS_WINDOW_INSTANCES:
            try:
                ok = _hypr_dispatch_hyprland(
                    legacy_cmd="fullscreen",
                    legacy_args="",
                    lua_cmd="hl.dsp.window.fullscreen()",
                )
            except Exception:
                pass
        if not ok:
            ok = _hypr_dispatch("hl.dsp.window.fullscreen()") or _hypr_dispatch("fullscreen")
        if ok:
            return "Plein écran basculé."
        return "Échec du basculement plein écran (Hyprland)."
    if _have("wmctrl"):
        r = _run(["wmctrl", "-r", ":ACTIVE:", "-b", "toggle,fullscreen"], timeout=2)
        if r.returncode == 0:
            return "Plein écran basculé (wmctrl)."
    return "Action plein écran non supportée."


def _toggle_float() -> str:
    if _WAYLAND and _have("hyprctl"):
        ok = False
        if _HAS_WINDOW_INSTANCES:
            try:
                ok = _hypr_dispatch_hyprland(
                    legacy_cmd="togglefloating",
                    legacy_args="",
                    lua_cmd="hl.dsp.window.float()",
                )
            except Exception:
                pass
        if not ok:
            ok = _hypr_dispatch("hl.dsp.window.float()") or _hypr_dispatch("togglefloating")
        if ok:
            return "Mode flottant basculé."
        return "Échec du basculement mode flottant (Hyprland)."
    return "Action mode flottant non supportée."


def _center_window() -> str:
    if _WAYLAND and _have("hyprctl"):
        ok = False
        if _HAS_WINDOW_INSTANCES:
            try:
                ok = _hypr_dispatch_hyprland(
                    legacy_cmd="centerwindow",
                    legacy_args="",
                    lua_cmd="hl.dsp.window.center()",
                )
            except Exception:
                pass
        if not ok:
            ok = _hypr_dispatch("hl.dsp.window.center()") or _hypr_dispatch("centerwindow")
        if ok:
            return "Fenêtre centrée."
        return "Échec du centrage de la fenêtre (Hyprland)."
    return "Action centrage non supportée."


def _close_window(target: str = "") -> str:
    target = (target or "").strip()
    if _HAS_WINDOW_INSTANCES:
        try:
            if target:
                ok = _hypr_close_window(target)
            else:
                active = _hyprctl_json("activewindow")
                if isinstance(active, dict) and active.get("address"):
                    ok = _hypr_close_window(f"address:{active['address']}")
                else:
                    ok = _hypr_dispatch("killactive")
            if ok:
                return f"Fenêtre{' «' + target + '»' if target else ''} fermée."
        except Exception:
            pass
    elif _WAYLAND and _have("hyprctl"):
        if target:
            ok = _hypr_dispatch("closewindow", target)
        else:
            ok = _hypr_dispatch("killactive")
        if ok:
            return f"Fenêtre{' «' + target + '»' if target else ''} fermée."
    if _have("wmctrl"):
        r = _run(["wmctrl", "-c", target or ":ACTIVE:"], timeout=2)
        if r.returncode == 0:
            return f"Fenêtre{' «' + target + '»' if target else ''} fermée (wmctrl)."
    return f"Impossible de fermer la fenêtre{' «' + target + '»' if target else ''}."


# ════════════════════════════════════════════════════════════════════════════
# Luminosité (brightnessctl, repli sysfs)
# ════════════════════════════════════════════════════════════════════════════

def _brightness_set(value: int) -> str:
    try:
        value = max(0, min(100, int(value)))
    except (TypeError, ValueError):
        return "Valeur de luminosité invalide."
    if _have("brightnessctl"):
        try:
            r = _run(["brightnessctl", "set", f"{value}%"], timeout=3)
            if r.returncode == 0:
                return f"Luminosité réglée à {value}%."
        except Exception:
            pass
    try:
        base = Path("/sys/class/backlight")
        devs = [d for d in base.iterdir() if d.is_dir()]
        if devs:
            dev = devs[0]
            mx = int((dev / "max_brightness").read_text().strip())
            (dev / "brightness").write_text(str(int(mx * value / 100)))
            return f"Luminosité réglée à {value}%."
    except Exception:
        pass
    return ("Impossible de régler la luminosité : installez brightnessctl "
            "(sudo pacman -S brightnessctl) et vérifiez que votre utilisateur "
            "est dans le groupe video.")


def _brightness_get() -> str:
    if _have("brightnessctl"):
        try:
            cur = _run(["brightnessctl", "get"], timeout=2).stdout.strip()
            mx = _run(["brightnessctl", "max"], timeout=2).stdout.strip()
            if cur.isdigit() and mx.isdigit() and int(mx) > 0:
                pct = round(int(cur) * 100 / int(mx))
                return f"Luminosité actuelle : {pct}%."
        except Exception:
            pass
    try:
        base = Path("/sys/class/backlight")
        devs = [d for d in base.iterdir() if d.is_dir()]
        if devs:
            dev = devs[0]
            cur = int((dev / "brightness").read_text().strip())
            mx = int((dev / "max_brightness").read_text().strip())
            return f"Luminosité actuelle : {round(cur * 100 / mx)}%."
    except Exception:
        pass
    return "Impossible de lire la luminosité."


# ════════════════════════════════════════════════════════════════════════════
# État machine et audio PipeWire (lecture légère, sans poller en continu)
# ════════════════════════════════════════════════════════════════════════════

def _system_status() -> str:
    """Instantané borné de la machine, adapté aux deux cœurs disponibles."""
    parts = []
    try:
        load = os.getloadavg()
        parts.append(f"charge 1 min : {load[0]:.2f}")
    except OSError:
        pass
    try:
        memory = {}
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            key, value = line.split(":", 1)
            memory[key] = int(value.strip().split()[0])
        total = memory.get("MemTotal", 0)
        available = memory.get("MemAvailable", 0)
        if total:
            used_pct = round((total - available) * 100 / total)
            parts.append(f"RAM : {used_pct}% utilisée")
    except (OSError, ValueError):
        pass
    active = _active_window_title()
    if active:
        parts.append(f"fenêtre active : {active[:100]}")
    if _WAYLAND and _have("hyprctl"):
        try:
            workspace = _hyprctl_json("activeworkspace") or {}
            if workspace.get("id") is not None:
                parts.append(f"bureau : {workspace['id']}")
        except Exception:
            pass
    if not parts:
        return "État système indisponible."
    return "État ordinateur — " + " · ".join(parts) + "."


def _workspace_overview() -> str:
    """Inventaire compact et déterministe des fenêtres, regroupé par bureau."""
    if not (_WAYLAND and _have("hyprctl")):
        return _list_windows()
    try:
        grouped: Dict[str, list[str]] = {}
        for client in _hyprctl_json("clients") or []:
            workspace = str((client.get("workspace") or {}).get("id", "?"))
            label = str(client.get("title") or client.get("class") or "sans titre").strip()
            grouped.setdefault(workspace, []).append(label[:80])
        if not grouped:
            return "Aucune fenêtre ouverte."
        lines = [f"Bureau {workspace} ({len(windows)}) : " + ", ".join(windows[:8])
                 for workspace, windows in sorted(grouped.items(), key=lambda row: row[0])]
        return "Vue des bureaux :\n" + "\n".join(lines)
    except Exception as exc:
        return f"Vue des bureaux indisponible : {exc}"


def _clipboard_status() -> str:
    """Indique l'état du presse-papiers sans jamais en révéler le contenu."""
    content = _clipboard_current_content()
    if not content:
        return "Presse-papiers vide."
    lines = content.count("\n") + 1
    return f"Presse-papiers prêt : {len(content)} caractères sur {lines} ligne(s)."


def _volume_get() -> str:
    if not _have("wpctl"):
        return "Audio PipeWire indisponible : installez wireplumber et wpctl."
    try:
        result = _run(["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"], timeout=2)
        match = re.search(r"Volume:\s*([0-9.]+)", result.stdout)
        if result.returncode == 0 and match:
            muted = " [MUTED]" in result.stdout.upper()
            return f"Volume système : {round(float(match.group(1)) * 100)}%{' (muet)' if muted else ''}."
    except Exception:
        pass
    return "Impossible de lire le volume système."


def _volume_set(value: Any) -> str:
    try:
        percent = max(0, min(_MAX_VOLUME_PERCENT, int(value)))
    except (TypeError, ValueError):
        return "Valeur de volume invalide : utilisez 0 à 100."
    if not _have("wpctl"):
        return "Audio PipeWire indisponible : installez wireplumber et wpctl."
    try:
        result = _run(["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", f"{percent}%"], timeout=2)
        if result.returncode == 0:
            return f"Volume système réglé à {percent}%."
    except Exception:
        pass
    return "Impossible de régler le volume système."


def _volume_mute(mode: str = "toggle") -> str:
    mode = str(mode or "toggle").lower()
    if mode not in {"toggle", "on", "off"}:
        return "Mode muet invalide : toggle, on ou off."
    if not _have("wpctl"):
        return "Audio PipeWire indisponible : installez wireplumber et wpctl."
    try:
        result = _run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", mode], timeout=2)
        if result.returncode == 0:
            return "Muet audio basculé." if mode == "toggle" else ("Audio coupé." if mode == "on" else "Audio rétabli.")
    except Exception:
        pass
    return "Impossible de modifier le mode muet."


# ════════════════════════════════════════════════════════════════════════════
# Ciblage visuel hybride : OCR local ultra-rapide (Tesseract) + Gemini Vision
# ════════════════════════════════════════════════════════════════════════════

_VISUAL_ONLY_HINTS = (
    "icône", "icone", "icon", "logo", "image", "photo", "avatar", "flèche",
    "fleche", "croix", "engrenage", "roue", "zone de saisie", "champ de saisie",
    "champ texte", "barre de recherche", "input", "slider", "curseur",
    "case à cocher", "checkbox", "toggle", "interrupteur", "bouton rouge",
    "bouton vert", "bouton bleu", "bouton plus", "en haut", "en bas",
    "à gauche", "a gauche", "à droite", "a droite",
)


def _fold_text(s: str) -> str:
    norm = unicodedata.normalize("NFKD", str(s or "").casefold())
    norm = "".join(c for c in norm if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", norm).strip()


def _extract_ocr_label(description: str) -> Optional[str]:
    """Si la description vise un libellé textuel visible (ex. « bouton Envoyer »,
    « Nouvelle discussion »), extrait ce texte pour la passe OCR rapide.
    Renvoie None pour les éléments purement graphiques (icônes, champs vides)."""
    raw = str(description or "").strip()
    if not raw or len(raw) > 80:
        return None
    low = _fold_text(raw)
    # Si un texte entre guillemets explicites est donné, on le prend tel quel.
    quoted = re.search(r"[«\"']([^«»\"']{2,50})[»\"']", raw)
    if quoted:
        return quoted.group(1).strip()
    if any(_fold_text(h) in low for h in _VISUAL_ONLY_HINTS):
        return None
    # Retire les préfixes génériques (« le bouton », « l'onglet », « le lien », « menu »)
    cleaned = re.sub(
        r"^(?:le|la|l['’]|un|une)?\s*(?:bouton|onglet|lien|menu|option|rubrique|texte|label|élément|element)\s+",
        "",
        raw,
        flags=re.IGNORECASE,
    ).strip()
    cleaned = re.sub(r"\s+(?:à|a|sur)\s+l['’]?[ée]cran\s*$", "", cleaned, flags=re.IGNORECASE).strip()
    if not cleaned or len(cleaned) < 2 or len(cleaned.split()) > 5:
        return None
    return cleaned


_VERIFIED_POINTS: List[Tuple[float, int, int, str]] = []
_VERIFIED_POINTS_TTL_S = 25.0
_VERIFIED_POINTS_TOL_PX = 14


def _record_verified_point(x: int, y: int, label: str = "") -> None:
    """Mémorise une coordonnée réellement localisée (OCR / Vision / cursor_pos)."""
    now = time.monotonic()
    _VERIFIED_POINTS[:] = [
        item for item in _VERIFIED_POINTS if (now - item[0]) <= _VERIFIED_POINTS_TTL_S
    ][-24:]
    _VERIFIED_POINTS.append((now, int(x), int(y), str(label or "")))


def _is_verified_point(x: Any, y: Any) -> bool:
    """Vrai si (x, y) correspond à un point récemment mesuré (non deviné)."""
    try:
        ix, iy = int(x), int(y)
    except (TypeError, ValueError):
        return False
    now = time.monotonic()
    for ts, px, py, _lbl in reversed(_VERIFIED_POINTS):
        if (now - ts) > _VERIFIED_POINTS_TTL_S:
            continue
        if abs(px - ix) <= _VERIFIED_POINTS_TOL_PX and abs(py - iy) <= _VERIFIED_POINTS_TOL_PX:
            return True
    return False


def _prepare_ocr_image_for_tsv(src_path: str) -> Tuple[str, float, float, Optional[str]]:
    """Prépare une image (thème sombre inversé, contraste, agrandissement si petite)
    et renvoie ``(chemin_a_ocr, scale_x, scale_y, tmp_a_supprimer)``."""
    try:
        from PIL import Image, ImageOps
    except Exception:
        return src_path, 1.0, 1.0, None
    try:
        with Image.open(src_path) as im:
            orig_w, orig_h = im.size
            if orig_w <= 0 or orig_h <= 0:
                return src_path, 1.0, 1.0, None
            gray = im.convert("L")
            # Sur une petite région recadrée (ex. menu/barre), agrandir 2x rend
            # les petites polices Electron (11-13 px) nettes pour Tesseract.
            scale = 1.0
            max_side = max(orig_w, orig_h)
            if max_side < 700:
                scale = min(2.2, 900.0 / float(max_side))
            elif max_side > 1600:
                scale = 1400.0 / float(max_side)
            if abs(scale - 1.0) > 0.05:
                resamp = getattr(Image, "Resampling", Image).LANCZOS
                gray = gray.resize(
                    (max(1, int(round(orig_w * scale))), max(1, int(round(orig_h * scale)))),
                    resamp,
                )
            probe = gray.resize((32, 32))
            pixels = list(probe.get_flattened_data()) if hasattr(probe, "get_flattened_data") else list(probe.getdata())
            mean = sum(pixels) / max(1, len(pixels))
            if mean < 115.0:
                gray = ImageOps.invert(gray)
            gray = ImageOps.autocontrast(gray, cutoff=2)
            proc_w, proc_h = gray.size
            with tempfile.NamedTemporaryFile(prefix="ano_ocr_prep_", suffix=".png", delete=False) as tf:
                prep_path = tf.name
            gray.save(prep_path, format="PNG", optimize=False)
            return prep_path, proc_w / float(orig_w), proc_h / float(orig_h), prep_path
    except Exception:
        return src_path, 1.0, 1.0, None


def _parse_tesseract_tsv_match(
    tsv_stdout: str,
    needle: str,
    *,
    origin_x: float,
    origin_y: float,
    coord_scale_x: float,
    coord_scale_y: float,
) -> Optional[Tuple[int, int]]:
    """Recherche ``needle`` dans une sortie Tesseract TSV et renvoie son centre bureau."""
    if not tsv_stdout or not needle:
        return None
    lines: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
    for row in tsv_stdout.splitlines()[1:]:
        cols = row.split("\t")
        if len(cols) < 12:
            continue
        word = cols[11].strip()
        if not word:
            continue
        try:
            conf = float(cols[10])
            left, top, w, h = int(cols[6]), int(cols[7]), int(cols[8]), int(cols[9])
        except ValueError:
            continue
        if conf < 40.0 or w <= 0 or h <= 0:
            continue
        key = (cols[2], cols[3], cols[4])
        lines.setdefault(key, []).append({
            "text": _fold_text(word),
            "left": left, "top": top, "right": left + w, "bottom": top + h,
            "conf": conf,
        })

    needle_tokens = [tok for tok in re.split(r"\W+", needle) if tok]
    if not needle_tokens:
        return None

    best: Optional[Tuple[float, float, float]] = None
    for words in lines.values():
        n = len(words)
        k = len(needle_tokens)
        for i in range(n):
            window_words = words[i:i + max(1, k)]
            if len(window_words) < k:
                continue
            joined = " ".join(w["text"] for w in window_words)
            joined_clean = re.sub(r"[^\w\s]", " ", joined)
            joined_clean = re.sub(r"\s+", " ", joined_clean).strip()
            score = 0.0
            if joined_clean == needle:
                score = 1.0
            elif k == 1 and joined_clean == needle_tokens[0]:
                score = 0.98
            elif needle in joined_clean and len(needle) >= 4:
                score = 0.88 * (len(needle) / max(len(joined_clean), 1))
            elif all(tok in joined_clean.split() for tok in needle_tokens):
                score = 0.85
            if score >= 0.82:
                avg_conf = sum(w["conf"] for w in window_words) / len(window_words)
                weighted = score * (0.7 + 0.3 * (avg_conf / 100.0))
                l_px = min(w["left"] for w in window_words)
                t_px = min(w["top"] for w in window_words)
                r_px = max(w["right"] for w in window_words)
                b_px = max(w["bottom"] for w in window_words)
                cx = origin_x + ((l_px + r_px) / 2.0) / max(0.01, coord_scale_x)
                cy = origin_y + ((t_px + b_px) / 2.0) / max(0.01, coord_scale_y)
                if best is None or weighted > best[0]:
                    best = (weighted, cx, cy)
    if best is not None:
        return int(round(best[1])), int(round(best[2]))
    return None


def _ocr_find_text_near(
    label: str,
    region_px: Optional[Tuple[int, int, int, int]] = None,
) -> Optional[Tuple[int, int]]:
    """Localise un libellé texte exact dans une région (ou le moniteur actif).

    Prétraitement thème sombre + agrandissement sur les petites zones pour lire
    fiablement les menus Electron/Antigravity/GTK sombres au pixel près.
    """
    if not (_WAYLAND and _have("grim") and _have("tesseract")):
        return None
    needle = _fold_text(label)
    if len(needle) < 2:
        return None

    mon = _focused_monitor()
    mon_scale = float(mon.get("scale") or 1.0) or 1.0
    origin_x, origin_y = int(mon.get("x", 0)), int(mon.get("y", 0))
    grim_cmd = ["grim"]
    if region_px is not None:
        rx1, ry1, rx2, ry2 = region_px
        rw, rh = int(rx2 - rx1), int(ry2 - ry1)
        if rw >= 24 and rh >= 16:
            origin_x, origin_y = int(rx1), int(ry1)
            grim_cmd += ["-g", f"{origin_x},{origin_y} {rw}x{rh}"]
    elif mon.get("name") and mon["name"] != "default":
        grim_cmd += ["-o", str(mon["name"])]

    tmp_path = None
    prep_path = None
    try:
        with tempfile.NamedTemporaryFile(prefix="ano_ocr_", suffix=".png", delete=False) as tf:
            tmp_path = tf.name
        grim_cmd.append(tmp_path)
        cap = _run(grim_cmd, timeout=2.5, env=_hypr_env())
        if cap.returncode != 0 or not Path(tmp_path).exists():
            return None

        ocr_input, sx, sy, prep_path = _prepare_ocr_image_for_tsv(tmp_path)
        psm_order = ("6", "11") if region_px is not None else ("11",)
        for psm in psm_order:
            ocr = _run(
                ["tesseract", ocr_input, "stdout", "-l", "fra", "--psm", psm, "--oem", "1", "tsv"],
                timeout=3.5,
            )
            if ocr.returncode != 0 or not ocr.stdout:
                ocr = _run(
                    ["tesseract", ocr_input, "stdout", "-l", "eng", "--psm", psm, "--oem", "1", "tsv"],
                    timeout=3.5,
                )
            if ocr.returncode == 0 and ocr.stdout:
                found = _parse_tesseract_tsv_match(
                    ocr.stdout,
                    needle,
                    origin_x=origin_x,
                    origin_y=origin_y,
                    coord_scale_x=mon_scale * sx,
                    coord_scale_y=mon_scale * sy,
                )
                if found is not None:
                    _record_verified_point(found[0], found[1], label)
                    return found
    except Exception:
        return None
    finally:
        for path in (prep_path, tmp_path):
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    pass
    return None


def _ocr_find_text(description: str, *, window_only: bool = False) -> Optional[Tuple[int, int]]:
    """Localise un libellé texte au pixel près via grim + Tesseract TSV (thème sombre inclus).
    Ne retourne une coordonnée que si la correspondance est nette (zéro faux positif)."""
    if not (_WAYLAND and _have("grim") and _have("tesseract")):
        return None
    needle_raw = _extract_ocr_label(description)
    if not needle_raw:
        return None
    region: Optional[Tuple[int, int, int, int]] = None
    if window_only and _have("hyprctl"):
        win = _hyprctl_json("activewindow")
        if isinstance(win, dict) and win.get("at") and win.get("size"):
            wx, wy = int(win["at"][0]), int(win["at"][1])
            ww, wh = int(win["size"][0]), int(win["size"][1])
            if ww >= 40 and wh >= 40:
                region = (wx, wy, wx + ww, wy + wh)
    return _ocr_find_text_near(needle_raw, region_px=region)


def _capture_change_snapshot(
    *,
    max_dim: Tuple[int, int] = (960, 540),
    quality: int = 75,
) -> Optional[Tuple[bytes, Tuple[float, float], Tuple[float, float]]]:
    """Capture rapide du moniteur actif (diff avant/après ou ciblage UI-TARS)."""
    if not (_WAYLAND and _have("grim")):
        return None
    try:
        from core import screen_capture
        mon = screen_capture.get_focused_monitor_name()
        img_bytes, _mime, meta = screen_capture.capture_window_or_screen(
            target="monitor", monitor_name=mon, compress=True,
            max_dim=max_dim, quality=quality,
        )
        origin = meta.get("capture_origin") or (0, 0)
        size = meta.get("capture_size") or (1920, 1080)
        if img_bytes and len(origin) == 2 and len(size) == 2 and size[0] > 0 and size[1] > 0:
            return img_bytes, (float(origin[0]), float(origin[1])), (float(size[0]), float(size[1]))
    except Exception:
        return None
    return None


_LAST_FIND_SOURCE: str = ""


def _screen_find(description: str, *, use_ocr: bool = True, query: str = "") -> Optional[Tuple[int, int]]:
    """Centre réel d'un élément décrit, ou None. Jamais une approximation.

    Pipeline hybride façon Sky / Operator :
    1. Passe OCR locale (grim + Tesseract thème sombre) pour les libellés
       textuels exacts (boutons nommés, menus, onglets) : précision au pixel.
    2. Passe Vision 2 étapes avec grille 0..1000 + gros plan affiné
       (`detect_screen_target_live`).
    """
    global _LAST_FIND_SOURCE
    _LAST_FIND_SOURCE = ""
    if use_ocr:
        ocr_coords = _ocr_find_text(description)
        if ocr_coords is not None:
            _LAST_FIND_SOURCE = "ocr"
            _record_verified_point(ocr_coords[0], ocr_coords[1], description)
            return ocr_coords

    # Passe 2 rapide : serveur UI-TARS-1.5 (Colab GPU ou local) si configuré (~1 s)
    try:
        from core import uitars_client
        if uitars_client.is_available():
            snap = _capture_change_snapshot(max_dim=(1344, 756), quality=88)
            if snap is not None:
                img_bytes, origin, size = snap
                found_tars = uitars_client.locate_element(img_bytes, description, origin, size)
                if found_tars is not None:
                    _LAST_FIND_SOURCE = "ui-tars"
                    _record_verified_point(found_tars[0], found_tars[1], description)
                    return found_tars
    except Exception as exc:
        print(f"[ComputerControl] UI-TARS ignoré, repli vision : {exc}")

    try:
        from ui.visual_pointer import detect_screen_target_live
    except Exception as exc:
        print(f"[ComputerControl] Détection visuelle indisponible : {exc}")
        return None
    try:
        box = detect_screen_target_live(description, query=query) if query else detect_screen_target_live(description)
    except Exception as exc:
        print(f"[ComputerControl] Erreur screen_find : {exc}")
        return None
    if box is None:
        return None
    ymin, xmin, ymax, xmax = box.box
    origin_x, origin_y = box.origin
    width, height = box.size
    if width <= 0 or height <= 0:
        return None
    center_x = origin_x + ((xmin + xmax) / 2.0) / 1000.0 * width
    center_y = origin_y + ((ymin + ymax) / 2.0) / 1000.0 * height
    if not (origin_x <= center_x <= origin_x + width
            and origin_y <= center_y <= origin_y + height):
        print(f"[ComputerControl] Cible « {description} » hors capture, clic annulé.")
        return None
    found = (int(round(center_x)), int(round(center_y)))
    _LAST_FIND_SOURCE = "vision"
    _record_verified_point(found[0], found[1], description)
    return found


def _click_screen_target(
    description: str,
    button: str = "left",
    clicks: int = 1,
    *,
    smooth: bool = False,
    window: str = "",
) -> str:
    """Capture, cible avec précision, clique ET vérifie le changement visuel réel."""
    if window:
        focused = _focus_window(window)
        if not (focused.startswith("Fenêtre") and "focalisée" in focused):
            return f"Clic annulé : {focused}"
        time.sleep(0.15)

    coords = _screen_find(description)
    used_ocr = (_LAST_FIND_SOURCE == "ocr")
    if coords is None:
        return f"Je n'ai pas trouvé «{description}» à l'écran ; aucun clic effectué."

    before_snap = _capture_change_snapshot()
    outcome = (
        _click(x=coords[0], y=coords[1], button=button, clicks=clicks, smooth=smooth)
        if smooth else _click(x=coords[0], y=coords[1], button=button, clicks=clicks)
    )
    if not re.match(r"^Clic (?:left|right|middle) à ", outcome):
        return f"{outcome} Cible «{description}» repérée à {coords}."

    # Vérification objective avant/après : évite d'annoncer « c'est ouvert » si rien n'a réagi.
    if before_snap is not None:
        from core.gui_agent import measure_screen_change

        before_bytes, origin, size = before_snap
        time.sleep(0.28)
        after_snap = _capture_change_snapshot()
        if after_snap is not None:
            click_rel = (
                (coords[0] - origin[0]) / max(1.0, size[0]),
                (coords[1] - origin[1]) / max(1.0, size[1]),
            )
            change = measure_screen_change(before_bytes, after_snap[0], click_rel=click_rel)
            if not change.changed and used_ocr:
                # L'OCR a peut-être visé une occurrence texte non-cliquable :
                # repli automatique sur la vision avec grille + gros plan.
                try:
                    vis_coords = _screen_find(description, use_ocr=False)
                except TypeError:
                    vis_coords = None
                if vis_coords is not None and math.hypot(vis_coords[0] - coords[0], vis_coords[1] - coords[1]) > 20.0:
                    coords = vis_coords
                    retry_out = _click(x=coords[0], y=coords[1], button=button, clicks=clicks)
                    if re.match(r"^Clic (?:left|right|middle) à ", retry_out):
                        time.sleep(0.28)
                        after_retry = _capture_change_snapshot()
                        if after_retry is not None:
                            click_rel2 = (
                                (coords[0] - origin[0]) / max(1.0, size[0]),
                                (coords[1] - origin[1]) / max(1.0, size[1]),
                            )
                            change = measure_screen_change(before_bytes, after_retry[0], click_rel=click_rel2)
            if not change.changed:
                return (
                    f"Clic envoyé sur «{description}» à {coords}, mais aucun changement visuel "
                    "détecté à l'écran (ne prétends pas que le menu ou l'action s'est ouverte ; "
                    "utilise action='ui_task' pour piloter l'interface étape par étape)."
                )
            return f"Clic envoyé et vérifié visuellement sur «{description}» à {coords} (l'écran a réagi)."

    return f"Clic envoyé sur «{description}» à {coords}."


def _click_and_type(
    text: str,
    *,
    description: str = "",
    x: Optional[int] = None,
    y: Optional[int] = None,
    window: str = "",
    clear_first: bool = False,
    press_enter: bool = False,
    mode: str = "auto",
) -> str:
    """Action atomique façon Sky : focalise la fenêtre, clique dans le champ cible,
    vide optionnellement, saisit en Unicode 100 % fidèle et valide si demandé."""
    if not text:
        return "Aucun texte à saisir."
    if window:
        focused = _focus_window(window)
        if not (focused.startswith("Fenêtre") and "focalisée" in focused):
            return f"Saisie annulée : {focused}"
        time.sleep(0.15)
    if x is None or y is None:
        if not description:
            return "Indique une cible (description ou coordonnées x/y) pour click_and_type."
        coords = _screen_find(description)
        if coords is None:
            return f"Champ «{description}» introuvable à l'écran ; aucune saisie effectuée."
        x, y = coords
    click_res = _click(x=int(x), y=int(y), button="left", clicks=1)
    if not re.match(r"^Clic left à ", click_res):
        return f"Saisie annulée : {click_res}"
    time.sleep(0.12)
    if clear_first:
        _clear_line(_is_terminal(_active_window_info()["class"]))
        time.sleep(0.04)
    typed = _type_text(text) if mode == "auto" else _type_text(text, mode=mode)
    if not typed.startswith("Texte tapé"):
        return typed
    _remember_typed(text, submitted=False)
    if press_enter:
        pressed = _press_key("enter")
        if not pressed.startswith("Touche pressée"):
            return f"Texte saisi à ({x},{y}) mais Entrée non validée : {pressed}"
        _last_typed["submitted"] = True
        return f"{typed} dans «{description or f'{x},{y}'}» (validé par Entrée)"
    return f"{typed} dans «{description or f'{x},{y}'}»"


# ════════════════════════════════════════════════════════════════════════════
# Actions applicatives contextuelles (comprend l'app active à l'écran)
# ════════════════════════════════════════════════════════════════════════════

def _app_action(intent: str, window: str = "") -> str:
    """Exécute une action sémantique dans l'APPLICATION OUVERTE à l'écran
    (jamais sur l'interface interne d'ANO-GPT)."""
    if window:
        focused = _focus_window(window)
        if not (focused.startswith("Fenêtre") and "focalisée" in focused):
            return f"Action annulée : {focused}"
        time.sleep(0.15)

    info = _active_window_info()
    cls = (info.get("class") or "").casefold()
    title = _active_window_title().casefold()
    terminal = _is_terminal(cls)
    act = _fold_text(intent).replace(" ", "_").replace("-", "_")

    is_ide = any(k in cls or k in title for k in ("antigravity", "code", "cursor", "windsurf", "zed"))
    is_browser = any(k in cls for k in ("chrome", "chromium", "brave", "firefox", "edge"))

    if act in ("new_chat", "nouvelle_discussion", "nouveau_chat", "new_conversation"):
        if is_ide:
            # Dans Antigravity IDE / VS Code / Cursor : chercher d'abord le vrai
            # bouton visuel « New Chat / Nouvelle discussion / + » dans la fenêtre active.
            for probe in (
                "bouton New Chat ou Nouvelle discussion ou icône plus (+) pour ouvrir une nouvelle conversation dans le panneau agent",
                "New Chat",
                "Nouvelle discussion",
            ):
                coords = _screen_find(probe, use_ocr=(len(probe) < 25))
                if coords is not None:
                    res = _click(x=coords[0], y=coords[1], button="left", clicks=1)
                    if res.startswith("Clic left"):
                        return f"Nouvelle discussion ouverte dans {cls or 'l’application active'} (clic à {coords})."
            # Repli raccourci standard VS Code / Antigravity / Cursor
            res = _hotkey("ctrl", "shift", "l")
            return f"Raccourci nouvelle discussion envoyé dans {cls or 'l’éditeur'} ({res})."
        if is_browser:
            if "chatgpt" in title:
                res = _hotkey("ctrl", "shift", "o")
                return f"Nouvelle discussion ChatGPT déclenchée ({res})."
            for probe in ("New chat", "Nouvelle discussion", "Nouveau chat"):
                coords = _ocr_find_text(probe, window_only=True)
                if coords is not None:
                    res = _click(x=coords[0], y=coords[1])
                    if res.startswith("Clic left"):
                        return f"Nouvelle discussion ouverte dans le navigateur (clic à {coords})."
            coords = _screen_find("bouton nouvelle discussion ou New Chat dans le navigateur", use_ocr=False)
            if coords is not None:
                res = _click(x=coords[0], y=coords[1])
                if res.startswith("Clic left"):
                    return f"Nouvelle discussion ouverte dans le navigateur (clic à {coords})."
            return "Je n'ai pas trouvé le bouton de nouvelle discussion dans le navigateur actif."
        # Autre appli de messagerie / IA
        coords = _screen_find("bouton nouvelle discussion ou nouveau message (+)", use_ocr=False)
        if coords is not None:
            res = _click(x=coords[0], y=coords[1])
            if res.startswith("Clic left"):
                return f"Nouvelle discussion ouverte dans {cls or 'l’application active'} (clic à {coords})."
        return f"Impossible de localiser le bouton nouvelle discussion dans {cls or 'la fenêtre active'}."

    if act in ("new_tab", "nouvel_onglet"):
        return _hotkey("ctrl", "shift", "t") if terminal else _hotkey("ctrl", "t")
    if act in ("close_tab", "fermer_onglet"):
        return _hotkey("ctrl", "shift", "w") if terminal else _hotkey("ctrl", "w")
    if act in ("reopen_tab", "rouvrir_onglet"):
        return _hotkey("ctrl", "shift", "t")
    if act in ("next_tab", "onglet_suivant"):
        return _hotkey("ctrl", "tab")
    if act in ("prev_tab", "previous_tab", "onglet_precedent"):
        return _hotkey("ctrl", "shift", "tab")
    if act in ("find", "rechercher", "chercher"):
        return _hotkey("ctrl", "shift", "f") if terminal else _hotkey("ctrl", "f")
    if act in ("save", "enregistrer", "sauvegarder"):
        return _hotkey("ctrl", "s")
    if act in ("undo", "annuler"):
        return _hotkey("ctrl", "z")
    if act in ("redo", "retablir", "refaire"):
        return _hotkey("ctrl", "shift", "z")
    if act in ("select_all", "tout_selectionner"):
        if terminal:
            return "Tout sélectionner (Ctrl+A) est désactivé dans un terminal (Ctrl+A déplace en début de ligne)."
        return _hotkey("ctrl", "a")
    if act in ("reload", "recharger", "actualiser"):
        return _hotkey("ctrl", "r")
    if act in ("command_palette", "palette"):
        return _hotkey("ctrl", "shift", "p")
    if act in ("zoom_in", "zoomer"):
        return _hotkey("ctrl", "equal")
    if act in ("zoom_out", "dezoomer"):
        return _hotkey("ctrl", "minus")
    if act in ("zoom_reset",):
        return _hotkey("ctrl", "0")
    return (f"Action applicative inconnue : '{intent}'. Choix : new_chat, new_tab, "
            "close_tab, reopen_tab, next_tab, prev_tab, find, save, undo, redo, "
            "select_all, reload, command_palette, zoom_in, zoom_out, zoom_reset.")


# ════════════════════════════════════════════════════════════════════════════
# Parsing local des commandes de contrôle
# ════════════════════════════════════════════════════════════════════════════

def _parse_control_locally(text: str) -> Optional[Dict[str, Any]]:
    """Interprète une commande de contrôle en langage naturel.
    Renvoie un dict {action, params} ou None si non reconnu."""
    t = re.sub(r"\s+", " ", (text or "").lower().strip())
    t = re.sub(r"\b(s'il te pla[iî]t|stp|please|peux[- ]tu|tu peux|tu pourrais|"
               r"je veux|j'aimerais)\b", " ", t).strip()
    if not t:
        return None

    # Bureaux : suivant / précédent / numéro (ordinaux gérés en aval)
    if re.search(r"\b(?:bureau|workspace)\s+suivant\b|\bnext\s+workspace\b", t):
        return {"action": "switch_workspace", "params": {"workspace": "e+1"}}
    if re.search(r"\b(?:bureau|workspace)\s+pr[ée]c[ée]dent\b|\bprevious\s+workspace\b", t):
        return {"action": "switch_workspace", "params": {"workspace": "e-1"}}
    m = re.search(r"(?:passe|va|bascule|change|navigue|rends?-toi)\s+(?:au|sur|vers)?\s*"
                  r"(?:le\s+)?(?:bureau|workspace)\s+(\S+)", t)
    if m:
        return {"action": "switch_workspace", "params": {"workspace": m.group(1)}}
    m = re.search(r"(?:d[ée]place|envoie|mets?)\s+(.+?)\s+(?:vers|au|sur|dans)\s+"
                  r"(?:le\s+)?(?:bureau|workspace)\s+(\S+)", t)
    if m:
        target = m.group(1).strip()
        if target in ("cette fenêtre", "cette fenetre", "la fenêtre", "la fenetre",
                      "fenêtre", "fenetre", "la fenêtre actuelle", "la fenetre actuelle"):
            target = ""
        else:
            target = re.sub(r"^(?:la\s+fen[êe]tre\s+)", "", target).strip()
        return {"action": "move_to_workspace",
                "params": {"title": target, "workspace": m.group(2)}}

    # Fenêtrage : Plein écran / Flottant / Centrer / Fermer
    if re.search(r"\b(?:plein\s+[ée]cran|fullscreen)\b", t):
        return {"action": "fullscreen", "params": {}}
    if re.search(r"\b(?:centre|centrer)\s*(?:la\s+fen[êe]tre|l['\s]application|l['\s]app)?\b", t):
        return {"action": "center", "params": {}}
    if re.search(r"\b(?:rend\s+la\s+fen[êe]tre\s+flottante|mode\s+flottant|flottant[e]?|toggle\s+float)\b", t):
        return {"action": "float", "params": {}}
    m_close = re.search(r"^(?:ferme|fermer|close)\s+(?:la\s+fen[êe]tre\s+|l['\s]application\s+|l['\s]app\s+)?(.*)", t)
    if m_close:
        win = m_close.group(1).strip()
        win = re.sub(r"^(?:cette\s+fen[êe]tre|la\s+fen[êe]tre|l['\s]app)\b", "", win).strip()
        return {"action": "close", "params": {"window": win} if win else {}}

    # Déplacement / survol souris
    m_move = re.search(r"(?:d[ée]place\s+(?:la\s+souris|le\s+curseur)|curseur|souris|bouge\s+la\s+souris)\s+(?:[àa]|en|vers)?\s*(\d+)\s*[,;\s]\s*(\d+)", t)
    if m_move:
        return {"action": "move", "params": {"x": int(m_move.group(1)), "y": int(m_move.group(2))}}
    if re.search(r"\b(?:o[ùu]\s+est\s+le\s+curseur|position\s+(?:du\s+curseur|de\s+la\s+souris))\b", t):
        return {"action": "cursor_pos", "params": {}}
    m_hover = re.search(r"^(?:survole|passe\s+la\s+souris\s+sur|hover)\s+(.+)$", t)
    if m_hover:
        target = m_hover.group(1).strip()
        cm = re.match(r"(\d+)\s*[,;]\s*(\d+)", target)
        if cm:
            return {"action": "hover", "params": {"x": int(cm.group(1)), "y": int(cm.group(2))}}
        return {"action": "hover", "params": {"description": target}}

    # Actions applicatives fréquentes dans la fenêtre active
    if re.search(r"\b(?:ouvre|cr[ée]e|lance)\s+(?:une\s+)?nouvelle\s+(?:discussion|conversation)\b|\bnouveau\s+chat\b|\bnew\s+chat\b", t):
        return {"action": "app_action", "params": {"intent": "new_chat"}}
    if re.search(r"\b(?:ouvre|cr[ée]e)\s+un\s+nouvel\s+onglet\b", t):
        return {"action": "app_action", "params": {"intent": "new_tab"}}
    if re.search(r"\bferme\s+(?:cet|l['’])\s*onglet\b", t):
        return {"action": "app_action", "params": {"intent": "close_tab"}}

    # Saisie
    m = re.search(
        r"^(?:tape|[ée]cris?|saisis?|entre|type)\s+"
        r"(?:le\s+texte\s+|le\s+mot\s+|la\s+phrase\s+|la\s+commande\s+)?"
        r"[\"']?(.+?)[\"']?"
        r"(?:\s+(?:dans|sur)\s+(?:la\s+fen[êe]tre\s+|l['\s]application\s+|l['\s]app\s+|le\s+programme\s+)?[\"']?(.+?)[\"']?)?$",
        t
    )
    if m:
        text_val = m.group(1).strip()
        win_val = m.group(2).strip() if m.group(2) else ""
        win_val = re.sub(r"^(?:le\s+|la\s+|l['\s]|les\s+)", "", win_val).strip()
        press_enter = False
        if re.search(r"\s+et\s+(?:appuie\s+sur\s+entr[ée]e|valide)\b", text_val):
            text_val = re.sub(r"\s+et\s+(?:appuie\s+sur\s+entr[ée]e|valide)\b", "", text_val).strip()
            press_enter = True
        params_dict = {"text": text_val}
        if win_val:
            params_dict["window"] = win_val
        if press_enter:
            params_dict["press_enter"] = True
        return {"action": "type", "params": params_dict}

    # Effacement (avant « Touches » : « efface » n'est pas une touche)
    m = re.search(r"^(?:efface|effacer|supprime|enl[èe]ve)\b(.*)$", t)
    if m:
        rest = m.group(1)
        n = re.search(r"(\d+)\s*(?:caract[èe]res?|lettres?)", rest)
        if n:
            return {"action": "erase", "params": {"count": int(n.group(1))}}
        # « efface ce que j'ai écrit » : texte de l'utilisateur, pas d'ANO —
        # il n'y a rien à retirer caractère par caractère, c'est la ligne.
        if re.search(r"\b(?:tout|toute\s+la\s+ligne|la\s+ligne|le\s+champ)\b", rest) or \
                re.search(r"\bj\W?ai\s+(?:[ée]crit|tap[ée])", rest):
            return {"action": "erase", "params": {"scope": "all"}}
        if re.search(r"\b(?:dernier\s+)?mot\b", rest):
            return {"action": "erase", "params": {"scope": "word"}}
        return {"action": "erase", "params": {"scope": "last"}}

    # Presse-papiers
    if re.search(r"\bcolle\b|\bpaste\b|ctrl\+v", t):
        return {"action": "paste", "params": {}}
    if re.search(r"\bcopie\b|\bcopy\b|ctrl\+c", t):
        return {"action": "copy", "params": {}}

    # Clic (coordonnées ou description)
    m = re.search(r"(?:clique|click)\s+(?:sur\s+|[àa]\s+|au\s+|en\s+)?[\"']?(.+?)[\"']?$", t)
    if m:
        target = m.group(1).strip()
        cm = re.match(r"(\d+)\s*[,;]\s*(\d+)", target)
        if cm:
            return {"action": "click",
                    "params": {"x": int(cm.group(1)), "y": int(cm.group(2))}}
        return {"action": "click", "params": {"description": target}}

    # Défilement
    m = re.search(r"(?:d[ée]file|fais\s+d[ée]filer|scroll)\s+(?:vers\s+(?:le\s+|la\s+)?|vers\s+|en\s+)?"
                  r"(haut|bas|gauche|droite|up|down|left|right)"
                  r"(?:\s+de\s+(\d+))?", t)
    if m:
        dm = {"haut": "up", "bas": "down", "gauche": "left", "droite": "right",
              "up": "up", "down": "down", "left": "left", "right": "right"}
        return {"action": "scroll",
                "params": {"direction": dm.get(m.group(1), "down"),
                           "amount": int(m.group(2)) if m.group(2) else 3}}

    # Touches
    m = re.search(r"(?:appuie\s+sur|presse?|press)\s+(?:la\s+touche\s+)?([\w+]+)", t)
    if m:
        return {"action": "press", "params": {"keys": m.group(1)}}

    # Focus fenêtre
    m = re.search(r"(?:focalise|bascule\s+sur|va\s+sur|focus)\s+"
                  r"(?:la\s+fen[êe]tre\s+|l'application\s+|l'app\s+|le\s+programme\s+)?"
                  r"(.+)$", t)
    if m:
        return {"action": "focus", "params": {"title": m.group(1).strip()}}

    # Divers
    if re.search(r"\bliste\s+les\s+fen[êe]tres\b|\blist\s+windows\b", t):
        return {"action": "list_windows", "params": {}}
    if re.search(r"\b(capture|screenshot)\b", t):
        return {"action": "screenshot", "params": {}}
    m = re.search(r"attends?\s+(\d+)\s*s?|pause\s+(\d+)", t)
    if m:
        return {"action": "wait",
                "params": {"seconds": int(m.group(1) or m.group(2))}}
    m = re.search(r"(?:r[èe]gle|mets?|ajuste|d[ée]finis?)\s+(?:la\s+)?"
                  r"(?:luminosit[ée]|brillance)\s+(?:[àa]|sur)\s+(\d+)\s*%?", t)
    if m:
        return {"action": "brightness_set", "params": {"value": int(m.group(1))}}
    if re.search(r"\b(?:[ée]tat|statut|sant[ée])\s+(?:du\s+)?(?:pc|syst[èe]me|ordinateur)\b", t):
        return {"action": "system_status", "params": {}}
    if re.search(r"\b(?:vue|[ée]tat|liste)\s+(?:des\s+)?(?:bureaux|workspaces)\b", t):
        return {"action": "workspace_overview", "params": {}}
    if re.search(r"\b(?:statut|[ée]tat)\s+(?:du\s+)?presse[- ]papiers\b", t):
        return {"action": "clipboard_status", "params": {}}
    m = re.search(r"(?:r[èe]gle|mets?|baisse|monte)\s+(?:le\s+)?volume\s+(?:[àa]|sur)\s*(\d+)\s*%?", t)
    if m:
        return {"action": "volume_set", "params": {"value": int(m.group(1))}}
    if re.search(r"\b(?:coupe|active|d[ée]sactive|mute|muet)\s+(?:le\s+)?(?:son|audio|volume)\b", t):
        return {"action": "volume_mute", "params": {"mode": "toggle"}}
    if re.search(r"\b(?:quel\s+est\s+le\s+)?volume\b", t):
        return {"action": "volume_get", "params": {}}
    return None


def _detect_action_via_ai(description: str) -> Optional[Dict]:
    """Fallback IA si le parsing local échoue."""
    api_key = _get_api_key()
    if not api_key:
        return None
    try:
        from google import genai
        client = genai.Client(api_key=api_key)
        prompt = f"""Tu es un assistant de contrôle d'ordinateur. L'utilisateur a dit : "{description}"
Actions possibles : type, paste, copy, click, scroll, press, focus, screenshot, wait, brightness_set, switch_workspace, move_to_workspace, list_windows.
Pour 'switch_workspace', si l'utilisateur demande le bureau suivant, renvoie {{"action":"switch_workspace","params":{{"workspace":"e+1"}}}}. S'il demande le précédent, renvoie {{"action":"switch_workspace","params":{{"workspace":"e-1"}}}}. S'il demande un bureau spécifique (ex: 2), renvoie {{"action":"switch_workspace","params":{{"workspace":"2"}}}}.
Pour 'type', renvoie {{"action":"type","params":{{"text":"..."}}}}.
Pour 'click', si c'est un texte à trouver à l'écran, utilise {{"action":"click","params":{{"description":"..."}}}}, si ce sont des coordonnées, utilise {{"action":"click","params":{{"x":..,"y":..}}}}.
Réponds UNIQUEMENT par un objet JSON valide."""
        resp = client.models.generate_content(model=FAST_MODEL,
                                              contents=prompt)
        text = (resp.text or "").strip()
        json_match = re.search(r'\{.*\}', text, re.DOTALL)
        if json_match:
            return json.loads(json_match.group(0))
    except Exception as e:
        print(f"[ComputerControl] Erreur IA : {e}")
    return None


# ════════════════════════════════════════════════════════════════════════════
# Données aléatoires / utilisateur
# ════════════════════════════════════════════════════════════════════════════

_FIRST_NAMES = ["Alex", "Jordan", "Taylor", "Morgan", "Casey", "Riley", "Drew", "Quinn"]
_LAST_NAMES = ["Smith", "Johnson", "Williams", "Brown", "Jones", "Garcia", "Miller"]
_DOMAINS = ["gmail.com", "yahoo.com", "outlook.com", "proton.me"]


def _random_data(dtype: str) -> str:
    dt = (dtype or "name").lower().strip()
    if dt == "name":
        return f"{random.choice(_FIRST_NAMES)} {random.choice(_LAST_NAMES)}"
    if dt == "email":
        return (f"{random.choice(_FIRST_NAMES).lower()}."
                f"{random.choice(_LAST_NAMES).lower()}"
                f"{random.randint(10, 99)}@{random.choice(_DOMAINS)}")
    if dt == "password":
        return ''.join(random.choices(string.ascii_letters + string.digits + "!@#", k=12))
    if dt == "phone":
        return f"+1{random.randint(200, 999)}{random.randint(1000000, 9999999)}"
    return f"random {dt} {random.randint(1000, 9999)}"


def _user_data(field: str) -> str:
    try:
        mem = json.loads(_MEMORY_PATH.read_text(encoding="utf-8"))
        return mem.get("identity", {}).get(field, {}).get("value", "")
    except Exception:
        return ""


# ════════════════════════════════════════════════════════════════════════════
# Point d'entrée
# ════════════════════════════════════════════════════════════════════════════

_CANONICAL_MAP = {
    "type": "type", "tape": "type", "écris": "type", "ecris": "type",
    "saisis": "type", "entre": "type", "type_text": "type",
    "click_and_type": "click_and_type", "clique_et_tape": "click_and_type",
    "clique_et_ecris": "click_and_type", "fill": "click_and_type", "remplis": "click_and_type",
    "ui_task": "ui_task", "gui_task": "ui_task", "control_ui": "ui_task",
    "interact": "ui_task", "select_option": "ui_task", "tache_ui": "ui_task",
    "app_action": "app_action", "action_app": "app_action",
    "erase": "erase", "efface": "erase", "effacer": "erase", "delete_text": "erase",
    "backspace": "erase", "undo_type": "erase", "supprime": "erase",
    "paste": "paste", "colle": "paste",
    "copy": "copy", "copie": "copy",
    "click": "click", "clique": "click",
    "double_click": "double_click", "double_clic": "double_click",
    "triple_click": "triple_click", "triple_clic": "triple_click",
    "right_click": "right_click", "clic_droit": "right_click",
    "middle_click": "middle_click", "clic_milieu": "middle_click",
    "hover": "hover", "survole": "hover",
    "drag": "drag", "drag_and_drop": "drag", "glisse": "drag", "glisser_deposer": "drag",
    "cursor_pos": "cursor_pos", "position_curseur": "cursor_pos",
    "move": "move", "déplace_souris": "move", "deplace_souris": "move",
    "mouse_move": "move", "souris": "move",
    "scroll": "scroll", "scroll_at": "scroll", "défile": "scroll", "defile": "scroll", "défiler": "scroll",
    "press": "press", "appuie": "press", "hotkey": "hotkey",
    "focus": "focus", "focus_window": "focus", "window_focus": "focus",
    "focalise": "focus", "bascule": "focus",
    "fullscreen": "fullscreen", "plein_écran": "fullscreen", "plein_ecran": "fullscreen", "pleinecran": "fullscreen",
    "float": "float", "flottant": "float", "flottante": "float", "toggle_float": "float",
    "center": "center", "centrer": "center", "centre": "center",
    "close": "close", "ferme": "close", "fermer": "close", "close_window": "close",
    "move_to_workspace": "move_to_workspace", "déplace_bureau": "move_to_workspace",
    "switch_workspace": "switch_workspace", "change_bureau": "switch_workspace",
    "list_windows": "list_windows", "liste_fenetres": "list_windows",
    "screenshot": "screenshot", "capture": "screenshot",
    "wait": "wait", "attends": "wait", "pause": "wait",
    "brightness_set": "brightness_set", "brightness_get": "brightness_get",
    "system_status": "system_status", "status": "system_status", "état": "system_status", "etat": "system_status",
    "workspace_overview": "workspace_overview", "vue_bureaux": "workspace_overview",
    "clipboard_status": "clipboard_status",
    "volume_get": "volume_get", "volume": "volume_get",
    "volume_set": "volume_set", "volume_mute": "volume_mute", "mute": "volume_mute",
}


@kit.action("computer_control")
def computer_control(parameters: dict, **kwargs) -> str:
    """
    Point d'entrée principal. Accepte soit une action explicite, soit une
    description en langage naturel.
    parameters :
      action      : nom canonique de l'action
      description : commande en français/anglais
      valeur(s) selon l'action (text, x, y, direction, amount, title,
      keys, seconds, workspace, value, ...)
    """
    params = parameters or {}
    action_raw = str(params.get("action", "") or "").strip().lower()
    description = str(params.get("description", "") or "").strip()

    # Interprétation locale puis IA d'une description
    if description and not action_raw:
        local = _parse_control_locally(description)
        if local:
            action_raw = local["action"]
            for k, v in local["params"].items():
                if k not in params or params[k] is None:
                    params[k] = v
        else:
            ai_detected = _detect_action_via_ai(description)
            if ai_detected and ai_detected.get("action"):
                action_raw = ai_detected["action"]
                for k, v in ai_detected.get("params", {}).items():
                    if k not in params or params[k] is None:
                        params[k] = v
            else:
                return "Je n'ai pas compris cette commande de contrôle. Pouvez-vous reformuler ?"
    if not action_raw:
        return "Aucune action demandée."

    action = _CANONICAL_MAP.get(action_raw, action_raw)
    print(f"[ComputerControl] ▶ {action} {params}")

    # Garde anti-coordonnées inventées (activé par le dispatcher sur les appels
    # du modèle vocal quand l'utilisateur n'a pas dicté de coordonnées x,y) :
    # bloque un clic/survol à l'aveugle sur des pixels devinés ou 0..1000 bruts.
    if (params.get("_reject_unanchored_coords")
            and action in {"click", "double_click", "triple_click", "right_click", "middle_click", "hover", "move"}
            and not params.get("description")
            and params.get("x") is not None and params.get("y") is not None
            and not _is_verified_point(params.get("x"), params.get("y"))):
        return (
            f"Clic annulé : les coordonnées ({params.get('x')},{params.get('y')}) "
            "n'ont pas été localisées sur l'écran (ne devine jamais x/y et n'utilise "
            "jamais des boîtes 0-1000 comme pixels). Appelle computer_control avec "
            "action='ui_task' et goal='<tâche complète>' ou action='screen_click' "
            "avec description='<libellé ou bouton visible>'."
        )

    try:
        if action == "ui_task":
            goal = str(
                params.get("goal") or params.get("description")
                or params.get("text") or params.get("intent") or ""
            ).strip()
            if not goal:
                return "Précise l'objectif graphique dans 'goal' pour ui_task."
            from core.gui_agent import run_gui_task
            res = run_gui_task(
                goal,
                window=str(params.get("window") or params.get("title") or ""),
                max_steps=int(params.get("max_steps") or 6),
                player=kwargs.get("player"),
            )
            return res.as_text()
        elif action == "type":
            text = _terminal_command_from_voice_text(params.get("text", ""))
            if not text:
                return "Aucun texte à taper."
            target_win = params.get("window") or params.get("title")
            if (not target_win and text.startswith("/")
                    and _last_typed.get("submitted")
                    and _is_terminal(str(_last_typed.get("class") or ""))
                    and time.monotonic() - _last_typed.get("at", 0) < _LAST_TYPED_TTL_S
                    and _last_typed.get("address")):
                # Suite d'une commande interactive comme « codex » : une
                # commande /usage doit rester dans la même fenêtre exacte.
                target_win = f"address:{_last_typed['address']}"
            if target_win:
                focused = _focus_window(str(target_win))
                if not (focused.startswith("Fenêtre") and "focalisée" in focused):
                    return f"Saisie annulée : {focused}"
                time.sleep(0.15)
            res = _type_text(text) if not params.get("mode") else _type_text(text, mode=str(params.get("mode")))
            if not res.startswith("Texte tapé"):
                return res
            press_enter_val = params.get("press_enter")
            if press_enter_val is None:
                press_enter_val = params.get("enter")
            submit = press_enter_val is True or str(press_enter_val).lower() in ("true", "1", "yes")
            _remember_typed(text, submitted=False)
            if submit:
                pressed = _press_key("enter")
                if not pressed.startswith("Touche pressée"):
                    return f"Commande non validée : {pressed}. Le texte a été saisi, sans confirmation d'Entrée."
                _last_typed["submitted"] = True
                res = f"{res} (validé par Entrée)"
            return res
        elif action == "click_and_type":
            press_enter_val = params.get("press_enter")
            if press_enter_val is None:
                press_enter_val = params.get("enter")
            submit = press_enter_val is True or str(press_enter_val).lower() in ("true", "1", "yes")
            return _click_and_type(
                str(params.get("text") or ""),
                description=str(params.get("description") or ""),
                x=params.get("x"),
                y=params.get("y"),
                window=str(params.get("window") or params.get("title") or ""),
                clear_first=bool(params.get("clear_first", False)),
                press_enter=submit,
                mode=str(params.get("mode") or "auto"),
            )
        elif action == "app_action":
            intent = str(params.get("intent") or params.get("value") or params.get("description") or "").strip()
            if not intent:
                return "Précise l'action applicative (ex. new_chat, new_tab, close_tab, find, save)."
            return _app_action(intent, window=str(params.get("window") or params.get("title") or ""))
        elif action == "paste":
            content = _clipboard_current_content()
            if not content:
                return "Le presse-papiers est vide. Utilisez 'copie' d'abord ou 'tape <texte>'."
            return _clipboard_paste()
        elif action == "copy":
            _hotkey("ctrl", "c")
            return "Contenu copié."
        elif action == "click":
            if params.get("description"):
                return _click_screen_target(
                    str(params["description"]),
                    button=str(params.get("button") or "left"),
                    clicks=int(params.get("clicks", 1)),
                    smooth=bool(params.get("smooth", False)),
                    window=str(params.get("window") or params.get("title") or ""),
                )
            x = params.get("x")
            y = params.get("y")
            button = params.get("button", "left")
            clicks = int(params.get("clicks", 1))
            return _click(x=x, y=y, button=button, clicks=clicks, smooth=bool(params.get("smooth", False))) if params.get("smooth") else _click(x=x, y=y, button=button, clicks=clicks)
        elif action == "scroll":
            return _scroll(
                params.get("direction", "down"),
                int(params.get("amount", 3)),
                x=params.get("x"),
                y=params.get("y"),
                description=str(params.get("description") or ""),
            )
        elif action == "press":
            return _press_key(params.get("keys", "") or params.get("key", ""))
        elif action == "hotkey":
            keys = params.get("keys", "") or params.get("key", "")
            if not keys:
                return "Aucune combinaison de touches fournie."
            parts = [k.strip() for k in re.split(r"[+\s]+", keys) if k.strip()]
            return _hotkey(*parts) if parts else "Combinaison de touches invalide."
        elif action == "double_click":
            if params.get("description"):
                return _click_screen_target(str(params["description"]), button=str(params.get("button") or "left"), clicks=2)
            return _click(x=params.get("x"), y=params.get("y"),
                          button=params.get("button", "left"), clicks=2)
        elif action == "triple_click":
            if params.get("description"):
                return _click_screen_target(str(params["description"]), button="left", clicks=3)
            return _click(x=params.get("x"), y=params.get("y"), button="left", clicks=3)
        elif action == "right_click":
            if params.get("description"):
                return _click_screen_target(str(params["description"]), button="right", clicks=1)
            return _click(x=params.get("x"), y=params.get("y"),
                          button="right", clicks=1)
        elif action == "middle_click":
            if params.get("description"):
                return _click_screen_target(str(params["description"]), button="middle", clicks=1)
            return _click(x=params.get("x"), y=params.get("y"), button="middle", clicks=1)
        elif action == "hover":
            return _hover(x=params.get("x"), y=params.get("y"), description=str(params.get("description") or ""))
        elif action == "drag":
            return _drag(
                x1=params.get("x1", params.get("x")),
                y1=params.get("y1", params.get("y")),
                x2=params.get("x2", params.get("to_x")),
                y2=params.get("y2", params.get("to_y")),
                from_description=str(params.get("from_description") or ""),
                to_description=str(params.get("to_description") or ""),
                button=str(params.get("button") or "left"),
            )
        elif action == "cursor_pos":
            return _cursor_pos()
        elif action == "move":
            x, y = params.get("x"), params.get("y")
            if x is None or y is None:
                return "Coordonnées x/y requises pour déplacer la souris."
            return _move(int(x), int(y), smooth=bool(params.get("smooth", False))) if params.get("smooth") else _move(int(x), int(y))
        elif action == "clear_field":
            return _erase("all")
        elif action == "erase":
            return _erase(str(params.get("scope") or "last"), params.get("count"))
        elif action == "smart_type":
            text = params.get("text", "")
            if not text:
                return "Aucun texte à taper."
            if params.get("clear_first", True):
                _clear_line(_is_terminal(_active_window_info()["class"]))
            res = _type_text(text)
            if res.startswith("Texte tapé"):
                _remember_typed(text, submitted=False)
            return res
        elif action == "screen_find":
            desc = params.get("description", "")
            if not desc:
                return "Aucune description fournie pour la recherche à l'écran."
            coords = _screen_find(desc)
            return (f"Trouvé «{desc}» à {coords}." if coords
                    else f"Je n'ai pas trouvé «{desc}» à l'écran.")
        elif action == "screen_click":
            desc = params.get("description", "")
            if not desc:
                return "Aucune description fournie."
            return _click_screen_target(
                str(desc),
                window=str(params.get("window") or params.get("title") or ""),
            )
        elif action == "move_to_workspace":
            ws = params.get("workspace", params.get("value"))
            if ws is None:
                return "Numéro de bureau manquant."
            return _move_to_workspace(params.get("title", ""), ws)
        elif action == "switch_workspace":
            ws = params.get("workspace", params.get("value"))
            if ws is None:
                return "Numéro de bureau manquant."
            return _switch_workspace(ws)
        elif action == "list_windows":
            return _list_windows()
        elif action == "focus":
            title = params.get("title", "") or params.get("window", "")
            if not title:
                return "Aucun titre de fenêtre fourni."
            return _focus_window(title)
        elif action == "fullscreen":
            return _toggle_fullscreen()
        elif action == "float":
            return _toggle_float()
        elif action == "center":
            return _center_window()
        elif action == "close":
            target = params.get("window") or params.get("title", "")
            return _close_window(str(target) if target else "")
        elif action == "screenshot":
            path = take_screenshot(params.get("path"))
            return f"Capture d'écran sauvegardée : {path}"
        elif action == "wait":
            secs = min(float(params.get("seconds", 1)), 30)
            time.sleep(secs)
            return f"Pause de {secs} seconde(s)."
        elif action == "brightness_set":
            return _brightness_set(int(params.get("value", 50)))
        elif action == "brightness_get":
            return _brightness_get()
        elif action == "system_status":
            return _system_status()
        elif action == "workspace_overview":
            return _workspace_overview()
        elif action == "clipboard_status":
            return _clipboard_status()
        elif action == "volume_get":
            return _volume_get()
        elif action == "volume_set":
            return _volume_set(params.get("value", params.get("volume", 50)))
        elif action == "volume_mute":
            return _volume_mute(params.get("mode", "toggle"))
        elif action == "random_data":
            return _random_data(params.get("type", "name"))
        elif action == "user_data":
            return _user_data(params.get("field", "name"))
        else:
            return f"Action inconnue : '{action_raw}'."
    except Exception as e:
        print(f"[ComputerControl] ❌ {e}")
        return f"Échec de l'action '{action_raw}' : {e}"


# ════════════════════════════════════════════════════════════════════════════
# Test direct
# ════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1:
        print(computer_control({"description": " ".join(sys.argv[1:])}))
    else:
        print("Usage: python computer_control.py <commande naturelle>")
