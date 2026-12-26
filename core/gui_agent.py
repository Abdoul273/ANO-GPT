"""core/gui_agent.py — Agent de contrôle d'interface autonome (Computer-Use).

Exécute réellement une tâche graphique en plusieurs étapes sur le bureau
Wayland/Hyprland (ouvrir un menu, sélectionner une option ou un modèle,
remplir un champ, cocher un réglage…) avec une boucle fermée :

    Observer (capture + grille 0..1000)
      → Planifier (prochaine action atomique ou verdict)
      → Verrouiller la cible (OCR ciblé ou gros plan agrandi avec mini-grille)
      → Agir (souris vérifiée par hyprctl cursorpos / clavier Unicode)
      → Vérifier le changement visuel réel (diff pixels avant/après)
      → Confirmer l'état final sur une capture fraîche (zéro mensonge)

Règles strictes :
- Ne déclare JAMAIS « réussi » tant qu'une capture post-action ne confirme pas
  visuellement l'objectif atteint.
- Si une option demandée n'apparaît pas dans le menu ouvert, rapporte la liste
  exacte des options réellement visibles au lieu d'inventer ou de cliquer ailleurs.
- Rend immédiatement la main si l'utilisateur reprend la souris (> 90 px).
"""

from __future__ import annotations

import io
import math
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple


# Seuils de détection de changement visuel (différence moyenne absolue sur 0..255)
_PIXEL_DELTA_THRESHOLD = 14
_GLOBAL_CHANGE_RATIO = 0.0012   # ~0.12 % de l'écran (~2500 px en 1080p : un menu/bouton)
_LOCAL_CHANGE_RATIO = 0.015     # 1.5 % dans la zone locale autour du clic
_HUMAN_TAKEOVER_PX = 90.0

_SYSTEM_PROMPT = (
    "Tu es un agent de contrôle d'interface graphique (Computer-Use) sous Linux Hyprland.\n"
    "Tu pilotes le PC ÉTAPE PAR ÉTAPE pour atteindre l'objectif exact de l'utilisateur.\n"
    "La capture fournie porte une grille de coordonnées normalisée 0 à 1000 :\n"
    "- X horizontal : graduations CYAN en haut et en bas (0 = gauche, 1000 = droite).\n"
    "- Y vertical : graduations JAUNES à gauche et à droite (0 = haut, 1000 = bas).\n"
    "RÈGLES ABSOLUES :\n"
    "1. Ne devine JAMAIS une position : LIS les graduations de la grille autour de l'élément.\n"
    "2. N'affirme JAMAIS `done` avant de VOIR sur la capture actuelle que l'objectif est déjà atteint.\n"
    "   Un clic pour ouvrir un menu n'est PAS `done` : attends la capture suivante où le menu est ouvert,\n"
    "   puis clique sur l'option, puis vérifie sur la capture suivante que l'option est bien active.\n"
    "3. Si un menu ou une liste est déjà ouvert(e) et que l'option demandée n'y figure PAS (après défilement\n"
    "   si la liste est scrollable), renvoie `action: \"not_found\"` avec la liste EXACTE des options visibles\n"
    "   dans `visible_options`.\n"
    "4. Si l'historique indique que le clic précédent n'a produit AUCUN changement visuel, NE RECLIQUE PAS\n"
    "   au même endroit : corrige ta cible (ex. vise le vrai bouton/flèche/libellé voisin) ou change de stratégie.\n"
    "5. Pour tout bouton ou menu avec un texte visible exact (ex. « Gemini Helium », « Enregistrer »),\n"
    "   renseigne aussi `ocr_text` avec ce libellé exact tel qu'écrit à l'écran.\n"
    "6. Refuse toute action destructive non demandée (achat, suppression définitive, envoi d'e-mail).\n"
    "Réponds UNIQUEMENT par un JSON strict conforme au schéma demandé."
)


@dataclass
class ScreenChange:
    """Mesure factuelle du changement visuel entre deux captures."""

    changed: bool
    global_ratio: float
    local_ratio: float
    changed_box_norm: Optional[Tuple[float, float, float, float]] = None


@dataclass
class GuiTaskResult:
    """Issue vérifiée d'une tâche de contrôle graphique."""

    ok: bool
    status: str  # "done" | "not_found" | "failed" | "aborted"
    summary: str
    steps_taken: int = 0
    observed_options: List[str] = field(default_factory=list)
    trace: List[str] = field(default_factory=list)

    def as_text(self) -> str:
        if self.status == "done":
            return self.summary
        if self.status == "not_found":
            opts = ", ".join(self.observed_options[:10])
            if opts:
                return f"{self.summary} Options visibles : {opts}."
            return self.summary
        return self.summary


def measure_screen_change(
    before_bytes: bytes,
    after_bytes: bytes,
    *,
    click_rel: Optional[Tuple[float, float]] = None,
) -> ScreenChange:
    """Compare deux captures (pixels réels) en < 25 ms via PIL/NumPy.

    Détecte si un clic a réellement ouvert un menu, déplacé le focus ou
    modifié un bouton — et renvoie la boîte normalisée de la zone modifiée.
    """
    if not before_bytes or not after_bytes:
        return ScreenChange(changed=False, global_ratio=0.0, local_ratio=0.0)
    try:
        import numpy as np
        from PIL import Image
    except Exception:
        # Repli simple sans NumPy : comparaison d'octets bruts
        same = before_bytes == after_bytes
        return ScreenChange(changed=not same, global_ratio=0.0 if same else 1.0, local_ratio=0.0 if same else 1.0)

    try:
        with Image.open(io.BytesIO(before_bytes)) as im1, Image.open(io.BytesIO(after_bytes)) as im2:
            # 480x270 suffit amplement pour détecter même un petit bouton/menu (< 10 ms)
            size = (480, 270)
            a1 = np.asarray(im1.convert("RGB").resize(size), dtype=np.int16)
            a2 = np.asarray(im2.convert("RGB").resize(size), dtype=np.int16)
    except Exception:
        same = before_bytes == after_bytes
        return ScreenChange(changed=not same, global_ratio=0.0 if same else 1.0, local_ratio=0.0 if same else 1.0)

    diff = np.abs(a1 - a2).max(axis=2)
    mask = diff >= _PIXEL_DELTA_THRESHOLD
    global_ratio = float(mask.mean())

    local_ratio = 0.0
    if click_rel is not None:
        rx, ry = click_rel
        cx = int(max(0, min(size[0] - 1, round(rx * size[0]))))
        cy = int(max(0, min(size[1] - 1, round(ry * size[1]))))
        rad_x, rad_y = 48, 36  # ~10 % de la largeur/hauteur autour du clic
        x0, x1 = max(0, cx - rad_x), min(size[0], cx + rad_x)
        y0, y1 = max(0, cy - rad_y), min(size[1], cy + rad_y)
        patch = mask[y0:y1, x0:x1]
        if patch.size > 0:
            local_ratio = float(patch.mean())

    changed_box: Optional[Tuple[float, float, float, float]] = None
    ys, xs = np.nonzero(mask)
    if ys.size >= 12:
        ymin = float(ys.min()) / size[1] * 1000.0
        ymax = float(ys.max() + 1) / size[1] * 1000.0
        xmin = float(xs.min()) / size[0] * 1000.0
        xmax = float(xs.max() + 1) / size[0] * 1000.0
        changed_box = (ymin, xmin, ymax, xmax)

    changed = (global_ratio >= _GLOBAL_CHANGE_RATIO) or (local_ratio >= _LOCAL_CHANGE_RATIO)
    return ScreenChange(
        changed=changed,
        global_ratio=global_ratio,
        local_ratio=local_ratio,
        changed_box_norm=changed_box,
    )


def _crop_and_refine_click_point(
    img_bytes: bytes,
    box_norm: Tuple[float, float, float, float],
    target_desc: str,
    vision_fn: Callable[..., Tuple[Dict[str, Any], str]],
) -> Optional[Tuple[float, float]]:
    """Passe 2 (Zoom-and-Refine) : recadre un gros plan agrandi autour de ``box_norm``,
    superpose une mini-grille 0..1000 et verrouille le point cliquable exact.

    Retourne ``(x_norm, y_norm)`` dans 0..1000 de l'image complète, ou None si
    la cible est infirmée au gros plan.
    """
    from PIL import Image
    from ui.visual_pointer import annotate_coordinate_grid

    ymin, xmin, ymax, xmax = box_norm
    try:
        image = Image.open(io.BytesIO(img_bytes))
        width, height = image.size
    except Exception:
        # En test unitaire avec de faux octets non-image : on garde le centre proposé
        return ((xmin + xmax) / 2.0, (ymin + ymax) / 2.0)

    box_w = max(12.0, (xmax - xmin) / 1000.0 * width)
    box_h = max(12.0, (ymax - ymin) / 1000.0 * height)
    pad_x = max(56.0, box_w * 0.55)
    pad_y = max(42.0, box_h * 0.55)
    left = max(0, int(xmin / 1000.0 * width - pad_x))
    top = max(0, int(ymin / 1000.0 * height - pad_y))
    right = min(width, int(xmax / 1000.0 * width + pad_x))
    bottom = min(height, int(ymax / 1000.0 * height + pad_y))
    crop_w, crop_h = right - left, bottom - top
    if crop_w < 8 or crop_h < 8:
        return None

    cropped = image.crop((left, top, right, bottom)).convert("RGB")
    min_edge = 540
    if max(crop_w, crop_h) < min_edge:
        scale = min(3.2, min_edge / float(max(crop_w, crop_h)))
        resamp = getattr(Image, "Resampling", Image).LANCZOS
        cropped = cropped.resize(
            (max(1, int(round(crop_w * scale))), max(1, int(round(crop_h * scale)))),
            resamp,
        )
    buf = io.BytesIO()
    cropped.save(buf, format="JPEG", quality=94)
    grid_crop = annotate_coordinate_grid(buf.getvalue(), step=200, minor_step=100, quality=94)

    prompt = (
        f"Voici un gros plan agrandi d'une zone de l'écran avec une grille 0..1000 "
        f"(X en cyan haut/bas, Y en jaune gauche/droite).\n"
        f"Cible à cliquer : « {target_desc} ».\n"
        "Vérifie que cette cible cliquable est RÉELLEMENT visible sur ce gros plan et donne "
        "le point exact [y, x] (0..1000 dans CE gros plan) où cliquer en son centre.\n"
        'Réponds UNIQUEMENT en JSON : {"match": true, "point": [y, x], "seen": "libellé réel vu"} '
        'ou {"match": false, "seen": "ce qui est réellement là"}.'
    )
    try:
        data, _model = vision_fn(grid_crop, "image/jpeg", prompt, timeout=12)
    except Exception as exc:
        print(f"[GuiAgent] Affinage gros plan indisponible : {exc}")
        return ((xmin + xmax) / 2.0, (ymin + ymax) / 2.0)

    if not isinstance(data, dict) or not data.get("match"):
        return None

    pt = data.get("point")
    if isinstance(pt, (list, tuple)) and len(pt) >= 2:
        try:
            cy, cx = float(pt[0]), float(pt[1])
            if 0.0 <= cy <= 1000.0 and 0.0 <= cx <= 1000.0:
                gx = (left + (cx / 1000.0) * crop_w) / float(width) * 1000.0
                gy = (top + (cy / 1000.0) * crop_h) / float(height) * 1000.0
                return (gx, gy)
        except (TypeError, ValueError):
            pass

    rbox = data.get("box")
    if isinstance(rbox, (list, tuple)) and len(rbox) >= 4:
        try:
            cymin, cxmin, cymax, cxmax = (float(v) for v in rbox[:4])
            if 0.0 <= cymin < cymax <= 1000.0 and 0.0 <= cxmin < cxmax <= 1000.0:
                gx = (left + ((cxmin + cxmax) / 2.0 / 1000.0) * crop_w) / float(width) * 1000.0
                gy = (top + ((cymin + cymax) / 2.0 / 1000.0) * crop_h) / float(height) * 1000.0
                return (gx, gy)
        except (TypeError, ValueError):
            pass

    return ((xmin + xmax) / 2.0, (ymin + ymax) / 2.0)


def _capture_monitor_state() -> Tuple[bytes, str, Tuple[float, float], Tuple[float, float], str]:
    """Capture fraîche du moniteur focalisé (inclut les menus déroulants Wayland)."""
    from core import screen_capture
    from core.multimodal_vision import capture_policy

    policy = capture_policy(domain="document")
    mon = screen_capture.get_focused_monitor_name()
    img_bytes, mime, meta = screen_capture.capture_window_or_screen(
        target="monitor",
        monitor_name=mon,
        compress=True,
        max_dim=policy["max_dim"],
        quality=policy["quality"],
    )
    origin = meta.get("capture_origin") or (0, 0)
    size = meta.get("capture_size") or (1920, 1080)
    return (
        img_bytes,
        mime,
        (float(origin[0]), float(origin[1])),
        (float(size[0]), float(size[1])),
        str(meta.get("monitor") or mon or ""),
    )


def _build_step_prompt(
    goal: str,
    step: int,
    max_steps: int,
    active_window: str,
    history: List[str],
) -> str:
    hist_block = "\n".join(f"- {item}" for item in history[-6:]) if history else "(aucune action encore effectuée)"
    return (
        f"OBJECTIF UTILISATEUR : {goal}\n"
        f"ÉTAPE : {step}/{max_steps}\n"
        f"FENÊTRE ACTIVE : {active_window or 'inconnue'}\n"
        f"HISTORIQUE DES ACTIONS PRÉCÉDENTES :\n{hist_block}\n\n"
        "Observe attentivement la capture actuelle (grille X cyan 0..1000, Y jaune 0..1000) "
        "et décide UNE SEULE prochaine action.\n"
        "Retourne UNIQUEMENT un JSON strict avec les clés suivantes :\n"
        "{\n"
        '  "observation": "description courte et factuelle de ce qui est actuellement visible",\n'
        '  "action": "click" | "double_click" | "right_click" | "type" | "press" | "hotkey" | "scroll" | "wait" | "done" | "not_found" | "failed",\n'
        '  "target": "description précise de l\'élément à cliquer (si click/scroll)",\n'
        '  "ocr_text": "texte exact visible dans le bouton/option si applicable, sinon chaîne vide",\n'
        '  "box": [ymin, xmin, ymax, xmax],\n'
        '  "text": "texte à saisir (si action=type)",\n'
        '  "press_enter": false,\n'
        '  "keys": "touche ou raccourci (ex: esc, enter, ctrl+k)",\n'
        '  "direction": "down" | "up",\n'
        '  "amount": 4,\n'
        '  "visible_options": ["option 1", "option 2"],\n'
        '  "reason": "courte justification ou message final factuel en français"\n'
        "}\n"
        "Rappel : utilise `done` UNIQUEMENT si l'écran ACTUEL prouve que l'objectif est déjà accompli."
    )


def _norm_box_valid(box: Any) -> Optional[Tuple[float, float, float, float]]:
    if not isinstance(box, (list, tuple)) or len(box) < 4:
        return None
    try:
        ymin, xmin, ymax, xmax = (float(v) for v in box[:4])
    except (TypeError, ValueError):
        return None
    if not all(0.0 <= v <= 1000.0 for v in (ymin, xmin, ymax, xmax)):
        return None
    if ymax <= ymin or xmax <= xmin:
        return None
    if (ymax - ymin) < 3.0 or (xmax - xmin) < 3.0:
        return None
    return (ymin, xmin, ymax, xmax)


def run_gui_task(
    goal: str,
    *,
    window: str = "",
    max_steps: int = 6,
    budget_s: float = 48.0,
    player: Any = None,
    capture_fn: Optional[Callable[[], Tuple[bytes, str, Tuple[float, float], Tuple[float, float], str]]] = None,
    vision_fn: Optional[Callable[..., Tuple[Dict[str, Any], str]]] = None,
    ocr_near_fn: Optional[Callable[[str, Optional[Tuple[int, int, int, int]]], Optional[Tuple[int, int]]]] = None,
    uitars_fn: Optional[Callable[..., Tuple[Any, Tuple[int, int]]]] = None,
) -> GuiTaskResult:
    """Exécute une tâche GUI multi-étapes observée et vérifiée de bout en bout.

    Utilise en priorité un serveur spécialisé UI-TARS-1.5-7B (Google Colab GPU
    ou local) en 1 passe rapide (~1 s/étape), avec repli automatique sur Azure
    Vision + grille 0..1000 + zoom-affinage si le serveur Colab est éteint.
    """
    from actions import computer_control as cc
    from core import uitars_client
    from core.multimodal_vision import vision_json_query
    from ui.visual_pointer import annotate_coordinate_grid

    clean_goal = str(goal or "").strip()
    if not clean_goal:
        return GuiTaskResult(ok=False, status="failed", summary="Aucun objectif d'interface fourni.")

    capture = capture_fn or _capture_monitor_state
    ask_vision = vision_fn or (
        lambda img, mime, prompt, timeout=14: vision_json_query(
            img, mime, prompt, system=_SYSTEM_PROMPT, timeout=timeout,
        )
    )
    ocr_near = ocr_near_fn or cc._ocr_find_text_near

    trace: List[str] = []
    history: List[str] = []

    # 1. Focalise la fenêtre cible si demandée (ex. Antigravity App)
    if window:
        focused = cc._focus_window(window)
        if not (focused.startswith("Fenêtre") and "focalisée" in focused):
            return GuiTaskResult(
                ok=False,
                status="failed",
                summary=f"Impossible de focaliser « {window} » : {focused}",
                trace=[focused],
            )
        trace.append(focused)
        history.append(f"Fenêtre focalisée : {focused}")
        time.sleep(0.22)

    deadline = time.monotonic() + max(10.0, float(budget_s))
    last_agent_cursor: Optional[Tuple[float, float]] = None
    no_change_streak = 0
    steps_taken = 0

    for step in range(1, max(1, int(max_steps)) + 1):
        if time.monotonic() >= deadline:
            return GuiTaskResult(
                ok=False,
                status="aborted",
                summary="Délai dépassé avant la confirmation visuelle complète de l'objectif.",
                steps_taken=steps_taken,
                trace=trace,
            )

        # Détection de reprise de contrôle manuelle par l'utilisateur
        if last_agent_cursor is not None:
            cur = cc._read_cursor_pos()
            if cur is not None and math.hypot(cur[0] - last_agent_cursor[0], cur[1] - last_agent_cursor[1]) > _HUMAN_TAKEOVER_PX:
                return GuiTaskResult(
                    ok=False,
                    status="aborted",
                    summary="Contrôle rendu : la souris a été déplacée manuellement.",
                    steps_taken=steps_taken,
                    trace=trace,
                )

        try:
            before_bytes, mime, origin, size, _mon = capture()
        except Exception as exc:
            return GuiTaskResult(
                ok=False,
                status="failed",
                summary=f"Capture d'écran impossible : {exc}",
                steps_taken=steps_taken,
                trace=trace,
            )

        if not before_bytes or size[0] <= 0 or size[1] <= 0:
            return GuiTaskResult(
                ok=False,
                status="failed",
                summary="Capture d'écran vide ou géométrie écran indisponible.",
                steps_taken=steps_taken,
                trace=trace,
            )

        # ── Voie rapide : serveur spécialisé UI-TARS-1.5-7B (1 passe ~1 s) ───
        use_uitars = (uitars_fn is not None) or (vision_fn is None and uitars_client.is_available())
        uitars_act = None
        uitars_img_size: Optional[Tuple[int, int]] = None
        if use_uitars:
            try:
                predictor = uitars_fn or uitars_client.predict_next_action
                uitars_act, uitars_img_size = predictor(before_bytes, clean_goal, history=history)
            except Exception as exc:
                print(f"[GuiAgent] UI-TARS indisponible, repli Azure/Vision : {exc}")
                uitars_act = None

        if uitars_act is not None and uitars_img_size is not None:
            action = uitars_act.action
            observation = uitars_act.thought
            reason = uitars_act.reason
            visible_options: List[str] = []
            plan: Dict[str, Any] = {
                "action": action,
                "target": uitars_act.thought or "cible UI-TARS",
                "text": uitars_act.text,
                "press_enter": uitars_act.press_enter,
                "keys": uitars_act.keys,
                "direction": uitars_act.direction,
                "_uitars_point": (
                    uitars_client.img_point_to_screen(uitars_act.point_img, uitars_img_size, origin, size)
                    if uitars_act.point_img is not None else None
                ),
                "_uitars_end_point": (
                    uitars_client.img_point_to_screen(uitars_act.end_point_img, uitars_img_size, origin, size)
                    if uitars_act.end_point_img is not None else None
                ),
            }
        else:
            grid_bytes = annotate_coordinate_grid(before_bytes)
            grid_mime = "image/jpeg" if grid_bytes is not before_bytes else mime
            win_info = cc._active_window_info()
            win_title = cc._active_window_title()
            active_desc = f"{win_info.get('class') or '?'} — {win_title}" if win_title else (win_info.get("class") or "")

            prompt = _build_step_prompt(clean_goal, step, max_steps, active_desc, history)
            remaining = max(5, int(deadline - time.monotonic()))
            try:
                plan, _model = ask_vision(grid_bytes, grid_mime, prompt, timeout=min(16, remaining))
            except Exception as exc:
                return GuiTaskResult(
                    ok=False,
                    status="failed",
                    summary=f"L'analyse visuelle du contrôle d'écran a échoué : {exc}",
                    steps_taken=steps_taken,
                    trace=trace,
                )

            if not isinstance(plan, dict) or not plan.get("action"):
                return GuiTaskResult(
                    ok=False,
                    status="failed",
                    summary="Le planificateur visuel n'a pas renvoyé d'action exploitable.",
                    steps_taken=steps_taken,
                    trace=trace,
                )

            action = str(plan.get("action") or "").strip().lower()
            observation = str(plan.get("observation") or "").strip()
            reason = str(plan.get("reason") or "").strip()
            raw_opts = plan.get("visible_options") or []
            visible_options = [str(o).strip() for o in raw_opts if str(o).strip()] if isinstance(raw_opts, list) else []

        if action == "done":
            return GuiTaskResult(
                ok=True,
                status="done",
                summary=reason or observation or f"Objectif vérifié à l'écran : {clean_goal}.",
                steps_taken=steps_taken,
                observed_options=visible_options,
                trace=trace,
            )

        if action == "not_found":
            return GuiTaskResult(
                ok=False,
                status="not_found",
                summary=reason or observation or "L'option demandée n'apparaît pas à l'écran.",
                steps_taken=steps_taken,
                observed_options=visible_options,
                trace=trace,
            )

        if action == "failed":
            return GuiTaskResult(
                ok=False,
                status="failed",
                summary=reason or observation or "Impossible d'accomplir l'action demandée à l'écran.",
                steps_taken=steps_taken,
                observed_options=visible_options,
                trace=trace,
            )

        if action == "wait":
            time.sleep(0.6)
            history.append(f"Étape {step}: attente 0.6 s ({observation[:80]})")
            continue

        # ── Exécution d'une action physique ──────────────────────────────────
        steps_taken += 1
        click_rel: Optional[Tuple[float, float]] = None

        if action in {"click", "double_click", "right_click"}:
            target_desc = str(plan.get("target") or "").strip() or "élément ciblé"
            ocr_text = str(plan.get("ocr_text") or "").strip()
            box_norm = _norm_box_valid(plan.get("box"))

            px_coords: Optional[Tuple[int, int]] = None
            source = "vision"

            # 0) Coordonnée directe issue d'UI-TARS-1.5 (déjà ancrée au pixel près)
            if isinstance(plan.get("_uitars_point"), tuple):
                px_coords = plan["_uitars_point"]
                source = "ui-tars"

            # 1) Si un libellé texte exact est visible, OCR local dans la région
            #    autour de la boîte Vision (évite les faux positifs ailleurs).
            if px_coords is None and ocr_text:
                region_px: Optional[Tuple[int, int, int, int]] = None
                if box_norm is not None:
                    ymin, xmin, ymax, xmax = box_norm
                    margin_x = max(80, int((xmax - xmin) / 1000.0 * size[0] * 0.8))
                    margin_y = max(55, int((ymax - ymin) / 1000.0 * size[1] * 0.8))
                    rx1 = max(int(origin[0]), int(origin[0] + xmin / 1000.0 * size[0]) - margin_x)
                    ry1 = max(int(origin[1]), int(origin[1] + ymin / 1000.0 * size[1]) - margin_y)
                    rx2 = min(int(origin[0] + size[0]), int(origin[0] + xmax / 1000.0 * size[0]) + margin_x)
                    ry2 = min(int(origin[1] + size[1]), int(origin[1] + ymax / 1000.0 * size[1]) + margin_y)
                    if rx2 - rx1 >= 24 and ry2 - ry1 >= 16:
                        region_px = (rx1, ry1, rx2, ry2)
                px_coords = ocr_near(ocr_text, region_px)
                if px_coords is not None:
                    source = "ocr"

            # 2) Sinon passe 2 Zoom-and-Refine sur la boîte Vision
            if px_coords is None:
                if box_norm is None:
                    history.append(
                        f"Étape {step}: boîte invalide pour « {target_desc} » — aucun clic envoyé."
                    )
                    continue
                refined = _crop_and_refine_click_point(before_bytes, box_norm, target_desc, ask_vision)
                if refined is None:
                    history.append(
                        f"Étape {step}: « {target_desc} » infirmé au gros plan — aucun clic envoyé. "
                        "Choisis un élément réellement visible."
                    )
                    no_change_streak += 1
                    if no_change_streak >= 2:
                        return GuiTaskResult(
                            ok=False,
                            status="failed",
                            summary=f"Je n'ai pas réussi à confirmer l'emplacement exact de « {target_desc} ».",
                            steps_taken=steps_taken,
                            observed_options=visible_options,
                            trace=trace,
                        )
                    continue
                gx_norm, gy_norm = refined
                px = int(round(origin[0] + (gx_norm / 1000.0) * size[0]))
                py = int(round(origin[1] + (gy_norm / 1000.0) * size[1]))
                px_coords = (px, py)
                source = "zoom-refine"

            cc._record_verified_point(px_coords[0], px_coords[1], target_desc)
            click_rel = (
                (px_coords[0] - origin[0]) / max(1.0, size[0]),
                (px_coords[1] - origin[1]) / max(1.0, size[1]),
            )
            btn = "right" if action == "right_click" else "left"
            n_clicks = 2 if action == "double_click" else 1
            outcome = cc._click(x=px_coords[0], y=px_coords[1], button=btn, clicks=n_clicks)
            last_agent_cursor = cc._read_cursor_pos() or (float(px_coords[0]), float(px_coords[1]))
            trace.append(f"{action} « {target_desc} » ({source}) @ {px_coords} → {outcome}")
            if not outcome.startswith("Clic "):
                history.append(f"Étape {step}: échec du clic sur « {target_desc} » : {outcome}")
                continue
            # Laisse à l'application Electron/GTK/Qt le temps d'ouvrir le menu/mettre à jour l'UI
            time.sleep(0.32)

        elif action == "type":
            text_val = str(plan.get("text") or "")
            if not text_val:
                history.append(f"Étape {step}: texte vide ignoré.")
                continue
            outcome = cc._type_text(text_val)
            if plan.get("press_enter"):
                cc._press_key("enter")
            trace.append(f"type « {text_val[:40]} » → {outcome}")
            time.sleep(0.25)

        elif action == "press":
            key_val = str(plan.get("keys") or plan.get("key") or "").strip()
            if not key_val:
                continue
            outcome = cc._press_key(key_val)
            trace.append(f"press {key_val} → {outcome}")
            time.sleep(0.25)

        elif action == "hotkey":
            keys_val = str(plan.get("keys") or "").strip()
            parts = [k.strip() for k in keys_val.replace(" ", "+").split("+") if k.strip()]
            if not parts:
                continue
            outcome = cc._hotkey(*parts)
            trace.append(f"hotkey {keys_val} → {outcome}")
            time.sleep(0.25)

        elif action == "drag":
            p1 = plan.get("_uitars_point")
            p2 = plan.get("_uitars_end_point")
            if isinstance(p1, tuple) and isinstance(p2, tuple):
                outcome = cc._drag(x1=p1[0], y1=p1[1], x2=p2[0], y2=p2[1])
                last_agent_cursor = cc._read_cursor_pos() or (float(p2[0]), float(p2[1]))
                trace.append(f"drag {p1}->{p2} → {outcome}")
                time.sleep(0.28)
            else:
                history.append(f"Étape {step}: coordonnées drag absentes.")
                continue

        elif action == "scroll":
            direction = str(plan.get("direction") or "down").strip().lower()
            amount = int(plan.get("amount") or 4)
            sx = sy = None
            if isinstance(plan.get("_uitars_point"), tuple):
                sx, sy = plan["_uitars_point"]
            else:
                box_norm = _norm_box_valid(plan.get("box"))
                if box_norm is not None:
                    ymin, xmin, ymax, xmax = box_norm
                    sx = int(round(origin[0] + ((xmin + xmax) / 2.0 / 1000.0) * size[0]))
                    sy = int(round(origin[1] + ((ymin + ymax) / 2.0 / 1000.0) * size[1]))
            outcome = cc._scroll(direction, amount, x=sx, y=sy)
            last_agent_cursor = cc._read_cursor_pos()
            trace.append(f"scroll {direction} x{amount} → {outcome}")
            time.sleep(0.28)
        else:
            history.append(f"Étape {step}: action inconnue « {action} » ignorée.")
            continue

        # ── Vérification objective du changement visuel après action ─────────
        try:
            after_bytes, _, _, _, _ = capture()
            change = measure_screen_change(before_bytes, after_bytes, click_rel=click_rel)
        except Exception:
            change = ScreenChange(changed=True, global_ratio=0.0, local_ratio=0.0)

        if change.changed:
            no_change_streak = 0
            history.append(
                f"Étape {step}: {trace[-1]} — écran modifié "
                f"(global={change.global_ratio:.2%}, local={change.local_ratio:.2%})."
            )
        else:
            no_change_streak += 1
            history.append(
                f"Étape {step}: {trace[-1]} — ATTENTION : AUCUN changement visuel détecté "
                f"(global={change.global_ratio:.3%}, local={change.local_ratio:.3%}). "
                "L'élément n'a pas réagi : ne reclique pas au même endroit."
            )
            if no_change_streak >= 2:
                return GuiTaskResult(
                    ok=False,
                    status="failed",
                    summary=(
                        "Deux actions consécutives n'ont produit aucun changement visible "
                        "à l'écran ; j'arrête au lieu de cliquer au hasard."
                    ),
                    steps_taken=steps_taken,
                    observed_options=visible_options,
                    trace=trace,
                )

    return GuiTaskResult(
        ok=False,
        status="failed",
        summary=(
            f"Objectif non confirmé après {max_steps} étapes — aucune confirmation "
            "visuelle que le changement a bien été appliqué."
        ),
        steps_taken=steps_taken,
        trace=trace,
    )
