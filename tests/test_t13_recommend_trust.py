"""推荐可信度（2.1）：候选经目录校验、反馈/负向偏好/跨流派探索进入排序。"""
import pytest

from albumdb import store as core
from src.agent import identity
from src.agent.recommend_agent import RecommendAgent
from src.knowledge_base.knowledge_base import KnowledgeBase
from src.knowledge_base.models.preference import (Candidate, GenreTaste,
                                                   PreferenceProfile)
from src.knowledge_base.models.review import ReviewDraft


@pytest.fixture()
def kb(tmp_path):
    k = KnowledgeBase(str(tmp_path / "t13.db"))
    for rg, title, artist, year, genre, stars in [
        ("rg-kida", "Kid A", "Radiohead", 2000, "art rock", 4.8),
        ("rg-ir", "In Rainbows", "Radiohead", 2007, "art rock", 4.5),
    ]:
        p = {"mb_rg_id": rg, "title": title, "title_norm": core.norm_title(title),
             "primary_type": "Album", "secondary_types": [], "release_year": year,
             "primary_country": "GB", "primary_language": "eng",
             "artist_display": artist, "artists": [{"name": artist}],
             "genres": [{"name": genre, "votes": 5}], "rating": None, "editions": []}
        aid, _ = core.upsert_album(k.conn, p)
        k.reviews.add(aid, ReviewDraft(stars=stars, body="好", dims={"production": 2}))
    return k


class FakeResolver:
    def __init__(self, verdicts):
        self.verdicts = verdicts
        self.calls = []

    def verify_candidate(self, title, artist="", year=None, type_hint=None):
        self.calls.append((title, artist))
        v = self.verdicts.get(title, {"verified": False, "reason": "not_in_catalog"})
        return dict(v)


def _cand(title, artist, shared, conf=0.9, genres=None, year=2020):
    c = Candidate(title=title, artist=artist, year=year, genres=genres or ["art pop"],
                  source="llm")
    c.breakdown = {"shared": shared, "confidence": conf, "why": "test", "scene": "art pop"}
    c.mb_rg_id = identity.rec_key({"title": title, "artist": artist})
    return c


def test_verify_keeps_catalog_confirmed_and_drops_fakes(kb):
    ra = RecommendAgent(kb, None, resolver=FakeResolver({
        "Real Album": {"verified": True, "checked": True, "title": "Real Album",
                       "artist": "Artist A", "year": 2021, "genres": ["art rock"],
                       "sources": [{"source": "musicbrainz", "external_id": "mb-1"}]},
        "Fake Album": {"verified": False, "checked": True, "reason": "not_in_catalog"},
    }))
    raw = [_cand("Real Album", "Artist A", ["艺术摇滚", "钢琴"]),
           _cand("Fake Album", "Nobody", ["艺术摇滚", "钢琴"])]
    kept, dropped, unverified = ra._verify(raw)
    assert [c.title for c in kept] == ["Real Album"]
    assert dropped == 1 and unverified == 0
    assert kept[0].year == 2021, "年份用目录事实回填"
    assert kept[0].genres == ["art rock"]
    assert kept[0].breakdown["verified"] is True


def test_verify_marks_unavailable_catalog_and_lowers_confidence(kb):
    ra = RecommendAgent(kb, None, resolver=FakeResolver({
        "Some Album": {"verified": None, "checked": False, "reason": "providers_unavailable"},
    }))
    raw = [_cand("Some Album", "Some Artist", ["艺术摇滚", "钢琴"], conf=0.9)]
    kept, dropped, unverified = ra._verify(raw)
    assert dropped == 0 and unverified == 1
    assert kept[0].breakdown["verified"] is None
    assert kept[0].breakdown["confidence"] < 0.9


def test_filter_drops_verified_false(kb):
    ra = RecommendAgent(kb, None)
    fake = _cand("Fake Album", "Nobody", ["艺术摇滚", "钢琴"])
    fake.breakdown["verified"] = False
    kept, dropped = ra._filter([fake], ["艺术摇滚", "钢琴"],
                               {"title": "Kid A", "artist": "Radiohead"}, set())
    assert kept == [] and dropped == 1


def test_filter_drops_rejected_candidate(kb):
    c = _cand("Rejected Album", "Artist R", ["艺术摇滚", "钢琴"])
    kb.log_recommendation(None, trigger="recommend", rank=1, score=0.5, breakdown={},
                          reason="x", mb_rg_id=c.mb_rg_id)
    kb.conn.execute("UPDATE rec_event SET user_action='rejected'")
    kb.conn.commit()
    ra = RecommendAgent(kb, None)
    kept, dropped = ra._filter([c], ["艺术摇滚", "钢琴"],
                               {"title": "Kid A", "artist": "Radiohead"}, set())
    assert kept == [] and dropped == 1


def test_rank_penalizes_negative_preference(kb):
    ra = RecommendAgent(kb, None)
    ra._taste = {"pos_terms": [], "neg_terms": ["对「噪音」敏感，这一项弱会明显扣分"],
                 "pos_dims": [], "neg_dims": ["energy"]}
    profile = PreferenceProfile(albums=2, reviews=2, avg_stars=4.5,
                                decisive_genres=[GenreTaste(genre="art rock", albums=2,
                                                            avg_stars=4.5, weighted=8.0)],
                                avoid_genres=[GenreTaste(genre="noise rock", albums=2,
                                                         avg_stars=2.5, weighted=2.0)])
    axes = ["艺术摇滚", "钢琴"]
    good = _cand("Good", "A", ["艺术摇滚", "钢琴"], genres=["art rock"])
    bad = _cand("Noisy", "B", ["艺术摇滚", "钢琴"], genres=["noise rock"])
    ctx = {"artists": {}, "genres": {"art rock"}}
    out = ra._rank([bad, good], axes, {"title": "Kid A", "artist": "Radiohead"}, profile, ctx)
    assert out[0].title == "Good"
    assert out[0].breakdown["negative_preference"] > out[1].breakdown["negative_preference"]


def test_rank_rewards_cross_genre_exploration(kb):
    ra = RecommendAgent(kb, None)
    ra._taste = {"pos_terms": [], "neg_terms": [], "pos_dims": [], "neg_dims": []}
    profile = PreferenceProfile(albums=2, reviews=2, avg_stars=4.5,
                                decisive_genres=[GenreTaste(genre="art rock", albums=2,
                                                            avg_stars=4.5, weighted=8.0)])
    axes = ["艺术摇滚", "钢琴"]
    known = _cand("Known", "A", ["艺术摇滚", "钢琴"], genres=["art rock"])
    explorer = _cand("Explorer", "B", ["艺术摇滚", "钢琴"], genres=["jazz fusion"])
    ctx = {"artists": {}, "genres": {"art rock"}}
    out = ra._rank([known, explorer], axes, {"title": "Kid A", "artist": "Radiohead"},
                   profile, ctx)
    by_title = {c.title: c for c in out}
    assert by_title["Explorer"].breakdown["exploration"] > by_title["Known"].breakdown["exploration"]
    assert "exploration" in by_title["Explorer"].breakdown


class FakeLLM:
    available = True

    def __init__(self):
        self.calls = []

    def json(self, system, user, **kw):
        self.calls.append(system[:40])
        if "选片人" in system:
            return {"axes": ["艺术摇滚", "钢琴"],
                    "candidates": [
                        {"title": "Real Album", "artist": "Artist A", "year": 2021,
                         "shared": ["艺术摇滚", "钢琴"], "why": "同一路", "confidence": 0.9,
                         "scene": "art pop"},
                        {"title": "Fake Album", "artist": "Nobody", "year": 2020,
                         "shared": ["艺术摇滚", "钢琴"], "why": "编的", "confidence": 0.95,
                         "scene": "art pop"}]}
        return {"lead": "这两张里只有一张真存在。",
                "items": [{"index": 1, "intro": "真实存在的专辑。", "reason": "和《Kid A》同坐标。"}]}

    def chat(self, messages, **kw):
        return self.calls.append("chat") or "ok"


def test_run_end_to_end_verifies_before_recommending(kb):
    ra = RecommendAgent(kb, FakeLLM(), resolver=FakeResolver({
        "Real Album": {"verified": True, "checked": True, "title": "Real Album",
                       "artist": "Artist A", "year": 2021, "genres": ["art rock"],
                       "sources": [{"source": "musicbrainz", "external_id": "mb-1"}]},
        "Fake Album": {"verified": False, "checked": True, "reason": "not_in_catalog"},
    }))
    r = ra.run("和 Radiohead 的《Kid A》类似的", {}, {})
    assert r.intent == "recommend"
    titles = [c["title"] for c in r.data.get("candidates", [])]
    assert titles == ["Real Album"], f"查无此片的候选不应进榜：{titles}"
    actions = [s["action"] for s in r.data["plan"]]
    assert "verify" in actions and actions.index("verify") < actions.index("filter")
    verify_step = next(s for s in r.data["plan"] if s["action"] == "verify")
    assert "剔除 1 张" in verify_step["result_digest"]
    cand = r.data["candidates"][0]
    assert cand["breakdown"]["verified"] is True
    for key in ("sonic_similarity", "taste_compatibility", "negative_preference",
                "exploration", "feedback"):
        assert key in cand["breakdown"]
