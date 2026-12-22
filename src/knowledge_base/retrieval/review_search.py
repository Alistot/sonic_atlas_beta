"""评价检索：FTS5 BM25 为主，短查询与特殊字符降级为 LIKE。

trigram 分词器让中文子串也能走索引；query 太短（<3 字符）时 MATCH 无效，直接 LIKE。
"""
from __future__ import annotations

import logging
import sqlite3

from albumdb.util import canon_genre

_log = logging.getLogger(__name__)


def _collist(r: sqlite3.Row) -> dict:
    import json
    return {
        "review_id": r["review_id"], "album_id": r["album_id"], "title": r["title"],
        "artist": r["artist_display"], "year": r["release_year"],
        "genres": [g.strip() for g in (r["genres"] or "").split(",") if g.strip()],
        "stars": r["rating"], "body": r["body"], "created_at": r["created_at"],
        "mood_tags": json.loads(r["mood_tags"] or "[]"), "dims": r["dims"],
        "would_relisten": r["would_relisten"],
    }


def search_reviews(conn: sqlite3.Connection, query: str, *, k: int = 8,
                   genre: str | None = None, star_min: float | None = None,
                   star_max: float | None = None, album_id: int | None = None,
                   since: str | None = None) -> list[dict]:
    q = (query or "").strip()
    where, params = [], []
    if genre:
        where.append("EXISTS (SELECT 1 FROM album_genre ag JOIN genre g ON g.id=ag.genre_id "
                     "WHERE ag.album_id=v.album_id AND g.name=?)")
        params.append(canon_genre(genre))
    if star_min is not None:
        where.append("v.rating >= ?"); params.append(float(star_min))
    if star_max is not None:
        where.append("v.rating <= ?"); params.append(float(star_max))
    if album_id:
        where.append("v.album_id = ?"); params.append(int(album_id))
    if since:
        where.append("v.created_at >= ?"); params.append(since)
    tail = (" AND " + " AND ".join(where)) if where else ""

    rows = []
    if len(q) >= 3:
        try:
            safe = q.replace('"', '""')
            rows = conn.execute(
                f"""WITH hit AS (
                        SELECT rowid AS rid, bm25(review_fts) AS rk
                          FROM review_fts WHERE review_fts MATCH ? ORDER BY rk LIMIT ?
                    )
                    SELECT v.* FROM hit JOIN v_review v ON v.review_id = hit.rid
                     WHERE 1=1 {tail} ORDER BY hit.rk""",
                [f'"{safe}"', k * 4, *params],
            ).fetchall()[:k]
        except sqlite3.OperationalError as e:
            _log.warning("FTS 查询失败，降级 LIKE：%s", e)
            rows = []
    if not rows:
        like = f"%{q}%" if q else None
        base = "SELECT v.* FROM v_review v WHERE 1=1"
        p2: list = []
        if like:
            base += (" AND EXISTS (SELECT 1 FROM review_fts f WHERE f.rowid=v.review_id "
                     "AND f.body LIKE ?)")
            p2.append(like)
        rows = conn.execute(base + tail + " ORDER BY v.created_at DESC LIMIT ?",
                            [*p2, *params, k]).fetchall()
    return [_collist(r) for r in rows]
