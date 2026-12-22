"""音乐关系领域：实体间关系（成员、影响、同场景、制作等）的记录与查询。

从 store.py 逐字搬迁；store.py 重导出以保持既有 import 路径。
"""
from __future__ import annotations

from ..util import norm_key
from .connection import now

def add_relationship(conn, source_entity: str, target_entity: str,
                     relationship_type: str, *, source: str | None = None,
                     source_url: str | None = None, confidence: float | None = None) -> int:
    """记录一条音乐关系（成员、影响、同场景、制作等），重复写入只补来源。"""
    se, te, rt = (source_entity or "").strip(), (target_entity or "").strip(), \
        (relationship_type or "").strip()
    if not se or not te or not rt:
        raise ValueError("关系的起点、终点与类型都不能为空")
    conn.execute(
        """INSERT INTO music_relationship(source_entity, target_entity, relationship_type,
               source, source_url, confidence, created_at)
           VALUES (?,?,?,?,?,?,?)
           ON CONFLICT(source_entity, target_entity, relationship_type) DO UPDATE SET
               source = COALESCE(excluded.source, music_relationship.source),
               source_url = COALESCE(excluded.source_url, music_relationship.source_url),
               confidence = COALESCE(excluded.confidence, music_relationship.confidence)""",
        (se, te, rt, source, source_url, confidence, now()))
    conn.commit()
    r = conn.execute(
        """SELECT id FROM music_relationship WHERE source_entity=? AND target_entity=?
               AND relationship_type=?""", (se, te, rt)).fetchone()
    return r["id"]


def get_relationships(conn, entity: str | None = None,
                      relationship_type: str | None = None) -> list[dict]:
    sql = "SELECT * FROM music_relationship"
    args: list = []
    if relationship_type:
        sql += " WHERE relationship_type=?"
        args.append(relationship_type)
    sql += " ORDER BY id"
    rows = [dict(r) for r in conn.execute(sql, args)]
    if entity:
        key = norm_key(entity)
        rows = [r for r in rows if key and (
            norm_key(r["source_entity"]) == key or norm_key(r["target_entity"]) == key)]
    return rows
