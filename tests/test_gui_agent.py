"""tests/test_gui_agent.py — Tests ciblés du contrôle GUI autonome, de la grille 0..1000,
du zoom-affinage, du diff visuel post-clic et du garde anti-coordonnées inventées."""

from __future__ import annotations

import io
from types import SimpleNamespace

from PIL import Image, ImageDraw

import actions.computer_control as cc
from core import claim_guard, gui_agent, screen_capture
from core.tool_dispatcher import (
    _click_target_from_request,
    _has_explicit_coords,
    _looks_like_failure,
    _looks_like_ui_task,
)
from ui import visual_pointer


def _make_png(w: int = 400, h: int = 240, *, bg=(20, 24, 32), rect=None) -> bytes:
    im = Image.new("RGB", (w, h), bg)
    if rect is not None:
        draw = ImageDraw.Draw(im)
        draw.rectangle(rect, fill=(235, 240, 250))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def test_annotate_coordinate_grid_preserves_dimensions_and_handles_invalid_bytes():
    raw = _make_png(640, 360)
    gridded = visual_pointer.annotate_coordinate_grid(raw)
    assert gridded != raw
    with Image.open(io.BytesIO(gridded)) as im:
        assert im.size == (640, 360)
    # En test unitaire avec de faux octets non-image : repli sans exception
    assert visual_pointer.annotate_coordinate_grid(b"not-an-image") == b"not-an-image"


def test_confirm_target_box_refines_coordinates_from_zoomed_crop(monkeypatch):
    from core import multimodal_vision

    raw = _make_png(1000, 1000)
    # Boîte initiale [400, 400, 600, 600] → avec pad_x/pad_y (45 % de 200 = 90),
    # le recadrage couvre [310..690] x [310..690] (largeur 380).
    # Si le modèle renvoie [0, 0, 500, 500] dans ce gros plan, la boîte affinée
    # doit se déplacer dans le quart haut-gauche [310..500] x [310..500].
    monkeypatch.setattr(
        multimodal_vision,
        "_call_gemini_vision",
        lambda *args: (SimpleNamespace(text='{"match": true, "box": [0, 0, 500, 500]}'), "test"),
    )
    fake_gtypes = SimpleNamespace(Part=SimpleNamespace(from_bytes=lambda **kw: kw))

    refined = visual_pointer._confirm_target_box(
        object(), fake_gtypes, raw, "image/png", (400.0, 400.0, 600.0, 600.0), "flèche", ["m"],
    )
    assert isinstance(refined, tuple) and len(refined) == 4
    rymin, rxmin, rymax, rxmax = refined
    assert 300.0 <= rymin <= 320.0
    assert 490.0 <= rymax <= 510.0
    assert 300.0 <= rxmin <= 320.0
    assert 490.0 <= rxmax <= 510.0


def test_measure_screen_change_detects_identical_vs_popup():
    img_before = _make_png(640, 360)
    img_same = _make_png(640, 360)
    img_menu = _make_png(640, 360, rect=(240, 120, 380, 260))

    no_diff = gui_agent.measure_screen_change(img_before, img_same, click_rel=(0.5, 0.5))
    assert no_diff.changed is False

    with_diff = gui_agent.measure_screen_change(img_before, img_menu, click_rel=(0.48, 0.5))
    assert with_diff.changed is True
    assert with_diff.changed_box_norm is not None
    assert with_diff.local_ratio > 0.1


def test_gui_agent_completes_model_selection_end_to_end(monkeypatch):
    """Scénario complet : focus Antigravity → clic sélecteur → menu ouvert → clic Gemini Helium → vérifié."""
    screen_initial = _make_png(640, 360)
    screen_menu = _make_png(640, 360, rect=(300, 150, 460, 290))
    screen_selected = _make_png(640, 360, rect=(300, 310, 440, 340))
    state = {"img": screen_initial}
    clicks = []
    focused = []

    monkeypatch.setattr(cc, "_focus_window", lambda win: focused.append(win) or f"Fenêtre {win} focalisée")
    monkeypatch.setattr(cc, "_active_window_info", lambda: {"class": "antigravity-app", "address": "0x1"})
    monkeypatch.setattr(cc, "_active_window_title", lambda: "Antigravity")
    monkeypatch.setattr(cc, "_read_cursor_pos", lambda: (clicks[-1][0], clicks[-1][1]) if clicks else (100.0, 100.0))
    monkeypatch.setattr(gui_agent.time, "sleep", lambda _: None)

    def fake_click(x=None, y=None, button="left", clicks_n=1, **kw):
        clicks.append((x, y))
        if len(clicks) == 1:
            state["img"] = screen_menu
        else:
            state["img"] = screen_selected
        return f"Clic {button} à ({x},{y})"

    monkeypatch.setattr(cc, "_click", fake_click)

    def fake_capture():
        return state["img"], "image/png", (0.0, 0.0), (1920.0, 1080.0), "eDP-1"

    vision_calls = iter([
        # Étape 1 : clic sur le sélecteur de modèle
        ({
            "observation": "Sélecteur affiche Gemini Hydrogen en bas",
            "action": "click",
            "target": "sélecteur de modèle Gemini Hydrogen",
            "ocr_text": "",
            "box": [850, 450, 920, 620],
            "reason": "Ouvrir le menu des modèles",
        }, "azure:test"),
        # Passe 2 gros plan de l'étape 1
        ({"match": True, "point": [500, 500], "seen": "Gemini Hydrogen ▾"}, "azure:test"),
        # Étape 2 : menu ouvert → clic sur Gemini Helium via OCR ciblé
        ({
            "observation": "Menu des modèles ouvert avec Gemini Helium visible",
            "action": "click",
            "target": "Gemini Helium",
            "ocr_text": "Gemini Helium",
            "box": [550, 460, 600, 620],
            "reason": "Sélectionner Gemini Helium",
        }, "azure:test"),
        # Étape 3 : vérification finale post-clic
        ({
            "observation": "Le sélecteur affiche maintenant Gemini Helium",
            "action": "done",
            "reason": "Le modèle Gemini Helium est sélectionné dans Antigravity.",
        }, "azure:test"),
    ])

    res = gui_agent.run_gui_task(
        "Sélectionne le modèle Gemini Helium",
        window="Antigravity",
        capture_fn=fake_capture,
        vision_fn=lambda *a, **kw: next(vision_calls),
        ocr_near_fn=lambda label, region: (1020, 620) if "helium" in label.lower() else None,
    )

    assert res.ok is True
    assert res.status == "done"
    assert focused == ["Antigravity"]
    assert len(clicks) == 2
    assert clicks[1] == (1020, 620)
    assert "Gemini Helium" in res.as_text()


def test_gui_agent_reports_missing_option_honestly_with_visible_list(monkeypatch):
    img = _make_png(640, 360)
    monkeypatch.setattr(cc, "_active_window_info", lambda: {"class": "antigravity-app"})
    monkeypatch.setattr(cc, "_active_window_title", lambda: "Antigravity")
    monkeypatch.setattr(cc, "_read_cursor_pos", lambda: (100.0, 100.0))

    res = gui_agent.run_gui_task(
        "Sélectionne Gemini Helium",
        capture_fn=lambda: (img, "image/png", (0.0, 0.0), (1920.0, 1080.0), "eDP-1"),
        vision_fn=lambda *a, **kw: ({
            "observation": "Menu ouvert sans Gemini Helium",
            "action": "not_found",
            "visible_options": ["Gemini Neon", "Gemini Carbon", "Gemini Hydrogen"],
            "reason": "Gemini Helium n'apparaît pas dans le menu des modèles.",
        }, "azure:test"),
    )

    assert res.ok is False
    assert res.status == "not_found"
    assert "Gemini Neon" in res.as_text()
    assert _looks_like_failure(res.as_text())


def test_gui_agent_stops_after_two_no_change_clicks_instead_of_lying(monkeypatch):
    static_img = _make_png(640, 360)
    monkeypatch.setattr(cc, "_active_window_info", lambda: {"class": "antigravity-app"})
    monkeypatch.setattr(cc, "_active_window_title", lambda: "Antigravity")
    monkeypatch.setattr(cc, "_read_cursor_pos", lambda: (500.0, 500.0))
    monkeypatch.setattr(cc, "_click", lambda **kw: f"Clic left à ({kw['x']},{kw['y']})")
    monkeypatch.setattr(gui_agent.time, "sleep", lambda _: None)

    def fake_vision(img, mime, prompt, timeout=12):
        if "gros plan" in prompt:
            return {"match": True, "point": [500, 500]}, "azure:test"
        return {
            "observation": "Écran inchangé",
            "action": "click",
            "target": "flèche",
            "box": [400, 400, 450, 450],
        }, "azure:test"

    res = gui_agent.run_gui_task(
        "Ouvre le menu",
        capture_fn=lambda: (static_img, "image/png", (0.0, 0.0), (1920.0, 1080.0), "eDP-1"),
        vision_fn=fake_vision,
        ocr_near_fn=lambda *a: None,
    )

    assert res.ok is False
    assert res.status == "failed"
    assert "aucun changement visible" in res.summary.lower()


def test_gui_agent_aborts_when_human_moves_mouse(monkeypatch):
    img1 = _make_png(640, 360)
    img2 = _make_png(640, 360, rect=(100, 100, 300, 220))
    state = {"img": img1, "cursor": (500.0, 500.0)}

    monkeypatch.setattr(cc, "_active_window_info", lambda: {"class": "antigravity-app"})
    monkeypatch.setattr(cc, "_active_window_title", lambda: "Antigravity")
    monkeypatch.setattr(cc, "_read_cursor_pos", lambda: state["cursor"])
    monkeypatch.setattr(gui_agent.time, "sleep", lambda _: None)

    def fake_click(**kw):
        state["img"] = img2
        # Après le clic, l'utilisateur bouge la souris loin du point cliqué
        state["cursor"] = (1200.0, 900.0)
        return f"Clic left à ({kw['x']},{kw['y']})"

    monkeypatch.setattr(cc, "_click", fake_click)
    step_count = {"n": 0}

    def fake_vision(img, mime, prompt, timeout=12):
        if "gros plan" in prompt:
            return {"match": True, "point": [500, 500]}, "azure:test"
        step_count["n"] += 1
        return {
            "observation": "Étape 1",
            "action": "click",
            "target": "bouton",
            "box": [400, 400, 460, 460],
        }, "azure:test"

    # Le premier _read_cursor_pos après fake_click renvoie (1200, 900), mais
    # simulons un mouvement APRÈS l'enregistrement de last_agent_cursor :
    positions = iter([(825.0, 464.0), (1500.0, 900.0)])
    monkeypatch.setattr(cc, "_read_cursor_pos", lambda: next(positions))

    res = gui_agent.run_gui_task(
        "Clique deux fois",
        capture_fn=lambda: (state["img"], "image/png", (0.0, 0.0), (1920.0, 1080.0), "eDP-1"),
        vision_fn=fake_vision,
        ocr_near_fn=lambda *a: None,
    )

    assert res.ok is False
    assert res.status == "aborted"
    assert "souris" in res.summary.lower()


def test_reject_unanchored_guessed_coords_but_allow_verified(monkeypatch):
    cc._VERIFIED_POINTS.clear()
    monkeypatch.setattr(cc, "_click", lambda **kw: f"Clic left à ({kw['x']},{kw['y']})")

    # Coordonnées inventées par le modèle → refusées
    rejected = cc.computer_control({
        "action": "click",
        "x": 812,
        "y": 944,
        "_reject_unanchored_coords": True,
    })
    assert "Clic annulé" in rejected
    assert "n'ont pas été localisées" in rejected
    assert _looks_like_failure(rejected)

    # Une fois localisées via screen_find / OCR → autorisées
    cc._record_verified_point(812, 944, "sélecteur")
    allowed = cc.computer_control({
        "action": "click",
        "x": 812,
        "y": 944,
        "_reject_unanchored_coords": True,
    })
    assert "Clic left à (812,944)" in allowed


def test_click_screen_target_reports_no_visual_change_honestly(monkeypatch):
    static = _make_png(320, 180)
    monkeypatch.setattr(cc, "_screen_find", lambda desc: (500, 300))
    monkeypatch.setattr(cc, "_LAST_FIND_SOURCE", "vision")
    monkeypatch.setattr(cc, "_click", lambda **kw: f"Clic left à ({kw['x']},{kw['y']})")
    monkeypatch.setattr(cc, "_capture_change_snapshot", lambda: (static, (0.0, 0.0), (1920.0, 1080.0)))
    monkeypatch.setattr(cc.time, "sleep", lambda _: None)

    res = cc._click_screen_target("flèche du menu")
    assert "aucun changement visuel" in res.lower()
    assert _looks_like_failure(res)


def test_dispatcher_click_helpers_distinguish_simple_click_from_ui_task():
    phrase = "Ok, vas-y, je prends le contrôle. Clique toi-même, tu mets sur Gemini Helium."
    assert _click_target_from_request(phrase) == ""
    assert _looks_like_ui_task(phrase) is True
    assert _has_explicit_coords(phrase) is False
    assert _click_target_from_request("Clique sur le bouton Wi-Fi sur mon écran.") == "le bouton Wi-Fi"
    assert _has_explicit_coords("Clique en 450, 320") is True


def test_monitor_geometry_respects_hidpi_scale_and_transform(monkeypatch):
    monkeypatch.setattr(screen_capture, "_hyprctl_json", lambda cmd: [{
        "name": "eDP-1",
        "x": 0,
        "y": 0,
        "width": 2560,
        "height": 1440,
        "scale": 1.25,
        "transform": 0,
        "focused": True,
    }])
    assert screen_capture.get_monitor_geometry("eDP-1") == (0, 0, 2048, 1152)


def test_claim_guard_catches_unbacked_click_and_model_selection():
    assert claim_guard.is_unbacked_claim(
        "Clique sur la flèche et sélectionne Gemini Helium",
        "C'est fait, Gemini Helium est sélectionné.",
        0,
    )


def test_hypr_dispatch_translates_workspace_to_lua_for_hyprland_057(monkeypatch):
    """Régression session 2026-12-26 07:09 : Hyprland 0.57 rejette `workspace 1`
    (erreur Lua) et exige `hl.dsp.focus({ workspace = \"1\" })`."""
    calls = []

    def fake_hypr(*args):
        calls.append(args)
        if args == ("dispatch", 'hl.dsp.focus({ workspace = "1" })'):
            return cc.kit.ProcResult(cmd=("hyprctl", *args), code=0, out="ok\n")
        return cc.kit.ProcResult(
            cmd=("hyprctl", *args),
            code=0,
            out='error: 3 [string "return hl.dispatch(workspace 1)"]:1: \')\' expected near \'1\'',
        )

    monkeypatch.setattr(cc.kit, "hypr", fake_hypr)
    assert cc._hypr_dispatch("workspace", "1") is True
    assert calls == [("dispatch", 'hl.dsp.focus({ workspace = "1" })')]


def test_focus_window_switches_workspace_via_lua_and_focuses_antigravity(monkeypatch):
    monkeypatch.setattr(cc, "_WAYLAND", True)
    monkeypatch.setattr(cc, "_have", lambda cmd: cmd == "hyprctl")
    monkeypatch.setattr(cc.time, "sleep", lambda _: None)
    monkeypatch.setattr(cc.kit, "hypr_invalidate", lambda: None)

    state = {"ws": 2, "active": "0xother"}
    clients = [{
        "address": "0xag1",
        "class": "antigravity-app",
        "title": "Antigravity",
        "workspace": {"id": 1},
    }]

    def fake_hypr_json(name):
        if name == "clients":
            return clients
        if name == "activeworkspace":
            return {"id": state["ws"]}
        if name == "activewindow":
            return {"address": state["active"]}
        return None

    def fake_hypr(*args):
        if args == ("dispatch", 'hl.dsp.focus({ workspace = "1" })'):
            state["ws"] = 1
            return cc.kit.ProcResult(cmd=("hyprctl", *args), code=0, out="ok\n")
        return cc.kit.ProcResult(cmd=("hyprctl", *args), code=0, out="error: unknown")

    monkeypatch.setattr(cc, "_hyprctl_json", fake_hypr_json)
    monkeypatch.setattr(cc.kit, "hypr", fake_hypr)
    monkeypatch.setattr(
        cc, "_hypr_focus_window",
        lambda sel: state.update(active="0xag1") or True,
    )

    res = cc._focus_window("Antigravity")
    assert "Fenêtre focalisée" in res
    assert state["ws"] == 1
    assert state["active"] == "0xag1"
