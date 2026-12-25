"""Mémoire de travail conversationnelle et résolution de coréférences d'ANO-GPT.

Conserve en mémoire (sans I/O réseau ni latence) le fil concret des dernières
actions exécutées : dernière application ouverte/fermée, dernier média ou
vidéo lancée, dernière recherche, dernier fichier, dernier bureau Hyprland,
dernier contact et historique structuré des actions récentes.

Deux rôles complémentaires :
1. **Empêcher tout hors-sujet côté Gemini Live** : fournit un bloc compact
   ``[CONTEXTE DE TRAVAIL ACTIF]`` injecté à l'ouverture/reconnexion et après
   chaque action clé, ainsi que des indices lexicaux dynamiques pour le STT.
2. **Résoudre les coréférences dans les outils** : « ferme-le », « ferme-la »,
   « rouvre-le », « remets-le », « mets autre chose » retrouvent aussitôt la
   cible exacte sans obliger l'utilisateur à répéter le nom.
"""
from __future__ import annotations

import collections
import re
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Mapping


def _fold(text: str) -> str:
    value = unicodedata.normalize("NFKD", str(text or "").casefold())
    value = "".join(c for c in value if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", value).strip()


def _clean(value: Any, limit: int = 90) -> str:
    text = " ".join(str(value or "").replace("|", "/").split()).strip()
    return text[:limit]


# « ferme-le », « ferme-la », « quitte-le », « coupe-la », « ferme l'appli »
_CLOSE_PRONOUN_RE = re.compile(
    r"^\s*(?:(?:s[\'’]il te plait|stp|stp\.|ok|bon|et|maintenant|peux[- ]tu|tu peux)\s+)*"
    r"(?:ferme|fermer|quitte|quitter|coupe|couper|enleve|enlever|arrete|arreter|cloture)"
    r"(?:[\s\-]+(?:le|la|les|ca|cela|l[\'’]appli|l[\'’]application|le programme|"
    r"le logiciel|la fenetre|ce truc|celui[- ]la|celle[- ]la|celui[- ]ci|celle[- ]ci))"
    r"(?:\s+(?:stp|s[\'’]il te plait|maintenant|aussi|tout de suite|vite))*\s*[.!?]*\s*$",
    re.IGNORECASE,
)

# « rouvre-le », « remets-le », « relance-la », « ouvre-le à nouveau »
_REOPEN_PRONOUN_RE = re.compile(
    r"^\s*(?:(?:s[\'’]il te plait|stp|ok|bon|et|maintenant|peux[- ]tu|tu peux)\s+)*"
    r"(?:(?:rouvre|rouvrir|reouvre|reouvrir|relance|relancer|remets|remettre)"
    r"(?:[\s\-]+(?:le|la|les|ca|cela|l[\'’]appli|l[\'’]application|la fenetre|celui[- ]la|celle[- ]la))?"
    r"|(?:ouvre|ouvrir|lance|lancer|mets|mettre)[\s\-]+(?:le|la|ca|cela)"
    r"(?:\s+(?:encore|a nouveau|de nouveau|comme avant))?)"
    r"(?:\s+(?:stp|s[\'’]il te plait|maintenant|tout de suite|vite))*\s*[.!?]*\s*$",
    re.IGNORECASE,
)

# Demandes de suivi sans nom explicite qui dépendent du contexte immédiat
_FOLLOWUP_PRONOUN_RE = re.compile(
    r"\b(?:ferme|quitte|coupe|enleve|rouvre|reouvre|relance|remets|change|agrandis|reduis|deplace|mets)"
    r"[\s\-]+(?:le|la|les|ca|cela)\b"
    r"|\b(?:autre chose|quelque chose d[\'’]autre|le suivant|la suivante|le precedent|la precedente|"
    r"comme avant|le meme|la meme|l[\'’]autre)\b",
    re.IGNORECASE,
)


def is_close_pronoun_request(text: str) -> bool:
    """Vrai si la phrase demande de fermer sans nommer l'application (« ferme-le »)."""
    folded = _fold(text)
    if not folded:
        return False
    return bool(_CLOSE_PRONOUN_RE.match(folded))


def is_reopen_pronoun_request(text: str) -> bool:
    """Vrai si la phrase demande de rouvrir sans nommer l'application (« rouvre-le »)."""
    folded = _fold(text)
    if not folded:
        return False
    return bool(_REOPEN_PRONOUN_RE.match(folded))


def has_contextual_reference(text: str) -> bool:
    """Vrai si la phrase contient un pronom/déictique qui renvoie au contexte récent."""
    folded = _fold(text)
    return bool(folded and _FOLLOWUP_PRONOUN_RE.search(folded))


@dataclass
class ActionRecord:
    tool: str
    kind: str
    target: str
    summary: str
    timestamp: float = field(default_factory=time.monotonic)


class WorkingContext:
    """État de travail structuré et thread-safe de la session en cours."""

    _MAX_ACTIONS = 8
    _MAX_APPS = 6
    _DEFAULT_TTL_S = 1800.0  # 30 minutes

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.last_opened_app: str = ""
        self.last_opened_app_at: float = 0.0
        self.opened_apps: collections.deque[str] = collections.deque(maxlen=self._MAX_APPS)
        self.last_closed_app: str = ""
        self.last_closed_app_at: float = 0.0
        self.last_media: str = ""
        self.last_media_source: str = ""
        self.last_media_at: float = 0.0
        self.last_search: str = ""
        self.last_file: str = ""
        self.last_contact: str = ""
        self.last_workspace: str = ""
        self.last_entity_kind: str = ""
        self.last_entity_name: str = ""
        self.last_entity_at: float = 0.0
        self.actions: collections.deque[ActionRecord] = collections.deque(maxlen=self._MAX_ACTIONS)
        self._version: int = 0
        self._last_reported_version: int = 0

    def _touch_entity(self, kind: str, name: str, now: float) -> None:
        cleaned = _clean(name, 80)
        if not cleaned:
            return
        self.last_entity_kind = kind
        self.last_entity_name = cleaned
        self.last_entity_at = now

    def _push_action(self, tool: str, kind: str, target: str, summary: str, now: float) -> None:
        self.actions.append(
            ActionRecord(
                tool=tool,
                kind=kind,
                target=_clean(target, 80),
                summary=_clean(summary, 110),
                timestamp=now,
            )
        )
        self._version += 1

    def record_app_opened(self, app_name: str, *, workspace: str = "", summary: str = "") -> None:
        cleaned = _clean(app_name, 70)
        if not cleaned:
            return
        now = time.monotonic()
        with self._lock:
            self.last_opened_app = cleaned
            self.last_opened_app_at = now
            # Maintient la plus récente en fin de pile sans doublons
            existing = [a for a in self.opened_apps if a.casefold() != cleaned.casefold()]
            self.opened_apps.clear()
            self.opened_apps.extend(existing[-(self._MAX_APPS - 1):])
            self.opened_apps.append(cleaned)
            if workspace:
                self.last_workspace = _clean(workspace, 30)
            self._touch_entity("application", cleaned, now)
            note = summary or f"Application ouverte : {cleaned}"
            if workspace and workspace not in note:
                note += f" (bureau {workspace})"
            self._push_action("open_app", "application", cleaned, note, now)

    def record_app_closed(self, app_name: str, *, summary: str = "") -> None:
        cleaned = _clean(app_name, 70)
        if not cleaned:
            return
        now = time.monotonic()
        with self._lock:
            self.last_closed_app = cleaned
            self.last_closed_app_at = now
            remaining = [a for a in self.opened_apps if a.casefold() != cleaned.casefold()]
            self.opened_apps.clear()
            self.opened_apps.extend(remaining)
            if self.last_opened_app.casefold() == cleaned.casefold():
                self.last_opened_app = remaining[-1] if remaining else ""
                self.last_opened_app_at = now if self.last_opened_app else 0.0
            self._touch_entity("application_fermee", cleaned, now)
            self._push_action(
                "close_app",
                "application_fermee",
                cleaned,
                summary or f"Application fermée : {cleaned}",
                now,
            )

    def record_media(self, label: str, *, source: str = "", action: str = "play") -> None:
        cleaned = _clean(label, 90)
        src = _clean(source, 30)
        now = time.monotonic()
        with self._lock:
            if cleaned:
                self.last_media = cleaned
                self.last_media_at = now
            if src:
                self.last_media_source = src
            target = cleaned or self.last_media or src
            if target:
                self._touch_entity("media", target, now)
                verb = {
                    "play": "Média lancé",
                    "pause": "Média en pause",
                    "stop": "Média arrêté",
                    "next": "Piste suivante",
                    "previous": "Piste précédente",
                }.get(action, f"Média ({action})")
                desc = f"{verb} : {target}" + (f" ({src})" if src and src.casefold() not in target.casefold() else "")
                self._push_action(src or "media", "media", target, desc, now)

    def record_tool_action(
        self,
        tool_name: str,
        args: Mapping[str, Any] | None = None,
        result: Any = None,
    ) -> None:
        """Extrait automatiquement les entités manipulées après tout appel d'outil."""
        name = str(tool_name or "").strip()
        params = dict(args or {}) if isinstance(args, Mapping) else {}
        res_text = ""
        if isinstance(result, Mapping):
            if result.get("ok") is False:
                return
            res_text = str(result.get("result") or result.get("message") or "")
        else:
            res_text = str(result or "")

        res_low = _fold(res_text)
        # Ne pas enregistrer comme succès un refus / échec / confirmation en attente.
        if any(
            marker in res_low
            for marker in (
                "confirmation_humaine_en_attente",
                "action non executee",
                "aucune application",
                "introuvable",
                "impossible de",
                "erreur",
                "annulee par interruption",
            )
        ):
            return

        now = time.monotonic()

        if name == "open_app":
            app = _clean(
                params.get("app_name")
                or params.get("application")
                or params.get("target")
                or params.get("description")
                or "",
                70,
            )
            ws = _clean(params.get("workspace") or "", 20)
            if app and not is_reopen_pronoun_request(app):
                self.record_app_opened(app, workspace=ws)
            return

        if name == "close_app":
            app = _clean(
                params.get("app_name")
                or params.get("application")
                or "",
                70,
            )
            if not app and res_text:
                # Extrait le nom depuis « Chrome fermé. » ou « kitty que je venais d'ouvrir est fermé »
                m = re.match(r"^['\"«]?([^'\"»\n]{2,50}?)['\"»]?\s+(?:que je venais|ferm[ée]|compl[èe]tement ferm[ée])", res_text.strip(), re.I)
                if m:
                    app = _clean(m.group(1), 60)
            if app:
                self.record_app_closed(app)
            return

        if name in {"music_control", "youtube_video", "download_music"}:
            query = _clean(
                params.get("query")
                or params.get("song")
                or params.get("title")
                or params.get("track")
                or params.get("artist")
                or params.get("url")
                or "",
                90,
            )
            action = str(params.get("action") or "play").strip().casefold()
            source = "YouTube" if name == "youtube_video" else "musique"
            if name == "youtube_video":
                # YouTube ouvre généralement Chrome : le retenir aussi comme app récente
                self.record_media(query or "vidéo YouTube", source="YouTube", action=action)
                with self._lock:
                    if not self.last_opened_app:
                        self.last_opened_app = "Chrome"
                        self.last_opened_app_at = now
                return
            self.record_media(query, source=source, action=action)
            return

        if name == "browser_control":
            target = _clean(
                params.get("url")
                or params.get("query")
                or params.get("site")
                or params.get("action")
                or "Chrome",
                90,
            )
            with self._lock:
                self.last_search = target
                self._touch_entity("navigateur", target, now)
                self._push_action(name, "navigateur", target, f"Navigateur : {target}", now)
            return

        if name in {"web_search", "image_search", "find_nearby", "show_map", "navigate"}:
            query = _clean(
                params.get("query")
                or params.get("destination")
                or params.get("place")
                or params.get("location")
                or "",
                90,
            )
            if query:
                with self._lock:
                    self.last_search = query
                    self._touch_entity("recherche", query, now)
                    self._push_action(name, "recherche", query, f"Recherche/lieu : {query}", now)
            return

        if name == "file_controller":
            target = _clean(params.get("name") or params.get("path") or "", 90)
            if target:
                with self._lock:
                    self.last_file = target
                    self._touch_entity("fichier", target, now)
                    self._push_action(name, "fichier", target, f"Fichier : {target}", now)
            return

        if name == "hypr_orchestrator":
            ws = _clean(params.get("workspace") or params.get("target") or "", 40)
            app = _clean(params.get("app_name") or params.get("window") or "", 60)
            if ws or app:
                with self._lock:
                    if ws:
                        self.last_workspace = ws
                    label = app or f"bureau {ws}"
                    self._touch_entity("fenetre", label, now)
                    self._push_action(name, "fenetre", label, f"Hyprland : {label}", now)
            return

        if name in {"email_control", "send_message", "phone_call", "phone_sms", "whatsapp_control"}:
            contact = _clean(
                params.get("recipient")
                or params.get("contact")
                or params.get("to")
                or params.get("name")
                or params.get("query")
                or "",
                70,
            )
            if contact:
                with self._lock:
                    self.last_contact = contact
                    self._touch_entity("contact", contact, now)
                    self._push_action(name, "contact", contact, f"Communication ({name}) : {contact}", now)
            return

        if name in {"camera_control", "close_camera"}:
            with self._lock:
                state = "fermée" if name == "close_camera" else "utilisée"
                self._touch_entity("camera", "caméra", now)
                self._push_action(name, "camera", "caméra", f"Caméra {state}", now)

    def resolve_close_target(self, max_age_s: float = _DEFAULT_TTL_S) -> str:
        """Retourne le nom de la dernière app/cible probable à fermer sur « ferme-le »."""
        now = time.monotonic()
        with self._lock:
            if self.last_opened_app and (now - self.last_opened_app_at) <= max_age_s:
                return self.last_opened_app
            if self.opened_apps:
                return self.opened_apps[-1]
            if (
                self.last_entity_kind == "media"
                and self.last_media_source.casefold() == "youtube"
                and (now - self.last_media_at) <= max_age_s
            ):
                return "Chrome"
        return ""

    def resolve_reopen_target(self, max_age_s: float = _DEFAULT_TTL_S) -> str:
        """Retourne le nom de l'app à rouvrir sur « rouvre-le » / « remets-le »."""
        now = time.monotonic()
        with self._lock:
            if self.last_closed_app and (now - self.last_closed_app_at) <= max_age_s:
                return self.last_closed_app
            if self.last_opened_app and (now - self.last_opened_app_at) <= max_age_s:
                return self.last_opened_app
        return ""

    def vocabulary_hints(self, limit: int = 16) -> list[str]:
        """Noms d'applications et entités récentes pour l'adaptation acoustique STT."""
        hints: list[str] = []
        seen: set[str] = set()

        def _add(item: str) -> None:
            cleaned = _clean(item, 50)
            if not cleaned or len(cleaned) < 2:
                return
            key = cleaned.casefold()
            if key in seen:
                return
            seen.add(key)
            hints.append(cleaned)

        with self._lock:
            for app in reversed(self.opened_apps):
                _add(app)
            _add(self.last_opened_app)
            _add(self.last_closed_app)
            _add(self.last_contact)
            _add(self.last_media)
            _add(self.last_file)
        return hints[:limit]

    def format_for_prompt(self, *, max_actions: int = 5) -> str:
        """Résumé concis du contexte de travail pour le prompt système / reconnexion."""
        with self._lock:
            facts: list[str] = []
            if self.last_opened_app:
                facts.append(f"Dernière app ouverte : {self.last_opened_app}")
            if len(self.opened_apps) > 1:
                others = ", ".join(list(self.opened_apps)[-4:])
                facts.append(f"Apps récentes : {others}")
            if self.last_closed_app:
                facts.append(f"Dernière app fermée : {self.last_closed_app}")
            if self.last_media:
                src = f" via {self.last_media_source}" if self.last_media_source else ""
                facts.append(f"Dernier média : {self.last_media}{src}")
            if self.last_search:
                facts.append(f"Dernière recherche/page : {self.last_search}")
            if self.last_file:
                facts.append(f"Dernier fichier : {self.last_file}")
            if self.last_contact:
                facts.append(f"Dernier contact : {self.last_contact}")
            if self.last_workspace:
                facts.append(f"Dernier bureau : {self.last_workspace}")

            recent = [rec.summary for rec in list(self.actions)[-max_actions:] if rec.summary]

        if not facts and not recent:
            return ""

        lines = ["[CONTEXTE DE TRAVAIL ACTIF — pour résoudre « le / la / ça / autre chose »]"]
        if facts:
            lines.append(" | ".join(facts))
        if recent:
            lines.append("Actions récentes : " + " → ".join(recent))
        return "\n".join(lines)

    def consume_delta_note(self) -> str:
        """Retourne une courte note d'état si le contexte a changé depuis le dernier envoi."""
        with self._lock:
            if self._version == self._last_reported_version:
                return ""
            self._last_reported_version = self._version
            items: list[str] = []
            if self.last_opened_app:
                items.append(f"dernière_app_ouverte={self.last_opened_app}")
            if self.last_closed_app:
                items.append(f"dernière_app_fermée={self.last_closed_app}")
            if self.last_media:
                items.append(f"dernier_média={self.last_media}")
            if self.last_entity_name:
                items.append(f"cible_active={self.last_entity_name}")
            if not items:
                return ""
            return " | ".join(items)
