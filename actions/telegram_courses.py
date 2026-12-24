"""Recherche intelligente de cours dans les canaux et groupes Telegram.

S'appuie sur la session Telethon existante de l'utilisateur (lecture seule),
son export de canaux (`mes_canaux_telegram.json`) pour préfiltrer rapidement
les 270+ sources sans saturer Telegram, un cache SQLite FTS5 local, et une
vérification web optionnelle via ``actions.web_search`` pour justifier quel
cours est le meilleur.

Aucun identifiant API n'est stocké dans le code : passer par les variables
d'environnement ``TG_API_ID`` / ``TG_API_HASH`` ou les clés locales
``telegram_api_id`` / ``telegram_api_hash`` de ``config/api_keys.json``
(hors Git).
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import math
import os
import re
import sqlite3
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from core import action_kit as kit
from core.live_model_policy import FAST_MODEL

_ROOT = Path(__file__).resolve().parents[1]
_API_KEYS_PATH = _ROOT / "config" / "api_keys.json"
_DB_PATH = _ROOT / "memory" / "telegram_courses.db"

_DEFAULT_SCRIPTS_DIR = (
    Path.home() / "Documents" / "MES_PROJETS" / "MES_SCRIPTS" / "PYTHON_SCRIPTS"
)
_DEFAULT_SESSION_PATH = _DEFAULT_SCRIPTS_DIR / "ma_session.session"
_DEFAULT_CHANNELS_JSON = _DEFAULT_SCRIPTS_DIR / "mes_canaux_telegram.json"

_CACHE_TTL_S = 600.0
_MAX_CHANNELS_DEFAULT = 10
_PER_CHANNEL_LIMIT = 15
_GLOBAL_SEARCH_LIMIT = 20
_MAX_FLOOD_WAIT_SKIP_S = 15
_SEARCH_TIME_BUDGET_S = 28.0
_WEB_BUDGET_S = 12.0

_STOPWORDS = frozenset({
    # Français
    "a", "au", "aux", "avec", "ce", "ces", "cette", "cours", "d", "dans", "de",
    "des", "du", "en", "est", "et", "formation", "formations", "groupe", "groupes",
    "il", "je", "l", "la", "le", "les", "leur", "ma", "me", "meilleur", "meilleure",
    "meilleures", "meilleurs", "mes", "moi", "mon", "nos", "notre", "ou", "par",
    "pas", "plus", "pour", "qu", "que", "quel", "quelle", "quels", "qui", "recherche",
    "cherche", "chercher", "trouve", "trouver", "sur", "ta", "te", "telegram", "tg",
    "tes", "ton", "tout", "tous", "toutes", "tuto", "tutoriel", "un", "une", "vos",
    "votre", "canal", "canaux", "channel", "channels", "dis", "donne", "regarde",
    "voir", "veut", "veux", "peux", "stp", "svp",
    # Anglais
    "and", "best", "course", "courses", "for", "from", "guide", "how", "in", "into",
    "learn", "learning", "of", "on", "the", "to", "training", "tutorial", "with",
})

_COURSE_HINTS = (
    "course", "cours", "training", "formation", "tutorial", "tutoriel", "udemy",
    "coursera", "bootcamp", "academy", "cert", "certification", "oscp", "ejpt",
    "masterclass", "playlist", "pdf", "book", "ebook", "labs", "roadmap", "full",
    "complete", "complet", "module", "chapter", "lesson", "lecon", "apprendre",
)

# Sous-ensemble strict pour le préfiltrage des canaux : évite de remonter des
# séries TV ou groupes génériques qui contiennent « en cours », « complet » ou « full ».
_CHANNEL_COURSE_HINTS_RE = re.compile(
    r"\b(?:course|courses|cours|training|formation|formations|tutorial|tutoriel|"
    r"udemy|coursera|bootcamp|academy|certification|oscp|ejpt|masterclass|"
    r"linkedin learning|pentest\w*|cyber\w*|hack\w*|security|infosec|ethical|"
    r"programming|python|coding|devops|linux|developer|network(?:ing)?|ccna|"
    r"tryhackme|hackthebox)\b"
)

_URL_RE = re.compile(r"https?://[^\s)>\]\"']+", re.IGNORECASE)
_GOOD_LINK_HINTS = (
    "udemy.com", "coursera.org", "youtube.com", "youtu.be", "github.com",
    "mega.nz", "drive.google.com", "mediafire.com", "tryhackme.com",
    "hackthebox.com", "academy.", "edx.org", "freecodecamp.org", "openclassrooms",
    "portswigger.net", "offsec.com", "ine.com", "pluralsight.com",
)


@dataclass(frozen=True)
class TelegramConfig:
    api_id: int
    api_hash: str
    session_path: Path
    channels_json: Path
    db_path: Path = _DB_PATH

    @property
    def has_credentials(self) -> bool:
        return self.api_id > 0 and bool(self.api_hash)

    @property
    def has_session(self) -> bool:
        return self.session_path.is_file()

    @property
    def has_channels_json(self) -> bool:
        return self.channels_json.is_file()


def _fold(text: str) -> str:
    lowered = unicodedata.normalize("NFKD", str(text or "").casefold())
    return "".join(c for c in lowered if not unicodedata.combining(c))


def _extract_keywords(query: str) -> list[str]:
    folded = _fold(query)
    raw_tokens = re.findall(r"[a-z0-9][a-z0-9+#.\-]*", folded)
    seen: set[str] = set()
    tokens: list[str] = []
    for tok in raw_tokens:
        clean = tok.strip(".-")
        if len(clean) < 2 or clean in _STOPWORDS or clean in seen:
            continue
        seen.add(clean)
        tokens.append(clean)
    return tokens


def _load_local_api_keys(path: Path = _API_KEYS_PATH) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def load_config(
    *,
    api_keys_path: Path = _API_KEYS_PATH,
    db_path: Path = _DB_PATH,
) -> TelegramConfig:
    keys = _load_local_api_keys(api_keys_path)

    raw_id = os.environ.get("TG_API_ID") or keys.get("telegram_api_id") or 0
    try:
        api_id = int(str(raw_id).strip() or "0")
    except (TypeError, ValueError):
        api_id = 0

    api_hash = str(
        os.environ.get("TG_API_HASH") or keys.get("telegram_api_hash") or ""
    ).strip()

    raw_session = (
        os.environ.get("TG_SESSION_PATH")
        or keys.get("telegram_session_path")
        or str(_DEFAULT_SESSION_PATH)
    )
    raw_channels = (
        os.environ.get("TG_CHANNELS_JSON")
        or keys.get("telegram_channels_json")
        or str(_DEFAULT_CHANNELS_JSON)
    )

    return TelegramConfig(
        api_id=api_id,
        api_hash=api_hash,
        session_path=Path(raw_session).expanduser(),
        channels_json=Path(raw_channels).expanduser(),
        db_path=db_path,
    )


def has_telethon() -> bool:
    return importlib.util.find_spec("telethon") is not None


def load_channels_from_json(path: Path) -> list[dict[str, Any]]:
    """Charge la liste des canaux sans conserver les images base64 (RAM)."""
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(raw, list):
        return []
    cleaned: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        eid = str(item.get("entity_id") or "").strip()
        if not eid:
            continue
        cleaned.append({
            "entity_id": eid,
            "name": str(item.get("name") or "").strip(),
            "username": str(item.get("username") or "").strip().lstrip("@"),
            "link": str(item.get("link") or "").strip(),
            "invite_link": str(item.get("invite_link") or "").strip(),
            "description": str(item.get("description") or "").strip(),
            "privacy": str(item.get("privacy") or "").strip(),
            "type_original": str(item.get("type_original") or "").strip(),
            "members": int(item.get("members") or 0),
            "last_msg_text": str(item.get("last_msg_text") or "").strip(),
            "last_msg_date": str(item.get("last_msg_date") or "").strip(),
            "last_msg_ts": int(item.get("last_msg_ts") or 0),
        })
    return cleaned


def _build_message_link(channel: Mapping[str, Any], msg_id: int) -> str:
    username = str(channel.get("username") or "").strip().lstrip("@")
    if username:
        return f"https://t.me/{username}/{msg_id}"
    eid = re.sub(r"^-100", "", str(channel.get("entity_id") or "").strip())
    if eid.isdigit():
        return f"https://t.me/c/{eid}/{msg_id}"
    return str(channel.get("link") or channel.get("invite_link") or "")


def rank_relevant_channels(
    channels: Iterable[Mapping[str, Any]],
    query: str,
    *,
    limit: int = _MAX_CHANNELS_DEFAULT,
) -> list[dict[str, Any]]:
    """Préfiltre et trie les canaux les plus pertinents pour une requête."""
    keywords = _extract_keywords(query)
    if not keywords:
        return []
    scored: list[tuple[float, dict[str, Any]]] = []
    for ch in channels:
        name_f = _fold(ch.get("name", ""))
        user_f = _fold(ch.get("username", ""))
        desc_f = _fold(ch.get("description", ""))
        last_f = _fold(ch.get("last_msg_text", ""))

        score = 0.0
        matched = 0
        for kw in keywords:
            hit = False
            if kw in name_f:
                score += 6.0
                hit = True
            if kw in user_f:
                score += 4.0
                hit = True
            if kw in desc_f:
                score += 3.0
                hit = True
            if kw in last_f:
                score += 2.0
                hit = True
            if hit:
                matched += 1

        is_course_channel = bool(_CHANNEL_COURSE_HINTS_RE.search(
            re.sub(r"\ben\s+cours\b", " ", f"{name_f} {desc_f}")
        ))
        if matched == 0:
            # Certains canaux généralistes (cyber, programming, courses) méritent
            # un passage même sans le mot exact dans leur titre.
            if is_course_channel and max(0, int(ch.get("members") or 0)) >= 5000:
                score += 0.5
            else:
                continue

        if is_course_channel:
            score += 2.0

        members = max(0, int(ch.get("members") or 0))
        if members > 0:
            score += min(3.0, math.log10(members + 1) * 0.6)

        if matched == len(keywords):
            score += 2.5

        entry = dict(ch)
        entry["_relevance"] = round(score, 2)
        scored.append((score, entry))

    scored.sort(key=lambda pair: (pair[0], pair[1].get("members", 0)), reverse=True)
    return [item for _, item in scored[:limit]]


def score_message(
    msg: Mapping[str, Any],
    channel: Mapping[str, Any],
    keywords: list[str],
) -> float:
    """Évalue un message candidat (pertinence, richesse pédagogique, fraîcheur)."""
    text = str(msg.get("text") or "")
    media_name = str(msg.get("media_name") or "")
    combined_f = _fold(f"{text} {media_name}")
    if not combined_f.strip():
        return 0.0

    score = 0.0
    matched = 0
    for kw in keywords:
        if kw in combined_f:
            matched += 1
            score += 5.0
            if kw in _fold(media_name):
                score += 2.0
    if keywords and matched == 0:
        return 0.0
    if keywords and matched == len(keywords):
        score += 4.0

    if media_name:
        score += 2.5
        if re.search(r"\.(pdf|zip|rar|7z|mp4|mkv|epub)$", media_name, re.IGNORECASE):
            score += 1.5

    urls = _URL_RE.findall(text)
    if urls:
        score += 1.0
        if any(hint in u.lower() for u in urls for hint in _GOOD_LINK_HINTS):
            score += 3.0

    hint_hits = sum(1 for h in _COURSE_HINTS if h in combined_f)
    score += min(4.0, hint_hits * 0.8)

    if len(text) >= 120:
        score += 1.5
    elif len(text) < 25 and not media_name:
        score -= 1.0

    members = max(0, int(channel.get("members") or 0))
    if members > 0:
        score += min(2.0, math.log10(members + 1) * 0.35)

    date_ts = int(msg.get("date_ts") or 0)
    if date_ts > 0:
        age_days = max(0.0, (time.time() - date_ts) / 86400.0)
        if age_days <= 180:
            score += 2.0
        elif age_days <= 540:
            score += 1.0

    return round(score, 2)


def _normalize_title_key(text: str, media_name: str = "") -> str:
    seed = media_name or (text.splitlines()[0] if text else "")
    seed = _fold(seed)[:90]
    seed = re.sub(r"[^a-z0-9]+", " ", seed).strip()
    return seed or hashlib.md5(_fold(text).encode()).hexdigest()[:12]


def group_course_candidates(
    hits: Iterable[Mapping[str, Any]],
    *,
    limit: int = 6,
) -> list[dict[str, Any]]:
    """Déduplique les résultats proches et renvoie le top N classé."""
    best_by_key: dict[str, dict[str, Any]] = {}
    for hit in hits:
        key = _normalize_title_key(
            str(hit.get("text") or ""),
            str(hit.get("media_name") or ""),
        )
        prev = best_by_key.get(key)
        if prev is None or float(hit.get("score") or 0) > float(prev.get("score") or 0):
            best_by_key[key] = dict(hit)
    ranked = sorted(
        best_by_key.values(),
        key=lambda item: (float(item.get("score") or 0), int(item.get("date_ts") or 0)),
        reverse=True,
    )
    return ranked[:limit]


# ── Index local SQLite (FTS5 + cache de requêtes) ────────────────────────────


def _open_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS channels (
            entity_id TEXT PRIMARY KEY,
            name TEXT,
            username TEXT,
            link TEXT,
            invite_link TEXT,
            description TEXT,
            privacy TEXT,
            type_original TEXT,
            members INTEGER DEFAULT 0,
            last_msg_text TEXT,
            last_msg_date TEXT,
            last_msg_ts INTEGER DEFAULT 0,
            updated_at REAL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS messages (
            channel_id TEXT NOT NULL,
            msg_id INTEGER NOT NULL,
            date_ts INTEGER DEFAULT 0,
            text TEXT,
            media_name TEXT,
            link TEXT,
            folded TEXT,
            indexed_at REAL DEFAULT 0,
            PRIMARY KEY (channel_id, msg_id)
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
            channel_id UNINDEXED,
            msg_id UNINDEXED,
            folded,
            media_name
        );
        CREATE TABLE IF NOT EXISTS search_cache (
            query_key TEXT PRIMARY KEY,
            payload_json TEXT NOT NULL,
            created_at REAL NOT NULL
        );
    """)
    return conn


def _upsert_channels(conn: sqlite3.Connection, channels: Iterable[Mapping[str, Any]]) -> int:
    now = time.time()
    count = 0
    for ch in channels:
        eid = str(ch.get("entity_id") or "").strip()
        if not eid:
            continue
        conn.execute(
            """INSERT INTO channels(
                   entity_id, name, username, link, invite_link, description,
                   privacy, type_original, members, last_msg_text,
                   last_msg_date, last_msg_ts, updated_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(entity_id) DO UPDATE SET
                   name=excluded.name,
                   username=excluded.username,
                   link=excluded.link,
                   invite_link=excluded.invite_link,
                   description=excluded.description,
                   privacy=excluded.privacy,
                   type_original=excluded.type_original,
                   members=excluded.members,
                   last_msg_text=excluded.last_msg_text,
                   last_msg_date=excluded.last_msg_date,
                   last_msg_ts=excluded.last_msg_ts,
                   updated_at=excluded.updated_at""",
            (
                eid,
                str(ch.get("name") or ""),
                str(ch.get("username") or ""),
                str(ch.get("link") or ""),
                str(ch.get("invite_link") or ""),
                str(ch.get("description") or ""),
                str(ch.get("privacy") or ""),
                str(ch.get("type_original") or ""),
                int(ch.get("members") or 0),
                str(ch.get("last_msg_text") or ""),
                str(ch.get("last_msg_date") or ""),
                int(ch.get("last_msg_ts") or 0),
                now,
            ),
        )
        count += 1
    conn.commit()
    return count


def _upsert_messages(conn: sqlite3.Connection, rows: Iterable[Mapping[str, Any]]) -> int:
    now = time.time()
    count = 0
    for row in rows:
        cid = str(row.get("channel_id") or "").strip()
        mid = int(row.get("msg_id") or 0)
        if not cid or mid <= 0:
            continue
        text = str(row.get("text") or "")
        media_name = str(row.get("media_name") or "")
        folded = _fold(f"{text} {media_name}")
        conn.execute(
            """INSERT INTO messages(
                   channel_id, msg_id, date_ts, text, media_name, link, folded, indexed_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(channel_id, msg_id) DO UPDATE SET
                   date_ts=excluded.date_ts,
                   text=excluded.text,
                   media_name=excluded.media_name,
                   link=excluded.link,
                   folded=excluded.folded,
                   indexed_at=excluded.indexed_at""",
            (cid, mid, int(row.get("date_ts") or 0), text, media_name, str(row.get("link") or ""), folded, now),
        )
        conn.execute(
            "DELETE FROM messages_fts WHERE channel_id = ? AND msg_id = ?",
            (cid, mid),
        )
        conn.execute(
            "INSERT INTO messages_fts(channel_id, msg_id, folded, media_name) VALUES (?, ?, ?, ?)",
            (cid, mid, folded, media_name),
        )
        count += 1
    conn.commit()
    return count


def _load_channels_from_db_or_json(cfg: TelegramConfig) -> list[dict[str, Any]]:
    channels: list[dict[str, Any]] = []
    if cfg.db_path.is_file():
        try:
            with _open_db(cfg.db_path) as conn:
                rows = conn.execute("SELECT * FROM channels").fetchall()
                channels = [dict(r) for r in rows]
        except sqlite3.Error:
            channels = []
    if not channels and cfg.has_channels_json:
        channels = load_channels_from_json(cfg.channels_json)
        if channels:
            try:
                with _open_db(cfg.db_path) as conn:
                    _upsert_channels(conn, channels)
            except sqlite3.Error:
                pass
    return channels


def _search_local_index(cfg: TelegramConfig, query: str, limit: int = 8) -> list[dict[str, Any]]:
    keywords = _extract_keywords(query)
    if not keywords or not cfg.db_path.is_file():
        return []
    fts_terms = [f'"{re.sub(r"[^a-z0-9]", "", kw)}"*' for kw in keywords if re.sub(r"[^a-z0-9]", "", kw)]
    if not fts_terms:
        return []
    match_expr = " OR ".join(fts_terms)
    hits: list[dict[str, Any]] = []
    try:
        with _open_db(cfg.db_path) as conn:
            rows = conn.execute(
                """SELECT m.channel_id, m.msg_id, m.date_ts, m.text, m.media_name, m.link,
                          c.name AS channel_name, c.username AS channel_username,
                          c.members AS channel_members
                   FROM messages_fts f
                   JOIN messages m ON m.channel_id = f.channel_id AND m.msg_id = f.msg_id
                   LEFT JOIN channels c ON c.entity_id = m.channel_id
                   WHERE messages_fts MATCH ?
                   LIMIT 80""",
                (match_expr,),
            ).fetchall()
    except sqlite3.Error:
        return []
    for row in rows:
        item = dict(row)
        channel = {
            "entity_id": item.get("channel_id", ""),
            "name": item.get("channel_name", ""),
            "username": item.get("channel_username", ""),
            "members": item.get("channel_members") or 0,
        }
        item["score"] = score_message(item, channel, keywords)
        if item["score"] > 0:
            hits.append(item)
    return group_course_candidates(hits, limit=limit)


def _db_stats(cfg: TelegramConfig) -> dict[str, int]:
    if not cfg.db_path.is_file():
        return {"channels": 0, "messages": 0}
    try:
        with _open_db(cfg.db_path) as conn:
            ch = conn.execute("SELECT COUNT(*) FROM channels").fetchone()[0]
            ms = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            return {"channels": int(ch), "messages": int(ms)}
    except sqlite3.Error:
        return {"channels": 0, "messages": 0}


def _cache_get(cfg: TelegramConfig, key: str) -> dict[str, Any] | None:
    if not cfg.db_path.is_file():
        return None
    try:
        with _open_db(cfg.db_path) as conn:
            row = conn.execute(
                "SELECT payload_json, created_at FROM search_cache WHERE query_key = ?",
                (key,),
            ).fetchone()
            if not row:
                return None
            if time.time() - float(row["created_at"]) > _CACHE_TTL_S:
                return None
            return json.loads(row["payload_json"])
    except (sqlite3.Error, json.JSONDecodeError):
        return None


def _cache_set(cfg: TelegramConfig, key: str, payload: dict[str, Any]) -> None:
    try:
        with _open_db(cfg.db_path) as conn:
            conn.execute(
                """INSERT INTO search_cache(query_key, payload_json, created_at)
                   VALUES (?, ?, ?)
                   ON CONFLICT(query_key) DO UPDATE SET
                       payload_json=excluded.payload_json,
                       created_at=excluded.created_at""",
                (key, json.dumps(payload, ensure_ascii=False), time.time()),
            )
            conn.commit()
    except sqlite3.Error:
        pass


# ── Telethon (lecture seule, borné dans le temps) ────────────────────────────


def _media_filename(msg: Any) -> str:
    file_obj = getattr(msg, "file", None)
    if file_obj is not None:
        name = getattr(file_obj, "name", None)
        if name:
            return str(name)
        mime = getattr(file_obj, "mime_type", None)
        if mime:
            return f"[{mime}]"
    return ""


def _msg_to_record(msg: Any, channel: Mapping[str, Any]) -> dict[str, Any]:
    msg_id = int(getattr(msg, "id", 0) or 0)
    text = str(getattr(msg, "message", None) or getattr(msg, "text", None) or "").strip()
    media_name = _media_filename(msg)
    date = getattr(msg, "date", None)
    date_ts = int(date.timestamp()) if date else 0
    return {
        "channel_id": str(channel.get("entity_id") or ""),
        "channel_name": str(channel.get("name") or channel.get("username") or "Canal"),
        "channel_username": str(channel.get("username") or ""),
        "channel_members": int(channel.get("members") or 0),
        "msg_id": msg_id,
        "date_ts": date_ts,
        "text": text[:1200],
        "media_name": media_name,
        "link": _build_message_link(channel, msg_id),
    }


def _session_stem(session_path: Path) -> str:
    s = str(session_path)
    return s[:-8] if s.endswith(".session") else s


async def _search_telegram_async(
    cfg: TelegramConfig,
    query: str,
    target_channels: list[dict[str, Any]],
    *,
    max_channels: int = _MAX_CHANNELS_DEFAULT,
    time_budget_s: float = _SEARCH_TIME_BUDGET_S,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from telethon import TelegramClient, errors as tg_errors
    from telethon.tl.functions.messages import SearchGlobalRequest
    from telethon.tl.types import InputMessagesFilterEmpty, InputPeerEmpty

    keywords = _extract_keywords(query)
    search_term = " ".join(keywords[:3]) if keywords else query.strip()
    deadline = time.monotonic() + time_budget_s
    hits: list[dict[str, Any]] = []
    indexed_rows: list[dict[str, Any]] = []
    stats = {"channels_scanned": 0, "messages_seen": 0, "global_hits": 0, "flood_skips": 0}

    client = TelegramClient(
        _session_stem(cfg.session_path),
        cfg.api_id,
        cfg.api_hash,
        timeout=10,
        connection_retries=2,
        request_retries=1,
    )
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise RuntimeError(
                "La session Telegram n'est pas autorisée ou a expiré. "
                "Revalide `ma_session.session` avec ton script Telethon."
            )

        for channel in target_channels[:max_channels]:
            if time.monotonic() >= deadline:
                break
            target: Any = channel.get("username") or None
            if not target:
                try:
                    raw_id = int(str(channel.get("entity_id") or "0"))
                    target = int(f"-100{raw_id}") if raw_id > 0 else raw_id
                except ValueError:
                    continue
            try:
                entity = await client.get_entity(target)
                stats["channels_scanned"] += 1
                async for msg in client.iter_messages(entity, search=search_term, limit=_PER_CHANNEL_LIMIT):
                    if time.monotonic() >= deadline:
                        break
                    rec = _msg_to_record(msg, channel)
                    if not rec["text"] and not rec["media_name"]:
                        continue
                    stats["messages_seen"] += 1
                    indexed_rows.append(rec)
                    rec["score"] = score_message(rec, channel, keywords)
                    if rec["score"] > 0:
                        hits.append(rec)
            except tg_errors.FloodWaitError as exc:
                stats["flood_skips"] += 1
                if int(exc.seconds) <= _MAX_FLOOD_WAIT_SKIP_S and time.monotonic() + exc.seconds < deadline:
                    await asyncio.sleep(int(exc.seconds) + 1)
                else:
                    break
            except (
                tg_errors.ChannelPrivateError,
                tg_errors.ChatAdminRequiredError,
                tg_errors.ChannelInvalidError,
                tg_errors.UsernameInvalidError,
                tg_errors.UsernameNotOccupiedError,
                ValueError,
            ):
                continue

        # Recherche globale légère pour rattraper un cours dans un canal non préfiltré.
        if time.monotonic() + 2.0 < deadline and len(hits) < 12 and search_term:
            try:
                res = await client(SearchGlobalRequest(
                    q=search_term,
                    filter=InputMessagesFilterEmpty(),
                    min_date=None,
                    max_date=None,
                    offset_rate=0,
                    offset_peer=InputPeerEmpty(),
                    offset_id=0,
                    limit=_GLOBAL_SEARCH_LIMIT,
                ))
                chats_by_id = {str(getattr(c, "id", "")): c for c in getattr(res, "chats", [])}
                for msg in getattr(res, "messages", []):
                    peer = getattr(msg, "peer_id", None)
                    cid = str(getattr(peer, "channel_id", "") or getattr(peer, "chat_id", "") or "")
                    chat = chats_by_id.get(cid)
                    if chat is None:
                        continue
                    ch_info = {
                        "entity_id": cid,
                        "name": str(getattr(chat, "title", "") or getattr(chat, "username", "") or "Canal"),
                        "username": str(getattr(chat, "username", "") or ""),
                        "members": int(getattr(chat, "participants_count", 0) or 0),
                    }
                    rec = _msg_to_record(msg, ch_info)
                    if not rec["text"] and not rec["media_name"]:
                        continue
                    stats["global_hits"] += 1
                    indexed_rows.append(rec)
                    rec["score"] = score_message(rec, ch_info, keywords)
                    if rec["score"] > 0:
                        hits.append(rec)
            except tg_errors.FloodWaitError:
                stats["flood_skips"] += 1
            except Exception:
                pass
    finally:
        await client.disconnect()

    if indexed_rows:
        try:
            with _open_db(cfg.db_path) as conn:
                _upsert_messages(conn, indexed_rows)
        except sqlite3.Error:
            pass

    return hits, stats


async def _refresh_channels_async(cfg: TelegramConfig) -> int:
    from telethon import TelegramClient

    client = TelegramClient(
        _session_stem(cfg.session_path),
        cfg.api_id,
        cfg.api_hash,
        timeout=10,
        connection_retries=2,
        request_retries=1,
    )
    rows: list[dict[str, Any]] = []
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise RuntimeError("La session Telegram n'est pas autorisée ou a expiré.")
        async for dialog in client.iter_dialogs():
            if not (dialog.is_channel or dialog.is_group):
                continue
            entity = dialog.entity
            eid = str(getattr(entity, "id", "") or "").strip()
            if not eid:
                continue
            username = str(getattr(entity, "username", "") or "").strip().lstrip("@")
            msg = dialog.message
            last_text = str(getattr(msg, "message", "") or "")[:140].replace("\n", " ").strip() if msg else ""
            last_date_obj = getattr(msg, "date", None) if msg else None
            last_date = (
                last_date_obj.astimezone(timezone.utc).strftime("%d/%m/%Y %H:%M")
                if last_date_obj else ""
            )
            last_ts = int(last_date_obj.timestamp()) if last_date_obj else 0
            rows.append({
                "entity_id": eid,
                "name": str(dialog.name or "").strip(),
                "username": username,
                "link": f"https://t.me/{username}" if username else "",
                "invite_link": "",
                "description": "",
                "privacy": "public" if username else "private",
                "type_original": "channel" if getattr(entity, "broadcast", False) else "group",
                "members": int(getattr(entity, "participants_count", 0) or 0),
                "last_msg_text": last_text,
                "last_msg_date": last_date,
                "last_msg_ts": last_ts,
            })
    finally:
        await client.disconnect()

    with _open_db(cfg.db_path) as conn:
        return _upsert_channels(conn, rows)


# ── Vérification web & synthèse IA ───────────────────────────────────────────


def _build_web_query(query: str, candidates: list[dict[str, Any]]) -> str:
    keywords = _extract_keywords(query)
    subject = " ".join(keywords[:3]) if keywords else query.strip()
    top_hints: list[str] = []
    for cand in candidates[:2]:
        source = str(cand.get("media_name") or cand.get("text") or "").splitlines()[0]
        clean = re.sub(r"https?://\S+", "", source).strip()
        clean = re.sub(r"[^a-zA-ZÀ-ÿ0-9 +\-]", " ", clean)
        clean = " ".join(clean.split()[:5])
        if clean and len(clean) >= 5:
            top_hints.append(clean)
    if top_hints:
        return f"meilleur cours {subject} avis comparaison {' '.join(top_hints[:2])}"
    return f"best {subject} course review comparison"


def _web_verify(query: str, candidates: list[dict[str, Any]]) -> str:
    try:
        from actions.web_search import web_search
    except Exception:
        return ""
    web_query = _build_web_query(query, candidates)
    try:
        res = web_search({"query": web_query, "mode": "search", "count": 4, "_budget_s": _WEB_BUDGET_S})
        return str(res or "").strip()[:1800]
    except Exception:
        return ""


def _synthesize_verdict(
    query: str,
    candidates: list[dict[str, Any]],
    web_notes: str,
    cfg: TelegramConfig,
) -> str:
    if not candidates or not web_notes:
        return ""
    keys = _load_local_api_keys()
    gemini_key = str(os.environ.get("GEMINI_API_KEY") or keys.get("gemini_api_key") or "").strip()
    if not gemini_key:
        return ""
    try:
        from google import genai
        client = genai.Client(api_key=gemini_key)
        lines = []
        for idx, c in enumerate(candidates[:5], 1):
            excerpt = str(c.get("text") or "").replace("\n", " ")[:260]
            media = f" | Fichier : {c.get('media_name')}" if c.get("media_name") else ""
            lines.append(
                f"{idx}. [{c.get('channel_name')}] score={c.get('score')}{media} | "
                f"Extrait : {excerpt} | Lien : {c.get('link')}"
            )
        prompt = (
            "Tu aides l'utilisateur à choisir le meilleur cours trouvé dans ses canaux Telegram.\n"
            f"Demande : {query}\n\n"
            "Candidats Telegram :\n" + "\n".join(lines) + "\n\n"
            "Repères web :\n" + web_notes[:1200] + "\n\n"
            "En français, 3 phrases max : désigne le meilleur candidat (#1..N), "
            "explique concrètement pourquoi (complétude, réputation/avis web, fraîcheur) "
            "et signale une réserve si un titre est vague. N'invente rien."
        )
        resp = client.models.generate_content(model=FAST_MODEL, contents=prompt)
        return str(getattr(resp, "text", "") or "").strip()[:900]
    except Exception:
        return ""


# ── Formatage des sorties ────────────────────────────────────────────────────


def format_report(
    query: str,
    candidates: list[dict[str, Any]],
    *,
    web_notes: str = "",
    verdict: str = "",
    stats: Mapping[str, Any] | None = None,
    source_label: str = "Telegram + Web",
) -> str:
    if not candidates:
        return (
            f"Aucun cours pertinent trouvé dans tes canaux pour « {query} »"
            + (f" ({stats.get('channels_scanned', 0)} canaux scannés)." if stats else ".")
        )
    lines = [f"**Meilleurs cours trouvés ({source_label}) pour « {query} »**"]
    if verdict:
        lines.append(f"\n**Verdict IA :** {verdict}")
    lines.append("")
    for idx, c in enumerate(candidates[:5], 1):
        ch_name = str(c.get("channel_name") or "Canal Telegram").strip()
        media = str(c.get("media_name") or "").strip()
        excerpt = re.sub(r"\s+", " ", str(c.get("text") or "")).strip()[:200]
        date_ts = int(c.get("date_ts") or 0)
        date_str = (
            datetime.fromtimestamp(date_ts, tz=timezone.utc).strftime("%d/%m/%Y")
            if date_ts else ""
        )
        meta = " · ".join(p for p in [ch_name, date_str, f"score {c.get('score')}"] if p)
        title = media or excerpt[:90] or f"Message #{c.get('msg_id')}"
        link = str(c.get("link") or "").strip()
        lines.append(f"{idx}. **{title}**\n   {meta}")
        if excerpt and excerpt != title:
            lines.append(f"   {excerpt}")
        if link:
            lines.append(f"   Lien : {link}")
    if web_notes and not verdict:
        lines.append(f"\n**Repères web :**\n{web_notes[:600]}")
    if stats:
        lines.append(
            f"\n_Canaux scannés : {stats.get('channels_scanned', 0)} · "
            f"messages lus : {stats.get('messages_seen', 0)} · "
            f"trouvailles globales : {stats.get('global_hits', 0)}_"
        )
    return "\n".join(lines)


def _setup_help(cfg: TelegramConfig) -> str:
    missing: list[str] = []
    if not has_telethon():
        missing.append("installe `telethon` (`pip install --break-system-packages telethon`)")
    if not cfg.has_credentials:
        missing.append(
            "ajoute `telegram_api_id` et `telegram_api_hash` dans `config/api_keys.json` "
            "(ou les variables d'environnement `TG_API_ID` / `TG_API_HASH`)"
        )
    if not cfg.has_session:
        missing.append(f"session Telethon introuvable : `{cfg.session_path}`")
    if not missing:
        return ""
    return "Configuration Telegram incomplète : " + " ; ".join(missing) + "."


def _format_status(cfg: TelegramConfig) -> str:
    stats = _db_stats(cfg)
    channels = _load_channels_from_db_or_json(cfg)
    parts = [
        f"Telethon : {'OK' if has_telethon() else 'absent'}",
        f"Clés API : {'configurées' if cfg.has_credentials else 'manquantes'}",
        f"Session : {'trouvée' if cfg.has_session else 'introuvable'} ({cfg.session_path.name})",
        f"Export canaux : {len(channels)} canaux disponibles",
        f"Index local : {stats['channels']} canaux, {stats['messages']} messages",
    ]
    return "État Telegram :\n- " + "\n- ".join(parts)


# ── Point d'entrée ANO-GPT ───────────────────────────────────────────────────


@kit.action("telegram_courses")
def telegram_courses(
    parameters: Mapping[str, Any] | None = None,
    player: Any = None,
    speak: Callable[[str], None] | None = None,
) -> str:
    """Cherche et compare des cours dans les canaux/groupes Telegram de l'utilisateur."""
    del player, speak
    params = dict(parameters or {})
    action = str(params.get("action") or "search").strip().lower()
    query = str(params.get("query") or "").strip()
    max_channels = max(1, min(20, int(params.get("max_channels") or _MAX_CHANNELS_DEFAULT)))
    verify_web = bool(params.get("verify_web", True))
    cfg = load_config()

    if action == "status":
        return _format_status(cfg)

    if action == "channels":
        channels = _load_channels_from_db_or_json(cfg)
        if not channels:
            return "Aucun export de canaux trouvé (`mes_canaux_telegram.json` absent)."
        if not query:
            top = sorted(channels, key=lambda c: int(c.get("members") or 0), reverse=True)[:10]
            lines = [f"{len(channels)} canaux Telegram indexés. Top 10 par membres :"]
            for idx, ch in enumerate(top, 1):
                lines.append(f"{idx}. {ch.get('name')} ({ch.get('members', 0)} membres) {ch.get('link', '')}".strip())
            return "\n".join(lines)
        matched = rank_relevant_channels(channels, query, limit=max_channels)
        if not matched:
            return f"Aucun canal Telegram ne correspond à « {query} » parmi {len(channels)} canaux."
        lines = [f"{len(matched)} canaux pertinents pour « {query} » :"]
        for idx, ch in enumerate(matched, 1):
            lines.append(
                f"{idx}. **{ch.get('name')}** ({ch.get('members', 0)} membres) — {ch.get('link') or ch.get('privacy')}"
            )
        return "\n".join(lines)

    if action == "search_local":
        if not query:
            return "Indique le sujet du cours à chercher dans l'index local."
        hits = _search_local_index(cfg, query, limit=6)
        return format_report(query, hits, source_label="index local Telegram")

    if action == "refresh_channels":
        problem = _setup_help(cfg)
        if problem:
            return problem
        count = asyncio.run(_refresh_channels_async(cfg))
        return f"Liste Telegram mise à jour : {count} canaux et groupes enregistrés dans l'index local."

    # Action par défaut : search
    if not query:
        return "Dis-moi quel cours chercher dans ton Telegram (par exemple : « Nmap », « Python », « OSCP »)."

    cache_key = hashlib.md5(f"{_fold(query)}|{max_channels}|{int(verify_web)}".encode()).hexdigest()
    cached = _cache_get(cfg, cache_key)
    if cached and cached.get("report"):
        return str(cached["report"])

    problem = _setup_help(cfg)
    if problem:
        # Repli utile : montrer au moins les canaux pertinents de l'export JSON !
        channels = _load_channels_from_db_or_json(cfg)
        local_hits = _search_local_index(cfg, query, limit=5)
        if local_hits:
            return f"{problem}\n\n" + format_report(query, local_hits, source_label="index local")
        if channels:
            matched = rank_relevant_channels(channels, query, limit=5)
            if matched:
                preview = "\n".join(
                    f"- {ch.get('name')} ({ch.get('members', 0)} membres) — {ch.get('link', '')}".strip()
                    for ch in matched
                )
                return (
                    f"{problem}\n\nEn attendant, voici les canaux déjà repérés dans ton export pour « {query} » :\n"
                    f"{preview}"
                )
        return problem

    channels = _load_channels_from_db_or_json(cfg)
    targets = rank_relevant_channels(channels, query, limit=max_channels)
    hits, stats = asyncio.run(
        _search_telegram_async(cfg, query, targets, max_channels=max_channels)
    )
    if not hits:
        hits = _search_local_index(cfg, query, limit=6)
    candidates = group_course_candidates(hits, limit=6)

    web_notes = _web_verify(query, candidates) if (verify_web and candidates) else ""
    verdict = _synthesize_verdict(query, candidates, web_notes, cfg) if candidates else ""
    report = format_report(
        query,
        candidates,
        web_notes=web_notes,
        verdict=verdict,
        stats=stats,
        source_label="Telegram + Web" if web_notes else "Telegram",
    )
    _cache_set(cfg, cache_key, {"report": report, "count": len(candidates)})
    return report
