"""音乐实体匹配重构验收案例（2026-12-29）。

覆盖需求文档中的 7 个验收场景：
1. 中文译名识别（披头士 → The Beatles）
2. 描述性输入识别（斑马线封面 → Abbey Road，LLM 提议 + 目录核实）
3. 拼写容错（The Beatels / Abbey Rood）
4. 曲目线索定位专辑（Abbey Road 里面的 Something → 专辑而非单曲）
5. 同名歧义展示候选
6. 外部 API 不可用时本地库兜底
7. 搜索失败不自动建档
外加：库内艺人别名学习闭环。
"""
import pytest

from albumdb import store as core
from src.agent import identity
from src.agent.ingest_agent import IngestAgent
from src.knowledge_base.knowledge_base import KnowledgeBase
from src.music.resolver import MusicResolver, parse_query
from conftest import FakeProvider, cand


@pytest.fixture()
def kb(tmp_path):
    return KnowledgeBase(str(tmp_path / "em.db"))


class MockLLM:
    """可编程假 LLM：chat/json 均按 responses 队列回放。"""

    def __init__(self, chat_responses=(), json_responses=()):
        self.available = True
        self.chat_responses = list(chat_responses)
        self.json_responses = list(json_responses)
        self.chat_calls: list[str] = []
        self.json_calls: list[str] = []

    def chat(self, messages, **k):
        self.chat_calls.append(messages[-1]["content"])
        if not self.chat_responses:
            raise RuntimeError("mock exhausted")
        return self.chat_responses.pop(0)

    def json(self, system, user, **k):
        self.json_calls.append(user)
        if not self.json_responses:
            raise RuntimeError("mock exhausted")
        return self.json_responses.pop(0)


BEATLES_CATALOG = [
    cand("musicbrainz", "mb-abbey", "Abbey Road", "The Beatles", 1969,
         genres=["rock"]),
    cand("itunes", "it-abbey", "Abbey Road", "The Beatles", 1969, genres=["rock"]),
]


# ── 案例 1：中文译名 ────────────────────────────────────────────

def test_chinese_alias_resolves_to_canonical_artist(kb, fake_catalog):
    fake_catalog(FakeProvider("musicbrainz", BEATLES_CATALOG))
    r = MusicResolver(kb).resolve_text("披头士的 Abbey Road")
    assert r["status"] == "matched"
    assert r["chosen"]["artist"] == "The Beatles"
    assert r["chosen"]["title"] == "Abbey Road"


def test_chinese_alias_variant_jiachong(kb, fake_catalog):
    fake_catalog(FakeProvider("musicbrainz", BEATLES_CATALOG))
    r = MusicResolver(kb).resolve_text("甲壳虫乐队的Abbey Road")
    assert r["status"] == "matched"
    assert r["chosen"]["artist"] == "The Beatles"


# ── 案例 2：描述性输入（LLM 提议 + 目录核实）──────────────────

def test_descriptive_input_via_llm_proposal(kb, fake_catalog):
    fake_catalog(FakeProvider("musicbrainz", BEATLES_CATALOG))
    llm = MockLLM(json_responses=[
        {"candidates": [{"title": "Abbey Road", "artist": "The Beatles", "year": 1969}]},
    ])
    r = MusicResolver(kb, llm=llm).resolve_text("披头士那张斑马线封面的专辑")
    assert r["status"] in ("partial_match", "multiple_matches")
    best = r["chosen"] or r["candidates"][0]
    assert best["title"] == "Abbey Road"
    # 提议只是线索：分数封顶，绝不自动落库
    assert best["score"] <= 0.60
    assert (best["evidence"] or {}).get("origin") == "llm_proposal"


def test_descriptive_input_without_llm_stays_not_found(kb, fake_catalog):
    fake_catalog(FakeProvider("musicbrainz", BEATLES_CATALOG))
    r = MusicResolver(kb, llm=None).resolve_text("披头士那张斑马线封面的专辑")
    assert r["status"] == "not_found"


def test_descriptive_route_through_identity(kb, fake_catalog):
    fake_catalog(FakeProvider("musicbrainz", BEATLES_CATALOG))
    llm = MockLLM(json_responses=[
        {"candidates": [{"title": "Abbey Road", "artist": "The Beatles", "year": 1969}]},
    ])
    seed = identity.resolve(kb, llm, "披头士那张斑马线封面的专辑，旋律很好听", {}, {})
    assert seed["status"] in ("partial_match", "multiple_matches")
    assert seed.get("title") == "Abbey Road" or \
        any(c.get("title") == "Abbey Road" for c in seed.get("candidates") or [])


# ── 案例 3：拼写容错 ────────────────────────────────────────────

def test_typo_tolerant_via_llm_proposal(kb, fake_catalog):
    fake_catalog(FakeProvider("musicbrainz", BEATLES_CATALOG))
    llm = MockLLM(json_responses=[
        {"candidates": [{"title": "Abbey Road", "artist": "The Beatles", "year": 1969}]},
    ])
    r = MusicResolver(kb, llm=llm).resolve_text("The Beatels 的 Abbey Rood")
    # 不再硬拒：通过 LLM 提议 + 目录核实，降级为待确认候选
    assert r["status"] in ("partial_match", "multiple_matches")
    best = r["chosen"] or r["candidates"][0]
    assert best["title"] == "Abbey Road" and best["artist"] == "The Beatles"
    assert best["score"] <= 0.60


# ── 案例 4：曲目线索定位专辑 ────────────────────────────────────

def test_track_hint_targets_album_not_single(kb, fake_catalog):
    fake_catalog(FakeProvider("musicbrainz", BEATLES_CATALOG))
    q = parse_query("Abbey Road 里面的 Something")
    assert q is not None and q.title == "Abbey Road" and q.track == "Something"
    r = MusicResolver(kb).resolve(q)
    assert r["status"] == "matched"
    assert r["chosen"]["title"] == "Abbey Road"
    assert r["chosen"]["type"] == "Album"


# ── 案例 5：同名歧义 ────────────────────────────────────────────

def test_ambiguous_title_shows_candidates(kb, fake_catalog):
    fake_catalog(FakeProvider("itunes", [
        cand("itunes", "it-lux-1", "Lux", "Disappears", 2013),
        cand("itunes", "it-lux-2", "LUX", "Rosalía", 2025),
    ]))
    r = MusicResolver(kb).resolve_text("聊聊《Lux》")
    assert r["status"] == "multiple_matches"
    assert len(r["candidates"]) >= 2


# ── 案例 6：外部目录不可用时本地库兜底 ─────────────────────────

def test_library_exact_hit_when_catalog_down(kb, no_catalog):
    core.upsert_local_album(kb.conn, {
        "title": "Abbey Road", "artist": "The Beatles", "year": 1969,
        "external": [], "tracks": [],
    })
    kb.conn.commit()
    r = MusicResolver(kb, llm=None).resolve_text("The Beatles 的 Abbey Road")
    # 本地库精确命中优先于外部目录——目录不可用也能直接匹配
    assert r["status"] == "matched"
    assert r["chosen"]["title"] == "Abbey Road"
    assert r["chosen"]["sources"][0]["source"] == "library"


def test_library_fuzzy_fallback_when_catalog_down(kb, no_catalog):
    core.upsert_local_album(kb.conn, {
        "title": "Abbey Road", "artist": "The Beatles", "year": 1969,
        "external": [], "tracks": [],
    })
    kb.conn.commit()
    # 拼写近似、精确匹配不命中 → 模糊兜底只作待确认候选
    r = MusicResolver(kb, llm=None).resolve_text("The Beatles 的 Abbley Roadd")
    assert r["status"] == "partial_match"
    assert r["chosen"]["title"] == "Abbey Road"
    assert (r["chosen"]["evidence"] or {}).get("origin") == "library_fuzzy"


# ── 案例 7：搜索失败不自动建档 ─────────────────────────────────

def test_failed_search_does_not_auto_create(kb, no_catalog):
    before = core.stats_overview(kb.conn)["albums"] if hasattr(core, "stats_overview") else \
        kb.conn.execute("SELECT COUNT(*) FROM album").fetchone()[0]
    r = IngestAgent(kb, None).run("给《Exist Nowhere 虚构专辑》打 4 分", {}, None, {})
    after = kb.conn.execute("SELECT COUNT(*) FROM album").fetchone()[0]
    assert after == before                     # 没有偷偷建档
    # 需要用户显式确认（手动建档）才会创建
    assert r.data.get("pending", {}).get("kind") in ("manual_album", "manual_create")


# ── 附加：库内艺人别名学习闭环 ─────────────────────────────────

def test_db_artist_alias_learned_and_reused(kb, fake_catalog):
    fake_catalog(FakeProvider("musicbrainz", BEATLES_CATALOG))
    core.save_artist_alias(kb.conn, "披头四", "The Beatles", "user_confirmed")
    kb.conn.commit()
    r = MusicResolver(kb).resolve_text("披头四的Abbey Road")
    assert r["status"] == "matched"
    assert r["chosen"]["artist"] == "The Beatles"
