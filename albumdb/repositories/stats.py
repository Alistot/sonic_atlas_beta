"""统计领域：库内总量/均分/流派/年代/国家语言分布。

从 store.py 逐字搬迁；store.py 重导出以保持既有 import 路径。
"""
from __future__ import annotations

from ..util import lang_display
from ._common import _effective_review_sql

def stats(conn) -> dict:
    q = lambda s, p=(): conn.execute(s, p).fetchone()[0]
    total = q("SELECT COUNT(*) FROM album")
    with_review = q("SELECT COUNT(DISTINCT album_id) FROM review")
    # 均分只算"生效"的判断（改口链上最新那条），不把旧观点也算进去
    eff_cte = _effective_review_sql()
    stars = conn.execute(
        f"""SELECT eff.rating, COUNT(*) c FROM {eff_cte} WHERE eff.rating IS NOT NULL
            GROUP BY eff.rating ORDER BY eff.rating""").fetchall()
    genre = conn.execute(
        """SELECT g.name, COUNT(*) c, ROUND(AVG(eff.rating),2) avg_stars
           FROM album_genre ag JOIN genre g ON g.id=ag.genre_id
           LEFT JOIN (SELECT album_id, MAX(id) rid FROM review
                       WHERE id NOT IN (SELECT supersedes_id FROM review WHERE supersedes_id IS NOT NULL)
                       GROUP BY album_id) e ON e.album_id=ag.album_id
           LEFT JOIN review eff ON eff.id=e.rid
           GROUP BY g.name ORDER BY c DESC, avg_stars DESC LIMIT 15""").fetchall()
    decade = conn.execute(
        """SELECT (release_year/10)*10 d, COUNT(*) c FROM album WHERE release_year IS NOT NULL
           GROUP BY d ORDER BY d""").fetchall()
    country = conn.execute(
        "SELECT primary_country c, COUNT(*) n FROM album WHERE primary_country IS NOT NULL GROUP BY c ORDER BY n DESC LIMIT 10").fetchall()
    lang = conn.execute(
        "SELECT primary_language l, COUNT(*) n FROM album GROUP BY l ORDER BY n DESC").fetchall()
    return {
        "albums": total,
        "albums_with_review": with_review,
        "reviews": q("SELECT COUNT(*) FROM review"),
        "avg_stars": round(q(f"SELECT AVG(eff.rating) FROM {eff_cte} WHERE eff.rating IS NOT NULL") or 0, 2),
        "mb_rating_coverage": q("""SELECT ROUND(100.0*COUNT(*)/(SELECT COUNT(*) FROM album),1)
                                   FROM rating WHERE source='mb'"""),
        "language_unknown_pct": q("""SELECT ROUND(100.0*SUM(primary_language='unknown')/COUNT(*),1) FROM album"""),
        "stars_hist": {str(r["rating"]): r["c"] for r in stars},
        "top_genres": [{"genre": r["name"], "albums": r["c"], "avg_stars": r["avg_stars"]} for r in genre],
        "by_decade": [{"decade": f"{r['d']}s", "albums": r["c"]} for r in decade],
        "top_countries": [{"country": r["c"], "albums": r["n"]} for r in country],
        "languages": [{"language": lang_display(r["l"]), "albums": r["n"]} for r in lang],
    }


def all_genre_names(conn) -> list[str]:
    return [r["name"] for r in conn.execute("SELECT DISTINCT name FROM genre")]
