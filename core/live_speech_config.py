"""Configuration de transcription de la session Gemini Live.

La langue ne change que sur ordre explicite de l'utilisateur. La détection
automatique reste évitée : un son ambigu ne doit jamais déplacer la langue de
conversation.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from core.live_model_policy import TRANSCRIBE_MODEL

DEFAULT_LIVE_VOICE = "Charon"

# Contrat de migration vocal. Ces valeurs sont lues depuis api_keys.json mais
# restent ici afin que le comportement sûr soit testable sans démarrer Qt.
DEFAULT_LIVE_CAPTIONS_PROVIDER = "gemini_live"
DEFAULT_SENSITIVE_COMMAND_TRANSCRIBE_MODEL = TRANSCRIBE_MODEL

DEFAULT_VOICE_INTERRUPT_MODE = "full_duplex"
VOICE_INTERRUPT_MODES: tuple[tuple[str, str], ...] = (
    ("full_duplex", "Naturelle (full-duplex Gemini Live — recommandé)"),
    ("keywords", "Mots-clés locaux (« Ano stop », « écoute »)"),
    ("manual", "Manuel (bouton Arrêter / Échap uniquement)"),
)
_VOICE_INTERRUPT_MODE_KEYS = {key for key, _ in VOICE_INTERRUPT_MODES}


def normalise_voice_interrupt_mode(value: str | None) -> str:
    """Normalise le mode d'interruption vocale vers une valeur canonique."""
    cleaned = str(value or "").strip().casefold()
    if cleaned in _VOICE_INTERRUPT_MODE_KEYS:
        return cleaned
    return DEFAULT_VOICE_INTERRUPT_MODE


def voice_interrupt_mode(config: dict | None = None) -> str:
    """Détermine le mode d'interruption actif depuis la configuration.

    Compatibilité ascendante : si seule l'ancienne clé
    ``voice_barge_in_enabled: false`` est présente, on respecte le mode
    ``manual``. Sinon le mode ``full_duplex`` (style Gemini Live) s'applique.
    """
    cfg = config or {}
    if "voice_interrupt_mode" in cfg and cfg.get("voice_interrupt_mode") is not None:
        return normalise_voice_interrupt_mode(cfg.get("voice_interrupt_mode"))
    if "voice_barge_in_enabled" in cfg and not bool(cfg.get("voice_barge_in_enabled")):
        return "manual"
    return DEFAULT_VOICE_INTERRUPT_MODE


def build_realtime_input_config(
    config: dict | None = None,
    *,
    full_duplex_active: bool = False,
    headphones: bool = False,
    types_module: Any = None,
) -> Any:
    """Construit ``RealtimeInputConfig`` pour Gemini Live.

    * En **full-duplex** (PipeWire WebRTC AEC3 ou casque) :
      ``START_OF_ACTIVITY_INTERRUPTS`` laisse Gemini Live interrompre
      instantanément sa génération dès que l'utilisateur reprend la parole,
      exactement comme Gemini Live / Antigravity Live. Sur haut-parleurs, la
      sensibilité de démarrage est réglée sur ``LOW`` pour ignorer tout résidu
      d'écho ; sur casque, ``HIGH`` maximise la réactivité.
    * En **half-duplex / manuel** : ``NO_INTERRUPTION`` protège contre toute
      auto-interruption accidentelle.
    """
    if types_module is None:
        from google.genai import types as types_module

    silence_ms = live_end_silence_ms(config)
    aad_kwargs: dict[str, Any] = {}
    if silence_ms is not None:
        aad_kwargs["silence_duration_ms"] = silence_ms

    if full_duplex_active:
        start_enum = getattr(types_module, "StartSensitivity", None)
        if start_enum is not None:
            # Sensibilité haute même sur haut-parleurs (WebRTC AEC3 supprime
            # l'écho en amont) : avec LOW, le VAD serveur attendait ~500-700 ms
            # et tronquait le début de la phrase d'interruption.
            aad_kwargs["start_of_speech_sensitivity"] = start_enum.START_SENSITIVITY_HIGH
        end_enum = getattr(types_module, "EndSensitivity", None)
        if end_enum is not None:
            # Sensibilité de fin modérée (LOW) : évite de couper une phrase
            # naturelle en plein milieu lors d'une courte hésitation.
            aad_kwargs["end_of_speech_sensitivity"] = end_enum.END_SENSITIVITY_LOW
        # 450 ms de pré-tampon côté serveur : conserve toujours la toute
        # première syllabe même quand l'utilisateur coupe en plein mot.
        aad_kwargs["prefix_padding_ms"] = 450
        handling = types_module.ActivityHandling.START_OF_ACTIVITY_INTERRUPTS
    else:
        end_enum = getattr(types_module, "EndSensitivity", None)
        if end_enum is not None:
            aad_kwargs["end_of_speech_sensitivity"] = end_enum.END_SENSITIVITY_LOW
        aad_kwargs["prefix_padding_ms"] = 400
        handling = types_module.ActivityHandling.NO_INTERRUPTION

    return types_module.RealtimeInputConfig(
        automatic_activity_detection=types_module.AutomaticActivityDetection(**aad_kwargs),
        activity_handling=handling,
    )


def live_captions_provider(config: dict | None = None) -> str:
    """Retourne le fournisseur de sous-titres, avec migration sûre.

    Les anciens fichiers ne contiennent pas cette clé : ils migrent donc vers
    Gemini Live et n'ouvrent plus de deuxième session Transcribe par défaut.
    ``gemini_transcribe`` est conservé comme opt-in de diagnostic seulement.
    """
    value = str((config or {}).get(
        "live_captions_provider", DEFAULT_LIVE_CAPTIONS_PROVIDER
    ) or "").strip().casefold()
    return "gemini_transcribe" if value == "gemini_transcribe" else DEFAULT_LIVE_CAPTIONS_PROVIDER


def full_duplex_aec_is_validated(config: dict | None = None) -> bool:
    """True uniquement après les trois opt-ins explicites nécessaires.

    La présence de Speex/PipeWire n'est jamais une validation acoustique : sur
    haut-parleurs, l'émission reste half-duplex tant que l'utilisateur n'a pas
    validé la chaîne capture micro + sortie réellement jouée.
    """
    cfg = config or {}
    return all(bool(cfg.get(key, False)) for key in (
        "voice_barge_in_enabled",
        "full_duplex_aec_enabled",
        "full_duplex_aec_validated",
    ))

# Noms acceptés par ``speech_config.voice_config.prebuilt_voice_config``.
# Le qualificatif sert uniquement à l'interface ; seul le nom canonique est
# envoyé à Gemini.
LIVE_VOICE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("Achird", "amicale"),
    ("Sulafat", "chaleureuse"),
    ("Gacrux", "mature"),
    ("Kore", "ferme"),
    ("Charon", "informative"),
    ("Iapetus", "claire"),
    ("Erinome", "claire"),
    ("Aoede", "légère"),
    ("Vindemiatrix", "douce"),
    ("Achernar", "feutrée"),
    ("Algieba", "fluide"),
    ("Despina", "fluide"),
    ("Schedar", "équilibrée"),
    ("Sadaltager", "savante"),
    ("Rasalgethi", "informative"),
    ("Puck", "enjouée"),
    ("Laomedeia", "dynamique"),
    ("Sadachbia", "vive"),
    ("Fenrir", "enthousiaste"),
    ("Zephyr", "lumineuse"),
    ("Autonoe", "lumineuse"),
    ("Leda", "jeune"),
    ("Callirrhoe", "décontractée"),
    ("Umbriel", "décontractée"),
    ("Zubenelgenubi", "informelle"),
    ("Enceladus", "soufflée"),
    ("Algenib", "grave"),
    ("Alnilam", "ferme"),
    ("Orus", "ferme"),
    ("Pulcherrima", "directe"),
)


def normalise_live_voice(value: str | None) -> str:
    """Return a canonical supported Live voice, or the safe default."""
    requested = str(value or "").strip().casefold()
    for name, _description in LIVE_VOICE_OPTIONS:
        if requested == name.casefold():
            return name
    return DEFAULT_LIVE_VOICE


FRENCH_TECH_PHRASES = [
    "ANO-GPT",
    "Jarvis",
    "Firefox",
    "Google Chrome",
    "YouTube",
    "Visual Studio Code",
    "VS Code",
    "Terminal",
    "Kitty",
    "Nautilus",
    "Antigravity",
    "Caelestia",
    "Python",
    "Flutter",
    "Git",
    "GitHub",
    "Docker",
    "Discord",
    "Telegram",
    "Spotify",
    "VLC",
    "mpv",
    "TikTok",
    "Instagram",
    "WhatsApp",
    "Bluetooth",
    "Wi-Fi",
    "Ollama",
    "scrcpy",
    "pacman",
    "Hyprland",
    "EndeavourOS",
    "Conakry",
]

# Les demandes de messagerie sont courantes et particulièrement pénibles à
# faire répéter quand un seul mot est mal décodé ("e-mail" → "elle est").
# Ce sont des indices acoustiques, jamais des règles de réécriture : Gemini
# conserve donc ce qui a réellement été dit autour de ces termes.
FRENCH_MAIL_PHRASES = [
    "e-mail",
    "courriel",
    "Gmail",
    "boîte de réception",
    "message reçu",
    "messages reçus",
    "expéditeur",
    "objet du message",
    "quel est l'e-mail que je viens de recevoir",
]


def normalise_language_code(value: str | None) -> str:
    """Retourne un code BCP-47 stable pour la reconnaissance audio."""
    from core.conversation_language import normalise_conversation_language
    return normalise_conversation_language(value).code


def _adaptation_phrases(extra_phrases: Iterable[str] = ()) -> list[str]:
    """Construit un lexique stable, dédupliqué et sûr pour Gemini Live."""
    phrases: list[str] = []
    seen: set[str] = set()
    for raw in (*FRENCH_TECH_PHRASES, *FRENCH_MAIL_PHRASES, *tuple(extra_phrases)):
        phrase = " ".join(str(raw or "").split()).strip()
        # Les noms sont des indices acoustiques, pas un second prompt. Borner
        # leur taille empêche une valeur de configuration corrompue d'alourdir
        # ou de biaiser toute la reconnaissance.
        if not phrase or len(phrase) > 80:
            continue
        key = phrase.casefold()
        if key in seen:
            continue
        seen.add(key)
        phrases.append(phrase)
    return phrases[:64]


def build_input_transcription_config(
    language: str | None = "fr",
    *,
    extra_phrases: Iterable[str] = (),
) -> Any:
    # google.genai est volontairement importé à la demande. Son module
    # ``types`` est très volumineux et retardait l'affichage de la fenêtre de
    # plusieurs secondes au simple import de main.py.
    from google.genai import types

    return types.AudioTranscriptionConfig(
        language_hints=types.LanguageHints(
            language_codes=[normalise_language_code(language)],
        ),
        adaptation_phrases=_adaptation_phrases(extra_phrases),
    )


# Un réglage explicite reste possible. Sans clé dans la configuration, laisser
# le VAD serveur décider comme dans Mark-LIV : forcer 700 ms change sa façon
# de délimiter les phrases et retarde les réponses.
DEFAULT_LIVE_END_SILENCE_MS = 700
MIN_LIVE_END_SILENCE_MS = 300
MAX_LIVE_END_SILENCE_MS = 2500


def live_end_silence_ms(config: dict | None = None) -> int | None:
    if "live_end_silence_ms" not in (config or {}):
        return None
    raw = (config or {}).get("live_end_silence_ms")
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        value = DEFAULT_LIVE_END_SILENCE_MS
    return max(MIN_LIVE_END_SILENCE_MS, min(MAX_LIVE_END_SILENCE_MS, value))


def build_output_transcription_config(language: str | None = "fr") -> Any:
    from google.genai import types

    return types.AudioTranscriptionConfig(
        language_hints=types.LanguageHints(
            language_codes=[normalise_language_code(language)],
        ),
    )
