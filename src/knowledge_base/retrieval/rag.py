"""RAG 检索层：混合召回（BM25 全文 + 结构化过滤 + 专辑锚定），再拼上下文。

没有向量库也成立：个人库规模下 BM25 + 结构化信号的可解释性比向量更值钱。
配置了 embedding 端点时可写入 review_vec，此处预留打分融合入口。
"""
from __future__ import annotations

from albumdb.util import lang_display, canon_genre
from . import preference_search as pref
from .review_search import search_reviews


class Retriever:
    def __init__(self, kb):
        self.kb = kb

    @property
    def conn(self):
        return self.kb.conn

    # ---------- 事实 ----------

    def album_facts(self, album_id: int) -> dict | None:
        a = self.conn.execute("SELECT * FROM album WHERE id=?", (album_id,)).fetchone()
        if not a:
            return None
        genres = [r["name"] for r in self.conn.execute(
            """SELECT g.name FROM album_genre ag JOIN genre g ON g.id=ag.genre_id
               WHERE ag.album_id=? ORDER BY ag.vote_count DESC""", (album_id,))]
        mb = self.conn.execute(
            "SELECT score, scale_max, votes_count FROM rating WHERE album_id=? AND source='mb'",
            (album_id,)).fetchone()
        eds = self.conn.execute(
            """SELECT country_codes, release_date, label, format, track_count
               FROM edition WHERE album_id=? ORDER BY is_primary DESC LIMIT 4""", (album_id,)).fetchall()
        eff = self.conn.execute(
            """SELECT rating, body FROM review WHERE album_id=?
               AND NOT EXISTS (SELECT 1 FROM review x WHERE x.supersedes_id=review.id)
               ORDER BY id DESC LIMIT 1""", (album_id,)).fetchone()
        return {
            "album_id": a["id"], "title": a["title"], "artist": a["artist_display"],
            "year": a["release_year"], "type": a["primary_type"],
            "secondary": a["secondary_types"], "country": a["primary_country"],
            "language": lang_display(a["primary_language"]),
            "language_confidence": a["language_confidence"],
            "genres": genres,
            "mb_score": mb["score"] if mb else None,
            "mb_votes": mb["votes_count"] if mb else 0,
            "my_stars": eff["rating"] if eff else None,
            "my_take": eff["body"] if eff else None,
            "editions": [dict(e) for e in eds],
        }

    # ---------- 混合召回 ----------

    def retrieve(self, query: str, *, k: int = 8, album_id: int | None = None,
                 genre: str | None = None) -> list[dict]:
        items: list[dict] = []
        seen: set[int] = set()

        if album_id:
            for r in search_reviews(self.conn, query, k=k, album_id=album_id):
                if r["review_id"] not in seen:
                    seen.add(r["review_id"]); items.append(self._as_item(r))
        hits = search_reviews(self.conn, query, k=k, genre=genre)
        for r in hits:
            if r["review_id"] not in seen:
                seen.add(r["review_id"]); items.append(self._as_item(r))
        # 查询词太空（如"讲讲这张专辑"）时，用高分评价兜底，避免上下文为空
        if len(items) < 3:
            for r in search_reviews(self.conn, "", k=4):
                if r["review_id"] not in seen:
                    seen.add(r["review_id"]); items.append(self._as_item(r))
        return items[:k]

    @staticmethod
    def _as_item(r: dict) -> dict:
        g = "/".join(r["genres"][:2])
        stars = f"{r['stars']:g}星" if r["stars"] is not None else "未评分"
        return {
            "kind": "review", "review_id": r["review_id"], "album_id": r["album_id"],
            "text": f"《{r['title']}》{r['artist'] or ''}（{r['year'] or '年份未知'}·{g}）"
                    f"我给了{stars}：{r['body']}",
            "citation": f"review#{r['review_id']} 《{r['title']}》",
            "stars": r["stars"], "dims": r["dims"], "date": r["created_at"][:10],
        }

    # ---------- 上下文拼装 ----------

    def profile_block(self) -> str:
        g = pref.genre_stats(self.conn)[:5]
        dims = pref.dim_stats(self.conn)
        lines = ["【用户口味画像（由库内明细统计）】"]
        if g:
            lines.append("主力流派：" + "、".join(
                f"{x['genre']}({x['albums']}张,均分{x['avg_stars'] if x['avg_stars'] is not None else '—'})"
                for x in g))
        if dims:
            lines.append("最常评价的维度：" + "、".join(
                f"{d.dim_zh}({d.mentions}次,倾向{d.avg_polarity:+.2f})" for d in dims[:4]))
        return "\n".join(lines)

    def context_block(self, items: list[dict]) -> str:
        if not items:
            return "【用户过往评价】无相关记录"
        lines = ["【用户过往评价（可直接引用为证据）】"]
        for it in items:
            lines.append(f"- [{it['date']}] {it['text']}  <{it['citation']}>")
        return "\n".join(lines)
