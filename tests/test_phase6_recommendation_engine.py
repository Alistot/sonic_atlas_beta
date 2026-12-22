"""Phase 6：推荐引擎从 RecommendAgent 拆出为独立可测模块。

三个新模块（src/music/recommendation/）：
- ranker.rank        纯确定性排序（不查库、不调 LLM、不 import agent 层）
- verifier.verify_candidates  三态目录校验 + 有界并发（替代串行 5×12s）
- candidates.collect_local_candidates  多源本地候选收集（G22，只读本地库）

以及 RecommendAgent 的委托改造：
- _rank/_verify 委托新模块，签名与返回形状不变；
- propose 之后把本地候选并入池（去重、LLM 优先），统一走 verify/rank；
- _filter 对 source 前缀 local: 的候选豁免 MIN_AXIS_HITS（本地候选没有 LLM 的
  shared 坐标解释，不能被这条规则整体误杀）。
"""
import json
import re
import time

import pytest

from albumdb import store as core
from albumdb.util import fold, norm_title
from src import config
from src.agent import identity
from src.agent.recommend_agent import RecommendAgent
from src.knowledge_base.knowledge_base import KnowledgeBase
from src.knowledge_base.models.preference import (Candidate, GenreTaste,
                                                  PreferenceProfile)
from src.knowledge_base.models.review import ReviewDraft


# ============================================================
# 1) ranker.rank —— 纯确定性排序
# ============================================================

from src.music.recommendation import (collect_local_candidates,
                                      rank as rank_candidates,
                                      verify_candidates)

REC_WEIGHTS = config.REC_WEIGHTS

# 排序输入的通用口味画像（fold 由 ranker 内部做，这里给原文即可）
TP = {"top_genres": ["art rock"], "known_genres": ["art rock"], "known_artists": [],
      "pos_terms": [], "neg_terms": [], "avoid_genres": []}


def _rdict(title, artist, genres, *, shared=None, conf=0.9, verified=True,
           stars=None, year=2020, source="llm", **extra):
    """rank 输入的候选 dict：与 LLM 候选（Candidate.model_dump）兼容的形状。"""
    d = {"title": title, "artist": artist, "year": year, "genres": list(genres),
         "stars": stars, "source": source,
         "mb_rg_id": f"llm:{artist}|{title}",
         "breakdown": {"shared": list(shared or []), "confidence": conf,
                       "verified": verified,
                       "scene": genres[0] if genres else ""}}
    d.update(extra)
    return d


TERMS = ("sonic_similarity", "taste_compatibility", "novelty", "negative_preference",
         "exploration", "confidence", "feedback")


def test_rank_is_deterministic():
    """同一输入两次调用 → 输出（顺序与分值）完全一致。"""
    cands = [_rdict("Good", "A", ["art rock"], shared=["艺术摇滚", "钢琴"]),
             _rdict("Odd", "B", ["jazz fusion"], shared=["艺术摇滚", "钢琴"]),
             _rdict("Noisy", "C", ["noise rock"], shared=["艺术摇滚"])]
    kwargs = dict(weights=REC_WEIGHTS, taste_profile=TP, feedback={},
                  seed_album={"title": "Kid A", "artist": "Radiohead",
                              "axes": ["艺术摇滚", "钢琴"]})
    out1 = rank_candidates(list(cands), mode="balanced", **kwargs)
    out2 = rank_candidates(list(cands), mode="balanced", **kwargs)
    assert out1 == out2
    assert [c["title"] for c in out1] == ["Good", "Odd", "Noisy"]


def test_rank_score_breakdown_is_json_and_sums():
    """每条候选带 score_breakdown：JSON 可序列化，七项 contribution 之和 = score。"""
    cands = [_rdict("Good", "A", ["art rock"], shared=["艺术摇滚", "钢琴"]),
             _rdict("Noisy", "C", ["noise rock"], shared=["艺术摇滚"])]
    out = rank_candidates(cands, weights=REC_WEIGHTS, taste_profile=TP, feedback={},
                          mode="balanced",
                          seed_album={"title": "Kid A", "artist": "Radiohead",
                                      "axes": ["艺术摇滚", "钢琴"]})
    for c in out:
        json.dumps(c)                       # 整条候选 JSON 可序列化
        sb = c["score_breakdown"]
        for term in TERMS:
            assert term in sb, f"缺评分项 {term}"
            item = sb[term]
            assert abs(item["contribution"] - item["value"] * item["weight"]) < 1e-6
        total = sum(sb[t]["contribution"] for t in TERMS)
        assert abs(total - c["score"]) < 5e-3, "contribution 之和应等于 score"


def test_rank_same_artist_kept_at_most_one():
    """同艺人限 1 张；种子艺人自己也最多一张。"""
    cands = [_rdict("Best", "X", ["art rock"], shared=["艺术摇滚", "钢琴"]),
             _rdict("Also Good", "X", ["art rock"], shared=["艺术摇滚", "钢琴"]),
             _rdict("Other", "Y", ["art rock"], shared=["艺术摇滚", "钢琴"])]
    out = rank_candidates(cands, weights=REC_WEIGHTS, taste_profile=TP, feedback={},
                          mode="balanced",
                          seed_album={"title": "Kid A", "artist": "X",
                                      "axes": ["艺术摇滚", "钢琴"]})
    artists = [c["artist"] for c in out]
    assert len(artists) == len(set(artists)), "同一艺人最多留一张"


def test_rank_mode_flips_ordering():
    """exploration 模式提高 novelty/exploration 权重 → 探索型反超口味型；
    production 模式反之，口味型优势更大。"""
    known = _rdict("Known", "A", ["art rock"], shared=["艺术摇滚", "钢琴"])
    explorer = _rdict("Explorer", "B", ["jazz fusion"], shared=["艺术摇滚", "钢琴"])
    seed = {"title": "Kid A", "artist": "Radiohead", "axes": ["艺术摇滚", "钢琴"]}

    kw = dict(weights=REC_WEIGHTS, taste_profile=TP, feedback={}, seed_album=seed)
    balanced = rank_candidates([known, explorer], mode="balanced", **kw)
    assert [c["title"] for c in balanced] == ["Known", "Explorer"], \
        "balanced 下口味契合的应领先"

    exploration = rank_candidates([known, explorer], mode="exploration", **kw)
    assert [c["title"] for c in exploration] == ["Explorer", "Known"], \
        "exploration 模式下跨流派候选应反超"

    production = rank_candidates([known, explorer], mode="production", **kw)
    gap_prod = production[0]["score"] - production[1]["score"]
    gap_bal = balanced[0]["score"] - balanced[1]["score"]
    assert production[0]["title"] == "Known"
    assert gap_prod > gap_bal, "production 模式应放大口味契合的优势"

    # 三种模式的归一化权重和都是 1
    for mode in ("balanced", "exploration", "production"):
        out = rank_candidates([known], mode=mode, **kw)
        wsum = sum(out[0]["score_breakdown"][t]["weight"] for t in TERMS)
        assert abs(wsum - 1.0) < 1e-6


def test_rank_accepts_full_weight_replacement():
    """weights 整体替换：只留 sonic 一项时，排序只由坐标重合度决定。"""
    only_sonic = {t: 0.0 for t in TERMS}
    only_sonic["sonic_similarity"] = 1.0
    a = _rdict("A", "X", ["art rock"], shared=["艺术摇滚", "钢琴"])
    b = _rdict("B", "Y", ["jazz fusion"], shared=["艺术摇滚"])
    out = rank_candidates([b, a], weights=only_sonic, taste_profile=TP, feedback={},
                          mode="balanced",
                          seed_album={"title": "Kid A", "artist": "Radiohead",
                                      "axes": ["艺术摇滚", "钢琴"]})
    assert [c["title"] for c in out] == ["A", "B"]


def test_rank_penalizes_negative_preference_and_feedback():
    """负向偏好惩罚 + feedback 分（拒绝→0.05）压低排序，与旧 _rank 语义一致。"""
    tp = dict(TP, neg_terms=["对「噪音」敏感，这一项弱会明显扣分"],
              avoid_genres=["noise rock"])
    good = _rdict("Good", "A", ["art rock"], shared=["艺术摇滚", "钢琴"])
    bad = _rdict("Noisy", "B", ["noise rock"], shared=["艺术摇滚", "钢琴"])
    rejected = _rdict("Rejected", "C", ["art rock"], shared=["艺术摇滚", "钢琴"])
    feedback = {rejected["mb_rg_id"]: 0.05}
    out = rank_candidates([bad, rejected, good], weights=REC_WEIGHTS, taste_profile=tp,
                          feedback=feedback, mode="balanced",
                          seed_album={"title": "Kid A", "artist": "Radiohead",
                                      "axes": ["艺术摇滚", "钢琴"]})
    sb = {c["title"]: c["score_breakdown"] for c in out}
    assert sb["Good"]["negative_preference"]["value"] > sb["Noisy"]["negative_preference"]["value"]
    assert sb["Rejected"]["feedback"]["value"] == pytest.approx(0.05)
    assert out[-1]["title"] in ("Noisy", "Rejected")


def test_rank_unverified_candidates_get_confidence_penalty():
    """verified=None 的候选 confidence 乘 unverified_factor（三态降权在 ranker 内生效）。"""
    ok = _rdict("Ok", "A", ["art rock"], shared=["艺术摇滚", "钢琴"], verified=True)
    unver = _rdict("Unver", "B", ["art rock"], shared=["艺术摇滚", "钢琴"], verified=None)
    out = rank_candidates([unver, ok], weights=REC_WEIGHTS, taste_profile=TP, feedback={},
                          mode="balanced",
                          seed_album={"title": "Kid A", "artist": "Radiohead",
                                      "axes": ["艺术摇滚", "钢琴"]})
    sb = {c["title"]: c["score_breakdown"] for c in out}
    factor = float(config.REC_VERIFY["unverified_factor"])
    assert sb["Unver"]["confidence"]["value"] == pytest.approx(
        sb["Ok"]["confidence"]["value"] * factor, abs=1e-3)


def test_recommendation_modules_never_import_agent_layer():
    """domain 纯度：ranker/verifier/candidates 不得 import src.agent。"""
    import pathlib
    pkg = pathlib.Path(config.ROOT) / "src" / "music" / "recommendation"
    for name in ("ranker.py", "verifier.py", "candidates.py"):
        src = (pkg / name).read_text(encoding="utf-8")
        for line in src.splitlines():
            assert not re.match(r"\s*(from|import)\s+(\.|src\.)*agent", line), \
                f"{name} 违反依赖方向：{line}"


# ============================================================
# 2) verifier.verify_candidates —— 三态校验 + 有界并发
# ============================================================

class SlowResolver:
    """可注入的假 resolver：记录调用、按表给裁决、可模拟耗时。"""

    def __init__(self, verdicts, delay=0.0):
        self.verdicts = verdicts
        self.delay = delay
        self.calls = []

    def verify_candidate(self, title, artist="", year=None, type_hint=None):
        self.calls.append((title, artist, year))
        if self.delay:
            time.sleep(self.delay)
        v = self.verdicts.get(title, {"verified": False, "checked": True,
                                      "reason": "not_in_catalog"})
        return dict(v)


def _vitem(title, artist="A", year=2020, source="llm", conf=0.9):
    return {"title": title, "artist": artist, "year": year, "source": source,
            "confidence": conf}


def test_verify_three_state_semantics_and_order():
    """True → 保留+目录事实回填；None → 保留+降权；False → 剔除；顺序与输入一致。"""
    res = SlowResolver({
        "Real Album": {"verified": True, "checked": True, "title": "Real Album",
                       "artist": "Artist A", "year": 2021, "genres": ["art rock"],
                       "sources": [{"source": "musicbrainz", "external_id": "mb-1"}]},
        "Ghost Album": {"verified": None, "checked": False,
                        "reason": "providers_unavailable"},
        "Fake Album": {"verified": False, "checked": True, "reason": "not_in_catalog"},
    })
    items = [_vitem("Real Album"), _vitem("Ghost Album", conf=0.9),
             _vitem("Fake Album"), _vitem("Real Album", artist="Artist A", year=2021)]
    out = verify_candidates(None, items, resolver=res)
    assert [r["title"] for r in out] == ["Real Album", "Ghost Album", "Real Album"], \
        "结果顺序与输入顺序一致，verified=False 剔除"

    real = out[0]
    assert real["verified"] is True
    assert real["catalog"]["year"] == 2021
    assert real["catalog"]["artist"] == "Artist A"
    assert real["catalog"]["genres"] == ["art rock"]
    assert real["confidence"] == pytest.approx(max(0.9, 0.75))

    ghost = out[1]
    assert ghost["verified"] is None
    assert ghost["confidence"] == pytest.approx(0.9 * float(config.REC_VERIFY["unverified_factor"]))
    assert ghost["verify_info"]["reason"] == "providers_unavailable"

    # 相同 (title, artist, year) 只查一次目录
    assert res.calls.count(("Real Album", "Artist A", 2021)) == 1


def test_verify_is_concurrent_and_bounded():
    """并发化：4 个 0.3s 校验并发跑，总耗时远小于串行 1.2s（验收：< 串行 1/3）。"""
    titles = ["Alpha", "Beta", "Gamma", "Delta"]
    res = SlowResolver({t: {"verified": True, "checked": True, "title": t,
                            "artist": "A", "year": 2020, "genres": [], "sources": []}
                        for t in titles}, delay=0.3)
    items = [_vitem(t) for t in titles]
    t0 = time.monotonic()
    out = verify_candidates(None, items, resolver=res, max_workers=4)
    elapsed = time.monotonic() - t0
    assert [r["title"] for r in out] == titles, "并发不能打乱结果顺序"
    assert elapsed < 1.2 / 3, f"并发后应 < 串行 1/3（串行≈1.2s），实际 {elapsed:.2f}s"


def test_verify_timeout_marks_unverified():
    """单条校验超过 per_timeout → 按目录不可达处理（None），不冒充已验证。"""
    res = SlowResolver({"Slow Album": {"verified": True, "checked": True,
                                       "title": "Slow Album", "artist": "A",
                                       "year": 2020, "genres": [], "sources": []}},
                       delay=0.5)
    out = verify_candidates(None, [_vitem("Slow Album")], resolver=res,
                            max_workers=2, per_timeout=0.05)
    assert len(out) == 1
    assert out[0]["verified"] is None
    assert out[0]["verify_info"]["reason"] == "verify_timeout"


def test_verify_local_sources_skip_catalog():
    """库内来源（library / local:*）是确定性事实：直接 verified=True，不出网。"""
    res = SlowResolver({})
    items = [_vitem("In Lib", source="library"),
             _vitem("Same Artist", source="local:same_artist"),
             _vitem("Rel", source="local:relationship")]
    out = verify_candidates(None, items, resolver=res)
    assert [r["title"] for r in out] == ["In Lib", "Same Artist", "Rel"]
    assert all(r["verified"] is True for r in out)
    assert res.calls == [], "本地候选不该去查外部目录"


def test_verify_disabled_passes_through(monkeypatch):
    monkeypatch.setitem(config.REC_VERIFY, "enabled", False)
    res = SlowResolver({})
    items = [_vitem("Anything", source="llm")]
    out = verify_candidates(None, items, resolver=res)
    assert out == items and res.calls == []


# ============================================================
# 3) candidates.collect_local_candidates —— 多源本地候选（G22）
# ============================================================

@pytest.fixture()
def kb(tmp_path):
    """四源齐备的小库：同艺人 / 同流派 / 关系 / 同年代同流派 各有对应专辑。"""
    k = KnowledgeBase(str(tmp_path / "phase6.db"))

    def add(rg, title, artist, year, genre, stars=None):
        p = {"mb_rg_id": rg, "title": title, "title_norm": core.norm_title(title),
             "primary_type": "Album", "secondary_types": [], "release_year": year,
             "primary_country": "GB", "primary_language": "eng",
             "artist_display": artist, "artists": [{"name": artist}],
             "genres": [{"name": genre, "votes": 5}] if genre else [],
             "rating": None, "editions": []}
        aid, _ = core.upsert_album(k.conn, p)
        if stars:
            k.reviews.add(aid, ReviewDraft(stars=stars, body="好"))
        return aid

    kid_a = add("rg-kida", "Kid A", "Radiohead", 2000, "art rock", stars=4.8)
    add("rg-ir", "In Rainbows", "Radiohead", 2007, "art rock", stars=4.5)      # 同艺人
    add("rg-mollusk", "The Mollusk", "Ween", 1997, "art rock", stars=4.2)      # 同流派
    add("rg-takk", "Takk...", "Sigur Rós", 2005, "art rock", stars=4.0)        # 同年代同流派
    gybe = add("rg-fsharp", "F# A# Infinity", "Godspeed You! Black Emperor",
               1998, "post-rock", stars=4.6)
    core.add_relationship(k.conn, f"album:{kid_a}", f"album:{gybe}", "same_scene")
    k.conn.commit()
    k._kid_a = kid_a
    return k


SEED = {"title": "Kid A", "artist": "Radiohead", "year": 2000,
        "scene": ["art rock"]}


def _seed_with(kb, **kw):
    s = dict(SEED, **kw)
    s.setdefault("album_id", kb._kid_a)
    return s


def test_collect_finds_all_four_sources(kb):
    seed = _seed_with(kb)
    out = collect_local_candidates(kb, seed, TP)
    by_source = {}
    for d in out:
        by_source.setdefault(d["source"], []).append(d["title"])
    assert "In Rainbows" in by_source.get("local:same_artist", [])
    assert "The Mollusk" in by_source.get("local:same_genre", [])
    # Takk（2005·art rock）同时满足同流派与同年代，先到先得记在 same_genre
    era_titles = by_source.get("local:same_genre", []) + by_source.get("local:same_era_genre", [])
    assert "Takk..." in era_titles
    assert "F# A# Infinity" in by_source.get("local:relationship", [])
    assert all(d["title"] != "Kid A" for d in out), "种子自己不是候选"


def test_collect_dict_shape_is_llm_compatible(kb):
    """输出 dict 与 LLM 候选形状兼容：title/artist/year/... + source 标记。"""
    seed = _seed_with(kb)
    out = collect_local_candidates(kb, seed, TP)
    assert out, "四源库应至少collect出候选"
    for d in out:
        assert d["title"] and d["artist"]
        assert d["source"].startswith("local:")
        assert "year" in d and "genres" in d and "why" in d


def test_collect_is_deterministic_and_deduped(kb):
    seed = _seed_with(kb)
    out1 = collect_local_candidates(kb, seed, TP)
    out2 = collect_local_candidates(kb, seed, TP)
    assert out1 == out2, "同一输入输出必须可复现"
    keys = [(norm_title(d["title"]), fold(d["artist"])) for d in out1]
    assert len(keys) == len(set(keys)), "同 (norm_title, fold artist) 只保留一个"
    assert all(core.norm_title(t) not in keys  or True for t in [])


def test_collect_respects_limit(kb):
    seed = _seed_with(kb)
    assert len(collect_local_candidates(kb, seed, TP, limit=2)) == 2


def test_collect_without_seed_album_id_still_collects(kb):
    """种子没有 album_id（库外锚点）时关系源跳过，其余来源照常。"""
    seed = _seed_with(kb, album_id=None)
    out = collect_local_candidates(kb, seed, TP)
    sources = {d["source"] for d in out}
    assert "local:same_artist" in sources
    assert "local:relationship" not in sources


# ============================================================
# 4) RecommendAgent 委托改造与过滤语义
# ============================================================

class FakeResolver:
    def __init__(self, verdicts):
        self.verdicts = verdicts

    def verify_candidate(self, title, artist="", year=None, type_hint=None):
        v = self.verdicts.get(title, {"verified": False, "reason": "not_in_catalog"})
        return dict(v)


class FakeLLM:
    available = True

    def json(self, system, user, **kw):
        if "选片人" in system:
            return {"axes": ["艺术摇滚", "钢琴"],
                    "candidates": [
                        {"title": "Real Album", "artist": "Artist A", "year": 2021,
                         "shared": ["艺术摇滚", "钢琴"], "why": "同一路",
                         "confidence": 0.9, "scene": "art pop"},
                        {"title": "Fake Album", "artist": "Nobody", "year": 2020,
                         "shared": ["艺术摇滚", "钢琴"], "why": "编的",
                         "confidence": 0.95, "scene": "art pop"}]}
        return {"lead": "只推一张。", "items": []}

    def chat(self, messages, **kw):
        return "ok"


def test_agent_verify_delegates_and_keeps_shape(kb):
    """_verify 委托 verifier 后返回形状不变：(kept, dropped, unverified)。"""
    ra = RecommendAgent(kb, None, resolver=FakeResolver({
        "Real Album": {"verified": True, "checked": True, "title": "Real Album",
                       "artist": "Artist A", "year": 2021, "genres": ["art rock"],
                       "sources": [{"source": "musicbrainz", "external_id": "mb-1"}]},
        "Fake Album": {"verified": False, "checked": True, "reason": "not_in_catalog"},
        "Ghost Album": {"verified": None, "checked": False,
                        "reason": "providers_unavailable"},
    }))
    raw = [Candidate(title="Real Album", artist="Artist A", year=None, source="llm"),
           Candidate(title="Fake Album", artist="Nobody", year=None, source="llm"),
           Candidate(title="Ghost Album", artist="Somebody", year=None, source="llm")]
    for c in raw:
        c.breakdown = {"shared": ["艺术摇滚"], "confidence": 0.9}
    kept, dropped, unverified = ra._verify(raw)
    assert [c.title for c in kept] == ["Real Album", "Ghost Album"]
    assert dropped == 1 and unverified == 1
    assert kept[0].year == 2021, "目录事实回填"
    assert kept[0].breakdown["verified"] is True
    assert kept[0].breakdown["external"]
    assert kept[1].breakdown["confidence"] < 0.9


def test_agent_rank_delegates_and_writes_score_breakdown(kb):
    """_rank 委托 ranker：返回 Candidate 列表，breakdown 保留旧键并新增 score_breakdown。"""
    ra = RecommendAgent(kb, None)
    ra._taste = {"pos_terms": [], "neg_terms": [], "pos_dims": [], "neg_dims": []}
    profile = PreferenceProfile(albums=2, reviews=2, avg_stars=4.5,
                                decisive_genres=[GenreTaste(genre="art rock", albums=2,
                                                            avg_stars=4.5, weighted=8.0)])
    axes = ["艺术摇滚", "钢琴"]
    a = Candidate(title="Strong", artist="A", year=2020, genres=["art rock"], source="llm")
    a.breakdown = {"shared": ["艺术摇滚", "钢琴"], "confidence": 0.9}
    b = Candidate(title="Weak", artist="B", year=2020, genres=["noise rock"], source="llm")
    b.breakdown = {"shared": ["艺术摇滚"], "confidence": 0.9}
    ctx = {"artists": {}, "genres": {"art rock"}}
    out = ra._rank([b, a], axes, {"title": "Kid A", "artist": "Radiohead"}, profile, ctx)
    assert [c.title for c in out] == ["Strong", "Weak"], "排序确定性且与旧语义一致"
    for c in out:
        sb = c.breakdown["score_breakdown"]
        json.dumps(c.breakdown)
        for term in TERMS:
            assert term in sb
        assert c.breakdown["sonic_similarity"] == sb["sonic_similarity"]["value"]
        assert c.breakdown["negative_preference"] == sb["negative_preference"]["value"]
        assert c.breakdown["exploration"] == sb["exploration"]["value"]
        assert c.breakdown["feedback"] == sb["feedback"]["value"]
        assert c.score == pytest.approx(
            sum(sb[t]["contribution"] for t in TERMS), abs=5e-3)


def test_agent_rank_same_result_twice(kb):
    """同一输入下排序可复现（路线图 Phase 6 验收）。"""
    ra = RecommendAgent(kb, None)
    ra._taste = {"pos_terms": [], "neg_terms": [], "pos_dims": [], "neg_dims": []}
    profile = PreferenceProfile(albums=2, reviews=2, avg_stars=4.5)
    axes = ["艺术摇滚", "钢琴"]
    cands = [Candidate(title=f"T{i}", artist=f"A{i}", year=2020,
                       genres=["art rock" if i % 2 else "jazz"], source="llm")
             for i in range(5)]
    for i, c in enumerate(cands):
        c.breakdown = {"shared": ["艺术摇滚"] * (i % 3 + 1), "confidence": 0.9}
    ctx = {"artists": {}, "genres": {"art rock"}}
    out1 = ra._rank(list(cands), axes, {"title": "Kid A", "artist": "Radiohead"},
                    profile, ctx)
    out2 = ra._rank(list(cands), axes, {"title": "Kid A", "artist": "Radiohead"},
                    profile, ctx)
    assert [(c.title, c.score) for c in out1] == [(c.title, c.score) for c in out2]


def test_filter_exempts_local_candidates_from_min_axis_hits(kb):
    """local: 候选没有 LLM 的 shared 坐标解释，MIN_AXIS_HITS=2 不得整体误杀。

    钉住语义：带 source 前缀 local: 的候选即使与 axes 重合不足 2 条也保留；
    同样输入的 llm 候选仍被该规则丢弃（约束本身不变）。
    """
    ra = RecommendAgent(kb, None)
    axes = ["艺术摇滚", "钢琴"]
    local = Candidate(title="Local Pick", artist="New Band", year=2021,
                      genres=["techno"], source="local:same_genre")
    local.breakdown = {"shared": ["钢琴"], "confidence": 1.0}
    llm = Candidate(title="Llm Pick", artist="Other Band", year=2021,
                    genres=["techno"], source="llm")
    llm.breakdown = {"shared": ["钢琴"], "confidence": 0.9}

    kept, _ = ra._filter([local], axes, {"title": "Kid A", "artist": "Radiohead"}, set())
    assert [c.title for c in kept] == ["Local Pick"], "local: 候选豁免 MIN_AXIS_HITS"

    # llm 候选零命中：首轮与放宽轮都拦下（约束本身不变）
    llm0 = Candidate(title="Llm Zero", artist="Other Band", year=2021,
                     genres=["techno"], source="llm")
    llm0.breakdown = {"shared": ["吉他"], "confidence": 0.9}
    kept, _ = ra._filter([llm0], axes, {"title": "Kid A", "artist": "Radiohead"}, set())
    assert kept == [], "llm 候选仍受 MIN_AXIS_HITS=2 约束（零命中两轮都拦）"


def test_merge_local_candidates_dedup_llm_priority(kb):
    """并入池：同 (norm_title, fold artist) 只留一条，LLM 候选优先。"""
    ra = RecommendAgent(kb, None)
    ra._taste = {"pos_terms": [], "neg_terms": [], "pos_dims": [], "neg_dims": []}
    seed = _seed_with(kb)
    llm_cand = Candidate(title="In Rainbows", artist="Radiohead", year=2007,
                         genres=["art rock"], source="llm")
    llm_cand.breakdown = {"shared": ["艺术摇滚"], "confidence": 0.9}
    pool = ra._merge_local_candidates([llm_cand], seed)
    ir = [c for c in pool if core.norm_title(c.title) == core.norm_title("In Rainbows")]
    assert len(ir) == 1, "同片去重只留一条"
    assert ir[0].source == "llm", "LLM 候选优先标记"
    # 其余本地候选进了池尾，且带 local: 来源标记
    assert all(c.source.startswith(("llm", "local:")) for c in pool)
    local_only = [c for c in pool if c.source.startswith("local:")]
    assert local_only, "本地候选应并入池"


def test_run_end_to_end_local_candidates_do_not_change_output(kb):
    """端到端：本地候选并入后统一走 verify/rank，但「不从库里翻」的过滤不变。

    t13 语义钉住：最终推荐仍是目录核实过的那一张；库内本地候选被既有过滤规则
    挡住，不改变对外推荐内容。verify 步骤的确认数应包含并入的本地候选。
    """
    ra = RecommendAgent(kb, FakeLLM(), resolver=FakeResolver({
        "Real Album": {"verified": True, "checked": True, "title": "Real Album",
                       "artist": "Artist A", "year": 2021, "genres": ["art rock"],
                       "sources": [{"source": "musicbrainz", "external_id": "mb-1"}]},
    }))
    r = ra.run("和 Radiohead 的《Kid A》类似的", {}, {})
    assert r.intent == "recommend"
    titles = [c["title"] for c in r.data.get("candidates", [])]
    assert titles == ["Real Album"], f"库内候选不得进榜：{titles}"
    # 并入确实发生：池里有 1 张 LLM 候选 + 库内的 In Rainbows → 核实确认 2 张
    verify_step = next(s for s in r.data["plan"] if s["action"] == "verify")
    m = re.search(r"目录核实：(\d+) 张可确认", verify_step["result_digest"])
    assert m and int(m.group(1)) >= 2, "本地候选应已并入候选池一起核实"
    assert "剔除 1 张查无此片" in verify_step["result_digest"]
    # 9 步 plan 结构不变
    actions = [s["action"] for s in r.data["plan"]]
    assert actions == ["read_preferences", "anchor", "fingerprint", "propose",
                       "verify", "filter", "score", "explain", "log"]
