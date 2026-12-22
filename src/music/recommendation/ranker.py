"""纯确定性推荐排序（Phase 6，从 RecommendAgent._rank 抽出）。

铁律：纯函数——不查库、不调 LLM、不 import src.agent（依赖方向只允许 domain ← agent）。
给定 candidates / weights / taste_profile / feedback / seed_album → 输出确定性排序。

七项加权（沿用 config.REC_WEIGHTS，语义与旧 RecommendAgent._rank 完全一致）：
  sonic_similarity      与种子声音坐标（seed_album["axes"]）的折叠互相包含重合度
  taste_compatibility   主力流派命中 + 自己打过的分（stars/5）+ 偏好记忆正向特征
  novelty               艺人/流派是否已在库里见过（越没见过越高）
  negative_preference   负向偏好惩罚（避开的流派 + 记忆里点名的特征）
  exploration           跨流派探索（既不在库内流派词表也不是主力偏好 → 鼓励）
  confidence            候选置信度（breakdown.verified=None 会乘 REC_VERIFY.unverified_factor）
  feedback              历史反馈分（拒绝→0.05 等）。反馈要查库，由调用方算好
                        经 feedback 传入；键与候选的 mb_rg_id 对齐（缺省按
                        "llm:{fold artist}|{norm title}" 兜底，与 identity.rec_key 同形）。

mode（weights 整体替换）：在传入的 weights 上按 config.REC_MODE_MULTIPLIERS 乘系数，
再归一化（各项权重和恒为 1，保证分数尺度可比）：
  balanced     不乘（默认主线，与历史行为一致）
  exploration  提高 novelty/exploration、压低 taste_compatibility —— 多推没听过的路子
  production   提高 taste_compatibility/confidence、压低 novelty/exploration —— 求稳

输出：每条候选为输入 dict 的浅拷贝 + "score" + "score_breakdown"
（JSON 可序列化：每个评分项 {value, weight, contribution}，另带 negative_hits）。
排序键 (-score, title) 与旧实现一致；同一艺人最多保留 1 张（种子艺人也适用）。
"""
from __future__ import annotations

import re

from albumdb.util import fold, norm_title

from ... import config


def _axis_hits(shared: list[str], axes: list[str]) -> int:
    """shared 里每一条能否在 axes 里找到同一条坐标。

    两边都是模型自己写的字符串，通常只差几个字（"西语人声"vs"西语人声主导"），
    用折叠后的互相包含判定，不做严格相等——与旧 RecommendAgent._axis_hits 一致。
    """
    hits = 0
    folded = [fold(a) for a in axes if a]
    for s in shared:
        fs = fold(s)
        if not fs:
            continue
        if any(fs in a or a in fs for a in folded if a):
            hits += 1
    return hits


def mode_weights(weights: dict, mode: str) -> dict:
    """按 mode 乘 REC_MODE_MULTIPLIERS 倍率后归一化（和为 1）。"""
    scaled = {k: float(v) * float(config.REC_MODE_MULTIPLIERS.get(mode, {}).get(k, 1.0))
              for k, v in weights.items()}
    total = sum(scaled.values())
    if total <= 0:
        return {k: float(v) for k, v in weights.items()}
    return {k: v / total for k, v in scaled.items()}


def _negative_hits(cg: set[str], breakdown: dict, neg_terms: list[str],
                   avoid_genres: set[str]) -> int:
    """系统负向偏好：避开的流派 + 负向记忆里点名的特征（「」内关键词）。"""
    shared = [fold(x) for x in (breakdown.get("shared") or []) if x]
    scene = fold(breakdown.get("scene") or "")
    blob = " ".join(sorted(cg) + shared + [scene])
    if not blob.strip():
        return 0
    hits = 0
    for term in avoid_genres:
        if term and term in blob:
            hits += 1
    for st in neg_terms:
        m = re.search(r"「([^」]+)」", st)
        key = fold(m.group(1)) if m else fold(st)
        if key and len(key) >= 2 and key in blob:
            hits += 1
    return hits


def rank(candidates: list[dict], *, weights: dict, taste_profile: dict,
         feedback: dict, mode: str = "balanced",
         seed_album: dict | None = None) -> list[dict]:
    """确定性排序。输入/输出均为 dict（与 LLM 候选形状兼容），不修改调用方对象。

    taste_profile 需要的键（均由调用方查库/画像后整理好，本函数不做 IO）：
      top_genres / known_genres / known_artists / pos_terms / neg_terms / avoid_genres
    seed_album：{"title", "artist", "axes": [...]}；无 axes 时 sonic 取中性 0.5。
    """
    W = mode_weights(weights, mode)
    profile = taste_profile or {}
    top_genres = {fold(g) for g in (profile.get("top_genres") or []) if g}
    known_genres = {fold(g) for g in (profile.get("known_genres") or []) if g}
    known_artists = {fold(a) for a in (profile.get("known_artists") or []) if a}
    pos_terms = [t for t in (profile.get("pos_terms") or []) if t]
    neg_terms = [t for t in (profile.get("neg_terms") or []) if t]
    avoid_genres = {fold(g) for g in (profile.get("avoid_genres") or []) if g}
    seed = seed_album or {}
    axes = [a for a in (seed.get("axes") or []) if a]

    scored: list[dict] = []
    for c in candidates:
        c = dict(c)                      # 不改调用方的对象
        breakdown = c.get("breakdown") or {}
        shared = breakdown.get("shared") or []
        cg = {fold(g) for g in (c.get("genres") or []) if g}

        # 1) 与种子的声音坐标重合度
        sonic = _axis_hits(shared, axes) / max(1, len(axes)) if axes else 0.5

        # 2) 口味契合：流派命中 + 自己打过分 + 偏好记忆正向特征
        taste = 1.0 if (cg & top_genres) else 0.35
        stars = c.get("stars")
        if stars is not None:
            taste = max(taste, float(stars) / 5)
        pos_blob = " ".join(sorted(cg))
        for st in pos_terms:
            m = re.search(r"「([^」]+)」", st)
            key = fold(m.group(1)) if m else ""
            if key and len(key) >= 2 and key in pos_blob:
                taste = max(taste, 0.85)
        taste = min(1.0, taste)

        # 3) 新鲜度：库里见过的艺人/流派压半档
        known_artist = fold(c.get("artist") or "") in known_artists
        known_genre = bool(cg and cg <= known_genres)
        novelty = (0.5 if known_artist else 1.0) * (0.7 if known_genre else 1.0)

        # 4) 负向偏好
        neg_hits = _negative_hits(cg, breakdown, neg_terms, avoid_genres)
        negative_pref = max(0.0, 1.0 - 0.5 * neg_hits)

        # 5) 跨流派探索：既不在已知库流派，也不是主力偏好 → 鼓励
        exploration = 1.0 if (cg and not known_genre and not (cg & top_genres)) else 0.25

        # 6) 置信度：目录未核验（verified=None）按 unverified_factor 降权
        conf = float(breakdown.get("confidence") or 0.6)
        if breakdown.get("verified") is None:
            conf *= float(config.REC_VERIFY.get("unverified_factor", 0.55))

        # 7) 历史反馈：调用方查库后传入；键与 identity.rec_key 同形兜底
        key = c.get("mb_rg_id") or \
            "llm:" + (fold(c.get("artist") or "") or "?") + "|" + \
            (norm_title(c.get("title") or "") or "?")
        fb = float(feedback.get(key, 1.0))

        score = round(
            W["sonic_similarity"] * sonic +
            W["taste_compatibility"] * taste +
            W["novelty"] * novelty +
            W["negative_preference"] * negative_pref +
            W["exploration"] * exploration +
            W["confidence"] * conf +
            W["feedback"] * fb, 4)

        c["score"] = score
        c["score_breakdown"] = {
            "sonic_similarity": {"value": round(sonic, 3), "weight": W["sonic_similarity"],
                                 "contribution": round(W["sonic_similarity"] * sonic, 6)},
            "taste_compatibility": {"value": round(taste, 3), "weight": W["taste_compatibility"],
                                    "contribution": round(W["taste_compatibility"] * taste, 6)},
            "novelty": {"value": round(novelty, 3), "weight": W["novelty"],
                        "contribution": round(W["novelty"] * novelty, 6)},
            "negative_preference": {"value": round(negative_pref, 3), "weight": W["negative_preference"],
                                    "contribution": round(W["negative_preference"] * negative_pref, 6)},
            "negative_hits": neg_hits,
            "exploration": {"value": round(exploration, 3), "weight": W["exploration"],
                            "contribution": round(W["exploration"] * exploration, 6)},
            "confidence": {"value": round(conf, 3), "weight": W["confidence"],
                           "contribution": round(W["confidence"] * conf, 6)},
            "feedback": {"value": round(fb, 3), "weight": W["feedback"],
                         "contribution": round(W["feedback"] * fb, 6)},
        }
        scored.append(c)

    # 与旧实现一致的确定性排序：分高在前，同分按标题
    scored.sort(key=lambda x: (-x["score"], x.get("title") or ""))

    # 同一艺人的其他专辑最多留一张；种子艺人自己也最多一张
    picked, seen = [], {}
    for c in scored:
        key = fold(c.get("artist") or "")
        if key and seen.get(key, 0) >= 1:
            continue
        seen[key] = seen.get(key, 0) + 1
        picked.append(c)
    return picked
