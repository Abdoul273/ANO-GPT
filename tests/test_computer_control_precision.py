"""Tests ciblés des améliorations précision clavier/curseur, vision continue et paquets d'outils."""
from __future__ import annotations

import actions.computer_control as cc
from core import continuous_vision as cv
from core import tool_packs as tp


def test_unicode_french_text_uses_atomic_clipboard_never_drops_accents(monkeypatch):
    """Un texte français accentué passe par le presse-papiers atomique préservé
    (ou wtype), jamais par ydotool type qui supprime les accents."""
    events = []
    monkeypatch.setattr(cc, "_WAYLAND", True)
    monkeypatch.setattr(cc, "_have", lambda cmd: cmd in ("ydotool", "wtype", "wl-copy", "wl-paste"))
    monkeypatch.setattr(cc, "_clipboard_read_raw", lambda: "ancien-contenu")
    monkeypatch.setattr(
        cc, "_clipboard_copy",
        lambda text, preserve_newlines=False: events.append(("copy", text, preserve_newlines)) or True,
    )
    monkeypatch.setattr(cc, "_clipboard_paste", lambda terminal=None: events.append(("paste",)) or "Collé (ydotool)")
    monkeypatch.setattr(cc, "_schedule_clipboard_restore", lambda prev, delay_s=0.45: events.append(("restore", prev)))
    monkeypatch.setattr(cc.time, "sleep", lambda _: None)

    phrase = "Améliore ANO-GPT à fond, là tu fais n'importe quoi !"
    res = cc._type_text(phrase)

    assert "Améliore ANO-GPT à fond" in res
    assert ("copy", phrase, False) in events
    assert ("paste",) in events
    assert ("restore", "ancien-contenu") in events


def test_unicode_falls_back_to_wtype_with_double_dash_when_no_clipboard(monkeypatch):
    """Sans wl-copy, wtype -- <texte> est appelé avant ydotool pour préserver les accents."""
    run_cmds = []
    monkeypatch.setattr(cc, "_WAYLAND", True)
    monkeypatch.setattr(cc, "_have", lambda cmd: cmd in ("ydotool", "wtype"))

    def mock_run(cmd, *args, **kwargs):
        run_cmds.append(cmd)
        return cc.kit.ProcResult(cmd=tuple(cmd), code=0)

    monkeypatch.setattr(cc.kit, "run", mock_run)

    res = cc._type_text("éàç — test")
    assert "Texte tapé" in res
    assert any(cmd[:2] == ["wtype", "--"] and "éàç — test" in cmd for cmd in run_cmds)
    assert not any(cmd[0] == "ydotool" for cmd in run_cmds)


def test_scroll_uses_ydotool_mousemove_wheel(monkeypatch):
    """Sur ydotool 1.x (Arch), le défilement utilise `ydotool mousemove -w -- dx dy`."""
    run_cmds = []
    monkeypatch.setattr(cc, "_WAYLAND", True)
    monkeypatch.setattr(cc, "_have", lambda cmd: cmd == "ydotool")

    def mock_run(cmd, *args, **kwargs):
        run_cmds.append(cmd)
        return cc.kit.ProcResult(cmd=tuple(cmd), code=0)

    monkeypatch.setattr(cc.kit, "run", mock_run)

    res = cc.computer_control({"action": "scroll", "direction": "down", "amount": 4})
    assert "Défilement down x4" in res
    assert ["ydotool", "mousemove", "-w", "--", "0", "-4"] in run_cmds


def test_double_click_uses_single_ydotool_repeat_call(monkeypatch):
    """Double-clic atomique (-r 2 -D 30) pour ne jamais dépasser le seuil système."""
    run_cmds = []
    monkeypatch.setattr(cc, "_WAYLAND", True)
    monkeypatch.setattr(cc, "_have", lambda cmd: cmd in ("ydotool", "hyprctl"))
    monkeypatch.setattr(cc, "_move", lambda x, y, **kw: f"Souris → ({x},{y})")
    monkeypatch.setattr(cc.time, "sleep", lambda _: None)

    def mock_run(cmd, *args, **kwargs):
        run_cmds.append(cmd)
        if cmd[:2] == ["hyprctl", "cursorpos"]:
            return cc.kit.ProcResult(cmd=tuple(cmd), code=0, out='{"x":420,"y":210}')
        return cc.kit.ProcResult(cmd=tuple(cmd), code=0)

    monkeypatch.setattr(cc.kit, "run", mock_run)

    res = cc.computer_control({"action": "double_click", "x": 420, "y": 210})
    assert "Clic left à (420,210)" in res
    assert ["ydotool", "click", "-r", "2", "-D", "30", "0xC0"] in run_cmds


def test_click_and_type_atomic_workflow(monkeypatch):
    """click_and_type localise, clique, efface optionnellement, tape et valide."""
    events = []
    monkeypatch.setattr(cc, "_screen_find", lambda desc: (640, 900))
    monkeypatch.setattr(cc, "_click", lambda **kw: events.append(("click", kw["x"], kw["y"])) or "Clic left à (640,900)")
    monkeypatch.setattr(cc, "_clear_line", lambda term: events.append(("clear", term)) or "Touche pressée : backspace")
    monkeypatch.setattr(cc, "_type_text", lambda text, **kw: events.append(("type", text)) or f"Texte tapé : «{text}»")
    monkeypatch.setattr(cc, "_press_key", lambda k: events.append(("press", k)) or f"Touche pressée : {k}")
    monkeypatch.setattr(cc, "_active_window_info", lambda: {"address": "0x1", "class": "antigravity"})
    monkeypatch.setattr(cc.time, "sleep", lambda _: None)

    res = cc.computer_control({
        "action": "click_and_type",
        "description": "zone de saisie",
        "text": "Améliore à fond",
        "clear_first": True,
        "press_enter": True,
    })
    assert "validé par Entrée" in res
    assert events == [
        ("click", 640, 900),
        ("clear", False),
        ("type", "Améliore à fond"),
        ("press", "enter"),
    ]


def test_parse_new_chat_routes_to_app_action():
    parsed = cc._parse_control_locally("Ouvre une nouvelle discussion")
    assert parsed == {"action": "app_action", "params": {"intent": "new_chat"}}


def test_continuous_vision_never_triggers_on_regarde_bien_alone():
    """Régression session 2026-12-25 : « Non, regarde bien. Ça a changé... »
    ne doit plus jamais allumer la webcam."""
    assert not cv.is_vision_activation_phrase(
        "Non, regarde bien. Ça a changé. Je suis maintenant à 24 Go."
    )
    assert not cv.is_vision_activation_phrase("Regarde ça sur mon écran")
    assert cv.is_vision_activation_phrase("Regarde bien ce que je fais")
    assert cv.is_vision_activation_phrase("Active la vision continue")


def test_tool_packs_no_useless_reconnection_on_camera_question_or_antigravity():
    """Régression session 2026-12-25 : ni 'Pourquoi tu as activé la caméra?'
    ni 'Navigue vers Antigravity' ni 'Va sur le bureau 1' ne doivent reconnecter."""
    assert tp.resolve("Pourquoi tu as activé la caméra ?") == frozenset()
    assert tp.resolve("Ferme la caméra") == frozenset()
    assert tp.resolve("Navigue vers Antigravity") == frozenset()
    assert tp.resolve("Va sur le bureau 1") == frozenset()
    assert tp.resolve("Ouvre la caméra frontale") == {"camera"}
    assert tp.resolve("Prends-moi en photo") == {"camera"}


def test_open_app_antigravity_focuses_existing_app_and_never_launches_ide(monkeypatch):
    """Régression session 2026-12-25 06:40 : 'Antigravity' = Antigravity App
    (antigravity / antigravity-app), pas Antigravity IDE, et bascule sur la
    fenêtre déjà ouverte au lieu d'en relancer une autre."""
    import actions.open_app as oa

    assert oa._APP_ALIASES["antigravity"]["Linux"] == "antigravity"
    assert oa._APP_ALIASES["antigravity app"]["Linux"] == "antigravity"
    assert oa._APP_ALIASES["antigravity ide"]["Linux"] == "antigravity-ide"

    focused = []
    launched = []
    monkeypatch.setattr(oa, "_SYSTEM", "Linux")
    monkeypatch.setattr(oa.kit, "which", lambda cmd: "/usr/bin/hyprctl" if cmd == "hyprctl" else None)
    monkeypatch.setattr(oa, "_hyprctl_json", lambda name: [
        {"address": "0xag1", "class": "antigravity-app", "title": "Discussion", "workspace": {"id": 1}},
    ] if name == "clients" else {"id": 2})
    monkeypatch.setattr(oa, "_focus_workspace", lambda ws: focused.append(("ws", ws)) or True)
    monkeypatch.setattr(oa, "_focus_window", lambda sel: focused.append(("win", sel)) or True)
    monkeypatch.setitem(oa._OS_LAUNCHERS, "Linux", lambda cand, instance_name=None: launched.append(cand) or True)

    res = oa.open_app({"app_name": "Antigravity"})
    assert "déjà ouvert" in res
    assert ("ws", 1) in focused
    assert ("win", "address:0xag1") in focused
    assert launched == []


def test_focus_window_distinguishes_antigravity_app_from_ide(monkeypatch):
    focused = []
    monkeypatch.setattr(cc, "_WAYLAND", True)
    monkeypatch.setattr(cc, "_have", lambda cmd: cmd == "hyprctl")
    monkeypatch.setattr(cc.time, "sleep", lambda _: None)
    clients = [
        {"address": "0xide", "class": "antigravity-ide", "title": "ANO-GPT", "workspace": {"id": 2}},
        {"address": "0xapp", "class": "antigravity-app", "title": "Discussion", "workspace": {"id": 1}},
    ]
    active = {"address": "0xapp"}
    monkeypatch.setattr(cc, "_hyprctl_json", lambda name: clients if name == "clients" else active)
    monkeypatch.setattr(cc, "_hypr_dispatch", lambda *a: True)
    monkeypatch.setattr(cc, "_hypr_focus_window", lambda sel: focused.append(sel) or True)

    res = cc._focus_window("Antigravity App")
    assert focused == ["address:0xapp"]
    assert "Discussion" in res or "antigravity-app" in res

    focused.clear()
    active["address"] = "0xide"
    res_ide = cc._focus_window("Antigravity IDE")
    assert focused == ["address:0xide"]
    assert "ANO-GPT" in res_ide or "antigravity-ide" in res_ide


def test_gaierror_is_treated_as_network_drop_not_code_bug():
    import socket
    import main as anogpt_main

    err = socket.gaierror(-3, "Temporary failure in name resolution")
    assert anogpt_main.is_connection_dropped_error(err) is True
    assert anogpt_main.is_connection_dropped_error(TimeoutError("timeout")) is True
    assert anogpt_main.is_connection_dropped_error(ValueError("vrai bug")) is False


