"""Tests unitaires ciblés pour actions/telegram_courses.py (sans réseau)."""

from __future__ import annotations

import asyncio
import json
import sys
import types
from pathlib import Path

from actions import telegram_courses as tc
from core import tool_dispatcher as td
from core import tool_packs as tp


def test_extract_keywords_ignores_french_stopwords():
    assert tc._extract_keywords("Trouve le meilleur cours Nmap dans mon Telegram !") == ["nmap"]
    assert tc._extract_keywords("meilleure formation Python débutant") == ["python", "debutant"]


def test_rank_relevant_channels_prefers_matching_name_and_course_hints():
    channels = [
        {"entity_id": "1", "name": "Cuisine Facile", "username": "cuisine", "description": "recettes", "members": 50000, "last_msg_text": ""},
        {"entity_id": "2", "name": "Nmap & Cyber Training", "username": "nmap_course", "description": "OSCP labs & full course", "members": 8000, "last_msg_text": ""},
        {"entity_id": "3", "name": "Random chat", "username": "rnd", "description": "nmap mention", "members": 200, "last_msg_text": ""},
    ]
    ranked = tc.rank_relevant_channels(channels, "meilleur cours Nmap", limit=5)
    assert [c["entity_id"] for c in ranked][:2] == ["2", "3"]
    assert all(c["entity_id"] != "1" for c in ranked)


def test_load_channels_drops_heavy_photo_b64(tmp_path: Path):
    src = tmp_path / "channels.json"
    src.write_text(json.dumps([
        {
            "entity_id": "42",
            "name": "OSCP Training",
            "username": "oscp_tr",
            "members": 9000,
            "photo_b64": "AAAA" * 500,
            "last_msg_text": "Evil WinRM",
        }
    ]), encoding="utf-8")
    loaded = tc.load_channels_from_json(src)
    assert len(loaded) == 1
    assert "photo_b64" not in loaded[0]
    assert loaded[0]["entity_id"] == "42"


def test_sqlite_index_and_deduplication(tmp_path: Path):
    cfg = tc.TelegramConfig(
        api_id=1,
        api_hash="dummy",
        session_path=tmp_path / "missing.session",
        channels_json=tmp_path / "missing.json",
        db_path=tmp_path / "tg.db",
    )
    with tc._open_db(cfg.db_path) as conn:
        tc._upsert_channels(conn, [
            {"entity_id": "10", "name": "Cyber Academy", "username": "cyber_ac", "members": 12000},
            {"entity_id": "20", "name": "Pentest Hub", "username": "pentest_hub", "members": 4000},
        ])
        tc._upsert_messages(conn, [
            {
                "channel_id": "10",
                "msg_id": 101,
                "date_ts": 1760000000,
                "text": "Complete Nmap Mastery Course https://www.udemy.com/course/nmap-mastery/",
                "media_name": "Nmap_Mastery_2026.pdf",
                "link": "https://t.me/cyber_ac/101",
            },
            {
                "channel_id": "20",
                "msg_id": 202,
                "date_ts": 1750000000,
                "text": "nmap",
                "media_name": "",
                "link": "https://t.me/pentest_hub/202",
            },
        ])
    hits = tc._search_local_index(cfg, "meilleur cours Nmap")
    assert hits
    assert hits[0]["media_name"] == "Nmap_Mastery_2026.pdf"
    assert hits[0]["link"] == "https://t.me/cyber_ac/101"


def test_tool_pack_and_deferred_dispatch(monkeypatch):
    assert "telegram" in tp.resolve("trouve le meilleur cours Nmap dans mon Telegram")
    assert td._telegram_is_deferred({})
    assert td._telegram_is_deferred({"action": "search"})
    assert td._telegram_is_deferred({"action": "refresh_channels"})
    assert not td._telegram_is_deferred({"action": "status"})
    assert not td._telegram_is_deferred({"action": "channels"})
    assert not td._telegram_is_deferred({"action": "search_local"})

    calls = {}

    def fake_tg(**kwargs):
        calls.update(kwargs)
        return "Meilleur cours : Nmap Mastery."

    monkeypatch.setitem(
        sys.modules,
        "actions.telegram_courses",
        types.SimpleNamespace(telegram_courses=fake_tg),
    )

    class _UI:
        def write_log(self, *_a):
            pass

    class _Fake:
        ui = _UI()
        speak = staticmethod(lambda *_a: None)
        cards = []
        turns = []

        def _task_card(self, *a):
            self.cards.append(a)

        def _ui_card(self, *a):
            pass

        async def _submit_text_turn(self, prompt, timeout_s=0):
            self.turns.append(prompt)
            return True

        def _defer_turn(self, prompt):
            pass

    fake = _Fake()
    fake.cards = []
    fake.turns = []
    asyncio.run(td.ToolDispatcher._deliver_deferred_tool(fake, "telegram_courses", {"action": "search", "query": "Nmap"}))
    assert calls["parameters"] == {"action": "search", "query": "Nmap"}
    assert fake.turns and "Nmap Mastery" in fake.turns[0]
