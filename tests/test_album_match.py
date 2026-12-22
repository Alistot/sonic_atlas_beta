"""身份识别 + "聊天不查 MusicBrainz" 的回归测试。

这几条对应一次真实事故：用户聊 Rosalía 的《LUX》，库里有一张 Disappears 的《Lux》，
旧逻辑按标题一撞就把整场对话锚到 2013 年那张后摇上，接着推了五张 post-rock / math rock。
所以这里守三条底线：
1. 同名不同艺人，不是库里那张；
2. 聊天链路一次都不能碰 MusicBrainz；
3. 新专辑必须先把 Pitchfork / RYM 端上来，取不到就直说。
"""
import pytest

from albumdb import store as core
from src.agent import chat_agent as chatmod
from src.agent import identity
from src.agent.chat_agent import ChatAgent
from src.agent.recommend_agent import RecommendAgent
from src.knowledge_base.knowledge_base import KnowledgeBase
from src.knowledge_base.models.preference import Candidate, GenreTaste, PreferenceProfile
from src.knowledge_base.models.review import ReviewDraft
from src.music import research as research_mod
from conftest import FakeProvider, cand

LUX_PAYLOAD = {"is_album": True, "artist": "Rosalía", "title": "LUX", "year": 2025,
               "scene": ["西语前卫流行", "弗拉门戈人声"], "confidence": 0.92}


def make_album(kb, rg, title, artist, genre="art pop", year=2013):
    p = {"mb_rg_id": rg, "title": title, "title_norm": core.norm_title(title),
         "primary_type": "Album", "secondary_types": [], "release_year": year,
         "primary_country": "ES", "primary_language": "spa",
         "artist_display": artist, "artists": [{"name": artist}],
         "genres": [{"name": genre, "votes": 5}], "rating": None, "editions": []}
    aid, _ = core.upsert_album(kb.conn, p)
    return aid


class FakeLLM:
    available = True

    def __init__(self, payload=None, chat_text="好。"):
        self.payload = payload
        self.chat_text = chat_text
        self.prompts: list[str] = []

    def json(self, system, user, **kw):
        self.prompts.append(user)
        return self.payload

    def chat(self, messages, **kw):
        self.prompts.append("\n".join(m["content"] for m in messages))
        return self.chat_text


@pytest.fixture()
def kb(tmp_path):
    """库里故意放一张 Disappears 的《Lux》：这就是当初认错的那张。"""
    k = KnowledgeBase(str(tmp_path / "id.db"))
    aid = make_album(k, "rg-lux-disappears", "Lux", "Disappears", "post-rock", 2013)
    k.reviews.add(aid, ReviewDraft(stars=4.0, body="失真压着旋律走，后半张有点重复"))
    other = make_album(k, "rg-kida", "Kid A", "Radiohead", "art rock", 2000)
    k.reviews.add(other, ReviewDraft(stars=4.8, body="留白控制得离谱，鼓在混音里退后半步"))
    rainbows = make_album(k, "rg-ir", "In Rainbows", "Radiohead", "art rock", 2007)
    k.reviews.add(rainbows, ReviewDraft(stars=4.5, body="鼓和贝斯很舒服，后半张有点发散"))
    return k


# ---------- 1. 同名不同艺人 ----------

def test_same_title_different_artist_is_not_library_hit(kb):
    assert kb.music.find_in_library("LUX")["id"], "不带艺人时，按标题仍能查到库内那张"
    assert kb.music.find_in_library("LUX", "Rosalía") is None, \
        "艺人不同就是不同的唱片，不能撞成 Disappears 的《Lux》"
    assert kb.music.find_in_library("LUX", "rosalia") is None, "重音/大小写也要能折叠"


def _rosalia_provider():
    return FakeProvider("musicbrainz", [
        cand("musicbrainz", "rg-lux-rosalia", "LUX", "Rosalía", 2025, genres=["西语前卫流行"]),
        cand("musicbrainz", "rg-lux-disappears", "Lux", "Disappears", 2013, genres=["post-rock"]),
    ])


def test_identity_keeps_artist_and_refuses_wrong_library_row(kb, fake_catalog):
    fake_catalog(_rosalia_provider())
    seed = identity.resolve(kb, None, "聊聊 Rosalía 的 LUX", {}, {})
    assert seed["artist"] == "Rosalía" and seed["title"] == "LUX"
    assert seed["in_library"] is False and seed["album_id"] is None


def test_identity_without_llm_still_reads_artist_before_de(kb, fake_catalog):
    fake_catalog(_rosalia_provider())
    seed = identity.resolve(kb, None, "聊聊 rosalia 的 LUX", {}, {})
    assert seed["artist"].lower().startswith("rosal")
    assert seed["artist_input"] == "rosalia", "规范化后的展示名之外要保留用户原文"
    assert seed["in_library"] is False, "艺人名抠出来了，就不该再认领库里那张 Lux"


def test_identity_pointer_uses_session(kb):
    sess = {"last_album": {"title": "LUX", "artist": "Rosalía", "year": 2025,
                           "album_id": None, "in_library": False, "scene": []}}
    seed = identity.resolve(kb, None, "这张的制作有什么讲究？", {}, sess)
    assert seed["title"] == "LUX" and seed["artist"] == "Rosalía"
    assert seed["source"] == "session"


# ---------- 2. 聊天链路不碰 MusicBrainz ----------

def test_chat_agent_has_no_mb_lookup():
    for name in ("_mb_lookup", "_mb_facts", "_edition_facts", "_tracklist", "_web_only_chat"):
        assert not hasattr(ChatAgent, name), f"{name} 属于 MusicBrainz 时代，早该删掉"


def test_album_chat_never_calls_musicbrainz(kb, monkeypatch, fake_catalog):
    """把 kb.music.mb 换成"一碰就炸"，聊完整轮仍然不炸，才算真的断了。"""
    fake_catalog(_rosalia_provider())
    monkeypatch.setattr(type(kb.music), "mb",
                        property(lambda self: (_ for _ in ()).throw(
                            AssertionError("聊天链路又去查 MusicBrainz 了"))))

    llm = FakeLLM(None, chat_text="这张是西语前卫流行……")
    r = ChatAgent(kb, llm).album_chat("聊聊 Rosalía 的 LUX", {}, {})
    assert r.data["facts"]["title"] == "LUX"
    assert r.data["facts"]["artist"] == "Rosalía"


# ---------- 3. 新专辑先给 Pitchfork / RYM ----------

EDITORIAL_RESEARCH = {
    "identity": {"title": "LUX", "artist": "Rosalía", "year": 2025, "type": "Album",
                 "genres": ["西语前卫流行"], "sources": ["musicbrainz"]},
    "tracks": [], "tracklist": "", "backgrounds": [], "missing": [], "cached": False,
    "sources": [{"title": "Pitchfork",
                 "url": "https://pitchfork.com/reviews/albums/rosalia-lux/"}],
    "reviews": [{"source": "Pitchfork",
                 "source_url": "https://pitchfork.com/reviews/albums/rosalia-lux/",
                 "content": "LUX 把弗拉门戈的声腔放进管弦乐与电子纹理里。",
                 "payload": {"score": "8.6", "bnm": True}}],
}


def test_new_album_feeds_research_into_prompt(kb, monkeypatch, fake_catalog):
    fake_catalog(_rosalia_provider())
    monkeypatch.setattr(research_mod, "collect", lambda *a, **k: EDITORIAL_RESEARCH)
    llm = FakeLLM(None, chat_text="Pitchfork 把它写成……")
    r = ChatAgent(kb, llm).album_chat("聊聊 Rosalía 的 LUX", {}, {})
    prompt = llm.prompts[-1]
    assert "Pitchfork" in prompt and "pitchfork.com" in prompt
    assert r.data["research"]["sources"][0]["url"].startswith("https://pitchfork.com")


def test_no_research_is_silent_not_confessed(kb, monkeypatch, fake_catalog):
    """取不到材料不再让模型声明——（无）就是没有，正文里不许出现检索自述。"""
    fake_catalog(_rosalia_provider())
    empty = {"identity": {}, "tracks": [], "reviews": [], "backgrounds": [],
             "sources": [], "missing": ["reviews"], "cached": False}
    monkeypatch.setattr(research_mod, "collect", lambda *a, **k: empty)
    llm = FakeLLM(None, chat_text="这两家的原文我没取到。\n\n这张是西语前卫流行。\n\n你先听哪段？")
    r = ChatAgent(kb, llm).album_chat("聊聊 Rosalía 的 LUX", {}, {})
    compose = next(x for x in llm.prompts if "【资料卡】" in x)
    assert "【资料卡】\n（无）" in compose
    assert "没取到" not in compose.split("【资料卡】")[0]
    assert r.data["research"]["sources"] == []
    assert "没取到" not in r.text and "西语前卫流行" in r.text


def test_library_album_skips_external_reviews(kb, monkeypatch):
    """库里已有的专辑不再外探乐评，直接用他自己的档案和共通点。"""
    captured = {}

    def _collect(kb_, target, focus="overview", **kw):
        captured.update(kw)
        return {"identity": {"title": "Kid A", "artist": "Radiohead", "year": 2000},
                "tracks": [], "reviews": [], "backgrounds": [], "sources": [], "missing": []}

    monkeypatch.setattr(research_mod, "collect", _collect)
    llm = FakeLLM(None, chat_text="这张你给过 4 分。")
    r = ChatAgent(kb, llm).album_chat("聊聊《Kid A》", {}, {})
    assert r.data["facts"]["in_library"] is True
    assert r.data["common"]["same_artist"], "库里应该有 Radiohead 的其他唱片"
    assert captured.get("include_reviews") is False


# ---------- 4. 推荐的硬过滤：坐标不重合的不要 ----------

def _cand(title, artist, shared, conf=0.9, scene="西语前卫流行"):
    c = Candidate(title=title, artist=artist, year=2020, genres=[scene], source="llm")
    c.breakdown = {"shared": shared, "confidence": conf, "why": "test", "scene": scene}
    return c


def test_filter_drops_candidates_without_axis_overlap(kb):
    ra = RecommendAgent(kb, None)
    axes = ["西语人声主导", "弗拉门戈声腔", "管弦乐与电子纹理"]
    raw = [_cand("MAGDALENE", "FKA twigs", ["人声位置", "电子纹理"]),
           _cand("Grow", "CHON", ["math rock", "器乐"])]
    kept, dropped = ra._filter(raw, axes, {"title": "LUX", "artist": "Rosalía"},
                               {core.norm_title(t) for t in kb.music.known_titles()})
    titles = [c.title for c in kept]
    assert "MAGDALENE" in titles
    assert "Grow" not in titles, "math rock 和弗拉门戈前卫流行没有任何坐标重合"
    assert dropped >= 1


def test_filter_never_recommends_a_library_album(kb):
    ra = RecommendAgent(kb, None)
    axes = ["后摇"]
    raw = [_cand("Lux", "Disappears", ["后摇"])]
    kept, _ = ra._filter(raw, axes, {"title": "LUX", "artist": "Rosalía"},
                         {core.norm_title(t) for t in kb.music.known_titles()})
    assert kept == [], "库里已有的专辑不该再被当成推荐"


def test_filter_drops_low_confidence(kb):
    ra = RecommendAgent(kb, None)
    raw = [_cand("Se Ve Desde Aquí", "Mabe Fratti", ["西语人声主导"], conf=0.3)]
    kept, _ = ra._filter(raw, ["西语人声主导"], {"title": "LUX", "artist": "Rosalía"}, set())
    assert kept == []


def test_rank_prefers_more_axis_overlap(kb):
    ra = RecommendAgent(kb, None)
    profile = PreferenceProfile(
        albums=2, reviews=2, avg_stars=4.4,
        decisive_genres=[GenreTaste(genre="art rock", albums=2, avg_stars=4.4, weighted=8.0)])
    axes = ["西语人声主导", "弗拉门戈声腔", "管弦乐与电子纹理"]
    a = _cand("A", "X", ["西语人声主导", "弗拉门戈声腔"])
    b = _cand("B", "Y", ["管弦乐与电子纹理"])
    ctx = {"artists": {}, "have_titles": set()}
    out = ra._rank([b, a], axes, {"title": "LUX", "artist": "Rosalía"}, profile, ctx)
    assert [c.title for c in out] == ["A", "B"]


# ---------- 5. 评价来源的验货 ----------

@pytest.mark.parametrize("hit, ok", [
    ("https://pitchfork.com/reviews/albums/rosalia-lux/", True),
    ("https://pitchfork.com/reviews/albums/disappears-lux/", False),
    # 收藏夹评论页：slug 里没有专辑，评的可能是别人的同名唱片
    ("https://rateyourmusic.com/collection/abc/reviews/16", False),
    ("https://rateyourmusic.com/release/album/rosalia/lux/", True),
])
def test_editorial_url_must_be_the_right_album_page(hit, ok):
    from src.agent.external import _url_ok
    assert _url_ok(hit, "LUX", "Rosalía") is ok
