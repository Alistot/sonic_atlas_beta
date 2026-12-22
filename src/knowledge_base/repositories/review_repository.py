"""评价仓储：写入走 append-only + 改口串链。"""
from __future__ import annotations

from albumdb import store as core

from ..models.review import ReviewDraft, ReviewRecord


class ReviewRepository:
    def __init__(self, kb):
        self.kb = kb

    @property
    def conn(self):
        return self.kb.conn

    def add(self, album_id: int, draft: ReviewDraft, *, created_at: str | None = None,
            supersede: bool = False) -> tuple[int, bool]:
        return core.add_review(
            self.conn, album_id, draft.body, rating=draft.stars, created_at=created_at,
            dims=draft.dims, mood=draft.mood, scene=draft.scene,
            would_relisten=draft.would_relisten, sentiment=draft.sentiment,
            highlight=draft.highlight, complaint=draft.complaint,
            confidence=draft.confidence, extracted_by=draft.extracted_by,
            supersede=supersede,
        )

    def for_album(self, album_id: int) -> list[dict]:
        rows = self.conn.execute(
            "SELECT id, rating, body, created_at, supersedes_id FROM review "
            "WHERE album_id=? ORDER BY created_at DESC", (album_id,)).fetchall()
        return [dict(r) for r in rows]

    def effective(self, album_id: int) -> dict | None:
        r = self.conn.execute(
            """SELECT r.* FROM review r WHERE r.album_id=?
               AND NOT EXISTS (SELECT 1 FROM review x WHERE x.supersedes_id=r.id)
               ORDER BY r.id DESC LIMIT 1""", (album_id,)).fetchone()
        return dict(r) if r else None

    def search(self, **kw) -> list[dict]:
        return core.query_reviews(self.conn, **kw)

    def count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM review").fetchone()[0]
