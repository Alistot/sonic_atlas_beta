"""2.2 回归：上下文接续（推荐种子沿用上一张 / 会话落盘）、录入回执数据、用户画像。"""
import json

import pytest

from albumdb import store as core
from src.agent import identity
from src.agent.ingest_agent import IngestAgent
from src.agent.recommend_agent import RecommendAgent
from src.knowledge_base.analysis import profile_view
from src.knowledge_base.knowledge_base import KnowledgeBase
from src.knowledge_base.models.preference import Candidate
from src.knowledge_base.models.review import ReviewDraft
from src.music import research as research_mod
from src.orchestrator import Orchestrator
from conftest import FakeProvider, cand

CERES = "Ceres & Calypso in the Deep Time"
CERES_ARTIST = "Candy Claws"
GLOW = "The Glow, Pt. 2"


def _add_album(kb, rg, title, artist, year, *, stars=None, genres=None,
               dims=None, body="好", country="US", lang="eng"):
    p = {"mb_rg_id": rg, "title": title, "title_norm": core.norm_title(title),
         "primary_type": "Album", "secondary_types": [], "release_year": year,
         "primary_country": country, "primary_language": lang,
         "artist_display": artist, "artists": [{"name": artist}],
         "genres": [{"name": g, "votes": 5} for g in (genres or [])],
         "rating": None, "editions": []}
    aid, _ = core.upsert_album(kb.conn, p)
    if stars is not None:
        kb.reviews.add(aid, ReviewDraft(stars=stars, body=body, dims=dims or {}))
    return aid


@pytest.fixture()
def kb(tmp_path):
    k = KnowledgeBase(str(tmp_path / "t16.db"))
    # 用户库里分数最高的是 The Glow, Pt. 2；刚聊完的是 4.0 分的 Ceres
    _add_album(k, "rg-glow", GLOW, "The Microphones", 2001, stars=5.0,
               genres=["lo-fi", "indie folk"], dims={"production": -1},
               body="私密的人声和低保真质感")
    _add_album(k, "rg-ceres", CERES, CERES_ARTIST, 2013, stars=4.0,
               genres=["shoegaze", "dream pop", "noise pop"],
               dims={"production": 2}, body="像童话世界一样，非常有安全感")
    return k


# ---------------- 上下文与种子 ----------------

def test_generic_similar_request_uses_last_album_not_top_rated(kb):
    sess = {"last_album": {"title": CERES, "artist": CERES_ARTIST, "year": 2013,
                           "album_id": 2, "in_library": True,
                           "scene": ["shoegaze", "dream pop"]}}
    seed = identity.resolve(
        kb, None, "能给我推荐类似的专辑吗，童话风格的shoegaze", {}, sess)
    assert identity.status_of(seed) == "matched"
    assert seed["title"] == CERES
    assert seed["resolution"].get("from_session") is True
    assert seed["title"] != GLOW


def test_has_new_name_does_not_mistake_request_for_album_pair():
    assert identity._has_new_name("能给我推荐类似的专辑吗，童话风格的shoegaze", {}, {}) is False
    assert identity._has_new_name("推荐一个和 Rosalía 的 LUX 差不多的", {}, {}) is True
    assert identity._has_new_name("这张的制作有什么讲究？", {}, {}) is False


def test_parse_query_strips_request_framing_around_quoted_title():
    from src.music.resolver import parse_query
    q = parse_query("找几张和《Ceres & Calypso in the Deep Time》同路子的")
    assert q.title == CERES and not q.artist
    q2 = parse_query("推荐一个和 Rosalía 的 LUX 差不多的")
    assert q2.title == "LUX" and q2.artist == "Rosalía"


class FakeResolver:
    def __init__(self, verdicts):
        self.verdicts = verdicts

    def verify_candidate(self, title, artist="", year=None, type_hint=None):
        return dict(self.verdicts.get(title, {"verified": False, "reason": "not_in_catalog"}))


class SpyLLM:
    available = True

    def json(self, system, user, **kw):
        self.payloads.append((system, user))
        if "选片人" in system:
            return {"axes": ["厚音墙", "梦幻流行"],
                    "candidates": [{"title": "Dream Album", "artist": "Dream Band", "year": 2018,
                                    "shared": ["厚音墙", "梦幻流行"], "why": "同路",
                                    "confidence": 0.9, "scene": "dream pop"}]}
        return {"lead": "同路的一张。",
                "items": [{"index": 1, "intro": "一张。", "reason": "和种子同路。"}]}

    def __init__(self):
        self.payloads = []
        self.chat_messages = []

    def chat(self, messages, **kw):
        self.chat_messages.append(messages)
        return "模型画像：你偏爱厚音墙与梦幻旋律。"


def test_recommend_seeds_from_session_album_and_passes_request_hint(kb):
    sess = {"last_album": {"title": CERES, "artist": CERES_ARTIST, "year": 2013,
                           "album_id": 2, "in_library": True,
                           "scene": ["shoegaze", "dream pop"]}}
    llm = SpyLLM()
    ra = RecommendAgent(kb, llm, resolver=FakeResolver({
        "Dream Album": {"verified": True, "checked": True, "title": "Dream Album",
                        "artist": "Dream Band", "year": 2018, "genres": ["dream pop"],
                        "sources": [{"source": "musicbrainz", "external_id": "mb-d"}]}}))
    r = ra.run("能给我推荐类似的专辑吗，童话风格的shoegaze", {}, sess)
    assert r.data["anchor"]["title"] == CERES
    titles = [c["title"] for c in r.data.get("candidates", [])]
    assert "Dream Album" in titles
    rec_payload = next(u for s, u in llm.payloads if "选片人" in s)
    assert f"种子专辑：《{CERES}》{CERES_ARTIST}" in rec_payload
    assert "童话风格的shoegaze" in rec_payload
    assert f"种子专辑：《{GLOW}》" not in rec_payload
    assert "沿用会话里的上一张" in " ".join(t.get("digest", "") for t in r.trace)


def test_recommend_similar_request_without_context_asks_instead_of_top_rated(kb):
    ra = RecommendAgent(kb, None, resolver=FakeResolver({}))
    r = ra.run("能给我推荐类似的专辑吗，童话风格的shoegaze", {}, {})
    assert not r.data.get("candidates")
    assert "哪一张" in r.text
    assert "anchor" not in r.data, "没有上下文时不能悄悄拿最高分专辑顶替"


def test_session_last_album_survives_orchestrator_restart(kb, fake_catalog, monkeypatch):
    fake_catalog(FakeProvider("musicbrainz", [
        cand("musicbrainz", "rg-ceres", CERES, CERES_ARTIST, 2013,
             genres=["shoegaze", "dream pop"])]))
    empty = {"identity": {"title": "", "artist": "", "year": None}, "tracks": [],
             "reviews": [], "backgrounds": [], "sources": [], "missing": [], "cached": False}

    def _collect(kb_, target, focus="overview", **kw):
        return dict(empty, identity={"title": target.get("title"),
                                     "artist": target.get("artist"),
                                     "year": target.get("year")})

    monkeypatch.setattr(research_mod, "collect", _collect)
    orch = Orchestrator(kb, None)
    r1 = orch.dispatch(f"讲讲 {CERES_ARTIST} 的《{CERES}》", "s-ctx",
                       routed={"intent": "album_chat"})
    assert r1["reply"].data["facts"]["title"] == CERES
    saved = core.get_session_state(kb.conn, "s-ctx", "last_album")
    assert saved and saved["title"] == CERES

    # 模拟进程重启：新的 Orchestrator、内存 sessions 为空
    orch2 = Orchestrator(kb, None)
    r2 = orch2.dispatch("和我聊一聊这张专辑吧", "s-ctx", routed={"intent": "album_chat"})
    assert r2["reply"].data["facts"]["title"] == CERES
    assert orch2.sessions["s-ctx"]["last_album"]["title"] == CERES


# ---------------- 录入回执数据 ----------------

def test_ingest_reply_carries_structured_receipt(kb):
    r = IngestAgent(kb, None).run(
        f"听了《{CERES}》，4.0分，像童话世界一样，非常有安全感", {}, None, {})
    rec = r.data.get("receipt")
    assert rec and rec["kind"] == "ingest_receipt"
    assert rec["state"] in ("created", "refreshed")
    assert rec["title"] == CERES and rec["artist"] == CERES_ARTIST
    assert rec["stars"] == 4.0
    assert "shoegaze" in rec["genres"]
    assert rec["body"], "回执里应带上用户原话，前端卡片才有得展示"
    assert r.data["album_id"] and r.data["followups"]


# ---------------- 用户画像 ----------------

def test_profile_view_builds_sections_and_rule_summary(kb):
    d = profile_view.collect(kb)
    assert d["stats"]["albums"] == 2 and d["stats"]["reviews"] == 2
    assert any(g["genre"] == "shoegaze" for g in d["top_genres"])
    assert any(x["dim"] == "production" for x in d["dimensions"])
    assert "2 张专辑" in d["summary"]
    assert "高分最集中在" in d["summary"]
    assert any(g["genre"] in d["summary"] for g in d["top_genres"])
    assert "还没碰过" in d["summary"] or "方向" in d["summary"]


def test_profile_summary_handles_empty_library(tmp_path):
    k = KnowledgeBase(str(tmp_path / "empty.db"))
    d = profile_view.collect(k)
    assert d["stats"]["albums"] == 0
    assert "还是空的" in d["summary"]


def test_profile_narrative_uses_llm_and_feeds_stats(kb):
    llm = SpyLLM()
    d = profile_view.collect(kb)
    text = profile_view.narrative(llm, d)
    assert text == "模型画像：你偏爱厚音墙与梦幻旋律。"
    messages = llm.chat_messages[0]
    system = messages[0]["content"]
    user = messages[1]["content"]
    assert "用户画像" in system
    payload = json.loads(user)
    assert payload["stats"]["albums"] == 2
    assert payload["rule_summary"] == d["summary"]


def test_profile_api_offline_and_with_llm(kb, monkeypatch):
    import src.server as srv
    monkeypatch.setattr(srv, "kb", kb)
    got = srv.profile(refresh=True)
    assert got["ok"] is True and got["stats"]["albums"] == 2
    assert got["summary"]

    offline = type("Off", (), {"available": False})()
    monkeypatch.setattr(srv, "llm", offline)
    r0 = srv.profile_generate()
    assert r0["ok"] is True and r0["source"] == "rule"
    assert r0["narrative"] == r0["summary"]
    assert "离线" in r0["note"]

    monkeypatch.setattr(srv, "llm", SpyLLM())
    r1 = srv.profile_generate()
    assert r1["ok"] is True and r1["source"] == "llm"
    assert r1["narrative"].startswith("模型画像")


def test_router_keeps_followup_recommend_and_artist_pointer_in_context():
    from src.agent.router import route
    assert route(f"找几张和《{CERES}》同路子的", None)["intent"] == "recommend"
    assert route("能给我推荐类似的专辑吗，童话风格的shoegaze", None)["intent"] == "recommend"
    assert route("和我聊一聊这张专辑吧", None)["intent"] == "album_chat"
    assert route("介绍一下这张专辑的艺人Candy Claws", None)["intent"] == "artist_chat"
