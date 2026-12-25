"""Tests ciblés : précision reconnaissance vocale, portier audio et mémoire de travail contextuelle."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
from google.genai import types

from core.ai_stt_corrector import (
    is_noise_only_transcript,
    merge_transcript_fragments,
    normalize_live_transcript,
)
from core.audio_engine import _SmartVoiceGate
from core.live_speech_config import build_realtime_input_config
from core.session_manager import SessionManager
from core.tool_dispatcher import ToolDispatcher
from core.working_context import (
    WorkingContext,
    has_contextual_reference,
    is_close_pronoun_request,
    is_reopen_pronoun_request,
)


def _sine_frame(freq_hz: float = 220.0, amp: float = 0.08, n: int = 320, dc: float = 0.0) -> np.ndarray:
    t = np.arange(n, dtype=np.float32) / 16000.0
    sig = amp * np.sin(2.0 * np.pi * freq_hz * t) + dc
    return np.clip(sig * 32767.0, -32768.0, 32767.0).astype(np.int16)


def test_smart_voice_gate_agc_doux_dc_blocker_et_hangover_long():
    gate = _SmartVoiceGate(16000, 320)
    gate._vad_open = None
    gate._vad_barge = None

    # 1. Voix douce (amp=0.045) avec offset DC important (0.15) :
    # le portier s'ouvre et l'AGC doux relève progressivement le niveau sans écrêtage.
    voice = _sine_frame(freq_hz=260.0, amp=0.045, dc=0.15)
    opened_frames: list[bytes] = []
    for _ in range(15):
        frames, barge = gate.process_frame(voice, speaking=False, headphones=True)
        assert barge is False
        opened_frames.extend(frames)

    last_arr = np.frombuffer(opened_frames[-1], dtype=np.int16).astype(np.float32) / 32768.0
    last_rms = float(np.sqrt(np.mean(last_arr * last_arr)))
    assert last_rms > 0.05  # relevé par l'AGC doux
    assert float(np.max(np.abs(last_arr))) <= 0.96  # protégé par le limiteur doux

    # 2. Pause naturelle de 800 ms (40 trames × 20 ms) en milieu de phrase :
    # le hangover de 1,05 s garde le portier ouvert (ne coupe PAS la phrase en deux).
    quiet = np.zeros(320, dtype=np.int16)
    for _ in range(38):
        frames, _ = gate.process_frame(quiet, speaking=False, headphones=True)
        assert gate._gate_open is True
        assert len(frames) == 1

    # 3. Après 1,05 s de silence total, le portier se referme proprement avec
    # une trame de transition fade-out suivie d'une trame 0x00.
    closed_transition = None
    for _ in range(30):
        frames, _ = gate.process_frame(quiet, speaking=False, headphones=True)
        if not gate._gate_open:
            closed_transition = frames
            break
    assert closed_transition is not None
    assert len(closed_transition) == 2
    assert closed_transition[-1] == b"\x00" * 640


def test_smart_voice_gate_condition_passthrough_half_duplex():
    gate = _SmartVoiceGate(16000, 320)
    soft_voice = _sine_frame(freq_hz=240.0, amp=0.04)
    out = b""
    for _ in range(10):
        out = gate.condition_passthrough(soft_voice)
    arr = np.frombuffer(out, dtype=np.int16).astype(np.float32) / 32768.0
    in_rms = float(np.sqrt(np.mean((soft_voice.astype(np.float32) / 32768.0) ** 2)))
    out_rms = float(np.sqrt(np.mean(arr * arr)))
    assert out_rms > in_rms


def test_realtime_input_config_end_sensitivity_low():
    cfg = build_realtime_input_config({}, full_duplex_active=True, headphones=False)
    dump = cfg.model_dump(by_alias=True, exclude_none=True)
    assert dump["automaticActivityDetection"]["endOfSpeechSensitivity"] == "END_SENSITIVITY_LOW"
    assert dump["automaticActivityDetection"]["startOfSpeechSensitivity"] == "START_SENSITIVITY_HIGH"

    cfg_half = build_realtime_input_config({}, full_duplex_active=False)
    dump_half = cfg_half.model_dump(by_alias=True, exclude_none=True)
    assert dump_half["automaticActivityDetection"]["endOfSpeechSensitivity"] == "END_SENSITIVITY_LOW"
    assert dump_half["automaticActivityDetection"]["prefixPaddingMs"] == 400


def test_merge_et_normalisation_fragments_bpe_et_phonetique():
    # Fragments BPE avec espaces de bord : ne coupe pas les mots
    assert merge_transcript_fragments(["Ouv", "re", " Chrome", " s'il", " te", " plaît"]) == (
        "Ouvre Chrome s'il te plaît"
    )
    # Révisions cumulatives : pas de doublon
    assert merge_transcript_fragments(["Ouvre", "Ouvre Chrome"]) == "Ouvre Chrome"
    # Segments sans espace de bord : séparés par un espace
    assert merge_transcript_fragments(["Ferme", "Kitty"]) == "Ferme Kitty"

    # Normalisation phonétique sûre + suppression tags parasites
    assert normalize_live_transcript("<noise> ouvre quiti et krome [musique]") == "ouvre Kitty et Chrome"
    assert normalize_live_transcript("lance antigravité et notilus") == "lance Antigravity et Nautilus"

    # Anti-bruit conservateur
    assert is_noise_only_transcript("<noise> [musique]") != ""
    assert is_noise_only_transcript("Sous-titres réalisés par la communauté") != ""
    assert is_noise_only_transcript("ferme-le") == ""
    assert is_noise_only_transcript("oui") == ""


def test_working_context_coreferences_ouvrir_fermer_rouvrir_et_media():
    wc = WorkingContext()

    assert is_close_pronoun_request("ferme-le") is True
    assert is_close_pronoun_request("Ferme-la s'il te plaît") is True
    assert is_close_pronoun_request("quitte-le") is True
    assert is_close_pronoun_request("ferme Chrome") is False

    assert is_reopen_pronoun_request("rouvre-le") is True
    assert is_reopen_pronoun_request("remets-la") is True
    assert is_reopen_pronoun_request("ouvre Chrome") is False
    assert has_contextual_reference("mets autre chose") is True

    # 1. Ouvre Chrome → « ferme-le » résout Chrome
    wc.record_tool_action("open_app", {"app_name": "Chrome"}, {"ok": True, "result": "Chrome lancé."})
    assert wc.resolve_close_target() == "Chrome"
    assert "Chrome" in wc.vocabulary_hints()
    assert "Dernière app ouverte : Chrome" in wc.format_for_prompt()

    # 2. Ferme Chrome → « rouvre-le » résout Chrome
    wc.record_tool_action("close_app", {"app_name": "Chrome"}, {"ok": True, "result": "Chrome fermé."})
    assert wc.resolve_reopen_target() == "Chrome"
    assert "Dernière app fermée : Chrome" in wc.format_for_prompt()

    # 3. Lance une musique → le contexte conserve le média actif
    wc.record_tool_action(
        "music_control",
        {"action": "play", "query": "Daft Punk"},
        {"ok": True, "result": "Lecture de Daft Punk."},
    )
    prompt_block = wc.format_for_prompt()
    assert "Daft Punk" in prompt_block
    assert wc.consume_delta_note() != ""
    assert wc.consume_delta_note() == ""  # pas de répétition si inchangé


def test_close_app_resout_ferme_le_depuis_working_context(monkeypatch):
    from actions import close_app as mod

    wc = WorkingContext()
    wc.record_app_opened("Chrome")

    closed_addrs: list[str] = []
    monkeypatch.setattr(mod, "_SYSTEM", "Linux")
    monkeypatch.setattr(mod, "_HAS_TRACKER", False)
    monkeypatch.setattr(mod, "_HAS_WINDOW_INSTANCES", False)
    monkeypatch.setattr(
        mod,
        "_hypr_clients",
        lambda: [
            {
                "address": "0xabc1",
                "class": "google-chrome",
                "initialClass": "google-chrome",
                "title": "YouTube - Google Chrome",
                "workspace": {"id": 1},
                "pid": 99999,
            }
        ],
    )
    monkeypatch.setattr(
        mod,
        "_close_single_window",
        lambda win, force=False: closed_addrs.append(win["address"]) or True,
    )

    result = mod.close_app(
        {"description": "ferme-le"},
        session_memory={"working_context": wc},
    )
    assert closed_addrs == ["0xabc1"]
    assert "fermé" in result.lower()
    assert wc.last_closed_app != ""


def test_receive_audio_attend_phrase_complete_avant_extend_toolkit_et_injecte_contexte(monkeypatch):
    from core import session_manager as sm

    monkeypatch.setattr(sm, "_voice_engine_settings", lambda: {})
    monkeypatch.setattr(sm, "voice_settings_for_mode", lambda s: {"voice_provider": "gemini"})
    monkeypatch.setattr(sm, "_live_audio_data", lambda _r: b"")

    async def scenario():
        extended_phrases: list[str] = []
        sent_tool_responses = []
        wc = WorkingContext()

        async def fake_execute_tool(fc):
            return types.FunctionResponse(
                id=fc.id,
                name=fc.name,
                response={"ok": True, "result": "Chrome ouvert."},
            )

        host = SimpleNamespace(
            _full_duplex_active=True,
            _headphones_active=True,
            _interrupted=False,
            _noise_turn=False,
            _foreign_noise_turn=False,
            _model_turn_active=False,
            _is_speaking=False,
            _is_thinking=False,
            _pending_vision=None,
            _vision_close_pending=False,
            _dashboard=None,
            _speech_display_open=False,
            _audio_played_sec=0.0,
            _turn_done_event=asyncio.Event(),
            _active_tool_tasks=set(),
            _tool_tasks_by_id={},
            _active_tool_packs=frozenset(),
            _working_context=wc,
            _tool_session_memory={"working_context": wc},
            _deferred_context="[CONTEXTE — ce qui a changé depuis] Fenêtre: google-chrome",
            _last_voice_audio_ms=0.0,
            _conversation_language="fr-FR",
            speech_text_queue=asyncio.Queue(),
            audio_in_queue=asyncio.Queue(),
            ui=SimpleNamespace(
                write_log=lambda _t: None,
                set_state=lambda _s: None,
                set_user_transcript=lambda _t, final=False: None,
                muted=False,
            ),
            thought_streamer=SimpleNamespace(
                on_speaking_start=Mock(),
                on_turn_complete=Mock(),
                feed_tool_start=Mock(),
                feed_tool_end=Mock(),
                interrupt=Mock(),
            ),
            discard_model_audio=lambda: False,
            _clear_interrupted=Mock(),
            _end_discarded_turn=Mock(),
            _finish_silent_turn=Mock(),
            _remember_turn=Mock(),
            _inject_turn_context=lambda _u: asyncio.sleep(0),
            _fallback_after_bad_voice=Mock(),
            _maybe_show_clock_particles=Mock(),
            _check_unbacked_claim=Mock(return_value=False),
            _screen_foreign_transcript=lambda _t: False,
            _try_switch_conversation_language=lambda _t: False,
            detect_contextual_persona=lambda _t: None,
            _extend_toolkit=lambda phrase: extended_phrases.append(phrase) or True,
            check_continuous_vision_voice_trigger=lambda _t: None,
            check_persona_voice_trigger=lambda _t: None,
            _queue_spoken_text=lambda _t: None,
            handle_server_interrupted=Mock(),
            stop_local_playback=Mock(),
            _execute_tool=fake_execute_tool,
        )
        host._execute_tool_batch = lambda calls: ToolDispatcher._execute_tool_batch(host, calls)
        host._cancel_tool_calls = lambda ids: ToolDispatcher._cancel_tool_calls(host, ids)

        class Session:
            async def send_tool_response(self, *, function_responses):
                sent_tool_responses.extend(function_responses)

            async def receive(self):
                # 1. Appel d'outil open_app → doit enrichir WorkingContext ET livrer _deferred_context
                fc = SimpleNamespace(id="call-1", name="open_app", args={"app_name": "Chrome"})
                yield SimpleNamespace(
                    server_content=None,
                    tool_call=SimpleNamespace(function_calls=[fc]),
                    tool_call_cancellation=None,
                )
                await asyncio.sleep(0.02)

                # 2. Phrase multi-fragments réclamant le paquet musique :
                # ne doit PAS couper sur "Mets YouTube", mais attendre la fin !
                yield SimpleNamespace(
                    server_content=SimpleNamespace(
                        interrupted=False,
                        model_turn=None,
                        output_transcription=None,
                        input_transcription=SimpleNamespace(text="Mets YouTube"),
                        turn_complete=False,
                    ),
                    tool_call=None,
                    tool_call_cancellation=None,
                )
                yield SimpleNamespace(
                    server_content=SimpleNamespace(
                        interrupted=False,
                        model_turn=None,
                        output_transcription=None,
                        input_transcription=SimpleNamespace(text=" et cherche un tuto Python"),
                        turn_complete=False,
                    ),
                    tool_call=None,
                    tool_call_cancellation=None,
                )
                # Le modèle commence à répondre → déclenche _extend_toolkit avec la phrase COMPLÈTE
                yield SimpleNamespace(
                    server_content=SimpleNamespace(
                        interrupted=False,
                        model_turn=None,
                        output_transcription=SimpleNamespace(text="Je regarde."),
                        input_transcription=None,
                        turn_complete=False,
                    ),
                    tool_call=None,
                    tool_call_cancellation=None,
                )
                raise asyncio.CancelledError

        host.session = Session()
        with pytest.raises(asyncio.CancelledError):
            await SessionManager._receive_audio(host)

        # Vérifie que _deferred_context et WorkingContext ont été transmis en direct
        assert len(sent_tool_responses) == 1
        ctx = sent_tool_responses[0].response.get("_contexte_actif", "")
        assert "google-chrome" in ctx
        assert "dernière_app_ouverte=Chrome" in ctx
        assert host._deferred_context == ""

        # Vérifie que _extend_toolkit a reçu la phrase ENTIÈRE, pas tronquée
        assert extended_phrases == ["Mets YouTube et cherche un tuto Python"]

    asyncio.run(scenario())
