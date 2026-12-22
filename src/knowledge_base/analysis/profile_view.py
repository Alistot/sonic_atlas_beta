"""用户画像视图：把偏好分析结果整理成前端可展示的结构 + 可读综述。

数据来源只有库里的事实与评价：`PreferenceAnalyzer.analyze()` 的统计、
`preference_memory` 的长期偏好。离线时用确定性规则写综述；
配置了 LLM 时再让模型基于同一份 JSON 写一段更自然的画像。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime

from ..extraction import prompts
from . import preference_memory as pm

_log = logging.getLogger(__name__)


def _dist(d: dict | None, n: int = 6) -> list[dict]:
    items = [(str(k), int(v)) for k, v in (d or {}).items() if k]
    items.sort(key=lambda kv: (-kv[1], kv[0]))
    return [{"name": k, "count": v} for k, v in items[:n]]


def _genres(rows) -> list[dict]:
    out = []
    for g in rows or []:
        out.append({"genre": g.genre, "albums": g.albums,
                    "avg_stars": round(g.avg_stars, 2) if g.avg_stars is not None else None,
                    "weighted": round(g.weighted, 2) if g.weighted is not None else None})
    return out


def collect(kb, refresh: bool = True) -> dict:
    """生成完整画像（结构化 + 规则综述）。`refresh=True` 时先重算推断型偏好。"""
    if refresh:
        try:
            pm.derive(kb.conn)
        except Exception:
            _log.warning("画像重算推断型偏好失败，沿用已有记录", exc_info=True)
    p = kb.analyzer.analyze()
    try:
        memories = pm.active(kb.conn)
    except Exception:
        _log.warning("读偏好记忆失败，画像不含长期偏好", exc_info=True)
        memories = []

    dims = [{"dim": d.dim, "dim_zh": d.dim_zh, "mentions": d.mentions,
             "avg_polarity": round(d.avg_polarity, 2)}
            for d in sorted(p.dims or [], key=lambda x: (-x.mentions, x.dim))]
    data = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "stats": {
            "albums": p.albums,
            "reviews": p.reviews,
            "avg_stars": p.avg_stars,
            "would_relisten_rate": p.would_relisten_rate,
        },
        "top_genres": _genres(p.decisive_genres),
        "avoid_genres": _genres(p.avoid_genres),
        "dimensions": dims,
        "decades": _dist(p.decades, 8),
        "countries": _dist(p.countries, 6),
        "languages": _dist(p.languages, 6),
        "praise_themes": list(p.praise_themes or [])[:6],
        "complaint_themes": list(p.complaint_themes or [])[:6],
        "taste_drift": list(p.taste_drift or [])[-8:],
        "unseen_genres": list(p.unseen_genres or [])[:10],
        "memories": [{
            "id": m.get("id"),
            "statement": m.get("statement") or "",
            "kind": m.get("kind") or "taste",
            "polarity": m.get("polarity") or 1,
            "basis": m.get("basis") or "inferred",
            "confidence": m.get("confidence"),
            "evidence_count": len(m.get("evidence_review_ids") or []),
        } for m in memories],
    }
    data["summary"] = summarize(data)
    return data


def summarize(d: dict) -> str:
    """确定性规则综述：没有任何模型时也能读。"""
    st = d.get("stats") or {}
    if not st.get("albums"):
        return "库还是空的。先记几张听过的专辑和评分，这里会按你的流派、维度偏好和再听意愿慢慢长出画像。"

    parts: list[str] = []
    p1 = f"你现在记了 {st.get('albums', 0)} 张专辑、{st.get('reviews', 0)} 条评价"
    if st.get("avg_stars") is not None:
        p1 += f"，平均给分 {st['avg_stars']:.2f} 星"
    if st.get("would_relisten_rate") is not None:
        p1 += f"，{round(st['would_relisten_rate'] * 100)}% 的评价愿意再听"
    p1 += "。"
    top = d.get("top_genres") or []
    if top:
        bits = []
        for g in top[:3]:
            rating = f"{g['avg_stars']:.1f}★" if g.get("avg_stars") is not None else "—"
            bits.append(f"{g['genre']}（{rating} / {g['albums']} 张）")
        p1 += "高分最集中在 " + "、".join(bits) + "。"
    parts.append(p1)

    p2 = ""
    av = d.get("avoid_genres") or []
    if av:
        p2 += "相对提不起劲的是 " + "、".join(
            f"{g['genre']}（{g['avg_stars']:.1f}★）" for g in av[:3]
            if g.get("avg_stars") is not None) + "。"
    dims = d.get("dimensions") or []
    if dims:
        pos = [x for x in dims if (x.get("avg_polarity") or 0) > 0.2][:2]
        neg = [x for x in dims if (x.get("avg_polarity") or 0) < -0.2][:2]
        if pos:
            p2 += "打分时明显吃「" + "、".join(x["dim_zh"] for x in pos) + "」这一套"
            p2 += "，" if neg or d.get("complaint_themes") else "。"
        if neg:
            p2 += "「" + "、".join(x["dim_zh"] for x in neg) + "」拖后腿时扣分很果断。"
    if not p2 and d.get("complaint_themes"):
        p2 = "你常挑剔的是：" + "；".join(d["complaint_themes"][:2]) + "。"
    if p2:
        parts.append(p2)

    p3 = ""
    if d.get("praise_themes"):
        p3 += "你会反复夸的是「" + "、".join(d["praise_themes"][:3]) + "」。"
    if d.get("memories"):
        p3 += f"目前有 {len(d['memories'])} 条有证据支撑的长期偏好，会参与推荐排序。"
    if d.get("unseen_genres"):
        p3 += "还没碰过的方向：" + "、".join(d["unseen_genres"][:5]) + "，想换口味可以从这里挑。"
    if not p3:
        p3 = "多记几条带原话的评价后，偏好记忆会自动归纳出更稳定的口味线索。"
    parts.append(p3)
    return "\n\n".join(parts)


def narrative(llm, data: dict) -> str:
    """让模型基于画像 JSON 写一段更自然的用户画像（只准引用输入里的事实）。"""
    payload = {k: data.get(k) for k in (
        "stats", "top_genres", "avoid_genres", "dimensions", "decades", "countries",
        "languages", "praise_themes", "complaint_themes", "taste_drift",
        "unseen_genres", "memories")}
    payload["rule_summary"] = data.get("summary")
    raw = llm.chat(
        [{"role": "system", "content": prompts.PROFILE_SUMMARY_SYSTEM},
         {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
        temperature=0.55, max_tokens=900)
    text = (raw or "").strip()
    if not text:
        raise RuntimeError("模型返回空画像")
    return text
