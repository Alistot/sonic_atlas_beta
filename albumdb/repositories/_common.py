"""跨领域模块共享的私有 helper（禁止上层调用）。"""
from __future__ import annotations


def _effective_review_sql() -> str:
    return """
    (SELECT r.album_id, r.rating, r.body, r.created_at, r.id AS review_id
       FROM review r
      WHERE NOT EXISTS (SELECT 1 FROM review x WHERE x.supersedes_id = r.id)
      GROUP BY r.album_id
     HAVING r.id = MAX(r.id)
    ) eff
    """
