"""Tests du mode vocal full-duplex natif Gemini Live (barge-in instantané)."""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
from google.genai import types

from core import audio_router
from core.audio_engine import (
    AudioEngine,
    ContinuousOutputPlayer,
    _SmartVoiceGate,
    _apply_duck_gain,
)
from core.live_speech_config import (
    build_realtime_input_config,
    normalise_voice_interrupt_mode,
    voice_interrupt_mode,
)
from core.session_manager import SessionManager
from core.tool_dispatcher import ToolDispatcher


def test_voice_interrupt_mode_defaut_et_retrocompatibilite():
    assert voice_interrupt_mode({}) == "full_duplex"
    assert voice_interrupt_mode({"voice_barge_in_enabled": True}) == "full_duplex"
    assert voice_interrupt_mode({"voice_barge_in_enabled": False}) == "manual"
    assert voice_interrupt_mode({
        "voice_barge_in_enabled": False,
        "voice_interrupt_mode": "full_duplex",
    }) == "full_duplex"
    assert voice_interrupt_mode({"voice_interrupt_mode": "keywords"}) == "keywords"
    assert normalise_voice_interrupt_mode("invalide") == "full_duplex"


def test_build_realtime_input_config_full_duplex_et_half_duplex():
    cfg_spk = build_realtime_input_config({}, full_duplex_active=True, headphones=False)
    dump_spk = cfg_spk.model_dump(by_alias=True, exclude_none=True)
    assert dump_spk["activityHandling"] == "START_OF_ACTIVITY_INTERRUPTS"
    assert dump_spk["automaticActivityDetection"]["startOfSpeechSensitivity"] == "START_SENSITIVITY_HIGH"
    assert dump_spk["automaticActivityDetection"]["prefixPaddingMs"] == 450

    cfg_hp = build_realtime_input_config({}, full_duplex_active=True, headphones=True)
    dump_hp = cfg_hp.model_dump(by_alias=True, exclude_none=True)
    assert dump_hp["activityHandling"] == "START_OF_ACTIVITY_INTERRUPTS"
    assert dump_hp["automaticActivityDetection"]["startOfSpeechSensitivity"] == "START_SENSITIVITY_HIGH"
    assert dump_hp["automaticActivityDetection"]["prefixPaddingMs"] == 450

    cfg_half = build_realtime_input_config({}, full_duplex_active=False)
    dump_half = cfg_half.model_dump(by_alias=True, exclude_none=True)
    assert dump_half["activityHandling"] == "NO_INTERRUPTION"


def test_send_realtime_laisse_passer_pcm_pendant_parole_en_full_duplex(monkeypatch):
    async def scenario():
        sent = []

        async def send(**kwargs):
            sent.append(kwargs)

        monkeypatch.setattr(
            "core.session_manager.live_captions_provider",
            lambda _cfg: "gemini_live",
        )
        host = SimpleNamespace(
            out_queue=asyncio.Queue(),
            session=SimpleNamespace(send_realtime_input=send),
            ui=SimpleNamespace(muted=False),
            _full_duplex_active=True,
            _is_speaking=True,
            _model_turn_active=True,
            _interrupted=False,
            _speech_output_epoch=5,
        )
        await host.out_queue.put({
            "data": b"\x10\x20",
            "mime_type": "audio/pcm;rate=16000",
            "_audio_epoch": 4,
            "_captured_at": time.monotonic(),
        })
        task = asyncio.create_task(SessionManager._send_realtime(host))
        await asyncio.sleep(0)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        assert sent == [{"audio": {"data": b"\x10\x20", "mime_type": "audio/pcm;rate=16000"}}]

    asyncio.run(scenario())


def test_send_realtime_bloque_toujours_mute_et_stale_en_full_duplex(monkeypatch):
    async def scenario():
        sent = []

        async def send(**kwargs):
            sent.append(kwargs)

        monkeypatch.setattr(
            "core.session_manager.live_captions_provider",
            lambda _cfg: "gemini_live",
        )
        host = SimpleNamespace(
            out_queue=asyncio.Queue(),
            session=SimpleNamespace(send_realtime_input=send),
            ui=SimpleNamespace(muted=True),
            _full_duplex_active=True,
            _is_speaking=True,
            _model_turn_active=True,
            _interrupted=False,
            _speech_output_epoch=1,
        )
        await host.out_queue.put({
            "data": b"\x10\x20",
            "mime_type": "audio/pcm;rate=16000",
            "_captured_at": time.monotonic(),
        })
        task = asyncio.create_task(SessionManager._send_realtime(host))
        await asyncio.sleep(0)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        assert sent == []

    asyncio.run(scenario())


def test_handle_server_interrupted_purge_et_garde_le_micro_ouvert():
    logs: list[str] = []
    states: list[str] = []

    class FakeTask:
        def __init__(self):
            self.cancelled = False

        def done(self):
            return False

        def cancel(self):
            self.cancelled = True

    host = SimpleNamespace(
        _speech_output_epoch=7,
        _barge_duck_until=time.monotonic() + 1.0,
        _model_turn_active=True,
        _is_thinking=True,
        _audio_turn_active=True,
        _audio_turn_pending=True,
        _interrupted=False,
        _discard_turn_audio=False,
        _is_speaking=True,
        _speaking_lock=threading.Lock(),
        _audio_abort_event=threading.Event(),
        _speech_display_open=True,
        _turn_done_event=asyncio.Event(),
        _active_turn_task=FakeTask(),
        audio_in_queue=asyncio.Queue(),
        speech_text_queue=asyncio.Queue(),
        thought_streamer=SimpleNamespace(interrupt=Mock()),
        ui=SimpleNamespace(
            muted=False,
            write_log=logs.append,
            set_state=states.append,
        ),
    )
    host._drain_spoken_text_queue = lambda: AudioEngine._drain_spoken_text_queue(host)
    host._reset_speech_sync = lambda: AudioEngine._reset_speech_sync(host)
    host.set_speaking = lambda value: AudioEngine.set_speaking(host, value)
    host.audio_in_queue.put_nowait(b"chunk1")
    host.audio_in_queue.put_nowait(b"chunk2")

    briefing_task = host._active_turn_task
    AudioEngine.handle_server_interrupted(host)

    assert host.audio_in_queue.empty()
    assert host._audio_abort_event.is_set()
    assert host._model_turn_active is False
    assert host._is_thinking is False
    assert host._interrupted is False
    assert host._discard_turn_audio is False
    assert host._speech_output_epoch == 7  # ne casse pas le PCM utilisateur déjà en vol
    assert host._turn_done_event.is_set()
    assert briefing_task.cancelled is True
    assert host.thought_streamer.interrupt.called
    assert "[INLINE_END]" in logs
    assert states[-1] == "LISTENING"


def test_receive_audio_reagit_a_interrupted_et_tool_call_cancellation(monkeypatch):
    from core import session_manager as sm

    monkeypatch.setattr(sm, "_voice_engine_settings", lambda: {})
    monkeypatch.setattr(sm, "voice_settings_for_mode", lambda s: {"voice_provider": "gemini"})
    monkeypatch.setattr(sm, "_live_audio_data", lambda _r: b"")

    async def scenario():
        logs: list[str] = []
        sent_tool_responses = []
        tool_started = asyncio.Event()
        tool_was_cancelled = asyncio.Event()

        async def slow_tool(fc):
            tool_started.set()
            try:
                await asyncio.sleep(5.0)
            except asyncio.CancelledError:
                tool_was_cancelled.set()
                raise
            return types.FunctionResponse(id=fc.id, name=fc.name, response={"ok": True})

        host = SimpleNamespace(
            _full_duplex_active=True,
            _headphones_active=True,
            _interrupted=False,
            _noise_turn=False,
            _model_turn_active=True,
            _is_speaking=True,
            _is_thinking=False,
            _pending_vision=None,
            _vision_close_pending=False,
            _dashboard=None,
            _speech_display_open=False,
            _audio_played_sec=0.0,
            _turn_done_event=asyncio.Event(),
            _active_tool_tasks=set(),
            _tool_tasks_by_id={},
            speech_text_queue=asyncio.Queue(),
            audio_in_queue=asyncio.Queue(),
            ui=SimpleNamespace(write_log=logs.append, set_state=lambda _s: None, muted=False),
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
            _fallback_after_bad_voice=Mock(),
            _maybe_show_clock_particles=Mock(),
            _check_unbacked_claim=Mock(return_value=False),
            handle_server_interrupted=Mock(),
            _execute_tool=slow_tool,
        )
        host._execute_tool_batch = lambda calls: ToolDispatcher._execute_tool_batch(host, calls)
        host._cancel_tool_calls = lambda ids: ToolDispatcher._cancel_tool_calls(host, ids)

        class Session:
            async def send_tool_response(self, *, function_responses):
                sent_tool_responses.extend(function_responses)

            async def receive(self):
                # 1. Interruption serveur en plein discours
                yield SimpleNamespace(
                    server_content=SimpleNamespace(
                        interrupted=True,
                        model_turn=None,
                        output_transcription=None,
                        input_transcription=None,
                        turn_complete=False,
                    ),
                    tool_call=None,
                    tool_call_cancellation=None,
                )
                # 2. Outil lancé puis annulé par tool_call_cancellation
                fc = SimpleNamespace(id="call-42", name="web_search", args={"query": "test"})
                yield SimpleNamespace(
                    server_content=None,
                    tool_call=SimpleNamespace(function_calls=[fc]),
                    tool_call_cancellation=None,
                )
                await asyncio.wait_for(tool_started.wait(), timeout=1.0)
                yield SimpleNamespace(
                    server_content=None,
                    tool_call=None,
                    tool_call_cancellation=SimpleNamespace(ids=["call-42"]),
                )
                await asyncio.wait_for(tool_was_cancelled.wait(), timeout=1.0)
                await asyncio.sleep(0.02)
                raise asyncio.CancelledError

        host.session = Session()
        with pytest.raises(asyncio.CancelledError):
            await SessionManager._receive_audio(host)

        host.handle_server_interrupted.assert_called_once()
        assert tool_was_cancelled.is_set()
        # Aucune réponse d'outil ne doit être renvoyée pour un ID annulé par le serveur
        assert sent_tool_responses == []
        assert any("annulée" in line for line in logs)

    asyncio.run(scenario())


def test_apply_duck_gain_preserve_identite_et_attenue_proprement():
    pcm = (np.ones(480, dtype=np.int16) * 10000).tobytes()
    assert _apply_duck_gain(pcm, 1.0, 1.0) == pcm

    ducked = _apply_duck_gain(pcm, 0.2, 0.2)
    arr = np.frombuffer(ducked, dtype=np.int16)
    assert np.all((arr >= 1999) & (arr <= 2001))


def test_local_barge_ducker_respecte_armement_et_silence():
    gate = _SmartVoiceGate(16000, 320)
    gate._vad_open = None
    gate._vad_barge = None
    # Bruit ambiant réaliste (~0.014 RMS) : au repos, seul du silence 0x00 part (0 tour fantôme).
    ambient = (np.ones(320, dtype=np.int16) * 450).astype(np.int16)
    for _ in range(15):
        frames, barge = gate.process_frame(ambient, speaking=False, headphones=False)
        assert barge is False
        assert frames == [b"\x00" * 640]

    # Pendant qu'ANO parle fort (speaker_rms=0.25), un écho résiduel (0.04) est ignoré
    # (0 bégaiement / faux positif).
    echo_residual = (np.ones(320, dtype=np.int16) * 1300).astype(np.int16)
    for _ in range(15):
        frames, barge = gate.process_frame(
            echo_residual, speaking=True, headphones=False, speaker_rms=0.25,
        )
        assert barge is False
        assert frames == [b"\x00" * 640]

    # Une vraie voix utilisateur (~0.15 RMS) déclenche une coupure franche avec pré-roll 360 ms !
    user_voice = (np.ones(320, dtype=np.int16) * 5000).astype(np.int16)
    triggered_frames = []
    triggered = False
    for _ in range(10):
        frames, barge = gate.process_frame(
            user_voice, speaking=True, headphones=False, speaker_rms=0.25,
        )
        if barge:
            triggered = True
            triggered_frames = frames
            break
    assert triggered is True
    assert len(triggered_frames) >= 4  # contient le pré-roll avant le point de déclenchement


def test_continuous_output_player_flush_immediate_et_enveloppe():
    player = ContinuousOutputPlayer(SimpleNamespace(), samplerate=24000, channels=1)
    loud = (np.ones(480, dtype=np.int16) * 12000).tobytes()
    player.push(loud + loud)
    assert player.buffered_bytes() == len(loud) * 2

    out = bytearray(len(loud))
    player._callback(out, 480, None, None)
    assert bytes(out) == loud
    assert player.speaker_rms_env > 0.3

    # Coupure immédiate : vide le reste et sort un fade-out doux puis 0x00
    dropped = player.flush_immediate()
    assert dropped == len(loud)
    assert player.buffered_bytes() == 0

    out_fade = bytearray(len(loud))
    player._callback(out_fade, 480, None, None)
    arr_fade = np.frombuffer(out_fade, dtype=np.int16)
    assert arr_fade[-1] == 0

    out_silent = bytearray(len(loud))
    player._callback(out_silent, 480, None, None)
    assert bytes(out_silent) == b"\x00" * len(loud)


def test_stop_local_playback_arme_local_barge_dropping_sur_tour_en_vol():
    host = SimpleNamespace(
        _model_turn_active=True,
        _interrupted=False,
        _discard_turn_audio=False,
        _local_barge_dropping=False,
        _local_barge_since=0.0,
        _is_speaking=True,
        _speaking_lock=threading.Lock(),
        _audio_abort_event=threading.Event(),
        _speech_display_open=False,
        _turn_done_event=asyncio.Event(),
        audio_in_queue=asyncio.Queue(),
        speech_text_queue=asyncio.Queue(),
        ui=SimpleNamespace(muted=False, write_log=lambda _t: None, set_state=lambda _s: None),
    )
    host._drain_spoken_text_queue = lambda: AudioEngine._drain_spoken_text_queue(host)
    host._reset_speech_sync = lambda: AudioEngine._reset_speech_sync(host)
    host.set_speaking = lambda value: AudioEngine.set_speaking(host, value)

    AudioEngine.stop_local_playback(host, drop_in_flight_turn=True)
    assert AudioEngine.discard_model_audio(host) is True

    AudioEngine._end_discarded_turn(host)
    assert AudioEngine.discard_model_audio(host) is False


def test_stop_local_playback_coupe_file_locale_sans_bloquer_le_nouveau_tour():
    logs: list[str] = []
    states: list[str] = []
    host = SimpleNamespace(
        _speech_output_epoch=4,
        _barge_duck_until=time.monotonic() + 1.0,
        _barge_mute_until=time.monotonic() + 1.0,
        _model_turn_active=False,
        _audio_turn_active=True,
        _interrupted=False,
        _is_speaking=True,
        _speaking_lock=threading.Lock(),
        _audio_abort_event=threading.Event(),
        _speech_display_open=True,
        _turn_done_event=asyncio.Event(),
        audio_in_queue=asyncio.Queue(),
        speech_text_queue=asyncio.Queue(),
        ui=SimpleNamespace(muted=False, write_log=logs.append, set_state=states.append),
    )
    host._drain_spoken_text_queue = lambda: AudioEngine._drain_spoken_text_queue(host)
    host._reset_speech_sync = lambda: AudioEngine._reset_speech_sync(host)
    host.set_speaking = lambda value: AudioEngine.set_speaking(host, value)
    host.audio_in_queue.put_nowait(b"rest1")
    host.audio_in_queue.put_nowait(b"rest2")

    AudioEngine.stop_local_playback(host)

    assert host.audio_in_queue.empty()
    assert host._audio_abort_event.is_set()
    assert host._interrupted is False
    assert host._speech_output_epoch == 4
    assert host._turn_done_event.is_set()
    assert "[INLINE_END]" in logs
    assert states[-1] == "LISTENING"


def test_receive_audio_coupe_lecture_locale_sur_input_transcription_et_separe_les_tours(monkeypatch):
    from core import session_manager as sm

    monkeypatch.setattr(sm, "_voice_engine_settings", lambda: {})
    monkeypatch.setattr(sm, "voice_settings_for_mode", lambda s: {"voice_provider": "gemini"})
    monkeypatch.setattr(sm, "_live_audio_data", lambda _r: b"")

    async def scenario():
        logs: list[str] = []
        remembered: list[tuple[str, str]] = []
        stop_calls = []

        host = SimpleNamespace(
            _full_duplex_active=True,
            _headphones_active=False,
            _interrupted=False,
            _noise_turn=False,
            _model_turn_active=False,
            _is_speaking=True,
            _is_thinking=False,
            _pending_vision=None,
            _vision_close_pending=False,
            _dashboard=None,
            _speech_display_open=False,
            _audio_played_sec=0.0,
            _turn_done_event=asyncio.Event(),
            _active_tool_tasks=set(),
            _tool_tasks_by_id={},
            _tool_session_memory={},
            _last_voice_audio_ms=0.0,
            _conversation_language="fr-FR",
            speech_text_queue=asyncio.Queue(),
            audio_in_queue=asyncio.Queue(),
            ui=SimpleNamespace(
                write_log=logs.append,
                set_state=lambda _s: None,
                set_user_transcript=lambda _t, final=False: None,
                muted=False,
            ),
            thought_streamer=SimpleNamespace(
                on_speaking_start=Mock(),
                on_turn_complete=Mock(),
                interrupt=Mock(),
            ),
            discard_model_audio=lambda: False,
            _clear_interrupted=Mock(),
            _end_discarded_turn=Mock(),
            _finish_silent_turn=Mock(),
            _remember_turn=lambda u, a: remembered.append((u, a)),
            _inject_turn_context=lambda _u: asyncio.sleep(0),
            _fallback_after_bad_voice=Mock(),
            _maybe_show_clock_particles=Mock(),
            _check_unbacked_claim=Mock(return_value=False),
            _screen_foreign_transcript=lambda _t: False,
            _try_switch_conversation_language=lambda _t: False,
            detect_contextual_persona=lambda _t: None,
            _extend_toolkit=lambda _t: False,
            check_continuous_vision_voice_trigger=lambda _t: None,
            check_persona_voice_trigger=lambda _t: None,
            _queue_spoken_text=lambda _t: None,
            handle_server_interrupted=Mock(),
            stop_local_playback=lambda: stop_calls.append(True),
        )

        class Session:
            async def receive(self):
                # Tour 1 : utilisateur dit "Salut", le modèle commence à répondre
                yield SimpleNamespace(
                    server_content=SimpleNamespace(
                        interrupted=False,
                        model_turn=None,
                        output_transcription=None,
                        input_transcription=SimpleNamespace(text="Salut"),
                        turn_complete=False,
                    ),
                    tool_call=None,
                    tool_call_cancellation=None,
                )
                yield SimpleNamespace(
                    server_content=SimpleNamespace(
                        interrupted=False,
                        model_turn=None,
                        output_transcription=SimpleNamespace(text="Salut ! Comment ça va ?"),
                        input_transcription=None,
                        turn_complete=False,
                    ),
                    tool_call=None,
                    tool_call_cancellation=None,
                )
                # Utilisateur coupe la parole avec "Il fait quelle heure"
                yield SimpleNamespace(
                    server_content=SimpleNamespace(
                        interrupted=True,
                        model_turn=None,
                        output_transcription=None,
                        input_transcription=None,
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
                        input_transcription=SimpleNamespace(text="Il fait quelle heure"),
                        turn_complete=False,
                    ),
                    tool_call=None,
                    tool_call_cancellation=None,
                )
                yield SimpleNamespace(
                    server_content=SimpleNamespace(
                        interrupted=False,
                        model_turn=None,
                        output_transcription=SimpleNamespace(text="Il est 5h50."),
                        input_transcription=None,
                        turn_complete=True,
                    ),
                    tool_call=None,
                    tool_call_cancellation=None,
                )
                raise asyncio.CancelledError

        host.session = Session()
        with pytest.raises(asyncio.CancelledError):
            await SessionManager._receive_audio(host)

        assert stop_calls  # la lecture restante a été coupée dès la transcription
        assert remembered == [("Il fait quelle heure", "Il est 5h50.")]

    asyncio.run(scenario())


def test_audio_router_output_device_et_detection_casque(monkeypatch):
    fake_sd = SimpleNamespace(
        query_devices=lambda: [
            {"name": "default", "max_input_channels": 128, "max_output_channels": 128},
            {"name": "pulse", "max_input_channels": 32, "max_output_channels": 32},
        ]
    )
    assert audio_router.portaudio_output_device(fake_sd) == "pulse"

    monkeypatch.setattr(audio_router, "default_sink_name", lambda: "bluez_output.CETW572")
    monkeypatch.setattr(
        audio_router,
        "_pactl_json",
        lambda *_a, **_k: [
            {
                "name": "bluez_output.CETW572",
                "description": "CETW572 Earbuds",
                "active_port": "headset-output",
                "properties": {"device.bus": "bluetooth", "device.form_factor": "headset"},
            }
        ],
    )
    assert audio_router.is_headphones_output() is True

    monkeypatch.setattr(audio_router, "default_sink_name", lambda: "alsa_output.pci.analog-stereo")
    monkeypatch.setattr(
        audio_router,
        "_pactl_json",
        lambda *_a, **_k: [
            {
                "name": "alsa_output.pci.analog-stereo",
                "description": "Audio interne Stéréo analogique",
                "active_port": "analog-output-speaker",
                "properties": {"device.bus": "pci", "device.form_factor": "internal"},
            }
        ],
    )
    assert audio_router.is_headphones_output() is False
