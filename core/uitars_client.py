"""core/uitars_client.py — Client rapide pour un serveur GUI spécialisé (UI-TARS-1.5-7B).

Permet de piloter le PC via un modèle dédié de Computer-Use hébergé sur
Google Colab (GPU T4/L4 gratuit ou Pro) ou tout serveur OpenAI-compatible
local/distant :
  - 1 seule passe vision+action par étape (~0,8 à 1,5 s sur Colab T4) ;
  - coordonnées natives UI-TARS-1.5 alignées au multiple de 28 exact
    (zéro dérive de ``smart_resize``) ;
  - circuit breaker court (45 s) si le serveur Colab est éteint, pour retomber
    instantanément sur Azure sans bloquer la voix.
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from core import action_kit as kit

DEFAULT_MODEL = "ByteDance-Seed/UI-TARS-1.5-7B"
MODEL_PRESETS = {
    "uitars": "ByteDance-Seed/UI-TARS-1.5-7B",
    "qwen3-vl": "Qwen/Qwen3-VL-8B-Instruct",
    "holo3": "Hcompany/Holo3-35B-A3B",
}
_PATCH_FACTOR = 28
_MAX_IMAGE_PIXELS = 675_000  # 1092x616 en 16:9 : ratio exact et ~31 % plus rapide sur T4
_DEFAULT_TIMEOUT_S = 28.0
_UNAVAILABLE_COOLDOWN_S = 45.0

_unavailable_until = 0.0


def coord_space_for_model(model_id: str) -> str:
    """Renvoie l'espace de coordonnées natif du modèle :
    - ``norm1000`` (0..1000) pour Holo3-35B-A3B, Qwen3-VL et Qwen3.5 ;
    - ``pixel`` (pixels absolus de l'image smart_resize) pour UI-TARS-1.5 / Qwen2.5-VL.
    """
    low = (model_id or "").lower()
    if any(tok in low for tok in ("holo3", "qwen3-vl", "qwen3.5", "qwen3_vl")):
        return "norm1000"
    return "pixel"


_COMPUTER_USE_TEMPLATE = """You are a GUI agent. You are given a task and your action history, with screenshots. You need to perform the next action to complete the task.

## Output Format
```
Thought: ...
Action: ...
```

## Action Space
click(start_box='<|box_start|>(x1,y1)<|box_end|>')
left_double(start_box='<|box_start|>(x1,y1)<|box_end|>')
right_single(start_box='<|box_start|>(x1,y1)<|box_end|>')
drag(start_box='<|box_start|>(x1,y1)<|box_end|>', end_box='<|box_start|>(x3,y3)<|box_end|>')
hotkey(key='')
type(content='') # If you want to submit your input, use "\\n" at the end of `content`.
scroll(start_box='<|box_start|>(x1,y1)<|box_end|>', direction='down or up or right or left')
wait() # Sleep for a moment and take a screenshot to check for any changes.
finished(content='xxx') # Use ONLY when the current screenshot visually confirms the task is complete. If the requested option does not exist in the open menu, call finished(content='NOT_FOUND: ...') listing the visible options.
call_user() # Use ONLY for passwords, 2FA, CAPTCHA, or payments. Never use it for normal UI clicks.

## Note
- Keep Thought to ONE short sentence in English, then output ONE exact Action.
- For browser search/URL requests, the browser address bar at the top works as the search bar too.
- Never repeat the exact same click if the history says the screen did not change.{coord_note}

## Action History
{history}

## User Instruction
{instruction}
"""

_GROUNDING_TEMPLATE = """You are a GUI grounding agent. Locate the requested UI element on the screenshot.

## Output Format
```
Thought: ...
Action: ...
```

## Action Space
click(start_box='<|box_start|>(x1,y1)<|box_end|>')
finished(content='NOT_FOUND') # ONLY if the element is genuinely absent from this screenshot.

## Note
- Keep Thought to 1 short sentence in English, then output click(...) on the exact center of the target element.
- If the user asks for a search bar in a browser and only the top address/URL bar is visible, click the address bar.{coord_note}

## Target Element
{instruction}
"""


@dataclass(frozen=True)
class UiTarsConfig:
    endpoint: str
    api_key: str = ""
    model: str = DEFAULT_MODEL
    timeout_s: float = _DEFAULT_TIMEOUT_S


@dataclass(frozen=True)
class UiTarsAction:
    """Action structurée extraite d'une réponse UI-TARS-1.5."""

    action: str  # click | double_click | right_click | drag | type | hotkey | scroll | wait | done | not_found | failed
    thought: str = ""
    point_img: Optional[Tuple[float, float]] = None
    end_point_img: Optional[Tuple[float, float]] = None
    text: str = ""
    press_enter: bool = False
    keys: str = ""
    direction: str = "down"
    reason: str = ""
    raw: str = ""


def _config_path() -> Path:
    return Path(__file__).resolve().parent.parent / "config" / "api_keys.json"


def _load_cfg() -> dict:
    try:
        data = json.loads(_config_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def get_config() -> Optional[UiTarsConfig]:
    """Lit la configuration du serveur GUI (variables d'env prioritaires sur api_keys.json)."""
    cfg = _load_cfg()
    endpoint = str(
        os.environ.get("ANOGPT_GUI_ENDPOINT")
        or cfg.get("gui_agent_endpoint")
        or ""
    ).strip().rstrip("/")
    if not endpoint:
        return None
    api_key = str(
        os.environ.get("ANOGPT_GUI_API_KEY")
        or cfg.get("gui_agent_api_key")
        or ""
    ).strip()
    model = str(
        os.environ.get("ANOGPT_GUI_MODEL")
        or cfg.get("gui_agent_model")
        or DEFAULT_MODEL
    ).strip()
    try:
        timeout_s = float(cfg.get("gui_agent_timeout_s") or _DEFAULT_TIMEOUT_S)
    except (TypeError, ValueError):
        timeout_s = _DEFAULT_TIMEOUT_S
    return UiTarsConfig(
        endpoint=endpoint,
        api_key=api_key,
        model=model,
        timeout_s=max(4.0, min(60.0, timeout_s)),
    )


def is_available() -> bool:
    """Vrai si un endpoint GUI est configuré et non suspendu par le circuit breaker."""
    if time.monotonic() < _unavailable_until:
        return False
    return get_config() is not None


def reset_circuit() -> None:
    global _unavailable_until
    _unavailable_until = 0.0


def _mark_unavailable() -> None:
    global _unavailable_until
    _unavailable_until = time.monotonic() + _UNAVAILABLE_COOLDOWN_S


def fit_qwen25_vl_size(
    width: int,
    height: int,
    *,
    factor: int = _PATCH_FACTOR,
    max_pixels: int = _MAX_IMAGE_PIXELS,
) -> Tuple[int, int]:
    """Dimensions exactes multiples de 28 sous ``max_pixels`` (aucun redimensionnement
    supplémentaire dans Qwen2_5_VLProcessor → zéro dérive de coordonnées)."""
    w = max(factor, int(width))
    h = max(factor, int(height))
    if w * h > max_pixels:
        scale = (max_pixels / float(w * h)) ** 0.5
        w = max(factor, int(w * scale))
        h = max(factor, int(h * scale))
    rw = max(factor, int(round(w / factor)) * factor)
    rh = max(factor, int(round(h / factor)) * factor)
    while rw * rh > max_pixels and rw > factor and rh > factor:
        if rw >= rh:
            rw -= factor
        else:
            rh -= factor
    return rw, rh


def prepare_screenshot_for_uitars(img_bytes: bytes) -> Tuple[bytes, int, int]:
    """Redimensionne la capture au multiple de 28 exact et renvoie ``(jpeg_bytes, w, h)``."""
    try:
        from PIL import Image
    except Exception:
        return img_bytes, 1288, 728
    try:
        with Image.open(io.BytesIO(img_bytes)) as im:
            ow, oh = im.size
            tw, th = fit_qwen25_vl_size(ow, oh)
            rgb = im.convert("RGB")
            if (ow, oh) != (tw, th):
                resamp = getattr(Image, "Resampling", Image).LANCZOS
                rgb = rgb.resize((tw, th), resamp)
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=88, optimize=True)
            return buf.getvalue(), tw, th
    except Exception:
        return img_bytes, 1288, 728


def img_point_to_screen(
    pt: Tuple[float, float],
    img_size: Tuple[int, int],
    screen_origin: Tuple[float, float],
    screen_size: Tuple[float, float],
) -> Tuple[int, int]:
    """Convertit un point ``(x, y)`` retourné par UI-TARS-1.5 en pixel bureau Hyprland."""
    iw, ih = max(1, int(img_size[0])), max(1, int(img_size[1]))
    ox, oy = float(screen_origin[0]), float(screen_origin[1])
    sw, sh = float(screen_size[0]), float(screen_size[1])
    rx = max(0.0, min(1.0, float(pt[0]) / float(iw)))
    ry = max(0.0, min(1.0, float(pt[1]) / float(ih)))
    return int(round(ox + rx * sw)), int(round(oy + ry * sh))


def _extract_box_center(raw: str) -> Optional[Tuple[float, float]]:
    """Extrait ``(x, y)`` depuis ``(x,y)``, ``<|box_start|>(x,y)<|box_end|>`` ou ``(x1,y1,x2,y2)``."""
    nums = re.findall(r"-?\d+(?:\.\d+)?", str(raw or ""))
    if len(nums) >= 4:
        x1, y1, x2, y2 = (float(v) for v in nums[:4])
        return ((x1 + x2) / 2.0, (y1 + y2) / 2.0)
    if len(nums) >= 2:
        return (float(nums[0]), float(nums[1]))
    return None


def _extract_arg(action_line: str, name: str) -> str:
    """Extrait la valeur d'un argument nommé ``name='...'`` ou ``name="..."``."""
    pat = rf"{re.escape(name)}\s*=\s*(['\"])((?:\\.|(?!\1).)*)\1"
    m = re.search(pat, action_line, re.DOTALL)
    if not m:
        return ""
    return m.group(2)


def parse_uitars_response(text: str) -> UiTarsAction:
    """Parse le format officiel ``Thought: ...\\nAction: ...`` d'UI-TARS-1.5."""
    raw = str(text or "").strip()
    thought = ""
    tm = re.search(r"Thought\s*:\s*(.*?)(?=\n\s*Action\s*:|$)", raw, re.DOTALL | re.IGNORECASE)
    if tm:
        thought = " ".join(tm.group(1).split()).strip()

    am = re.search(r"Action\s*:\s*(.+)", raw, re.DOTALL | re.IGNORECASE)
    act_str = am.group(1).strip() if am else raw
    # Prend la première commande si le modèle a ajouté du texte après
    act_line = act_str.splitlines()[0].strip() if act_str else ""
    if "finished(" in act_str and not act_line.startswith("finished("):
        m_fin = re.search(r"finished\s*\(.*?\)", act_str, re.DOTALL)
        if m_fin:
            act_line = m_fin.group(0)

    fn_m = re.match(r"([a-zA-Z_]+)\s*\((.*)\)", act_line, re.DOTALL)
    if not fn_m:
        return UiTarsAction(
            action="failed",
            thought=thought,
            reason=f"Réponse UI-TARS illisible : {act_line[:120]}",
            raw=raw,
        )

    fn = fn_m.group(1).strip().lower()
    args_body = fn_m.group(2).strip()

    if fn in ("click", "left_single", "left_double", "double_click", "right_single", "right_click"):
        box_raw = _extract_arg(args_body, "start_box") or _extract_arg(args_body, "point") or args_body
        pt = _extract_box_center(box_raw)
        if pt is None:
            return UiTarsAction(action="failed", thought=thought, reason="Coordonnées absentes dans le clic UI-TARS.", raw=raw)
        kind = "double_click" if "double" in fn else ("right_click" if "right" in fn else "click")
        return UiTarsAction(action=kind, thought=thought, point_img=pt, raw=raw)

    if fn == "drag":
        p1 = _extract_box_center(_extract_arg(args_body, "start_box"))
        p2 = _extract_box_center(_extract_arg(args_body, "end_box"))
        if p1 is None or p2 is None:
            return UiTarsAction(action="failed", thought=thought, reason="Coordonnées drag incomplètes.", raw=raw)
        return UiTarsAction(action="drag", thought=thought, point_img=p1, end_point_img=p2, raw=raw)

    if fn == "type":
        content = _extract_arg(args_body, "content")
        press_enter = content.endswith("\\n") or content.endswith("\n")
        clean = content[:-2] if content.endswith("\\n") else content.rstrip("\n")
        clean = clean.replace("\\'", "'").replace('\\"', '"')
        return UiTarsAction(action="type", thought=thought, text=clean, press_enter=press_enter, raw=raw)

    if fn == "hotkey":
        key = _extract_arg(args_body, "key") or _extract_arg(args_body, "keys")
        # UI-TARS utilise parfois des espaces ("ctrl c") : on normalise en "ctrl+c"
        norm = "+".join(p for p in re.split(r"[\s+]+", key.strip()) if p)
        return UiTarsAction(action="hotkey", thought=thought, keys=norm, raw=raw)

    if fn == "scroll":
        pt = _extract_box_center(_extract_arg(args_body, "start_box"))
        direction = (_extract_arg(args_body, "direction") or "down").strip().lower()
        if direction not in ("up", "down", "left", "right"):
            direction = "down"
        return UiTarsAction(action="scroll", thought=thought, point_img=pt, direction=direction, raw=raw)

    if fn == "wait":
        return UiTarsAction(action="wait", thought=thought, raw=raw)

    if fn == "finished":
        content = _extract_arg(args_body, "content").replace("\\'", "'").replace('\\"', '"').strip()
        if content.upper().startswith("NOT_FOUND"):
            detail = content.split(":", 1)[1].strip() if ":" in content else content
            return UiTarsAction(
                action="not_found",
                thought=thought,
                reason=detail or "L'option demandée n'apparaît pas à l'écran.",
                raw=raw,
            )
        return UiTarsAction(
            action="done",
            thought=thought,
            reason=content or thought or "Objectif confirmé à l'écran.",
            raw=raw,
        )

    if fn == "call_user":
        return UiTarsAction(
            action="failed",
            thought=thought,
            reason=thought or "Intervention utilisateur requise sur l'interface.",
            raw=raw,
        )

    return UiTarsAction(
        action="failed",
        thought=thought,
        reason=f"Action UI-TARS non gérée : {fn}",
        raw=raw,
    )


def _chat_url(endpoint: str) -> str:
    root = endpoint.rstrip("/")
    if root.endswith("/v1/chat/completions"):
        return root
    if root.endswith("/v1"):
        return f"{root}/chat/completions"
    return f"{root}/v1/chat/completions"


def _headers(api_key: str) -> Dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def check_health(cfg: Optional[UiTarsConfig] = None, *, timeout_s: float = 4.0) -> Tuple[bool, str, float]:
    """Sonde `/health` (ou `/v1/models`) du serveur Colab/local."""
    conf = cfg or get_config()
    if conf is None:
        return False, "Aucun endpoint gui_agent_endpoint configuré.", 0.0
    started = time.monotonic()
    root = conf.endpoint.rstrip("/")
    for suffix in ("/health", "/v1/models"):
        try:
            resp = kit.http().get(
                f"{root}{suffix}",
                headers=_headers(conf.api_key),
                timeout=(2.5, timeout_s),
            )
            if resp.status_code == 200:
                ms = (time.monotonic() - started) * 1000.0
                reset_circuit()
                return True, f"Serveur GUI joignable ({ms:.0f} ms) — {conf.model}", ms
        except Exception as exc:
            last_err = str(exc)
            continue
    return False, f"Serveur GUI injoignable ({last_err[:120]})", (time.monotonic() - started) * 1000.0


def predict_next_action(
    img_bytes: bytes,
    instruction: str,
    *,
    history: Optional[List[str]] = None,
    cfg: Optional[UiTarsConfig] = None,
    grounding_only: bool = False,
) -> Tuple[UiTarsAction, Tuple[int, int]]:
    """Envoie la capture redimensionnée (multiple de 28) au serveur GUI et
    renvoie ``(UiTarsAction, (ref_w, ref_h))``.

    Pour UI-TARS-1.5 (Qwen2.5-VL), ``(ref_w, ref_h)`` est la taille exacte en
    pixels de la capture envoyée. Pour Qwen3-VL / Holo3, le modèle utilise la
    grille normalisée 0..1000 et ``(ref_w, ref_h)`` vaut ``(1000, 1000)``.
    """
    conf = cfg or get_config()
    if conf is None:
        raise RuntimeError("Serveur UI-TARS non configuré.")

    prepared, iw, ih = prepare_screenshot_for_uitars(img_bytes)
    b64 = base64.b64encode(prepared).decode("ascii")
    hist_txt = "\n".join(f"- {h}" for h in (history or [])[-6:]) or "(aucune action précédente)"
    cspace = coord_space_for_model(conf.model)
    coord_note = (
        "\n- Use normalized 0-1000 coordinates (x in 0..1000, y in 0..1000) for all start_box/end_box points."
        if cspace == "norm1000"
        else ""
    )
    if grounding_only:
        prompt = _GROUNDING_TEMPLATE.format(
            instruction=instruction.strip(),
            coord_note=coord_note,
        )
        max_tokens = 96
    else:
        prompt = _COMPUTER_USE_TEMPLATE.format(
            history=hist_txt,
            instruction=instruction.strip(),
            coord_note=coord_note,
        )
        max_tokens = 140

    payload = {
        "model": conf.model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                ],
            }
        ],
        "temperature": 0.0,
        "max_tokens": max_tokens,
    }
    try:
        resp = kit.http().post(
            _chat_url(conf.endpoint),
            json=payload,
            headers=_headers(conf.api_key),
            timeout=(3.0, conf.timeout_s),
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:200]}")
        content = str(resp.json()["choices"][0]["message"]["content"] or "").strip()
    except Exception:
        _mark_unavailable()
        raise

    ref_size = (1000, 1000) if cspace == "norm1000" else (iw, ih)
    return parse_uitars_response(content), ref_size


def locate_element(
    img_bytes: bytes,
    description: str,
    screen_origin: Tuple[float, float],
    screen_size: Tuple[float, float],
    *,
    cfg: Optional[UiTarsConfig] = None,
) -> Optional[Tuple[int, int]]:
    """Localise un élément unique à l'écran en 1 passe via UI-TARS."""
    act, img_size = predict_next_action(img_bytes, description, cfg=cfg, grounding_only=True)
    if act.action in ("click", "double_click", "right_click") and act.point_img is not None:
        return img_point_to_screen(act.point_img, img_size, screen_origin, screen_size)
    return None
