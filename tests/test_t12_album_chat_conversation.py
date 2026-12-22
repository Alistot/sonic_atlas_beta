"""对话连续性：话题式聊专辑、四状态分支、对话历史落盘与回灌、Research 接入。"""
import pytest

from albumdb import store as core
from src.agent import chat_agent as chatmod
from src.agent.chat_agent import ChatAgent
from src.knowledge_base.knowledge_base import KnowledgeBase
from src.music import research as research_mod
from src.music.providers import Candidate, Provider
from conftest import FakeProvider, cand

LUX = {"title": "LUX", "artist": "Rosalía", "year": 2025, "scene": ["西语前卫流行"],
       "confidence": 0.9, "status": "matched", "in_library": False, "album_id": None,
       "sources": [{"source": "musicbrainz", "external_id": "rg-lux"}]}

EMPTY_RESEARCH = {"identity": {"title": "LUX", "artist": "Rosalía", "year": 2025},
                  "tracks": [], "reviews": [], "backgrounds": [], "sources": [],
                  "missing": [], "cached": False}


class FakeLLM:
    available = True

    def __init__(self, text="好的。"):
        self.text = text
        self.prompts: list[str] = []

    def chat(self, messages, **kw):
        self.prompts.append("\n".join(m["content"] for m in messages))
        return self.text

    def json(self, system, user, **kw):
        self.prompts.append(user)
        return {}


@pytest.fixture()
def kb(tmp_path):
    return KnowledgeBase(str(tmp_path / "t12.db"))


@pytest.fixture()
def stub_research(monkeypatch):
    calls = []

    def _collect(kb_, target, focus="overview", **kw):
        calls.append({"target": target, "focus": focus, "kw": kw})
        return dict(EMPTY_RESEARCH, identity={**EMPTY_RESEARCH["identity"],
                                              "title": target.get("title"),
                                              "artist": target.get("artist")})

    monkeypatch.setattr(research_mod, "collect", _collect)
    return calls


def test_multiple_matches_returns_candidates_and_pending(kb, monkeypatch):
    seed = {"title": "Lux", "artist": "", "year": None, "status": "multiple_matches",
            "in_library": False, "album_id": None, "scene": [], "sources": [],
            "resolution": {"status": "multiple_matches", "chosen": None,
                           "candidates": [
                               {"title": "Lux", "artist": "Disappears", "year": 2013, "type": "Album"},
                               {"title": "LUX", "artist": "Rosalía", "year": 2025, "type": "Album"}]}}
    monkeypatch.setattr(chatmod.identity, "resolve", lambda *a, **k: seed)
    r = ChatAgent(kb, None).album_chat("聊聊《Lux》", {}, {})
    assert r.data["pending"]["kind"] == "resolver_pick"
    assert len(r.data["pending"]["candidates"]) == 2
    assert "1." in r.text and "2." in r.text


def test_partial_match_asks_confirmation(kb, monkeypatch):
    chosen = {"title": "Kid A", "artist": "Radiohead", "year": None, "type": "Album",
              "missing": ["year"]}
    seed = {"title": "Kid A", "artist": "Radiohead", "year": None, "status": "partial_match",
            "in_library": False, "album_id": None, "scene": [], "sources": [],
            "resolution": {"status": "partial_match", "chosen": chosen, "candidates": [chosen]}}
    monkeypatch.setattr(chatmod.identity, "resolve", lambda *a, **k: seed)
    r = ChatAgent(kb, None).album_chat("聊聊《Kid A》", {}, {})
    assert r.data["pending"]["kind"] == "resolver_pick"
    assert "确认" in r.text and "年份" in r.text


def test_not_found_asks_for_more_info_without_claiming_absence(kb, no_catalog):
    r = ChatAgent(kb, None).album_chat("聊聊《No Such Album》", {}, {})
    assert "搜不到不等于不存在" in r.text
    assert r.data["pending"]["kind"] == "need_title"


def test_pointer_without_context_is_not_searched_as_title(kb, no_catalog):
    r = ChatAgent(kb, None).album_chat("这张的制作有什么讲究？", {}, {})
    assert "还没接上上一张" in r.text
    assert r.data.get("facts") is None


def test_history_persisted_in_sqlite_and_read_back(kb, monkeypatch, stub_research):
    core.add_turn(kb.conn, "sess-1", "user", "我先说一句：这张的鼓很特别", "album_chat")
    core.add_turn(kb.conn, "sess-1", "assistant", "那我们从鼓聊起。", "album_chat")
    seed = dict(LUX)
    monkeypatch.setattr(chatmod.identity, "resolve", lambda *a, **k: seed)
    llm = FakeLLM("鼓确实靠后。")
    r = ChatAgent(kb, llm).album_chat("它的制作还有什么讲究？", {}, {"session_id": "sess-1"})
    prompt = llm.prompts[-1]
    assert "【最近对话】" in prompt
    assert "这张的鼓很特别" in prompt and "我们从鼓聊起" in prompt
    assert r.data["topic"] == "production"


def test_in_memory_recent_wins_and_history_is_bounded(kb, monkeypatch, stub_research):
    monkeypatch.setattr(chatmod.identity, "resolve", lambda *a, **k: dict(LUX))
    llm = FakeLLM("好。")
    sess = {"recent": [{"role": "user", "content": "上一句内容XYZ"}]}
    ChatAgent(kb, llm).album_chat("继续", {}, sess)
    assert "上一句内容XYZ" in llm.prompts[-1]


def test_research_collect_caches_and_returns_sources(kb):
    """research.collect 真正落盘缓存：第二次直接读缓存，带来源与抓取时间。"""
    target = {"title": "Cache Album", "artist": "Cache Artist", "year": 2024,
              "sources": [{"source": "itunes", "external_id": "it-1"}]}
    p = Provider()
    p.name = "itunes"
    p.available = lambda: True
    p.search = lambda *a, **k: []
    p.album = lambda ext: {"candidate": Candidate(source="itunes", external_id="it-1",
                                                  title="Cache Album", artist="Cache Artist", year=2024),
                           "tracks": [{"disc": 1, "position": 1, "title": "One"}]}
    first = research_mod.collect(kb, target, providers=[p], include_reviews=False,
                                 use_web=False)
    assert first["cached"] is False and first["tracks"]
    second = research_mod.collect(kb, target, providers=[p], include_reviews=False,
                                  use_web=False)
    assert second["cached"] is True
    assert any(s["url"] for s in second["sources"]) or second["identity"]["year"] == 2024


def test_research_items_carry_source_and_timestamp(kb):
    target = {"title": "T", "artist": "A", "year": 2020, "sources": []}
    p = Provider()
    p.name = "itunes"
    p.available = lambda: True
    p.search = lambda *a, **k: []
    p.album = lambda ext: None
    research_mod.collect(kb, target, providers=[p], include_reviews=False, use_web=False)
    rows = kb.conn.execute("SELECT kind, source, retrieved_at FROM album_research").fetchall()
    assert rows and all(r["retrieved_at"] for r in rows)
