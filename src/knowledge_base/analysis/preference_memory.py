"""偏好记忆（Preference Memory）：把多条评价里的稳定倾向归纳成长期偏好。

纪律：
- 一次对话里的说法只是对话内容，**不能**直接升级为长期偏好；
- `basis=inferred` 的偏好必须有 >=2 条评价作为证据，并保存 evidence_review_ids；
- 新评价会让旧偏好被修正：证据不再成立时自动降级为 dismissed；
- 明确表达（basis=explicit）由用户写入，权重更高，可查看/修改/删除。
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
    supported: set[tuple[str, str]] = set()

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
            st = f"在「{zh}」上，做得好的专辑更容易拿到高分"
            core.add_preference_memory(conn, st, kind="taste", polarity=1,
                                       basis="inferred", evidence=sorted(set(pos)))
            supported.add(("taste", st))
        if len(neg) >= 2 and avg <= -0.6:
            st = f"对「{zh}」的短板敏感，这一项弱会明显扣分"
            core.add_preference_memory(conn, st, kind="aversion", polarity=-1,
                                       basis="inferred", evidence=sorted(set(neg)))
            supported.add(("aversion", st))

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
        if avg >= 4.1:
            st = f"偏爱「{genre}」这一路，同类专辑值得优先尝试"
            core.add_preference_memory(conn, st, kind="taste", polarity=1,
                                       basis="inferred", evidence=rids, confidence=min(0.9, 0.5 + 0.1 * len(rids)))
            supported.add(("taste", st))
        elif avg <= 3.0:
            st = f"对「{genre}」整体评价偏低，缺明确理由时不优先推荐"
            core.add_preference_memory(conn, st, kind="aversion", polarity=-1,
                                       basis="inferred", evidence=rids, confidence=min(0.9, 0.5 + 0.1 * len(rids)))
            supported.add(("aversion", st))

    # 3) 证据失效清理：推断型偏好若已不再被支持，且现存证据少于 2 条 → dismissed
    existing_ids = core.all_review_ids(conn)
    for m in core.list_preference_memories(conn, include_dismissed=True):
        if m["basis"] != "inferred" or m["status"] != "active":
            continue
        if (m["kind"], m["statement"]) in supported:
            continue
        alive = [rid for rid in (m.get("evidence_review_ids") or []) if rid in existing_ids]
        if len(alive) < 2:
            core.update_preference_memory(conn, m["id"], status="dismissed")
    conn.commit()
    return [{"kind": k, "statement": s} for k, s in sorted(supported)]


def active(conn: sqlite3.Connection) -> list[dict]:
    return core.list_preference_memories(conn, status="active")


def positive_terms(conn: sqlite3.Connection) -> list[str]:
    return [m["statement"] for m in active(conn) if m["polarity"] > 0]


def negative_terms(conn: sqlite3.Connection) -> list[str]:
    return [m["statement"] for m in active(conn) if m["polarity"] < 0]
