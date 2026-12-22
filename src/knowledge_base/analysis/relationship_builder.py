"""语义记忆层：从库内确定性事实规则化生成 music_relationship（审计 G19）。

纪律：
- 关系只能来自确定性事实（同艺人、同流派强评分、推荐共现），**绝不靠 LLM 编造**；
- confidence 是按证据数推导的确定性 0-1 值，不随机、不模型生成；
- 幂等：重复调用 build_relationships 不产生重复行（依赖表上
  UNIQUE(source_entity, target_entity, relationship_type) 约束 + 先查后插）；
- 只读查询既有事实表（album/artist/album_artist/album_genre/review/rating/rec_event），
  写入复用 albumdb/repositories/relationships.add_relationship 的 upsert；
- 生成器失败由调用方 try/except 兜底，不得影响其他功能。

实体命名：专辑实体用 ``album:<album_id>``，与库内行一一对应、可追溯。
"""
from __future__ import annotations

import sqlite3
from collections import defaultdict

from albumdb.repositories.relationships import add_relationship

# 评分达到 5 星制的 4.0（即归一化 0.8）算"强评分"
STRONG_RATING_NORM = 0.8
SAME_ARTIST_CONFIDENCE = 0.9


def _entity(album_id: int) -> str:
    return f"album:{album_id}"


def _strong_album_ids(conn: sqlite3.Connection) -> set[int]:
    """强评分专辑集合：未被改口串链覆盖的 review.rating >= 4.0/5，
    或 rating 表 score_norm >= 0.8（score_norm 本身就是 0..1 归一值）。"""
    rows = conn.execute(
        """SELECT r.album_id AS aid, MAX(r.rating / r.rating_scale) AS norm
             FROM review r
            WHERE r.album_id IS NOT NULL AND r.rating IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM review x WHERE x.supersedes_id = r.id)
            GROUP BY r.album_id""")
    strong = {int(row["aid"]) for row in rows if row["norm"] >= STRONG_RATING_NORM}
    rows = conn.execute(
        """SELECT album_id, MAX(score_norm) AS norm FROM rating
            WHERE album_id IS NOT NULL GROUP BY album_id""")
    strong |= {int(row["album_id"]) for row in rows if row["norm"] >= STRONG_RATING_NORM}
    return strong


def _same_artist_candidates(conn: sqlite3.Connection) -> list[tuple]:
    rows = conn.execute(
        """SELECT DISTINCT aa1.album_id AS a, aa2.album_id AS b
             FROM album_artist aa1
             JOIN album_artist aa2
               ON aa1.artist_id = aa2.artist_id AND aa1.album_id < aa2.album_id""")
    return [(f"album:{r['a']}", f"album:{r['b']}", "same_artist",
             "rule:same_artist", SAME_ARTIST_CONFIDENCE) for r in rows]


def _same_genre_candidates(conn: sqlite3.Connection,
                           strong: set[int]) -> list[tuple]:
    """同流派内强评分专辑两两配对；confidence = 流派内强评分占比（证据比例）。"""
    genre_albums: dict[int, set[int]] = defaultdict(set)
    for r in conn.execute("SELECT album_id, genre_id FROM album_genre"):
        genre_albums[int(r["genre_id"])].add(int(r["album_id"]))
    out: list[tuple] = []
    for gid in sorted(genre_albums):
        albums = genre_albums[gid]
        hits = sorted(albums & strong)
        if len(hits) < 2:
            continue
        conf = round(len(hits) / len(albums), 2)
        for i in range(len(hits)):
            for j in range(i + 1, len(hits)):
                out.append((_entity(hits[i]), _entity(hits[j]),
                            "same_genre_strong", "rule:same_genre_strong", conf))
    return out


def _co_recommended_candidates(conn: sqlite3.Connection) -> list[tuple]:
    """同一 session 内被一起推荐过的库内专辑对；证据 = 共现 session 数。"""
    session_albums: dict[str, set[int]] = defaultdict(set)
    for r in conn.execute(
            """SELECT DISTINCT session_id, album_id FROM rec_event
                WHERE session_id IS NOT NULL AND album_id IS NOT NULL"""):
        session_albums[str(r["session_id"])].add(int(r["album_id"]))
    pair_sessions: dict[tuple[int, int], int] = defaultdict(int)
    for albums in session_albums.values():
        ids = sorted(albums)
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                pair_sessions[(ids[i], ids[j])] += 1
    out: list[tuple] = []
    for (a, b), n in sorted(pair_sessions.items()):
        conf = min(1.0, round(0.2 * n, 2))
        out.append((_entity(a), _entity(b), "co_recommended",
                    "rule:co_recommended", conf))
    return out


def build_relationships(conn: sqlite3.Connection) -> dict:
    """从确定性事实生成 music_relationship，返回 {created, updated, skipped}。

    created = 本次新插入；updated = 已存在但证据变化、刷新了 confidence；
    skipped = 已存在且证据未变（无需写入）。重复调用时 created/updated 归零。
    """
    strong = _strong_album_ids(conn)
    candidates = sorted(
        _same_artist_candidates(conn)
        + _same_genre_candidates(conn, strong)
        + _co_recommended_candidates(conn))

    existing = {(r["source_entity"], r["target_entity"], r["relationship_type"]):
                r["confidence"]
                for r in conn.execute("SELECT * FROM music_relationship")}
    stats = {"created": 0, "updated": 0, "skipped": 0}
    for se, te, rt, source, conf in candidates:
        key = (se, te, rt)
        old = existing.get(key)
        if old is None:
            add_relationship(conn, se, te, rt, source=source, confidence=conf)
            existing[key] = conf
            stats["created"] += 1
        elif old is None or abs((old or 0.0) - conf) > 1e-9:
            add_relationship(conn, se, te, rt, source=source, confidence=conf)
            existing[key] = conf
            stats["updated"] += 1
        else:
            stats["skipped"] += 1
    return stats


def refresh_relationships(kb) -> dict:
    """便捷入口：对 KnowledgeBase 实例重建语义关系（失败由调用方兜底）。"""
    return build_relationships(kb.conn)
