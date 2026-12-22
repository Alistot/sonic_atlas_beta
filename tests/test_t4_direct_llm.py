"""聊天/推荐彻底改成"直接生成"之后的四条底线。

背景：用户明确要求聊天与推荐不再依赖 MusicBrainz / Tavily 生成内容——
聊新专辑先端 Pitchfork 或 RYM 的原文；推荐只沿种子专辑的坐标找，不从库里翻。
这里锁住四件最容易回退的事：

1. 推理型模型不能把预算全烧在 thinking 上（一次调用 4 秒 vs 34 秒的差别）；
2. 只押中一条坐标的候选不许进榜（Rosalía 被推 post-rock、日摇被推 synthwave 都是这么来的）；
3. 库里已有的专辑，聊天不许开头就交代"没取到乐评"；
4. Editorial 先抓 Pitchfork，命中就不再问 RYM（省一次外部往返）。
"""
import pytest

from src.agent import external, identity
from src.infrastructure.providers import editorial as editorial_impl
from src.agent import llm as llm_mod
from src.agent.chat_agent import ChatAgent
from src.agent.recommend_agent import RecommendAgent
from src.knowledge_base.models.preference import Candidate
from conftest import FakeProvider, cand


# ---------- 1. 结构化输出默认关推理，空了先关推理重试 ----------

def _bare_llm(monkeypatch, responses):
    obj = llm_mod.LLM.__new__(llm_mod.LLM)
    obj.provider, obj.model, obj.base_url = "openai", "m", "http://x"
    obj.calls, obj.last_error, obj.auth_failed, obj.endpoint_note = 0, None, False, None
    sent = []

    class _Resp:
        def __init__(self, payload):
            self.status_code = 200
            self._p = payload

        def json(self):
            return self._p

    def _post(payload, base=None):
        sent.append(payload)
        return _Resp(responses[len(sent) - 1])

    monkeypatch.setattr(obj, "_post", _post)
    return obj, sent


def test_json_call_disables_reasoning(monkeypatch):
    ok = {"choices": [{"message": {"content": '{"a":1}'}}]}
    llm, sent = _bare_llm(monkeypatch, [ok])
    assert llm.json("sys", "user", max_tokens=800) == {"a": 1}
    assert sent[0]["reasoning"] == {"enabled": False}


def test_empty_content_retries_with_reasoning_off(monkeypatch):
    """预算被 thinking 吃光、content 为空时，先关推理重来，而不是把预算翻五倍。"""
    burned = {"choices": [{"message": {"content": ""}}],
              "usage": {"completion_tokens_details": {"reasoning_tokens": 1200}}}
    ok = {"choices": [{"message": {"content": '{"b":2}'}}]}
    llm, sent = _bare_llm(monkeypatch, [burned, ok])
    assert llm.json("sys", "user", max_tokens=1200, think=True) == {"b": 2}
    assert len(sent) == 2
    assert sent[1]["reasoning"] == {"enabled": False}
    assert sent[1]["max_tokens"] == 1200      # 没有盲目放大预算


# ---------- 2. 一条坐标不算同轴 ----------

def _cand(title, artist, shared, conf=0.9):
    c = Candidate(title=title, artist=artist, year=2020, source="llm")
    c.breakdown = {"shared": shared, "confidence": conf}
    return c


def test_single_axis_match_is_dropped():
    seed = {"title": "834.194", "artist": "サカナクション"}
    axes = ["日语人声主导", "电子合成器织体", "精密录音制作", "四拍舞曲律动"]
    raw = [
        _cand("World World World", "ASIAN KUNG-FU GENERATION", ["日语人声主导", "精密录音制作"]),
        _cand("Ureshon!", "tricot", ["电子合成器织体", "四拍舞曲律动"]),
        _cand("the book", "LITE", ["精密录音制作"]),
        _cand("The Midnight", "The Midnight", ["电子合成器织体"]),   # 只沾一条：合成器流行
    ]
    kept, dropped = RecommendAgent(None, None)._filter(raw, axes, seed, set())
    titles = {c.title for c in kept}
    assert {"World World World", "Ureshon!"} <= titles
    assert "The Midnight" not in titles
    assert dropped >= 1


def test_same_artist_album_never_comes_back():
    seed = {"title": "LUX", "artist": "Rosalía"}
    axes = ["西语人声主导", "实验制作"]
    raw = [_cand("LUX", "Rosalía", ["西语人声主导", "实验制作"]),
           _cand("KicK iii", "Arca", ["西语人声主导", "实验制作"])]
    kept, _ = RecommendAgent(None, None)._filter(raw, axes, seed, set())
    assert [c.title for c in kept] == ["KicK iii"]


# ---------- 3. 库内专辑不拿"没取到乐评"开头 ----------

def test_in_library_chat_does_not_open_with_missing_review():
    """库内库外都一样：没有材料就只给（无），不让"没取到"成为素材。"""
    for in_lib in (True, False):
        block = ChatAgent._editorial_block(None, in_library=in_lib)
        assert block == "（无）"
        assert "没取到" not in block


# ---------- 4. Pitchfork 命中就不再问 RYM ----------

def test_pitchfork_hit_skips_rym(monkeypatch):
    def fake_pf(title, artist):
        return {"site": "Pitchfork", "url": "https://pitchfork.com/reviews/albums/x/",
                "score": "8.6", "bnm": True, "year": 2025,
                "summary": "Pitchfork 评分 8.6。", "excerpts": ["body"]}

    def boom(title, artist):
        raise AssertionError("Pitchfork 已经命中，不该再去问 RYM / Tavily")

    monkeypatch.setattr(external, "_pitchfork", fake_pf)
    monkeypatch.setattr(external, "_rym", boom)
    got = external.editorial("LUX", "Rosalía")
    assert got["provider"] == "Pitchfork"
    assert got["year"] == 2025


def test_rym_used_only_when_pitchfork_misses(monkeypatch):
    # 实现位于 infrastructure/providers/editorial.py（G5 依赖反转后迁移），
    # monkeypatch 必须打在实现模块上才能影响 editorial() 的内部调用
    monkeypatch.setattr(editorial_impl, "_pitchfork", lambda t, a: None)
    monkeypatch.setattr(editorial_impl, "_rym", lambda t, a: {
        "site": "RateYourMusic", "url": "https://rateyourmusic.com/release/album/x/y/",
        "summary": "评分 3.7/5", "excerpts": []})
    got = external.editorial("X", "Y")
    assert got["provider"] == "RateYourMusic"


# ---------- 5. 同名不同艺人：不许悄悄换成库里那张 ----------

class _LLM:
    available = True

    def __init__(self, payload):
        self.payload = payload

    def json(self, system, user, **kw):
        return self.payload


@pytest.fixture()
def kb(tmp_path):
    """库里放一张 Disappears 的《Lux》——就是当初被误认的那张。"""
    from albumdb import store as core
    from src.knowledge_base.knowledge_base import KnowledgeBase

    k = KnowledgeBase(str(tmp_path / "t4.db"))

    def add(rg, title, artist, year, genre):
        payload = {"mb_rg_id": rg, "title": title, "title_norm": core.norm_title(title),
                   "primary_type": "Album", "secondary_types": [], "release_year": year,
                   "primary_country": "US", "primary_language": "eng",
                   "artist_display": artist, "artists": [{"name": artist}],
                   "genres": [{"name": genre, "votes": 5}], "rating": None, "editions": []}
        return core.upsert_album(k.conn, payload)[0]

    add("rg-lux-disappears", "Lux", "Disappears", 2013, "post-rock")
    add("rg-kida", "Kid A", "Radiohead", 2000, "art rock")
    return k


def test_same_title_other_artist_is_not_the_library_row(kb, fake_catalog):
    """库里是 Disappears 的《Lux》，用户聊 Rosalía 的《LUX》→ 必须当成库外。"""
    fake_catalog(FakeProvider("musicbrainz", [
        cand("musicbrainz", "rg-lux-rosalia", "LUX", "Rosalía", 2025, genres=["西语前卫流行"]),
    ]))
    seed = identity.resolve(kb, None, "聊聊 Rosalía 的 LUX", {}, {})
    assert seed["artist"] == "Rosalía"
    assert seed["in_library"] is False
    assert seed["album_id"] is None


def test_same_artist_still_finds_library_row(kb):
    seed = identity.resolve(kb, None, "聊聊《Kid A》", {}, {})
    assert seed["in_library"] is True
    assert seed["album_id"]
