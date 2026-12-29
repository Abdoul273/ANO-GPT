"""tests/test_uitars_client.py — Tests unitaires du client UI-TARS-1.5-7B (Colab/local)
et de son intégration prioritaire dans core/gui_agent.py."""

from __future__ import annotations

import io
from types import SimpleNamespace

from PIL import Image, ImageDraw

import actions.computer_control as cc
from core import gui_agent, uitars_client


def _png(w: int = 1920, h: int = 1080, *, rect=None) -> bytes:
    im = Image.new("RGB", (w, h), (18, 22, 30))
    if rect is not None:
        ImageDraw.Draw(im).rectangle(rect, fill=(240, 245, 255))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def test_fit_qwen25_vl_size_is_exact_multiple_of_28():
    w, h = uitars_client.fit_qwen25_vl_size(1920, 1080)
    assert w % 28 == 0 and h % 28 == 0
    assert w * h <= uitars_client._MAX_IMAGE_PIXELS
    assert abs((w / h) - (1920 / 1080)) < 0.03


def test_img_point_to_screen_projects_with_monitor_offset():
    # Centre exact d'une image 1288x728 sur un écran secondaire (1920, 0, 1920x1080)
    px, py = uitars_client.img_point_to_screen((644.0, 364.0), (1288, 728), (1920.0, 0.0), (1920.0, 1080.0))
    assert px == 1920 + 960
    assert py == 540


def test_parse_uitars_response_all_actions():
    a1 = uitars_client.parse_uitars_response(
        "Thought: Je clique sur le sélecteur de modèle.\n"
        "Action: click(start_box='<|box_start|>(640,680)<|box_end|>')"
    )
    assert a1.action == "click"
    assert a1.point_img == (640.0, 680.0)
    assert "sélecteur" in a1.thought

    a2 = uitars_client.parse_uitars_response(
        "Thought: Double clic.\nAction: left_double(start_box='(100, 200, 140, 220)')"
    )
    assert a2.action == "double_click"
    assert a2.point_img == (120.0, 210.0)

    a3 = uitars_client.parse_uitars_response("Action: type(content='Gemini Helium\\n')")
    assert a3.action == "type"
    assert a3.text == "Gemini Helium"
    assert a3.press_enter is True

    a4 = uitars_client.parse_uitars_response("Action: hotkey(key='ctrl shift p')")
    assert a4.action == "hotkey"
    assert a4.keys == "ctrl+shift+p"

    a5 = uitars_client.parse_uitars_response(
        "Thought: Option absente.\nAction: finished(content='NOT_FOUND: Options: Neon, Carbon')"
    )
    assert a5.action == "not_found"
    assert "Neon" in a5.reason

    a6 = uitars_client.parse_uitars_response(
        "Thought: Modèle bien sélectionné.\nAction: finished(content='Gemini Helium est sélectionné.')"
    )
    assert a6.action == "done"
    assert "Gemini Helium" in a6.reason


def test_gui_agent_uses_uitars_single_pass_and_verifies_diff(monkeypatch):
    """En mode UI-TARS, 1 seul appel par étape (pas de gros plan), tout en gardant
    la vérification objective des pixels avant/après."""
    img1 = _png(640, 360)
    img2 = _png(640, 360, rect=(250, 120, 420, 280))
    img3 = _png(640, 360, rect=(250, 300, 420, 340))
    state = {"img": img1}
    clicks = []

    monkeypatch.setattr(cc, "_active_window_info", lambda: {"class": "antigravity-app"})
    monkeypatch.setattr(cc, "_active_window_title", lambda: "Antigravity")
    monkeypatch.setattr(cc, "_read_cursor_pos", lambda: (clicks[-1][0], clicks[-1][1]) if clicks else (50.0, 50.0))
    monkeypatch.setattr(gui_agent.time, "sleep", lambda _: None)

    def fake_click(x=None, y=None, button="left", **kw):
        clicks.append((x, y))
        state["img"] = img2 if len(clicks) == 1 else img3
        return f"Clic {button} à ({x},{y})"

    monkeypatch.setattr(cc, "_click", fake_click)

    steps = iter([
        (uitars_client.UiTarsAction(action="click", thought="Ouvrir sélecteur", point_img=(644.0, 655.2)), (1288, 728)),
        (uitars_client.UiTarsAction(action="click", thought="Choisir Helium", point_img=(644.0, 364.0)), (1288, 728)),
        (uitars_client.UiTarsAction(action="done", thought="Confirmé", reason="Gemini Helium sélectionné."), (1288, 728)),
    ])

    res = gui_agent.run_gui_task(
        "Sélectionne Gemini Helium",
        capture_fn=lambda: (state["img"], "image/png", (0.0, 0.0), (1920.0, 1080.0), "eDP-1"),
        uitars_fn=lambda img, goal, history=None: next(steps),
    )

    assert res.ok is True
    assert res.status == "done"
    assert clicks == [(960, 972), (960, 540)]


def test_gui_agent_falls_back_to_azure_when_uitars_server_is_down(monkeypatch):
    img = _png(640, 360)
    monkeypatch.setattr(cc, "_active_window_info", lambda: {"class": "antigravity-app"})
    monkeypatch.setattr(cc, "_active_window_title", lambda: "Antigravity")
    monkeypatch.setattr(cc, "_read_cursor_pos", lambda: (100.0, 100.0))
    monkeypatch.setattr(uitars_client, "reset_circuit", lambda: None)

    def broken_uitars(*a, **kw):
        raise RuntimeError("Colab tunnel offline")

    azure_called = {"n": 0}

    def fake_azure(*a, **kw):
        azure_called["n"] += 1
        return {"action": "done", "reason": "Repli Azure réussi."}, "azure:test"

    res = gui_agent.run_gui_task(
        "Vérifie le modèle",
        capture_fn=lambda: (img, "image/png", (0.0, 0.0), (1920.0, 1080.0), "eDP-1"),
        uitars_fn=broken_uitars,
        vision_fn=fake_azure,
    )

    assert res.ok is True
    assert azure_called["n"] == 1
    assert "Azure" in res.summary


def test_uitars_circuit_breaker_on_http_error(monkeypatch):
    uitars_client.reset_circuit()
    cfg = uitars_client.UiTarsConfig(endpoint="https://offline.trycloudflare.com", api_key="tok")
    monkeypatch.setattr(uitars_client, "get_config", lambda: cfg)

    class FakeHttp:
        def post(self, *a, **kw):
            return SimpleNamespace(status_code=502, text="Bad Gateway")

    monkeypatch.setattr(uitars_client.kit, "http", lambda: FakeHttp())
    assert uitars_client.is_available() is True
    try:
        uitars_client.predict_next_action(_png(320, 180), "test", cfg=cfg)
        assert False, "Devait lever RuntimeError sur 502"
    except RuntimeError:
        pass
    assert uitars_client.is_available() is False
    uitars_client.reset_circuit()


def test_coord_space_for_model_and_norm1000_projection(monkeypatch):
    assert uitars_client.coord_space_for_model("ByteDance-Seed/UI-TARS-1.5-7B") == "pixel"
    assert uitars_client.coord_space_for_model("Qwen/Qwen3-VL-8B-Instruct") == "norm1000"
    assert uitars_client.coord_space_for_model("Hcompany/Holo3-35B-A3B") == "norm1000"

    seen_payload = {}

    class FakeHttp:
        def post(self, url, json=None, headers=None, timeout=None):
            seen_payload["body"] = json
            return SimpleNamespace(
                status_code=200,
                json=lambda: {
                    "choices": [
                        {
                            "message": {
                                "content": "Thought: Centre écran.\nAction: click(start_box='<|box_start|>(500,500)<|box_end|>')"
                            }
                        }
                    ]
                },
            )

    monkeypatch.setattr(uitars_client.kit, "http", lambda: FakeHttp())
    cfg = uitars_client.UiTarsConfig(
        endpoint="https://demo.trycloudflare.com",
        api_key="tok",
        model="Hcompany/Holo3-35B-A3B",
    )
    act, ref_size = uitars_client.predict_next_action(_png(1920, 1080), "Clique au milieu", cfg=cfg)
    assert ref_size == (1000, 1000)
    assert "0-1000" in seen_payload["body"]["messages"][0]["content"][0]["text"]
    px, py = uitars_client.img_point_to_screen(act.point_img, ref_size, (0.0, 0.0), (1920.0, 1080.0))
    assert (px, py) == (960, 540)


def test_colab_notebook_is_valid_json_with_pipe_drain():
    import json
    from pathlib import Path

    nb_path = Path(__file__).resolve().parent.parent / "scripts" / "colab_uitars_notebook.ipynb"
    nb = json.loads(nb_path.read_text(encoding="utf-8"))
    code = "".join("".join(c.get("source", [])) for c in nb["cells"] if c.get("cell_type") == "code")
    assert "Hcompany/Holo3-35B-A3B" in code
    assert "Qwen/Qwen3-VL-8B-Instruct" in code
    assert "for _ in cf.stdout" in code
