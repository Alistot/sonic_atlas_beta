"""偏好记忆（Preference Memory）：把多条评价里的稳定倾向归纳成长期偏好。

纪律：
- 一次对话里的说法只是对话内容，**不能**直接升级为长期偏好；
- `basis=inferred` 的偏好必须有 >=2 条评价作为证据，并保存 evidence_review_ids；
- 新评价会让旧偏好被修正：证据不再成立时自动降级为 dismissed（system）；
- 明确表达（basis=explicit）由用户写入，权重更高，可查看/修改/删除。

G20（Phase 5）边界语义：
- 幂等键是 origin_key（模板来源），不是 statement——用户改过措辞的偏好
  不会再生模板副本，证据更新落到原记录上；
- 用户手动 dismissed（dismissed_by='user'）的偏好不被 derive 复活；
- 极性翻转：旧方向不再被当前数据支持 → 立即 system dismissed（不再等
  "证据 <2 条"），同维度的新方向照常生成。
"""
from __future__ import annotations

import sqlite3
from collections import defaultdict
from statistics import mean

from albumdb import store as core
from ..models.review import DIM_ZH


def _effective_insights(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return core.effective_insight_rows(conn)


def _effective_genres(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return core.effective_genre_rows(conn)


def derive(conn: sqlite3.Connection) -> list[dict]:
    """按当前评价重算推断型偏好（幂等）。返回本次仍然成立的推断偏好语句列表。"""
    supported: dict[str, dict] = {}       # origin_key → upsert 参数

    def support(key: str, statement: str, kind: str, polarity: int,
                evidence: list[int], confidence: float | None = None) -> None:
        supported[key] = {"statement": statement, "kind": kind, "polarity": polarity,
                          "evidence": evidence, "confidence": confidence}

    # 1) 维度偏好：同一维度至少 2 条同向信号
    by_dim: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for r in _effective_insights(conn):
        by_dim[r["dim"]].append((int(r["polarity"]), int(r["review_id"])))
    for dim, vals in by_dim.items():
        zh = DIM_ZH.get(dim, dim)
        pos = [rid for p, rid in vals if p > 0]
        neg = [rid for p, rid in vals if p < 0]
        all_pol = [p for p, _ in vals]
        avg = mean(all_pol)
        if len(pos) >= 2 and avg >= 0.6:
            support(f"dim:{dim}:pos",
                    f"在「{zh}」上，做得好的专辑更容易拿到高分",
                    "taste", 1, sorted(set(pos)))
        if len(neg) >= 2 and avg <= -0.6:
            support(f"dim:{dim}:neg",
                    f"对「{zh}」的短板敏感，这一项弱会明显扣分",
                    "aversion", -1, sorted(set(neg)))

    # 2) 流派偏好：同一流派至少 2 条评价且均分明显偏高 / 偏低
    by_genre: dict[str, list[tuple[float, int]]] = defaultdict(list)
    for r in _effective_genres(conn):
        by_genre[(r["genre"] or "").strip()].append((float(r["rating"]), int(r["review_id"])))
    for genre, vals in by_genre.items():
        if not genre or len(vals) < 2:
            continue
        rats = [v for v, _ in vals]
        avg = mean(rats)
        rids = sorted({rid for _, rid in vals})
        conf = min(0.9, 0.5 + 0.1 * len(rids))
        if avg >= 4.1:
            support(f"genre:{genre}:pos",
                    f"偏爱「{genre}」这一路，同类专辑值得优先尝试",
                    "taste", 1, rids, conf)
        elif avg <= 3.0:
            support(f"genre:{genre}:neg",
                    f"对「{genre}」整体评价偏低，缺明确理由时不优先推荐",
                    "aversion", -1, rids, conf)

    # 3) Upsert：origin_key 为幂等键（G20），用户改过 statement 的原记录被更新
    for key, s in supported.items():
        core.add_preference_memory(
            conn, s["statement"], kind=s["kind"], polarity=s["polarity"],
            basis="inferred", confidence=s["confidence"],
            evidence=s["evidence"], status="active", origin_key=key)

    # 4) 清理：不再被支持的 active 推断偏好 → system dismissed。
    #    - 极性翻转在此处理：旧方向的 origin_key 不在 supported 里即降级
    #    - dismissed_by='user' 的已 dismissed 记录不被触碰（也不复活）
    for m in core.list_preference_memories(conn, include_dismissed=True):
        if m["basis"] != "inferred" or m["status"] != "active":
            continue
        key = m.get("origin_key") or f"stmt:{m['statement']}"
        if key in supported:
            continue
        core.update_preference_memory(conn, m["id"], status="dismissed",
                                      dismissed_by="system")
    conn.commit()
    return [{"kind": s["kind"], "statement": s["statement"]}
            for _, s in sorted(supported.items())]


def active(conn: sqlite3.Connection) -> list[dict]:
    return core.list_preference_memories(conn, status="active")


def positive_terms(conn: sqlite3.Connection) -> list[str]:
    return [m["statement"] for m in active(conn) if m["polarity"] > 0]


def negative_terms(conn: sqlite3.Connection) -> list[str]:
    return [m["statement"] for m in active(conn) if m["polarity"] < 0]
